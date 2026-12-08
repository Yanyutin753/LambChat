"""重复告警限频过滤器测试（LangSmith 429 额度耗尽曾每秒刷屏数百条）。"""

from __future__ import annotations

import logging

from src.infra.logging.filter import KeywordRateLimitFilter


def _record(message: str) -> logging.LogRecord:
    return logging.LogRecord(
        name="langsmith.client",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg=message,
        args=(),
        exc_info=None,
    )


def test_matching_records_pass_once_then_suppressed_within_window():
    gate = KeywordRateLimitFilter(keywords=("Rate limit exceeded",), window_seconds=600)

    assert gate.filter(_record("Rate limit exceeded for https://api.smith...")) is True
    assert gate.filter(_record("Rate limit exceeded for https://api.smith...")) is False
    assert gate.filter(_record("Rate limit exceeded (other tenant)")) is False


def test_window_reopens_after_interval():
    gate = KeywordRateLimitFilter(keywords=("Rate limit exceeded",), window_seconds=600)

    assert gate.filter(_record("Rate limit exceeded")) is True

    # Rewind relative to the last emit (time.monotonic() on a fresh CI runner
    # can be smaller than the window itself, so an absolute 0.0 would not work).
    gate._last_emit -= gate._window_seconds + 1

    assert gate.filter(_record("Rate limit exceeded")) is True


def test_unrelated_records_pass_through_untouched():
    gate = KeywordRateLimitFilter(keywords=("Rate limit exceeded",), window_seconds=600)

    assert gate.filter(_record("Some other warning")) is True
    assert gate.filter(_record("Some other warning")) is True
    assert gate.filter(_record("Rate limit exceeded")) is True


def test_setup_logging_quiets_noisy_http_and_oss_clients():
    from src.infra.logging.config import setup_logging

    root_logger = logging.getLogger()
    saved_handlers = list(root_logger.handlers)
    saved_root_level = root_logger.level
    noisy_names = ("httpx", "httpx2", "httpcore", "urllib3", "asyncio", "oss2")
    saved_levels = {name: logging.getLogger(name).level for name in noisy_names}
    try:
        setup_logging()
        for name in noisy_names:
            assert logging.getLogger(name).level == logging.WARNING, name
    finally:
        root_logger.handlers.clear()
        for handler in saved_handlers:
            root_logger.addHandler(handler)
        root_logger.setLevel(saved_root_level)
        for name, level in saved_levels.items():
            logging.getLogger(name).setLevel(level)
