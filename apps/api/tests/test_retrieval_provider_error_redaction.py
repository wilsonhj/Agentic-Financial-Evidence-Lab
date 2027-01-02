"""Provider pins are configuration metadata, not safe free text for durable errors."""

from __future__ import annotations

import app.retrieval as retrieval


def test_unsupported_embedding_provider_error_omits_pin_text() -> None:
    provider = "openai FAKE-PROVIDER-PIN"
    model = "embed FAKE-MODEL-PIN password=FAKE-EMBEDDED-SECRET"

    exc = retrieval.UnsupportedEmbeddingProvider(provider, model)
    envelope = retrieval._failure_envelope(exc)

    assert envelope["code"] == "EMBEDDING_PROVIDER_UNAVAILABLE"
    exposed = str(exc) + " " + envelope["message"]
    for marker in (provider, model, "FAKE-PROVIDER-PIN", "FAKE-MODEL-PIN", "FAKE-EMBEDDED-SECRET"):
        assert marker not in exposed
