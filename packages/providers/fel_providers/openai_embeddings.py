"""Explicit-key OpenAI embedding transport; no runtime registration or secret lookup."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable
from decimal import Decimal, localcontext
from typing import TYPE_CHECKING, Any

from fel_providers._openai_http import (
    classify_openai_http_error,
    parse_retry_after,
    read_error_body,
)
from fel_providers.interfaces import EmbeddingUsageEvent


class EmbeddingUsage(EmbeddingUsageEvent):
    """Compatibility constructor for the pre-registry positional usage shape.

    New code should use keyword construction. The positional order remains the
    original ``model, input_tokens, total_tokens, estimated_cost_usd,
    status_code[, provider]`` order so PR #529 callers do not silently misbind
    token counts into provider/model fields.
    """

    def __init__(
        self,
        model: str,
        input_tokens: int | None,
        total_tokens: int | None,
        estimated_cost_usd: Decimal | None,
        status_code: int | None,
        provider: str = "openai",
    ) -> None:
        super().__init__(
            provider=provider,
            model=model,
            input_tokens=input_tokens,
            total_tokens=total_tokens,
            estimated_cost_usd=estimated_cost_usd,
            status_code=status_code,
        )


if TYPE_CHECKING:
    import httpx

_ENDPOINT = "https://api.openai.com/v1/embeddings"
_MODELS = frozenset({"text-embedding-3-small", "text-embedding-3-large"})


class OpenAIEmbeddingError(RuntimeError):
    """Static diagnostics only; known billable usage survives invalid results."""

    def __init__(
        self,
        code: str,
        usage: EmbeddingUsage | None = None,
        *,
        retry_after_seconds: float | None = None,
    ) -> None:
        # Retrieval callers historically match the broad static HTTP class in
        # exception text. Keep that compatibility category while `code` carries
        # the exact machine-readable cause.
        http_codes = {"authentication_failed", "quota_exceeded", "rate_limited", "server_error"}
        shown = f"{code} (http_error)" if code in http_codes else code
        super().__init__(f"OpenAI embedding request failed: {shown}")
        self.code = code
        self.usage = usage
        self.retry_after_seconds = retry_after_seconds

    @property
    def is_transient(self) -> bool:
        """Allow an explicit resume after reconciliation, never an automatic retry."""
        status = self.usage.status_code if self.usage else None
        return self.code in {
            "transport_error",
            "deadline_exceeded",
            "rate_limited",
            "server_error",
        } or (
            self.code == "http_error"
            and status is not None
            and (status in (408, 429) or 500 <= status < 600)
        )


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate JSON member")
        result[key] = value
    return result


def _constant(value: str) -> None:
    raise ValueError("nonfinite JSON number")


class OpenAIEmbeddingProvider:
    """512-dimension provider; caller owns credential authorization and accounting.

    Sink is called once per attempted request, before returning vectors or raising
    for malformed/failed responses. A failing sink aborts and preserves metadata
    on the safe exception; callers must reconcile, not blindly retry the call.
    """

    provider = "openai"
    dimensions = 512

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        price_per_million_tokens: Decimal,
        usage_sink: Callable[[EmbeddingUsageEvent], None],
        transport: httpx.BaseTransport | None = None,
        timeout_seconds: float = 10.0,
        max_response_bytes: int = 2_000_000,
        deadline_seconds: float = 60.0,
        max_input_bytes: int = 128_000,
    ) -> None:
        if (
            not isinstance(api_key, str)
            or not 1 <= len(api_key) <= 512
            or any(not 33 <= ord(c) <= 126 for c in api_key)
            or not isinstance(model, str)
            or model not in _MODELS
            or not isinstance(price_per_million_tokens, Decimal)
            or not price_per_million_tokens.is_finite()
            or not Decimal(0) <= price_per_million_tokens <= Decimal(1000)
            or not -12 <= int(price_per_million_tokens.as_tuple().exponent) <= 3
            or not callable(usage_sink)
            or type(timeout_seconds) not in (int, float)
            or not math.isfinite(timeout_seconds)
            or not 0 < timeout_seconds <= 30
            or type(max_response_bytes) is not int
            or not 1 <= max_response_bytes <= 4_000_000
            or type(max_input_bytes) is not int
            or not 1 <= max_input_bytes <= 128_000
            or type(deadline_seconds) not in (int, float)
            or not math.isfinite(deadline_seconds)
            or not 0 < deadline_seconds <= 60
        ):
            raise OpenAIEmbeddingError("invalid_configuration")
        self._api_key = api_key
        self._model = model
        self._price = price_per_million_tokens
        self._sink = usage_sink
        self._transport = transport
        self._timeout = timeout_seconds
        self._max_response_bytes = max_response_bytes
        self._max_input_bytes = max_input_bytes
        self._deadline_seconds = float(deadline_seconds)

    @property
    def model(self) -> str:
        """Read-only: an index build pins it once for all its batches."""
        return self._model

    def embed(self, texts: list[str]) -> list[list[float]]:
        if type(texts) is not list or len(texts) > 64:
            raise OpenAIEmbeddingError("invalid_input")
        if not texts:
            return []
        valid = True
        payload = b""
        try:
            sizes = [len(text.encode("utf-8")) for text in texts if type(text) is str]
            valid = (
                len(sizes) == len(texts)
                and all(0 < size <= 8192 for size in sizes)
                and sum(sizes) <= self._max_input_bytes
            )
            if valid:
                payload = json.dumps(
                    {
                        "input": texts,
                        "model": self.model,
                        "dimensions": 512,
                        "encoding_format": "float",
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
        except (UnicodeError, ValueError):
            valid = False
        if not valid or len(payload) > 256_000:
            raise OpenAIEmbeddingError("invalid_input")

        # Imported only when a request is actually made; frozen protocols need no httpx.
        import httpx

        code: str | None = None
        status: int | None = None
        retry_after: float | None = None
        body = bytearray()
        try:
            started = time.monotonic()
            with httpx.Client(
                transport=self._transport,
                timeout=self._timeout,
                trust_env=False,
                follow_redirects=False,
            ) as client:
                with client.stream(
                    "POST",
                    _ENDPOINT,
                    content=payload,
                    headers={
                        "Authorization": f"Bearer {self._api_key}",
                        "Content-Type": "application/json",
                        "Accept-Encoding": "identity",
                    },
                ) as response:
                    status = response.status_code
                    retry_after = parse_retry_after(response.headers.get("retry-after"))
                    if status != 200:
                        code = classify_openai_http_error(
                            status,
                            read_error_body(
                                response,
                                elapsed_seconds=lambda: time.monotonic() - started,
                                deadline_seconds=self._deadline_seconds,
                            ),
                            fallback="http_error",
                        )
                    elif response.headers.get("content-encoding", "identity") != "identity":
                        code = "invalid_encoding"
                    else:
                        chunks = (
                            (response.content,)
                            if response.is_stream_consumed
                            else response.iter_raw()
                        )
                        for chunk in chunks:
                            if time.monotonic() - started > self._deadline_seconds:
                                code = "deadline_exceeded"
                                break
                            if len(body) + len(chunk) > self._max_response_bytes:
                                code = "response_too_large"
                                break
                            body.extend(chunk)
        except Exception:
            # Transport diagnostics may contain Authorization, input or upstream body.
            code = "transport_error"
        # A malformed status must not prevent the per-attempt usage notification.
        if status is not None and (type(status) is not int or not 100 <= status <= 599):
            status = None
            code = "invalid_response"
        usage = EmbeddingUsage(
            provider="openai",
            model=self.model,
            input_tokens=None,
            total_tokens=None,
            estimated_cost_usd=None,
            status_code=status,
        )
        data: Any = None
        if code is None:
            try:
                data = json.loads(body, object_pairs_hook=_pairs, parse_constant=_constant)
                raw_usage = data.get("usage") if isinstance(data, dict) else None
                if not isinstance(raw_usage, dict):
                    raise ValueError("invalid usage")
                prompt = raw_usage.get("prompt_tokens")
                total = raw_usage.get("total_tokens")
                if type(prompt) is not int or not 0 < prompt <= 300_000 or total != prompt:
                    raise ValueError("invalid usage")
                if type(total) is not int:
                    raise ValueError("invalid usage")
                with localcontext() as ctx:
                    ctx.prec = 50
                    cost = Decimal(prompt) * self._price / Decimal(1_000_000)
                usage = EmbeddingUsage(
                    provider="openai",
                    model=self.model,
                    input_tokens=prompt,
                    total_tokens=total,
                    estimated_cost_usd=cost,
                    status_code=status,
                )
            except Exception:
                code = "invalid_response"
        sink_failed = False
        try:
            self._sink(usage)
        except Exception:
            sink_failed = True
        # Raise outside handlers: even __context__ contains no hostile diagnostics.
        if sink_failed:
            raise OpenAIEmbeddingError("usage_sink_failed", usage)
        if code is not None:
            raise OpenAIEmbeddingError(code, usage, retry_after_seconds=retry_after)
        vectors: list[list[float]] = []
        invalid = False
        try:
            if data.get("model") != self.model or data.get("object") != "list":
                raise ValueError("invalid identity")
            rows = data.get("data")
            if not isinstance(rows, list) or len(rows) != len(texts):
                raise ValueError("invalid batch")
            indexed: dict[int, list[float]] = {}
            for row in rows:
                if not isinstance(row, dict) or row.get("object") != "embedding":
                    raise ValueError("invalid row")
                index = row.get("index")
                vector = row.get("embedding")
                if type(index) is not int or not 0 <= index < len(texts) or index in indexed:
                    raise ValueError("invalid index")
                if not isinstance(vector, list) or len(vector) != self.dimensions:
                    raise ValueError("invalid dimensions")
                if any(type(n) not in (int, float) or not math.isfinite(n) for n in vector):
                    raise ValueError("invalid vector")
                if not any(n != 0 for n in vector):
                    raise ValueError("zero vector")
                indexed[index] = [float(n) for n in vector]
            vectors = [indexed[i] for i in range(len(texts))]
        except Exception:
            invalid = True
        if invalid:
            raise OpenAIEmbeddingError("invalid_response", usage)
        return vectors
