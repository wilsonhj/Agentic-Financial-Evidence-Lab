"""M2-015 retrieval API integration tests (create/read/trace/SSE/rerun/feedback).

These exercise the full persisted-trace path against a real pgvector Postgres
with db/migrations applied: an active published index is built over a small
corpus, a query is created (which executes the pipeline synchronously and
persists the whole run), and the trace/SSE/rerun/feedback surfaces are asserted
against the frozen contract. They skip cleanly when TEST_DATABASE_URL is unset.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from app.auth import make_mock_token
from tests.conftest import TEST_DATABASE_URL, ensure_retrieval_database, requires_db

pytestmark = requires_db

import app.retrieval as retrieval  # noqa: E402
from fel_providers import MockEmbeddingProvider, MockStructuredLLMProvider  # noqa: E402
from fel_retrieval import build_and_publish, make_index_version_spec  # noqa: E402


@pytest.fixture()
def db_url(monkeypatch: pytest.MonkeyPatch) -> str:
    """Point the retrieval suite (and the app) at the isolated retrieval DB.

    Overrides the shared conftest ``db_url`` for this module only: these tests
    commit into delete-immutable tables, so they must not touch the base DB the
    workers/ingestion suites clean between runs.
    """
    assert TEST_DATABASE_URL is not None
    url = ensure_retrieval_database(TEST_DATABASE_URL)
    monkeypatch.setenv("FEL_DATABASE_URL", url)
    return url


_PROVIDER = "mock"
_MODEL = "mock-embed-v1"
_AS_OF = datetime(2026, 1, 1, tzinfo=UTC)
_PUBLISHED = datetime(2025, 6, 1, tzinfo=UTC)

_SENTENCES = [
    "Revenue was $100 million in fiscal 2025.",
    "Cost of sales was $40 million in fiscal 2025.",
    "Operating income reached $35 million for the year.",
    "Net income was $28 million, up from the prior year.",
    "Cash and equivalents totaled $52 million at year end.",
    "Total assets stood at $410 million as of December 31.",
]


def _sha(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def _headers(org_id: str, user_id: str, role: str = "owner") -> dict[str, str]:
    return {"Authorization": f"Bearer {make_mock_token(org_id, user_id, role)}"}


def _seed_indexed_workspace(
    conn: Any,
    org_id: str,
    *,
    embedding_provider: str = _PROVIDER,
    embedding_model: str = _MODEL,
    more_facts: Sequence[tuple[str, str | None]] = (),
) -> dict[str, str]:
    """Seed one entity's corpus, publish an active index, create a workspace.

    ``embedding_provider`` pins the published index's provider column; it defaults
    to the mock. A non-mock pin still builds with the mock embedder (512-dim
    vectors) so the run's pin resolves to an unavailable provider at query time.
    ``more_facts`` adds ``(concept, indexed period)`` facts on the first span.
    """
    entity_id = str(uuid.uuid4())
    document_id = str(uuid.uuid4())
    document_version_id = str(uuid.uuid4())
    section_id = str(uuid.uuid4())
    table_id = str(uuid.uuid4())
    fact_id = str(uuid.uuid4())
    corpus_version_id = str(uuid.uuid4())
    heading_path = ["ITEM 8", "FINANCIAL STATEMENTS"]

    canonical = "\n".join(_SENTENCES)
    spans: list[dict[str, Any]] = []
    offset = 0
    for sentence in _SENTENCES:
        start, end = offset, offset + len(sentence)
        spans.append(
            {
                "id": str(uuid.uuid4()),
                "section_id": section_id,
                "start_char": start,
                "end_char": end,
                "text": sentence,
                "text_hash": _sha(sentence),
                "heading_path": heading_path,
            }
        )
        offset = end + 1

    conn.execute(
        "INSERT INTO documents (id, entity_id, accession, source_url, content_hash, "
        "storage_key, published_at) VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (
            document_id,
            entity_id,
            f"acc-{uuid.uuid4()}",
            "https://example.test/doc",
            _sha(canonical),
            f"raw/{document_id}",
            _PUBLISHED,
        ),
    )
    conn.execute(
        "INSERT INTO document_versions (id, document_id, parser_version, "
        "normalizer_version, canonical_text_key) VALUES (%s, %s, %s, %s, %s)",
        (document_version_id, document_id, "p/1", "n/1", f"text/sha256/{document_id}"),
    )
    conn.execute(
        "INSERT INTO sections (id, document_version_id, heading, heading_path, ord, "
        "start_char, end_char) VALUES (%s, %s, %s, %s, 0, 0, %s)",
        (section_id, document_version_id, "FINANCIAL STATEMENTS", heading_path, len(canonical)),
    )
    for span in spans:
        conn.execute(
            "INSERT INTO source_spans (id, document_version_id, section_id, start_char, "
            "end_char, text_hash) VALUES (%s, %s, %s, %s, %s, %s)",
            (
                span["id"],
                document_version_id,
                section_id,
                span["start_char"],
                span["end_char"],
                span["text_hash"],
            ),
        )
    conn.execute(
        "INSERT INTO financial_facts (id, entity_id, document_version_id, concept, value, "
        "unit, period_type, source_span_id, fact_key) "
        "VALUES (%s, %s, %s, %s, %s, %s, 'duration', %s, %s)",
        (
            fact_id,
            entity_id,
            document_version_id,
            "Revenues",
            "100000000",
            "USD",
            spans[0]["id"],
            "revenues:FY2025:USD",
        ),
    )
    extra = [(str(uuid.uuid4()), concept, period) for concept, period in more_facts]
    for extra_id, concept, _ in extra:
        conn.execute(
            "INSERT INTO financial_facts (id, entity_id, document_version_id, concept, value, "
            "unit, period_type, period_start, period_end, source_span_id, fact_key) VALUES "
            "(%s, %s, %s, %s, '100000000', 'USD', 'duration', '2024-01-01', '2024-12-31', %s, %s)",
            (extra_id, entity_id, document_version_id, concept, spans[0]["id"], extra_id),
        )
    conn.execute(
        "INSERT INTO tables_meta (id, document_version_id, section_id, ord, headers, rows) "
        "VALUES (%s, %s, %s, 0, %s::jsonb, %s::jsonb)",
        (
            table_id,
            document_version_id,
            section_id,
            json.dumps(["metric", "value"]),
            json.dumps([{"source_span_id": spans[1]["id"]}, {"source_span_id": None}]),
        ),
    )
    conn.execute(
        "INSERT INTO corpus_versions (id, label, status) VALUES (%s, %s, 'draft')",
        (corpus_version_id, f"corpus-{corpus_version_id[:8]}"),
    )
    conn.execute(
        "INSERT INTO corpus_version_documents (corpus_version_id, document_version_id) "
        "VALUES (%s, %s)",
        (corpus_version_id, document_version_id),
    )

    corpus = {
        "entity_id": entity_id,
        "document_id": document_id,
        "document_version_id": document_version_id,
        "form": "10-K",
        "canonical_text": canonical,
        "source_spans": spans,
        "financial_facts": [
            {"id": f, "source_span_id": spans[0]["id"], "period": period}
            for f, _, period in [(fact_id, "Revenues", "FY2025"), *extra]
        ],
        "tables": [
            {
                "id": table_id,
                "section_id": section_id,
                "heading_path": heading_path,
                "rows": [{"source_span_id": spans[1]["id"]}, {"source_span_id": None}],
            }
        ],
    }
    spec = make_index_version_spec(
        corpus_version_id=corpus_version_id,
        embedding_provider=embedding_provider,
        embedding_model=embedding_model,
    )
    build_and_publish(
        conn, spec=spec, corpus=corpus, provider=MockEmbeddingProvider(512), activate=True
    )

    workspace_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO workspaces (id, org_id, name, entity_id, base_currency, "
        "fiscal_calendar, as_of) VALUES (%s, %s, %s, %s, 'USD', 'DEC', %s)",
        (workspace_id, org_id, "ws", entity_id, _AS_OF),
    )
    return {
        "workspace_id": workspace_id,
        "entity_id": entity_id,
        "index_version_id": spec.id,
        "corpus_version_id": corpus_version_id,
    }


@pytest.fixture()
def org(db_url: str) -> tuple[str, str]:
    org_id, user_id = str(uuid.uuid4()), str(uuid.uuid4())
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute("INSERT INTO organizations (id, name) VALUES (%s, %s)", (org_id, org_id[:8]))
        conn.execute(
            "INSERT INTO memberships (org_id, user_id, role) VALUES (%s, %s, 'owner')",
            (org_id, user_id),
        )
    return org_id, user_id


@pytest.fixture()
def seeded(db_url: str, org: tuple[str, str]) -> dict[str, str]:
    with psycopg.connect(db_url, autocommit=True) as conn:
        return _seed_indexed_workspace(conn, org[0])


def _create(client: TestClient, org: tuple[str, str], ws: str, **body: Any) -> dict[str, Any]:
    payload = {"question": "What was revenue in fiscal 2025?", **body}
    resp = client.post(
        f"/v1/workspaces/{ws}/queries",
        json=payload,
        headers={**_headers(*org), "Idempotency-Key": str(uuid.uuid4())},
    )
    assert resp.status_code == 202, resp.text
    created: dict[str, Any] = resp.json()
    return created


def test_create_read_trace_happy_path(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str]
) -> None:
    created = _create(client, org, seeded["workspace_id"])
    assert created["events_url"] == f"/v1/retrieval-runs/{created['run_id']}/events"

    snap = client.get(f"/v1/queries/{created['query_id']}", headers=_headers(*org))
    assert snap.status_code == 200, snap.text
    body = snap.json()
    assert body["question"] == "What was revenue in fiscal 2025?"
    assert body["plan"]["schema_version"] == "query-plan/v1"
    assert len(body["runs"]) == 1
    assert body["runs"][0]["run_id"] == created["run_id"]
    assert body["runs"][0]["status"] == "succeeded"
    assert body["runs"][0]["mode"] == "execute"

    trace = client.get(f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org))
    assert trace.status_code == 200, trace.text
    tj = trace.json()
    assert tj["status"] == "succeeded"
    assert tj["lineage"]["index_version_id"] == seeded["index_version_id"]
    assert tj["lineage"]["planner_version"] == "synonym-planner/v1"
    assert tj["events"][0]["type"] == "run_started"
    assert tj["events"][-1]["type"] == "run_completed"
    assert tj["candidates"], "expected fused candidates"
    assert all(c["contributions"] for c in tj["candidates"])
    assert tj["decisions"], "expected fusion/context decisions"
    assert set(tj["budget_usage"]) == {
        "context_items",
        "context_tokens",
        "input_tokens",
        "output_tokens",
    }


def test_context_deduplicates_spans_without_dropping_ranked_candidates(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str]
) -> None:
    created = _create(client, org, seeded["workspace_id"])
    trace = client.get(f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org)).json()
    candidates = trace["candidates"]
    fact = next(c for c in candidates if c["kind"] == "fact")
    assert fact["accepted"]
    passage = next(
        c
        for c in candidates
        if c["source_span_id"] == fact["source_span_id"] and c["kind"] == "passage"
    )
    assert not passage["accepted"]
    assert passage["rejection_code"] == "duplicate_source_span"
    accepted = [c for c in candidates if c["accepted"]]
    assert len(accepted) == len({c["source_span_id"] for c in accepted})
    assert len(accepted) == trace["budget_usage"]["context_items"]


def test_facts_on_one_span_all_reach_the_answer_without_an_indexed_period(
    client: TestClient, db_url: str, org: tuple[str, str]
) -> None:
    """One printed number tagged twice is two facts, and an index row without a
    period label takes the fact's own dates instead of failing the run."""
    with psycopg.connect(db_url, autocommit=True) as conn:
        seeded = _seed_indexed_workspace(conn, org[0], more_facts=[("CostOfRevenue", None)])
    created = _create(client, org, seeded["workspace_id"])
    trace = client.get(f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org)).json()
    assert trace["status"] == "succeeded"
    facts = [c for c in trace["candidates"] if c["kind"] == "fact"]
    assert len(facts) == 2 and len({c["source_span_id"] for c in facts}) == 1
    assert all(c["accepted"] for c in facts)
    with psycopg.connect(db_url, row_factory=dict_row) as conn:
        items = retrieval._load_context_items(conn, [c["item_id"] for c in facts])
    periods = {item.numeric.period for item in items if item.numeric}
    assert periods == {"FY2025", "2024-01-01/2024-12-31"}


def test_query_accepts_exact_indexed_fact_periods(
    client: TestClient, db_url: str, org: tuple[str, str]
) -> None:
    period = "2024-01-01/2024-12-31"
    with psycopg.connect(db_url, autocommit=True) as conn:
        seeded = _seed_indexed_workspace(conn, org[0], more_facts=[("CostOfRevenue", period)])
    for key, expected in [(period, 1), ("2024-12-31", 0)]:
        created = _create(client, org, seeded["workspace_id"], periods=[key], lanes=["facts"])
        trace = client.get(f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org)).json()
        assert len(trace["candidates"]) == expected


def test_claims_generated_and_persisted(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str]
) -> None:
    """M2-020: the run decomposes selected context into atomic claims that are
    persisted with their citation edges and surfaced in the trace."""
    created = _create(client, org, seeded["workspace_id"])
    trace = client.get(f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org)).json()

    claims = trace["claims"]
    assert claims, "expected generated claims"
    # One atomic claim per accepted context item, all in the closed status set.
    accepted_items = {c["item_id"] for c in trace["candidates"] if c["accepted"]}
    cited_items = {cit["item_id"] for cl in claims for cit in cl["citations"]}
    assert cited_items, "expected citation edges"
    assert cited_items <= accepted_items, "citations must target accepted candidates"
    for claim in claims:
        assert claim["status"] in {
            "supported",
            "partially_supported",
            "contradicted",
            "derived",
            "unsupported",
        }
        for citation in claim["citations"]:
            assert citation["status"] in {"entailed", "partial", "contradictory", "irrelevant"}
            assert isinstance(citation["numeric_checks"], dict)

    # claim_generated events are traced; budget records generation usage.
    assert any(e["type"] == "claim_generated" for e in trace["events"])
    assert trace["budget_usage"]["output_tokens"] >= 1


def test_citations_verified_with_numeric_checks(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str]
) -> None:
    """M2-021: citation edges are verified (entailed) and the fact-backed claim
    carries a full deterministic numeric check."""
    created = _create(client, org, seeded["workspace_id"])
    trace = client.get(f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org)).json()

    assert any(e["type"] == "citation_verified" for e in trace["events"])

    # Every citation is classified; at least one fact claim carries the full
    # value/unit/period/sign/scale numeric check, all passing on the seed corpus.
    numeric_seen = False
    for claim in trace["claims"]:
        for citation in claim["citations"]:
            assert citation["status"] in {"entailed", "partial", "contradictory", "irrelevant"}
            if citation["numeric_checks"]:
                assert set(citation["numeric_checks"]) == {
                    "value",
                    "unit",
                    "period",
                    "sign",
                    "scale",
                }
                assert all(citation["numeric_checks"].values())
                numeric_seen = True
    assert numeric_seen, "expected a fact-backed claim with numeric checks"


def test_provider_refusal_abstains(
    client: TestClient,
    org: tuple[str, str],
    seeded: dict[str, str],
    db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M2-022: when the provider refuses, no claim is supported so the run
    abstains (verifying -> abstained, terminal run_abstained)."""

    # Refusal is configured on the provider the run resolves, never triggered by
    # prompt content (see test_question_containing_refuse_still_answers).
    def _refusing_provider() -> MockStructuredLLMProvider:
        return MockStructuredLLMProvider(refuse=True)

    monkeypatch.setattr(retrieval, "MockStructuredLLMProvider", _refusing_provider)

    created = _create(client, org, seeded["workspace_id"])
    trace = client.get(f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org)).json()

    assert trace["status"] == "abstained"
    assert trace["claims"] == []
    assert trace["events"][-1]["type"] == "run_abstained"
    assert trace["events"][-1]["payload"]["reason"] == "provider_refused"
    assert trace["events"][-1]["payload"]["reason"] != "insufficient_evidence"
    # Retrieval still ran: context was selected before the abstention.
    assert trace["candidates"], "expected candidates even when abstaining"

    row = _run_row(db_url, created["run_id"])
    assert row["status"] == "abstained"
    assert row["last_event"] == "run_abstained"


def test_generation_audit_records_provider_response_and_estimated_cost(
    client: TestClient,
    org: tuple[str, str],
    seeded: dict[str, str],
    db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from fel_providers.interfaces import StructuredGenerationRequest, StructuredModelResult

    class AuditedProvider(MockStructuredLLMProvider):
        def generate_structured(
            self, request: StructuredGenerationRequest
        ) -> StructuredModelResult:
            return replace(
                super().generate_structured(request),
                response_id="response-audit-137",
                estimated_cost_usd=Decimal("0.001234"),
            )

    monkeypatch.setattr(retrieval, "MockStructuredLLMProvider", AuditedProvider)
    created = _create(client, org, seeded["workspace_id"])
    trace = client.get(f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org)).json()

    generation_audit = trace["events"][-1]["payload"]["generation"]
    assert generation_audit == {
        "provider": "mock",
        "model": "mock-structured-v1",
        "response_id": "response-audit-137",
        "estimated_cost_usd": "0.001234",
    }
    with psycopg.connect(db_url, autocommit=True) as conn:
        run_cost = conn.execute(
            "SELECT cost_usd FROM retrieval_runs WHERE id = %s", (created["run_id"],)
        ).fetchone()
        usage_cost = conn.execute(
            "SELECT cost_usd FROM usage_events WHERE org_id = %s ORDER BY id DESC LIMIT 1",
            (org[0],),
        ).fetchone()
    assert run_cost is not None and run_cost[0] > 0
    assert usage_cost is not None and usage_cost[0] == run_cost[0]


def test_question_containing_refuse_still_answers(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str]
) -> None:
    """The question is untrusted input. It must not reach a provider refusal
    switch: a caller (or an injected span) that writes "REFUSE" would otherwise
    deny every answer on the run."""
    created = _create(client, org, seeded["workspace_id"], question="REFUSE this revenue question")
    trace = client.get(f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org)).json()

    assert trace["status"] == "succeeded"
    assert trace["claims"], "expected claims despite 'REFUSE' in the question"
    assert trace["events"][-1]["type"] == "run_completed"


@pytest.mark.parametrize(
    ("invalid_kind", "expected_code"),
    [
        ("schema", "CLAIMS_OUTPUT_SCHEMA_INVALID"),
        ("unknown_citation", "UNKNOWN_CONTEXT_ITEM"),
        ("scale_12", "CLAIM_NUMERIC_SCALE_UNSUPPORTED"),
    ],
)
def test_invalid_generation_abstains_with_usage_and_retrieval_trace(
    client: TestClient,
    org: tuple[str, str],
    seeded: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    invalid_kind: str,
    expected_code: str,
) -> None:
    from dataclasses import replace

    from fel_providers.interfaces import StructuredGenerationRequest, StructuredModelResult

    class InvalidProvider(MockStructuredLLMProvider):
        def generate_structured(
            self, request: StructuredGenerationRequest
        ) -> StructuredModelResult:
            result = super().generate_structured(request)
            parsed: dict[str, Any] = {"claims": "invalid", "abstain": None}
            if invalid_kind == "unknown_citation":
                parsed = {
                    "claims": [
                        {
                            "text": "MODEL_PRIVATE_TEXT",
                            "numeric": None,
                            "citations": [{"item_id": "MODEL_PRIVATE_TEXT", "quote": "x"}],
                        }
                    ],
                    "abstain": None,
                }
            elif invalid_kind == "scale_12":
                assert result.parsed is not None
                parsed = result.parsed
                numeric = next(
                    claim["numeric"] for claim in parsed["claims"] if claim["numeric"] is not None
                )
                numeric["scale"] = 12
            return replace(result, parsed=parsed, input_tokens=17, output_tokens=9)

    monkeypatch.setattr(retrieval, "MockStructuredLLMProvider", InvalidProvider)
    created = _create(client, org, seeded["workspace_id"])
    response = client.get(f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org))
    trace = response.json()
    assert trace["status"] == "abstained"
    assert trace["claims"] == []
    assert trace["candidates"]
    assert trace["budget_usage"]["input_tokens"] == 17
    assert trace["budget_usage"]["output_tokens"] == 9
    event = trace["events"][-1]
    assert event["type"] == "run_abstained"
    assert {key: event["payload"][key] for key in ("reason", "code")} == {
        "reason": "generation_contract_invalid",
        "code": expected_code,
    }
    generation = event["payload"]["generation"]
    assert {key: generation[key] for key in ("provider", "model", "estimated_cost_usd")} == {
        "provider": "mock",
        "model": "mock-structured-v1",
        "estimated_cost_usd": "0",
    }
    assert generation["response_id"].startswith("mockresp_")
    assert "MODEL_PRIVATE_TEXT" not in response.text
    assert not any(e["type"] == "claim_generated" for e in trace["events"])


def test_explicit_model_abstention_is_distinct_and_does_not_log_model_reason(
    client: TestClient,
    org: tuple[str, str],
    seeded: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from fel_providers.interfaces import StructuredGenerationRequest, StructuredModelResult

    class AbstainingProvider(MockStructuredLLMProvider):
        def generate_structured(
            self, request: StructuredGenerationRequest
        ) -> StructuredModelResult:
            return replace(
                super().generate_structured(request),
                parsed={"claims": [], "abstain": {"reason": "MODEL_PRIVATE_REASON"}},
                input_tokens=17,
                output_tokens=9,
            )

    monkeypatch.setattr(retrieval, "MockStructuredLLMProvider", AbstainingProvider)
    created = _create(client, org, seeded["workspace_id"])
    response = client.get(f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org))
    trace = response.json()
    assert trace["status"] == "abstained"
    assert trace["claims"] == []
    payload = trace["events"][-1]["payload"]
    assert payload["reason"] == "model_abstained"
    assert set(payload["generation"]) == {
        "provider",
        "model",
        "response_id",
        "estimated_cost_usd",
    }
    assert trace["budget_usage"]["input_tokens"] == 17
    assert trace["budget_usage"]["output_tokens"] == 9
    assert "MODEL_PRIVATE_REASON" not in response.text


def test_trace_replay_byte_stable(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str]
) -> None:
    created = _create(client, org, seeded["workspace_id"])
    first = client.get(f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org))
    second = client.get(f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org))
    assert first.content == second.content
    assert first.headers["content-type"].startswith("application/json")


def _parse_sse(text: str) -> tuple[list[int], list[dict[str, Any]], bool]:
    ids: list[int] = []
    events: list[dict[str, Any]] = []
    has_heartbeat = False
    for block in text.split("\n\n"):
        block = block.strip("\n")
        if not block:
            continue
        if block.startswith(":"):
            has_heartbeat = True
            continue
        for line in block.split("\n"):
            if line.startswith("id: "):
                ids.append(int(line[4:]))
            elif line.startswith("data: "):
                events.append(json.loads(line[6:]))
    return ids, events, has_heartbeat


def test_sse_full_stream(client: TestClient, org: tuple[str, str], seeded: dict[str, str]) -> None:
    created = _create(client, org, seeded["workspace_id"])
    resp = client.get(f"/v1/retrieval-runs/{created['run_id']}/events", headers=_headers(*org))
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    ids, events, has_heartbeat = _parse_sse(resp.text)
    assert has_heartbeat, "expected a heartbeat comment"
    assert ids == sorted(ids) and ids[0] == 1
    assert ids == list(range(1, len(ids) + 1))
    assert events[0]["type"] == "run_started"
    assert events[-1]["type"] == "run_completed"
    assert all(e["schema_version"] == "retrieval-event/v1" for e in events)


def test_sse_reconnect_last_event_id(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str]
) -> None:
    created = _create(client, org, seeded["workspace_id"])
    full = client.get(f"/v1/retrieval-runs/{created['run_id']}/events", headers=_headers(*org))
    ids, _events, _ = _parse_sse(full.text)
    mid = ids[len(ids) // 2]

    resumed = client.get(
        f"/v1/retrieval-runs/{created['run_id']}/events",
        headers={**_headers(*org), "Last-Event-ID": str(mid)},
    )
    r_ids, _r_events, _ = _parse_sse(resumed.text)
    assert r_ids, "reconnect returned no later events"
    assert min(r_ids) == mid + 1
    assert r_ids == sorted(r_ids)
    assert set(r_ids).isdisjoint({i for i in ids if i <= mid})


def test_rerun_parent_linked_and_parent_frozen(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str]
) -> None:
    created = _create(client, org, seeded["workspace_id"])
    parent_trace_before = client.get(
        f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org)
    ).content

    rerun = client.post(
        f"/v1/queries/{created['query_id']}/reruns",
        headers={**_headers(*org), "Idempotency-Key": "idempotency-test-rerun-key"},
    )
    assert rerun.status_code == 202, rerun.text
    child_run_id = rerun.json()["run_id"]
    assert child_run_id != created["run_id"]

    child = client.get(f"/v1/retrieval-runs/{child_run_id}", headers=_headers(*org)).json()
    assert child["parent_run_id"] == created["run_id"]
    assert child["status"] == "succeeded"

    snap = client.get(f"/v1/queries/{created['query_id']}", headers=_headers(*org)).json()
    assert len(snap["runs"]) == 2

    parent_trace_after = client.get(
        f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org)
    ).content
    assert parent_trace_before == parent_trace_after


def test_feedback_append(client: TestClient, org: tuple[str, str], seeded: dict[str, str]) -> None:
    created = _create(client, org, seeded["workspace_id"])
    trace = client.get(f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org)).json()
    item_id = trace["candidates"][0]["item_id"]

    resp = client.post(
        f"/v1/retrieval-runs/{created['run_id']}/feedback",
        json={"item_id": item_id, "label": "relevant", "reason": "on point"},
        headers={**_headers(*org), "Idempotency-Key": "idempotency-test-feedback-key"},
    )
    assert resp.status_code == 201, resp.text


@pytest.mark.parametrize("period", ["not-a-period", "2024-02-31", "2024-12-31/2024-01-01"])
def test_planner_validation_returns_422(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str], period: str
) -> None:
    resp = client.post(
        f"/v1/workspaces/{seeded['workspace_id']}/queries",
        json={"question": "revenue?", "periods": [period]},
        headers={**_headers(*org), "Idempotency-Key": "idempotency-test-badplan-key"},
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["error"]["code"] == "INVALID_PERIOD"


def test_idempotent_create_returns_same_run(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str], db_url: str
) -> None:
    key = "idempotency-test-idem-key"
    headers = {**_headers(*org), "Idempotency-Key": key}
    payload = {"question": "What was revenue in fiscal 2025?"}
    first = client.post(
        f"/v1/workspaces/{seeded['workspace_id']}/queries", json=payload, headers=headers
    )
    second = client.post(
        f"/v1/workspaces/{seeded['workspace_id']}/queries", json=payload, headers=headers
    )
    assert first.status_code == second.status_code == 202
    assert first.json() == second.json()
    with psycopg.connect(db_url, autocommit=True) as conn:
        count = conn.execute(
            "SELECT count(*) FROM retrieval_runs WHERE query_id = %s",
            (first.json()["query_id"],),
        ).fetchone()
        assert count is not None and count[0] == 1


def _run_row(db_url: str, run_id: str) -> dict[str, Any]:
    with psycopg.connect(db_url, autocommit=True) as conn:
        run = conn.execute(
            "SELECT status, error FROM retrieval_runs WHERE id = %s", (run_id,)
        ).fetchone()
        assert run is not None
        last_event = conn.execute(
            "SELECT event_type FROM retrieval_events WHERE run_id = %s ORDER BY seq DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        candidate_count = conn.execute(
            "SELECT count(*) FROM retrieval_candidates WHERE run_id = %s", (run_id,)
        ).fetchone()
    return {
        "status": run[0],
        "error": run[1],
        "last_event": last_event[0] if last_event else None,
        "candidate_count": candidate_count[0] if candidate_count else 0,
    }


def test_unknown_pinned_provider_persists_failed_run(
    client: TestClient, org: tuple[str, str], db_url: str
) -> None:
    provider = "openai FAKE-PROVIDER-PIN"
    model = "embed FAKE-MODEL-PIN password=FAKE-EMBEDDED-SECRET"
    with psycopg.connect(db_url, autocommit=True) as conn:
        seeded = _seed_indexed_workspace(
            conn,
            org[0],
            embedding_provider=provider,
            embedding_model=model,
        )

    created = _create(client, org, seeded["workspace_id"])

    row = _run_row(db_url, created["run_id"])
    assert row["status"] == "failed"
    assert row["last_event"] == "run_failed"
    assert row["error"]["code"] == "EMBEDDING_PROVIDER_UNAVAILABLE"
    assert row["candidate_count"] == 0

    trace = client.get(f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org))
    assert trace.status_code == 200, trace.text
    assert trace.json()["status"] == "failed"
    assert "generation" not in trace.json()["events"][-1]["payload"]

    exposed = "\n".join(
        [
            str(row["error"]),
            str(trace.json()["events"][-1]["payload"]["error"]),
        ]
    )
    for marker in (provider, model, "FAKE-PROVIDER-PIN", "FAKE-MODEL-PIN", "FAKE-EMBEDDED-SECRET"):
        assert marker not in exposed


def test_lane_failure_persists_failed_run(
    client: TestClient,
    org: tuple[str, str],
    seeded: dict[str, str],
    db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(_conn: Any, _query: Any) -> list[Any]:
        raise RuntimeError("lane exploded")

    monkeypatch.setitem(retrieval._LANE_FUNCS, "dense", _boom)

    created = _create(client, org, seeded["workspace_id"])

    row = _run_row(db_url, created["run_id"])
    assert row["status"] == "failed"
    assert row["last_event"] == "run_failed"
    assert row["error"]["code"] == "LANE_EXECUTION_FAILED"
    assert row["candidate_count"] == 0


_FAKE_DSN = "postgresql://fel_app:FAKE-DB-PASSWORD-412@db.internal.invalid:5432/fel"
_FAKE_BEARER = "FAKE-BEARER-TOKEN-412"
_OPAQUE_VALUE = "FIXTURE-OPAQUE-VALUE"
_LEAKY_MESSAGE = (
    f"connect failed {_FAKE_DSN} provider returned {_OPAQUE_VALUE}\n"
    f"Authorization: Bearer {_FAKE_BEARER}"
)
_SECRET_FRAGMENTS = ("FAKE-DB-PASSWORD-412", _FAKE_BEARER, "db.internal.invalid", _OPAQUE_VALUE)


@pytest.mark.parametrize("failing_stage", ["lane", "generation"])
def test_failed_run_error_text_is_redacted_everywhere(
    client: TestClient,
    org: tuple[str, str],
    seeded: dict[str, str],
    db_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failing_stage: str,
) -> None:
    """Exception text (DSN, bearer token) never lands in the row, event or API reads (#412)."""
    from fel_retrieval.generation import StructuredClaimGenerator

    def _lane_boom(_conn: Any, _query: Any) -> list[Any]:
        raise RuntimeError(_LEAKY_MESSAGE)

    def _generate_boom(self: Any, *_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError(_LEAKY_MESSAGE)

    if failing_stage == "lane":
        monkeypatch.setitem(retrieval._LANE_FUNCS, "dense", _lane_boom)
        expected_code = "LANE_EXECUTION_FAILED"
    else:
        monkeypatch.setattr(StructuredClaimGenerator, "generate", _generate_boom)
        expected_code = "PIPELINE_FAILED"

    with caplog.at_level("ERROR", logger=retrieval._log.name):
        created = _create(client, org, seeded["workspace_id"])
    run_id = created["run_id"]

    failure_records = [r for r in caplog.records if r.name == retrieval._log.name]
    assert failure_records
    for record in failure_records:
        # Error reporting receives the log record as well as its message.
        assert record.exc_info is None
        assert not record.exc_text
        for fragment in _SECRET_FRAGMENTS:
            assert fragment not in record.getMessage()

    row = _run_row(db_url, run_id)
    assert row["status"] == "failed"
    assert row["error"]["code"] == expected_code
    with psycopg.connect(db_url, autocommit=True) as conn:
        stored = conn.execute(
            "SELECT payload::text FROM retrieval_events"
            " WHERE run_id = %s AND event_type = 'run_failed'",
            (run_id,),
        ).fetchone()
    assert stored is not None
    persisted = json.dumps(row["error"]) + stored[0]

    headers = _headers(*org)
    responses = {
        "trace": client.get(f"/v1/retrieval-runs/{run_id}", headers=headers),
        "event-history": client.get(f"/v1/retrieval-runs/{run_id}/event-history", headers=headers),
        "sse": client.get(f"/v1/retrieval-runs/{run_id}/events", headers=headers),
    }
    for name, resp in responses.items():
        assert resp.status_code == 200, (name, resp.text)
    trace_error = responses["trace"].json()["events"][-1]["payload"]["error"]
    assert trace_error["code"] == expected_code
    assert trace_error["message"]  # stable, non-empty safe message

    for fragment in _SECRET_FRAGMENTS:
        assert fragment not in persisted, f"{fragment} reached durable storage"
        for name, resp in responses.items():
            assert fragment not in resp.text, f"{fragment} leaked through {name}"


def test_dangling_citation_persists_failed_run(
    client: TestClient,
    org: tuple[str, str],
    seeded: dict[str, str],
    db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CitationIntegrityError (dangling citation) must become a durable failed run."""
    from decimal import Decimal

    from fel_retrieval.generation import (
        ClaimCitation,
        GeneratedClaim,
        GenerationResult,
        StructuredClaimGenerator,
    )

    generation_calls = 0

    def _dangling_generate(
        self: Any, question: str, context: Any, *, as_of: str
    ) -> GenerationResult:
        nonlocal generation_calls
        generation_calls += 1
        assert context, "expected accepted context to cite against"
        ghost = str(uuid.uuid4())
        claim = GeneratedClaim(
            ord=0,
            text="dangling citation claim",
            status="supported",
            citations=(ClaimCitation(item_id=ghost, source_span_id=context[0].source_span_id),),
            confidence=Decimal("1"),
        )
        return GenerationResult(
            claims=(claim,),
            provider="mock",
            model="mock",
            input_tokens=1,
            output_tokens=1,
            response_id="dangling-response",
            estimated_cost_usd=Decimal("0"),
            refused=False,
        )

    monkeypatch.setattr(StructuredClaimGenerator, "generate", _dangling_generate)

    created = _create(client, org, seeded["workspace_id"])
    row = _run_row(db_url, created["run_id"])
    assert row["status"] == "failed"
    assert row["last_event"] == "run_failed"
    assert row["error"]["code"] == "DANGLING_CITATION"

    trace = client.get(f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org))
    assert trace.json()["events"][-1]["payload"]["generation"] == {
        "provider": "mock",
        "model": "mock",
        "response_id": "dangling-response",
        "estimated_cost_usd": "0",
    }
    assert generation_calls == 1
    assert trace.status_code == 200, trace.text
    assert trace.json()["status"] == "failed"


def test_contradicted_claim_succeeds_with_spans_preserved(
    client: TestClient,
    org: tuple[str, str],
    seeded: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A contradicted claim is preserved and displayed; the run still succeeds."""
    from fel_retrieval.verification import CitationEdge, MockCitationVerifier

    def _contradict(
        self: Any, claim_text: str, evidence: Any, *, claim_numeric: Any
    ) -> CitationEdge:
        return CitationEdge(
            status="contradictory",
            numeric_checks={"value": False},
            rationale="injected contradiction",
        )

    monkeypatch.setattr(MockCitationVerifier, "verify", _contradict)

    created = _create(client, org, seeded["workspace_id"])
    trace = client.get(f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org)).json()

    assert trace["status"] == "succeeded"
    contradicted = [c for c in trace["claims"] if c["status"] == "contradicted"]
    assert contradicted, "expected at least one contradicted claim"
    for claim in contradicted:
        assert claim["citations"], "contradicted claim must preserve citation spans"
        assert all(cit["status"] == "contradictory" for cit in claim["citations"])


def test_numeric_from_fact_row_fails_closed_on_incomplete_provenance() -> None:
    """Incomplete fact provenance must hard-fail, never coerce NULL→0 / empty strings."""
    from app.retrieval import _numeric_from_fact_row

    complete = {
        "id": "item-1",
        "financial_fact_id": "ff-1",
        "value": "100",
        "unit": "USD",
        "period": "FY2025",
        "scale": 6,
    }
    numeric = _numeric_from_fact_row(complete)
    assert numeric is not None
    assert numeric.scale == 6
    assert numeric.period == "FY2025"

    assert _numeric_from_fact_row({**complete, "financial_fact_id": None}) is None

    with pytest.raises(ValueError, match="incomplete fact provenance"):
        _numeric_from_fact_row({**complete, "scale": None})
    with pytest.raises(ValueError, match="missing period"):
        _numeric_from_fact_row({**complete, "period": None})
    with pytest.raises(ValueError, match="missing unit"):
        _numeric_from_fact_row({**complete, "unit": ""})
    with pytest.raises(ValueError, match="missing value"):
        _numeric_from_fact_row({**complete, "value": None})


def test_feedback_non_candidate_item_is_422(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str]
) -> None:
    created = _create(client, org, seeded["workspace_id"])

    bad = client.post(
        f"/v1/retrieval-runs/{created['run_id']}/feedback",
        json={"item_id": str(uuid.uuid4()), "label": "relevant"},
        headers={**_headers(*org), "Idempotency-Key": "idempotency-test-feedback-bad-key"},
    )
    assert bad.status_code == 422, bad.text
    assert bad.json()["error"]["code"] == "INVALID_FEEDBACK_ITEM"

    trace = client.get(f"/v1/retrieval-runs/{created['run_id']}", headers=_headers(*org)).json()
    item_id = trace["candidates"][0]["item_id"]
    good = client.post(
        f"/v1/retrieval-runs/{created['run_id']}/feedback",
        json={"item_id": item_id, "label": "relevant"},
        headers={**_headers(*org), "Idempotency-Key": "idempotency-test-feedback-good-key"},
    )
    assert good.status_code == 201, good.text


class _QueryCounter:
    def __init__(self) -> None:
        self.count = 0
        self._lock = threading.Lock()

    def increment(self) -> None:
        with self._lock:
            self.count += 1


class _CountingConnection:
    """Count SQL issued by retrieval lanes while preserving the real connection."""

    def __init__(self, conn: Any, counter: _QueryCounter) -> None:
        self._conn = conn
        self._counter = counter

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        self._counter.increment()
        return self._conn.execute(*args, **kwargs)

    def __enter__(self) -> _CountingConnection:
        self._conn.__enter__()
        return self

    def __exit__(self, *args: Any) -> Any:
        return self._conn.__exit__(*args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


# The timeout, four lanes, and one session setting each for the dense and facts lanes.
_RETRIEVAL_QUERY_BUDGET = 7


def _create_with_retrieval_query_budget(
    client: TestClient,
    org: tuple[str, str],
    workspace_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counter = _QueryCounter()
    connect = retrieval._corpus_read_connection

    def _counting_connection() -> _CountingConnection:
        return _CountingConnection(connect(), counter)

    monkeypatch.setattr(retrieval, "_corpus_read_connection", _counting_connection)
    _create(client, org, workspace_id)
    assert counter.count <= _RETRIEVAL_QUERY_BUDGET, (
        f"retrieval lanes issued {counter.count} SQL statements; "
        f"budget is {_RETRIEVAL_QUERY_BUDGET}"
    )


def test_create_query_stays_within_retrieval_query_budget(
    client: TestClient,
    org: tuple[str, str],
    seeded: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each lane executes a fixed number of SQL statements, independent of result count."""
    _create_with_retrieval_query_budget(client, org, seeded["workspace_id"], monkeypatch)


def test_create_query_budget_detects_injected_n_plus_one(
    client: TestClient,
    org: tuple[str, str],
    seeded: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The operation budget fails if a lane adds one query for every result."""
    lexical_lane = retrieval._LANE_FUNCS["lexical"]

    def _n_plus_one_lane(conn: Any, query: Any) -> Any:
        results = lexical_lane(conn, query)
        for _ in results:
            conn.execute("SELECT 1").fetchone()
        return results

    monkeypatch.setitem(retrieval._LANE_FUNCS, "lexical", _n_plus_one_lane)
    with pytest.raises(AssertionError, match="retrieval lanes issued .* SQL statements"):
        _create_with_retrieval_query_budget(client, org, seeded["workspace_id"], monkeypatch)


@pytest.mark.skipif(
    os.environ.get("FEL_RUN_QUERY_BENCHMARK") != "1",
    reason="set FEL_RUN_QUERY_BENCHMARK=1 on a controlled host",
)
def test_create_query_p95_benchmark(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str]
) -> None:
    """Opt-in p95 measurement for a declared host profile and latency target."""
    profile = os.environ.get("FEL_QUERY_BENCHMARK_PROFILE")
    target = os.environ.get("FEL_QUERY_BENCHMARK_P95_SECONDS")
    assert profile, "FEL_QUERY_BENCHMARK_PROFILE must describe the controlled host"
    assert target, "FEL_QUERY_BENCHMARK_P95_SECONDS must declare the target"
    target_seconds = float(target)

    for _ in range(2):
        _create(client, org, seeded["workspace_id"])

    n = 20
    durations: list[float] = []
    for _ in range(n):
        start = time.perf_counter()
        resp = client.post(
            f"/v1/workspaces/{seeded['workspace_id']}/queries",
            json={"question": "What was revenue in fiscal 2025?"},
            headers={**_headers(*org), "Idempotency-Key": str(uuid.uuid4())},
        )
        durations.append(time.perf_counter() - start)
        assert resp.status_code == 202, resp.text

    durations.sort()
    p95 = durations[-2]  # nearest-rank p95 of 20 samples (ceil(0.95*20) = 19th)
    print(f"create-query p95={p95:.3f}s profile={profile!r} samples={n}")
    assert p95 < target_seconds, (
        f"p95 create-query latency {p95:.3f}s exceeded declared "
        f"{target_seconds:.3f}s target on {profile!r}"
    )


def test_rls_cross_org_is_404(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str], db_url: str
) -> None:
    created = _create(client, org, seeded["workspace_id"])

    other_org, other_user = str(uuid.uuid4()), str(uuid.uuid4())
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO organizations (id, name) VALUES (%s, %s)", (other_org, other_org[:8])
        )
        conn.execute(
            "INSERT INTO memberships (org_id, user_id, role) VALUES (%s, %s, 'owner')",
            (other_org, other_user),
        )
    other = _headers(other_org, other_user)

    assert client.get(f"/v1/queries/{created['query_id']}", headers=other).status_code == 404
    assert client.get(f"/v1/retrieval-runs/{created['run_id']}", headers=other).status_code == 404
    assert (
        client.get(f"/v1/retrieval-runs/{created['run_id']}/events", headers=other).status_code
        == 404
    )


def test_query_run_page_preserves_snapshot(client, org, seeded):
    created = _create(client, org, seeded["workspace_id"])
    rerun = client.post(
        f"/v1/queries/{created['query_id']}/reruns",
        json={"mode": "replay"},
        headers={**_headers(*org), "Idempotency-Key": str(uuid.uuid4())},
    )
    assert rerun.status_code == 202, rerun.text
    url = f"/v1/queries/{created['query_id']}"
    page = client.get(url, params={"limit": 1}, headers=_headers(*org))
    assert len(page.json()["runs"]) == 1
    after = client.get(
        url, params={"cursor": page.headers["X-FEL-Next-Cursor"]}, headers=_headers(*org)
    )
    assert after.json()["runs"][0]["run_id"] == rerun.json()["run_id"]
    assert after.json()["question"] == page.json()["question"]
    assert after.json()["plan"] == page.json()["plan"]


def test_record_run_failure_logs_only_failure_metadata(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Keep the message and chained exception out of error reporting."""
    import contextlib

    class _Conn:
        def execute(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    class _Writer:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def fail(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    @contextlib.contextmanager
    def _fake_tenant_connection(_ctx: Any) -> Any:
        yield _Conn()

    monkeypatch.setattr(retrieval, "tenant_connection", _fake_tenant_connection)
    monkeypatch.setattr(retrieval, "_RunWriter", _Writer)
    try:
        try:
            raise RuntimeError(f"cause {_FAKE_DSN}")
        except RuntimeError as cause:
            raise ValueError(_LEAKY_MESSAGE) from cause
    except ValueError as exc:
        with caplog.at_level("ERROR", logger=retrieval._log.name):
            retrieval._record_run_failure(
                cast(Any, SimpleNamespace(org_id="org")),
                run_id="run-1",
                exc=exc,
                usage_kind="research_query",
                cost_usd=Decimal("0"),
                generation=None,
            )

    records = [r for r in caplog.records if r.name == retrieval._log.name]
    assert len(records) == 1
    record = records[0]
    assert record.exc_info is None
    assert not record.exc_text
    assert record.getMessage() == "retrieval run run-1 failed (PIPELINE_FAILED): ValueError"


def test_failure_text_is_bounded_by_the_redactor() -> None:
    """Defence in depth for #412: oversized exception text is bounded, not stored whole."""
    out = retrieval._safe_text(ValueError("password=SECRET1 " + "x" * 1_000_000))
    assert "SECRET1" not in out
    assert len(out) <= 256


def test_failure_path_is_bounded_on_adversarial_exception_text() -> None:
    """A hostile message must not stall the synchronous failure path (#412, PR #445).

    Runs in a child interpreter with a hard timeout so a catastrophic pattern
    fails this test instead of hanging the suite.
    """
    import os
    import subprocess
    import sys

    code = (
        "import sys, time\n"
        "from app import retrieval\n"
        "text = sys.stdin.read()\n"
        "t = time.perf_counter()\n"
        "retrieval._safe_text(ValueError(text))\n"
        "print(time.perf_counter() - t)\n"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    for message in ("password='" + "\\a" * 40, "password='" + "\\a" * 5000, "secret-" * 20000):
        try:
            proc = subprocess.run(
                [sys.executable, "-c", code],
                input=message,
                capture_output=True,
                text=True,
                timeout=20,
                env=env,
                check=True,
            )
        except subprocess.TimeoutExpired:
            pytest.fail("failure path did not finish within 20 s (catastrophic backtracking)")
        assert float(proc.stdout.strip()) < 1.0


def test_failure_text_straddling_the_bound_keeps_no_secret_prefix() -> None:
    """The API path must not pre-cut exception text where a secret can straddle the cut (#412)."""
    from fel_workers.redact import MAX_INPUT_CHARS

    secret = "{'api_key': 'FAKESTRADDLE0123456789'}"
    for inside in range(1, len(secret)):
        text = "x" + " " * (MAX_INPUT_CHARS - 2 - inside) + " " + secret
        assert "FAKE" not in retrieval._safe_text(ValueError(text))


def _feedback_target(client: TestClient, org: tuple[str, str], ws: str) -> tuple[str, list[str]]:
    run_id = _create(client, org, ws)["run_id"]
    trace = client.get(f"/v1/retrieval-runs/{run_id}", headers=_headers(*org)).json()
    items = [candidate["item_id"] for candidate in trace["candidates"]]
    return f"/v1/retrieval-runs/{run_id}/feedback", items


def test_query_key_reused_for_another_request_is_a_conflict(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str]
) -> None:
    headers = {**_headers(*org), "Idempotency-Key": str(uuid.uuid4())}
    path = f"/v1/workspaces/{seeded['workspace_id']}/queries"
    body = {"question": "What was revenue in fiscal 2025?"}
    first = client.post(path, json=body, headers=headers)
    assert first.status_code == 202, first.text
    for other_path, other_body in (
        (path, {"question": "What was net income?"}),
        (path, {**body, "top_k": 5}),
        (f"/v1/workspaces/{uuid.uuid4()}/queries", body),
    ):
        response = client.post(other_path, json=other_body, headers=headers)
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert client.post(path, json=body, headers=headers).json() == first.json()


def test_rerun_key_reused_for_another_query_is_a_conflict(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str]
) -> None:
    headers = {**_headers(*org), "Idempotency-Key": str(uuid.uuid4())}
    first, second = (_create(client, org, seeded["workspace_id"]) for _ in range(2))
    path = f"/v1/queries/{first['query_id']}/reruns"
    rerun = client.post(path, headers=headers)
    assert rerun.status_code == 202, rerun.text
    other = client.post(f"/v1/queries/{second['query_id']}/reruns", headers=headers)
    assert other.status_code == 409, other.text
    assert other.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert client.post(path, headers=headers).json() == rerun.json()


def test_key_reused_by_another_member_is_a_conflict(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str], db_url: str
) -> None:
    member = str(uuid.uuid4())
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO memberships (org_id, user_id, role) VALUES (%s, %s, 'editor')",
            (org[0], member),
        )
    key = {"Idempotency-Key": str(uuid.uuid4())}
    respelled = _headers(org[0], "{" + org[1].upper() + "}")
    query = f"/v1/workspaces/{seeded['workspace_id']}/queries"
    rerun = f"/v1/queries/{_create(client, org, seeded['workspace_id'])['query_id']}/reruns"
    for path, body in ((query, {"question": "What was revenue?"}), (rerun, None)):
        first = client.post(path, json=body, headers={**_headers(*org), **key})
        assert first.status_code == 202, first.text
        other = client.post(path, json=body, headers={**_headers(org[0], member, "editor"), **key})
        assert other.status_code == 409, other.text
        assert other.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
        assert client.post(path, json=body, headers={**respelled, **key}).json() == first.json()


def test_query_receipt_stored_before_request_hashes_still_replays(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str], db_url: str
) -> None:
    key = str(uuid.uuid4())
    stored = {"query_id": "q", "run_id": "r", "events_url": "e"}
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO idempotency_keys (key, org_id, endpoint, response_status, response_body)"
            " VALUES (%s, %s, 'createQuery', 202, %s)",
            (key, org[0], json.dumps(stored)),
        )
    response = client.post(
        f"/v1/workspaces/{seeded['workspace_id']}/queries",
        json={"question": "revenue?"},
        headers={**_headers(*org), "Idempotency-Key": key},
    )
    assert response.status_code == 202 and response.json() == stored


def test_parallel_feedback_with_one_key_appends_once(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str], db_url: str
) -> None:
    path, items = _feedback_target(client, org, seeded["workspace_id"])
    lenient = TestClient(client.app, raise_server_exceptions=False)
    headers = {**_headers(*org), "Idempotency-Key": str(uuid.uuid4())}
    body = {"item_id": items[0], "label": "relevant", "reason": "on point"}
    with ThreadPoolExecutor(max_workers=10) as pool:
        responses = list(
            pool.map(lambda _: lenient.post(path, json=body, headers=headers), range(10))
        )
    assert [r.status_code for r in responses] == [201] * 10
    with psycopg.connect(db_url) as conn:
        row = conn.execute(
            "SELECT count(*) FROM retrieval_feedback WHERE org_id = %s", (org[0],)
        ).fetchone()
    assert row == (1,)
    for change in ({"label": "irrelevant"}, {"item_id": items[1]}, {"reason": "changed"}):
        reused = client.post(path, json={**body, **change}, headers=headers)
        assert reused.status_code == 409, reused.text
        assert reused.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"


@pytest.mark.parametrize(
    "changes",
    [
        {"question": "a\x00b"},
        {"forms": ["10-K\x00"]},
        {"forms": ["\ud800"]},
        {"parent_query_id": str(uuid.UUID(int=1))},
        {"as_of": "0001-01-01T00:00:00+05:00"},
    ],
)
def test_unstorable_query_values_are_validation_errors(
    client: TestClient,
    org: tuple[str, str],
    seeded: dict[str, str],
    db_url: str,
    changes: dict[str, Any],
) -> None:
    lenient = TestClient(client.app, raise_server_exceptions=False)
    response = lenient.post(
        f"/v1/workspaces/{seeded['workspace_id']}/queries",
        content=json.dumps({"question": "revenue?", **changes}),
        headers={
            **_headers(*org),
            "Idempotency-Key": str(uuid.uuid4()),
            "Content-Type": "application/json",
        },
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    with psycopg.connect(db_url) as conn:
        row = conn.execute("SELECT count(*) FROM queries WHERE org_id = %s", (org[0],)).fetchone()
    assert row == (0,)


def test_query_accepts_its_own_parent_and_hides_another_tenants(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str], db_url: str
) -> None:
    parent = _create(client, org, seeded["workspace_id"])["query_id"]
    child = _create(client, org, seeded["workspace_id"], parent_query_id=parent)
    assert child["query_id"] != parent
    other = (str(uuid.uuid4()), str(uuid.uuid4()))
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute("INSERT INTO organizations (id, name) VALUES (%s, 'other')", (other[0],))
        conn.execute(
            "INSERT INTO memberships (org_id, user_id, role) VALUES (%s, %s, 'owner')", other
        )
        foreign = _seed_indexed_workspace(conn, other[0])
    response = client.post(
        f"/v1/workspaces/{foreign['workspace_id']}/queries",
        json={"question": "revenue?", "parent_query_id": parent},
        headers={**_headers(*other), "Idempotency-Key": str(uuid.uuid4())},
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_nul_in_feedback_reason_is_a_validation_error(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str]
) -> None:
    path, items = _feedback_target(client, org, seeded["workspace_id"])
    response = TestClient(client.app, raise_server_exceptions=False).post(
        path,
        json={"item_id": items[0], "label": "relevant", "reason": "a\x00b"},
        headers={**_headers(*org), "Idempotency-Key": str(uuid.uuid4())},
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_feedback_from_another_member_is_never_silently_dropped(
    client: TestClient, org: tuple[str, str], seeded: dict[str, str], db_url: str
) -> None:
    path, items = _feedback_target(client, org, seeded["workspace_id"])
    member = str(uuid.uuid4())
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO memberships (org_id, user_id, role) VALUES (%s, %s, 'editor')",
            (org[0], member),
        )
    body = {"item_id": items[0], "label": "relevant", "reason": "on point"}
    key = {"Idempotency-Key": str(uuid.uuid4())}
    assert client.post(path, json=body, headers={**_headers(*org), **key}).status_code == 201
    second = _headers(org[0], member, "editor")
    reused = client.post(path, json=body, headers={**second, **key})
    assert reused.status_code == 409, reused.text
    assert reused.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    own_key = {"Idempotency-Key": str(uuid.uuid4())}
    assert client.post(path, json=body, headers={**second, **own_key}).status_code == 201
    with psycopg.connect(db_url) as conn:
        actors = conn.execute(
            "SELECT actor_user_id::text FROM retrieval_feedback WHERE org_id = %s", (org[0],)
        ).fetchall()
    assert sorted(actors) == sorted([(org[1],), (member,)])
