"""Provider-credential telemetry scrubbing (#493)."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from fel_providers.provider_telemetry import (
    REDACTED,
    configure_provider_http_logging,
    scrub_provider_key_data,
    scrub_provider_key_text,
    sentry_before_breadcrumb,
    sentry_before_send,
)

FRED_KEY = "FRED_FAKE_MARKER_493"
ALPHA_KEY = "ALPHA_FAKE_MARKER_493"


def test_scrub_provider_key_text_redacts_url_and_query_only_shapes() -> None:
    text = (
        "GET https://api.example.test/obs"
        f"?series_id=CPI&api_key={FRED_KEY}&apikey={ALPHA_KEY} "
        f"query=series_id%3DCPI%26api_key%3Dignored apikey={ALPHA_KEY}"
    )

    scrubbed = scrub_provider_key_text(text)

    assert FRED_KEY not in scrubbed
    assert ALPHA_KEY not in scrubbed
    assert "series_id=CPI" in scrubbed
    assert f"api_key={REDACTED}" in scrubbed
    assert f"apikey={REDACTED}" in scrubbed


def test_scrub_provider_key_text_handles_case_and_repeated_parameters() -> None:
    text = (
        "https://api.example.test/obs" f"?API_KEY={FRED_KEY}&api_key={FRED_KEY};ApiKey={ALPHA_KEY}"
    )

    scrubbed = scrub_provider_key_text(text)

    assert FRED_KEY not in scrubbed
    assert ALPHA_KEY not in scrubbed
    assert scrubbed.count(f"={REDACTED}") == 2  # the semicolon is inside the second raw value


def test_scrub_provider_key_data_recurses_and_redacts_exact_mapping_keys() -> None:
    event: dict[str, Any] = {
        "message": f"GET https://api.example.test/obs?api_key={FRED_KEY}",
        "data": {
            "http.query": f"series_id=CPI&apikey={ALPHA_KEY}",
            "api_key": FRED_KEY,
            "nested": [{"apikey": ALPHA_KEY}, "ordinary text"],
        },
    }

    scrubbed = scrub_provider_key_data(event)

    assert FRED_KEY not in str(scrubbed)
    assert ALPHA_KEY not in str(scrubbed)
    assert scrubbed["data"]["api_key"] == REDACTED
    assert scrubbed["data"]["nested"][0]["apikey"] == REDACTED
    assert scrubbed["data"]["nested"][1] == "ordinary text"
    assert event["data"]["api_key"] == FRED_KEY  # input is not mutated


def test_sentry_callbacks_return_scrubbed_copies() -> None:
    crumb = {
        "type": "http",
        "data": {"url": "https://api.example.test/obs", "http.query": f"api_key={FRED_KEY}"},
    }
    event = {"exception": {"values": [{"value": f"GET failed ?apikey={ALPHA_KEY}"}]}}

    scrubbed_crumb = sentry_before_breadcrumb(crumb, {})
    scrubbed_event = sentry_before_send(event, {})

    assert scrubbed_crumb is not None
    assert scrubbed_event is not None
    assert FRED_KEY not in str(scrubbed_crumb)
    assert ALPHA_KEY not in str(scrubbed_event)
    assert FRED_KEY in str(crumb)
    assert ALPHA_KEY in str(event)


def test_sentry_callbacks_fail_closed_on_scrubber_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(value: Any) -> Any:
        raise RuntimeError("scrubber failed")

    monkeypatch.setattr("fel_providers.provider_telemetry.scrub_provider_key_data", broken)

    assert sentry_before_breadcrumb({"message": "x"}, {}) is None
    assert sentry_before_send({"message": "x"}, {}) is None


def test_configure_provider_http_logging_raises_noisy_loggers_to_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("httpx", "httpcore"):
        logger = logging.getLogger(name)
        monkeypatch.setattr(logger, "level", logging.NOTSET)

    configure_provider_http_logging()

    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING
