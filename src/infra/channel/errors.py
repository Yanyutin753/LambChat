"""Bounded, secret-free exception descriptions for channel logs."""

from __future__ import annotations

_DETAIL_LIMIT = 200
# Shorter values are ignored when redacting: they would shred the message instead.
_MIN_REDACTED_LENGTH = 8


def describe_error(exc: BaseException, *secrets: str, limit: int = _DETAIL_LIMIT) -> str:
    """``<Type>: <first line of the message>`` with every secret redacted.

    Channel logs carried the exception type alone, which left a two-day poll
    outage undiagnosable (issue #1343). These paths raise our own static
    messages or the provider's short status text, so the first line is safe to
    keep once known credentials are removed and the text is bounded.
    """
    text = " ".join(str(exc).split())[:limit]
    for secret in secrets:
        if secret and len(secret) >= _MIN_REDACTED_LENGTH:
            text = text.replace(secret, "<redacted>")
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__
