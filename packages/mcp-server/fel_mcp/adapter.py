"""Translate MCP wire data at the boundary of the frozen, typed evidence services."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager
from dataclasses import fields, is_dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from jsonschema import Draft202012Validator, FormatChecker  # type: ignore[import-untyped]
from mcp import types

from fel_mcp.contracts import TOOLS
from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.context import effective_as_of
from fel_retrieval.evidence.limits import check_request, invalid_input

Session = Callable[
    [float], AbstractContextManager[tuple[i.EvidenceReadService, i.VerificationReportBuilder]]
]
_INPUTS = {
    tool.name: Draft202012Validator(tool.input_schema, format_checker=FormatChecker())
    for tool in TOOLS
}
_OUTPUTS = {tool.name: Draft202012Validator(tool.output_schema) for tool in TOOLS}
_RESOURCES = {"filings": ("read_filing", "accession"), "spans": ("get_citation", "span_id")}
# Conservative bound for byte-based tokenizers. Include the text copy and every link.
MAX_OUTPUT_BYTES = 20_000


def _reference(raw: dict[str, Any]) -> i.SpanRef:
    if "span_id" in raw:
        ref: i.SpanRef = i.SpanIdRef(raw["span_id"])
    else:
        if raw["start_char"] > raw["end_char"]:
            raise invalid_input("end_char", "must not precede start_char")
        ref = i.SpanRangeRef(raw["document_version_id"], raw["start_char"], raw["end_char"])
    check_request(ref)
    return ref


def _claim(raw: dict[str, Any]) -> i.VerifyClaimRequest:
    refs = tuple(i.CitedSpan(_reference(item), item.get("quote")) for item in raw["citations"])
    numeric = None
    if "numeric" in raw:
        values = raw["numeric"]
        if not i.is_period_key(values["period"]):
            raise invalid_input("numeric.period", "must contain real dates in order")
        numeric = i.ClaimNumeric(**{**values, "value": Decimal(values["value"])})
    return i.VerifyClaimRequest(raw["claim"], refs, numeric)


def _context(raw: dict[str, Any], now: datetime, name: str) -> i.ContextRequest:
    value = raw.get("as_of")
    cutoff: date | None = None
    if value is not None:
        try:
            if "T" in value:
                if not value.endswith("Z") and int(value[-2:]) >= 60:
                    raise ValueError
                cutoff = datetime.fromisoformat(value)
            else:
                cutoff = date.fromisoformat(value)
        except ValueError:
            raise invalid_input("as_of", "must be a valid ISO date or offset timestamp") from None
    effective_as_of(cutoff, now)
    if raw.get("timestamp_mode", "strict") != "strict":
        raise invalid_input("timestamp_mode", "must be strict")
    filters = {f.name: raw[f.name] for f in fields(i.ContextFilters) if f.name in raw}
    if isinstance(filters.get("section"), tuple):
        filters["section"] = json.dumps(filters["section"], ensure_ascii=False)
    return i.ContextRequest(
        request_time=now,
        as_of=cutoff,
        corpus_version_id=raw.get("corpus_version_id"),
        index_version_id=raw.get("index_version_id"),
        verifier_version=raw.get("verifier_version"),
        require_index=name == "search_filings",
        filters=i.ContextFilters(**filters),
    )


def _parse(name: str, data: dict[str, Any]) -> Any:
    # Check the decimal grammar before the schema pattern, including final newlines.
    num = data.get("numeric")
    if isinstance(num, dict) and isinstance(num.get("value"), str):
        value = num["value"]
        if (
            not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", value)
            or len(Decimal(value).as_tuple().digits) > 34
        ):
            raise invalid_input(
                "numeric.value", "must be a decimal with at most 34 significant digits"
            )
    error = next(_INPUTS[name].iter_errors(data), None)
    if error:
        # A jsonschema error's message may contain the claim itself. Only use
        # trusted schema constants and paths, never error.message or instance data.
        path = [str(part) for part in error.absolute_path]
        if error.validator == "required":
            missing = next(key for key in error.validator_value if key not in error.instance)
            raise invalid_input(".".join([*path, missing]), "is required")
        field = ".".join(path) or "arguments"
        if error.validator in {
            "maxLength",
            "maxItems",
            "maximum",
            "minimum",
            "minLength",
            "minItems",
        }:
            raise invalid_input(field, f"violates {error.validator} {error.validator_value}")
        raise invalid_input(field, f"must satisfy the {error.validator} constraint for {name}")
    raw = {k: tuple(v) if isinstance(v, list) else v for k, v in data.items()}
    if name == "verify_claim":
        return _claim(raw)
    if name == "get_citation":
        return _reference(raw)
    if name == "get_corpus_status":
        return None
    model = {
        "resolve_company": i.ResolveCompanyRequest,
        "list_filings": i.ListFilingsRequest,
        "search_filings": i.SearchRequest,
        "read_filing": i.ReadFilingRequest,
        "get_financial_facts": i.FactsRequest,
    }[name]
    request = model(**{f.name: raw[f.name] for f in fields(model) if f.name in raw})
    check_request(request)
    return request


def _wire(value: Any) -> Any:
    """Preserve required nulls. Omit only the fields absent from this schema variant."""
    if is_dataclass(value) and not isinstance(value, type):
        result = {}
        for field in fields(value):
            key = field.name
            item = getattr(value, key)
            if isinstance(value, i.ContextFilters) and item is None:
                continue
            if isinstance(value, i.Citation) and key == "reader_url":
                continue  # No public, scope-preserving reader yet (#108).
            if (
                isinstance(value, i.CitationVerdict)
                and not value.checks.visible
                and key == "numeric_checks"
            ):
                continue
            result["from" if key == "from_" else key] = _wire(item)
        return result
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, tuple):
        return [_wire(v) for v in value]
    if isinstance(value, Mapping):
        return dict(value)
    return value


def _links(node: Any, query: str) -> Iterator[str]:
    if isinstance(node, dict):
        for kind, (_, field) in _RESOURCES.items():
            if node.get(field):
                yield f"fel://{kind}/{node[field]}?{query}"
        for key, value in node.items():
            if key != "dimensions":  # Arbitrary XBRL dimension names are not resource IDs.
                yield from _links(value, query)
    elif isinstance(node, list):
        for value in node:
            yield from _links(value, query)


def _check_size(result: types.CallToolResult | types.ReadResourceResult) -> None:
    if len(result.model_dump_json(by_alias=True, exclude_none=True).encode()) > MAX_OUTPUT_BYTES:
        raise invalid_input(
            "output", "exceeds the byte budget, narrow the section or reduce the page size"
        )


class Adapter:
    tools = TOOLS
    templates = [
        types.ResourceTemplate(
            name=kind,
            uri_template=f"fel://{kind}/{{{field}}}{{?as_of,corpus_version_id}}",
            mime_type="application/json",
        )
        for kind, (_, field) in _RESOURCES.items()
    ]

    def __init__(self, session: Session, *, clock: Callable[[], datetime]) -> None:
        self.session = session
        self.clock = clock

    def _execute(self, name: str, args: dict[str, Any], deadline: float) -> dict[str, Any]:
        now = self.clock()
        request = _parse(name, args)
        context = _context(
            {k: tuple(v) if isinstance(v, list) else v for k, v in args.items()}, now, name
        )
        with self.session(deadline) as (service, verifier):
            resolved = service.resolve_context(context)
            if name == "get_corpus_status":
                body = _wire(service.corpus_coverage(resolved))
                body["live_status"] = _wire(service.live_status(now))
            else:
                methods: dict[str, Callable[[Any, i.EvidenceContext], object]] = {
                    "get_citation": service.get_citation,
                    "resolve_company": service.resolve_company,
                    "list_filings": service.list_filings,
                    "search_filings": service.search,
                    "read_filing": service.read_filing,
                    "get_financial_facts": service.get_facts,
                    "verify_claim": verifier.build,
                }
                body = _wire(methods[name](request, resolved))
        if not isinstance(body, dict) or not _OUTPUTS[name].is_valid(body):
            raise i.EvidenceReadError(
                "integrity_error",
                "Evidence failed contract checks.",
                retryable=False,
                recovery="Contact the corpus operator.",
            )
        return body

    def call(self, name: str, arguments: dict[str, Any], deadline: float) -> types.CallToolResult:
        body = self._execute(name, arguments, deadline)
        scope = body["evidence_context"]
        query = urlencode(
            {"as_of": scope["effective_as_of"], "corpus_version_id": scope["corpus_version_id"]}
        )
        result = types.CallToolResult(
            structured_content=body,
            content=[
                types.TextContent(text=json.dumps(body, ensure_ascii=False, separators=(",", ":"))),
                *(
                    types.ResourceLink(
                        uri=uri, name=uri.split("?")[0], mime_type="application/json"
                    )
                    for uri in dict.fromkeys(_links(body, query))
                ),
            ],
        )
        _check_size(result)
        return result

    def read(self, uri: str, deadline: float) -> types.ReadResourceResult:
        try:
            parts = urlsplit(uri)
            name, field = _RESOURCES[parts.netloc]
            query = dict(
                parse_qsl(
                    parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=2
                )
            )
            if (
                parts.scheme != "fel"
                or parts.fragment
                or not parts.path.startswith("/")
                or set(query) != {"as_of", "corpus_version_id"}
                or "T" not in query["as_of"]
            ):
                raise ValueError
        except (ValueError, KeyError):
            raise invalid_input(
                "uri", "must identify one filing or span with a cutoff and corpus pin"
            ) from None
        body = self._execute(name, {field: parts.path[1:], **query}, deadline)
        result = types.ReadResourceResult(
            contents=[
                types.TextResourceContents(
                    uri=uri,
                    mime_type="application/json",
                    text=json.dumps(body, ensure_ascii=False, separators=(",", ":")),
                )
            ]
        )
        _check_size(result)
        return result
