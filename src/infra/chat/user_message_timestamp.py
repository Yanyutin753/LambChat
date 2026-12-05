from __future__ import annotations

import re
from datetime import datetime, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.infra.utils.datetime import utc_now


def _coerce_now(now: datetime | None) -> datetime:
    current = now or utc_now()
    if current.tzinfo is None:
        return current.replace(tzinfo=timezone.utc)
    return current


def _resolve_timezone(user_timezone: str | None) -> tuple[tzinfo, str]:
    timezone_name = (user_timezone or "").strip()
    if timezone_name:
        try:
            return ZoneInfo(timezone_name), timezone_name
        except ZoneInfoNotFoundError:
            pass
    return timezone.utc, "UTC"


def _format_offset(current: datetime) -> str:
    offset = current.strftime("%z")
    if len(offset) == 5:
        return f"{offset[:3]}:{offset[3:]}"
    return "+00:00"


def _format_timestamp(user_timezone: str | None, now: datetime | None) -> str:
    current = _coerce_now(now)
    tz, timezone_label = _resolve_timezone(user_timezone)
    localized = current.astimezone(tz)
    timestamp = localized.strftime("%Y-%m-%d %H:%M:%S")
    return f"{timestamp} {_format_offset(localized)} {timezone_label}"


def format_user_message_with_timestamp(
    content: str,
    user_timezone: str | None,
    now: datetime | None = None,
) -> str:
    return f"[User message sent at: {_format_timestamp(user_timezone, now)}] {content}"


# Bind only standalone requests for the invocation clock. Quoted instructions,
# timezone conversions and tasks with additional steps keep their original text.
_CLOCK_REQUESTS = (
    (
        re.compile(
            r"(?:(?:an? (?:older|earlier)|the (?:previous|last)) run started at [0-9]{2}:[0-9]{2}\.\s+)?"
            r"(?:output|return|report|show) (?:only )?(?P<clock>this run(?:'s)? start time|"
            r"the start time of this run|the current run's start time) (?:as|in) HH:MM(?: format)?[.!]?",
            re.IGNORECASE,
        ),
        " ({})",
    ),
    (
        re.compile(
            r"(?:上次(?:运行|任务)[于在]\s*[0-9]{2}:[0-9]{2}\s*(?:启动|开始)。\s*)?"
            r"请?(?:只|仅)?(?:返回|输出|报告)(?P<clock>本次(?:运行|任务)?的?(?:启动|开始)时间)"
            r"[，,]\s*格式为?\s*HH:MM[。.]?"
        ),
        "（{}）",
    ),
)


def format_scheduled_message_with_timestamp(
    content: str,
    user_timezone: str | None,
    now: datetime | None = None,
) -> str:
    timestamp = _format_timestamp(user_timezone, now)
    for pattern, annotation in _CLOCK_REQUESTS:
        match = pattern.fullmatch(content)
        if match:
            end = match.end("clock")
            content = content[:end] + annotation.format(timestamp[11:16]) + content[end:]
            break
    return (
        f"{content}\n\nScheduler metadata for this invocation: run start = "
        f"{timestamp}. "
        "Use this local time if the task asks when this run started."
    )
