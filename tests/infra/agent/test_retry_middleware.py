import httpx
import httpx2
import pytest
from langchain_core.messages import AIMessage

from src.infra.agent.middleware.retry import (
    EmptyContentRetryMiddleware,
    ModelFallbackMiddleware,
    create_retry_middleware,
)


class _Request:
    def __init__(self, model, messages=None) -> None:
        self.model = model
        self.messages = messages or []

    def override(self, **kwargs):
        return _Request(kwargs.get("model", self.model), kwargs.get("messages", self.messages))


@pytest.mark.parametrize("failure_at", ["only", "primary", "fallback"])
async def test_gateway_file_404_stops_agent_retries_without_penalizing_the_channel(
    monkeypatch, failure_at
):
    from collections import OrderedDict
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from langchain.agents import create_agent
    from langchain_core.messages import HumanMessage
    from langsmith import tracing_context

    from src.infra.agent.middleware import retry
    from src.infra.llm.anthropic_chat import LambChatAnthropicChatModel
    from src.infra.llm.quota import QuotaChatMixin
    from src.kernel.config import settings
    from src.kernel.errors import AppError, ErrorCode

    monkeypatch.setattr(settings, "LLM_MAX_RETRIES", 1)
    monkeypatch.setattr(settings, "LLM_RETRY_DELAY", 0)
    monkeypatch.setattr(QuotaChatMixin, "_quota_begin", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "src.agents.core.node_utils.resolve_model_image_url_mode", AsyncMock(return_value="url")
    )
    monkeypatch.setattr(
        "src.agents.core.node_utils.resolve_model_supports_vision", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(retry, "_account_failures", OrderedDict())
    reported = []

    async def report(config_id, status):
        reported.append((config_id, status))

    monkeypatch.setattr(
        "src.infra.agent.model_storage.get_model_storage",
        lambda: SimpleNamespace(record_channel_failure=report),
    )
    calls = []

    def respond(request):
        name = request.url.host.split(".")[0]
        calls.append(name)
        if failure_at == "fallback" and name == "primary":
            return httpx2.Response(503, json={"error": {"type": "api_error", "message": "busy"}})
        return httpx2.Response(
            500,
            json={
                "type": "error",
                "error": {
                    "type": "new_api_error",
                    "message": "error getting file type: failed to download file, status code: 404 (request id: test)",
                },
            },
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:

        def model(name):
            return LambChatAnthropicChatModel(
                model="glm-5.4",
                api_key="test-only",
                base_url=f"https://{name}.invalid",
                http_async_client=client,
                quota_model_config_id=name,
                max_retries=0,
            )

        stack = create_retry_middleware(fallback_model=None if failure_at == "only" else "backup")
        for layer in stack:
            if isinstance(layer, ModelFallbackMiddleware):
                layer._fallback_llm = model("backup")
        graph = create_agent(model=model("primary"), middleware=stack)
        with tracing_context(enabled=False), pytest.raises(AppError) as exc:
            async for _ in graph.astream_events(
                {"messages": [HumanMessage("Hello")]}, version="v2"
            ):
                pass
    assert exc.value.error_code is ErrorCode.FILE_READ_FAILED
    if failure_at == "fallback":
        assert calls == ["primary", "primary", "backup"]
        assert reported == [("primary", 503)]
    else:
        assert calls == ["primary"]
        assert not retry._account_failures
        assert not reported


async def test_agent_retry_stack_recovers_current_sdk_disconnect(monkeypatch):
    from langchain.agents.middleware import ModelRetryMiddleware

    from src.kernel.config import settings

    monkeypatch.setattr(settings, "LLM_MAX_RETRIES", 1)
    monkeypatch.setattr(settings, "LLM_RETRY_DELAY", 0)
    retry = next(m for m in create_retry_middleware() if isinstance(m, ModelRetryMiddleware))
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx2.RemoteProtocolError("incomplete chunked read")
        return AIMessage(content="Recovered without restarting the Goal")

    result = await retry.awrap_model_call(_Request(object()), handler)
    assert result.content == "Recovered without restarting the Goal"
    assert calls == 2


@pytest.mark.parametrize("empty_attempts", [1, 2])
async def test_agent_event_stream_retries_empty_provider_stream(monkeypatch, empty_attempts):
    """The real stream aggregation error must remain inside the retry stack."""
    from unittest.mock import AsyncMock

    from langchain.agents import create_agent
    from langchain_core.messages import AIMessageChunk, HumanMessage
    from langchain_core.outputs import ChatGenerationChunk
    from langchain_openai import ChatOpenAI
    from langsmith import tracing_context

    from src.infra.llm.openai_chat import LambChatOpenAIChatModel
    from src.infra.llm.quota import QuotaChatMixin
    from src.kernel.config import settings

    monkeypatch.setattr(settings, "LLM_MAX_RETRIES", 1)
    monkeypatch.setattr(settings, "LLM_RETRY_DELAY", 0)
    monkeypatch.setattr(QuotaChatMixin, "_quota_begin", AsyncMock(return_value=None))
    calls = 0

    async def provider_stream(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls > empty_attempts:
            yield ChatGenerationChunk(message=AIMessageChunk(content="Recovered answer"))

    monkeypatch.setattr(ChatOpenAI, "_astream", provider_stream)
    graph = create_agent(
        model=LambChatOpenAIChatModel(model="gpt-test", api_key="test-only"),
        middleware=create_retry_middleware(),
    )
    events = []

    async def consume():
        async for event in graph.astream_events(
            {"messages": [HumanMessage(content="Hello")]}, version="v2"
        ):
            events.append(event)

    with tracing_context(enabled=False):
        if empty_attempts == 2:
            with pytest.raises(ValueError, match="No generations found in stream"):
                await consume()
        else:
            await consume()
            assert any(
                event["event"] == "on_chat_model_stream"
                and event["data"]["chunk"].content == "Recovered answer"
                for event in events
            )
    assert calls == 2


@pytest.mark.parametrize(
    "message",
    ["Concurrency limit exceeded for user, please retry later", "bad response status code 504"],
)
@pytest.mark.parametrize("use_responses_api", [False, True], ids=["chat", "responses"])
async def test_agent_backs_off_after_http_200_stream_errors(
    monkeypatch, message, use_responses_api
):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from langchain.agents import create_agent
    from langchain.agents.middleware import model_retry
    from langchain_core.messages import HumanMessage
    from langsmith import tracing_context

    from src.infra.llm.openai_chat import LambChatOpenAIChatModel
    from src.infra.llm.quota import QuotaChatMixin
    from src.kernel.config import settings

    monkeypatch.setattr(settings, "LLM_MAX_RETRIES", 2)
    monkeypatch.setattr(settings, "LLM_RETRY_DELAY", 1)
    monkeypatch.setattr(QuotaChatMixin, "_quota_begin", AsyncMock(return_value=None))
    sleep = AsyncMock()
    monkeypatch.setattr(model_retry, "asyncio", SimpleNamespace(sleep=sleep))
    calls = 0

    def respond(request):
        nonlocal calls
        assert request.url.path == (
            "/v1/responses" if use_responses_api else "/v1/chat/completions"
        )
        assert sleep.await_count == calls
        calls += 1
        if calls <= 2:
            chunk = {"error": {"message": message, "type": "openai_error"}}
        elif use_responses_api:
            chunk = {
                "type": "response.output_text.delta",
                "item_id": "test-item",
                "output_index": 0,
                "content_index": 0,
                "delta": "Recovered answer",
            }
        else:
            chunk = {
                "id": "test-chunk",
                "model": "gpt-test",
                "choices": [
                    {"index": 0, "delta": {"content": "Recovered answer"}, "finish_reason": "stop"}
                ],
            }
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
        graph = create_agent(
            model=LambChatOpenAIChatModel(
                model="gpt-test",
                api_key="test-only",
                base_url="https://test.invalid/v1",
                http_async_client=client,
                use_responses_api=use_responses_api,
            ),
            middleware=create_retry_middleware(),
        )
        with tracing_context(enabled=False):
            events = [
                event
                async for event in graph.astream_events(
                    {"messages": [HumanMessage(content="Hello")]}, version="v2"
                )
            ]

    assert calls == 3
    first_delay, second_delay = [call.args[0] for call in sleep.await_args_list]
    assert 0 < first_delay < second_delay
    assert any(
        event["event"] == "on_chat_model_stream"
        and event["data"]["chunk"].text == "Recovered answer"
        for event in events
    )


async def test_fallback_runs_when_primary_raises_non_retryable_error() -> None:
    primary_model = object()
    fallback_model = object()
    middleware = ModelFallbackMiddleware(fallback_model="openai/fallback-model")
    middleware._fallback_llm = fallback_model

    async def handler(request):
        if request.model is primary_model:
            raise ValueError("bad request payload")
        return AIMessage(content="fallback answer")

    result = await middleware.awrap_model_call(_Request(primary_model), handler)

    assert result.content == "fallback answer"


async def test_fallback_runs_when_primary_raises_authentication_error() -> None:
    """回归守卫：上游 401（oaifree Invalid token）必须换兜底模型重放，
    绝不让裸 401 冒泡成用户可见错误（2026-08-26 生产事故场景）。"""
    import httpx
    import openai

    primary_model = object()
    fallback_model = object()
    middleware = ModelFallbackMiddleware(fallback_model="openai/fallback-model")
    middleware._fallback_llm = fallback_model

    response = httpx.Response(status_code=401, request=httpx.Request("POST", "http://test/v1/chat"))
    body = {"error": {"code": "", "message": "Invalid token", "type": "new_api_error"}}

    async def handler(request):
        if request.model is primary_model:
            raise openai.AuthenticationError(
                "Error code: 401 - Invalid token", response=response, body=body
            )
        return AIMessage(content="fallback answer")

    result = await middleware.awrap_model_call(_Request(primary_model), handler)

    assert result.content == "fallback answer"


@pytest.mark.parametrize("status", [401, 403])
async def test_fallback_auth_failures_have_a_stable_countable_reason(status, caplog):
    primary_model = object()
    fallback_model = object()
    middleware = ModelFallbackMiddleware(fallback_model="glm-fallback")
    middleware._fallback_llm = fallback_model

    async def handler(request):
        if request.model is primary_model:
            response = httpx.Response(status, request=httpx.Request("POST", "https://model.test"))
            raise httpx.HTTPStatusError(
                "Invalid token", request=response.request, response=response
            )
        return AIMessage(content="fallback answer")

    result = await middleware.awrap_model_call(_Request(primary_model), handler)

    assert result.content == "fallback answer"
    records = [
        record.getMessage()
        for record in caplog.records
        if "Primary model failed" in record.getMessage()
    ]
    assert len(records) == 1
    assert "reason=auth" in records[0]


async def test_fallback_runs_when_primary_returns_empty_content() -> None:
    primary_model = object()
    fallback_model = object()
    middleware = ModelFallbackMiddleware(fallback_model="openai/fallback-model")
    middleware._fallback_llm = fallback_model

    async def handler(request):
        if request.model is primary_model:
            return AIMessage(content="")
        return AIMessage(content="fallback answer")

    result = await middleware.awrap_model_call(_Request(primary_model), handler)

    assert result.content == "fallback answer"


async def test_fallback_runs_when_primary_returns_truncated_content() -> None:
    primary_model = object()
    fallback_model = object()
    middleware = ModelFallbackMiddleware(fallback_model="openai/fallback-model")
    middleware._fallback_llm = fallback_model

    async def handler(request):
        if request.model is primary_model:
            return AIMessage(
                content="Here is the result:",
                response_metadata={"stop_reason": "max_tokens"},
            )
        return AIMessage(content="fallback answer")

    result = await middleware.awrap_model_call(_Request(primary_model), handler)

    assert result.content == "fallback answer"


async def test_empty_content_retry_exhausted_returns_last_response_without_raise() -> None:
    """重试耗尽仍空最终消息时返回最后响应，不上抛。

    中间件层没有「用户是否已通过流式拿到正文」的视野：2026-09-05 13:50 生产
    4 例，上游流式已把完整答案交付（message:chunk + done 之后）但最终聚合
    AIMessage 为空，此处上抛会在 done 后追加 error、把成功 run 标成失败，
    还触发 210K input 的重试/降级重复烧钱。「零正文」的终态判定权在
    executor 层（按真实 message:chunk 事件判定，见
    tests/infra/task/test_executor_no_output_guard.py）。
    """
    middleware = EmptyContentRetryMiddleware(max_retries=1, retry_delay=0)
    calls = 0

    async def handler(_request):
        nonlocal calls
        calls += 1
        return AIMessage(content="", additional_kwargs={"reasoning_content": "长篇思考"})

    result = await middleware.awrap_model_call(None, handler)

    assert result.content == ""
    assert calls == 2


async def test_truncated_content_exhausted_still_returns_last_response() -> None:
    """截断启发式命中的半截回答不上抛：部分内容已流出，保留给用户。"""
    middleware = EmptyContentRetryMiddleware(max_retries=1, retry_delay=0)

    async def handler(_request):
        return AIMessage(
            content="半截回答：",
            response_metadata={"stop_reason": "max_tokens"},
        )

    result = await middleware.awrap_model_call(None, handler)

    assert result.content == "半截回答："


@pytest.mark.parametrize(
    "metadata",
    [
        {"stop_reason": "max_tokens"},
        {"finish_reason": "length"},
        {"incomplete_details": {"reason": "max_output_tokens"}},
    ],
)
@pytest.mark.parametrize(
    "content", ["Partial answer", [{"type": "thinking", "thinking": "budget exhausted"}]]
)
async def test_output_limit_preserves_response_without_identical_retries(metadata, content):
    middleware = EmptyContentRetryMiddleware(max_retries=3, retry_delay=0)
    message = AIMessage(content=content, response_metadata=metadata)
    calls = 0

    async def handler(_request):
        nonlocal calls
        calls += 1
        return message

    assert await middleware.awrap_model_call(None, handler) is message
    assert calls == 1


@pytest.mark.parametrize(
    "metadata",
    [
        {"finish_reason": "length"},
        {"incomplete_details": {"reason": "max_output_tokens"}},
    ],
)
async def test_output_limit_still_allows_configured_model_fallback(metadata):
    primary, fallback = object(), object()
    middleware = ModelFallbackMiddleware(fallback_model="openai/fallback-model")
    middleware._fallback_llm = fallback

    async def handler(request):
        return (
            AIMessage(content="Partial answer", response_metadata=metadata)
            if request.model is primary
            else AIMessage(content="fallback answer")
        )

    result = await middleware.awrap_model_call(_Request(primary), handler)
    assert result.content == "fallback answer"


async def test_heuristic_connection_truncation_still_retries():
    middleware = EmptyContentRetryMiddleware(max_retries=1, retry_delay=0)
    calls = 0

    async def handler(_request):
        nonlocal calls
        calls += 1
        return AIMessage(content="Unfinished answer:" if calls == 1 else "Complete answer.")

    result = await middleware.awrap_model_call(None, handler)
    assert result.content == "Complete answer."
    assert calls == 2


async def test_tool_call_only_response_returns_without_raise() -> None:
    """只有 tool_calls 的响应是正常中间态，不算空、立即返回。"""
    middleware = EmptyContentRetryMiddleware(max_retries=1, retry_delay=0)
    message = AIMessage(
        content="",
        tool_calls=[{"name": "web_search", "args": {"q": "news"}, "id": "call-1"}],
    )

    async def handler(_request):
        return message

    result = await middleware.awrap_model_call(None, handler)

    assert result is message


async def test_fallback_empty_final_message_returns_response_without_raise() -> None:
    """兜底模型的最终消息为空时返回该响应，不上抛（同上：流式可能已交付）。"""
    primary_model = object()
    fallback_model = object()
    middleware = ModelFallbackMiddleware(fallback_model="openai/fallback-model")
    middleware._fallback_llm = fallback_model

    async def handler(request):
        if request.model is primary_model:
            return AIMessage(content="")
        return AIMessage(content="", additional_kwargs={"reasoning_content": "兜底也在思考"})

    result = await middleware.awrap_model_call(_Request(primary_model), handler)

    assert result.content == ""


async def test_fallback_model_is_created_without_thinking(monkeypatch) -> None:
    """issue #781：栈带 thinking 配置时 fallback LLM 也不得继承。

    跨模型重放历史时，thinking 模式要求 assistant 轮回传 reasoning 块
    （reasoning_content / reasoning_text，字段名随端点而异），而历史由主模型
    产生、不含该字段——硅基流动系端点直接 400。fallback 语义求稳，显式以
    thinking=None 创建即不触发回传校验。"""
    calls = []
    fallback_model = object()
    stack = create_retry_middleware(fallback_model="openai/fallback-model")
    middleware = next(m for m in stack if isinstance(m, ModelFallbackMiddleware))

    async def fake_get_model(**kwargs):
        calls.append(kwargs)
        return fallback_model

    monkeypatch.setattr("src.infra.llm.client.LLMClient.get_model", fake_get_model)

    result = await middleware._get_fallback_llm()

    assert result is fallback_model
    assert calls == [{"model": "openai/fallback-model", "thinking": None}]


def test_is_retryable_error_recognizes_asyncio_timeout() -> None:
    """A bare asyncio.TimeoutError (e.g. from wait_for) must be retryable."""
    import asyncio

    from src.infra.agent.middleware.retry import _is_retryable_error

    assert _is_retryable_error(asyncio.TimeoutError()) is True


@pytest.mark.parametrize(
    "error_type",
    [httpx.ConnectTimeout, httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout],
)
def test_is_retryable_error_recognizes_every_httpx_timeout(error_type) -> None:
    from src.infra.agent.middleware.retry import _is_retryable_error

    assert _is_retryable_error(error_type("timed out")) is True


def test_retry_stack_does_not_bound_the_complete_streaming_call(monkeypatch) -> None:
    from src.infra.agent.middleware.retry import create_retry_middleware

    monkeypatch.setattr("src.kernel.config.settings.LLM_MAX_RETRIES", 3)

    middleware = create_retry_middleware()

    assert [type(item).__name__ for item in middleware] == [
        "DeadAttachmentFilterMiddleware",
        "HistoricalImageCapMiddleware",
        "ModelRetryMiddleware",
        "EmptyContentRetryMiddleware",
        "UniqueResponseIdMiddleware",
    ]


async def test_official_model_retry_middleware_retries_first_event_timeout(
    monkeypatch,
) -> None:
    from src.infra.agent.middleware.retry import create_retry_middleware

    monkeypatch.setattr("src.kernel.config.settings.LLM_MAX_RETRIES", 3)
    monkeypatch.setattr("src.kernel.config.settings.LLM_RETRY_DELAY", 0)
    retry = create_retry_middleware()[2]
    calls = 0

    async def handler(_request):
        nonlocal calls
        calls += 1
        if calls <= 3:
            raise TimeoutError("model stream produced no first event")
        return AIMessage(content="ok")

    result = await retry.awrap_model_call(None, handler)

    assert result.content == "ok"
    assert calls == 4


def test_retry_stack_leads_with_dead_attachment_filter() -> None:
    """Dead attachment filtering must wrap every model call (outermost layer)."""
    from src.infra.agent.middleware.dead_attachment import DeadAttachmentFilterMiddleware
    from src.infra.agent.middleware.retry import create_retry_middleware

    stack = create_retry_middleware(fallback_model="glm-5.3")

    assert isinstance(stack[0], DeadAttachmentFilterMiddleware)


async def test_rate_limit_fallback_logs_safe_model_and_channel_diagnostics(monkeypatch, caplog):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        "src.agents.core.node_utils.resolve_model_image_url_mode", AsyncMock(return_value="url")
    )
    primary = SimpleNamespace(
        model_name="claude-primary",
        quota_provider="anthropic-proxy",
        quota_model_config_id="channel-primary",
        _llm_type="anthropic-chat",
    )
    backup = object()
    middleware = ModelFallbackMiddleware(fallback_model="backup")
    middleware._fallback_llm = backup
    request = httpx.Request(
        "POST",
        "https://private.invalid/v1/messages?api_key=query-secret",
        headers={"Authorization": "Bearer header-secret"},
    )
    error = httpx.HTTPStatusError(
        "1302 account-secret body-secret query-secret header-secret",
        request=request,
        response=httpx.Response(429, request=request),
    )

    async def handler(call):
        if call.model is primary:
            raise error
        return AIMessage(content="fallback answer")

    result = await middleware.awrap_model_call(_Request(primary), handler)

    assert result.content == "fallback answer"
    assert "model=claude-primary" in caplog.text
    assert "model_config_id=channel-primary" in caplog.text
    assert "provider=anthropic-proxy" in caplog.text
    assert "protocol=anthropic-chat" in caplog.text
    assert "status=429" in caplog.text
    assert "reason=rate_limit" in caplog.text
    for secret in (
        "private.invalid",
        "query-secret",
        "header-secret",
        "body-secret",
        "account-secret",
    ):
        assert secret not in caplog.text


async def test_failed_fallback_does_not_log_raw_upstream_error(monkeypatch, caplog):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        "src.agents.core.node_utils.resolve_model_image_url_mode", AsyncMock(return_value="url")
    )
    primary, backup = object(), object()
    middleware = ModelFallbackMiddleware(fallback_model="backup")
    middleware._fallback_llm = backup

    async def handler(call):
        if call.model is primary:
            raise TimeoutError("primary-key-secret")
        raise ValueError("fallback-key-secret https://private.invalid?key=secret")

    with pytest.raises(ValueError):
        await middleware.awrap_model_call(_Request(primary), handler)

    assert "Fallback model backup also failed" in caplog.text
    assert "ValueError" in caplog.text
    assert "primary-key-secret" not in caplog.text
    assert "fallback-key-secret" not in caplog.text
    assert "private.invalid" not in caplog.text
