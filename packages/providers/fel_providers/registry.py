"""Closed provider-route registry with explicit scoped credential grants.

The registry is an offline construction contract only. It resolves no
credentials, reads no environment, stores no ciphertext, and activates no API or
worker runtime path.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import TYPE_CHECKING, cast

from fel_providers.interfaces import (
    CredentialGrant,
    CredentialScope,
    EmbeddingProvider,
    EmbeddingUsageEvent,
    ProviderRole,
    ProviderRoute,
    StructuredLLMProvider,
)
from fel_providers.mocks import MockEmbeddingProvider, MockStructuredLLMProvider
from fel_providers.openai_embeddings import OpenAIEmbeddingProvider
from fel_providers.openai_structured import OpenAIStructuredProvider

if TYPE_CHECKING:
    import httpx

MOCK_PRICEBOOK_VERSION = "mock-zero-cost-v1"
OPENAI_PRICEBOOK_VERSION = "openai-standard-2026-12-28-v1"
MOCK_PRIVACY_POLICY_VERSION = "offline-no-provider-v1"
OPENAI_PRIVACY_POLICY_VERSION = "openai-api-default-data-controls-v1"
OPENAI_STRUCTURED_MODEL = "gpt-4.1-2025-04-14"
OPENAI_EMBEDDING_MODEL = "text-embedding-3-small"
OPENAI_EMBEDDING_DIMENSIONS = 512

_STRUCTURED_ROLES = frozenset(
    {"retrieval_generation", "extraction_generation", "citation_verification"}
)
_EMBEDDING_ROLES = frozenset({"retrieval_embedding", "index_embedding"})
_SCOPES = frozenset({"user", "evaluation"})
_MOCK_MAX_OUTPUT_TOKENS = 100000


class ProviderRegistryError(RuntimeError):
    """Static registry failure; never carries grant, secret or request data."""

    def __init__(self, code: str) -> None:
        super().__init__(f"provider registry construction failed: {code}")
        self.code = code


@dataclass(frozen=True)
class ProviderCatalogEntry:
    """Immutable construction, price, transport-ceiling and policy metadata."""

    route: ProviderRoute
    allowed_scopes: frozenset[CredentialScope]
    input_price_per_million: Decimal
    cached_input_price_per_million: Decimal | None
    output_price_per_million: Decimal | None
    timeout_seconds: float
    deadline_seconds: float
    max_response_bytes: int
    max_input_bytes: int
    max_output_tokens: int | None
    privacy_policy_version: str

    def __post_init__(self) -> None:
        valid = (
            isinstance(self.route, ProviderRoute)
            and type(self.allowed_scopes) is frozenset
            and bool(self.allowed_scopes)
            and self.allowed_scopes <= _SCOPES
            and isinstance(self.input_price_per_million, Decimal)
            and self.input_price_per_million.is_finite()
            and Decimal(0) <= self.input_price_per_million <= Decimal(10**6)
            and type(self.timeout_seconds) in (int, float)
            and math.isfinite(self.timeout_seconds)
            and 0 < self.timeout_seconds <= 600
            and type(self.deadline_seconds) in (int, float)
            and math.isfinite(self.deadline_seconds)
            and 0 < self.deadline_seconds <= 600
            and type(self.max_response_bytes) is int
            and 1024 <= self.max_response_bytes <= 8 * 1024 * 1024
            and type(self.max_input_bytes) is int
            and 1 <= self.max_input_bytes <= 8 * 1024 * 1024
            and isinstance(self.privacy_policy_version, str)
            and 1 <= len(self.privacy_policy_version) <= 128
            and all(33 <= ord(char) <= 126 for char in self.privacy_policy_version)
        )
        for price in (self.cached_input_price_per_million, self.output_price_per_million):
            if price is not None and (
                not isinstance(price, Decimal)
                or not price.is_finite()
                or not Decimal(0) <= price <= Decimal(10**6)
            ):
                valid = False
        if self.route.role in _STRUCTURED_ROLES:
            valid = (
                valid
                and self.route.dimensions is None
                and self.cached_input_price_per_million is not None
                and self.output_price_per_million is not None
                and type(self.max_output_tokens) is int
                and self.max_output_tokens is not None
                and 1 <= self.max_output_tokens <= 100000
            )
        elif self.route.role in _EMBEDDING_ROLES:
            valid = (
                valid
                and self.route.dimensions is not None
                and self.cached_input_price_per_million is None
                and self.output_price_per_million is None
                and self.max_output_tokens is None
            )
        else:
            valid = False
        if not valid:
            raise ValueError("invalid provider catalog entry")


def _route(
    role: ProviderRole,
    provider: str,
    model: str,
    dimensions: int | None,
    pricebook_version: str,
) -> ProviderRoute:
    return ProviderRoute(
        role=role,
        provider=provider,
        model=model,
        dimensions=dimensions,
        pricebook_version=pricebook_version,
    )


def _entry(
    role: ProviderRole,
    provider: str,
    model: str,
    dimensions: int | None,
    pricebook_version: str,
    *,
    scopes: frozenset[CredentialScope],
    input_price: str,
    cached_input_price: str | None = None,
    output_price: str | None = None,
    timeout_seconds: float,
    deadline_seconds: float,
    max_response_bytes: int,
    max_input_bytes: int,
    max_output_tokens: int | None = None,
    privacy_policy_version: str,
) -> ProviderCatalogEntry:
    return ProviderCatalogEntry(
        route=_route(role, provider, model, dimensions, pricebook_version),
        allowed_scopes=scopes,
        input_price_per_million=Decimal(input_price),
        cached_input_price_per_million=(
            None if cached_input_price is None else Decimal(cached_input_price)
        ),
        output_price_per_million=None if output_price is None else Decimal(output_price),
        timeout_seconds=timeout_seconds,
        deadline_seconds=deadline_seconds,
        max_response_bytes=max_response_bytes,
        max_input_bytes=max_input_bytes,
        max_output_tokens=max_output_tokens,
        privacy_policy_version=privacy_policy_version,
    )


_MOCK_SCOPES: frozenset[CredentialScope] = frozenset({"user", "evaluation"})
_EVALUATION_ONLY: frozenset[CredentialScope] = frozenset({"evaluation"})

DEFAULT_PROVIDER_CATALOG: tuple[ProviderCatalogEntry, ...] = (
    _entry(
        "retrieval_embedding",
        "mock",
        "mock-embed-v1",
        512,
        MOCK_PRICEBOOK_VERSION,
        scopes=_MOCK_SCOPES,
        input_price="0",
        timeout_seconds=1.0,
        deadline_seconds=1.0,
        max_response_bytes=1024,
        max_input_bytes=128000,
        privacy_policy_version=MOCK_PRIVACY_POLICY_VERSION,
    ),
    _entry(
        "index_embedding",
        "mock",
        "mock-embed-v1",
        512,
        MOCK_PRICEBOOK_VERSION,
        scopes=_MOCK_SCOPES,
        input_price="0",
        timeout_seconds=1.0,
        deadline_seconds=1.0,
        max_response_bytes=1024,
        max_input_bytes=128000,
        privacy_policy_version=MOCK_PRIVACY_POLICY_VERSION,
    ),
    _entry(
        "retrieval_generation",
        "mock",
        "mock-structured-v1",
        None,
        MOCK_PRICEBOOK_VERSION,
        scopes=_MOCK_SCOPES,
        input_price="0",
        cached_input_price="0",
        output_price="0",
        timeout_seconds=1.0,
        deadline_seconds=1.0,
        max_response_bytes=1024,
        max_input_bytes=2 * 1024 * 1024,
        max_output_tokens=_MOCK_MAX_OUTPUT_TOKENS,
        privacy_policy_version=MOCK_PRIVACY_POLICY_VERSION,
    ),
    _entry(
        "extraction_generation",
        "mock",
        "mock-structured-v1",
        None,
        MOCK_PRICEBOOK_VERSION,
        scopes=_MOCK_SCOPES,
        input_price="0",
        cached_input_price="0",
        output_price="0",
        timeout_seconds=1.0,
        deadline_seconds=1.0,
        max_response_bytes=1024,
        max_input_bytes=2 * 1024 * 1024,
        max_output_tokens=_MOCK_MAX_OUTPUT_TOKENS,
        privacy_policy_version=MOCK_PRIVACY_POLICY_VERSION,
    ),
    _entry(
        "retrieval_embedding",
        "openai",
        OPENAI_EMBEDDING_MODEL,
        OPENAI_EMBEDDING_DIMENSIONS,
        OPENAI_PRICEBOOK_VERSION,
        scopes=_EVALUATION_ONLY,
        input_price="0.02",
        timeout_seconds=10.0,
        deadline_seconds=60.0,
        max_response_bytes=2_000_000,
        max_input_bytes=128000,
        privacy_policy_version=OPENAI_PRIVACY_POLICY_VERSION,
    ),
    _entry(
        "index_embedding",
        "openai",
        OPENAI_EMBEDDING_MODEL,
        OPENAI_EMBEDDING_DIMENSIONS,
        OPENAI_PRICEBOOK_VERSION,
        scopes=_EVALUATION_ONLY,
        input_price="0.02",
        timeout_seconds=10.0,
        deadline_seconds=60.0,
        max_response_bytes=2_000_000,
        max_input_bytes=128000,
        privacy_policy_version=OPENAI_PRIVACY_POLICY_VERSION,
    ),
    _entry(
        "retrieval_generation",
        "openai",
        OPENAI_STRUCTURED_MODEL,
        None,
        OPENAI_PRICEBOOK_VERSION,
        scopes=_EVALUATION_ONLY,
        input_price="2",
        cached_input_price="0.5",
        output_price="8",
        timeout_seconds=30.0,
        deadline_seconds=60.0,
        max_response_bytes=2 * 1024 * 1024,
        max_input_bytes=2 * 1024 * 1024,
        max_output_tokens=32768,
        privacy_policy_version=OPENAI_PRIVACY_POLICY_VERSION,
    ),
    _entry(
        "extraction_generation",
        "openai",
        OPENAI_STRUCTURED_MODEL,
        None,
        OPENAI_PRICEBOOK_VERSION,
        scopes=_EVALUATION_ONLY,
        input_price="2",
        cached_input_price="0.5",
        output_price="8",
        timeout_seconds=30.0,
        deadline_seconds=60.0,
        max_response_bytes=2 * 1024 * 1024,
        max_input_bytes=2 * 1024 * 1024,
        max_output_tokens=32768,
        privacy_policy_version=OPENAI_PRIVACY_POLICY_VERSION,
    ),
)


class ProviderRegistry:
    """Build providers only for exact registered routes and scoped grants."""

    def __init__(
        self,
        entries: Iterable[ProviderCatalogEntry] | None = None,
        *,
        allow_mock: bool = False,
    ) -> None:
        if type(allow_mock) is not bool:
            raise ValueError("invalid mock policy")
        catalog_entries = tuple(DEFAULT_PROVIDER_CATALOG if entries is None else entries)
        mapping: dict[ProviderRoute, ProviderCatalogEntry] = {}
        for entry in catalog_entries:
            if not isinstance(entry, ProviderCatalogEntry):
                raise ValueError("invalid provider catalog")
            if entry.route in mapping:
                raise ValueError("duplicate provider catalog route")
            mapping[entry.route] = entry
        if not mapping:
            raise ValueError("empty provider catalog")
        self._entries = MappingProxyType(mapping)
        self._allow_mock = allow_mock

    @property
    def catalog_entries(self) -> tuple[ProviderCatalogEntry, ...]:
        return tuple(self._entries.values())

    def build_structured(
        self,
        route: ProviderRoute,
        grant: CredentialGrant | None,
        *,
        expected_scope: CredentialScope,
        validate_output: Callable[[dict[str, object], dict[str, object]], None],
        transport: object | None = None,
    ) -> StructuredLLMProvider:
        if isinstance(route, ProviderRoute) and route.role not in _STRUCTURED_ROLES:
            raise ProviderRegistryError("invalid_route_role")
        entry = self._entry_for(route, expected_scope, grant)
        if not callable(validate_output):
            raise ProviderRegistryError("invalid_validator")
        if route.provider == "mock":
            # The fixed mock cannot reproduce a different model or output policy.
            if (
                route.model != MockStructuredLLMProvider.model
                or entry.max_output_tokens != _MOCK_MAX_OUTPUT_TOKENS
            ):
                raise ProviderRegistryError("invalid_route")
            return MockStructuredLLMProvider()
        if route.provider != "openai":
            raise ProviderRegistryError("route_not_registered")
        if grant is None:
            raise ProviderRegistryError("grant_required")
        return OpenAIStructuredProvider(
            api_key=grant.secret,
            model=route.model,
            input_price_per_million=entry.input_price_per_million,
            cached_input_price_per_million=cast(Decimal, entry.cached_input_price_per_million),
            output_price_per_million=cast(Decimal, entry.output_price_per_million),
            validate_output=validate_output,
            transport=cast("httpx.BaseTransport | None", transport),
            max_response_bytes=entry.max_response_bytes,
            timeout_seconds=entry.timeout_seconds,
            deadline_seconds=entry.deadline_seconds,
            max_input_bytes=entry.max_input_bytes,
            max_output_tokens_limit=cast(int, entry.max_output_tokens),
        )

    def build_embedding(
        self,
        route: ProviderRoute,
        grant: CredentialGrant | None,
        *,
        expected_scope: CredentialScope,
        usage_sink: Callable[[EmbeddingUsageEvent], None],
        transport: object | None = None,
    ) -> EmbeddingProvider:
        if isinstance(route, ProviderRoute) and route.provider == "none":
            raise ProviderRegistryError("provider_none_not_constructible")
        if isinstance(route, ProviderRoute) and route.role not in _EMBEDDING_ROLES:
            raise ProviderRegistryError("invalid_route_role")
        entry = self._entry_for(route, expected_scope, grant)
        if not callable(usage_sink):
            raise ProviderRegistryError("invalid_usage_sink")
        if route.provider == "mock":
            if route.dimensions is None:
                raise ProviderRegistryError("invalid_route")
            return MockEmbeddingProvider(dimensions=route.dimensions)
        if route.provider != "openai":
            raise ProviderRegistryError("route_not_registered")
        if grant is None:
            raise ProviderRegistryError("grant_required")
        if route.dimensions != OpenAIEmbeddingProvider.dimensions:
            raise ProviderRegistryError("invalid_route")
        return OpenAIEmbeddingProvider(
            api_key=grant.secret,
            model=route.model,
            price_per_million_tokens=entry.input_price_per_million,
            usage_sink=usage_sink,
            transport=cast("httpx.BaseTransport | None", transport),
            timeout_seconds=entry.timeout_seconds,
            max_response_bytes=entry.max_response_bytes,
            deadline_seconds=entry.deadline_seconds,
            max_input_bytes=entry.max_input_bytes,
        )

    def _entry_for(
        self,
        route: ProviderRoute,
        expected_scope: CredentialScope,
        grant: CredentialGrant | None,
    ) -> ProviderCatalogEntry:
        if type(route) is not ProviderRoute:
            raise ProviderRegistryError("invalid_route")
        try:
            ProviderRoute(
                role=route.role,
                provider=route.provider,
                model=route.model,
                dimensions=route.dimensions,
                pricebook_version=route.pricebook_version,
            )
        except (TypeError, ValueError):
            raise ProviderRegistryError("invalid_route") from None
        if expected_scope not in _SCOPES:
            raise ProviderRegistryError("invalid_expected_scope")
        entry = self._entries.get(route)
        if entry is None:
            raise ProviderRegistryError("route_not_registered")
        if route.provider == "mock":
            if grant is not None:
                raise ProviderRegistryError("grant_forbidden")
            if not self._allow_mock:
                raise ProviderRegistryError("mock_disabled")
            if expected_scope not in entry.allowed_scopes:
                raise ProviderRegistryError("route_scope_forbidden")
            return entry
        if grant is None:
            raise ProviderRegistryError("grant_required")
        if type(grant) is not CredentialGrant:
            raise ProviderRegistryError("invalid_grant")
        try:
            CredentialGrant(
                secret=grant.secret,
                provider=grant.provider,
                credential_id=grant.credential_id,
                credential_version=grant.credential_version,
                binding_id=grant.binding_id,
                scope=grant.scope,
                owner_user_id=grant.owner_user_id,
                org_id=grant.org_id,
            )
        except (TypeError, ValueError):
            raise ProviderRegistryError("invalid_grant") from None
        if grant.provider != route.provider:
            raise ProviderRegistryError("grant_provider_mismatch")
        if grant.scope != expected_scope:
            raise ProviderRegistryError("grant_scope_mismatch")
        if expected_scope not in entry.allowed_scopes:
            raise ProviderRegistryError("route_scope_forbidden")
        return entry
