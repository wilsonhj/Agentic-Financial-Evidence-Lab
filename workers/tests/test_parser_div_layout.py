"""#478: prose in filings that use <div> instead of <p>."""

from __future__ import annotations

import hashlib
import pathlib

import pytest

from fel_workers.ingestion.parser import ParsedDocument, parse_filing

FIXTURES = pathlib.Path(__file__).parent / "fixtures"

_IX_HEADER = """
<div style="display:none"><ix:header><ix:resources>
<xbrli:context id="c1">
  <xbrli:entity><xbrli:identifier scheme="cik">1</xbrli:identifier></xbrli:entity>
  <xbrli:period><xbrli:instant>2026-03-31</xbrli:instant></xbrli:period>
</xbrli:context>
<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>
</ix:resources></ix:header></div>
"""
_FACT = '<ix:nonFraction name="us-gaap:Assets" contextRef="c1" unitRef="usd">{}</ix:nonFraction>'


def _parse(html: str) -> ParsedDocument:
    parsed = parse_filing(f"<html><body>{html}</body></html>".encode())
    _verify(parsed)
    return parsed


def _verify(parsed: ParsedDocument) -> None:
    """Every span is exact and unique, and lies in the section that it names."""
    sections = {section.id: section for section in parsed.sections}
    assert len({span.id for span in parsed.spans}) == len(parsed.spans)
    assert len({(span.start_char, span.end_char) for span in parsed.spans}) == len(parsed.spans)
    for span in parsed.spans:
        covered = parsed.text[span.start_char : span.end_char]
        assert covered == span.text == covered.strip() != ""
        assert span.text_hash == "sha256:" + hashlib.sha256(covered.encode()).hexdigest()
        section = sections[span.section_id]
        assert section.start_char <= span.start_char < span.end_char <= section.end_char
    assert parsed.sections[0].start_char == 0
    assert parsed.sections[-1].end_char == len(parsed.text)
    for before, after in zip(parsed.sections, parsed.sections[1:], strict=False):
        assert before.end_char == after.start_char


def _texts(parsed: ParsedDocument) -> list[str]:
    return [span.text for span in parsed.spans]


# -- passages ----------------------------------------------------------------


def test_div_prose_is_citable_as_one_passage_per_block() -> None:
    parsed = _parse(
        "<div><div><span>Net revenue retention</span><span> rate was 125%.</span></div>"
        "<div>Second block.</div></div>"
    )
    assert _texts(parsed) == ["Net revenue retention rate was 125%.", "Second block."]


def test_text_around_a_nested_block_is_cited_without_overlap() -> None:
    parsed = _parse("<div>before<div>inside</div>after</div>")
    assert _texts(parsed) == ["before", "inside", "after"]


def test_a_paragraph_keeps_its_single_span_whatever_it_contains() -> None:
    parsed = _parse("<div>a<p>b<div>c</div>d</p>e</div>")
    assert _texts(parsed) == ["a", "b\nc\nd", "e"]


def test_an_unclosed_paragraph_does_not_hide_the_text_after_it() -> None:
    parsed = _parse("<p>one<div>two</div><div>three</div>")
    assert _texts(parsed) == ["one", "two", "three"]


def test_table_text_is_cited_by_its_rows_only() -> None:
    parsed = _parse(
        "<div>Intro.<table><tr><th><div>Metric</div></th></tr>"
        "<tr><td><div>Revenue</div></td><td><div>100</div></td></tr></table>Outro.</div>"
    )
    assert sorted(_texts(parsed)) == ["Intro.", "Outro.", "Revenue\n100"]


@pytest.mark.parametrize("noise", ["45", "______", "\u200b", "(1)", "$ 1,234"])
def test_blocks_without_a_letter_are_not_passages(noise: str) -> None:
    assert _texts(_parse(f"<div>{noise}</div><div>Text.</div>")) == ["Text."]


def test_a_marker_before_the_words_stays_in_the_passage() -> None:
    parsed = _parse("<div><span>(1)</span><span>Net of tax.</span></div>")
    assert _texts(parsed) == ["(1) Net of tax."]


def test_title_and_style_text_is_not_prose() -> None:
    parsed = parse_filing(
        b"<html><head><title>abcd-20260331</title><style>div {color: red}</style></head>"
        b"<body><div>Text.</div></body></html>"
    )
    _verify(parsed)
    assert _texts(parsed) == ["Text."]


def test_a_fact_covering_its_whole_block_shares_the_passage() -> None:
    parsed = _parse(
        _IX_HEADER
        + f"<div>{_FACT.format('5 million')}</div>"
        + f"<div>Assets were {_FACT.format('7')} dollars.</div>"
    )
    assert _texts(parsed) == ["5 million", "Assets were 7 dollars.", "7"]
    assert [fact.span_id for fact in parsed.facts] == [parsed.spans[0].id, parsed.spans[2].id]


def test_layout_does_not_change_canonical_text() -> None:
    parsed = _parse("<div>a<span>b</span></div><table><tr><td>c</td></tr></table>")
    assert parsed.text == "a b\nc\n"


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("sec_excerpt_*.html")), ids=lambda p: p.stem)
def test_committed_sec_excerpts_verify(path: pathlib.Path) -> None:
    _verify(parse_filing(path.read_bytes()))
