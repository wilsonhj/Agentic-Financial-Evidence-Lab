"""End-to-end provider-key telemetry regression tests (#493).

The Sentry SDK monkeypatches logging and httpx globally when initialised, so
the acceptance scenario runs in a child Python process. All keys are fake
markers; every HTTP response comes from httpx.MockTransport.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from fel_workers.http import HttpRequestError, ThrottledRetryingClient

REPO_ROOT = Path(__file__).resolve().parents[2]
FRED_KEY = "FRED_FAKE_MARKER_493"
ALPHA_KEY = "ALPHA_FAKE_MARKER_493"

_CHILD = r"""
import json
import os

import httpx
import sentry_sdk
from sentry_sdk.transport import Transport

from fel_workers.__main__ import _configure, init_sentry
from fel_workers.http import ThrottledRetryingClient

FRED_KEY = "FRED_FAKE_MARKER_493"
ALPHA_KEY = "ALPHA_FAKE_MARKER_493"
captured_events = []


class CaptureTransport(Transport):
    def capture_envelope(self, envelope):
        event = envelope.get_event()
        if event is not None:
            captured_events.append(event)


transport = CaptureTransport()
real_init = sentry_sdk.init


def capturing_init(*args, **kwargs):
    kwargs["transport"] = transport
    return real_init(*args, **kwargs)


sentry_sdk.init = capturing_init
os.environ["FEL_SENTRY_DSN"] = "https://public@sentry.invalid/1"

_configure()
assert init_sentry() is True


def handler(request):
    if request.url.path == "/success":
        return httpx.Response(200, content=b"ok")
    if request.url.path == "/http-error":
        return httpx.Response(500, content=b"upstream error")
    return httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=b"not gzip")


client = ThrottledRetryingClient(
    transport=httpx.MockTransport(handler),
    max_retries=0,
    secret_query_params=("api_key", "apikey"),
)
params = {"series_id": "CPI", "api_key": FRED_KEY, "apikey": ALPHA_KEY}
outcomes = {}

client.get("https://provider.invalid/success", params=params)
outcomes["success"] = "ok"
sentry_sdk.capture_message("unrelated success-path error", level="error")

try:
    client.get("https://provider.invalid/http-error", params=params)
except Exception as exc:
    outcomes["http-error"] = type(exc).__name__
    sentry_sdk.capture_exception(exc)

try:
    client.get("https://provider.invalid/corrupt", params=params)
except Exception as exc:
    outcomes["corrupt-response"] = type(exc).__name__
    sentry_sdk.capture_exception(exc)

print(json.dumps({"outcomes": outcomes, "events": captured_events}, sort_keys=True, default=str))
"""


def _run_child() -> subprocess.CompletedProcess[str]:
    env = {key: os.environ[key] for key in ("PATH", "HOME", "VIRTUAL_ENV") if key in os.environ}
    env["PYTHONPATH"] = os.pathsep.join(
        [str(REPO_ROOT / "workers" / "src"), str(REPO_ROOT / "packages" / "providers")]
    )
    return subprocess.run(
        [sys.executable, "-c", _CHILD],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def test_provider_keys_reach_no_log_line_sentry_event_or_breadcrumb() -> None:
    proc = _run_child()

    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    assert report["outcomes"] == {
        "success": "ok",
        "http-error": "HttpRequestError",
        "corrupt-response": "HttpRequestError",
    }
    assert len(report["events"]) == 3

    breadcrumbs = [
        crumb
        for event in report["events"]
        for crumb in event.get("breadcrumbs", {}).get("values", [])
    ]
    assert any(crumb.get("type") == "http" for crumb in breadcrumbs)
    assert "series_id=CPI" in proc.stdout  # non-secret query data is still diagnostic
    assert "api_key=REDACTED" in proc.stdout
    assert "apikey=REDACTED" in proc.stdout
    assert "HTTP Request: GET" not in proc.stderr

    combined_output = proc.stdout + proc.stderr
    assert FRED_KEY not in combined_output
    assert ALPHA_KEY not in combined_output


def test_corrupt_compressed_response_is_wrapped_without_the_request_url() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=b"not gzip")

    client = ThrottledRetryingClient(
        transport=httpx.MockTransport(handler),
        max_retries=0,
        secret_query_params=("api_key", "apikey"),
    )

    with pytest.raises(HttpRequestError, match="decoding error") as caught:
        client.get(
            "https://provider.invalid/corrupt",
            params={"api_key": FRED_KEY, "apikey": ALPHA_KEY},
        )

    assert FRED_KEY not in str(caught.value)
    assert ALPHA_KEY not in str(caught.value)
    assert "api_key=REDACTED" in str(caught.value)
    assert "apikey=REDACTED" in str(caught.value)
    assert caught.value.__context__ is None
