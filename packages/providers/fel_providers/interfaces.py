"""Frozen provider protocols. Additions are additive minors per
packages/contracts/VERSIONING.md; the shapes here enter the contract freeze
with the M0-PLATFORM merge (recorded exception in CONTRACTS.md)."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Protocol

ProviderRole = Literal[
    "retrieval_embedding",
    "index_embedding",
    "retrieval_generation",
    "extraction_generation",
    "citation_verification",
]
CredentialScope = Literal["user", "evaluation"]

_PROVIDER_ROLES = frozenset(
    {
        "retrieval_embedding",
        "index_embedding",
        "retrieval_generation",
        "extraction_generation",
        "citation_verification",
    }
)
_EMBEDDING_ROLES = frozenset({"retrieval_embedding", "index_embedding"})
_CREDENTIAL_SCOPES = frozenset({"user", "evaluation"})
_PROVIDER_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
_IDENTITY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _printable_secret(value: object) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 4096
        and all(33 <= ord(char) <= 126 for char in value)
    )


@dataclass(frozen=True)
class ProviderRoute:
    """Exact provider construction identity for one runtime role."""

    role: ProviderRole
    provider: str
    model: str
    dimensions: int | None
    pricebook_version: str

    def __post_init__(self) -> None:
        valid = (
            self.role in _PROVIDER_ROLES
            and _matches(_PROVIDER_RE, self.provider)
            and _matches(_MODEL_RE, self.model)
            and _matches(_IDENTITY_RE, self.pricebook_version)
        )
        if self.role in _EMBEDDING_ROLES:
            if self.provider == "none":
                valid = valid and self.dimensions is None
            else:
                valid = valid and type(self.dimensions) is int and 1 <= self.dimensions <= 512
        else:
            valid = valid and self.dimensions is None
        if not valid:
            raise ValueError("invalid provider route")


@dataclass(frozen=True)
class CredentialGrant:
    """Transient authorized credential material resolved by a composition root.

    The secret is excluded from dataclass representation. Registry code passes
    it directly to a fixed-endpoint adapter and never copies it into
    diagnostics, metadata or durable payloads.
    """

    secret: str = field(repr=False)
    provider: str
    credential_id: str
    credential_version: int
    binding_id: str | None
    scope: CredentialScope
    owner_user_id: str | None
    org_id: str | None

    def __post_init__(self) -> None:
        identities_valid = (
            _matches(_PROVIDER_RE, self.provider)
            and _matches(_IDENTITY_RE, self.credential_id)
            and type(self.credential_version) is int
            and self.credential_version >= 1
            and self.scope in _CREDENTIAL_SCOPES
        )
        for value in (self.binding_id, self.owner_user_id, self.org_id):
            if value is not None and not _matches(_IDENTITY_RE, value):
                identities_valid = False
        if self.scope == "user":
            identities_valid = identities_valid and all(
                isinstance(value, str) and bool(value)
                for value in (self.binding_id, self.owner_user_id, self.org_id)
            )
        if not _printable_secret(self.secret) or not identities_valid:
            raise ValueError("invalid credential grant")


@dataclass(frozen=True)
class EmbeddingUsageEvent:
    """Provider-neutral usage for one attempted embedding request.

    None token/cost fields mean unknown usage, never a free request.
    """

    provider: str
    model: str
    input_tokens: int | None
    total_tokens: int | None
    estimated_cost_usd: Decimal | None
    status_code: int | None

    def __post_init__(self) -> None:
        counts_valid = all(
            value is None or (type(value) is int and 0 <= value <= 10**12)
            for value in (self.input_tokens, self.total_tokens)
        )
        cost_valid = self.estimated_cost_usd is None or (
            isinstance(self.estimated_cost_usd, Decimal)
            and self.estimated_cost_usd.is_finite()
            and self.estimated_cost_usd >= 0
        )
        status_valid = self.status_code is None or (
            type(self.status_code) is int and 100 <= self.status_code <= 599
        )
        if (
            not _matches(_PROVIDER_RE, self.provider)
            or not _matches(_MODEL_RE, self.model)
            or not counts_valid
            or not cost_valid
            or not status_valid
        ):
            raise ValueError("invalid embedding usage event")


@dataclass(frozen=True)
class StructuredUsage:
    """Provider-neutral usage for a structured-generation attempt."""

    input_tokens: int
    output_tokens: int
    cached_input_tokens: int
    estimated_cost_usd: Decimal

    def __post_init__(self) -> None:
        counts_valid = all(
            type(value) is int and 0 <= value <= 10**12
            for value in (self.input_tokens, self.output_tokens, self.cached_input_tokens)
        )
        if (
            not counts_valid
            or self.cached_input_tokens > self.input_tokens
            or not isinstance(self.estimated_cost_usd, Decimal)
            or not self.estimated_cost_usd.is_finite()
            or self.estimated_cost_usd < 0
        ):
            raise ValueError("invalid structured usage")


class StructuredProviderError(RuntimeError):
    """Provider-neutral structured-generation failure.

    ``usage=None`` means usage is unknown and must remain reserved or be
    reconciled; it is never evidence of a free call. Diagnostics are fixed
    classification metadata only.
    """

    def __init__(
        self,
        code: str,
        usage: StructuredUsage | None = None,
        *,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        valid = (
            _matches(_CODE_RE, code)
            and (usage is None or isinstance(usage, StructuredUsage))
            and (status_code is None or (type(status_code) is int and 100 <= status_code <= 599))
            and (
                retry_after_seconds is None
                or (
                    type(retry_after_seconds) in (int, float)
                    and math.isfinite(retry_after_seconds)
                    and retry_after_seconds >= 0
                )
            )
        )
        if not valid:
            raise ValueError("invalid structured provider error")
        super().__init__(f"structured provider request failed: {code}")
        self.code = code
        self.usage = usage
        self.status_code = status_code
        self.retry_after_seconds = (
            None if retry_after_seconds is None else float(retry_after_seconds)
        )


class LLMProvider(Protocol):
    """Text generation. Env (live): FEL_OPENAI_API_KEY."""

    def generate(self, prompt: str, *, max_tokens: int) -> str: ...


@dataclass(frozen=True)
class StructuredGenerationRequest:
    """Typed structured-generation request (ADR-0007 / M3)."""

    schema_name: str
    schema_version: str
    json_schema: dict[str, object]
    messages: list[dict[str, str]]
    max_output_tokens: int
    temperature: float = 0.0


@dataclass(frozen=True)
class StructuredModelResult:
    """Structured model result with usage/refusal metadata (ADR-0007)."""

    provider: str
    model: str
    response_id: str
    parsed: dict[str, object] | None
    refused: bool
    refusal: str | None
    input_tokens: int
    output_tokens: int
    estimated_cost_usd: Decimal
    raw: dict[str, object]

    @property
    def usage(self) -> StructuredUsage:
        """Neutral successful-call usage view; absent cached metadata means zero."""
        cached = self.raw.get("cached_input_tokens")
        if type(cached) is not int or not 0 <= cached <= self.input_tokens:
            cached = 0
        return StructuredUsage(
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cached_input_tokens=cached,
            estimated_cost_usd=self.estimated_cost_usd,
        )


class StructuredLLMProvider(Protocol):
    """JSON-Schema-constrained generation. Additive to LLMProvider.
    Env (live, later): FEL_OPENAI_API_KEY. M3-CONTRACT ships mock only."""

    def generate_structured(
        self, request: StructuredGenerationRequest
    ) -> StructuredModelResult: ...


class EmbeddingProvider(Protocol):
    """Dense embeddings, <= 512 dimensions per ADR-0002."""

    dimensions: int

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class StorageProvider(Protocol):
    """Immutable object storage. Env (live): FEL_SUPABASE_URL / FEL_SUPABASE_SECRET_KEY."""

    def put(self, key: str, data: bytes) -> str: ...
    def get(self, key: str) -> bytes: ...
    def signed_url(self, key: str, *, expires_seconds: int) -> str: ...


@dataclass(frozen=True)
class MarketBar:
    """Adjusted daily bar; prices are decimal strings end-to-end."""

    day: date
    adjusted_close: Decimal
    volume: int
    dividend: Decimal
    split_factor: Decimal


class MarketDataProvider(Protocol):
    """Adjusted prices + corporate actions (FR-ING-008).
    Env (live): FEL_ALPHAVANTAGE_API_KEY (paid tier per CREDENTIALS.md).
    Implementations must fail closed when adjustments are missing (FOR-005)."""

    def daily_adjusted(self, ticker: str, *, start: date, end: date) -> list[MarketBar]: ...


class SecClient(Protocol):
    """SEC EDGAR public data (no credential; compliant User-Agent required)."""

    def submissions(self, cik: str) -> dict[str, object]: ...
    def fetch_document(self, url: str) -> bytes: ...


class FredClient(Protocol):
    """Vintage-aware FRED series. Env (live): FEL_FRED_API_KEY."""

    def series_vintage(self, series_id: str, *, as_of: datetime) -> list[tuple[date, Decimal]]: ...
