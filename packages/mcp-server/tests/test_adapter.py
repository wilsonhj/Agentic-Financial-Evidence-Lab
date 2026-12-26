"""Exercise the actual SDK against all eight frozen input/output pairs."""

import json
import logging
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest
from mcp import Client, types
from pydantic import TypeAdapter

from fel_mcp import adapter as adapter_module
from fel_mcp.adapter import MAX_OUTPUT_BYTES, Adapter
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

    return Adapter(session)


@pytest.mark.anyio
async def test_every_tool_over_sdk(service):
    before = datetime.now(UTC)
    async with Client(create_server(adapter(service), admission=Admission(rpm=20))) as client:
        for name in CASES:
            result = await client.call_tool(name, fixture(name))
            assert not result.is_error, result
            assert result.structured_content == fixture(name, "output")
            assert json.loads(result.content[0].text) == result.structured_content
            request = service.resolve_context.call_args.args[0]
            assert request.require_index == (name == "search_filings")
            assert before <= request.request_time <= datetime.now(UTC)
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
        ("resolve_company", {"query": "secret \ud800"}),
        ("verify_claim", {"claim": "secret \udfff"}),
    ],
)
def test_invalid_before_open(service, name, updates):
    with pytest.raises(i.EvidenceReadError) as exc:
        adapter(service).call(name, fixture(name) | updates, 100, NOW)
    assert exc.value.code == "invalid_input"
    assert "secret" not in exc.value.message
    service.open.assert_not_called()


def test_links_bind_cutoff_and_corpus_and_reuse_guard(service):
    api = adapter(service)
    reply = api.call("get_citation", fixture("get_citation"), 100, NOW)
    links = [block.uri for block in reply.content if isinstance(block, types.ResourceLink)]
    assert len(links) == 2
    for uri in links:
        service.reset_mock()
        resource = api.read(uri, 100, NOW)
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
                api.read(bad, 100, NOW)
        service.open.assert_not_called()


def _size(reply):
    # A client shows the model the text or the structured copy, never both.
    text, *links = reply.content
    return len(text.text.encode()) + sum(
        len(link.model_dump_json(by_alias=True, exclude_none=True).encode()) for link in links
    )


def test_output_limit_counts_one_copy_of_the_evidence_and_its_links(service, caplog):
    api, args = adapter(service), fixture("get_citation")
    result = service.get_citation.return_value

    def text(value):
        citation = replace(result.citation, text=value)
        service.get_citation.return_value = replace(result, citation=citation)

    text("")
    spare = MAX_OUTPUT_BYTES - _size(api.call("get_citation", args, 100, NOW))
    text("x" * spare)
    reply = api.call("get_citation", args, 100, NOW)
    assert _size(reply) == MAX_OUTPUT_BYTES
    link = next(b.uri for b in reply.content[1:] if b.uri.startswith("fel://spans/"))
    api.read(link, 100, NOW)
    text("")
    with pytest.raises(i.EvidenceReadError):
        api.read(" " * MAX_OUTPUT_BYTES + link, 100, NOW)  # the reply repeats the caller's URI
    text("x" * (spare + 1))
    with caplog.at_level(logging.WARNING), pytest.raises(i.EvidenceReadError) as error:
        api.call("get_citation", args, 100, NOW)
    assert (error.value.code, error.value.field) == ("invalid_input", "span_id")
    assert "get_citation" in caplog.text and str(MAX_OUTPUT_BYTES + 1) in caplog.text
    span = {"document_version_id": args["corpus_version_id"], "start_char": 0, "end_char": 9}
    pins = {key: args[key] for key in ("as_of", "corpus_version_id") if key in args}
    with pytest.raises(i.EvidenceReadError, match="end_char"):
        api.call("get_citation", span | pins, 100, NOW)
    text("資料" * MAX_OUTPUT_BYTES)
    with pytest.raises(i.EvidenceReadError, match="span_id"):
        api.read(link, 100, NOW)


@pytest.mark.parametrize(
    "name,field",
    [
        ("search_filings", "top_k"),
        ("list_filings", "limit"),
        ("get_financial_facts", "limit"),
        ("read_filing", "section"),
        ("verify_claim", "citations"),
        ("resolve_company", "query"),
    ],
)
def test_an_oversized_result_names_the_argument_to_reduce(service, monkeypatch, name, field):
    monkeypatch.setattr("fel_mcp.adapter.MAX_OUTPUT_BYTES", 10)
    with pytest.raises(i.EvidenceReadError) as error:
        adapter(service).call(name, fixture(name), 100, NOW)
    assert error.value.field == field
    assert error.value.recovery != "Correct the named field and send the request again."


def test_output_that_breaks_the_contract_is_logged_without_its_text(service, caplog):
    result = service.get_citation.return_value
    citation = replace(result.citation, text_hash="private text")
    service.get_citation.return_value = replace(result, citation=citation)
    with caplog.at_level(logging.ERROR), pytest.raises(i.EvidenceReadError) as error:
        adapter(service).call("get_citation", fixture("get_citation"), 100, NOW)
    assert error.value.code == "integrity_error"
    assert "get_citation" in caplog.text and "text_hash" in caplog.text
    assert "private text" not in caplog.text


def test_invalid_request_names_constraint_not_private_input(service):
    with pytest.raises(i.EvidenceReadError) as exc:
        adapter(service).call("verify_claim", {"claim": "never echo this"}, 100, NOW)
    assert exc.value.field == "citations"
    assert "never echo" not in exc.value.message
    with pytest.raises(i.EvidenceReadError) as exc:
        adapter(service).call("list_filings", {"company": "CRM", "limit": 51}, 100, NOW)
    assert "50" in exc.value.message


def test_wire_reads_preserve_the_utc_lower_bound_and_immutable_pins(service):
    api = adapter(service)
    args = fixture("get_citation") | {"as_of": "1993-12-31T19:00:00-05:00"}
    api.call("get_citation", args, 100, NOW)
    assert service.resolve_context.call_args.args[0].as_of == datetime(1994, 1, 1, tzinfo=UTC)
    with pytest.raises(i.EvidenceReadError):
        api.call("get_citation", args | {"as_of": "1993-12-31T18:59:59-05:00"}, 100, NOW)
    service.open.assert_called_once()


@pytest.mark.parametrize(
    "name,updates,field,constraint",
    [
        (
            "verify_claim",
            {"citations": [fixture("get_citation") | {"quote": "secret" * 200}]},
            "citations.0",
            "oneOf",  # a citation takes no pins, so neither form of it was meant
        ),
        (
            "verify_claim",
            {"citations": [{"span_id": fixture("get_citation")["span_id"], "quote": "s" * 1001}]},
            "citations.0.quote",
            "maxLength 1000",
        ),
        ("verify_claim", {"citations": [{"span_id": "secret"}]}, "citations.0.span_id", ""),
    ],
)
def test_a_nested_error_names_its_own_field_and_constraint(
    service, name, updates, field, constraint
):
    with pytest.raises(i.EvidenceReadError) as error:
        adapter(service).call(name, fixture(name) | updates, 100, NOW)
    assert error.value.field == field and constraint in error.value.message
    assert "secret" not in error.value.message


@pytest.mark.parametrize(
    "field,value",
    [
        ("span_id", "not-a-uuid"),
        ("source_url", "https://not a url"),
        ("source_url", "https://[broken"),
        ("public_at", "2024-02-30T00:00:00Z"),
    ],
)
def test_a_malformed_value_is_never_returned(service, monkeypatch, caplog, field, value):
    def broken(result, _dump=adapter_module._wire):
        body = _dump(result)
        if isinstance(body, dict) and "citation" in body:
            body["citation"][field] = value
        return body

    monkeypatch.setattr(adapter_module, "_wire", broken)
    with pytest.raises(i.EvidenceReadError) as error:
        adapter(service).call("get_citation", fixture("get_citation"), 100, NOW)
    assert error.value.code == "integrity_error"
    assert value not in error.value.message + caplog.text
