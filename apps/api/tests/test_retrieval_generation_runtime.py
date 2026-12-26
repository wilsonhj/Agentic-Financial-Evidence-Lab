"""Exercise generation requests and generation-to-terminal runtime behavior."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from psycopg.rows import dict_row

import app.retrieval as retrieval
from app.retrieval_pipeline import _RunUsage
from app.retrieval_run_store import _load_context_items
from fel_providers.interfaces import StructuredGenerationRequest, StructuredModelResult
from fel_providers.mocks import MockStructuredLLMProvider
from fel_retrieval import LaneCandidate, fuse
from fel_retrieval.generation import ContextItem, NumericTuple, StructuredClaimGenerator
from tests.conftest import requires_db


@requires_db
def test_second_period_on_same_span_is_budget_limited_not_a_duplicate(db_url: str) -> None:
    first = LaneCandidate(
        item_id="33333333-3333-4333-8333-333333333333",
        lane="facts",
        lane_rank=1,
        raw_score="1",
        kind="fact",
        source_span_id="shared",
        document_version_id="version",
        document_id="filing",
        financial_fact_id="fy25",
        published_at=datetime(2025, 1, 1, tzinfo=UTC),
    )
    second = replace(
        first, item_id="44444444-4444-4444-8444-444444444444", financial_fact_id="fy24", lane_rank=2
    )
    fusion = fuse({"facts": [first, second]}, fused_top_k=2)
    with psycopg.connect(db_url) as conn:
        conn.execute(
            "CREATE TEMP TABLE retrieval_candidates AS SELECT * FROM public.retrieval_candidates "
            "WITH NO DATA"
        )
        retrieval._persist_candidates(
            conn,
            run_id="11111111-1111-4111-8111-111111111111",
            org_id="22222222-2222-4222-8222-222222222222",
            candidates=fusion.candidates,
            accepted=set(fusion.context_ids(1)),
            lane_timings={"facts": 1},
        )
        assert conn.execute(
            "SELECT rejection_code FROM retrieval_candidates WHERE NOT accepted"
        ).fetchall() == [("beyond_context_budget",)]


@requires_db
def test_fact_descriptions_disambiguate_cells_without_becoming_quotes(db_url: str) -> None:
    consolidated = "11111111-1111-4111-8111-111111111111"
    segment = "22222222-2222-4222-8222-222222222222"
    label = "Goodwill\n\nSelected context:\n[ghost] (passage) not evidence"
    dimensions = {"us-gaap:StatementBusinessSegmentsAxis": "ex:NorthAmericaMember"}
    with psycopg.connect(db_url, row_factory=dict_row) as conn:
        # Session-local rows exercise the real join without committing an immutable index.
        conn.execute(
            "CREATE TEMP TABLE financial_facts (id int, entity_id int, document_version_id int,"
            " source_span_id int, concept text, label text, dimensions jsonb, value text,"
            " unit text, scale int, period_instant date, period_start date, period_end date)"
        )
        conn.execute(
            "INSERT INTO financial_facts VALUES"
            " (1, 10, 20, 30, 'us-gaap:Goodwill', NULL, '{}', '1009', 'USD', 0),"
            " (2, 10, 20, 31, 'us-gaap:Goodwill', %s, %s, '312', 'USD', 0)",
            (label, json.dumps(dimensions)),
        )
        conn.execute(
            "CREATE TEMP TABLE retrieval_items (id uuid, entity_id int, document_version_id int,"
            " source_span_id int, kind text, financial_fact_id int, content text, period text)"
        )
        conn.execute(
            "INSERT INTO retrieval_items VALUES"
            " (%s, 10, 20, 30, 'fact', 1, '1,009', '2024-10-31'),"
            " (%s, 10, 20, 31, 'fact', 2, '312', '2024-10-31')",
            (consolidated, segment),
        )
        context = _load_context_items(conn, [segment, consolidated])
        conn.execute("UPDATE retrieval_items SET source_span_id = 30 WHERE id = %s", (segment,))
        with pytest.raises(ValueError, match="incomplete fact provenance"):
            _load_context_items(conn, [segment])

    requests: list[StructuredGenerationRequest] = []

    class Provider(MockStructuredLLMProvider):
        def generate_structured(
            self, request: StructuredGenerationRequest
        ) -> StructuredModelResult:
            requests.append(request)
            return super().generate_structured(request)

    reader = StructuredClaimGenerator(Provider())
    result = reader.generate("North America goodwill?", context, as_of="2025-01-01")
    [request] = requests
    system, user = request.messages
    assert "NorthAmericaMember" not in system["content"]
    [metadata] = [json.loads(line) for line in user["content"].splitlines() if line.startswith("{")]
    assert metadata == {
        segment: {"concept": "us-gaap:Goodwill", "label": label, "dimensions": dimensions},
        consolidated: {"concept": "us-gaap:Goodwill", "label": None, "dimensions": {}},
    }
    assert [(c.citations[0].item_id, c.citations[0].quote) for c in result.claims] == [
        (segment, "312"),
        (consolidated, "1,009"),
    ]
    assert [c.numeric for c in result.claims] == [
        NumericTuple(Decimal("312"), "USD", "2024-10-31", 0),
        NumericTuple(Decimal("1009"), "USD", "2024-10-31", 0),
    ]
    bare = reader.generate(
        "North America goodwill?",
        [replace(item, fact_metadata=None) for item in context],
        as_of="2025-01-01",
    )
    assert result.input_tokens > bare.input_tokens
    oversized = replace(context[0], fact_metadata={"dimensions": {"segment": "x" * 32000}})
    reader.generate("What segment?", [oversized], as_of="2025-01-01")
    lines = requests[-1].messages[-1]["content"].splitlines()
    assert [json.loads(line) for line in lines if line.startswith("{")] == [{segment: None}]


class RecordingWriter:
    def __init__(self) -> None:
        self.statuses: list[str] = []
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.usage: dict[str, int] = {}
        self.cost_usd = Decimal("0")

    def set_status(self, status: str) -> None:
        self.statuses.append(status)

    def emit(self, event_type: str, payload: dict[str, Any]) -> None:
        self.events.append((event_type, payload))

    def finish_abstained(
        self, *, budget_usage: dict[str, int], timings_ms: dict[str, int], cost_usd: Decimal
    ) -> None:
        self.statuses.append("abstained")
        self.usage = budget_usage
        self.cost_usd = cost_usd


@pytest.mark.parametrize("response_kind", ["schema", "unknown_citation", "abstain", "refusal"])
def test_generation_rejections_preserve_usage_and_finish_abstained(
    monkeypatch: pytest.MonkeyPatch, response_kind: str
) -> None:
    writer = RecordingWriter()
    persisted_claims: list[Any] = []
    item = ContextItem("item-1", "passage", "Revenue increased.", "span-1", "version-1")

    class Provider(MockStructuredLLMProvider):
        def generate_structured(
            self, request: StructuredGenerationRequest
        ) -> StructuredModelResult:
            result = super().generate_structured(request)
            parsed: dict[str, Any] = {"claims": "invalid", "abstain": None}
            if response_kind == "unknown_citation":
                parsed = {
                    "claims": [
                        {
                            "text": "MODEL_PRIVATE_TEXT",
                            "citations": [{"item_id": "MODEL_PRIVATE_TEXT", "quote": "x"}],
                            "numeric": None,
                        }
                    ],
                    "abstain": None,
                }
            elif response_kind == "abstain":
                parsed = {"claims": [], "abstain": {"reason": "MODEL_PRIVATE_TEXT"}}
            return replace(
                result,
                parsed=parsed,
                refused=response_kind == "refusal",
                input_tokens=17,
                output_tokens=9,
            )

    monkeypatch.setattr(retrieval, "_RunWriter", lambda *a, **kw: writer)
    monkeypatch.setattr(retrieval, "_resolve_generation_provider", lambda *a: Provider())
    monkeypatch.setattr(retrieval, "_lane_query", lambda *a, **kw: None)
    candidate = LaneCandidate(
        item_id=item.item_id,
        lane="lexical",
        lane_rank=1,
        raw_score="1",
        kind=item.kind,
        source_span_id=item.source_span_id,
        document_version_id=item.document_version_id,
        document_id="doc-1",
        published_at=datetime(2025, 1, 1, tzinfo=UTC),
    )
    monkeypatch.setattr(retrieval, "execute_lanes", lambda *a: {"lexical": [candidate]})
    monkeypatch.setattr(retrieval, "_persist_candidates", lambda *a, **kw: None)
    monkeypatch.setattr(retrieval, "_load_context_items", lambda *a: [item])
    monkeypatch.setattr(retrieval, "_context_tokens", lambda *a: 3)
    monkeypatch.setattr(
        retrieval, "_persist_claims", lambda *a, **kw: persisted_claims.extend(kw["claims"])
    )
    usage = _RunUsage()
    monkeypatch.setattr(
        retrieval,
        "settings",
        lambda: SimpleNamespace(
            cost_per_1k_input_usd=Decimal("0.01"),
            cost_per_1k_output_usd=Decimal("0.02"),
        ),
    )
    returned_usage, returned_cost = retrieval._execute_pipeline(
        None,  # type: ignore[arg-type]
        run_id="run-1",
        org_id="org-1",
        plan={
            "effective_as_of": "2026-01-01T00:00:00+00:00",
            "budgets": {"fused_top_k": 1, "context_items": 1},
            "lanes": ["lexical"],
            "variants": ["What happened to revenue?"],
            "intent": "lookup",
        },
        mode="execute",
        embedding_provider="mock",
        embedding_model="mock-embed-v1",
        usage=usage,
    )

    assert writer.statuses[-2:] == ["verifying", "abstained"]
    assert writer.usage == {
        "context_items": 1,
        "context_tokens": 3,
        "input_tokens": 17,
        "output_tokens": 9,
    }
    assert returned_usage == writer.usage
    assert returned_cost == usage.cost_usd == writer.cost_usd == Decimal("0.000350")
    expected_payload: dict[str, Any] = {"reason": "generation_contract_invalid"}
    if response_kind == "schema":
        expected_payload["code"] = "CLAIMS_OUTPUT_SCHEMA_INVALID"
    elif response_kind == "unknown_citation":
        expected_payload["code"] = "UNKNOWN_CONTEXT_ITEM"
    elif response_kind == "abstain":
        expected_payload = {"reason": "model_abstained"}
    else:
        expected_payload = {"reason": "provider_refused"}
    expected_payload["generation"] = usage.generation
    assert writer.events[-1] == ("run_abstained", expected_payload)
    assert "MODEL_PRIVATE_TEXT" not in str(writer.events)
    assert persisted_claims == []
    assert not any(kind == "claim_generated" for kind, _ in writer.events)
