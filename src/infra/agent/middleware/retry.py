"""Retry and fallback middleware for deep agents."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from time import monotonic
from typing import TYPE_CHECKING, Any, cast

from langchain.agents.middleware import ModelRetryMiddleware
from langchain.agents.middleware.types import (
    AgentMiddleware,
    ContextT,
    ModelRequest,
    ModelResponse,
    ResponseT,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage

from src.infra.agent.middleware.dead_attachment import (
    DeadAttachmentFilterMiddleware,
    HistoricalImageCapMiddleware,
)
from src.infra.llm.quota import is_quota_error
from src.infra.llm.retry import (
    _error_status,
    _is_output_limit_response,
    content_moderation_message,
    is_model_file_not_found,
    is_rate_limit_model_error,
    is_retryable_model_error,
    model_failure_context,
    model_failure_reason,
)
from src.kernel.config import settings
from src.kernel.errors import AppError, ErrorCode

if TYPE_CHECKING:
    from langchain.agents.middleware.types import AgentState, ExtendedModelResponse

logger = logging.getLogger(__name__)

# Account-level failures that a retry on this pod cannot fix right now: two in a
# row open a cooldown. Once it expires exactly one probe goes through, and a
# failed probe lengthens the next cooldown (issue #1337: 429/5xx used to reset
# the streak, so every run paid the same failed calls before falling back).
_ACCOUNT_FAILURE_THRESHOLD = 2
_ACCOUNT_AUTH_COOLDOWN_SECONDS = 600.0
# Rate-limit windows and gateway blips are short: start small, double while the
# probe keeps failing, and never exceed the credential cooldown.
_ACCOUNT_TRANSIENT_COOLDOWN_SECONDS = 60.0

# shortcut: cooldown is process-local; use shared state if cross-worker probes remain costly.
# key -> (consecutive failures, cooldown deadline on the monotonic clock, last failure context)
_account_failures: OrderedDict[str, tuple[int, float, str]] = OrderedDict()


def _account_failure_key(model: Any) -> str | None:
    config_id = getattr(model, "quota_model_config_id", None)
    if not isinstance(config_id, str) or not config_id:
        return None
    # Credential rotation must immediately permit a new probe; never log/store the credential.
    values = [config_id]
    for name in (
        "openai_api_key",
        "anthropic_api_key",
        "google_api_key",
        "api_key",
        "openai_api_base",
        "azure_endpoint",
        "default_headers",
    ):
        value = getattr(model, name, None)
        secret_value = getattr(value, "get_secret_value", None)
        if callable(secret_value):
            value = secret_value()
        values.append(str(value))
    return hashlib.sha256(repr(values).encode()).hexdigest()


def _account_failure_kind(exc: BaseException) -> str | None:
    """``auth`` for 401/402, ``transient`` for 429/5xx, None when the failure is not account-level."""
    status = _error_status(exc)
    if status in (401, 402):
        return "auth"
    if status == 429 or (status is not None and 500 <= status < 600):
        return "transient"
    return None


async def _report_channel_failure(model: Any, exc: Exception) -> None:
    config_id = getattr(model, "quota_model_config_id", None)
    status = _error_status(exc)
    if not isinstance(config_id, str) or not config_id or status is None:
        return
    if status not in (401, 402, 429) and not 500 <= status < 600:
        return
    from src.infra.agent.model_storage import get_model_storage

    try:
        async with asyncio.timeout(0.25):
            await get_model_storage().record_channel_failure(config_id, status)
    except Exception as write_error:
        logger.warning("Channel failure counter unavailable: %s", type(write_error).__name__)


def _account_cooldown_seconds(kind: str, failures: int) -> float:
    if kind == "auth":
        return _ACCOUNT_AUTH_COOLDOWN_SECONDS
    return min(
        _ACCOUNT_TRANSIENT_COOLDOWN_SECONDS * 2 ** (failures - _ACCOUNT_FAILURE_THRESHOLD),
        _ACCOUNT_AUTH_COOLDOWN_SECONDS,
    )


def _account_cooldown(key: str | None) -> tuple[int, float, str] | None:
    """(failures, seconds left, last failure context) while the channel is cooling down."""
    if key is None:
        return None
    failures, expires, last_failure = _account_failures.get(key, (0, 0.0, ""))
    remaining = expires - monotonic()
    if failures < _ACCOUNT_FAILURE_THRESHOLD or remaining <= 0:
        return None
    return failures, remaining, last_failure


def _record_account_failure(key: str | None, exc: BaseException, model: Any) -> None:
    kind = _account_failure_kind(exc)
    if key is None or kind is None:
        # Unrelated failures (timeouts, invalid output) neither count nor reset the streak.
        return
    failures = _account_failures.get(key, (0, 0.0, ""))[0] + 1
    cooldown = (
        _account_cooldown_seconds(kind, failures) if failures >= _ACCOUNT_FAILURE_THRESHOLD else 0.0
    )
    _account_failures[key] = (failures, monotonic() + cooldown, model_failure_context(model, exc))
    _account_failures.move_to_end(key)
    while len(_account_failures) > 256:
        _account_failures.popitem(last=False)


def _is_retryable_error(exc: Exception) -> bool:
    """Compatibility wrapper around the canonical model retry predicate."""
    return is_retryable_model_error(exc)


def _is_empty_content(aimessage: AIMessage) -> bool:
    """Check if an AIMessage has no meaningful content.

    Tool-call-only responses and responses with non-empty text are NOT empty.
    Reasoning-only responses are still empty because the user has no final answer yet.
    """
    if getattr(aimessage, "tool_calls", None):
        return False

    content = getattr(aimessage, "content", None)
    if content is None or content == "":
        return True
    if isinstance(content, str):
        return not content.strip()
    if isinstance(content, list):
        return not any(
            block.get("type") == "text" and block.get("text", "").strip()
            for block in content
            if isinstance(block, dict)
        )
    return False


def _is_truncated_response(aimessage: AIMessage) -> bool:
    """Check if a response was truncated (incomplete) based on stop_reason or content cues.

    A response is considered truncated when:
    - stop_reason is not 'end_turn'/'tool_use'/'stop_sequence' (explicit truncation), or
    - stop_reason is absent but the text ends with an incomplete cue (colon, ellipsis)
      and there are no tool_calls (heuristic for connection-drop truncation).
    """
    if _is_output_limit_response(aimessage):
        return True
    # Explicit stop_reason check
    metadata = getattr(aimessage, "response_metadata", None)
    if isinstance(metadata, dict):
        stop_reason = metadata.get("stop_reason")
        if stop_reason is not None:
            return stop_reason not in ("end_turn", "tool_use", "stop_sequence")

    # Heuristic: text ends with incomplete cue and no tool_calls
    if getattr(aimessage, "tool_calls", None):
        return False
    content = getattr(aimessage, "content", None)
    text = ""
    if isinstance(content, str):
        text = content.strip()
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = (block.get("text", "") or "").strip()
                break
    if not text:
        return False
    return text.endswith(("：", ":", "……", "...", "…")) and len(text) > 2


def _extract_messages(
    response: ModelResponse[ResponseT] | AIMessage | ExtendedModelResponse[ResponseT] | Any,
) -> list[Any]:
    """Extract AIMessage list from various response types."""
    if isinstance(response, AIMessage):
        return [response]
    if isinstance(response, ModelResponse):
        return response.result if response.result else []
    if hasattr(response, "model_response"):
        return response.model_response.result if response.model_response.result else []
    return []


def _response_is_invalid(response: Any) -> bool:
    """Check whether a model response should be treated as failed."""
    messages = _extract_messages(response)
    if not messages or not isinstance(messages[0], AIMessage):
        return False
    return _is_empty_content(messages[0]) or _is_truncated_response(messages[0])


class ModelFallbackMiddleware(AgentMiddleware):
    """Middleware that falls back to an alternate model when the primary model fails.

    Wraps the inner retry stack. When all retries on the primary model are exhausted
    (ModelRetryMiddleware gives up via ``on_failure="error"``) and the inner
    handler raises an error, this middleware creates a fallback LLM and
    replays the request once.
    """

    def __init__(self, *, fallback_model: str) -> None:
        super().__init__()
        self._fallback_model = fallback_model
        self._fallback_llm: BaseChatModel | None = None
        self._prewarm_task: asyncio.Task[None] | None = None

    async def _create_fallback_llm(self) -> BaseChatModel:
        from src.infra.llm.client import LLMClient

        # Fallback does not inherit the primary model's thinking intensity.
        # DeepSeek's default thinking is supported by its history-normalizing adapter.
        llm = await LLMClient.get_model(
            model=self._fallback_model,
            thinking=None,
        )
        logger.info("[ModelFallback] Created fallback LLM: %s", self._fallback_model)
        return llm

    def _schedule_prewarm(self) -> None:
        """首次模型调用即后台预热 fallback 客户端。

        主模型失败往往在数秒全链路往返后才暴露（上游 4xx/5xx），届时才开始
        创建 fallback 客户端会叠加查库/解密/建连冷启动。预热结果进
        LLMClient 的进程级 LRU 缓存，重复创建无副作用。
        """
        if self._fallback_llm is not None or self._prewarm_task is not None:
            return

        async def _prewarm() -> None:
            try:
                self._fallback_llm = await self._create_fallback_llm()
            except Exception:
                # 预热是尽力而为：失败路径仍会走直接创建兜底
                logger.debug(
                    "[ModelFallback] Prewarm failed; will create on demand",
                    exc_info=True,
                )

        self._prewarm_task = asyncio.create_task(_prewarm())

    async def _get_fallback_llm(self) -> BaseChatModel:
        """Lazily create the fallback LLM instance."""
        if self._fallback_llm is None and self._prewarm_task is not None:
            # 等预热任务落定（其内部已吞异常），未产出实例则直接创建兜底
            await self._prewarm_task
        if self._fallback_llm is None:
            self._fallback_llm = await self._create_fallback_llm()
        return self._fallback_llm

    async def _with_fallback_image_mode(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], Awaitable[ModelResponse[ResponseT]]],
    ) -> ModelResponse[ResponseT]:
        """Select the transport here; the image middleware applies it once after tool results."""
        from src.agents.core.node_utils import (
            resolve_model_image_url_mode,
            resolve_model_supports_vision,
        )

        mode = await resolve_model_image_url_mode(
            getattr(request.model, "quota_model_config_id", None),
            self._fallback_model,
            log_prefix="[ModelFallback]",
        )
        vision = await resolve_model_supports_vision(
            getattr(request.model, "quota_model_config_id", None),
            self._fallback_model,
            log_prefix="[ModelFallback]",
        )
        state = {
            **getattr(request, "state", {}),
            "_fallback_image_url_mode": mode,
            "_fallback_supports_vision": vision,
        }
        return await handler(request.override(state=cast("AgentState[Any]", state)))

    async def _invoke_fallback(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], Awaitable[ModelResponse[ResponseT]]],
        reason: str,
        *,
        error: BaseException | None = None,
        announce: bool = True,
    ) -> ModelResponse[ResponseT]:
        if announce:
            logger.warning(
                "[ModelFallback] Primary model failed: %s (%s) — falling back to %s",
                reason,
                model_failure_context(request.model, error),
                self._fallback_model,
            )

        fallback_llm = await self._get_fallback_llm()
        new_request = request.override(model=fallback_llm)
        try:
            # 空最终消息不上抛：中间件层没有「流式是否已把正文交付给用户」的
            # 视野（2026-09-05 13:50 生产 4 例：message:chunk + done 之后才
            # 追加 error，成功 run 被标失败且重试/降级重复烧钱）。零正文的
            # 终态判定由 executor 按真实 message:chunk 事件兜底。
            return await self._with_fallback_image_mode(new_request, handler)
        except Exception as fallback_exc:
            if is_model_file_not_found(fallback_exc):
                raise
            await _report_channel_failure(fallback_llm, fallback_exc)
            logger.error(
                "[ModelFallback] Fallback model %s also failed: %s",
                self._fallback_model,
                model_failure_context(fallback_llm, fallback_exc),
            )
            replayed = await self._replay_primary_if_transient(request, handler, error)
            if replayed is not None:
                return replayed
            # 全灭是可用性的最后防线,单独打点供巡检聚合成告警(issue #1140);
            # 标签有界,不携带上游错误原文。
            logger.error(
                "[ModelFallback] fallback_exhausted reason=%s primary=%s fallback=%s",
                model_failure_reason(error),
                model_failure_context(request.model, error),
                model_failure_context(fallback_llm, fallback_exc),
            )
            blocked = content_moderation_message(fallback_exc) or (
                content_moderation_message(error) if error is not None else None
            )
            if blocked is not None:
                # 内容风控是终审判决:上游原始 JSON(含 request_id/内部结构)
                # 不透传给用户,映射为可行动的文案(issue #1140)。
                raise AppError(ErrorCode.MODEL_CONTENT_BLOCKED) from fallback_exc
            raise

    async def _replay_primary_if_transient(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], Awaitable[ModelResponse[ResponseT]]],
        error: BaseException | None,
    ) -> ModelResponse[ResponseT] | None:
        """主模型纯瞬时失败且 fallback 也失败时,退避后回切主模型重放一次。

        双通道全灭首例(2026-10-30,issue #1140):主模型 zai 瞬时 500,fallback
        撞上更严的内容风控 400 被终判——而主模型往往数秒内自愈。仅对纯瞬时
        (5xx/网络/超时)回切;限流窗口内回切只会白白再烧一轮配额。
        """
        if error is None or not is_retryable_model_error(error) or is_rate_limit_model_error(error):
            return None
        delay = min(settings.LLM_RETRY_DELAY * 2, 10.0)
        logger.warning(
            "[ModelFallback] Both channels failed on a transient primary; "
            "replaying primary once in %.1fs",
            delay,
        )
        if delay > 0:
            await asyncio.sleep(delay)
        try:
            response = await handler(request)
        except Exception as replay_exc:
            if is_model_file_not_found(replay_exc):
                raise
            await _report_channel_failure(request.model, replay_exc)
            logger.error(
                "[ModelFallback] Primary replay also failed: %s",
                model_failure_context(request.model, replay_exc),
            )
            return None
        if _response_is_invalid(response):
            logger.error("[ModelFallback] Primary replay returned invalid content")
            return None
        logger.info("[ModelFallback] Primary replay recovered the request")
        return response

    async def awrap_model_call(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], Awaitable[ModelResponse[ResponseT]]],
    ) -> ModelResponse[ResponseT]:
        self._schedule_prewarm()
        account_key = _account_failure_key(request.model)
        cooldown = _account_cooldown(account_key)
        if cooldown is not None:
            failures, remaining, last_failure = cooldown
            # Skips cost nothing: logged apart from the paid failures they prevent.
            logger.warning(
                "[ModelFallback] Primary model skipped: account_failure_cooldown "
                "failures=%d remaining=%.0fs (%s) — falling back to %s",
                failures,
                remaining,
                last_failure,
                self._fallback_model,
            )
            return await self._invoke_fallback(
                request, handler, "account_failure_cooldown", announce=False
            )
        try:
            response = await handler(request)
        except Exception as exc:
            if is_quota_error(exc) or is_model_file_not_found(exc):
                raise
            _record_account_failure(account_key, exc, request.model)
            await _report_channel_failure(request.model, exc)
            return await self._invoke_fallback(request, handler, type(exc).__name__, error=exc)

        if account_key is not None:
            _account_failures.pop(account_key, None)
        if _response_is_invalid(response):
            messages = _extract_messages(response)
            ai_message = messages[0]
            reason = "truncated content" if _is_truncated_response(ai_message) else "empty content"
            return await self._invoke_fallback(request, handler, reason)

        return response


class EmptyContentRetryMiddleware(AgentMiddleware):
    """Middleware that retries model calls returning empty content."""

    def __init__(self, *, max_retries: int = 1, retry_delay: float = 1.0) -> None:
        super().__init__()
        self.max_retries = max_retries
        self.retry_delay = retry_delay

    async def awrap_model_call(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], Awaitable[ModelResponse[ResponseT]]],
    ) -> ModelResponse[ResponseT] | AIMessage | ExtendedModelResponse[ResponseT]:
        last_response = None
        for attempt in range(self.max_retries + 1):
            response = await handler(request)
            last_response = response

            messages = _extract_messages(response)
            if not messages or not isinstance(messages[0], AIMessage):
                break

            if not _is_empty_content(messages[0]) and not _is_truncated_response(messages[0]):
                return response

            # The same output ceiling is not a transient failure; retain it for fallback/finalization.
            if _is_output_limit_response(messages[0]):
                logger.warning("Model output limit reached; not retrying the identical request")
                return response

            reason = "truncated" if _is_truncated_response(messages[0]) else "empty"
            logger.warning(
                "%s content in model response (attempt %d/%d)",
                reason.capitalize(),
                attempt + 1,
                self.max_retries + 1,
            )
            if attempt < self.max_retries:
                await asyncio.sleep(self.retry_delay)

        # 耗尽后返回最后响应（含空最终消息）：本层没有「流式是否已交付正文」
        # 的视野，无法区分「真空响应」与「已流式交付但最终聚合消息为空」，
        # 后者上抛会把成功 run 标成失败并重复烧钱（2026-09-05 13:50 生产
        # 4 例）。零正文的终态判定由 executor 按真实 message:chunk 事件兜底
        # （tests/infra/task/test_executor_no_output_guard.py）。
        return last_response  # type: ignore[return-value]


class UniqueResponseIdMiddleware(AgentMiddleware):
    """Ensure model response ids stay unique within the conversation.

    部分上游中转（如 ChatGPT 反代）会在同一会话的多次补全里返回重复或恒定的
    响应 id，甚至原样重放同一条 tool_call。deepagents 的 messages 通道
    （DeltaChannel reducer）按 id 去重——同 id 的新 AIMessage 会原位替换历史
    消息；重复的 tool_call id 则会被已有 ToolMessage"回答"。两者都会让
    model→tools 路由误判"所有 tool_calls 已被回答"，走进 destinations 里不存在
    的 ``"model"``，整个 run 以 ``KeyError: 'model'`` 崩溃（2026-08-25 生产
    6 例）。这里在响应进入 state 前改写冲突的响应 id 与 tool_call id。
    """

    async def awrap_model_call(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], Awaitable[ModelResponse[ResponseT]]],
    ) -> ModelResponse[ResponseT]:
        response = await handler(request)

        state_messages = (request.state or {}).get("messages", [])
        existing_ids = {message.id for message in state_messages if getattr(message, "id", None)}
        answered_call_ids = {
            message.tool_call_id for message in state_messages if isinstance(message, ToolMessage)
        }

        for message in _extract_messages(response):
            if not isinstance(message, AIMessage):
                continue
            if not message.id or message.id in existing_ids:
                message.id = str(uuid.uuid4())
            for tool_call in message.tool_calls:
                if tool_call["id"] in answered_call_ids:
                    tool_call["id"] = f"call_{uuid.uuid4().hex[:24]}"

        return response


def create_retry_middleware(
    fallback_model: str | None = None,
) -> list[AgentMiddleware[Any, Any, Any]]:
    """Create the retry middleware stack for deep agents.

    Returns [DeadAttachmentFilterMiddleware, HistoricalImageCapMiddleware,
    ModelFallbackMiddleware?, ModelRetryMiddleware, EmptyContentRetryMiddleware,
    UniqueResponseIdMiddleware]:
    - Outermost layer: drops image blocks whose uploaded file was deleted
      (dead URLs make upstream token counting fail the whole request)
    - Cap layer: replaces overly numerous historical images with URL placeholders
    - Fallback layer (optional): falls back to an alternate model when primary fails
    - Middle layer: retries on 429/5xx/timeout with exponential backoff
    - Inner layer: retries on empty content responses
    - Innermost layer: rewrites replayed/empty response ids so add_messages
      always appends (prevents KeyError 'model' routing crashes)
    """
    stack: list[AgentMiddleware[Any, Any, Any]] = [
        DeadAttachmentFilterMiddleware(),
        HistoricalImageCapMiddleware(),
    ]

    if fallback_model:
        stack.append(ModelFallbackMiddleware(fallback_model=fallback_model))

    stack.extend(
        [
            ModelRetryMiddleware(
                max_retries=settings.LLM_MAX_RETRIES,
                retry_on=_is_retryable_error,
                on_failure="error",
                backoff_factor=2.0,
                initial_delay=settings.LLM_RETRY_DELAY,
                max_delay=60.0,
                jitter=True,
            ),
            EmptyContentRetryMiddleware(
                max_retries=settings.LLM_MAX_RETRIES, retry_delay=settings.LLM_RETRY_DELAY
            ),
            UniqueResponseIdMiddleware(),
        ]
    )
    return stack
