"""Repeated credential/billing failures should go directly to the configured fallback."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import AIMessage
from pydantic import SecretStr

from src.infra.agent.middleware.retry import ModelFallbackMiddleware


class Request:
    def __init__(self, model):
        self.model = model

    def override(self, **kwargs):
        return Request(kwargs.get("model", self.model))


@pytest.mark.parametrize(
    "status,expected_primary", [(401, 2), (402, 2), (429, 2), (500, 2), (503, 2)]
)
async def test_account_failures_cool_down_across_middleware_instances(
    monkeypatch, status, expected_primary
):
    primary = SimpleNamespace(
        quota_model_config_id=str(uuid4()),
        openai_api_key=SecretStr("key-one"),
        model_name="primary",
    )
    fallback = SimpleNamespace(model_name="fallback")
    calls = []

    async def handler(request):
        calls.append(request.model)
        if request.model is primary:
            r = httpx.Response(status, request=httpx.Request("POST", "https://unit.invalid/chat"))
            raise httpx.HTTPStatusError("account unavailable", request=r.request, response=r)
        return AIMessage(content="fallback answer")

    async def direct(self, request, wrapped):
        return await wrapped(request)

    monkeypatch.setattr(ModelFallbackMiddleware, "_schedule_prewarm", lambda self: None)
    monkeypatch.setattr(
        ModelFallbackMiddleware, "_get_fallback_llm", AsyncMock(return_value=fallback)
    )
    monkeypatch.setattr(ModelFallbackMiddleware, "_with_fallback_image_mode", direct)
    for _ in range(3):
        result = await ModelFallbackMiddleware(fallback_model="fallback").awrap_model_call(
            Request(primary), handler
        )
        assert result.content == "fallback answer"

    assert sum(m is primary for m in calls) == expected_primary
    assert sum(m is fallback for m in calls) == 3

    if status == 402:
        primary.openai_api_key = SecretStr("replacement-key")
        await ModelFallbackMiddleware(fallback_model="fallback").awrap_model_call(
            Request(primary), handler
        )
        assert sum(m is primary for m in calls) == 3
    elif status == 401:
        from src.infra.agent.middleware import retry

        now = retry.monotonic()
        monkeypatch.setattr(retry, "monotonic", lambda: now + 601)
        await ModelFallbackMiddleware(fallback_model="fallback").awrap_model_call(
            Request(primary), handler
        )
        assert sum(m is primary for m in calls) == 3


def _status_error(status: int) -> httpx.HTTPStatusError:
    response = httpx.Response(status, request=httpx.Request("POST", "https://unit.invalid/chat"))
    return httpx.HTTPStatusError(
        "upstream unavailable", request=response.request, response=response
    )


def _breaker_env(monkeypatch, outcomes: list[str]):
    """A primary whose successive calls follow `outcomes` (429/500/ok/timeout)."""
    primary = SimpleNamespace(
        quota_model_config_id=str(uuid4()),
        openai_api_key=SecretStr("key-one"),
        model_name="primary",
    )
    fallback = SimpleNamespace(model_name="fallback")
    calls: list[object] = []
    script = iter(outcomes)

    async def handler(request):
        calls.append(request.model)
        if request.model is not fallback:
            outcome = next(script)
            if outcome == "timeout":
                raise TimeoutError("upstream timed out")
            if outcome != "ok":
                raise _status_error(int(outcome))
            return AIMessage(content="primary answer")
        return AIMessage(content="fallback answer")

    async def direct(self, request, wrapped):
        return await wrapped(request)

    monkeypatch.setattr(ModelFallbackMiddleware, "_schedule_prewarm", lambda self: None)
    monkeypatch.setattr(
        ModelFallbackMiddleware, "_get_fallback_llm", AsyncMock(return_value=fallback)
    )
    monkeypatch.setattr(ModelFallbackMiddleware, "_with_fallback_image_mode", direct)

    async def call():
        return await ModelFallbackMiddleware(fallback_model="fallback").awrap_model_call(
            Request(primary), handler
        )

    def primary_hits() -> int:
        return sum(model is primary for model in calls)

    return call, primary_hits


async def test_transient_cooldown_is_short_and_backs_off_while_probes_keep_failing(
    monkeypatch,
):
    from src.infra.agent.middleware import retry

    clock = {"now": retry.monotonic()}
    monkeypatch.setattr(retry, "monotonic", lambda: clock["now"])
    call, primary_hits = _breaker_env(monkeypatch, ["429"] * 10)

    for _ in range(3):
        await call()
    assert primary_hits() == 2  # tripped by the second 429; the third call was free
    clock["now"] += 30
    await call()
    assert primary_hits() == 2  # still inside the 60s cooldown
    clock["now"] += 31
    await call()
    assert primary_hits() == 3  # half-open probe; it failed, so the next cooldown doubles
    clock["now"] += 61
    await call()
    assert primary_hits() == 3  # inside the 120s cooldown
    clock["now"] += 60
    await call()
    assert primary_hits() == 4  # next probe


async def test_success_clears_the_streak_and_unrelated_errors_do_not_count(monkeypatch):
    call, primary_hits = _breaker_env(monkeypatch, ["429", "ok", "429", "timeout", "429", "ok"])

    for _ in range(5):
        await call()
    assert primary_hits() == 5  # one 429, a success, then a 429 that only restarts the streak
    await call()
    assert primary_hits() == 5  # timeout kept the streak alive: second 429 tripped it


async def test_cooldown_skip_logs_the_original_failure_instead_of_invalid_output(
    monkeypatch, caplog
):
    call, _ = _breaker_env(monkeypatch, ["429"] * 5)

    with caplog.at_level("WARNING", logger="src.infra.agent.middleware.retry"):
        for _ in range(3):
            await call()

    skipped = [m for m in caplog.messages if "Primary model skipped" in m]
    assert len(skipped) == 1
    assert "account_failure_cooldown failures=2" in skipped[0]
    assert "status=429 reason=rate_limit error_type=HTTPStatusError" in skipped[0]
    assert not any("account_failure_cooldown (model=" in m for m in caplog.messages)
