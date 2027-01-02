"""Offline provider-registry contract tests; no credentials or network."""

from __future__ import annotations

import json
import traceback
from dataclasses import replace
from decimal import Decimal
from typing import cast

import httpx
import pytest

from fel_providers import registry as registry_module
from fel_providers.interfaces import (
    CredentialGrant,
    EmbeddingUsageEvent,
    ProviderRoute,
    StructuredGenerationRequest,
    StructuredUsage,
)
from fel_providers.openai_embeddings import OpenAIEmbeddingError
from fel_providers.openai_structured import OpenAIStructuredError
from fel_providers.registry import (
    DEFAULT_PROVIDER_CATALOG,
    MOCK_PRICEBOOK_VERSION,
    OPENAI_EMBEDDING_DIMENSIONS,
    OPENAI_EMBEDDING_MODEL,
    OPENAI_PRICEBOOK_VERSION,
    OPENAI_STRUCTURED_MODEL,
    ProviderRegistry,
    ProviderRegistryError,
)

SECRET = "registry-secret-canary"
SCHEMA = {"type": "object", "properties": {"value": {"type": "string"}}}
REQUEST = StructuredGenerationRequest(
    "answer", "v1", SCHEMA, [{"role": "user", "content": "question"}], 100
)


def validate(_schema: dict[str, object], _parsed: dict[str, object]) -> None:
    return None


def grant(**changes: object) -> CredentialGrant:
    values: dict[str, object] = {
        "secret": SECRET,
        "provider": "openai",
        "credential_id": "credential-eval-1",
        "credential_version": 1,
        "binding_id": None,
        "scope": "evaluation",
        "owner_user_id": "owner-1",
        "org_id": "org-1",
    }
    values.update(changes)
    return CredentialGrant(**values)  # type: ignore[arg-type]


def user_grant() -> CredentialGrant:
    return grant(
        scope="user",
        binding_id="binding-1",
        owner_user_id="user-1",
        org_id="org-1",
    )


def structured_route(role: str = "retrieval_generation", **changes: object) -> ProviderRoute:
    values: dict[str, object] = {
        "role": role,
        "provider": "openai",
        "model": OPENAI_STRUCTURED_MODEL,
        "dimensions": None,
        "pricebook_version": OPENAI_PRICEBOOK_VERSION,
    }
    values.update(changes)
    return ProviderRoute(**values)  # type: ignore[arg-type]


def embedding_route(role: str = "retrieval_embedding", **changes: object) -> ProviderRoute:
    values: dict[str, object] = {
        "role": role,
        "provider": "openai",
        "model": OPENAI_EMBEDDING_MODEL,
        "dimensions": OPENAI_EMBEDDING_DIMENSIONS,
        "pricebook_version": OPENAI_PRICEBOOK_VERSION,
    }
    values.update(changes)
    return ProviderRoute(**values)  # type: ignore[arg-type]


def mock_structured_route(role: str = "retrieval_generation") -> ProviderRoute:
    return structured_route(
        role,
        provider="mock",
        model="mock-structured-v1",
        pricebook_version=MOCK_PRICEBOOK_VERSION,
    )


def mock_embedding_route(role: str = "retrieval_embedding") -> ProviderRoute:
    return embedding_route(
        role,
        provider="mock",
        model="mock-embed-v1",
        pricebook_version=MOCK_PRICEBOOK_VERSION,
    )


def structured_response(model: str = OPENAI_STRUCTURED_MODEL) -> dict[str, object]:
    return {
        "id": "resp_registry",
        "model": model,
        "status": "completed",
        "error": None,
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": '{"value":"ok"}'}],
            }
        ],
        "usage": {
            "input_tokens": 20,
            "output_tokens": 5,
            "total_tokens": 25,
            "input_tokens_details": {"cached_tokens": 10},
        },
    }


def embedding_response(model: str = OPENAI_EMBEDDING_MODEL) -> dict[str, object]:
    return {
        "object": "list",
        "model": model,
        "data": [{"object": "embedding", "index": 0, "embedding": [1.0] * 512}],
        "usage": {"prompt_tokens": 7, "total_tokens": 7},
    }


def structured_transport(handler):
    def streamed(request: httpx.Request) -> httpx.Response:
        result = handler(request)
        if result.is_stream_consumed:
            return httpx.Response(
                result.status_code,
                headers=result.headers,
                stream=httpx.ByteStream(result.content),
            )
        return result

    return httpx.MockTransport(streamed)


def test_default_catalog_is_closed_exact_and_scoped() -> None:
    entries = DEFAULT_PROVIDER_CATALOG
    assert len(entries) == 8
    assert len({entry.route for entry in entries}) == len(entries)
    assert {entry.route.role for entry in entries} == {
        "retrieval_embedding",
        "index_embedding",
        "retrieval_generation",
        "extraction_generation",
    }
    assert "citation_verification" not in {entry.route.role for entry in entries}
    for entry in entries:
        if entry.route.provider == "openai":
            assert entry.allowed_scopes == frozenset({"evaluation"})
            assert entry.route.pricebook_version == OPENAI_PRICEBOOK_VERSION
        else:
            assert entry.route.provider == "mock"
            assert entry.allowed_scopes == frozenset({"user", "evaluation"})
            assert entry.input_price_per_million == Decimal("0")
    assert ProviderRegistry().catalog_entries == entries


def test_non_mock_structured_requires_grant_before_construction_with_env_keys(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "owner-key-canary")
    monkeypatch.setenv("FEL_OPENAI_API_KEY", "owner-key-canary")

    def forbidden_constructor(**_kwargs: object) -> object:
        pytest.fail("paid provider constructor reached without a grant")

    monkeypatch.setattr(registry_module, "OpenAIStructuredProvider", forbidden_constructor)
    with pytest.raises(ProviderRegistryError) as caught:
        ProviderRegistry().build_structured(
            structured_route(),
            None,
            expected_scope="evaluation",
            validate_output=validate,
            transport=httpx.MockTransport(lambda _request: httpx.Response(500)),
        )
    assert caught.value.code == "grant_required"
    assert "owner-key-canary" not in "".join(traceback.format_exception(caught.value))


def test_non_mock_embedding_requires_grant_before_construction_with_env_keys(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "owner-key-canary")
    monkeypatch.setenv("FEL_OPENAI_API_KEY", "owner-key-canary")

    def forbidden_constructor(**_kwargs: object) -> object:
        pytest.fail("paid provider constructor reached without a grant")

    monkeypatch.setattr(registry_module, "OpenAIEmbeddingProvider", forbidden_constructor)
    with pytest.raises(ProviderRegistryError) as caught:
        ProviderRegistry().build_embedding(
            embedding_route(),
            None,
            expected_scope="evaluation",
            usage_sink=lambda _event: None,
            transport=httpx.MockTransport(lambda _request: httpx.Response(500)),
        )
    assert caught.value.code == "grant_required"


@pytest.mark.parametrize(
    "changes",
    [
        {"role": "citation_verification"},
        {"provider": "other"},
        {"model": "other-model"},
        {"pricebook_version": "other-pricebook"},
    ],
)
def test_structured_route_identity_mismatches_fail_closed(changes: dict[str, object]) -> None:
    with pytest.raises(ProviderRegistryError) as caught:
        ProviderRegistry().build_structured(
            structured_route(**changes),
            grant(),
            expected_scope="evaluation",
            validate_output=validate,
        )
    assert caught.value.code == "route_not_registered"
    assert SECRET not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize(
    "changes",
    [
        {"provider": "other"},
        {"model": "text-embedding-3-large"},
        {"dimensions": 256},
        {"pricebook_version": "other-pricebook"},
    ],
)
def test_embedding_route_identity_mismatches_fail_closed(changes: dict[str, object]) -> None:
    with pytest.raises(ProviderRegistryError) as caught:
        ProviderRegistry().build_embedding(
            embedding_route(**changes),
            grant(),
            expected_scope="evaluation",
            usage_sink=lambda _event: None,
        )
    assert caught.value.code == "route_not_registered"


def test_builder_rejects_route_for_wrong_role_family_before_lookup() -> None:
    registry = ProviderRegistry()
    with pytest.raises(ProviderRegistryError) as structured:
        registry.build_structured(
            embedding_route(),
            grant(),
            expected_scope="evaluation",
            validate_output=validate,
        )
    assert structured.value.code == "invalid_route_role"
    with pytest.raises(ProviderRegistryError) as embedding:
        registry.build_embedding(
            structured_route(),
            grant(),
            expected_scope="evaluation",
            usage_sink=lambda _event: None,
        )
    assert embedding.value.code == "invalid_route_role"


def test_grant_provider_scope_and_route_scope_mismatches_fail_closed() -> None:
    registry = ProviderRegistry()
    with pytest.raises(ProviderRegistryError) as provider_mismatch:
        registry.build_structured(
            structured_route(),
            grant(provider="mock"),
            expected_scope="evaluation",
            validate_output=validate,
        )
    assert provider_mismatch.value.code == "grant_provider_mismatch"

    with pytest.raises(ProviderRegistryError) as scope_mismatch:
        registry.build_structured(
            structured_route(),
            grant(),
            expected_scope="user",
            validate_output=validate,
        )
    assert scope_mismatch.value.code == "grant_scope_mismatch"

    with pytest.raises(ProviderRegistryError) as route_scope:
        registry.build_structured(
            structured_route(),
            user_grant(),
            expected_scope="user",
            validate_output=validate,
        )
    assert route_scope.value.code == "route_scope_forbidden"


def test_mock_requires_explicit_validated_mode_opt_in() -> None:
    with pytest.raises(ProviderRegistryError) as caught:
        ProviderRegistry().build_embedding(
            mock_embedding_route(),
            None,
            expected_scope="user",
            usage_sink=lambda _event: None,
        )
    assert caught.value.code == "mock_disabled"
    with pytest.raises(ValueError, match="invalid mock policy"):
        ProviderRegistry(allow_mock=cast(bool, "yes"))


def test_none_is_keyword_index_metadata_never_a_dense_provider() -> None:
    route = embedding_route(
        provider="none", model="none", dimensions=None, pricebook_version="none"
    )
    with pytest.raises(ProviderRegistryError) as caught:
        ProviderRegistry().build_embedding(
            route,
            None,
            expected_scope="evaluation",
            usage_sink=lambda _event: None,
        )
    assert caught.value.code == "provider_none_not_constructible"


def test_mock_routes_need_no_grant_and_remain_deterministic() -> None:
    registry = ProviderRegistry(allow_mock=True)
    first = registry.build_structured(
        mock_structured_route(),
        None,
        expected_scope="evaluation",
        validate_output=validate,
    )
    second = registry.build_structured(
        mock_structured_route(),
        None,
        expected_scope="user",
        validate_output=validate,
    )
    assert first.generate_structured(REQUEST) == second.generate_structured(REQUEST)
    embedder = registry.build_embedding(
        mock_embedding_route(),
        None,
        expected_scope="evaluation",
        usage_sink=lambda _event: None,
    )
    assert embedder.embed(["revenue"]) == embedder.embed(["revenue"])
    assert embedder.dimensions == 512

    with pytest.raises(ProviderRegistryError) as caught:
        registry.build_structured(
            mock_structured_route(),
            grant(provider="mock"),
            expected_scope="evaluation",
            validate_output=validate,
        )
    assert caught.value.code == "grant_forbidden"


def test_mock_construction_still_requires_explicit_callable_shapes() -> None:
    registry = ProviderRegistry(allow_mock=True)
    with pytest.raises(ProviderRegistryError, match="invalid_validator"):
        registry.build_structured(
            mock_structured_route(),
            None,
            expected_scope="evaluation",
            validate_output=None,  # type: ignore[arg-type]
        )
    with pytest.raises(ProviderRegistryError, match="invalid_usage_sink"):
        registry.build_embedding(
            mock_embedding_route(),
            None,
            expected_scope="evaluation",
            usage_sink=None,  # type: ignore[arg-type]
        )


def test_registered_structured_construction_uses_exact_pins_and_neutral_usage() -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=structured_response())

    provider = ProviderRegistry().build_structured(
        structured_route(),
        grant(),
        expected_scope="evaluation",
        validate_output=validate,
        transport=structured_transport(handler),
    )
    result = provider.generate_structured(REQUEST)
    assert result.provider == "openai"
    assert result.model == OPENAI_STRUCTURED_MODEL
    assert result.usage == StructuredUsage(
        input_tokens=20,
        output_tokens=5,
        cached_input_tokens=10,
        estimated_cost_usd=result.estimated_cost_usd,
    )
    assert len(seen) == 1
    assert seen[0].headers["authorization"] == f"Bearer {SECRET}"
    assert json.loads(seen[0].content)["model"] == OPENAI_STRUCTURED_MODEL
    assert SECRET not in repr(grant()) + repr(provider) + repr(result.raw)


def test_registered_structured_catalog_enforces_pinned_output_ceiling() -> None:
    seen = []
    provider = ProviderRegistry().build_structured(
        structured_route(),
        grant(),
        expected_scope="evaluation",
        validate_output=validate,
        transport=structured_transport(
            lambda request: seen.append(request) or httpx.Response(200, json=structured_response())
        ),
    )
    too_large = replace(REQUEST, max_output_tokens=32769)
    with pytest.raises(OpenAIStructuredError) as caught:
        provider.generate_structured(too_large)
    assert caught.value.code == "invalid_request"
    assert seen == []


def test_structured_response_identity_mismatch_fails_with_typed_usage_and_no_canary() -> None:
    data = structured_response(model="other-model")

    with pytest.raises(OpenAIStructuredError) as caught:
        ProviderRegistry().build_structured(
            structured_route(),
            grant(),
            expected_scope="evaluation",
            validate_output=validate,
            transport=structured_transport(lambda _request: httpx.Response(200, json=data)),
        ).generate_structured(REQUEST)
    assert caught.value.usage == StructuredUsage(
        input_tokens=20,
        output_tokens=5,
        cached_input_tokens=10,
        estimated_cost_usd=Decimal("0.000065"),
    )
    assert str(caught.value) == "OpenAI structured generation failed: invalid_response"
    assert caught.value.input_tokens == 20
    assert caught.value.output_tokens == 5
    assert caught.value.cached_input_tokens == 10
    assert caught.value.estimated_cost_usd == Decimal("0.000065")
    rendered = "".join(traceback.format_exception(caught.value)) + repr(caught.value)
    assert SECRET not in rendered


def test_embedding_construction_emits_one_neutral_event_per_attempt() -> None:
    events: list[EmbeddingUsageEvent] = []
    provider = ProviderRegistry().build_embedding(
        embedding_route(),
        grant(),
        expected_scope="evaluation",
        usage_sink=events.append,
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json=embedding_response())
        ),
    )
    assert provider.embed(["input"])[0] == [1.0] * 512
    assert len(events) == 1
    event = events[0]
    assert isinstance(event, EmbeddingUsageEvent)
    assert event.provider == "openai"
    assert event.model == OPENAI_EMBEDDING_MODEL
    assert event.input_tokens == event.total_tokens == 7
    assert event.estimated_cost_usd == Decimal("0.00000014")
    assert event.status_code == 200
    assert SECRET not in repr(event) + repr(provider)


def test_embedding_response_identity_mismatch_is_metered_once_before_failure() -> None:
    events: list[EmbeddingUsageEvent] = []
    data = embedding_response(model="other-model")
    provider = ProviderRegistry().build_embedding(
        embedding_route(),
        grant(),
        expected_scope="evaluation",
        usage_sink=events.append,
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=data)),
    )
    with pytest.raises(OpenAIEmbeddingError) as caught:
        provider.embed(["input"])
    assert caught.value.code == "invalid_response"
    assert len(events) == 1
    assert events[0].input_tokens == 7
    assert caught.value.usage == events[0]
    assert SECRET not in "".join(traceback.format_exception(caught.value))


def test_credential_grant_repr_omits_secret_and_user_scope_requires_binding() -> None:
    evaluation_grant = grant()
    rendered = repr(evaluation_grant)
    assert SECRET not in rendered
    assert "credential-eval-1" in rendered
    with pytest.raises(ValueError, match="invalid credential grant"):
        grant(scope="user", binding_id=None)
    with pytest.raises(ValueError, match="invalid credential grant"):
        grant(scope="user", binding_id="binding-1", owner_user_id=None)
    with pytest.raises(ValueError, match="invalid credential grant"):
        grant(secret="bad\nsecret")


def test_mutated_or_invalid_grant_fails_closed() -> None:
    mutated = grant()
    object.__setattr__(mutated, "credential_version", 0)
    with pytest.raises(ProviderRegistryError) as caught:
        ProviderRegistry().build_structured(
            structured_route(),
            mutated,
            expected_scope="evaluation",
            validate_output=validate,
        )
    assert caught.value.code == "invalid_grant"
    assert SECRET not in repr(caught.value)


def test_mutated_or_invalid_route_fails_closed() -> None:
    mutated = embedding_route()
    object.__setattr__(mutated, "dimensions", None)
    with pytest.raises(ProviderRegistryError) as caught:
        ProviderRegistry().build_embedding(
            mutated,
            grant(),
            expected_scope="evaluation",
            usage_sink=lambda _event: None,
        )
    assert caught.value.code == "invalid_route"


def test_custom_catalog_rejects_duplicate_routes() -> None:
    with pytest.raises(ValueError, match="duplicate provider catalog route"):
        ProviderRegistry([DEFAULT_PROVIDER_CATALOG[0], DEFAULT_PROVIDER_CATALOG[0]])


def test_custom_mock_catalog_cannot_grant_a_forbidden_scope() -> None:
    entry = next(e for e in DEFAULT_PROVIDER_CATALOG if e.route == mock_embedding_route())
    registry = ProviderRegistry(
        [replace(entry, allowed_scopes=frozenset({"evaluation"}))], allow_mock=True
    )
    with pytest.raises(ProviderRegistryError, match="route_scope_forbidden"):
        registry.build_embedding(
            entry.route, None, expected_scope="user", usage_sink=lambda _event: None
        )


@pytest.mark.parametrize(
    ("model", "limit"), [("mock-structured-v0", 100000), ("mock-structured-v1", 1)]
)
def test_historical_mock_cannot_mislabel_the_fixed_model_or_limit(model: str, limit: int) -> None:
    entry = next(e for e in DEFAULT_PROVIDER_CATALOG if e.route == mock_structured_route())
    route = replace(entry.route, model=model, pricebook_version="mock-history-v0")
    historical = replace(entry, route=route, max_output_tokens=limit)
    registry = ProviderRegistry([historical], allow_mock=True)
    with pytest.raises(ProviderRegistryError, match="invalid_route"):
        registry.build_structured(
            route, None, expected_scope="evaluation", validate_output=validate
        )


def test_compatible_historical_mock_pricebook_replays_the_pinned_model() -> None:
    entry = next(e for e in DEFAULT_PROVIDER_CATALOG if e.route == mock_structured_route())
    route = replace(entry.route, pricebook_version="mock-history-v0")
    registry = ProviderRegistry([replace(entry, route=route)], allow_mock=True)
    provider = registry.build_structured(
        route, None, expected_scope="evaluation", validate_output=validate
    )
    assert provider.generate_structured(REQUEST).model == "mock-structured-v1"


def test_custom_catalog_cannot_mislabel_fixed_embedding_dimensions() -> None:
    entry = next(e for e in DEFAULT_PROVIDER_CATALOG if e.route == embedding_route())
    route = replace(entry.route, dimensions=256)
    with pytest.raises(ProviderRegistryError, match="invalid_route"):
        ProviderRegistry([replace(entry, route=route)]).build_embedding(
            route, grant(), expected_scope="evaluation", usage_sink=lambda _event: None
        )


def test_custom_embedding_input_ceiling_applies_before_transport() -> None:
    entry = next(e for e in DEFAULT_PROVIDER_CATALOG if e.route == embedding_route())
    events: list[EmbeddingUsageEvent] = []
    provider = ProviderRegistry([replace(entry, max_input_bytes=1)]).build_embedding(
        entry.route,
        grant(),
        expected_scope="evaluation",
        usage_sink=events.append,
        transport=httpx.MockTransport(lambda _request: pytest.fail("over-limit embedding sent")),
    )
    with pytest.raises(OpenAIEmbeddingError, match="invalid_input"):
        provider.embed(["é"])
    assert not events


def test_custom_structured_input_ceiling_applies_before_transport() -> None:
    entry = next(e for e in DEFAULT_PROVIDER_CATALOG if e.route == structured_route())
    provider = ProviderRegistry([replace(entry, max_input_bytes=1)]).build_structured(
        entry.route,
        grant(),
        expected_scope="evaluation",
        validate_output=validate,
        transport=httpx.MockTransport(lambda _request: pytest.fail("over-limit request sent")),
    )
    with pytest.raises(OpenAIStructuredError, match="invalid_request"):
        provider.generate_structured(REQUEST)


def test_invalid_http_status_still_emits_one_unknown_embedding_event() -> None:
    events: list[EmbeddingUsageEvent] = []
    provider = ProviderRegistry().build_embedding(
        embedding_route(),
        grant(),
        expected_scope="evaluation",
        usage_sink=events.append,
        transport=httpx.MockTransport(lambda _request: httpx.Response(600)),
    )
    with pytest.raises(OpenAIEmbeddingError) as caught:
        provider.embed(["input"])
    assert len(events) == 1
    assert caught.value.usage == events[0]
    assert events[0].status_code is None
    assert events[0].estimated_cost_usd is None


def test_registry_catalog_entries_are_immutable() -> None:
    registry = ProviderRegistry()
    with pytest.raises(TypeError):
        cast(dict[object, object], registry._entries)["x"] = None  # type: ignore[index]
    first = replace(DEFAULT_PROVIDER_CATALOG[0], input_price_per_million=Decimal("999"))
    assert first != DEFAULT_PROVIDER_CATALOG[0]
    with pytest.raises(ValueError, match="invalid provider catalog entry"):
        replace(
            DEFAULT_PROVIDER_CATALOG[0],
            allowed_scopes=cast(frozenset[str], {"evaluation"}),
        )
