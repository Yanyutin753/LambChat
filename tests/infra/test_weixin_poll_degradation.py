"""weixin 轮询循环：连续失败不再每轮刷屏，持久故障降级为低频重试（issue #1343）。"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from src.infra.channel.weixin import channel as channel_module
from src.infra.channel.weixin.channel import WeixinChannel

TOKEN = "b0t-t0ken-that-must-not-leak-0123456789"
LOGGER_NAME = "src.infra.channel.weixin.channel"


def _channel() -> WeixinChannel:
    from src.kernel.schemas.weixin import WeixinConfig

    return WeixinChannel(
        WeixinConfig(user_id="u1", instance_id="i1", bot_token=TOKEN, enabled=True)
    )


async def _consume(monkeypatch: pytest.MonkeyPatch, failures: int, error: Exception) -> list[float]:
    """Drive ``_consume_loop`` through ``failures`` failures and one success."""
    channel = _channel()
    channel._running = True
    sleeps: list[float] = []
    attempts = 0

    async def consume_once(*_args: Any, **_kwargs: Any) -> bool:
        nonlocal attempts
        attempts += 1
        if attempts <= failures:
            raise error
        channel._running = False
        return False

    async def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(channel, "_check_poll_owner", _noop)
    monkeypatch.setattr(channel, "_consume_once", consume_once)
    monkeypatch.setattr(channel_module, "_backoff_sleep", record_sleep)
    await channel._consume_loop()
    return sleeps


async def _noop() -> None:
    return None


async def test_persistent_poll_failure_degrades_to_slow_retry_and_alerts_once(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        sleeps = await _consume(
            monkeypatch,
            failures=8,
            error=RuntimeError("weixin ilink /getupdates failed: session timeout"),
        )

    assert sleeps == [5, 10, 20, 40, 60, 900, 900, 900]
    records = [record for record in caplog.records if record.name == LOGGER_NAME]
    errors = [record for record in records if record.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "failed 5 times in a row" in errors[0].getMessage()
    assert "session timeout" in errors[0].getMessage()
    # One WARNING for the first failure, then one per slow attempt; none for attempts 2-4.
    assert [record.levelno for record in records].count(logging.WARNING) == 4


async def test_transient_poll_failure_logs_only_the_first_attempt(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        sleeps = await _consume(monkeypatch, failures=2, error=RuntimeError("boom"))

    assert sleeps == [5, 10]
    records = [record for record in caplog.records if record.name == LOGGER_NAME]
    assert [(record.levelno, record.getMessage()) for record in records] == [
        (logging.WARNING, "weixin poll error (user u1): RuntimeError: boom")
    ]


async def test_poll_error_detail_redacts_the_bot_token(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        await _consume(monkeypatch, failures=1, error=RuntimeError(f"rejected {TOKEN}"))

    messages = [record.getMessage() for record in caplog.records]
    assert any("<redacted>" in message for message in messages)
    assert not any(TOKEN in message for message in messages)


async def test_recovered_poll_reports_how_long_it_was_down(monkeypatch, caplog):
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        await _consume(monkeypatch, failures=1, error=RuntimeError("boom"))

    assert any(
        "recovered after 1 consecutive failure" in record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO
    )
