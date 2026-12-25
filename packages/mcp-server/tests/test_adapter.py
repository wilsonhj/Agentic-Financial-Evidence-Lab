"""Exercise the actual SDK against all eight frozen input/output pairs."""

import json
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest
from mcp import Client, types
from pydantic import TypeAdapter

from fel_mcp.adapter import Adapter
from fel_mcp.admission import Admission
from fel_mcp.transport import create_server
from fel_retrieval.evidence import interfaces as i

FIXTURES = Path(__file__).resolve().parents[2] / "contracts/fixtures"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
CASES = {
    "resolve_company": ("resolve_company", i.ResolveCompanyResult),
    "list_filings": ("list_filings", i.ListFilingsResult),
    "search_filings": ("search", i.SearchResult),
    "read_filing": ("read_filing", i.ReadFilingResult),
    "get_citation": ("get_citation", i.CitationResult),
    "get_financial_facts": ("get_facts", i.FactsResult),
    "verify_claim": ("build", i.VerifyClaimResult),
    "get_corpus_status": ("corpus_coverage", i.CorpusCoverageResult),
}


def fixture(tool, kind="input"):
    return json.loads((FIXTURES / f"mcp-{tool.replace('_', '-')}-{kind}.json").read_text())


@pytest.fixture
def service():
    fake = Mock()
    for name, (method, model) in CASES.items():
        raw = fixture(name, "output")
        raw["coverage_note"]["date_range"]["from_"] = raw["coverage_note"]["date_range"].pop("from")
        if name == "get_corpus_status":
            dates = raw["coverage"]["date_range"]
            dates["from_"] = dates.pop("from")
            fake.live_status.return_value = TypeAdapter(i.LiveStatus).validate_python(
                raw.pop("live_status")
            )
        if name == "verify_claim":
            raw["report"]["citations"][1]["numeric_checks"] = None
        getattr(fake, method).return_value = TypeAdapter(model).validate_python(raw)
    return fake


def adapter(service):
    @contextmanager
    def session(deadline):
        service.open(deadline)
        yield service, service

    return Adapter(session, clock=lambda: NOW)


@pytest.mark.anyio
async def test_every_tool_over_sdk(service):
    async with Client(create_server(adapter(service), admission=Admission(rpm=20))) as client:
        for name in CASES:
            result = await client.call_tool(name, fixture(name))
            assert not result.is_error, result
            assert result.structured_content == fixture(name, "output")
            assert json.loads(result.content[0].text) == result.structured_content
            request = service.resolve_context.call_args.args[0]
            assert request.require_index == (name == "search_filings")
            assert request.request_time == NOW
            assert request.corpus_version_id == fixture(name)["corpus_version_id"]
        assert service.build.call_args.args[0].numeric.value == Decimal("11")
        assert service.open.call_count == 8


@pytest.mark.parametrize(
    "name,updates",
    [
        ("get_corpus_status", {"as_of": "2024-02-30T00:00:00Z"}),
        ("get_corpus_status", {"as_of": "2024-02-29T00:00:00+01:99"}),
        ("get_corpus_status", {"as_of": "2027-01-01"}),
        ("get_corpus_status", {"timestamp_mode": "approximate"}),
        ("list_filings", {"limit": 51}),
        ("list_filings", {"workspace_id": "secret"}),
        ("get_citation", {"span_id": "bad"}),
        ("search_filings", {"periods": ["2023-02-29"]}),
        ("verify_claim", {"citations": [{"span_id": "wrong"}]}),
        ("verify_claim", {"claim": "x" * 2001}),
        ("verify_claim", {"numeric": dict(fixture("verify_claim")["numeric"], value="1" * 35)}),
        ("get_financial_facts", {"period": "2024-02-30"}),
    ],
)
def test_invalid_before_open(service, name, updates):
    with pytest.raises(i.EvidenceReadError) as exc:
        adapter(service).call(name, fixture(name) | updates, 100)
    assert exc.value.code == "invalid_input"
    assert "secret" not in exc.value.message
    service.open.assert_not_called()


def test_links_bind_cutoff_and_corpus_and_reuse_guard(service):
    api = adapter(service)
    reply = api.call("get_citation", fixture("get_citation"), 100)
    links = [block.uri for block in reply.content if isinstance(block, types.ResourceLink)]
    assert len(links) == 2
    for uri in links:
        service.reset_mock()
        resource = api.read(uri, 100)
        name = "get_citation" if uri.startswith("fel://spans/") else "read_filing"
        assert json.loads(resource.contents[0].text) == fixture(name, "output")
        request = service.resolve_context.call_args.args[0]
        assert request.as_of == datetime(2024, 3, 7, 14, 30, tzinfo=UTC)
        assert request.corpus_version_id == fixture(name)["corpus_version_id"]
        service.open.assert_called_once()
        service.reset_mock()
        for bad in [
            uri.split("?")[0],
            uri + "&as_of=2024-01-01",
            uri + "#private",
            uri + "&token=secret",
        ]:
            with pytest.raises(i.EvidenceReadError, match="uri"):
                api.read(bad, 100)
        service.open.assert_not_called()


def test_request_wide_output_limit(service):
    from dataclasses import replace

    result = service.get_citation.return_value
    service.get_citation.return_value = replace(
        result, citation=replace(result.citation, text="資料" * 3000)
    )
    with pytest.raises(i.EvidenceReadError, match="output"):
        adapter(service).call("get_citation", fixture("get_citation"), 100)


def test_invalid_request_names_constraint_not_private_input(service):
    with pytest.raises(i.EvidenceReadError) as exc:
        adapter(service).call("verify_claim", {"claim": "never echo this"}, 100)
    assert exc.value.field == "citations"
    assert "never echo" not in exc.value.message
    with pytest.raises(i.EvidenceReadError) as exc:
        adapter(service).call("list_filings", {"company": "CRM", "limit": 51}, 100)
    assert "50" in exc.value.message


def test_wire_reads_preserve_the_utc_lower_bound_and_immutable_pins(service):
    api = adapter(service)
    args = fixture("get_citation") | {"as_of": "1993-12-31T19:00:00-05:00"}
    api.call("get_citation", args, 100)
    assert service.resolve_context.call_args.args[0].as_of == datetime(1994, 1, 1, tzinfo=UTC)
    with pytest.raises(i.EvidenceReadError):
        api.call("get_citation", args | {"as_of": "1993-12-31T18:59:59-05:00"}, 100)
    service.open.assert_called_once()
