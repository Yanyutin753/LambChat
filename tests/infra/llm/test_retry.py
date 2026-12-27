from __future__ import annotations

import logging

import anthropic
import httpx
import httpx2
import openai as openai_module
import pytest

from src.infra.llm.retry import (
    ainvoke_with_retry,
    is_auth_model_error,
    is_rate_limit_model_error,
    is_retryable_model_error,
    model_failure_reason,
)
from src.kernel.errors import AppError, ErrorCode


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        ("Concurrency limit exceeded for user, please retry later", "rate_limit"),
        ("bad response status code 504 (request id: test)", "transient"),
        ("504 Gateway Time-out", "transient"),
        ("bad response status code 5040", "error"),
        ("Invalid API key", "error"),
    ],
)
def test_openai_stream_error_preserves_retry_and_rate_limit_distinction(message, reason):
    error = openai_module.APIError(
        message,
        request=httpx2.Request("POST", "https://model.invalid"),
        body={"type": "openai_error", "message": message},
    )
    wrapped = RuntimeError("model call failed")
    wrapped.__cause__ = error

    assert is_retryable_model_error(wrapped) is (reason != "error")
    assert is_rate_limit_model_error(wrapped) is (reason == "rate_limit")
    assert model_failure_reason(wrapped) == reason


@pytest.mark.parametrize("error_type", [httpx2.RemoteProtocolError, httpx2.ReadTimeout])
async def test_current_sdk_transport_disconnect_is_retried(error_type):
    model = _Model([error_type("incomplete upstream response")])
    assert await ainvoke_with_retry(model, "prompt", max_retries=1, retry_delay=0) == "ok"
    assert model.calls == 2


@pytest.mark.parametrize("status", [401, 403, 408, 429, 503])
def test_current_sdk_http_status_keeps_auth_and_transient_boundaries(status):
    request = httpx2.Request("POST", "https://model.invalid")
    error = httpx2.HTTPStatusError(
        "upstream", request=request, response=httpx2.Response(status, request=request)
    )
    assert is_auth_model_error(error) is (status in (401, 403))
    assert is_retryable_model_error(error) is (status in (408, 429, 503))


def _openai_status_error(error_cls, status_code: int):

    response = httpx.Response(
        status_code=status_code, request=httpx.Request("POST", "http://test/v1/chat")
    )
    body = {"error": {"message": "Invalid token", "type": "new_api_error"}}
    return error_cls(f"Error code: {status_code} - {body}", response=response, body=body)


def _anthropic_status_error(error_cls, status_code: int):

    response = httpx.Response(
        status_code=status_code, request=httpx.Request("POST", "http://test/v1/messages")
    )
    body = {
        "type": "error",
        "error": {"type": "authentication_error", "message": "invalid x-api-key"},
    }
    return error_cls(f"Error code: {status_code} - {body}", response=response, body=body)


class _Model:
    def __init__(self, failures: list[Exception], result: object = "ok") -> None:
        self.failures = failures
        self.result = result
        self.calls = 0

    async def ainvoke(self, prompt, **kwargs):
        del prompt, kwargs
        self.calls += 1
        if self.failures:
            raise self.failures.pop(0)
        return self.result


@pytest.mark.parametrize("provider", ["anthropic", "openai"])
async def test_new_api_file_404_is_not_a_transient_500_or_an_auth_failure(provider):
    error = {
        "type": "new_api_error",
        "message": "error getting file type: failed to download file, status code: 404 (request id: private-id)",
    }
    response = httpx2.Response(500, request=httpx2.Request("POST", "https://gateway.invalid"))
    if provider == "anthropic":
        cause = anthropic.InternalServerError("gateway", response=response, body={"error": error})
    else:
        cause = openai_module.InternalServerError("gateway", response=response, body=error)
    wrapped = RuntimeError("model request failed")
    wrapped.__cause__ = cause
    assert not is_retryable_model_error(wrapped)
    model = _Model([wrapped])
    with pytest.raises(AppError) as raised:
        await ainvoke_with_retry(model, "question", max_retries=2, retry_delay=0)
    assert raised.value.error_code is ErrorCode.FILE_READ_FAILED
    assert "private-id" not in raised.value.display_message
    assert model.calls == 1


@pytest.mark.parametrize(
    "kind,message",
    [
        ("new_api_error", "error getting file type: failed to download file, status code: 503"),
        ("new_api_error", "error getting file type: failed to download file, status code: 4040"),
        ("new_api_error", "upstream model not found, status code: 404"),
        ("server_error", "error getting file type: failed to download file, status code: 404"),
    ],
)
def test_other_gateway_failures_keep_their_500_retry_policy(kind, message):
    exc = anthropic.InternalServerError(
        message,
        response=httpx2.Response(500, request=httpx2.Request("POST", "https://gateway.invalid")),
        body={"error": {"type": kind, "message": message}},
    )
    assert is_retryable_model_error(exc)


async def test_fallback_keeps_handoff_tool_binding(monkeypatch):
    from langchain_core.messages import AIMessage

    class RoutingModel(_Model):
        bound = False

        def bind_tools(self, tools):
            self.bound = bool(tools)
            return self

        async def ainvoke(self, prompt, **kwargs):
            assert self.bound
            return await super().ainvoke(prompt, **kwargs)

    primary = RoutingModel([httpx.ReadTimeout("unavailable")])
    fallback = RoutingModel(
        [],
        AIMessage(
            content="",
            tool_calls=[{"name": "handoff_to_search", "args": {}, "id": "route-1"}],
        ),
    )
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        "src.infra.llm.client.LLMClient.get_model", AsyncMock(return_value=fallback)
    )
    response = await ainvoke_with_retry(
        primary,
        "Please check current information",
        max_retries=0,
        fallback_model="fallback",
        tools=[
            {
                "name": "handoff_to_search",
                "description": "Handoff",
                "parameters": {"type": "object", "properties": {}},
            }
        ],
    )
    assert response.tool_calls[0]["name"] == "handoff_to_search"


async def test_ainvoke_retries_three_times_after_initial_timeout() -> None:
    model = _Model([httpx.ReadTimeout("secret-url") for _ in range(3)])

    result = await ainvoke_with_retry(model, "prompt", max_retries=3, retry_delay=0)

    assert result == "ok"
    assert model.calls == 4


async def test_ainvoke_does_not_retry_permanent_error() -> None:
    model = _Model([ValueError("bad request")])

    with pytest.raises(ValueError, match="bad request"):
        await ainvoke_with_retry(model, "prompt", max_retries=3, retry_delay=0)

    assert model.calls == 1


def test_retryable_error_follows_wrapped_timeout_cause() -> None:
    try:
        try:
            raise httpx.ConnectTimeout("provider secret")
        except httpx.ConnectTimeout as exc:
            raise RuntimeError("wrapper secret") from exc
    except RuntimeError as wrapped:
        assert is_retryable_model_error(wrapped) is True


async def test_retry_log_does_not_include_exception_text(caplog) -> None:
    model = _Model([httpx.ReadTimeout("https://secret.example/api?key=abc")])

    with caplog.at_level(logging.WARNING):
        await ainvoke_with_retry(
            model,
            "prompt",
            max_retries=1,
            retry_delay=0,
            operation="session-title",
        )

    assert "ReadTimeout" in caplog.text
    assert "session-title" in caplog.text
    assert "secret.example" not in caplog.text
    assert "key=abc" not in caplog.text


def test_auth_error_detects_openai_401() -> None:
    import openai

    exc = _openai_status_error(openai.AuthenticationError, 401)

    assert is_auth_model_error(exc) is True
    # 401 不是同模型可重试错误：重试同一把 key 没有意义
    assert is_retryable_model_error(exc) is False


def test_auth_error_detects_openai_403() -> None:
    import openai

    exc = _openai_status_error(openai.PermissionDeniedError, 403)

    assert is_auth_model_error(exc) is True


def test_auth_error_detects_anthropic_401() -> None:
    import anthropic

    exc = _anthropic_status_error(anthropic.AuthenticationError, 401)

    assert is_auth_model_error(exc) is True
    assert is_retryable_model_error(exc) is False


def test_auth_error_follows_wrapped_exception_chain() -> None:
    import openai

    inner = _openai_status_error(openai.AuthenticationError, 401)
    try:
        try:
            raise inner
        except openai.AuthenticationError as exc:
            raise RuntimeError("summary call failed") from exc
    except RuntimeError as wrapped:
        assert is_auth_model_error(wrapped) is True


def test_auth_error_detects_proxy_rewritten_message() -> None:
    # 部分中转把上游 401 重写成普通异常，仅保留 "Error code: 401 - ..." 文案
    exc = ValueError("Error code: 401 - {'error': {'message': 'Invalid token'}}")

    assert is_auth_model_error(exc) is True


@pytest.mark.parametrize(
    "exc",
    [
        _openai_status_error(openai_module.RateLimitError, 429),
        _openai_status_error(openai_module.InternalServerError, 500),
        ValueError("Error code: 429 - rate limited"),
        ValueError("boom"),
        httpx.ConnectTimeout("connection reset"),
    ],
    ids=["rate-limit-429", "server-error-500", "429-message", "generic", "transport"],
)
def test_auth_error_ignores_non_auth_failures(exc) -> None:
    assert is_auth_model_error(exc) is False


@pytest.mark.parametrize("status", [408, 409, 429, 500, 502, 503, 504])
def test_retryable_http_status_is_protocol_independent(status):
    response = httpx.Response(status, request=httpx.Request("POST", "https://model.invalid"))
    assert is_retryable_model_error(
        httpx.HTTPStatusError("upstream", request=response.request, response=response)
    )


async def test_direct_call_switches_to_fallback_after_primary_retries(monkeypatch):
    from src.infra.llm.client import LLMClient

    primary = _Model([TimeoutError()] * 2)
    backup = _Model([], result="backup answer")

    async def get_model(**kwargs):
        assert kwargs["model"] == "backup-model"
        assert kwargs["thinking"] is None
        return backup

    monkeypatch.setattr(LLMClient, "get_model", get_model)
    assert (
        await ainvoke_with_retry(
            primary,
            "prompt",
            max_retries=1,
            retry_delay=0,
            fallback_model="backup-model",
            thinking={"type": "enabled"},
        )
        == "backup answer"
    )
    assert primary.calls == 2


async def test_direct_call_switches_auth_failure_without_retrying_same_key(monkeypatch):
    from src.infra.llm.client import LLMClient

    primary = _Model([_openai_status_error(openai_module.AuthenticationError, 401)])

    async def get_model(**kwargs):
        return _Model([], result="backup answer")

    monkeypatch.setattr(LLMClient, "get_model", get_model)
    assert (
        await ainvoke_with_retry(
            primary, "prompt", max_retries=3, retry_delay=0, fallback_model="backup-model"
        )
        == "backup answer"
    )
    assert primary.calls == 1


async def test_streamed_output_is_not_replayed_on_later_failure():
    class StreamingModel(_Model):
        async def ainvoke(self, prompt, **kwargs):
            self.calls += 1
            for callback in kwargs["config"]["callbacks"]:
                await callback.on_llm_new_token("already delivered", run_id=None)
            raise TimeoutError("stream interrupted")

    model = StreamingModel([])
    with pytest.raises(TimeoutError):
        await ainvoke_with_retry(
            model, "prompt", max_retries=3, retry_delay=0, fallback_model="backup-model", config={}
        )
    assert model.calls == 1


async def test_empty_answer_retries_before_fallback(monkeypatch):
    from langchain_core.messages import AIMessage

    from src.infra.llm.client import LLMClient

    primary = _Model([], result=AIMessage(content=""))

    async def get_model(**kwargs):
        return _Model([], result=AIMessage(content="backup answer"))

    monkeypatch.setattr(LLMClient, "get_model", get_model)
    result = await ainvoke_with_retry(
        primary, "prompt", max_retries=1, retry_delay=0, fallback_model="backup-model"
    )
    assert result.content == "backup answer"
    assert primary.calls == 2


async def test_cancelled_direct_call_never_retries_or_falls_back():
    import asyncio

    model = _Model([asyncio.CancelledError()])
    with pytest.raises(asyncio.CancelledError):
        await ainvoke_with_retry(
            model, "prompt", max_retries=3, retry_delay=0, fallback_model="backup"
        )
    assert model.calls == 1


async def test_failed_fallback_has_bounded_retries_and_never_cycles(monkeypatch):
    from src.infra.llm.client import LLMClient

    primary = _Model([TimeoutError()] * 2)
    fallback = _Model([TimeoutError()] * 2)

    async def get_model(**kwargs):
        return fallback

    monkeypatch.setattr(LLMClient, "get_model", get_model)
    with pytest.raises(TimeoutError):
        await ainvoke_with_retry(
            primary, "prompt", max_retries=1, retry_delay=0, fallback_model="backup"
        )
    assert primary.calls == fallback.calls == 2


async def test_existing_callbacks_and_call_metadata_survive_retries():
    from langchain_core.callbacks import AsyncCallbackHandler

    callback = AsyncCallbackHandler()
    original = {
        "callbacks": [callback],
        "metadata": {"task": "one"},
        "configurable": {"thread_id": "session"},
    }

    class RecordingModel(_Model):
        async def ainvoke(self, prompt, **kwargs):
            assert callback in kwargs["config"]["callbacks"]
            assert kwargs["config"]["metadata"]["task"] == "one"
            assert kwargs["config"]["configurable"]["thread_id"] == "session"
            return await super().ainvoke(prompt, **kwargs)

    model = RecordingModel([TimeoutError()])
    assert (
        await ainvoke_with_retry(model, "prompt", max_retries=1, retry_delay=0, config=original)
        == "ok"
    )
    assert original["callbacks"] == [callback]


async def test_direct_retry_preserves_simple_ainvoke_interface_without_config():
    class SimpleModel:
        async def ainvoke(self, prompt):
            return "answer"

    assert await ainvoke_with_retry(SimpleModel(), "question") == "answer"


async def test_auxiliary_rate_limit_retry_logs_safe_model_channel_and_reason(caplog):
    import anthropic

    request = httpx.Request(
        "POST",
        "https://private.invalid/v1/messages?key=query-secret",
        headers={"Authorization": "Bearer header-secret"},
    )
    error = anthropic.RateLimitError(
        "body-secret account-secret",
        response=httpx.Response(429, request=request),
        body={"error": {"type": "1302", "message": "body-secret account-secret"}},
    )
    model = _Model([error])
    model.model = "claude-title"
    model.quota_provider = "anthropic-proxy"
    model.quota_model_config_id = "title-channel"
    model._llm_type = "anthropic-chat"

    result = await ainvoke_with_retry(
        model, "private user prompt", operation="recommend-questions", max_retries=1, retry_delay=0
    )

    assert result == "ok"
    assert model.calls == 2
    assert "recommend-questions" in caplog.text
    assert "model=claude-title" in caplog.text
    assert "model_config_id=title-channel" in caplog.text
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
        "private user prompt",
    ):
        assert secret not in caplog.text


async def test_auxiliary_fallback_logs_primary_identity_and_failure_reason(monkeypatch, caplog):
    from unittest.mock import AsyncMock

    primary = _Model([_openai_status_error(openai_module.RateLimitError, 429)])
    primary.model_name = "primary-model"
    primary._llm_type = "openai-chat"
    primary.quota_provider = "openai-proxy"
    primary.quota_model_config_id = "primary-channel"
    monkeypatch.setattr(
        "src.infra.llm.client.LLMClient.get_model", AsyncMock(return_value=_Model([]))
    )

    assert (
        await ainvoke_with_retry(
            primary, "prompt", max_retries=0, operation="auxiliary", fallback_model="backup"
        )
        == "ok"
    )

    assert "model=primary-model" in caplog.text
    assert "model_config_id=primary-channel" in caplog.text
    assert "provider=openai-proxy" in caplog.text
    assert "protocol=openai-chat" in caplog.text
    assert "status=429" in caplog.text
    assert "reason=rate_limit" in caplog.text
    assert "backup" in caplog.text
