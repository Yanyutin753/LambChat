"""Fallback protection for deepagents' auto-summarization model calls.

deepagents 的 SummarizationMiddleware 在自己的 ``awrap_model_call`` 里直接调用
主模型生成摘要（``_acreate_summary`` → ``model.with_retry().ainvoke``），这条
调用不经过 ``ModelRetryMiddleware`` / ``ModelFallbackMiddleware`` 链。主模型
挂死（首事件超时 / 429 / 5xx）时只有裸的 ``with_retry``（3 次同模型重试），
没有换模型的机会，最终把整个 agent 任务打挂。

本模块在 ``create_deep_agent`` 调用窗口内包装 deepagents 工厂产出的摘要
中间件：摘要失败且属于可重试错误或鉴权失败（401/403，同 key 重试无意义、
换模型才可能恢复）时，用兜底模型重建摘要一次。
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Awaitable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from threading import Lock
from typing import TYPE_CHECKING, Any

from src.infra.agent.events.buffers import ActivityReferenceFilter
from src.infra.agent.middleware.binary_tool_blocks import tool_media_references
from src.infra.agent.middleware.compact_history import CompactHistoryMiddleware
from src.infra.agent.middleware.summary_history import protect_summary_history
from src.infra.agent.middleware.summary_stats import attach_summary_token_stats
from src.infra.backend.resource_authority import (
    protect_server_artifact_eviction,
    server_artifact_backend,
)
from src.infra.llm.retry import (
    is_auth_model_error,
    is_model_file_not_found,
    is_retryable_model_error,
    model_failure_context,
)
from src.kernel.errors import AppError, ErrorCode

if TYPE_CHECKING:
    from langchain_core.messages import AnyMessage

logger = logging.getLogger(__name__)

_FALLBACK_MARKER = "_lambchat_summary_fallback"
_PREFIX_MARKER = "_lambchat_summary_prefix"
_SUMMARY_BUILD_CONTEXT: ContextVar[tuple[str | None, dict | None, dict[int, Any]] | None] = (
    ContextVar("summary_build_context", default=None)
)
_SUMMARY_PATCH_LOCK = Lock()
_summary_patch_users = 0
_summary_patch_originals: tuple[Any, Any] | None = None

# 图片的真实上下文成本估算（对齐 codex RESIZED_IMAGE_BYTES_ESTIMATE=7373 字节 ÷ 4
# 字节/token ≈ 1844）。langchain 默认按 85 token/张计，图片再多也推不动压缩触发器。
_IMAGE_TOKEN_ESTIMATE = 1844

# 兜底只生成已切分历史的摘要。keep 属于主中间件，可能依赖其模型的 profile。
_HELPER_SETTINGS = ("summary_prompt", "trim_tokens_to_summarize", "token_counter")


def _reuse_summary_prefix(
    middleware: Any, *, fallback_model: str | None = None, thinking: dict | None = None
) -> Any:
    """Summarize native history with the current request's stable system and tools."""
    from langchain.agents.middleware._retry import default_retry_on
    from langchain.agents.middleware.internal_call_transformer import internal_call_metadata
    from langchain_core.exceptions import ContextOverflowError, ModelInvalidRequestError
    from langchain_core.messages import HumanMessage
    from langchain_core.runnables.config import ensure_config

    from src.kernel.config import settings

    if getattr(middleware, _PREFIX_MARKER, False):
        return middleware
    helper = middleware._lc_helper
    helper.summary_prompt += (
        "\n\nProduce only concise replacement context; do not execute tools or continue the task. "
        "Preserve exact user constraints, important identifiers, decisions, evidence references, "
        "artifact paths and unresolved work. Refer to saved artifacts instead of repeating "
        "full source code, datasets or tool logs."
        " Distinguish explicit user requirements from prior assistant plans and actions; "
        "do not turn assistant-initiated bookkeeping into user requirements or future obligations. "
        "Preserve who requested each unresolved task, and identify obsolete plans superseded "
        "by the user's latest instructions."
    )
    original_summary = middleware._acreate_summary
    original_wrap = middleware.awrap_model_call
    current_request: ContextVar[Any] = ContextVar("summary_request", default=None)

    async def summarize(messages):
        request = current_request.get()
        if request is None or not messages or helper.summarizer is not None:
            return await original_summary(messages)
        trimmed = helper._trim_messages_for_summary(list(messages))
        instruction = HumanMessage(
            content=helper.summary_prompt.format(
                messages="The preceding native conversation messages are the historical data to summarize."
            )
        )
        candidate = request.override(messages=[*trimmed, instruction])
        budget = middleware._input_budget(candidate)
        if budget is None:
            budget = int(
                settings.DEEPAGENT_DEFAULT_MAX_INPUT_TOKENS
                * settings.DEEPAGENT_SUMMARIZATION_TRIGGER_RATIO
            )
        if (
            not trimmed
            or budget <= 0
            or middleware._count_tokens(
                candidate.messages, candidate.system_message, candidate.tools
            )
            > budget
        ):
            return await original_summary(messages)
        try:
            model = (
                request.model.bind_tools(
                    request.tools,
                    tool_choice=(
                        {"type": "none"}
                        if request.model._llm_type.startswith("anthropic")
                        else "none"
                    ),
                    **request.model_settings,
                )
                if request.tools
                else request.model.bind(**request.model_settings)
            )
        except NotImplementedError:
            return await original_summary(messages)
        prompt = (
            [candidate.system_message, *candidate.messages]
            if candidate.system_message
            else candidate.messages
        )
        try:
            response = await model.with_retry(
                retry_if_exception_type=lambda exc: (
                    not is_model_file_not_found(exc) and default_retry_on(exc)
                )
            ).ainvoke(
                prompt,
                config={"metadata": {"lc_source": "summarization", **internal_call_metadata()}},
            )
        except Exception as exc:
            if is_model_file_not_found(exc):
                raise AppError(ErrorCode.FILE_READ_FAILED) from exc
            if isinstance(exc, (ContextOverflowError, ModelInvalidRequestError)):
                return await original_summary(messages)
            raise
        # Reject noncompliant tool calls even when the provider ignores the no-tool policy.
        if response.tool_calls or response.invalid_tool_calls or not response.text.strip():
            return await original_summary(messages)
        return response.text.strip()

    async def wrap(request, handler):
        token = current_request.set(request)
        try:
            return await original_wrap(request, handler)
        finally:
            current_request.reset(token)

    middleware._acreate_summary = summarize
    if fallback_model:
        try:
            middleware = protect_summarization_middleware(
                middleware, fallback_model=fallback_model, thinking=thinking
            )
        except Exception:
            logger.warning(
                "[SummaryFallback] Could not wrap summarization middleware; "
                "summaries stay on the primary model",
                exc_info=True,
            )
    generated_summary = middleware._acreate_summary

    @wraps(generated_summary)
    async def clean_summary(messages):
        # Conventional summaries serialize image URLs as XML, including any
        # historical capability. Project before selecting the summary path.
        summary = await generated_summary(tool_media_references(list(messages)))
        stream_filter = ActivityReferenceFilter()
        return stream_filter.feed(summary) + stream_filter.finish()

    middleware._acreate_summary = clean_summary
    middleware = attach_summary_token_stats(middleware, passthrough_markers=(_FALLBACK_MARKER,))
    complete_summary = middleware._acreate_summary
    last_summary: tuple[str, str] | None = None

    @wraps(complete_summary)
    async def reuse_retry(messages):
        nonlocal last_summary
        request = current_request.get()
        if request is None:
            return await complete_summary(messages)
        configurable = ensure_config().get("configurable", {})
        serialized = json.dumps(
            {
                "scope": [
                    configurable.get(k)
                    for k in ("thread_id", "session_id", "user_id", "checkpoint_ns")
                ],
                "model": id(request.model),
                "system": request.system_message.model_dump() if request.system_message else None,
                "tools": request.tools,
                "tool_choice": request.tool_choice,
                "summary_tool_choice": {"type": "none"}
                if request.model._llm_type.startswith("anthropic")
                else "none",
                "settings": request.model_settings,
                "prompt": helper.summary_prompt,
                "messages": [message.model_dump() for message in messages],
            },
            ensure_ascii=False,
            default=str,
        )
        key = hashlib.sha256(serialized.encode()).hexdigest()
        if last_summary is not None and last_summary[0] == key:
            return last_summary[1]
        summary = await complete_summary(messages)
        if summary.strip():
            # One graph-local snapshot avoids repeating summary generation and UI stats on retry.
            last_summary = (key, summary)
        return summary

    middleware._acreate_summary = reuse_retry
    middleware.awrap_model_call = wrap
    setattr(middleware, _PREFIX_MARKER, True)
    return middleware


def _image_aware_counter_for(model: Any):
    """返回按真实成本计价的 token 计数器（保留 langchain 的模型调参与用量校准）。

    等价于 langchain 的 ``_get_approximate_token_counter``，但把每张图片按
    ``_IMAGE_TOKEN_ESTIMATE`` 计价，使带图会话能正确触发自动摘要压缩。
    """
    from functools import partial

    from langchain_core.messages.utils import count_tokens_approximately

    if str(getattr(model, "_llm_type", "")).startswith("anthropic-chat"):
        return partial(
            count_tokens_approximately,
            use_usage_metadata_scaling=True,
            chars_per_token=3.3,
            tokens_per_image=_IMAGE_TOKEN_ESTIMATE,
        )
    return partial(
        count_tokens_approximately,
        use_usage_metadata_scaling=True,
        tokens_per_image=_IMAGE_TOKEN_ESTIMATE,
    )


async def _summarize_with_fallback(
    helper_settings: dict[str, Any],
    messages_to_summarize: Sequence[AnyMessage],
    *,
    fallback_model: str,
    thinking: dict | None,
) -> str:
    from langchain.agents.middleware import SummarizationMiddleware as LCSummarizationMiddleware

    from src.infra.llm.client import LLMClient

    fallback_llm = await LLMClient.get_model(model=fallback_model, thinking=thinking)
    helper = LCSummarizationMiddleware(model=fallback_llm, **helper_settings)
    return await helper._acreate_summary(list(messages_to_summarize))


def protect_summarization_middleware(
    middleware: Any,
    *,
    fallback_model: str | None,
    thinking: dict | None = None,
) -> Any:
    """给摘要中间件实例的 ``_acreate_summary`` 加"换模型重做"保护。

    无兜底模型、或中间件结构不符合预期（deepagents 版本变化）时原样返回。
    """
    original: Awaitable | None = getattr(middleware, "_acreate_summary", None)
    if not fallback_model or not callable(original):
        return middleware
    if getattr(original, _FALLBACK_MARKER, False):
        return middleware

    lc_helper = getattr(middleware, "_lc_helper", None)
    helper_settings = {
        name: getattr(lc_helper, name)
        for name in _HELPER_SETTINGS
        if lc_helper is not None and getattr(lc_helper, name, None) is not None
    }

    async def _acreate_summary(messages_to_summarize: Sequence[AnyMessage]) -> str:
        try:
            return await original(messages_to_summarize)
        except Exception as exc:
            # 鉴权失败（401/403）对同一把 key 永不瞬态，但换模型（不同 key）仍可能成功，
            # 与瞬态错误同样走兜底重做，避免裸 401 直接打挂整个 agent 任务
            if not (is_retryable_model_error(exc) or is_auth_model_error(exc)):
                raise
            logger.warning(
                "[SummaryFallback] Summary model failed: %s — retrying summary with %s",
                model_failure_context(getattr(lc_helper, "model", None), exc),
                fallback_model,
            )
            try:
                return await _summarize_with_fallback(
                    helper_settings,
                    messages_to_summarize,
                    fallback_model=fallback_model,
                    thinking=thinking,
                )
            except Exception:
                logger.error(
                    "[SummaryFallback] Fallback summary with %s also failed",
                    fallback_model,
                )
                raise

    setattr(_acreate_summary, _FALLBACK_MARKER, True)
    middleware._acreate_summary = _acreate_summary
    return middleware


@contextmanager
def summarization_fallback_patch(
    fallback_model: str | None,
    thinking: dict | None = None,
) -> Iterator[None]:
    """在窗口内增强 ``create_deep_agent`` 内部创建的所有摘要中间件。

    无论是否配置兜底模型，都保留原生摘要前缀并注入图片感知 token 计数器（图片按真实成本计价，
    否则带图会话永远达不到压缩触发线）；配置了兜底模型时额外给摘要调用加
    "换模型重做"保护。

    并行构图共享工厂包装，但配置按 contextvars 隔离；无构图上下文的调用保持原逻辑。
    最后一个构图窗口退出才恢复工厂，锁只保护安装和恢复，不串行化图编译。
    """
    import deepagents.graph as deepagents_graph

    global _summary_patch_users, _summary_patch_originals
    with _SUMMARY_PATCH_LOCK:
        if _summary_patch_users == 0:
            original = deepagents_graph.create_summarization_middleware
            original_merge = deepagents_graph._apply_custom_middleware
            _summary_patch_originals = (original, original_merge)

            def patched(model: Any, backend: Any, **kwargs: Any) -> Any:
                context = _SUMMARY_BUILD_CONTEXT.get()
                if context is None:
                    return original(model, backend, **kwargs)
                fallback, reasoning, summaries = context
                kwargs.setdefault("token_counter", _image_aware_counter_for(model))
                middleware = original(model, server_artifact_backend(backend), **kwargs)
                middleware = _reuse_summary_prefix(
                    middleware, fallback_model=fallback, thinking=reasoning
                )
                middleware = protect_summary_history(middleware)
                summaries[id(middleware)] = middleware
                return middleware

            def merge(*args: Any, **kwargs: Any) -> Any:
                from src.infra.agent.middleware.embedded_feature_skills import (
                    EmbeddedFeatureSkillsMiddleware,
                )

                middleware = original_merge(*args, **kwargs)
                context = _SUMMARY_BUILD_CONTEXT.get()
                if context is None:
                    return middleware
                summaries = context[2]
                middleware = [protect_server_artifact_eviction(m) for m in middleware]
                # Count and summarize after all prompt-producing hooks.
                return (
                    (
                        [CompactHistoryMiddleware()]
                        if any(id(m) in summaries for m in middleware)
                        else []
                    )
                    + [
                        m
                        for m in middleware
                        if id(m) not in summaries
                        and not isinstance(m, EmbeddedFeatureSkillsMiddleware)
                    ]
                    + [m for m in middleware if id(m) in summaries]
                    + [m for m in middleware if isinstance(m, EmbeddedFeatureSkillsMiddleware)]
                )

            deepagents_graph.create_summarization_middleware = patched
            deepagents_graph._apply_custom_middleware = merge
        _summary_patch_users += 1
    token = _SUMMARY_BUILD_CONTEXT.set((fallback_model, thinking, {}))
    try:
        yield
    finally:
        _SUMMARY_BUILD_CONTEXT.reset(token)
        with _SUMMARY_PATCH_LOCK:
            _summary_patch_users -= 1
            if _summary_patch_users == 0:
                assert _summary_patch_originals is not None
                (
                    deepagents_graph.create_summarization_middleware,
                    deepagents_graph._apply_custom_middleware,
                ) = _summary_patch_originals
                _summary_patch_originals = None
