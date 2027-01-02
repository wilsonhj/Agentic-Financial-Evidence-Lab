"""Fail-closed provider-credential hygiene for logs and Sentry telemetry.

FRED and Alpha Vantage authenticate with query-string keys. httpx and the
Sentry SDK otherwise treat request URLs as ordinary diagnostics, so the two
provider key names need a small, explicit scrubber at process boundaries.
This module deliberately does not try to redact every credential shape; the
durable-error redaction policy lives in ``fel_workers.redact``. It removes only
values carried by the exact ``api_key``/``apikey`` parameter names, and its
callbacks drop a breadcrumb or event rather than risk emitting it unscrubbed.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Any

REDACTED = "REDACTED"
PROVIDER_KEY_NAMES = frozenset({"api_key", "apikey"})

# A valid request URL cannot carry whitespace, '&' or '#' inside a query value
# without encoding them. Other punctuation is deliberately consumed even when
# it is only surrounding prose or JSON syntax: for these two key names,
# over-redaction is safe and under-redaction is not.
_PROVIDER_KEY_ASSIGNMENT = re.compile(
    r"\b(?P<name>api_key|apikey)\s*=\s*(?P<value>[^\s&#]*)",
    re.IGNORECASE,
)


def configure_provider_http_logging() -> None:
    """Keep httpx/httpcore request URLs out of INFO process logs."""
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def scrub_provider_key_text(text: str) -> str:
    """Redact exact provider-key assignments in ``text``."""

    def replace(match: re.Match[str]) -> str:
        return f"{match.group('name')}={REDACTED}"

    return _PROVIDER_KEY_ASSIGNMENT.sub(replace, text)


def scrub_provider_key_data(value: Any) -> Any:
    """Return a copy of telemetry data with provider key values redacted.

    Strings are scanned for URL/query assignments. Mapping values whose key is
    exactly ``api_key`` or ``apikey`` are replaced wholesale, which also covers
    structured breadcrumbs that keep parameters in a mapping rather than a URL.
    Unknown objects are returned unchanged; Sentry has already serialized event
    payloads before ``before_send`` callbacks run.
    """
    if isinstance(value, str):
        return scrub_provider_key_text(value)
    if isinstance(value, Mapping):
        scrubbed: dict[Any, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and key.lower() in PROVIDER_KEY_NAMES:
                scrubbed[key] = REDACTED
                continue
            scrubbed[scrub_provider_key_data(key)] = scrub_provider_key_data(item)
        return scrubbed
    if isinstance(value, list):
        return [scrub_provider_key_data(item) for item in value]
    if isinstance(value, tuple):
        return tuple(scrub_provider_key_data(item) for item in value)
    return value


def sentry_before_breadcrumb(crumb: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any] | None:
    """Sentry ``before_breadcrumb`` hook; drop the crumb if scrubbing fails."""
    del hint
    try:
        scrubbed = scrub_provider_key_data(crumb)
    except Exception:
        return None
    return scrubbed if isinstance(scrubbed, dict) else None


def sentry_before_send(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any] | None:
    """Sentry ``before_send``/transaction hook; drop the event if scrubbing fails."""
    del hint
    try:
        scrubbed = scrub_provider_key_data(event)
    except Exception:
        return None
    return scrubbed if isinstance(scrubbed, dict) else None


__all__ = [
    "PROVIDER_KEY_NAMES",
    "REDACTED",
    "configure_provider_http_logging",
    "scrub_provider_key_data",
    "scrub_provider_key_text",
    "sentry_before_breadcrumb",
    "sentry_before_send",
]
