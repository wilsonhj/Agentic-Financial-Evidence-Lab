"""Shared safe HTTP failure classification for OpenAI adapters.

These helpers inspect only bounded, structured provider metadata. They never
return provider message text, request input, credentials, or response bodies.
"""

from __future__ import annotations

import json
import math
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

ERROR_BODY_LIMIT = 16_384
_ERROR_BODY_CHUNK_LIMIT = 64

_QUOTA_MARKERS = frozenset({"insufficient_quota", "quota_exceeded", "billing_hard_limit_reached"})
_RATE_LIMIT_MARKERS = frozenset(
    {"rate_limit_error", "rate_limit_exceeded", "rate_limit", "rate_limit_reached"}
)
_AUTHENTICATION_MARKERS = frozenset(
    {
        "authentication_error",
        "invalid_api_key",
        "invalid_api_key_type",
        "permission_error",
        "insufficient_permissions",
    }
)
_SERVER_MARKERS = frozenset({"server_error", "internal_error", "service_unavailable", "overloaded"})


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> None:
    raise ValueError("nonfinite JSON constant")


def strict_json_object(data: bytes) -> dict[str, Any] | None:
    """Parse a strict JSON object, returning None instead of diagnostics."""
    try:
        value = json.loads(data, object_pairs_hook=_object, parse_constant=_reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def read_error_body(
    response: Any,
    *,
    elapsed_seconds: Callable[[], float],
    deadline_seconds: float,
    limit: int = ERROR_BODY_LIMIT,
) -> bytes:
    """Read a bounded error body, suppressing transport details.

    Error bodies exist only to classify the failure, so malformed, slow or
    fragmented streams degrade safely to the status-only classification.
    """
    try:
        if response.is_stream_consumed:
            return bytes(response.content[:limit])
        body = bytearray()
        for chunk_count, chunk in enumerate(response.iter_raw(), start=1):
            if chunk_count > _ERROR_BODY_CHUNK_LIMIT or elapsed_seconds() > deadline_seconds:
                break
            remaining = limit - len(body)
            if remaining <= 0:
                break
            body.extend(chunk[:remaining])
            if len(body) >= limit:
                break
        return bytes(body)
    except Exception:
        return b""


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Parse Retry-After delay-seconds or HTTP-date into nonnegative seconds."""
    if value is None:
        return None
    text = value.strip()
    if text.isascii() and text.isdecimal():
        return min(float(text), sys.float_info.max)
    try:
        retry_at = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if retry_at is None:
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=UTC)
    reference = now if now is not None else datetime.now(UTC)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=UTC)
    try:
        delay = (retry_at.astimezone(UTC) - reference.astimezone(UTC)).total_seconds()
    except OverflowError:
        return None
    if not math.isfinite(delay):
        return None
    return max(0.0, delay)


def classify_openai_http_error(status: int, body: bytes, *, fallback: str) -> str:
    """Classify a failure using exact structured OpenAI error markers and status.

    The provider's free-form ``message`` is deliberately never read. Unknown or
    malformed bodies fall back to status-only classifications, so diagnostics
    remain static and safe even when upstream content is hostile.
    """
    markers: set[str] = set()
    payload = strict_json_object(body)
    if payload is not None:
        error = payload.get("error")
        if isinstance(error, dict):
            for key in ("type", "code"):
                marker = error.get(key)
                if isinstance(marker, str):
                    markers.add(marker.lower())

    if markers & _QUOTA_MARKERS:
        return "quota_exceeded"
    if status in (401, 403) or markers & _AUTHENTICATION_MARKERS:
        return "authentication_failed"
    if status == 429 or markers & _RATE_LIMIT_MARKERS:
        return "rate_limited"
    if 500 <= status < 600 or markers & _SERVER_MARKERS:
        return "server_error"
    return fallback
