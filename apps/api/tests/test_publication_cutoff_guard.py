"""No SQL read may decide filing visibility on ``published_at`` alone (ADR-0034, #482).

``published_at`` is the filing date at midnight UTC, so comparing it with a
cutoff shows a filing hours before it was public. Every read must compare the
publication instant instead::

    GREATEST(COALESCE(d.public_at, d.published_at), d.published_at) <= cutoff

The strict public surface may drop the COALESCE, because it excludes rows whose
``public_at`` is unknown. This test scans the SQL in string literals of shipped
Python code. It does not see comparisons of already loaded values in Python, or
a read that has no cutoff at all.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
ROOTS = ("apps", "workers", "packages", "evals", "scripts")
SKIPPED_DIRS = {"tests", "node_modules", ".venv", "__pycache__"}

_COLUMN = r"(?:\w+\.|\{\}\.)?"
_PUBLICATION_INSTANT = re.compile(
    rf"GREATEST\s*\(\s*(?:COALESCE\s*\(\s*{_COLUMN}public_at\s*,\s*{_COLUMN}published_at\s*\)"
    rf"|{_COLUMN}public_at)\s*,\s*{_COLUMN}published_at\s*\)",
    re.IGNORECASE,
)
# What may follow the column before the operator: a zone shift, casts, parentheses.
_SUFFIX = r"(?:\s+AT\s+TIME\s+ZONE\s+'[^']*'|\s*::\s*\w+|\s*\))*"
_ORDERING = r"(?:<=|>=|<(?!>)|>)"
_BARE_COMPARISON = re.compile(
    rf"\bpublished_at\b{_SUFFIX}\s*(?:{_ORDERING}|(?:NOT\s+)?BETWEEN\b)"
    rf"|{_ORDERING}\s*(?:\w+\s*)?\(*\s*{_COLUMN}published_at\b",
    re.IGNORECASE,
)


def _sources() -> Iterator[Path]:
    for root in ROOTS:
        for path in sorted((REPO_ROOT / root).rglob("*.py")):
            if not SKIPPED_DIRS.intersection(path.relative_to(REPO_ROOT).parts):
                yield path


def _strings(tree: ast.AST) -> Iterator[tuple[int, str]]:
    """String literals, with f-string holes as ``{}`` and docstrings left out."""
    skipped: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            skipped.add(id(node.value))
        elif isinstance(node, ast.JoinedStr):
            skipped.update(id(part) for part in node.values)
    for node in ast.walk(tree):
        if id(node) in skipped:
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value
        elif isinstance(node, ast.JoinedStr):
            parts = (
                str(part.value) if isinstance(part, ast.Constant) else "{}" for part in node.values
            )
            yield node.lineno, "".join(parts)


def _violations(source: str) -> list[int]:
    return [
        line
        for line, text in _strings(ast.parse(source))
        if _BARE_COMPARISON.search(_PUBLICATION_INSTANT.sub("PUBLICATION_INSTANT", text))
    ]


def test_no_shipped_sql_filters_visibility_on_published_at_alone() -> None:
    found = [
        f"{path.relative_to(REPO_ROOT)}:{line}"
        for path in _sources()
        for line in _violations(path.read_text(encoding="utf-8"))
    ]
    assert found == [], (
        "SQL compares published_at with a cutoff on its own. Use "
        "GREATEST(COALESCE(d.public_at, d.published_at), d.published_at) (ADR-0034)."
    )


def test_every_known_read_is_scanned_and_caught_if_it_regresses() -> None:
    """Undo each correct comparison in turn, so the scan cannot pass by missing a file."""
    guarded: set[str] = set()
    for path in _sources():
        source = path.read_text(encoding="utf-8")
        for match in re.finditer(_PUBLICATION_INSTANT.pattern + r"\s*<=", source, re.IGNORECASE):
            regressed = f"{source[: match.start()]}d.published_at <={source[match.end() :]}"
            if _strings_changed(source, regressed):
                name = str(path.relative_to(REPO_ROOT))
                assert _violations(regressed), f"{name}: {match.group()}"
                guarded.add(name)
    assert guarded >= {
        "apps/api/app/corpus.py",
        "apps/api/app/extraction/evidence.py",
        "apps/api/app/reader.py",
        "packages/retrieval/fel_retrieval/evidence/visibility.py",
        "packages/retrieval/fel_retrieval/lanes.py",
    }


def _strings_changed(before: str, after: str) -> bool:
    """False when the edit landed in a comment or a docstring."""
    return [t for _, t in _strings(ast.parse(before))] != [t for _, t in _strings(ast.parse(after))]


@pytest.mark.parametrize(
    "sql",
    [
        "WHERE d.published_at <= %s",
        "WHERE published_at<=%(as_of)s",
        "WHERE %s >= d.published_at",
        "WHERE d.published_at < %s",
        "WHERE d.published_at\n  <= %s",
        "WHERE d.published_at::date <= %s",
        "WHERE (d.published_at AT TIME ZONE 'UTC')::date <= %s",
        "WHERE d.published_at BETWEEN %s AND %s",
        "WHERE COALESCE(d.public_at, d.published_at) <= %s",
        "WHERE GREATEST(COALESCE(d.public_at, d.published_at), d.published_at) <= %s"
        " AND s.published_at <= %s",
    ],
)
def test_bare_comparisons_are_rejected(sql: str) -> None:
    assert _violations(f"SQL = {sql!r}")
    assert _violations("SQL = f" + repr(sql.replace("d.", "{alias}.")))


@pytest.mark.parametrize(
    "sql",
    [
        "WHERE GREATEST(COALESCE(d.public_at, d.published_at), d.published_at) <= %s",
        "WHERE GREATEST(COALESCE(d.public_at,d.published_at),d.published_at)<=%s",
        "WHERE d.public_at IS NOT NULL AND GREATEST(d.public_at, d.published_at) <= %(as_of)s",
        "SELECT d.published_at FROM documents d ORDER BY d.published_at DESC",
        "UPDATE corpus_versions SET published_at = now() WHERE id = %s",
    ],
)
def test_publication_instant_and_plain_uses_are_allowed(sql: str) -> None:
    assert _violations(f"SQL = {sql!r}") == []
