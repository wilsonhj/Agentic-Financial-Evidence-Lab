"""Discovery and offline JSON Schema resolution, including in the installed wheel."""

from __future__ import annotations

import json
from importlib.resources import files
from typing import Any

from mcp import types

SCHEMAS: dict[str, dict[str, Any]] = json.loads(
    files("fel_mcp").joinpath("schemas.json").read_text(encoding="utf-8")
)
_BY_ID = {schema["$id"]: schema for schema in SCHEMAS.values()}

_NEXT_PAGE = (
    "Long results are paged. A next_cursor is valid for the same arguments with the "
    "effective_as_of (as as_of) and corpus_version_id of the evidence_context."
)
_DESCRIPTIONS = {
    "resolve_company": (
        "Resolve company",
        "Find issuers by name, ticker or CIK with visible filing coverage.",
    ),
    "list_filings": (
        "List filings",
        "List a company's visible SEC filings and publication times. " + _NEXT_PAGE,
    ),
    "search_filings": (
        "Search filings",
        "Rank passages, facts and tables with citations and retrieval scores.",
    ),
    "read_filing": (
        "Read filing",
        "Read a bounded filing section with its outline and cited spans. " + _NEXT_PAGE,
    ),
    "get_citation": ("Get citation", "Retrieve a visible source span and verify its text hash."),
    "get_financial_facts": (
        "Get financial facts",
        "List reported financial facts with exact values, periods, units and citations. "
        + _NEXT_PAGE,
    ),
    "verify_claim": (
        "Verify claim",
        "Check cited spans, quotes and numeric values with deterministic rules.",
    ),
    "get_corpus_status": (
        "Get corpus status",
        "Show cutoff-specific coverage separately from current corpus and index availability.",
    ),
}


def _inline(node: Any, root: dict[str, Any]) -> Any:
    """Resolve only bundled contracts, including local references in the verifier."""
    if isinstance(node, list):
        return [_inline(item, root) for item in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        ref = node["$ref"]
        if ref.startswith("#/$defs/"):
            return _inline(root["$defs"][ref.split("/")[-1]], root)
        return _inline(_BY_ID[ref], _BY_ID[ref])
    return {k: _inline(v, root) for k, v in node.items() if k not in {"$id", "$defs", "$schema"}}


def _tool(name: str, title: str, description: str) -> types.Tool:
    key = "mcp-" + name.replace("_", "-")
    output = SCHEMAS[key + "-output"]
    return types.Tool(
        name=name,
        title=title,
        description=description,
        annotations=types.ToolAnnotations(
            title=title,
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        input_schema=SCHEMAS[key + "-input"],
        output_schema={**output, **_inline(output, output)},
    )


TOOLS = [_tool(name, *info) for name, info in _DESCRIPTIONS.items()]
