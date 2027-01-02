"""#203: optional Sentry initialisation. No database needed."""

from __future__ import annotations

import builtins
import logging
import sys
from types import ModuleType
from typing import Any

import pytest

from app.observability import configure_error_reporting, configure_logging
from fel_providers.provider_telemetry import sentry_before_breadcrumb, sentry_before_send


class _FakeSentry(ModuleType):
    def __init__(self) -> None:
        super().__init__("sentry_sdk")
        self.calls: list[dict[str, Any]] = []

    def init(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)


def test_no_dsn_never_touches_the_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    """The default deployment reports nothing off-box."""
    monkeypatch.delenv("FEL_SENTRY_DSN", raising=False)
    fake = _FakeSentry()
    monkeypatch.setitem(sys.modules, "sentry_sdk", fake)

    configure_error_reporting()

    assert fake.calls == []


def test_dsn_initialises_the_sdk_with_pii_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FEL_SENTRY_DSN", "https://public@sentry.invalid/42")
    fake = _FakeSentry()
    monkeypatch.setitem(sys.modules, "sentry_sdk", fake)

    configure_error_reporting()

    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["dsn"] == "https://public@sentry.invalid/42"
    # PII filtering alone does not disable request bodies or frame locals.
    assert call["send_default_pii"] is False
    assert call["include_local_variables"] is False
    assert call["max_request_body_size"] == "never"
    assert call["before_breadcrumb"] is sentry_before_breadcrumb
    assert call["before_send"] is sentry_before_send
    assert call["before_send_transaction"] is sentry_before_send


def test_configure_logging_suppresses_httpx_and_httpcore_info_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", list(root.handlers))
    monkeypatch.setattr(root, "level", root.level)
    for name in ("httpx", "httpcore"):
        logger = logging.getLogger(name)
        monkeypatch.setattr(logger, "level", logging.NOTSET)

    configure_logging()

    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


def test_dsn_without_the_sdk_warns_and_keeps_booting(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("FEL_SENTRY_DSN", "https://public@sentry.invalid/42")
    monkeypatch.delitem(sys.modules, "sentry_sdk", raising=False)
    real_import = builtins.__import__

    def _refuse_sentry(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "sentry_sdk":
            raise ImportError("No module named 'sentry_sdk'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _refuse_sentry)

    with caplog.at_level(logging.WARNING, logger="fel_api"):
        configure_error_reporting()

    assert any("sentry-sdk" in record.getMessage() for record in caplog.records)
