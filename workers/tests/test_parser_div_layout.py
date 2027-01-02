"""#478: prose in filings that use <div> instead of <p>, and text that a filing hides."""

from __future__ import annotations

import hashlib
import pathlib
import re
import time
import tracemalloc
import uuid
from collections.abc import Iterator

import pytest

from fel_workers.ingestion import parser as parser_module
from fel_workers.ingestion.parser import ROOT_HEADING, ParsedDocument, parse_filing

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


_SHOWN = "visibility:visible;font-size:10pt"


_LONG = "Revenue from contracts with customers grew in each quarter of fiscal 2025"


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


def _headings(parsed: ParsedDocument) -> list[str]:
    return [section.heading for section in parsed.sections]


_ROW = "<table><tr><td>Cash</td><td>12</td></tr></table>"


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


@pytest.mark.parametrize("block", ["<div>Up</div>", "<ul><li>Up</ul>"])
def test_a_paragraph_that_ends_with_a_block_stays_when_another_follows(block: str) -> None:
    assert _texts(_parse(f"<p>Sales{block}</p><p>Costs</p>")) == ["Sales\nUp", "Costs"]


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


def test_title_and_script_text_is_not_prose() -> None:
    parsed = parse_filing(
        b"<html><head><title>abcd-20260331</title><script>let red = 1;</script></head>"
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


@pytest.mark.parametrize("blocks", [10_000, 10_001])
def test_div_passages_count_towards_the_reader_warning(blocks: int) -> None:
    warning = parse_filing(b"<div>Text.</div>" * blocks).reader_warning
    assert (warning is not None) == (blocks > 10_000)


def test_layout_does_not_change_canonical_text() -> None:
    parsed = _parse("<div>a<span>b</span></div><table><tr><td>c</td></tr></table>")
    assert parsed.text == "a b\nc\n"


HIDING = [
    "hidden",
    'hidden=""',
    'style="display:none"',
    'style="color:red; DISPLAY : None !important; display:block"',
    'style="visibility:hidden"',
]


@pytest.mark.parametrize("tag", ["div", "p", "span"])
@pytest.mark.parametrize("hiding", HIDING)
def test_text_that_a_reader_cannot_see_is_never_a_passage(tag: str, hiding: str) -> None:
    secret = f"<{tag} {hiding}>Secret <b>nested</b> 7</{tag}>"
    plain = _parse(f"<div>Seen.</div><{tag}>Secret <b>nested</b> 7</{tag}><div>Also.</div>")
    parsed = _parse(f"<div>Seen.</div>{secret}<div>Also.</div>")
    assert _texts(parsed) == ["Seen.", "Also."]
    assert parsed.text == plain.text
    for block in ("div", "p"):
        inside = _parse(f"<{block}>Before <span {hiding}>secret</span> after.</{block}>")
        assert _texts(inside) == ["Before", "after."]


@pytest.mark.parametrize("block", ["<div>Secret.</div>", "<p>Secret.</p>", "Secret."])
def test_blocks_inside_a_hidden_subtree_stay_hidden(block: str) -> None:
    html = f'<div style="display:none"><div>x</div>{block}<br><img src="a">{block}</div>'
    assert _texts(_parse(html + "<p>Seen.</p>")) == ["Seen."]


def test_template_text_is_not_prose() -> None:
    assert _texts(_parse("<template><p>Secret.</p></template><p>Seen.</p>")) == ["Seen."]


@pytest.mark.parametrize("tag", ["script", "style", "title", "template"])
def test_the_text_of_an_unclosed_unseen_element_is_not_prose(tag: str) -> None:
    assert _texts(_parse(f"<p>Seen.</p><div><{tag}>Secret words")) == ["Seen."]


def test_inline_xbrl_header_text_is_not_prose() -> None:
    note = (
        '<ix:hidden><ix:nonNumeric name="dei:X" contextRef="c1">Secret.</ix:nonNumeric></ix:hidden>'
    )
    header = _IX_HEADER.replace("<ix:header>", f"<ix:header>{note}")
    for html in (header, header.replace(' style="display:none"', "")):
        assert _texts(_parse(html + "<div>Seen.</div>")) == ["Seen."]


@pytest.mark.parametrize(
    "stray",
    [
        "<br hidden>",
        '<img style="display:none">',
        "<br hidden/>",
        '<keygen style="display:none">',
        "<basefont hidden>",
        "<bgsound hidden/>",
        '<table><tr><td style="display:none"/></tr></table>',
        "<p hidden>",
        "<div><span hidden></div>",
        "<div hidden></span></p></div>",
    ],
)
def test_a_hiding_tag_that_ends_does_not_hide_the_rest_of_the_filing(stray: str) -> None:
    assert _texts(_parse(f"{stray}<div>Seen.</div><p>Also.</p>")) == ["Seen.", "Also."]
    row = "<h2>Assets</h2><table><tr><td>Cash</td><td>12</td></tr></table>"
    assert _texts(_parse(stray + row)) == _texts(_parse(row)) != []


def test_a_visible_style_or_an_invisible_character_does_not_cut_prose() -> None:
    assert _texts(_parse('<p style="display:block;overflow:hidden">Seen.</p>')) == ["Seen."]
    parsed = _parse('<p>One <span style="visibility:hidden">\u200b</span> two.</p>')
    assert _texts(parsed) == ["One \u200b two."]


@pytest.mark.parametrize("block", ["div", "p"])
def test_hidden_punctuation_never_reaches_a_passage(block: str) -> None:
    parsed = _parse(f"<{block}>Income was <span hidden>-</span>$50 million.</{block}>")
    assert _texts(parsed) == ["Income was", "$50 million."]


@pytest.mark.parametrize("block", ["div", "p"])
def test_visible_figures_beside_hidden_text_stay_citable(block: str) -> None:
    parsed = _parse(f"<{block}>Margin was <span hidden>draft</span>25%.</{block}>")
    assert _texts(parsed) == ["Margin was", "25%."]


def test_letters_that_only_the_hidden_text_has_do_not_make_prose() -> None:
    assert _texts(_parse("<div><span hidden>page</span>45</div><p>Seen.</p>")) == ["Seen."]


def test_a_row_with_hidden_text_is_not_cited_and_its_paragraphs_are_once() -> None:
    row = "<table><tr><td><p>Cash <span hidden>draft</span> flow</p></td></tr></table>"
    assert _texts(_parse(row)) == ["Cash", "flow"]
    assert _texts(_parse(row.replace(" hidden", ""))) == ["Cash draft flow"]
    # Filers hide zero-width characters in thousands of cells: those rows stay whole.
    assert _texts(_parse(row.replace("draft", "\u200b"))) == ["Cash \u200b flow"]


def test_a_heading_that_shows_only_an_invisible_character_opens_no_section() -> None:
    empty = "<h1><span hidden>Table of Contents</span>&#8203;</h1>"
    assert _headings(_parse(empty)) == [ROOT_HEADING]


def test_a_hidden_html_heading_opens_no_section() -> None:
    parsed = _parse(
        "<h1>Real</h1><h2>Part</h2><div hidden><h1>Draft</h1></div><div>Net revenue grew.</div>"
        "<table><tr><td>Cash</td></tr></table><h2>Next</h2><p>More.</p>"
    )
    assert _headings(parsed) == [ROOT_HEADING, "Real", "Part", "Next"]
    assert parsed.sections[3].heading_path == (ROOT_HEADING, "Real", "Next")
    part = parsed.sections[2].id
    assert (
        [s.section_id for s in parsed.spans[:2]]
        == [part, part]
        == [parsed.tables[0].section_id] * 2
    )


@pytest.mark.parametrize(
    ("heading", "title"),
    [
        ("<span hidden>2</span>Financial Statements", "Financial Statements"),
        ("Revenue <span hidden>Draft</span>", "Revenue"),
        ("Net <span hidden>Draft</span> income", "Net income"),
    ],
)
def test_a_partly_hidden_heading_keeps_its_section_and_visible_title(
    heading: str, title: str
) -> None:
    parsed = _parse(f"<h1>Risk Factors</h1><h1>{heading}</h1><p>Revenue rose.</p>")
    assert _headings(parsed) == [ROOT_HEADING, "Risk Factors", title]
    assert parsed.sections[2].heading_path == (ROOT_HEADING, title)
    assert [s.section_id for s in parsed.spans] == [parsed.sections[2].id]


@pytest.mark.parametrize("hiding", HIDING)
@pytest.mark.parametrize("tag", ["div", "span", "section"])
def test_an_unclosed_hiding_tag_hides_what_follows(tag: str, hiding: str) -> None:
    parsed = _parse(f"<h1>Seen</h1><div>Income was <{tag} {hiding}>999<h1>Draft</h1><p>x</p>")
    assert _texts(parsed) == ["Income was"]
    assert _headings(parsed) == [ROOT_HEADING, "Seen"]


@pytest.mark.parametrize(
    ("html", "texts"),
    [
        ("<div>Seen.</div><p hidden>Secret.", ["Seen."]),
        ("<ul><li hidden>Draft<li>Visible growth</ul>", ["Visible growth"]),
        ("<ul><li hidden>Draft<ul><li>Inner</ul>Tail<li>Seen</ul>", ["Seen"]),
        ("<p hidden>Secret<blockquote>Quoted text</blockquote>", ["Quoted text"]),
        ("<p hidden>Secret<figure>Shown</figure>", ["Shown"]),
        ("<dl><dt><p hidden>Secret<dd>Shown</dl>", ["Shown"]),
        ("<p>One<template><section>Secret</section></template>Two</p>", ["One", "Two"]),
        ("<ul><li>One<template><li>Secret</li></template>Two</ul>", ["One", "Two"]),
        ("<dl><dd hidden>Draft<dd>Shown</dl>", ["Shown"]),
        ("<p>Cash <ruby>A<rp>(<rt>x<rp>)</ruby> grew.</p>", ["Cash A", "x", "grew."]),
        ("<p><ruby><rtc hidden>a<rt>b<rb>Shown</ruby></p>", ["Shown"]),
        ("<p>Cash <rp>(<rt>x<rp>)</p>", ["Cash"]),  # Outside a <ruby>, none ends another.
        # Nor does one in a drawing or a formula.
        ("<p><ruby>Cash<math><rt style=display:none>x<rt><mtext>y</math></ruby></p>", ["Cash"]),
        ("<p><ruby>Cash<svg><rt style=display:none>x<rt><desc>y</svg></ruby></p>", ["Cash"]),
        ("<p><ruby>Cash<math><mtext><rt hidden>x<rt>y</math></ruby></p>", ["Cash"]),
        ("<p><ruby>Cash<math></math><rp>(<rt>Seen</ruby></p>", ["Cash", "Seen"]),
        ("<dl><dd hidden>Draft<dl><dt>Inner</dl>Tail<dt>Shown</dl>", ["Shown"]),
        ("<dl><dd hidden><table><tr><td><dt>Draft</td></tr></table>x<dt>Shown</dl>", ["Shown"]),
        ("<ul><li hidden><section><li>Draft</section>x<li>Shown</ul>", ["Shown"]),
        ("<ul><li hidden>Draft<div>x<li>Shown</ul>", ["Shown"]),
        ("<table><tr hidden><td><p>Draft</p><tr><td><p>Cash 12</p></table>", ["Cash 12"]),
        ("<table><tr><td hidden><p>Draft</p><td><p>Cash 12</p></table>", ["Cash 12"]),
        ("<table><td>Cash<tr hidden><td>Draft 12</td></tr></table>", []),
        ("<table><td>Cash<tbody hidden><tr><td>Draft 12</td></tr></table>", []),
        ("<table><tbody hidden><tr><td><p>x</p><tbody><tr><td><p>y</p></table>", ["y"]),
        (
            "<table><tr hidden><td><table><tr><td><p>x</p></table><p>y</p><tr><td><p>z</p></table>",
            ["z"],
        ),
    ],
)
def test_optional_end_tags_bound_what_is_hidden(html: str, texts: list[str]) -> None:
    assert _texts(_parse(html)) == texts


def test_a_table_part_ends_what_is_open_beside_it() -> None:
    hidden = ('<div style="display:none">', "<span hidden>", "<b hidden>", "<div hidden><i>")
    for stray in hidden:
        for start in ("<table>{}<tr><td>", "<table><tbody>{}<tr><td>", "<table><tr>{}<td>"):
            parsed = _parse(f"{start.format(stray)}Cash</td><td>12</td></tr></table><p>On</p>")
            assert [" ".join(text.split()) for text in _texts(parsed)][0] == "Cash 12", stray
        parsed = _parse(f"<table><tr><td>Cash</td>{stray}<td>12</td></tr></table>")
        assert [" ".join(text.split()) for text in _texts(parsed)] == ["Cash 12"], stray
    row = "<tr><td>Cash</td><td>12</td></tr></table>"

    def cited(html: str) -> list[str]:
        return [" ".join(text.split()) for text in _texts(_parse(html))]

    # It stands before the table and stays open after it only if it formats text.
    assert cited(f"<table><b hidden>x{row}<div>Draft</div>") == ["Cash 12"]
    assert cited(f"<table><div hidden>x{row}<div>On</div>") == ["Cash 12", "On"]
    assert cited(f"<table><div hidden><i>x{row}") == ["Cash 12"]
    # In a drawing, the names of table parts mean nothing.
    for drawing in ("svg", "math"):
        assert cited(f'<table><{drawing} style="display:none">{row}</{drawing}>') == []
    # What stands in a cell ends with the cell only.
    assert cited(f"<table><tr><td><div hidden>{row}") == ["Cash 12"]
    assert "Draft 1" not in cited(
        f"<table><tr><td><div hidden><table><tr><td>Draft<td>1</table>{row}"
    )


def test_the_old_name_of_an_image_holds_no_text() -> None:
    for image in ("<image hidden>", "<image hidden/>", '<image style="display:none">'):
        assert _texts(_parse(f"{image}<p>Revenue grew.</p><div>On</div>")) == [
            *("Revenue grew.", "On")
        ]


def test_vertical_alignment_can_clip_an_inline_figure() -> None:
    page = '<div style="height:20px;overflow:hidden">Costs were <span style="{}">10</span></div>'
    for alignment in (
        "-99px",
        "-9em",
        "-100%",
        "-99px!important;vertical-align:baseline",
        "-99px;vertical-align:bad",
    ):
        assert _texts(_parse(page.format(f"vertical-align:{alignment}"))) == [
            "Costs were"
        ], alignment
    for alignment in (
        "2px",
        "-5%",
        "super",
        "middle",
        "-99px;vertical-align:0",
        "-99px;vertical-align:super",
    ):
        assert _texts(_parse(page.format(f"vertical-align:{alignment}"))) == [
            "Costs were 10"
        ], alignment
    assert _texts(_parse(page.format("display:contents;vertical-align:-99px"))) == ["Costs were 10"]
    for alignment in ("99px", "calc(-99px)", "var(--d,-99px)"):
        shifted = page.format(f"vertical-align:{alignment}")
        assert _texts(_parse(shifted + "<div>Up</div>")) == ["Up"], alignment
    for alignment in ("-5px", "-99px", "99px"):
        plain = page.replace("overflow:hidden", "").format(f"vertical-align:{alignment}")
        assert _texts(_parse(plain)) == ["Costs were 10"], alignment
    assert _texts(_parse(page.format("display:none;vertical-align:99px"))) == ["Costs were"]
    # Without a doctype, a number is one of pixels. With one, a browser ignores it.
    for number, texts in (("-99", ["Costs were"]), ("99", []), ("2", ["Costs were 10"])):
        numbered = f'<html><body>{page.format(f"vertical-align:{number}")}</body></html>'
        assert _texts(parse_filing(f"{numbered}<p>Up</p>".encode())) == [*texts, "Up"], number
        strict = parse_filing(f"<!doctype html>{numbered}".encode())
        assert _texts(strict) == ["Costs were 10"], number


@pytest.mark.parametrize(
    ("outer", "inner", "percent", "pixels"),
    [
        ("line-height:50px", "", "75%", "37.5px"),
        ("", "line-height:30px", "60%", "18px"),
        ("", "font:20px/30px serif", "-20%", "-6px"),
        ("", "line-height:12px", "100%", "12px"),
        ("line-height:1.5", "font-size:20px", "60%", "18px"),
    ],
)
def test_vertical_alignment_uses_the_elements_line_height(
    outer: str, inner: str, percent: str, pixels: str
) -> None:
    height = 60 if outer == "line-height:50px" else 20
    page = (
        f'<div style="overflow:hidden;height:{height}px;{outer}">Costs were '
        f'<span style="{inner};vertical-align:{{}}">10</span></div><div>Up</div>'
    )
    assert _texts(_parse(page.format(percent))) == _texts(_parse(page.format(pixels)))


def test_box_limit_requires_an_actual_clip_in_a_fixed_height_page() -> None:
    page = (
        '<div style="height:792pt;overflow:hidden"><div style="height:20px;{}">'
        '<div style="line-height:40px">Revenue grew.</div></div></div>'
    )
    assert _texts(_parse(page.format(""))) == ["Revenue grew."]
    assert _texts(_parse(page.format("overflow:hidden"))) == []
    assert _texts(_parse(page.replace("height:792pt;", "").format(""))) == []


def test_normal_font_height_tracks_the_current_size_when_clipped() -> None:
    page = '<div style="height:20px;overflow:hidden;font-size:99px;{}">{}</div>'
    for css in ("", "line-height:normal"):
        assert _texts(_parse(page.format(css, "Draft figure."))) == []
        assert _texts(_parse(page.format(css, '<div style="font-size:16px">Up</div>'))) == ["Up"]


def test_layout_lines_skip_hidden_blocks_and_count_a_trailing_break_once() -> None:
    page = (
        '<div style="height:60px;overflow:hidden">{}'
        '<div>Costs fell.<span style="vertical-align:14px">1</span></div></div>'
    )
    for before in (
        "<div hidden>Hidden.</div>" * 3,
        '<div style="display:none"><div>Hidden.</div><div>Hidden.</div></div>',
        "<div>Revenue grew.<br></div>",
    ):
        assert _texts(_parse(page.format(before)))[-1:] == ["Costs fell. 1"]
    assert _texts(_parse(page.format("<div>Up<br><br></div>"))) == ["Up"]
    for css in ("opacity:0", "visibility:hidden"):
        before = f'<div style="{css}">X</div>' * 3
        assert _texts(_parse(page.format(before) + "<div>Up</div>")) == ["Up"]


def test_layout_lines_use_the_supplied_line_height() -> None:
    page = (
        '<div style="height:792pt;overflow:hidden;line-height:{}">'
        + "<div>Sale.</div>" * 55
        + '<div>Costs fell.<span style="vertical-align:-2px">2</span></div><div>Later.</div></div>'
    )
    assert _texts(_parse(page.format("12pt")))[-2:] == ["Costs fell. 2", "Later."]
    assert "Later." not in _texts(_parse(page.format("20px")))


def test_row_height_is_the_largest_cell_not_the_sum() -> None:
    page = (
        '<div style="height:792pt;overflow:hidden"><table>{}</table>'
        '<div>Costs fell.<span style="vertical-align:14px">1</span></div><div>Later.</div></div>'
    )
    row = "<tr><td><div>Cash</div></td><td><div>5</div></td><td><div>4</div></td></tr>"
    assert _texts(_parse(page.format(row * 20)))[-2:] == ["Costs fell. 1", "Later."]
    assert "Later." not in _texts(_parse(page.format(row.replace("Cash", "A<br>B<br>C") * 20)))


def test_boxes_shown_as_cells_stand_side_by_side() -> None:
    page = (
        '<div style="width:400px;height:{}px;overflow:hidden">{}'
        '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
    )

    def cell(text: str, more: str = "") -> str:
        return f'<div style="display:table-cell;{more}">{text}</div>'

    def table(*rows: str, more: str = "") -> str:
        return f'<div style="display:table;{more}">' + "".join(rows) + "</div>"

    def row(text: str) -> str:
        return f'<div style="display:table-row">{text}</div>'

    for body, height, shows in (
        (table(cell("A") * 3), 60, True),
        (cell("A") * 3, 60, True),
        (table(row(cell("A") * 3)), 60, True),
        (table(row(cell("A") * 3) * 2), 80, True),
        (table(row(cell("A") * 3) * 2), 40, False),
        # A row is as high as its highest cell.
        (table(cell("A"), cell("A<br>B<br>C"), cell("A")), 60, False),
        (table(cell("A"), cell("A<br>B<br>C"), cell("A")), 100, True),
        (table(cell(_LONG) * 4), 130, False),
        (table(cell("A<br>B<br>C", "height:5px") * 3), 60, False),
        (table(cell(_LONG, "width:800px") * 3), 60, False),
        (table(cell("A") * 3, more="border-spacing:20px"), 60, False),
        (table(cell("A") * 3, more="border-spacing:20px"), 100, True),
        (table("<div>A</div>", more="border-spacing:20px"), 60, False),
        # Another box between them ends the row.
        (cell("A") + "<div>B</div>" + cell("A") + "<div>B</div>", 80, False),
        (cell("A") + "<span>B</span>" + cell("A") + "B", 80, False),
        # These are no cells.
        (cell("A", "display:block") * 3, 60, False),
        (f'<div style="display:grid">{cell("A") * 3}</div>', 60, False),
    ):
        assert ("Costs 1" in _texts(_parse(page.format(height, body)))) is shows, (height, body)


_CLIPPED = (
    '<div style="width:400px;height:{}px;overflow:hidden">{}'
    '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
)


@pytest.mark.parametrize(
    "between",
    [
        '<div style="position:absolute">x</div>',
        '<span style="position:fixed">x</span>',
        "<br>",
        '<img src="x" width="1" height="1">',
        "<wbr>",
        '<br hidden="until-found">',
        '<img src="x" width="1" height="1" hidden="Until-Found">',
    ],
)
def test_what_stands_between_two_cells_ends_their_row(between: str) -> None:
    cells = ('<div style="display:table-cell">A</div>' + between) * 3
    assert "Costs 1" not in _texts(_parse(_CLIPPED.format(60, cells)))
    assert "Costs 1" not in _texts(
        _parse(_CLIPPED.format(60, f'<div style="display:table-cell">{cells}</div>'))
    )


@pytest.mark.parametrize(
    "between", ["<wbr>", "<br>", "x<wbr>", '<img src="x" width="1" height="1">', "<div>x</div>"]
)
def test_what_stands_between_two_cells_of_a_table_is_a_cell(between: str) -> None:
    cells = ('<div style="display:table-cell">A</div>' + between) * 3
    for part in ("table-row", "table-row-group"):
        inside = f'<div style="display:{part}">{cells}</div>'
        body = f'<div style="display:table">{inside}</div>'
        assert "Costs 1" in _texts(_parse(_CLIPPED.format(60, body))), part
    body = f'<div style="display:table">{cells}</div>'
    assert "Costs 1" in _texts(_parse(_CLIPPED.format(60, body)))
    # It may be the highest of them, and a row ends them.
    high = body.replace(between, f"{between}<div>x<br>x<br>x<br>x</div>", 1)
    assert "Costs 1" not in _texts(_parse(_CLIPPED.format(80, high)))
    row = '<div style="display:table-row"><div style="display:table-cell">B</div></div>'
    rows = body.replace(between, row)
    assert "Costs 1" not in _texts(_parse(_CLIPPED.format(80, rows)))


def test_what_has_no_box_ends_no_row_of_cells() -> None:
    for tag in ("br", 'img src="x" width="9" height="9"', 'input type="image"'):
        for hiding in ('style="display:none"', "hidden", 'style="display:contents"'):
            cells = ('<div style="display:table-cell">A</div>' + f"<{tag} {hiding}>") * 3
            assert "Costs 1" in _texts(_parse(_CLIPPED.format(60, cells))), (tag, hiding)


def test_what_a_grid_row_of_told_height_holds_does_not_make_it_higher() -> None:
    for rows, item, count, height, shows in (
        ("grid-template-rows:20px", "A<br>B<br>C<br>D", 1, 60, True),
        ("grid-template-rows:20px", _LONG, 1, 60, True),
        ("grid-auto-rows:20px", _LONG, 2, 80, True),
        ("grid-template-rows:20px;grid-template-columns:repeat(4,1fr)", _LONG, 4, 60, True),
        ("grid-template-rows:auto", "A<br>B<br>C<br>D", 1, 60, False),
        ("grid-template-rows:minmax(20px,auto)", "A<br>B<br>C<br>D", 1, 60, False),
        # A row is as high without anything in it.
        ("grid-template-rows:20px 20px", "A", 1, 60, False),
        ("grid-template-rows:20px 20px", "A", 1, 80, True),
    ):
        grid = f'<div style="display:grid;{rows}">' + f"<div>{item}</div>" * count + "</div>"
        assert ("Costs 1" in _texts(_parse(_CLIPPED.format(height, grid)))) is shows, (rows, item)


def test_a_box_wider_than_its_cell_takes_no_more_lines_in_it() -> None:
    table = '<table style="table-layout:fixed;width:200px"><tr><td>{}</td></tr></table>'
    long = f"{_LONG} {_LONG}"
    for wide in ("width:800px", "min-width:800px", "float:left;width:800px"):
        body = table.format(f'<div style="{wide}">{long}</div>')
        assert "Costs 1" in _texts(_parse(_CLIPPED.format(100, body))), wide
    assert "Costs 1" not in _texts(_parse(_CLIPPED.format(100, table.format(long))))


def test_a_formatting_element_that_ends_early_takes_its_box_along() -> None:
    for style, body, height, shows in (
        ("float:right;width:50px", "<div>A<br>B<br>C</b></div>", 60, True),
        ("float:left;width:50px", "<div>A<br>B<br>C</b>D</div>", 60, True),
        ("position:absolute", "<div>A<br>B<br>C</b></div>", 60, True),
        ("float:left;width:50px", "<div><div>A<br>B<br>C</b></div></div>", 60, True),
        ("display:inline-block", "<div>A<br>B<br>C</b></div>", 60, False),
        ("display:inline-block", "<div>A<br>B<br>C</b></div>", 130, True),
        ("display:block", "<div>A<br>B<br>C</b>D</div>", 100, False),
        ("", "<div>A<br>B<br>C</b></div>", 60, False),
    ):
        texts = _texts(_parse(_CLIPPED.format(height, f'<b style="{style}">{body}')))
        assert ("Costs 1" in texts) is shows, (style, body, height)


def test_a_column_tells_how_wide_its_cells_are() -> None:
    one, two = f"<td>{_LONG}</td>", f"<td>x</td><td>{_LONG}</td>"
    for columns, row, height, shows in (
        ('<col width="50">', one, 90, False),
        ('<col width="50">', one, 230, True),
        ('<col style="width:50px">', one, 90, False),
        ('<colgroup width="50">', one, 90, False),
        ('<colgroup width="50"><col>', one, 90, False),
        ('<colgroup width="50"><col width="390">', one, 90, True),
        ('<colgroup><col width="50">', one, 90, False),
        ('<col width="20%">', one, 90, False),
        ('<col><col width="50">', two, 90, False),
        ('<col width="50"><col width="330">', two, 110, True),
        ('<col span="2" width="50">', two, 90, False),
        ('<col width="50" span="2">', f"<td colspan=2>{_LONG}</td>", 90, False),
        ('<col width="0">', one, 90, False),
        # It takes what the others leave.
        ('<col width="350">', two, 90, False),
        # A cell of an earlier row, or one that does not show, moves it.
        ('<col><col width="50">', f"<td rowspan=2>x</td><td>y</td><tr>{one}", 100, False),
        ('<col width="50"><col width="390">', f"<td hidden>x</td>{one}", 90, False),
        # It is over at the end of its group.
        (
            '<col width="50"><col width="330">',
            f"<td rowspan=3>x</td></tbody><tbody><tr>{one}",
            90,
            False,
        ),
        (
            '<col width="330"><col width="50">',
            f"<td rowspan=0>x</td><td>y</td></tbody><tbody><tr>{one}",
            130,
            True,
        ),
        # A slash at the end of a tag does nothing.
        ('<col width="10"><col width="50"><col width="300">', f"<td/>{one}", 100, False),
        ('<col width="50"><col width="330">', f"<td/>{one}", 110, True),
        ('<colgroup width="50"/><colgroup width="330"/>', two, 110, True),
        ('<col width="330"><col width="50">', f"<td rowspan=2>x</td><tr/>{one}", 110, False),
        # The columns become narrower if there is no room for them.
        ('<col width="300">' * 6, one + "<td>x</td>" * 5, 100, False),
        ('<col width="100">' * 4, one + "<td>x</td>" * 3, 230, True),
        # The cell goes on over a column that tells nothing.
        ('<col width="50">', f"<td>x</td><td>y</td><tr><td colspan=2>{_LONG}</td>", 110, True),
        ('<col width="50">', f"<td colspan=2>{_LONG}</td>", 110, False),
        # These tell nothing.
        ("<col>", one, 90, True),
        ('<col width="50" style="width:auto">', one, 90, True),
        ('<col width="2*">', one, 90, True),
        ('<col width="50">', f'<td width="390">{_LONG}</td>', 90, True),
    ):
        table = f"<table>{columns}<tr>{row}</table>"
        texts = _texts(_parse(_CLIPPED.format(height, table)))
        assert ("Costs 1" in texts) is shows, (columns, row, height)


def test_a_share_of_a_height_that_is_only_limited_counts_for_nothing() -> None:
    for share in ("min-height:100%", "height:100%"):
        for limit, shows in (("max-height:200px", True), ("height:200px", False)):
            body = f'<div style="{limit}"><div style="{share}">A</div></div>'
            page = f"<!DOCTYPE html><html><body>{_CLIPPED.format(120, body)}</body></html>"
            assert ("Costs 1" in _texts(parse_filing(page.encode()))) is shows, (share, limit)


def test_a_share_of_an_item_that_may_be_stretched_counts() -> None:
    line = 'Costs<span style="vertical-align:14px">1</span>'
    for display in ("flex", "grid"):
        page = (
            "<!DOCTYPE html><html><body>"
            f'<div style="display:{display};height:120px;overflow:hidden">'
            f'<div style="max-height:120px"><div style="height:100%">A</div><div>{line}</div></div>'
            "</div><div>Up</div></body></html>"
        )
        assert "Costs 1" not in _texts(parse_filing(page.encode())), display


def test_a_line_moves_as_the_element_that_draws_it_tells() -> None:
    moved = "text-underline-offset:-14px"
    for html, shows in (
        (f'<div style="{moved}">Costs</div>', True),
        (f'<div style="{moved}"><u>Costs</u></div>', False),
        (f'<div style="{moved}"><a href="x">Costs</a></div>', False),
        (f'<div style="{moved}"><b><u>Costs</u></b></div>', False),
        (f'<div style="{moved}"><u style="text-underline-offset:unset">Costs</u></div>', False),
        (f'<div style="{moved}"><u style="text-underline-offset:initial">Costs</u></div>', True),
        (f'<div style="{moved}"><u style="text-decoration:none">Costs</u></div>', True),
        (f'<div style="{moved}"><a>Costs</a></div>', True),
        (f'<div><u>A</u> <span style="{moved}">Costs</span></div>', True),
    ):
        assert any("Costs" in text for text in _texts(_parse(html))) is shows, html


def test_an_item_of_a_grid_may_be_cut_off_at_a_share_of_its_row() -> None:
    rows = "display:grid;grid-template-rows"
    for box, style, shows in (
        (f"{rows}:100px", "height:50%;overflow:hidden", True),
        ("display:grid", "height:50%;overflow-x:clip", True),
        ("display:grid", "height:50%;overflow-x:hidden", False),
        ("display:flex", '"><div style="height:50%;overflow:hidden', False),
        ("display:grid", '"><div style="max-height:50%;overflow:hidden', False),
        ("display:flex", 'height:100px"><div style="height:50%;overflow:hidden', True),
    ):
        body = f'<div style="{box}"><div style="{style}"><div>One.</div>Two.</div></div>'
        assert ("Two." in _texts(_parse(body))) is shows, (box, style)
    line = '<div>One.</div><div>Costs<span style="vertical-align:14px">1</span></div>'
    for height, shows in (("40px", False), ("200px", True)):
        body = f'<div style="{rows}:{height}"><div style="height:50%;overflow:hidden">{line}'
        assert ("Costs 1" in _texts(_parse(body + "</div></div>"))) is shows, height
    # The box around the grid may cut off a row below another.
    for height, shows in ((120, False), (190, True)):
        body = (
            f'<div style="{rows}:100px 100px"><div>F</div><div style="height:80%;overflow:hidden">'
        )
        page = f'<div style="height:{height}px;overflow:hidden">{body}{line}</div></div></div>'
        assert ("Costs 1" in _texts(_parse(page))) is shows, height
    # Also one in a row that is as high as what it holds.
    item = f'<div style="height:50%;overflow-x:clip">{line}</div>'
    page = f'<div style="height:60px;overflow:hidden"><div style="{rows}:100px"><div>F</div>{item}'
    assert "Costs 1" not in _texts(_parse(page + "</div></div>"))
    for style, shows in (
        ("height:50%;overflow:hidden", False),
        ("max-height:50%;overflow:hidden", False),
        ("height:50%", True),
        ("height:100%;overflow:hidden", True),
    ):
        body = f'<div style="display:grid"><div style="{style}"><div>One.</div>Two.</div></div>'
        for doctype in ("", "<!DOCTYPE html>"):
            page = f"{doctype}<html><body>{body}</body></html>"
            assert ("Two." in _texts(parse_filing(page.encode()))) is shows, (style, doctype)


def test_a_share_of_no_known_height_leaves_the_others() -> None:
    for body, shows in (
        # The box is as high as it is told, or a picture as its shape tells.
        ('<div style="height:90px;max-height:50%">A</div>', False),
        ('<div style="height:20px;max-height:50%">A<br>B<br>C</div>', True),
        ('<img src="x" style="width:16px;height:50%;aspect-ratio:1">', True),
        ('<img src="x" style="width:90px;height:50%;aspect-ratio:1">', False),
    ):
        page = f"<!DOCTYPE html><html><body>{_CLIPPED.format(80, f'<div>{body}</div>')}"
        assert ("Costs 1" in _texts(parse_filing(page.encode()))) is shows, body


def test_a_table_of_fixed_layout_grows_with_its_columns() -> None:
    row = f"<tr><td>{_LONG}</td><td>x</td></tr>"
    for style, columns, height, shows in (
        ("table-layout:fixed;width:200px", '<col width="300">' * 2, 100, True),
        ("table-layout:fixed;width:400px", '<col width="300">' * 2, 100, True),
        ("table-layout:fixed;width:calc(50% + 1px)", '<col width="300">' * 2, 100, True),
        # Others make their columns narrower.
        ("width:200px", '<col width="300">' * 2, 100, False),
        ("table-layout:fixed;table-layout:auto;width:200px", '<col width="300">' * 2, 100, False),
        ("table-layout:fixed;width:200px", '<col width="100">' * 2, 100, False),
    ):
        page = _CLIPPED.format(height, f'<table style="{style}">{columns}{row}</table>')
        assert ("Costs 1" in _texts(_parse(page))) is shows, (style, columns)
    # Without a width of its own, it does not.
    row = f"<tr><td>{'WWWW MMMM ' * 7}</td><td>x</td></tr>"
    for width in ("initial", "unset", "revert", "calc(1)", "calc(var(--x))"):
        table = f'<table style="table-layout:fixed;width:{width}">{"<col width=300>" * 2}{row}'
        assert "Costs 1" not in _texts(_parse(_CLIPPED.format(100, table + "</table>"))), width


def test_a_cell_over_more_columns_keeps_what_they_are_told() -> None:
    cells = f"<tr>{'<td>x</td>' * 4}</tr><tr><td colspan=3>{_LONG}</td><td>x</td></tr>"
    columns = '<col width="300"><col width="300"><col><col width="300">'
    page = _CLIPPED.format(130, f"<table>{columns}{cells}</table>")
    assert "Costs 1" in _texts(_parse(page))


def test_lists_and_quotes_leave_room_beside_their_text() -> None:
    for tag, times, height, shows in (
        ("blockquote", 3, 110, False),
        ("figure", 3, 110, False),
        ('blockquote style="margin-left:0;margin-right:0"', 3, 110, True),
        ("ol", 4, 80, False),
        ("dl><dd", 4, 80, False),
        ("fieldset", 1, 60, False),
    ):
        body = f"<{tag}>" * times + _LONG
        body += "".join(f"</{name.split()[0]}>" for name in reversed(tag.split("><"))) * times
        texts = _texts(_parse(_CLIPPED.format(height, body)))
        assert ("Costs 1" in texts) is shows, (tag, times, height)


def test_a_line_without_text_takes_up_room() -> None:
    nested = "<ul style='margin:0'><li><ul style='margin:0'><li>A</ul></ul>"
    picture = '<div><img src="x" width="1" height="1"></div>'
    for body, height, quirks, standards in (
        (nested, 60, False, True),
        (nested, 90, True, True),
        (picture * 2, 60, True, False),
        (picture * 2, 100, True, True),
    ):
        page = _CLIPPED.format(height, body)
        assert ("Costs 1" in _texts(_parse(page))) is quirks, (body, height)
        html = f"<!DOCTYPE html><html><body>{page}</body></html>".encode()
        assert ("Costs 1" in _texts(parse_filing(html))) is standards, (body, height)


def test_only_a_cell_in_a_row_spans_rows() -> None:
    page = (
        '<div style="width:400px;height:120px;overflow:hidden"><table><tbody{}><tr{}>'
        "<td rowspan=3{}>A<br>B<br>C<br>D</td><td>x</td><tr><td>y</td><tr><td>z</td></table>"
        '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
    )
    assert "Costs 1" in _texts(_parse(page.format("", "", "")))
    for style in ("display:table-cell", "position:relative"):
        assert "Costs 1" in _texts(_parse(page.format("", "", f' style="{style}"')))
    changed = [f"display:{way}" for way in ("block", "inline-block", "flex", "contents", "inherit")]
    for style in (*changed, "float:left"):
        assert "Costs 1" not in _texts(_parse(page.format("", "", f' style="{style}"'))), style
    for way in ("block", "flex", "grid"):
        style = f' style="display:{way}"'
        assert "Costs 1" not in _texts(_parse(page.format("", style, ""))), style
    assert "Costs 1" not in _texts(_parse(page.format(' style="display:grid"', "", "")))


def test_a_text_field_without_a_box_does_not_show() -> None:
    field = '<div>Up</div><textarea style="display:{}">Draft revenue 125%</textarea>'
    for display, texts in (
        ("contents", ["Up"]),
        ("block;display:contents", ["Up"]),
        ("contents;display:block", ["Up", "Draft revenue 125%"]),
        ("block", ["Up", "Draft revenue 125%"]),
    ):
        assert _texts(_parse(field.format(display))) == texts, display


def test_a_cell_that_spans_rows_ends_with_the_last_of_them() -> None:
    page = (
        '<div style="height:{}px;overflow:hidden"><table>{}</table>'
        '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
    )
    high = "<td rowspan={}>A<br>B<br>C<br>D</td><td>x</td>"
    more = "<tr><td>y</td><tr><td>z</td>"
    for span, rows, height, shows in (
        ("3", more, 120, True),
        ("0", more, 120, True),
        ("99999999999", more, 120, True),
        ("3", more, 80, False),
        # The rows after it stand below it.
        ("2", more, 120, False),
        ("2", more, 145, True),
        # It is not a number.
        ("x", more, 145, False),
        ("-3", more, 145, False),
        ("1", more, 145, False),
        # It ends with its table or its group.
        ("3", "", 80, False),
        ("3", "", 120, True),
        ("3", f"</tbody><tbody>{more}", 145, False),
        ("2", f"<tbody>{more}", 145, False),
        # One that does not show is no row.
        ("2", f"<tr hidden><td>h</td>{more}", 120, False),
        ("3", f"<tr hidden><td>h</td>{more}", 120, True),
    ):
        table = f"<tbody><tr>{high.format(span)}{rows}"
        texts = _texts(_parse(page.format(height, table)))
        assert ("Costs 1" in texts) is shows, (span, rows, height)
    # Such cells share the width of the table too.
    long = f"<tr>{f'<td rowspan=3>{_LONG}</td>' * 4}<td>x</td>{more}"
    assert "Costs 1" not in _texts(
        _parse(page.format(120, long).replace("<div", '<div style="width:400px"><div', 1))
    )
    assert "Costs 1" in _texts(
        _parse(page.format(230, long).replace("<div", '<div style="width:400px"><div', 1))
    )
    # A table in it has rows of its own.
    inner = f"<table><tr>{high.format(2)}<tr><td>y</td></table>"
    table = f"<tr><td rowspan=2>{inner}</td><td>x</td><tr><td>z</td>"
    assert "Costs 1" in _texts(_parse(page.format(120, table)))
    assert "Costs 1" not in _texts(_parse(page.format(80, table)))


def test_side_by_side_boxes_share_their_width() -> None:
    page = (
        '<div style="width:400px;height:{}px;overflow:hidden">{}'
        '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
    )

    def row(*texts: str, cell: str = "td") -> str:
        return "<table><tr>" + "".join(f"<{cell}>{text}</td>" for text in texts) + "</table>"

    cut = f'<div style="height:20px;overflow:hidden">{_LONG}</div>'
    apart = f'<div style="position:absolute">{_LONG}</div>'
    for body, height, shows in (
        (row(*[_LONG] * 4), 90, False),
        (row(*[_LONG] * 4), 130, False),
        (row(*[_LONG] * 4), 230, True),
        (row(*[f"<b>{_LONG}</b>"] * 4), 130, False),
        (row(*[_LONG] * 4, cell='td style="font-size:32px"'), 230, False),
        (row(row(_LONG, _LONG), row(_LONG, _LONG)), 130, False),
        # These take up less.
        (row(*["1,234"] * 9), 60, True),
        (row(*["Consolidated"] * 9), 60, True),
        (row("Net sales", *["1,234"] * 4), 60, True),
        (row(*[cut] * 4), 90, True),
        (row(*[apart] * 4, "A"), 90, True),
        (row(*[f"<div hidden>{_LONG}</div>"] * 4, "A"), 90, True),
        *(
            (f'<div style="{box}">' + f'<div style="{item}">{_LONG}</div>' * 4 + "</div>", *found)
            for box, item, *found in (
                ("display:flex", "", 90, False),
                ("display:flex", "", 230, True),
                ("display:flex", "flex:1", 130, False),
                ("display:flex", "flex:none", 90, True),
                ("display:flex", "flex:0 0 390px", 90, True),
                ("display:inline-flex", "", 130, False),
                ("display:grid;grid-template-columns:repeat(4,1fr)", "", 130, False),
                ("display:grid;grid-template-columns:repeat(4,1fr)", "", 230, True),
                ("display:grid;grid-template-columns:repeat(4,800px)", "", 90, True),
                ("display:inline-flex", "width:800px", 90, True),
            )
        ),
    ):
        assert ("Costs 1" in _texts(_parse(page.format(height, body)))) is shows, (height, body)


@pytest.mark.parametrize("spaces", ["pre", "pre-line", "pre-wrap", "break-spaces"])
def test_preserved_breaks_consume_vertical_space(spaces: str) -> None:
    page = (
        '<div style="height:50px;overflow:hidden;white-space:{}">Revenue grew.{}Costs were '
        '<span style="vertical-align:26px">10</span></div><div>Up</div>'
    )
    for newline in ("\n", "\r\n", "<b></b>\n<b></b>"):
        assert _texts(_parse(page.format(spaces, newline))) == ["Up"]
    assert _texts(_parse(page.format("normal", "\n"))) == ["Revenue grew. Costs were 10", "Up"]


def test_horizontal_rule_ends_the_line_and_takes_space_inside_a_clip() -> None:
    page = (
        '<div style="height:50px;overflow:hidden">Revenue grew.{}Costs were '
        '<span style="vertical-align:26px">10</span></div><div>Up</div>'
    )
    assert "Costs were 10" not in _texts(_parse(page.format("<hr>")))
    box = (
        '<div style="height:60px;overflow:hidden">{}'
        '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
    )
    assert "Costs 1" not in _texts(_parse(box.format("<hr>" * 3)))
    for rule in (
        "<hr>",
        "<hr hidden>" * 3,
        '<hr style="display:none">' * 3,
        '<hr style="border:0;margin:0">' * 3,
    ):
        assert _texts(_parse(box.format(rule))) == ["Costs 1", "Up"]


@pytest.mark.parametrize(
    "layout",
    ["flex", "grid;grid-template-columns:1fr 1fr 1fr", "grid;grid-template-columns:repeat(3,1fr)"],
)
def test_parallel_columns_consume_one_row_per_group(layout: str) -> None:
    page = (
        f'<div style="height:792pt;overflow:hidden"><div style="display:{layout}">{{}}</div>'
        '<div>Costs fell.<span style="vertical-align:-2px">2</span></div><div>Later.</div></div>'
    )
    column = "<div>" + "<div>Sales</div>" * 20 + "</div>"
    assert _texts(_parse(page.format(column * 3)))[-2:] == ["Costs fell. 2", "Later."]
    assert "Later." not in _texts(
        _parse(page.format(column.replace("Sales", "A<br>B<br>C") + column * 2))
    )
    if layout.startswith("grid"):
        assert "Later." not in _texts(_parse(page.format(column * 7)))
    else:
        vertical = page.replace("display:flex", "display:flex;flex-direction:column")
        assert "Later." not in _texts(_parse(vertical.format(column * 3)))


@pytest.mark.parametrize("columns", ["columns:3", "column-count: 3;", "-webkit-columns:3"])
def test_balanced_columns_share_the_height_of_plain_lines(columns: str) -> None:
    page = (
        '<div style="height:200px;overflow:hidden"><div style="{}">{}</div>'
        '<div>Costs<span style="vertical-align:14px">1</span></div></div>'
    )
    row = "<div>Sale.</div>"
    assert "Costs 1" in _texts(_parse(page.format(columns, row * 24)))
    assert "Costs 1" not in _texts(_parse(page.format(columns, row * 30)))
    assert "Costs 1" not in _texts(_parse(page.format(columns + ";column-count:1", row * 24)))
    # Neither a tall unbreakable box nor column-spanning rows can be balanced this way.
    for content in (
        '<div style="height:240px"></div>',
        '<div style="column-span:all">Sale.</div>' * 24,
        '<div><div style="column-span:all">Sale.</div></div>' * 24,
        f"<div>{_LONG}</div>" * 24,
    ):
        assert "Costs 1" not in _texts(_parse(page.format(columns, content)))


@pytest.mark.parametrize(
    ("css", "visible"),
    [
        ("display:inline-block", True),
        ("display:inline-flex", True),
        ("display:inline-grid", True),
        ("display:inline-table", True),
        ("display:inline-block;width:40px;height:20px", True),
        ("display:inline-block;width:75%", False),
        ("display:inline-block;height:40px", False),
        ("float:left;width:20%", True),
        ("float:left;width:80%", False),
        ("position:absolute;top:0;height:100px", True),
        ("position:fixed;top:0", True),
        ("position:sticky;top:0", False),
    ],
)
def test_boxes_beside_a_line_do_not_stack_unless_they_wrap(css: str, visible: bool) -> None:
    boxes = f'<div style="{css}">X</div>' * 3
    page = (
        '<div style="width:400px;height:60px;overflow:hidden">'
        f'<div style="display:flow-root">{boxes}</div>'
        '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
    )
    texts = _texts(_parse(page))
    assert ("Costs 1" in texts) is visible
    assert texts[-1] == "Up"


def test_parallel_columns_keep_track_heights_and_cleared_floats() -> None:
    page = (
        '<div style="width:400px;height:80px;overflow:hidden"><div style="{}">{}</div>'
        '<div>Costs fell.<span style="vertical-align:26px">1</span></div></div><div>Up</div>'
    )
    grid = "display:grid;grid-template-columns:repeat(3,1fr);"
    for css, items in (
        (grid + "grid-template-rows:60px", "<div>A</div>" * 3),
        (grid + "row-gap:25px", "<div>A</div>" * 4),
        ("display:flow-root", '<div style="float:left;width:20%;clear:both">A</div>' * 3),
    ):
        assert "Costs fell. 1" not in _texts(_parse(page.format(css, items)))


@pytest.mark.parametrize(
    ("css", "gap", "visible"),
    [
        ("", "", True),
        ("", " ", False),
        ("padding:0 10px", "", False),
        ("margin:0 10px", "", False),
        ("border:2px solid", "", False),
        ("padding:0 10px;box-sizing:border-box", "", True),
        ("width:40%;margin:0 5%", "", True),
        ("width:40%;margin:0 9%", "", False),
        ("width:45%;font-size:30px;padding:0 1em", "", False),
    ],
)
def test_inline_level_wrap_counts_gaps_and_outer_width(css: str, gap: str, visible: bool) -> None:
    item = f'<div style="display:inline-block;height:40px;width:50%;{css}">X</div>'
    page = (
        f'<div style="width:400px;height:76px;overflow:hidden">{item}{gap}{item}'
        '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
    )
    assert ("Costs 1" in _texts(_parse(page))) is visible


@pytest.mark.parametrize("tag", ["img", 'input type="ImAge"', "embed"])
def test_image_in_clip_can_lower_text_on_either_side_of_it(tag: str) -> None:
    page = '<div style="width:400px;height:20px;overflow:hidden">{}</div><div>Up</div>'
    tall = f'<{tag} src="x" height="99">'
    for parts in (tall + "Draft figure.", "Draft figure." + tall):
        assert _texts(_parse(page.format(parts))) == ["Up"]
    for attrs in (
        "hidden",
        'style="display:none"',
        'style="vertical-align:top"',
        'style="max-height:9px"',
        'style="float:left;width:20px"',
    ):
        assert "Draft figure." in _texts(
            _parse(page.format(f'<{tag} {attrs} width="20" height="99">Draft figure.'))
        )
    if tag != "embed":  # An absolutely placed embed may cover the text.
        free = f'<{tag} style="position:absolute;top:0" height="99">Draft figure.'
        assert "Draft figure." in _texts(_parse(page.format(free)))
    assert _texts(_parse(page.format(f"<div>Sales</div>{tall}"))) == ["Sales", "Up"]
    block = f'<{tag} style="display:block" height="99">'
    assert _texts(_parse(page.format(block + "Draft."))) == ["Up"]
    assert _texts(_parse(page.format(f"<div>Sales</div>{block}<div>Draft.</div>"))) == [
        "Sales",
        "Up",
    ]
    assert _texts(_parse(page.format(f'Draft.<{tag} style="display:block" height="99">'))) == [
        "Draft.",
        "Up",
    ]
    assert "Draft." in _texts(
        _parse(page.format(f'<{tag} style="height:invalid" height="9">Draft.'))
    )
    assert "Draft figure." in _texts(
        _parse(page.format(f'<{tag} width="20" height="9">Draft figure.'))
    )


@pytest.mark.parametrize("tag", ["img", 'input type="image"', "embed"])
def test_image_height_inside_a_clip_uses_height_properties_only(tag: str) -> None:
    page = (
        f'<div style="height:300px;overflow:hidden"><{tag} src="x" {{}}>'
        '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
    )
    for size in ('height="280"', "", 'height="50" style="block-size:280px"'):
        assert "Costs 1" not in _texts(_parse(page.format(size))), size
    for style in ("line-height:1", "font-size:small", "color:rgb(0,0,0)", "min-height:60px"):
        assert _texts(_parse(page.format(f'height="50" style="{style}"'))) == [
            "Costs 1",
            "Up",
        ], style


@pytest.mark.parametrize(
    ("height", "items", "visible"),
    [
        (
            60,
            '<div style="display:inline-block"><div>Revenue from contracts grew in 2025</div></div>'
            * 3,
            False,
        ),
        (60, '<div style="display:inline-block"><div>X</div></div>' * 3, True),
        (120, '<img src="x" width="300" height="50">' * 3, False),
        (120, '<img src="x" style="width:300px" height="50">' * 3, False),
        (120, '<img src="x" width="100" height="50">' * 3, True),
        (120, '<img src="x" style="display:block" height="50">' * 3, False),
        (500, '<img src="x" style="position:absolute;top:0;left:0" height="490">', True),
        (
            120,
            '<div style="display:flex;flex-direction:column;gap:40px">'
            "<div>A</div><div>B</div><div>C</div></div>",
            False,
        ),
        (
            120,
            '<div style="display:flex;flex-direction:column;gap:40px">'
            "<div>A</div><div>B</div></div>",
            True,
        ),
        # Text that wraps makes its box as wide as it can be.
        *(
            (
                75,
                f'<div style="display:inline-block">{text}</div>'
                '<div style="display:inline-block">Up.</div>',
                False,
            )
            for text in (_LONG, f"<div>{_LONG}</div>")
        ),
        (70, '<hr size="60">', False),
        (70, '<hr size="60" style="height:5px">', True),
    ],
)
def test_measured_items_inside_a_clip(height: int, items: str, visible: bool) -> None:
    page = (
        f'<div style="width:400px;height:{height}px;overflow:hidden">{items}'
        '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
    )
    texts = _texts(_parse(page))
    assert ("Costs 1" in texts) is visible
    assert texts[-1] == "Up"


@pytest.mark.parametrize(
    ("attrs", "visible"),
    [
        ("", False),
        ('style="display:block"', False),
        ('style="display:none"', True),
        ('style="position:absolute"', True),
        ("hidden", True),
    ],
)
def test_image_between_margins_keeps_them_apart_only_in_flow(attrs: str, visible: bool) -> None:
    page = (
        '<div style="width:400px;height:120px;overflow:hidden">'
        '<div style="margin-bottom:40px">A</div>'
        f'<img src="x" width="20" height="20" {attrs}>'
        '<div style="margin-top:40px">Costs<span style="vertical-align:14px">1</span></div>'
        "</div><div>Up</div>"
    )
    assert ("Costs 1" in _texts(_parse(page))) is visible


@pytest.mark.parametrize(
    ("item", "count", "gap", "visible"),
    [
        ('<img src="x" width="100" height="50">', 3, 0, False),
        ('<img src="x" width="100" height="50" style="color:blue">', 3, 0, False),
        ('<img src="x" width="100" height="30">', 2, 15, True),
        ('<img src="x" width="100" height="30">', 2, 45, False),
        ('<img src="x" width="100" height="30" style="display:block">', 2, 15, True),
        ("<span>A</span>", 6, 0, False),
        ('<span style="height:50px">A</span>', 3, 0, False),
    ],
)
def test_flex_image_items_and_spans_take_one_place_each(
    item: str, count: int, gap: int, visible: bool
) -> None:
    page = (
        '<div style="width:400px;height:120px;overflow:hidden">'
        f'<div style="display:flex;flex-direction:{{}};row-gap:{gap}px">{item * count}</div>'
        '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
    )
    assert ("Costs 1" in _texts(_parse(page.format("column")))) is visible
    assert "Costs 1" in _texts(_parse(page.format("row")))


@pytest.mark.parametrize(
    ("width", "css", "visible"),
    [
        (300, "max-width:100px", True),
        (300, "max-width:25%", True),
        (100, "min-width:300px", False),
        (100, "min-width:75%", False),
        (100, "max-width:100px;min-width:300px", False),
        (100, "width:300px;max-width:100px", True),
        (300, "max-width:calc(300px)", False),
        (300, "max-width:30rem", False),
        (100, "min-width:unset", True),
        (100, "min-width:revert", True),
        (100, "min-width:revert-layer", True),
        (100, "margin:0 60px", False),
        (100, "padding:0 60px", False),
        (100, "border-left:110px solid black", False),
        (100, "margin:0 10px", True),
        (100, "width:100px;box-sizing:border-box;padding:0 30px", True),
    ],
)
def test_image_width_limits_change_wrapping(width: int, css: str, visible: bool) -> None:
    item = f'<img src="x" width="{width}" height="50" style="{css}">'
    page = (
        f'<div style="width:400px;height:120px;overflow:hidden">{item * 3}'
        '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
    )
    assert ("Costs 1" in _texts(_parse(page))) is visible


@pytest.mark.parametrize("prop", ["gap", "grid-gap", "row-gap", "grid-row-gap"])
def test_unicode_gap_does_not_abort_filing_ingestion(prop: str) -> None:
    for spaces in ("&nbsp;", "&#x2003;", " &#x202f; "):
        body = f'<p style="{prop}:{spaces}">Revenue was $10 million.</p>'
        assert _texts(_parse(body)) == ["Revenue was $10 million."]


@pytest.mark.parametrize(
    ("layout", "items", "visible"),
    [
        ("flex;flex-wrap:wrap", '<img width="100" height="100">', False),
        ("flex;flex-wrap:wrap", '<img width="100" height="50">' * 3, True),
        ("flex;flex-wrap:wrap", '<img width="300" height="50">' * 3, False),
        (
            "flex;flex-wrap:wrap",
            '<div><img width="100" height="100" style="float:left"></div>',
            False,
        ),
        ("grid", '<img width="100" height="50">' * 3, False),
        ("grid", '<img height="100" style="grid-row:1">', False),
        ("grid", '<img height="50" style="margin:30px 0">', False),
        ("grid", '<img height="50" style="margin:10px 0">', True),
        ("flex;flex-wrap:wrap", '<img height="50" style="margin:30px 0">', False),
        ("grid", '<img style="position:absolute" height="100"><img height="100">', False),
        ("grid", '<img style="position:absolute" height="100"><img height="50">', True),
        (
            "grid;grid-template-columns:repeat(auto-fit,minmax(100px,1fr))",
            '<img width="100" height="100">',
            False,
        ),
        ("grid", '<span style="height:50px">A</span>' * 3, False),
        ("grid;grid-template-columns:repeat(3,1fr)", '<img width="100" height="50">' * 3, True),
        (
            "grid;grid-template-columns:repeat(3,1fr)",
            '<span style="height:50px">A</span>' * 3,
            True,
        ),
    ],
)
def test_wrapping_items_and_grid_pictures_occupy_their_rows(
    layout: str, items: str, visible: bool
) -> None:
    page = (
        f'<div style="width:400px;height:120px;overflow:hidden"><div style="display:{layout}">'
        f"{items}</div>"
        '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
    )
    texts = _texts(_parse(page))
    assert ("Costs 1" in texts) is visible
    assert texts[-1] == "Up"


@pytest.mark.parametrize("tag", ["img", 'input type="image"', "embed"])
def test_a_styled_float_is_counted_once(tag: str) -> None:
    page = (
        '<div style="width:400px;height:180px;overflow:hidden">{}'
        '<div style="clear:both">Costs<span style="vertical-align:14px">1</span></div></div>'
        "<div>Up</div>"
    )
    image = f'<{tag} src="x" style="float:left;width:250px;height:100px">'
    assert _texts(_parse(page.format(image))) == ["Costs 1", "Up"]
    assert _texts(_parse(page.format(image * 2))) == ["Up"]


def test_an_attribute_makes_a_box_float() -> None:
    page = (
        '<div style="width:400px;height:110px;overflow:hidden">{}'
        '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
    )
    for tag in ("img src=x", "input type=image src=x", "embed", "iframe", "object data=x", "table"):
        cell = "<tr><td style='height:90px'></table>" if tag == "table" else ""
        end = cell or ("" if tag[:3] in ("img", "inp", "emb") else f"</{tag.split()[0]}>")
        for align, shows in (
            ("left", True),
            ("RIGHT", True),
            ("top", False),
            ('left" style="float:none', False),
        ):
            box = f'<{tag} width="100" height="100" align="{align}">{end}'
            texts = _texts(_parse(page.format(box)))
            assert texts == (["Costs 1", "Up"] if shows else ["Up"]), (tag, align)
        # Text below it is not beside it.
        box = f'<{tag} width="100" height="100" align="left">{end}<br clear="all">'
        assert _texts(_parse(page.format(box))) == ["Up"], tag


def test_a_shown_block_ends_a_passage_whatever_it_is() -> None:
    for tag in ("video", "canvas", "iframe", "object"):
        for display in ("block", "block flow", "flow", "table", "list-item", "flex", "-webkit-box"):
            page = f'<div>Left <{tag} style="display:{display}"></{tag}> Right</div>'
            assert _texts(_parse(page)) == ["Left", "Right"], (tag, display)
        for display in ("inline", "inline flex", "none", "initial", "math", "bad"):
            page = f'<div>Left <{tag} style="display:{display}"></{tag}> Right</div>'
            assert _texts(_parse(page)) == ["Left Right"], (tag, display)


def test_a_gap_of_a_self_closed_item_counts_once() -> None:
    raised = 'Costs<span style="vertical-align:14px">1</span>'
    for box in ("grid", "flex;flex-direction:column"):
        for item in ("<div>A</div>", "<div/>A</div>"):
            page = (
                '<div style="height:{}px;overflow:hidden">'
                f'<div style="display:{box};row-gap:40%">{item * 4}</div><div>{raised}</div></div>'
                "<div>Up</div>"
            )
            assert _texts(_parse(page.format(90)))[-1:] == ["Up"], (box, item)
            assert "Costs 1" not in _texts(_parse(page.format(90))), (box, item)
            assert "Costs 1" in _texts(_parse(page.format(140))), (box, item)


def test_reopening_formatting_does_not_count_a_self_closed_box_twice() -> None:
    page = (
        '<div style="width:400px;height:{}px;overflow:hidden"><div><b>A</div>'
        '<span style="display:inline-block;width:300px;height:40px"/></span>'
        '<div>Costs<span style="vertical-align:14px">1</span></div></div>'
    )
    assert "Costs 1" in _texts(_parse(page.format(100)))
    assert "Costs 1" not in _texts(_parse(page.format(50)))


def test_rows_of_a_grid_that_may_be_higher_hold_back_what_comes_after_them() -> None:
    page = (
        '<div style="height:120px;overflow:hidden"><div style="display:grid;{}"></div>'
        '<div>Costs<span style="vertical-align:14px">1</span></div></div><p>Up</p>'
    )
    for rows, shows in (
        ("minmax(200px,auto)", False),
        ("minmax(200px,100px)", False),
        ("minmax(calc(100px + 100px),auto)", False),
        ("repeat(100,20px)", False),
        ("repeat(2000,1px 1px)", False),
        ("[top] 200px", False),
        ("200px;grid-auto-flow:column", False),
        ("minmax(0,50px)", True),
        ("minmax(20px,50px)", True),
        ("repeat(2,20px)", True),
        ("auto", True),
    ):
        texts = _texts(_parse(page.format(f"grid-template-rows:{rows}")))
        assert texts == (["Costs 1", "Up"] if shows else ["Up"]), rows
    # Without a box that clips, they hide nothing.
    free = page.replace("overflow:hidden", "")
    assert "Costs 1" in _texts(_parse(free.format("grid-template-rows:repeat(100,20px)")))


def test_an_item_that_does_not_shrink_keeps_its_width() -> None:
    page = (
        '<div style="width:150px;height:75px;overflow:hidden"><div style="display:flex">'
        '<div style="{}">{}</div></div><div>Costs<span style="vertical-align:14px">1</span></div>'
        "</div><div>Up</div>"
    )
    for css, shows in (
        ("flex:none", True),
        ("flex-shrink:0", True),
        ("flex:none;width:800px", True),
        ("flex:0 0 800px", True),
        ("flex-shrink:0!important;flex:0 1 auto", True),
        ("min-width:800px", True),
        ("", False),
        ("flex:0 1 800px", False),
        ("flex-shrink:0;flex:0 1 auto", False),
        ("flex-shrink:0;flex-shrink:calc(1)", False),
        ("flex:none;max-width:100px", False),
        ("flex:none;width:100px", False),
        ("flex:0 0 100px", False),
        ("flex:none;aspect-ratio:1", False),
        ("flex:none;contain:inline-size", False),
        ("flex:none;position:absolute;position:static;width:50%", False),
    ):
        assert ("Costs 1" in _texts(_parse(page.format(css, _LONG)))) is shows, css
    for inner, shows in (
        (f"<p style='margin:0'>{_LONG}</p>", True),
        (f"<b>{_LONG}</b>", True),
        (f"<p style='margin:0;width:100px'>{_LONG}</p>", False),
        (f"<div style='display:grid;grid-template-columns:50px'><p>{_LONG}</p></div>", False),
        (f"<table style='table-layout:fixed;width:90px'><tr><td>{_LONG}</table>", False),
        (f"<p style='margin:0;padding-right:50%'>{_LONG}</p>", False),
        (f"<p style='margin:0;writing-mode:vertical-rl'>{_LONG}</p>", False),
        (f"A<br>B<br>C<br>{_LONG}", False),
    ):
        text = _texts(_parse(page.format("flex:none", inner)))
        assert ("Costs 1" in text) is shows, inner


def test_a_style_keeps_few_sizes_to_start_from() -> None:
    # Such a style is looked at again in each paragraph that it goes on in.
    many = ";".join(f"flex-basis:calc({size}px)" for size in range(50_000))
    row = '<p style="display:flex">'
    page = f'{row}<b style="{many}">Up</p>' + f"{row}Up</p>" * 1_499
    started = time.perf_counter()
    assert _texts(_parse(page)) == ["Up"] * 1_500
    assert time.perf_counter() - started < 10
    # Not all of them count then, so that no text in such an item does.
    for sizes, shown in ((16, ["Up."]), (17, [])):
        css = ";".join(f"flex-basis:calc({size}px)" for size in range(sizes))
        page = f'<div style="display:flex"><div style="{css}">Up.</div></div><div>Seen.</div>'
        assert _texts(_parse(page)) == [*shown, "Seen."]
        # They mean nothing to other boxes.
        assert _texts(_parse(f'<div style="{css}">Up.</div>')) == ["Up."]
        assert _texts(_parse(f'<div style="{css};display:none">A</div><div>B</div>')) == ["B"]
    # One that is left out may move what comes after its box.
    for sizes, texts in ((15, ["A", "A", "Up"]), (17, [])):
        css = "flex-basis:100%;" + ";".join(f"flex:bad {size}px" for size in range(sizes))
        item = f'<div style="{css}"><div style="height:50px">A</div></div>'
        page = (
            '<div style="width:400px;height:110px;overflow:hidden">'
            '<div style="display:flex;flex-wrap:wrap">'
            f"{item * 2}</div>"
            '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
        )
        assert _texts(_parse(page + "<p>Seen.</p>")) == [*texts, "Seen."]
    same = "flex-basis:calc(5px);" * 40
    assert _texts(_parse(f'<div style="{same}">Up.</div>')) == ["Up."]


@pytest.mark.parametrize(
    ("height", "css", "visible"),
    [
        (100, "margin-top:16px", True),
        (120, "margin-top:80px", True),
        (110, "margin-top:80px", False),
        (100, "padding-top:16px", False),
    ],
)
def test_the_margin_of_a_cleared_box_lies_beside_the_float(
    height: int, css: str, visible: bool
) -> None:
    page = (
        f'<div style="width:400px;height:{height}px;overflow:hidden">'
        '<div style="float:left;width:50px;height:60px">A</div>'
        f'<div style="clear:both;{css}">Costs<span style="vertical-align:14px">1</span></div>'
        "</div><div>Up</div>"
    )
    assert ("Costs 1" in _texts(_parse(page))) is visible


def test_block_picture_clears_the_float_only_when_requested() -> None:
    page = (
        '<div style="width:400px;height:120px;overflow:hidden">'
        '<div style="float:left;width:50px;height:60px">A</div>'
        '<img src="x" height="50" style="display:block;clear:{}">'
        '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
    )
    assert _texts(_parse(page.format("both"))) == ["A", "Up"]
    assert _texts(_parse(page.format("none"))) == ["A", "Costs 1", "Up"]


@pytest.mark.parametrize(
    ("gap", "css", "visible"),
    [(" ", "", False), ("\n", "", False), ("", "", True), (" ", "white-space:nowrap", True)],
)
def test_gap_between_images_can_wrap_the_second(gap: str, css: str, visible: bool) -> None:
    image = '<img src="x" width="200" height="50">'
    page = (
        f'<div style="width:400px;height:110px;overflow:hidden;{css}">{image}{gap}{image}'
        '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
    )
    assert ("Costs 1" in _texts(_parse(page))) is visible


@pytest.mark.parametrize(
    ("layout", "item", "visible"),
    [
        ("column-gap:20px", "", False),
        ("gap:0 20px", "", False),
        ("gap:20px", "", False),
        ("gap:20px 0", "", True),
        ("gap:20px;column-gap:0", "", True),
        ("column-gap:20px!important;gap:0", "", False),
        ("", "margin:0 10px", False),
        ("", "padding:0 10px", False),
        ("", "border:1px solid", False),
        ("", "box-sizing:border-box;padding:0 10px", True),
        # Shares are of the box, and letters are as wide as its own.
        ("column-gap:5%", "width:45%", True),
        ("column-gap:12%", "width:45%", False),
        ("column-gap:1em;font-size:10px", "width:195px", True),
        ("column-gap:1em;font-size:30px", "width:190px", False),
        ("column-gap:1rem;font-size:30px", "width:190px", True),
        ("", "width:160px;padding:0 5%", True),
        ("", "width:170px;padding:0 5%", False),
        ("", "width:150px;font-size:30px;padding:0 1em", False),
        # An item starts from its basis, and is as wide as it asks for without one.
        ("", "flex:0 0 100%", False),
        ("", "flex-basis:250px", False),
        ("", "width:100px;flex:1 1 60%", False),
        ("", "width:300px;flex-basis:100px", True),
        ("column-gap:20px", "flex-basis:190px", True),
        ("", "width:300px;flex-basis:auto", False),
        ("", "width:300px;flex-basis:content", True),
        ("", "flex-basis:300px;flex-basis:50px", True),
        ("", "flex-basis:300px;flex-basis:-1px", False),
        ("", "flex-basis:300px;max-width:100px", True),
        ("", "flex-basis:100px;min-width:250px", False),
        ("", "flex-basis:calc(100% - 1px)", False),
    ],
)
def test_flex_outer_width_includes_gaps_and_item_edges(
    layout: str, item: str, visible: bool
) -> None:
    child = f'<div style="width:200px;height:50px;{item}">A</div>'
    page = (
        '<div style="width:400px;height:110px;overflow:hidden">'
        f'<div style="display:flex;flex-wrap:wrap;{layout}">{child * 2}</div>'
        '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
    )
    assert ("Costs 1" in _texts(_parse(page))) is visible


@pytest.mark.parametrize(
    ("tag", "height", "css", "visible"),
    [
        ("h1", 90, "", False),
        ("h1", 140, "", True),
        ("h1", 90, "font-size:16px", True),
        ("h1", 90, "font-size:inherit", True),
        ("h1", 90, "margin:0", True),
        ("h2", 85, "", False),
        ("p", 110, "font-size:30px;margin:0 0 2em", False),
        ("p", 110, "font-size:30px;margin:0;padding-top:2em", False),
        ("p", 80, "font-size:8px;margin:0;padding-top:3em", True),
        ("figure", 60, "", False),
        ("figure", 60, "margin-block:0", True),
        ("figure", 100, "", True),
        ("dir", 60, "", False),
        ("menu", 60, "", False),
        ("listing", 60, "", False),
        ("xmp", 60, "", False),
    ],
)
def test_default_block_metrics_yield_to_explicit_styles(
    tag: str, height: int, css: str, visible: bool
) -> None:
    page = (
        f'<div style="height:{height}px;overflow:hidden"><{tag} style="{css}">Results</{tag}>'
        '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
    )
    assert ("Costs 1" in _texts(_parse(page))) is visible


def test_visible_lines_before_a_raised_figure_can_exhaust_the_clip() -> None:
    page = (
        '<div style="height:50px;overflow:hidden">Revenue grew.{}Costs were '
        '<span style="vertical-align:26px">10</span></div><div>Up</div>'
    )
    for br in ("<br>", "<br><br>"):
        assert _texts(_parse(page.format(br))) == ["Up"]
    for br in (" ", "<br hidden>", '<br style="display:none">'):
        assert _texts(_parse(page.format(br))) == ["Revenue grew. Costs were 10", "Up"]
    box = (
        '<div style="height:80px;overflow:hidden">{}'
        '<div>Costs fell.<span style="vertical-align:26px">1</span></div></div><div>Up</div>'
    )
    for before in (
        "<div>A<br>B<br>C</div>",
        "<div>1</div>" * 3,
        '<div style="height:20px">A</div>' * 3,
        '<div style="width:5ch;font:16px monospace">One Two Three Four</div>',
        '<div style="width:15ch;font:16px monospace">' + " ".join(["<b>Sales</b>"] * 8) + "</div>",
        "<table><tr><td>A</td></tr><tr><td>B</td></tr><tr><td>C</td></tr></table>",
    ):
        assert "Costs fell. 1" not in _texts(_parse(box.format(before))), before
    for before in (
        "<div>One.</div>",
        "<div>A<br hidden>B<br hidden>C</div>",
        '<div style="width:5ch">Consol<b>idated</b></div>',
        '<div style="width:5ch;white-space:nowrap">One Two Three Four</div>',
    ):
        assert _texts(_parse(box.format(before)))[-2:] == ["Costs fell. 1", "Up"], before


def test_lowering_accumulates_and_moves_the_next_line() -> None:
    page = '<div style="height:40px;overflow:hidden">{}</div><div>Up</div>'
    nested = "Costs were " + '<span style="vertical-align:-13px">' * 3 + "10" + "</span>" * 3
    assert _texts(_parse(page.format(nested))) == ["Costs were", "Up"]
    assert _texts(_parse(page.format(nested.replace("-13px", "-3px")))) == ["Costs were 10", "Up"]
    late = '<div>Costs<span style="vertical-align:-19px">1</span></div><div>Late.</div>'
    assert _texts(_parse(page.format(late))) == ["Costs 1", "Up"]
    assert _texts(_parse(page.format(late.replace("-19px", "-99px")))) == ["Costs", "Up"]
    assert _texts(_parse(page.format(late.replace("-19px", "-2px")))) == ["Costs 1", "Late.", "Up"]


def test_page_width_limits_wrapping_before_a_raise() -> None:
    paragraph = "Sales rose. " * 92
    page = (
        f'<div style="height:792pt;overflow:hidden"><div>{paragraph}</div>'
        '<div>Costs fell.<span style="vertical-align:14px">1</span></div><div>Late.</div></div>'
    )
    assert _texts(_parse(page))[-2:] == ["Costs fell. 1", "Late."]


def test_a_growing_row_does_not_clip_at_the_minimum() -> None:
    page = (
        '<div style="display:grid;grid-template-rows:minmax(20px,{});overflow:hidden">'
        '<div style="line-height:100px">Text.</div></div>'
    )
    for maximum in ("auto", "1fr", "min-content", "max-content", "100px"):
        assert _texts(_parse(page.format(maximum))) == ["Text."], maximum
    assert _texts(_parse(page.format("30px"))) == []
    once = page.replace("minmax(20px,{})", "repeat(1,minmax(20px,{}))")
    assert _texts(_parse(once.format("auto"))) == ["Text."]
    assert _texts(_parse(once.format("30px"))) == []


def test_nested_raises_only_clip_when_the_line_cannot_grow() -> None:
    mark = '<span style="vertical-align:13px"><span style="vertical-align:13px">10</span></span>'
    box = '<div style="overflow:hidden;{}">Costs were ' + mark + "</div><div>Up</div>"
    for limit in ("height:20px", "max-height:20px", "block-size:20px"):
        assert _texts(_parse(box.format(limit))) == ["Up"], limit
    for limit in ("", "height:auto", "height:20px;height:auto", "max-height:20px;max-height:none"):
        assert _texts(_parse(box.format(limit))) == ["Costs were 10", "Up"], limit
    page = (
        '<div style="overflow:hidden"><div>Revenue grew.</div>'
        '<div style="{}">Costs fell.<span style="vertical-align:26px">1</span></div></div>'
    )
    assert _texts(_parse(page.format(""))) == ["Revenue grew.", "Costs fell. 1"]
    assert _texts(_parse(page.format("height:20px"))) == ["Revenue grew."]
    for height in ("80px", "792pt"):
        full = page.replace("overflow:hidden", f"height:{height};overflow:hidden")
        assert _texts(_parse(full.format(""))) == ["Revenue grew.", "Costs fell. 1"]
    short = page.replace("overflow:hidden", "height:20px;overflow:hidden")
    assert _texts(_parse(short.format(""))) == ["Revenue grew."]
    tail = short.format("").removesuffix("</div>") + "<div>Later.</div></div><div>Up</div>"
    assert _texts(_parse(tail)) == ["Revenue grew.", "Up"]
    prior = tail.replace("20px", "80px").replace("<div>Revenue grew.</div>", "<div>Up.</div>" * 3)
    assert _texts(_parse(prior)) == ["Up.", "Up.", "Up.", "Up"]


@pytest.mark.parametrize("layout", ["flex", "grid"])
def test_vertical_alignment_in_a_stretched_clipping_item(layout: str) -> None:
    page = (
        f'<div style="display:{layout};{{}}"><div style="overflow:hidden">'
        'Costs were <span style="vertical-align:99px">10</span></div></div><div>Up</div>'
    )
    assert _texts(_parse(page.format("height:20px"))) == ["Up"]
    assert _texts(_parse(page.format(""))) == ["Costs were 10", "Up"]
    assert _texts(_parse(page.format("height:20px;align-items:start"))) == ["Costs were 10", "Up"]


def test_vertical_alignment_in_a_grid_with_rows_of_their_own_height() -> None:
    line = 'Costs were <span style="vertical-align:99px">10</span>'
    grid = "display:grid;grid-template-rows:20px"
    for page in (
        f'<div style="{grid};overflow:hidden"><div>{line}</div></div>',
        f'<div style="{grid}"><div style="overflow:hidden">{line}</div></div>',
    ):
        assert _texts(_parse(page + "<div>Up</div>")) == ["Up"], page
    page = '<div style="display:grid;{};overflow:hidden"><div style="{}">Text.</div></div>'
    for rows in (
        *("grid-template-rows:20px", "grid-auto-rows:20px", "grid-template:20px/1fr"),
        "grid-template-rows:50px 20px",
    ):
        assert _texts(_parse(page.format(rows, "line-height:150px"))) == [], rows
        assert _texts(_parse(page.format(rows, "line-height:20px"))) == ["Text."], rows
    for rows in ("calc(20px)", "var(--h)", "repeat(2,15pt)"):  # It is not told how high they are.
        rows = f"grid-template-rows:{rows}"
        assert _texts(_parse(page.format(rows, "line-height:100px"))) == [], rows
        inner = f'<div style="display:grid;{rows}"><div style="overflow:hidden">{line}</div></div>'
        assert _texts(_parse(inner)) == [], rows
    # These rows grow with their lines.
    for rows in ("grid-template-columns:1fr 1fr", "grid-template-rows:auto", "grid-auto-rows:1fr"):
        assert _texts(_parse(page.format(rows, "line-height:100px"))) == ["Text."], rows


@pytest.mark.parametrize("display", ["inline-block", "inline-flex", "inline-grid"])
def test_raised_inline_box_itself_stands_in_the_surrounding_line(display: str) -> None:
    page = (
        '<div style="height:20px;overflow:hidden">Costs were <span style="vertical-align:13px">'
        f'<span style="display:{display};vertical-align:13px">10</span></span></div>'
    )
    assert _texts(_parse(page + "<div>Up</div>")) == ["Up"]
    swapped = page.replace(f"display:{display};", "").replace(
        "vertical-align:13px", f"display:{display};vertical-align:13px", 1
    )
    # A flex or grid item ignores its own vertical alignment.
    expected = ["Up"] if display == "inline-block" else ["Costs were 10", "Up"]
    assert _texts(_parse(swapped + "<div>Up</div>")) == expected


@pytest.mark.parametrize("size", ["1rem", "large", "calc(16px + 1px)", "medium"])
def test_a_line_uses_a_font_size_not_the_upper_bound_on_letter_width(size: str) -> None:
    page = (
        '<div style="height:792pt;overflow:hidden"><div>Costs fell.</div>'
        f'<div style="font-size:{size};line-height:1.5">Revenue grew.</div></div>'
    )
    assert _texts(_parse(page)) == ["Costs fell.", "Revenue grew."]
    short = f'<div style="font-size:{size};height:20px;overflow:hidden;line-height:6">Draft.</div>'
    assert _texts(_parse(short)) == []


def test_logical_clip_edges_and_invalid_overrides() -> None:
    page = '<div style="overflow:hidden;box-sizing:border-box;height:20px;{}">Draft.</div>'
    for css in (
        "padding-block:20px 0",
        "padding-block-start:20px",
        "width:20px;padding-inline-start:20px",
        "border-block:10px solid",
        "border-block-start:20px solid",
        "border-block-style:solid;border-block-width:10px",
        "padding-top:20px;padding-top:bogus",
        "padding-top:20px;padding:0 nonsense",
        "padding-top:20px;padding-top:-1px",
        "padding-top:20px;padding-top:auto",
        "border:10px solid;border-style:bad",
        "border:10px solid;border-width:wrong",
        "border:10px solid;border:10px nonsense",
        "border:10px solid;border:0 initial",
        "border:10px solid;border-style:unset none",
    ):
        assert _texts(_parse(page.format(css))) == [], css
    for css in (
        "padding-block:0 20px",
        "padding-top:20px;padding-block:0",
        "padding-block-start:20px;padding-top:0",
        "padding-top:20px;padding:initial",
        "padding-top:20px;padding-top:unset",
        "border:10px solid;border:unset",
        "border:10px solid;border-width:initial",
        "border-block:10px solid;border-block-style:none",
    ):
        assert _texts(_parse(page.format(css))) == ["Draft."], css


def test_clipped_border_box_counts_borders_and_leading_padding() -> None:
    page = '<div style="overflow:hidden;box-sizing:border-box;height:20px;{}">Draft.</div>'
    for css in (
        "padding-top:20px",
        "padding:20px 0 0",
        "padding-top:20px!important;padding-top:0",
        "width:20px;padding-left:20px",
        "border:10px solid",
        "border-style:solid;border-width:10px 0",
        "height:60px;line-height:100px;border:20px solid",
    ):
        assert _texts(_parse(page.format(css))) == [], css
    for css in (
        "padding-top:20px;box-sizing:content-box",
        "padding-top:20px;padding:0",
        "padding-top:20px;min-height:60px",
        "padding-bottom:20px",
        "padding:10px 0",
        "border:10px",
        "border:10px solid;border-style:none",
        "border:10px solid;height:auto",
    ):
        assert _texts(_parse(page.format(css))) == ["Draft."], css
    assert _texts(_parse(page.replace("hidden", "visible").format("padding-top:20px"))) == [
        "Draft."
    ]


def test_a_raise_matters_only_where_the_line_may_not_fit() -> None:
    page = '<div style="height:{};overflow:hidden">{}</div><div>Up</div>'
    lines = '<div>Rose.</div><div>Fell.<span style="vertical-align:{}px">1</span></div>'
    for shift in (14, 26, -5):
        shown = _texts(_parse(page.format("792pt", lines.format(shift))))
        assert shown == ["Rose.", "Fell. 1", "Up"], shift
    # What stands above the line shows all the same, but what follows it may not.
    after = lines.format(26) + "<div>Late.</div>"
    assert _texts(_parse(page.format("40px", after))) == ["Rose.", "Up"]
    lined = 'A.<br>B.<br>C.<br>D.<br>Fell.<span style="vertical-align:26px">1</span>'
    assert _texts(_parse(page.format("100px", lined))) == ["Up"]
    # The raise of a box in a line adds to those around it.
    for outer, inner in (("", "display:inline-block;"), ("display:inline-block;", "")):
        twice = (
            f'Costs were <span style="{outer}vertical-align:13px">'
            f'<span style="{inner}vertical-align:13px">10</span></span>'
        )
        assert _texts(_parse(page.format("20px", twice))) == ["Up"], outer


def test_padding_moves_the_edge_that_clips() -> None:
    page = '<div style="overflow:hidden;{}">Text.</div><div>Up</div>'
    border = "box-sizing:border-box;height:20px"
    for style in (
        *(
            f"{border};padding-top:20px",
            f"{border};padding:30px 0 0",
            f"{border};padding-top:calc(9px)",
        ),
        *(f"{border};border-top:20px solid red", f"-webkit-{border};padding-block:20px 0"),
        *(
            f"{border};padding-top:12px;border-top:6px solid",
            "box-sizing:border-box;width:40px;padding-left:40px",
        ),
        "box-sizing:border-box;max-height:20px;padding-top:20px",
        # Not every browser knows this name.
        f"{border};-moz-box-sizing:content-box;padding-top:20px",
        "-moz-box-sizing:border-box;height:20px;padding-top:20px",
    ):
        assert _texts(_parse(page.format(style))) == ["Up"], style
    for style in (
        *("height:20px;padding-top:20px", f"{border};padding-bottom:20px", f"{border};padding:2px"),
        *(
            f"{border};padding-top:20px;box-sizing:content-box",
            f"{border};padding-top:20px;padding:0",
        ),
        *(f"{border};padding-top:20px;min-height:60px", f"{border};padding-top:20px;height:auto"),
        # Its text shows in the padding below it.
        *("height:20px;padding-bottom:60px;line-height:60px", f"{border};padding:20px 0"),
    ):
        assert _texts(_parse(page.format(style))) == ["Text.", "Up"], style
    page = page.replace("overflow:hidden;", "")
    assert _texts(_parse(page.format(f"{border};padding-top:20px"))) == ["Text.", "Up"]


def test_a_tall_line_matters_only_where_text_stands_in_it() -> None:
    page = '<div style="{}"><div style="{}">Text.</div></div><div>Up</div>'
    clip, tall = "overflow:hidden", "line-height:60px"
    for around, own in (
        (f"height:20px;{clip};{tall}", "line-height:18px"),
        # An item may be higher than the box that lays it out.
        ("display:flex;height:20px", f"{clip};{tall};min-height:100px"),
        ("display:flex;height:20px;flex-wrap:wrap", f"{clip};{tall}"),
        ("display:flex;height:20px;flex-direction:column", f"{clip};{tall};flex:none"),
        ("display:grid;height:20px;grid-template-rows:100px", f"{clip};{tall}"),
        (f"height:792pt;{clip}", "font-size:1rem;line-height:1.5"),
        (f"height:792pt;{clip}", "font-size:large;line-height:1.5"),
        (f"height:792pt;{clip}", "font-size:calc(1em + 1px);line-height:1.5"),
        (f"height:100%;{clip}", "font-size:30px;line-height:1.5"),
    ):
        assert _texts(_parse(page.format(around, own))) == ["Text.", "Up"], (around, own)
    for around, own in (
        ("display:flex;height:20px", f"{clip};{tall}"),
        ("display:grid;height:20px", f"{clip};{tall}"),
        ("display:flex;height:20px;flex-direction:column", f"{clip};{tall}"),
        ("display:flex;height:99px;flex-direction:column", f"{clip};{tall};flex:0 0 20px"),
        ("height:20px", f"height:100%;{clip};{tall}"),
        ("height:40px", f"max-height:50%;{clip};{tall}"),
        (f"font-size:large;height:20px;{clip}", "font-size:2rem;line-height:2"),
        (f"height:20px;{clip}", "font:x-large/2 serif"),
    ):
        assert _texts(_parse(page.format(around, own))) == ["Up"], (around, own)
    column = "display:flex;height:{};flex-direction:column"
    for height, own in (
        # A browser ignores these.
        *(("20px", "flex-shrink:."), ("20px", "flex:x 0 auto"), ("20px", "flex:-1 0 auto")),
        *(("99px", "flex:0 0 20px;flex-basis:bad"), ("99px", "flex:0 0 20px;flex-basis:-9px")),
        *(("99px", "flex-basis:20px!important;flex-basis:90px"), ("99px", "flex:0 0 calc(20px)")),
    ):
        own = f"{clip};{tall};{own}"
        assert "Text." not in _texts(_parse(page.format(column.format(height), own))), own
    for own in ("flex-shrink:0", "flex-shrink:0.0", "flex:1 0 auto", "flex:.5 .0 content"):
        own = f"{clip};{tall};{own}"
        assert _texts(_parse(page.format(column.format("20px"), own))) == ["Text.", "Up"], own
    for own in ("height:calc(20px)", "max-height:calc(20px)"):
        assert "Text." not in _texts(_parse(page.format("", f"{own};{clip};{tall}"))), own
    # An empty line moves what follows it too, and so does an empty part of a line.
    for line in (
        *(f'<div style="{tall}">{gap}</div>Draft.' for gap in ("<br>", "&nbsp;", "<img>")),
        f'Draft.<b style="{tall}"></b>',
    ):
        assert _texts(_parse(f'<div style="height:20px;{clip}">{line}</div><p>Up</p>')) == ["Up"]


def test_tall_line_can_hide_text_in_a_short_clipping_box() -> None:
    page = '<div style="overflow:hidden;{}">Draft figure.</div>'
    for css in (
        "height:20px;line-height:100px",
        "max-height:20px;font:16px/100px serif",
        "block-size:20px;line-height:75pt",
        "height:20px;line-height:5",
        "height:20px;line-height:100px!important;line-height:20px",
    ):
        assert _texts(_parse(page.format(css))) == [], css
    for css in (
        "height:20px;line-height:20px",
        "height:20px;line-height:100px;line-height:20px",
        "height:auto;line-height:100px",
        "height:20px;min-height:120px;line-height:100px",
        "height:20px;line-height:100px;font:16px serif",
        "height:24px;font-size:8px;line-height:4",
        "height:24px;font-size:8px;line-height:400%",
    ):
        assert _texts(_parse(page.format(css))) == ["Draft figure."], css
    child = (
        '<div style="height:20px;overflow:hidden"><div style="line-height:100px">Draft</div></div>'
    )
    assert _texts(_parse(child + "<div>Up</div>")) == ["Up"]
    clip = "height:20px;overflow:hidden"
    for hidden in (
        f'<div style="line-height:100px"><div style="{clip}">Draft.</div></div>',
        f'<div style="line-height:100px"><div style="{clip};line-height:inherit">A.</div></div>',
        # It moves all that stands in the line, and what follows it in the box.
        f'<div style="{clip}">Draft. <b style="line-height:100px">2</b></div>',
        f'<div style="{clip}"><div style="line-height:100px">Draft.</div>Final.</div>',
    ):
        assert _texts(_parse(f"{hidden}<div>Up</div>")) == ["Up"], hidden
    # A number stands for a share of the font size of each element, and a share does not.
    page = '<div style="font-size:{};line-height:{}"><div style="{};font-size:{}">Text.</div></div>'
    for around, line, own, shows in (
        *(("4px", "5", "16px", False), ("40px", "1.2", "12px", True)),
        *(("4px", "500%", "16px", True), ("40px", "1.2em", "12px", False)),
    ):
        found = _texts(_parse(page.format(around, line, clip, own) + "<div>Up</div>"))
        assert found == (["Text.", "Up"] if shows else ["Up"]), (around, line)
    for shown in (
        f'<div style="line-height:100px"><div style="{clip};line-height:1">Shown.</div></div>',
        f'<div style="line-height:100px"><div style="{clip};font:16px serif">Shown.</div></div>',
        f'<div style="{clip}">Shown.<b style="display:none;line-height:99px">2</b></div>',
    ):
        assert _texts(_parse(shown)) == ["Shown."], shown
    # With a doctype, a browser ignores a height without a unit.
    page = '<div style="height:{};overflow:hidden;line-height:20px">Text.</div><p>Up</p>'
    for height, texts in (("20", ["Text.", "Up"]), ("0", ["Up"]), ("9px", ["Up"])):
        assert _texts(parse_filing(f"<!doctype html>{page.format(height)}".encode())) == texts


def test_early_formatting_end_rechecks_the_order_of_the_surviving_item() -> None:
    page = (
        '<div style="display:inline-flex"><b><div style="display:inline;order:{}">'
        "</b>10 net</div><i>20 tax</i></div>"
    )
    assert _texts(_parse(page.format(1))) == ["20 tax"]
    assert _texts(_parse(page.format(0))) == ["10 net\n20 tax"]
    placed = page.replace("inline-flex", "inline-grid").replace("order:{}", "grid-row:{}")
    assert _texts(_parse(placed.format(2))) == ["20 tax"]
    assert _texts(_parse(placed.format("auto"))) == ["10 net\n20 tax"]


def test_early_formatting_end_restores_flex_items_through_display_contents() -> None:
    page = (
        '<div style="{}"><b style="{}"><div style="display:contents"></b>'
        '<i style="order:1">10 net</i><i>20 tax</i></div></div>'
    )
    flex = "display:inline-flex"
    assert _texts(_parse(page.format(flex, ""))) == ["20 tax"]
    assert _texts(_parse(page.format("", flex))) == ["10 net 20 tax"]
    assert _texts(_parse(page.replace("order:1", "order:0").format(flex, ""))) == ["10 net 20 tax"]


def test_text_that_a_browser_turns_around_is_not_cited() -> None:
    for start, end in (
        ('<bdo dir="rtl">', "</bdo>"),
        ('<span style="unicode-bidi:bidi-override;direction:rtl">', "</span>"),
        ('<span style="unicode-bidi:isolate-override">', "</span>"),
        ('<span style="unicode-bidi:var(--u)">', "</span>"),
        *(("&#x202e;", "&#x202c;"), ("&#x202b;", "&#x202c;"), ("&#x2067;", "&#x2069;")),
        *(('<span dir="RTL">', "</span>"), ('<span style="direction:rtl">', "</span>")),
        ('<span style="direction:var(--d)">', "</span>"),
    ):
        texts = _texts(_parse(f"<div>Income was {start}21{end} million.</div><p>Seen.</p>"))
        assert not any("21" in text for text in texts) and texts[-1] == "Seen."
    # Two figures in lines of their own change places if they move up and down.
    rows = '<div>Revenue: <i style="{}">10</i><br>Costs: <i style="{}">20</i></div>'
    near, block = "position:relative;", "display:inline-block;"
    for down, up in (
        *((f"{near}top:18px", f"{near}top:-18px"), (f"{near}bottom:-1em", f"{near}bottom:1em")),
        (f"{near}inset-block-start:18px", f"{near}top:-18px;top:-18x"),
        (f"{block}transform:translateY(18px)", f"{block}transform:translate(0,-18px)"),
        (f"{block}translate:0 18px", f"{block}translate:0 -100%"),
    ):
        texts = " ".join(_texts(_parse(rows.format(down, up))))
        assert "10" not in texts and "20" not in texts and "Costs:" in texts, (down, up)
    for style in (
        *("top:18px", "position:static;top:18px", "transform:translateY(18px)"),
        *(f"{near}top:3px", f"{near}top:0;bottom:18px", f"{near}top:18px;inset:auto"),
        *(f"{near}top:18px;top:0", f"{block}translate:0 18px;translate:none"),
    ):
        assert _texts(_parse(rows.format(style, ""))) == ["Revenue: 10 Costs: 20"], style
    # A share of the height of the box around it is nothing if that comes from what it holds.
    share = '<div style="{}">Costs: <b>{}</b></div>'
    for around, offset, texts in (
        *(("", "top:40%", None), ("height:100px", "top:1%", None), ("height:0", "top:40%", None)),
        *(("min-height:100px", "top:40%", None), ("height:100px;height:auto", "top:40%", None)),
        *(("height:100px", "top:40%", ["Costs:"]), ("height:50%", "top:40%", ["Costs:"])),
        *(("height:inherit", "top:40%", ["Costs:"]), ("height:stretch", "top:40%", ["Costs:"])),
        ("height:-webkit-fill-available", "top:40%", ["Costs:"]),
        ("-webkit-logical-height:100px", "top:40%", ["Costs:"]),
        ("width:300px;aspect-ratio:1", "top:40%", ["Costs:"]),
        *(("height:fit-content", "top:40%", None), ("min-height:inherit", "top:40%", None)),
        *(("height:var(--h)", "bottom:-40%", ["Costs:"]), ("", "top:18px", ["Costs:"])),
        *(("", "top:0%;top:calc(18px)", ["Costs:"]), ("", "top:40%;top:var(--t)", ["Costs:"])),
        ("", "top:calc(9px)!important;top:4%", ["Costs:"]),
        *(
            ("height:auto!important;height:inherit", "top:40%", None),
            ("", "top:0!important;top:9em", None),
        ),
        *(("", "top:40%;top:18px", ["Costs:"]), ("", "top:18px;top:40%", None)),
    ):
        moved = f'<i style="{near}{offset}">10</i>'
        assert _texts(_parse(share.format(around, moved))) == (texts or ["Costs: 10"]), offset
    small = '<div style="font-size:8px">Costs: <i style="{}">10</i></div>'
    for style, texts in (("top:-13px", ["Costs:"]), ("top:4px", ["Costs:"]), ("top:-5px", None)):
        assert _texts(_parse(small.format(near + style))) == (texts or ["Costs: 10"]), style
    raised = f'style="{near}top:-3.5pt;font-size:6.5pt"'
    mark = f"<b {raised}><a {raised}>(1)</a></b>"
    assert _texts(_parse(f"<div>Costs{mark} grew.</div>")) == ["Costs (1) grew."]
    steps = f'<b style="{near}top:3px">' * 4 + "10" + "</b>" * 4
    assert _texts(_parse(f"<div>Costs: {steps}</div>")) == ["Costs:"]
    # In text that runs up or down, other moves count.
    moved = "position:relative;inset-inline-start:0;right:40px"
    for turned in (
        "writing-mode:vertical-rl",
        "-webkit-writing-mode:tb-rl",
        "writing-mode:var(--w)",
    ):
        down = f'<span style="display:inline-block;{turned}"><b style="{moved}">10</b> 20</span>'
        assert _texts(_parse(f"<div>Costs were {down} in all.</div>")) == ["Costs were", "in all."]
    across = '<div style="writing-mode:horizontal-tb">Costs were 10 20 in all.</div>'
    assert _texts(_parse(across)) == ["Costs were 10 20 in all."]
    # So is text whose parts a browser shows in another order.
    pair = '<div>Costs were <span style="{}"><b style="{}">10</b><b>20</b></span> in all.</div>'
    for box, first in (
        *(
            ("inline-flex;flex-direction:row-reverse", ""),
            ("inline-flex;flex-flow:row-reverse", ""),
        ),
        *(("inline-flex;flex-direction:var(--d)", ""), ("inline-flex", "order:1")),
        *(("inline-flex", "order:-1"), ("inline-flex", "order:var(--o)")),
        *(("inline-flex", "-webkit-order:1"), ("inline-flex;-webkit-flex-flow:row-reverse", "")),
        *(("inline-grid", "grid-row:1;grid-column:2"), ("inline-grid", "grid-column:2")),
        ("-webkit-inline-box;-webkit-box-direction:reverse", ""),
        ("-webkit-inline-box", "-webkit-box-ordinal-group:2"),
        *(("inline-flex;flex-wrap:wrap-reverse", ""), ("inline-flex;flex-flow:wrap-reverse", "")),
        ("inline-flex;-webkit-flex-wrap:wrap-reverse", ""),
        # What a browser ignores changes nothing, and an important one counts most.
        *(("inline-flex", "order:1;order:x"), ("inline-flex", "order:1!important;order:0")),
        *(("inline-flex", "order:calc(1)"), ("inline-flex", "order:calc(1")),
        ("inline-flex;flex-direction:row-reverse;flex-direction:x", ""),
        ("inline-flex;flex-direction:row-reverse;flex-flow:row row", ""),
        ("inline-flex;flex-wrap:wrap-reverse;flex-flow:initial wrap", ""),
        ("inline-flex;flex-direction:row;flex-flow:row-reverse", ""),
        ("inline-flex;flex-direction:inherit", ""),
        ("inline-flex;flex-flow:var(--f", ""),
        ("-webkit-inline-box", "-webkit-box-ordinal-group:2;-webkit-box-ordinal-group:0"),
        *(("inline-grid", "grid-area:1/2"), ("inline-grid", "grid-row:auto;grid-row:2")),
    ):
        texts = " ".join(_texts(_parse(pair.format(f"display:{box}", first))))
        assert "10" not in texts and texts.startswith("Costs were"), (box, first)
    for box, first in (
        *(("inline-flex", ""), ("inline-flex;flex-direction:row", "order:0"), ("inline-grid", "")),
        ("inline-flex;flex-flow:row wrap", "order:initial"),
        ("-webkit-inline-box;-webkit-box-direction:normal", "-webkit-box-ordinal-group:1"),
        # The last one counts, and only where it does something.
        *(("inline-flex", "order:1;order:0"), ("inline-flex", "order:1;order:0!important")),
        ("inline-flex;flex-flow:row-reverse;flex-direction:row", ""),
        ("inline-flex;flex-direction:row-reverse;flex-flow:wrap", ""),
        ("inline-flex;flex-direction:row-reverse;-webkit-flex-direction:row", ""),
        ("inline-flex;flex-flow:column wrap-reverse;flex-flow:initial", ""),
        *(("inline", "order:1"), ("inline;flex-direction:row-reverse", "")),
        *(("inline-flex", "grid-column:2"), ("inline-flex", "grid-area:1/1")),
        *(("inline-grid", "grid-column:auto"), ("inline-grid", "grid-area:auto/auto")),
    ):
        texts = _texts(_parse(pair.format(f"display:{box}", first)))
        assert len(texts) == 1 and "10" in texts[0] and "20" in texts[0], (box, first)
    # The items of a grid may stand in an element without a box, which is no line of its own.
    wrapped = '<div style="display:grid"><span style="display:contents">{}</span></div>'
    placed = (
        '<b style="grid-row:1;grid-column:2">10</b><b style="grid-row:1;grid-column:1">20 x</b>'
    )
    assert _texts(_parse(wrapped.format(f"Costs {placed}"))) == ["Costs"]
    # An element that ends early inside a box does not come between it and its items.
    item, place = '<i style="{}">10 net</i><i style="{}">20 tax</i></div>', "grid-row:1;grid-column"
    for box, first, second, texts in (
        ("inline-flex", "order:1", "", ["20 tax"]),
        ("inline-grid", f"{place}:2", f"{place}:1", []),
        ("flex", "", "", ["10 net", "20 tax"]),
        ("inline-flex", "", "", ["10 net 20 tax"]),
    ):
        for ended in ("<span></b>", "<span><u><span><span></b></u>"):
            html = f'<b><div style="display:{box}">{ended}{item.format(first, second)}'
            assert _texts(_parse(html)) == texts, (box, ended)
    for style in ("order:1", "flex-direction:row-reverse", "flex-flow:wrap-reverse"):
        assert _texts(_parse(f'<div style="{style}">Up</div>')) == ["Up"], style
    copied = '<b style="display:inherit"><i style="order:1">10</i><i>20</i></b>'
    for around in ("{}", '<b style="display:contents">{}</b>', '<b style="display:inherit">{}</b>'):
        flex = f'<span style="display:inline-flex">{around.format(copied)}</span>'
        assert _texts(_parse(f"<div>x {flex}</div>")) == ["x"], around
    # A move to the side may put one word before another.
    line = '<div>Costs were <i style="{}">10</i> <i style="{}">20</i> in all.</div>'
    near = "position:relative;left"
    for first, second in (
        *((f"{near}:20px", "position:relative;right:20px"), (f"{near}:calc(40px)", "")),
        *(("", f"{near}:-3em"), (f"{near}:40px!important;left:0", ""), (f"{near}:40px;left:x", "")),
        *(("position:relative;inset-inline-start:40px", ""), ("position:sticky;left:40px", "")),
        *(("margin-left:40px;margin-right:-80px", ""), ("", "margin:0 -60px")),
        *(("", "margin-inline:-60px 0"), ("", "margin-left:calc(-1 * 60px)")),
        *((f"display:inline-block;{near}:40px", ""), ("display:inline-block;translate:40px", "")),
        ("display:inline-block;transform:translateX(40px)", ""),
        ("", "display:inline-block;text-indent:-60px"),
        # Small moves add up, and what a browser ignores changes nothing.
        ("position:relative;left:5px;margin:0 -5px", ""),
        *((f"{near}:40px;inset:{bad}", "") for bad in ("0 0 0 0 0", "0 0 x 0", "0 initial")),
        *((f"{near}:40px;left:0x", ""), ("margin:0 -60px;margin-inline:0 0 0", "")),
        ("margin-right:-60px;margin-right:calc(x)", ""),
        *(
            (f"display:inline-block;{moved}", "")
            for moved in (
                "transform:translateX(40px);transform:translate(0,0,0)",
                *("translate:40px;translate:0 0 0 0", "translate:40px;translate:x"),
                *("translate:40px!important;translate:0", "text-indent:-60px;text-indent:x"),
                # One that a browser may ignore keeps out no later one, even if it is important.
                "translate:0 0 0 0!important;translate:40px",
                "transform:translate(0,0,0)!important;transform:translateX(40px)",
                "text-indent:0 x!important;text-indent:-60px",
                "margin-right:calc(x)!important;margin-right:-80px",
                "transform:translateX(40px) rotate(0deg)!important;transform:none",
            )
        ),
        *((f"{near}:auto;right:40px", ""), (f"{near}:initial;right:40px", "")),
        *((f"{near}:40px;position:bogus", ""), (f"{near}:40px;position:var(--p)", "")),
    ):
        texts = " ".join(_texts(_parse(line.format(first, second))))
        assert "10 20" not in texts and "Costs were" in texts, (first, second)
    for style in (
        *("left:40px", "position:static;left:40px", "transform:translateX(40px)"),
        *("margin-left:40px", "margin:0 40px", f"{near}:3px", f"{near}:40px;left:0"),
        *("position:relative;top:-6px", "position:relative;left:bogus", "margin-left:-9x"),
        *("display:inline-block;text-indent:40px", "margin:-1px", f"{near}:3px;right:3px"),
        *(
            "margin:0 -60px;margin:auto",
            f"{near}:40px;inset:auto",
            "margin-right:-9px;margin:0 0 0",
        ),
        # The last valid one counts, unless one before it is important.
        *(
            f"display:inline-block;{moved}"
            for moved in (
                *("transform:translateX(40px);transform:none", "translate:40px;translate:0 0"),
                "transform:translateX(40px);-webkit-transform:translate(0, 2px)",
                "transform:none!important;transform:translateX(40px)",
                *("translate:40px;translate:none", "text-indent:-60px;text-indent:0"),
                "text-indent:0!important;text-indent:-60px",
            )
        ),
        *(f"{near}:40px;position:static", f"position:static!important;{near}:40px"),
        *(f"{near}:0;right:40px", f"{near}:40px;left:unset"),
        "position:var(--position);left:40px",  # Some filings lay out every page this way.
    ):
        assert _texts(_parse(line.format(style, ""))) == ["Costs were 10 20 in all."], style
    for count, texts in ((1, ["Costs were 10 20 in all."]), (8, ["Costs were 10", "in all."])):
        nested = f'<b style="{near}:5px">' * count + "20" + "</b>" * count
        assert _texts(_parse(f"<div>Costs were 10 {nested} in all.</div>")) == texts
    block = f'<b style="{near}:5px"><span style="display:block">' * 8 + "Up"
    assert _texts(_parse(f"<div>{block}")) == ["Up"]  # Each block is a line of its own.
    inherited = (
        '<div style="margin-right:-80px">Costs were <i style="margin-right:inherit">10</i> 20'
    )
    assert "10 20" not in " ".join(_texts(_parse(inherited)))
    # The inner block stays open, and is no longer inside the hidden element.
    ended = "<div><b hidden>Draft<div></b>Costs were &#x200f;10 20 in all.</div></div>"
    assert _texts(_parse(ended)) == []
    # It opens again in the next block, and so hides the sign there.
    again = "<div><b {}>Draft</div><div>&#x200f;x</b>Revenue grew.</div>"
    assert _texts(_parse(again.format("hidden"))) == ["Revenue grew."]
    assert _texts(_parse(again.format(""))) == ["Draft"]
    # A sign in the text reaches to the end of its block, and one that is not shown nowhere.
    signs = ("&#x202e;", "&#x202b;", "&#x2067;", "&#x200f;", "&#x61c;", "&#x5d0;", "&#x661;")
    for sign in signs:
        for turned in (
            f"{sign}Draft",
            f'{sign}Draft <b style="float:left">x</b> 21',
            f"<b>{sign}</b>21",
        ):
            assert _texts(_parse(f"<div>Up</div><div>{turned}</div><div>On</div>")) == ["Up", "On"]
        # Not every element keeps it to itself.
        for tag, style in (
            *(
                ("p", "display:contents"),
                ("p", "display:inline"),
                ("h2", "display:inline"),
                ("div", "display:contents"),
            ),
            *(("applet", ""), ("object", ""), ("title", "display:inline"), ("div", "display:x()")),
            *(("rp", "display:inline"), ("noscript", "display:inline")),
        ):
            html = f'<div><{tag} style="{style}">{sign}</{tag}>10 20</div><div>On</div>'
            assert not any("10" in text for text in _texts(_parse(html))), (tag, style)
        muted = '<template style="display:block">{}</template>'
        for around in (muted, "<title>{}</title>", "<i hidden>{}</i>"):
            assert _texts(_parse(f"{around.format(sign + 'x')}<div>On</div>")) == ["On"]
        assert "21" not in _texts(_parse(f'<div><i style="opacity:0">{sign}</i>21</div>'))
    usual = '<div>Income was <span style="unicode-bidi:embed" dir="ltr">21</span> in all.</div>'
    assert _texts(_parse(usual)) == ["Income was 21 in all."]


@pytest.mark.parametrize(
    "html",
    [
        "<span><div hidden>Draft</span> secret figure</div>",
        "<b><div hidden>Draft</b> secret figure</div>",
        "<div><span hidden><div>Draft</span></div>x</div>",
        "<div><b hidden><table><tr><td><p>x</p></b><p>Draft</p></td></tr></table></b></div>",
        "<div><table><tr><td hidden>Draft</div><p>secret figure</p></td></tr></table></div>",
        "<div><b><p><i hidden>Draft</b> secret</i></p></div>",
        "<dl><dd><b hidden>x<dd>Draft</dd></b></dd></dl>",
        "<ul><li hidden>Draft<ul></li> secret figure</ul></ul>",
        "<b><p><object hidden>Draft</b> secret</object></p>",
        "<b><button hidden>Draft</b> secret</button>",
        "<div><object hidden>Draft</div> secret</object></div>",
        "<table><tr><td hidden><table><tr></td><td><p>Draft</p></table><p>x</p></td></tr></table>",
    ],
)
def test_an_end_tag_that_a_browser_ignores_reveals_nothing(html: str) -> None:
    assert _texts(_parse(f"{html}<div>Seen.</div>")) == ["Seen."]


def test_an_end_tag_does_not_end_an_element_that_holds_eight_blocks() -> None:
    def texts(start: str, blocks: int) -> list[str]:
        html = f"{start}x{'<div>' * blocks}</b>Figure{'</div>' * blocks}<p>Seen.</p>"
        return _texts(_parse(html))

    assert texts("<b hidden>", 7) == ["Figure", "Seen."]
    assert texts("<b hidden>", 8) == ["Seen."]  # As on main, a <p> stays.
    assert "Figure" in texts("<b>", 8)


def test_a_fenced_frame_may_not_show_its_text() -> None:
    frame = "<fencedframe>{}</fencedframe>"
    assert _texts(_parse(frame.format("Draft"))) == []
    spliced = f"<div>Income was {frame.format(999)} million.</div>"
    assert not any("999" in text for text in _texts(_parse(spliced)))
    assert _texts(_parse(frame.format("<p>Up</p>"))) == ["Up"]  # Not every browser has these.


@pytest.mark.parametrize(
    ("html", "texts"),
    [
        ("<div {}>x<p {v}>Net revenue grew.</p>y</div>", ["Net revenue grew."]),
        ("<div {}>x<p {v}>One <b {}>y</b> two.</p>z</div>", ["One", "two."]),
        ('<div {}>x<p style="visibility:inherit">y</p></div>', []),
        ("<div hidden><p {v}>x</p></div>", []),
        ('<div style="display:none"><p {v}>x</p></div>', []),
        ("<p {}>x<p>Seen too.</p>", ["Seen too."]),
    ],
)
def test_a_visible_descendant_shows_unless_an_ancestor_is_not_displayed(
    html: str, texts: list[str]
) -> None:
    html = html.replace("{v}", 'style="visibility:visible"')
    html = html.replace("{}", 'style="visibility:hidden"')
    assert _texts(_parse(html + "<div>Seen.</div>")) == [*texts, "Seen."]


@pytest.mark.parametrize("collapsed", ["table", "tr"])
def test_a_collapsed_row_hides_even_its_visible_cells(collapsed: str) -> None:
    row = '<table><tr><td style="visibility:visible"><p>Draft</p></td></tr></table>'
    row = row.replace(f"<{collapsed}>", f'<{collapsed} style="visibility:collapse">')
    assert _texts(_parse(row + "<p>Seen.</p>")) == ["Seen."]


@pytest.mark.parametrize(
    "columns", ["<col>{}", "{}<col>", "<colgroup>{}</colgroup>", "{}</colgroup>"]
)
def test_a_collapsed_column_leaves_out_the_rows_of_its_table(columns: str) -> None:
    tag = "colgroup" if columns.startswith("{}</") else "col"
    table = f"<table>{columns}<tr><td><p>Cash</p></td><td><p>Draft 12</p></td></tr></table>"
    for style in (
        *("visibility:collapse", "visibility:collapse;display:table-column", "visibility:hidden"),
        *("display:none", "display:none;visibility:collapse", "display:block;visibility:collapse"),
    ):
        parsed = _parse(table.format(f'<{tag} style="{style}">') + "<p>Seen.</p>")
        folds = style.startswith("visibility:collapse")
        assert any("Draft" in text for text in _texts(parsed)) != folds
        assert _texts(parsed)[-1] == "Seen."
    # Such a column is still one.
    until = f'<{tag} hidden="until-found" style="visibility:collapse">'
    assert _texts(_parse(table.format(until) + "<p>Seen.</p>")) == ["Seen."]
    inner = table.format(f'<{tag} style="visibility:collapse">')
    outer = f"<table><tr><td>Debt 9</td><td>{inner}</td></tr></table>"
    assert "Up 1" in _texts(_parse(f"{outer}<table><tr><td>Up 1</td></tr></table>"))


def test_a_visible_row_in_a_collapsed_table_stays_hidden() -> None:
    row = '<tr style="visibility:visible"><td><p>Draft</p></td></tr>'
    for table in (row, f"<tbody>{row}</tbody>"):
        html = f'<table style="visibility:collapse">{table}</table><p>Seen.</p>'
        assert _texts(_parse(html)) == ["Seen."]


@pytest.mark.parametrize(
    ("html", "texts"),
    [
        ('<b><p><span style="display:none">Draft</b> Cash</p>', ["Cash"]),
        ("<b><span hidden>Draft<div>x</b> Cash</div></span>", ["Cash"]),
        ("<ul><li hidden><b hidden><i hidden><div></b></div></i><li>Cash</li></ul>", ["Cash"]),
        (
            '<div style="visibility:hidden"><b><p><span style="visibility:visible">'
            "</b>Draft</p></div>",
            [],
        ),
    ],
)
def test_inline_elements_end_with_the_formatting_element_around_them(
    html: str, texts: list[str]
) -> None:
    assert _texts(_parse(html + "<div>Seen.</div>")) == [*texts, "Seen."]


@pytest.mark.parametrize("hiding", ["hidden", 'style="visibility:hidden"'])
def test_the_end_tag_of_a_formatting_element_ends_its_hiding_inside_a_block(hiding: str) -> None:
    html = f"<div><b {hiding}>x<p>Draft</b> Cash <i>rose</i></p>More.</div><b>Seen.</b>"
    assert _texts(_parse(html)) == ["Cash rose", "More.", "Seen."]


def test_early_formatting_end_restores_the_overlap_check() -> None:
    page = (
        '<div><b hidden>x<div style="{}"></b>Draft figure.</div>'
        "<div>Final figure.</div></div><div>Up</div>"
    )
    assert _texts(_parse(page.format("height:0"))) == ["Up"]
    assert _texts(_parse(page.format("height:auto"))) == ["Draft figure.", "Final figure.", "Up"]


@pytest.mark.parametrize("style", ["font-family:Wingdings", "line-height:0;width:80px"])
def test_early_formatting_end_uses_the_surviving_block_style(style: str) -> None:
    page = '<div><b><div style="{}"><span></b>Final revenue figure</div></div>'
    assert _texts(_parse(page.format(style))) == []
    assert _texts(_parse(page.format("font-family:Arial"))) == ["Final revenue figure"]


def test_early_formatting_end_keeps_the_lines_of_a_low_block() -> None:
    lines = "<div>One.</div><div>Two.</div><div>Three.</div><div>Four.</div>"
    page = '<div><b><div style="{}"><span></b>{}</div></div>' + lines
    for text in ("A<br>B<br>C<br>D", "A<hr>B<img>C"):
        assert _texts(_parse(page.format("height:0", text))) == [], text
        late = page.replace("</b>{}", "{}</b>D")  # The lines before the end count too.
        assert _texts(_parse(late.format("height:0", text))) == [], text
        assert _texts(_parse(page.format("", text)))[-4:] == ["One.", "Two.", "Three.", "Four."]
    large = page.replace("</b>{}", "<i style='font-size:90px'>A</i></b>{}")
    assert _texts(_parse(large.format("height:0", "D"))) == []


def test_early_formatting_end_recomputes_inherited_text_style() -> None:
    page = (
        '<div style="font-family:{}"><b style="font-family:{}"><div></b>Revenue grew.</div></div>'
    )
    assert _texts(_parse(page.format("Arial", "Wingdings"))) == ["Revenue grew."]
    assert _texts(_parse(page.format("Wingdings", "Arial"))) == []
    deep = page.replace("</b>", "<span>" * 110 + "</b>")
    assert _texts(_parse(deep.format("Wingdings", "Arial"))) == []
    hidden = '<div hidden><b><div style="height:0"><span></b>Draft</div></div><div>Up</div>'
    assert _texts(_parse(hidden)) == ["Up"]


def test_the_first_of_two_equal_attributes_counts() -> None:
    first = '<div style="display:none" style="color:red">Secret.</div>'
    assert _texts(_parse(first + "<p>Seen.</p>")) == ["Seen."]
    assert _texts(_parse('<p style="color:red" style="display:none">Seen.</p>')) == ["Seen."]


@pytest.mark.parametrize(
    ("style", "hidden"),
    [
        ("display: /*a;b*/ none", True),
        ("display:none!important", True),
        ("display:block;/* display:none */", False),
        ("font-family:'a;display:none'", False),
        ("visibility:visible", False),
        ("opacity:0.5;font-size:10pt", False),
        ("background:url('a;b')", False),
        ("visibility:hidden;visibility:initial", False),
        ("color:#1a2b3c;text-indent:-4.895%;height:12pt;width:0.5%", False),
        ("border-top:0;margin:0 0 0 24pt;min-width:0", False),
        ("-sec-ix-hidden:F_a--b", False),
        ("mso-hide:all", False),
        ("width:1000px", False),
        ("margin-left:108pt;text-indent:-108pt", False),
        ("margin-left:-0.36%", False),
        ("page:Section1", False),
        # Found in filings: none of these hides text.
        ("content-visibility:auto;height:792pt;overflow:hidden;position:relative", False),
        ("-aw-sdt-tag:'1c0-c4b';-aw-sdt-title:'Company\\'s credit; facility'", False),
        ("letter-spacing:-0.025em", False),
        ("text-underline-color:#000000;layout-grid-mode:char", False),
        ("transform:scale(0.67);transform-origin:top left", False),
        ("transform:translate(0,-50%)", False),
        ("transform:scale(0.667)", False),
        ("transform:scale(100%) rotate(180deg)", False),
        ("transform:translate(0, -50%) scale(1, 1.0)", False),
        ("color:black !msorm", False),
        ("transform:translate(0,0) scale(1.000)", False),
        ("position:relative;left:-1pt;margin-top:-1em", False),
        ("-webkit-text-fill-color:currentcolor", False),
        ("font:normal 10pt / 0 Arial", True),
        ("background-image:url(data:image/png;base64,AA==)", False),
        ("zoom:min(1, calc((100vw - 32px) / 612pt))", False),
        ("font-size:calc(1em + 2pt);color:rgba(0, 0, 0, 1)", False),
        ("color:hsl(0 0% 0%)", False),
        ("color:rgb(0 0 0 / 50%)", False),
        ("color:000000", False),
        ("color:ffffff", True),
        ("color:white;background-color:000080", True),
        ("text-indent:-252pt;margin-left:252pt", False),
        ("margin-left:1in;text-indent:-1in", False),
        ("padding-left:3cm;text-indent:-3cm", False),
        ("text-indent:-1in", True),
        ("margin-left:.5in;text-indent:-1in", True),
        ("margin-left:9in;text-indent:-9in", True),
        *(
            (f"font-size:10pt;-webkit-text-stroke{css}", False)
            for css in ("-width:0px", ":0", ":0 white", ":#fff 0.0pt", "-color:white", ":initial")
        ),
        *(
            (f"font-size:10pt;-webkit-text-stroke{css}", True)
            for css in ("-width:thin", ":1px white", ":white medium", "-width:var(--x)", ":.5px")
        ),
        ("position:relative;top:-9pt;overflow:hidden", False),
        ("opacity:0", True),
        ("opacity:.0%", True),
        ("opacity:calc(1 - 1)", True),
        ("font-size:0pt", True),
        ("content-visibility:hidden", True),
        ("font:0pt Arial", True),
        ("height:0;overflow:hidden", True),
        ("opacity:-1", True),
        ("color:transparent", True),
        ("color:#00000000", True),
        ("color:rgba(0, 0, 0, 0)", True),
        ("color:rgb(0 0 0 / 0%)", True),
        ("color:#ffffff", True),
        ("color:White;background-color:#FFF", True),
        ("color:rgb(255, 255, 255)", True),
        ("color:white;background-color:#002060", False),
        ("color:white!important;color:black", True),
        ("color:white;color:bogus", True),
        ("color:hsl(0,0%,100%)", True),
        ("color:hsl(0 0% 100% / 1)", True),
        ("color:hsl(210,50%,20%)", False),
        ("-webkit-text-fill-color:#fff", True),
        ("-webkit-text-fill-color:#fff;color:black", True),
        ("color:white;background-color:hsl(0,0%,100%)", True),
        ("color:white;background-color:rgba(0,0,0,0)", True),
        ("color:white;background-color:#00000000", True),
        ("color:white;background-color:bogus", True),
        ("color:white;background-image:none;background-color:rgb(0, 32, 96)", False),
        ("color:white;background:url(a.png) no-repeat", True),  # It may be missing.
        ("color:white;background:navy url(a.png) no-repeat", False),
        ("color:rgba(255,255,255,0.4)", True),
        ("color:hsl(0turn 0% 100%)", True),
        ("color:hsl(600,100%,20%)", False),
        ("color:canvas", True),
        ("color:windowtext", False),
        ("color:white;background-color:lab(100% 0 0)", True),
        ("color:navy;background:currentcolor", True),
        ("color:white;background:linear-gradient(navy, transparent)", True),
        ("color:navy;-webkit-text-fill-color:#eee", True),
        ("background-color:rgba(204,238,255,0.3)", False),
        ("color:white;background:linear-gradient(white, #fff)", True),
        ("color:white;background:linear-gradient(navy, navy) 0 0/0 0", True),
        ("color:black;background:linear-gradient(tan, #eee)", False),
        ("color:#002060;background:#002060", True),
        ("color:rgb(0, 32, 96);background:#012161 none", True),
        ("color:#fefefe", True),
        ("height:1px;overflow:hidden", True),
        ("max-height:1px;overflow:hidden", True),
        ("height:12pt;overflow:hidden", False),
        ("color:#767676", False),
        ("background:black", True),
        ("color:white;color:initial;background:black", True),
        ("color:tan;background:navy", False),
        ("color:white;background:white url('a.png')", True),
        ("color:white;background-color:navy;background-color:white", True),
        ("position:absolute;left:-9999px", True),
        ("text-indent:100%;overflow:hidden", True),
        ("background:navy;-webkit-background-clip:text;background-clip:text;color:white", True),
        ("background:navy text;color:white", True),
        ("background:navy border-area;color:white", True),
        ("background:navy;background-clip:text;background-clip:border-box;color:white", False),
        ("background-clip:text;background:navy;color:white", False),
        ("background:navy;background-clip:border-box;background-clip:text;color:white", True),
        ("background-clip:text!important;background:navy;color:white", True),
        ("background:navy;background-clip:text;-moz-background-clip:border-box;color:white", True),
        ("background:navy;background-clip:text;--background-clip:border-box;color:white", True),
        ("background-clip:text;background:navy;background:bogus;color:navy", True),
        ("background:navy;background-clip:text;background-clip:bogus;color:white", True),
        ("background:navy;background-clip:var(--c);color:white", True),
        ("background:navy;background-clip:padding-box;color:white", False),
        ("text-indent:99%;white-space:nowrap;overflow:hidden", True),
        ("text-indent:40px;overflow:hidden;width:100%", False),
        ("position:absolute;left:-72pt", True),
        ("position:absolute;right:100%", True),
        ("position:absolute;left:100vw", True),
        ("margin-inline-start:-9999px", True),
        ("margin-block:-9999px 0", True),
        ("-webkit-margin-start:-9999px", True),
        ("margin-inline:12pt", False),
        ("padding-left:9999px", True),
        ("padding-inline:4pt 100%", False),
        ("zoom:0.01", True),
        ("zoom:5%", True),
        ("zoom:0", False),
        ("zoom:0.9", False),
        ("zoom:80%", False),
        ("-webkit-opacity:0", True),
        ("transform:scale(1%)", True),
        ("contain:strict", True),
        ("content:url(a.png)", True),
        ("mix-blend-mode:screen", True),
        ("mix-blend-mode:normal", False),
        ("transform:rotate(180deg);transform-origin:-9999px 0", True),
        ("transform:rotate(90deg);transform-origin:top left", False),
        ("text-decoration:line-through white 40px", True),
        ("text-decoration-line:line-through;text-decoration-thickness:40px", True),
        ("-webkit-text-decoration:line-through white", True),
        ("text-decoration-line:inherit;text-decoration-color:white", True),
        ("text-decoration:line-through", False),
        ("text-decoration:underline;text-decoration-color:#0000ff", False),
        # A line under or over the text may cover it, or that of the next line.
        (
            "text-decoration:underline;text-decoration-thickness:20px;"
            "text-decoration-skip-ink:none;text-underline-offset:-14px",
            True,
        ),
        ("text-decoration:underline;text-underline-offset:calc(0px - 14px)", True),
        ("text-decoration:underline 20px", True),
        ("text-decoration:underline.9e9px", True),
        ("text-decoration:overline 1em", True),
        ("text-decoration-line:underline;text-decoration-thickness:200%", True),
        ("text-decoration:underline 20px;text-decoration:foo", True),
        ("text-decoration:underline 20px;text-decoration:none underline", True),
        ("text-decoration:underline 2px", False),
        # One that is not drawn covers nothing, and a color is no size.
        ("text-decoration:underline 20px;text-decoration:none", False),
        ("text-decoration:none;text-decoration-thickness:20px", False),
        ("text-decoration-thickness:20px;text-underline-offset:-14px", False),
        ("text-decoration-thickness:20px;text-decoration:underline", False),
        ("text-decoration:underline;text-decoration-color:rgb(0,0,255)", False),
        ("text-decoration:underline rgb(0 0 0 / 50%)", False),
        ("text-decoration:line-through rgb(255,255,255)", True),
        ("text-decoration:underline double 3px", True),
        ("text-decoration:underline double", False),
        # Letters that are larger make it thicker, and lines may stand on the next line.
        ("font-size:60px;text-decoration:underline .15em", True),
        ("text-decoration:underline;text-underline-offset:12px", True),
        ("text-decoration:underline #000000;text-decoration-thickness:from-font", False),
        ("text-decoration:underline;text-underline-offset:4px", False),
        ("text-decoration:underline;text-underline-offset:revert-layer", False),
        ("-webkit-text-stroke:20px white", True),
        ("-webkit-text-stroke-width:20px", True),
        ("outline:20px solid white;outline-offset:-9px", True),
        ("outline:1px solid;outline-offset:2px", False),
        ("border-top:9999px solid white", True),
        ("border-left:99in solid white", True),
        ("border:1px solid #000000", False),
        ("border:1px solid rgb(0,0,0)", False),
        ("border-top:solid rgb(0,0,0)9999px", True),
        ("border-top:max(9999px,1px) solid", True),
        ("border-top:solid+9999px", True),
        ("border-top:solid+99in", True),
        ("border-top:solid #000+9999px", True),
        ("border-top:solid #000.9e9px", True),
        ("border-top:solid.9e9px", True),
        ("border-top:solid 1.5px", False),
        ("border-top-width:var(--x)", True),
        ("offset-path:path('M-9999 0L0 0')", True),
        ("offset-path:none", False),
        ("zoom:1E-2", True),
        ("font-size-adjust:0.01", True),
        ("font-size-adjust:0.5", False),
        ("font-size:9999px", True),
        ("font-size:1pt", False),
        ("line-height:9999px", True),
        ("line-height:120%", False),
        ("line-height:999", True),
        ("line-height:1.2", False),
        ("font-size:999in", True),
        ("font-size:999em", True),
        ("font-size:0cqw", True),
        ("font-size:1cqw", True),
        ("font-size:1rlh", True),
        ("padding-left:999in", True),
        ("margin-left:99em", True),
        ("margin-left:0.5in", False),
        ("zoom:1e-9", True),
        ("zoom:+0.01", True),
        ("zoom:.5%", True),
        ("zoom:calc(0.01)", True),
        ("overflow:hidden;display:grid;grid-template:0 / 1fr", True),
        ("overflow:hidden;display:grid;grid-template-columns:1px 1px", True),
        ("column-width:1px", True),
        ("column-width:0", True),
        ("column-width:0px", True),
        ("columns:0", True),
        ("column-count:0", False),
        ("column-count:99", True),
        ("columns:1px", True),
        ("columns:99", True),
        ("width:100px;columns:3", True),
        ("columns:3", False),
        ("columns:1px 3", False),
        ("columns:99 200px", False),
        ("column-width:1px;columns:3", False),
        ("columns:99!important;column-count:3", True),
        ("width:120px;column-count:3;column-gap:0", False),
        ("width:120px;column-count:3;column-gap:normal", True),
        ("width:120px;column-count:3;column-gap:20px", True),
        ("overflow:hidden;height:0.01in", True),
        ("overflow:hidden;height:1in", False),
        ("position:absolute;top:100dvh", True),
        ("text-indent:100svw;overflow:hidden", True),
        ("margin-left:200vmax", True),
        ("position:relative;left:0vw", False),
        ("position:absolute;top:-99em", True),
        ("position:absolute;top:-99px", True),
        ("position:relative;top:-15pt", True),
        ("position:relative;top:-4.69pt;margin-top:-3pt", False),
        ("position:relative;top:-12px;margin-top:-12px", True),
        ("top:-12px;transform:translate(0,-12px)", True),
        ("margin:-12px 0 0 0;translate:0 -12px", True),
        ("margin-block-start:-12px;transform:translateY(-12px)", True),
        ("position:relative;bottom:30px", True),
        ("position:absolute;bottom:30px", False),
        ("position:absolute;top:50%;transform:translate(0,-50%)", False),
        ("position:absolute;top:inherit", True),
        ("background:navy;color:white;box-shadow:inset 0 0 0 99px white", True),
        ("box-shadow:var(--x)", True),
        ("box-shadow:0 0 5px rgba(0, 0, 0, 0.5)", False),
        ("transform:rotate(180deg) translate(0,90px)", True),
        ("transform:rotate(-90deg) translate(90px,0)", True),
        ("transform:scale(9) translate(0,-19px)", True),
        ("rotate:180deg;transform:translateY(90px)", True),
        ("scale:9;translate:0 -19px", True),
        ("zoom:900%;margin-top:-19px", True),
        ("transform:rotate(0deg) scale(1) translate(0,9px)", False),
        ("transform:rotate(90deg)", False),
        ("position:relative;inset-block-end:30px", True),
        ("position:relative;margin-left:-60px;inset-inline-end:60px", True),
        ("position:fixed;bottom:999px", True),
        ("position:absolute;bottom:199%", True),
        ("position:absolute;bottom:0.5in", False),
        ("margin:-99in 0 0", True),
        ("text-indent:-99em", True),
        ("letter-spacing:-9em", True),
        ("letter-spacing:-9px", True),
        ("letter-spacing:-3px", True),
        ("letter-spacing:-2.5pt", True),
        ("letter-spacing:-0.2em", True),
        ("letter-spacing:-.5em", True),
        ("letter-spacing:-0.177em", False),
        ("letter-spacing:-1.6pt", False),
        ("letter-spacing:-0.95pt", False),
        ("letter-spacing:-0.4px", False),
        ("word-spacing:-3px", False),
        ("margin-left:108pt;text-indent:-108pt;overflow:hidden", True),
        ("width:0;overflow:hidden", True),
        ("color:)(;color:red", True),
        ("font-family:'a\rb;display:none;x:'", True),
        ("-sec-x:(;visibility:visible;)", True),
        ("margin-left:-9999px", True),
        ("visibility:var(--x,hidden)", True),
        ("visibility:visible !oops", False),
        ("font-family:'a\nb;display:none", True),
        ("visibility:collapse", True),
        ("z-index:-1", True),
        ("clip-path:inset(100%)", True),
        ("transform:scale(0)", True),
        ("transform:scale(1, 0)", True),
        ("transform:scale(0%)", True),
        ("position:absolute;width:1px;height:1px;overflow:hidden", True),
        ("line-height:0;overflow:hidden", True),
        ("inset-inline-start:-9999px", True),
        ("color:rgba(0,0,0,-1)", True),
        ("color:rgba(0,0,0,0.01)", True),
        ("font-size:calc(10pt * .0)", True),
        ("scale:0 1", True),
        ("scale:1 0", True),
        ("rotate:90deg", False),
        ("rotate:x 90deg", True),
        ("transform:scale(1, 0.001)", True),
        ("left:-9e3px", True),
        ("color:rgb(0 0 0 / 1%)", True),
        ("color:rgba(0,0,0,1e-9)", True),
        ("transform:scale(-0)", True),
        ("transform:translateX(-99%)", True),
        ("translate:-99%", True),
        ("transform:translate(0,-50%)", False),
        ("translate:0 -50.0%", False),
        ("translate:-50%", True),
        ("opacity:inherit", True),
        ("margin-left:inherit", True),
        ("text-indent:inherit", False),
        ("font-size:calc(1px / 100)", True),
        ("font-size:calc(0.1px + 0.1px)", True),
        ("font-size:calc(9pt + 1px)", False),
        ("font-size:calc(1em * 0.01)", True),
        ("font-size:calc(1em / 100)", True),
        ("font-size:calc(1em + 1px)", False),
        ("position:absolute;left:50%;transform:translate(-50%,0)", False),
        ("left:50%;transform:translate(-50%,0)", True),
        ("margin-left:-99px;transform:translateX(-99px)", True),
        ("margin-left:-60px;position:relative;right:60px", True),
        ("position:absolute;right:99px;margin-left:-60px", False),
        ("margin-inline-start:-60px;translate:-60px", True),
        ("text-indent:-290px;inset-inline-start:290px", True),
        ("text-indent:-290px;position:bogus;left:290px", True),
        ("text-indent:-290px;position:relative;left:290px", False),
        ("text-indent:-290px;width:90px;translate:50%", True),
        ("text-indent:-290px;width:90px;transform:translateX(50%)", True),
        ("margin-left:-60px;position:bogus;position:absolute;right:60px", True),
        ("contain:paint;height:0", True),
        ("contain:content;height:0", True),
        ("content-visibility:auto;height:0", True),
        ("contain:paint;height:20px;width:90px", False),
        ("transform:scale(0.2);opacity:0.2", True),
        ("transform:scale(0.5);-webkit-transform:scale(0.5);zoom:50%", False),
        ("aspect-ratio:1000/1;overflow:hidden", True),
        ("text-indent:-299px", True),
        ("text-indent:-99%", True),
        ("margin-left:-99%", True),
        ("margin:0 0 0 -99%", True),
        ("text-indent:-252pt;margin-left:252pt", False),
        ("text-indent:-252pt;padding:0 0 0 200pt", False),
        ("text-indent:-252pt;padding:0 1pt", True),
        ("text-indent:-252pt;margin-left:252pt;margin-left:0", True),
        ("text-indent:-90px;margin-left:-90px", True),
        ("text-indent:-252pt;margin-left:252pt;margin-inline-start:0", True),
        ("text-indent:-252pt;margin-left:252pt;-webkit-margin-start:0", True),
        ("text-indent:-252pt;margin:0 0 bogus 252pt", True),
        ("text-indent:-252pt;margin:0 0 0 252pt 0", True),
        ("text-indent:-252pt;margin:0 auto 0 252pt", False),
        ("text-indent:-252pt;margin-left:252pt;display:table-cell", True),
        ("--n:none;display:var(--n,(!)\\2a)", True),
        ("text-indent:-15.385%;padding-left:13.333%", False),
        ("text-indent:-0.5in", False),
        ("aspect-ratio:1000/1", False),
        ("aspect-ratio:auto;overflow:hidden", False),
        ("transform:scale(0.1) scale(0.1) scale(0.1)", True),
        ("transform:scale(0.1) rotate(5deg) scaleX(0.1)", True),
        ("transform:" + "translateX(-99px) " * 20, True),
        ("transform:scale(0.67) translate(2px, 3px)", False),
        ("text-indent:-999px", True),
        ("margin-top:-9in", True),
        ("block-size:0;overflow:hidden", True),
        ("color:rgb(0 0 0 / calc(1 - 1))", True),
        ("-webkit-text-fill-color:transparent", True),
        ("font-size:calc(10pt - 10pt)", True),
        ("font-size:min(0pt, 10pt)", True),
        ("font-size-adjust:0", True),
        ("transform:translateX(-9999px)", True),
        ("all:initial", True),
        ("filter:opacity(0)", True),
        # One declaration that hides is enough, whatever the others say.
        ("display:none;display:block", False),
        ("display:none!important;display:block", True),
        ("opacity:0;opacity:1", False),
        ("opacity:+0e0", True),
        ("opacity:0;opacity:initial", False),
        ("opacity:0.01", True),
        ("font-size:calc(1em * 0)", True),
        ("font-size:calc(1em - 1em)", True),
        ("font:0.0/0 Arial", True),
        ("font-size:0;font-size:xxx-small", True),
        ("height:0;overflow:auto", True),
        ("display:none;all:none", True),
        ("display:none;display:garbage()", True),
        ("display:none;display:?", True),
        ("--d:none;display:var(--d,?)", True),
        ("opacity:sin(0)", True),
        ("all:var(--x)", True),
        ("font:0400 0 Arial", True),
        ("font-size:0.01pt", True),
        ("font-size:0.01em", True),
        ("font-size:1%", True),
        ("font-size:0.01rem", True),
        ("font-size:0.001in", True),
        ("font-size:0.8em", False),
        ("font-size:0.14in", False),
        ("font-size:12px;font-size:0bogus", False),
        ("font-size:0;font-size:12pts!important", True),
        ("font:oblique 0deg 12pt Arial", False),
        ("display:none;display:-ms-flexbox", True),
        ("display:none;display:table-bogus", True),
        ("display:none;display:ruby-bogus", True),
        ("display:none;display:inline list-item", False),
        ("display:none;display:block\u00a0", True),
        ("display:none\u00a0", False),
        ("max-block-size:0;overflow:hidden", True),
        ("font-size:0;font:10pt Arial", False),
        ("font-size:10pt!important;font-size:0", False),
        ("display:none;display:bogus", True),
        ("visibility:hidden;visibility:inherit", False),
        ("visibility:visible;visibility:hidden", True),
        # A style that is not plain could hide the text.
        (r"display:n\6f ne", True),
        ("--mode:none;display:var(--mode)", True),
        ("text-shadow:1px 0,2px 0,3px 0,4px 0,5px 0", True),
        ("text-shadow:var(--s)", True),
        ("text-shadow:rgb(0,0,0) 1px 0,2px 0", True),
        ("text-shadow:none", False),
        ("text-shadow:1px 1px 2px rgba(0,0,0,.5)", False),
        ("--mode:none;position:var(--mode)", False),
        # The text goes out of the box, over the left edge of the page.
        *(
            (f"width:0;display:{pushed}", True)
            for pushed in (
                *("flex;justify-content:flex-end", "flex;justify-content:unsafe center"),
                *("flex;justify-content:var(--j)", "grid;justify-content:end"),
                "flex;justify-content:inherit",
                *("grid;place-content:safe end right", "-webkit-box;-webkit-box-pack:end"),
                "flex;flex-direction:column;align-items:flex-end",
            )
        ),
        ("display:flex;justify-content:flex-end", False),
        ("display:flex;justify-content:safe center;width:0", False),
        ("display:flex;justify-content:flex-start;width:0", False),
        ("display:block;justify-content:end;width:0", False),
        ("color:(a;display:block;b)", True),
        ("font-family:'a;color:red", True),
        ("font-family:'a\\';display:none;x:b'", False),
        ("font-family:'a\\\\';display:none;x:'b'", True),
    ],
)
def test_a_style_hides_when_it_does_or_may_hide(style: str, hidden: bool) -> None:
    html = f'<div style="{style}">Text.</div><p>Seen.</p>'
    assert _texts(_parse(html)) == (["Seen."] if hidden else ["Text.", "Seen."])


@pytest.mark.parametrize("prefix", ["", "-webkit-"])
def test_columns_need_room_for_words_after_the_gaps(prefix: str) -> None:
    text = "Draft figure was 12 million."
    for columns in ("column-width:1px", "column-count:99", "columns:99"):
        assert _texts(_parse(f'<div style="{prefix}{columns}">{text}</div>')) == []
    body = f'<div style="{prefix}columns:3">{text}</div>'
    assert _texts(_parse(body)) == [text]
    assert _texts(_parse(f'<div style="width:100px">{body}</div>')) == []
    for gap, expected in ((0, [text]), (20, [])):
        style = f"width:120px;columns:3;{prefix}column-gap:{gap}px"
        assert _texts(_parse(f'<div style="{style}">{text}</div>')) == expected


def test_nested_columns_use_the_width_of_one_outer_column() -> None:
    text = "Draft figure was 12 million."
    body = f'<div style="columns:8">{text}</div>'
    assert _texts(_parse(body)) == [text]
    assert _texts(_parse(f'<div style="columns:8">{body}</div>')) == []
    assert _texts(_parse(f'<div style="columns:2">{body}</div>')) == [text]


@pytest.mark.parametrize(
    ("span", "shows"),
    [
        ("column-span:all", True),
        ("-webkit-column-span:all", True),
        ("column-span:all;column-span:none", False),
        ("column-span:all!important;column-span:none", True),
        ("column-span:all;width:80px", False),
    ],
)
def test_spanning_columns_have_the_whole_width_available(span: str, shows: bool) -> None:
    page = f'<div style="columns:8"><div style="{span};columns:3">Revenue grew.</div></div>'
    assert _texts(_parse(page)) == (["Revenue grew."] if shows else [])


def test_text_that_may_lie_over_other_text_is_not_cited() -> None:
    for low in (
        *("height:0", "height:5px", "max-height:0", "height:20px;height:0", "height:calc(0px)"),
        *("block-size:0", "height:0;height:bogus", "height:0!important;height:20px"),
        *("line-height:0", "line-height:20%", "line-height:3px", "font:10pt/0 Arial"),
        *("height:0;height:5foo", "height:0;height:none", "max-height:0;max-height:auto"),
        *("line-height:0;line-height:auto", "line-height:0;line-height:-2"),
    ):
        box = f'<div>Up</div><div style="{low}">Draft figure.</div>'
        assert _texts(_parse(f"{box}<div>Final figure.</div>")) == ["Up"], low
        assert _texts(_parse(f"<div>{box}</div><div><b>Final</b></div>")) == ["Up"], low
        # Nothing lies over it here.
        assert _texts(_parse(f"{box}<div>&nbsp;</div>")) == ["Up", "Draft figure."], low
    for high in (
        *("height:12pt", "height:0;height:20px", "height:0;min-height:20px", "min-height:0"),
        *("height:0;height:auto", "line-height:0;line-height:1", "line-height:0;font:10pt Arial"),
        *("height:50%", "line-height:100%", "height:0;height:auto!important;height:0"),
        "max-height:0;max-height:none",
        *("height:0;height:fit-content", "line-height:0;line-height:normal"),
    ):
        box = f'<div style="{high}">Figure.</div><div>Next.</div>'
        assert _texts(_parse(box)) == ["Figure.", "Next."], high
    lines = '<div style="line-height:0">Revenue was 10{}Costs were 20</div>'
    assert _texts(_parse(lines.format("<br>"))) == []
    assert _texts(_parse('<div style="line-height:0">' + "Revenue rose. " * 9 + "</div>")) == []
    # The lines of a block count, and not those that a part of one asks for.
    own = '<div style="line-height:0"><div style="line-height:1">One</div><div>Two</div></div>'
    assert _texts(_parse(own)) == ["One", "Two"]
    mark = '<div>Net income<sup style="line-height:0">1</sup> rose.</div><div>Next.</div>'
    assert _texts(_parse(mark)) == ["Net income 1 rose.", "Next."]
    empty = '<div style="height:0">&nbsp;</div><div style="line-height:0"><br></div><div>Up</div>'
    empty = f'<div style="height:1pt">\u200b</div>{empty}'
    assert _texts(_parse(empty)) == ["Up"]
    for hiding in ("display:none", "font-size:0", "visibility:hidden"):
        hidden = f'<div style="height:0;{hiding}">Draft</div><div>Up</div>'
        assert _texts(_parse(hidden)) == ["Up"]
    row = '<table><tr style="height:0"><td><div>One</div></td></tr></table><div>Up</div>'
    assert _texts(_parse(row))[-1] == "Up"


def test_reopened_symbol_font_does_not_make_a_bullet_citable() -> None:
    page = '<div><font face="Wingdings">\xd8</div><div>\xd8</div>'
    assert _texts(_parse(page)) == []
    assert _texts(_parse(page.replace("</div>", "</font></div>", 1))) == ["\xd8"]
    assert _texts(_parse(page.replace("<div>\xd8", '<div><font face="Arial">\xd8'))) == ["\xd8"]


def test_letters_that_a_font_shows_as_signs_are_no_text() -> None:
    long = f"font:{'0/' * 40000}"  # This takes no longer than any other page of its size.
    assert _texts(_parse(f"<div style='{long}'>Draft figure.</div><div>Up</div>")) == ["Up"]
    for font in (
        *("font-family:Wingdings", "font-family:'Wingdings 2',serif", "font:10pt Symbol"),
        *("font:bold 10pt/1.2 'Symbol'", "font-family:Webdings!important"),
    ):
        assert _texts(_parse(f'<div style="{font}">Draft figure.</div><div>Up</div>')) == ["Up"]
        assert _texts(_parse(f'<div><span style="{font}">\xd8</span></div><div>Up</div>')) == ["Up"]
        box = f'<div><span style="{font}">\xfe</span> Yes</div>'
        assert _texts(_parse(box)) == ["\xfe Yes"]
        inside = f'<div style="{font}"><span style="font-family:Arial">Results</span></div>'
        assert _texts(_parse(inside)) == ["Results"]
    assert _texts(_parse('<div><font face="Wingdings">\xd8</font></div>')) == []
    # A letter that a reader does not see makes no passage of a sign.
    bullet = '<div>{}<font face="Wingdings">\xd8</font>{}</div>'
    for unseen in ("<span hidden>page</span>", '<i style="opacity:0">page</i>'):
        assert _texts(_parse(bullet.format("", unseen))) == [], unseen
        assert _texts(_parse(bullet.format(unseen, ""))) == [], unseen
        assert _texts(_parse(bullet.format("", f"{unseen} Yes")))[-1] == "Yes", unseen
    # A browser takes another font for letters that such a font does not have.
    for word in (
        "\u043c\u043b\u043d",
        "\u0432\u044b\u0440\u0443\u0447\u043a\u0430 \u0438",
        "\u58f2\u4e0a",
    ):
        for page in (
            '<div style="font-family:Wingdings">{}</div>',
            '<div><font face="Webdings"></div><div>{}</div>',
        ):
            assert _texts(_parse(page.format(word))) == [word], page
            assert _texts(_parse(page.format(f"{word} 2020"))) == [], page
    for font in (  # The last one does not count.
        "font-family:Wingdings!important;font-family:Arial",
        *("font-family:Arial;font-family:var(--x,Wingdings)", "--x:Symbol;font-family:var(--x)"),
        *("font-family:Wingdings;font:bogus", "font-family:Wingdings;font-family:1"),
        *("font:9pt Wingdings;font:9pt", "font:9pt Wingdings!important;font:9pt Arial"),
    ):
        assert _texts(_parse(f'<div style="{font}">Draft figure.</div>')) == [], font
    for font in (
        "font-family:Arial!important;font-family:Wingdings",
        *(
            "font-family:Wingdings;font-family:var(--x,Arial)",
            "font-family:Webdings;font-family:var(--x)",
        ),
        "--x:Arial;font-family:Wingdings;font-family:var(--x)",
        *("font-family:Arial;/*font-family:Wingdings*/", "font-family:Arial;font:1 Wingdings"),
        *("font-family:Arial;font-family:Wingdings 2", "font-family:Wingdings;font:9pt Arial"),
    ):
        assert _texts(_parse(f'<div style="{font}">Results</div>')) == ["Results"], font
    for font in ("font-family:'Segoe UI Symbol'", "font:10pt Segoe UI Symbol", "font:9pt Arial"):
        assert _texts(_parse(f'<div style="{font}">Results</div>')) == ["Results"], font
    fallback = '<div style="font-family:Arial,Symbol">Results</div>'
    assert _texts(_parse(fallback)) == ["Results"]


def test_a_font_from_a_variable_set_around_it_is_not_known() -> None:
    family = '<div style="--x:Wingdings;font-family:{}">Draft figure.</div>'
    assert _texts(_parse(family.format("var(--x),serif"))) == []
    assert _texts(_parse(family.format("var(--y,var(--z,Wingdings))"))) == []
    assert _texts(_parse(family.format("Arial,var(--x)"))) == ["Draft figure."]
    named = family.replace("Wingdings", "Arial")
    assert _texts(_parse(named.format("var(--x),serif"))) == ["Draft figure."]
    missing = (
        '<div style="font-family:Wingdings"><div style="font-family:Arial,{}">Draft</div></div>'
    )
    assert _texts(_parse(missing.format("var(--missing)"))) == []
    assert _texts(_parse(missing.format("var(--missing,serif)"))) == ["Draft"]
    # A variable counts only in the element that sets it.
    user = '<div style="font-family:var(--x,Arial)">Shown.</div>'
    setter = '<div style="--x:Wingdings">{}</div>'
    assert _texts(_parse(setter.format("Up") + user)) == ["Up", "Shown."]
    assert _texts(_parse(setter.format(setter.format("Up")) + user)) == ["Up", "Shown."]
    assert _texts(_parse(setter.format(setter.format("Up") + user))) == ["Up"]
    assert _texts(_parse(setter.format(f"<b>{user}</b>"))) == []
    assert _texts(_parse(f'<b style="--x:Wingdings">Up<div></b>{user}</div>'))[-1] == "Shown."
    assert _texts(_parse(f'<b style="--x:Wingdings">{"<div>" * 12}</b>{user}')) == []
    # A part of a line opens again what ended with the block before. A block does not.
    ended = '<p><b style="--x:Wingdings">Up</p>'
    assert _texts(_parse(ended + user)) == ["Up", "Shown."]
    for tag in ("span", "i", "a", "img alt=''><span"):
        line = user.replace("div", tag, 1).replace("</div>", "")
        assert _texts(_parse(f"{ended}<div>{line}</div>")) == ["Up"], tag
    assert _texts(_parse(f'<body style="--x:Wingdings">{user}')) == []
    assert _texts(_parse(f'<p>Up</p><body style="--x:Wingdings"><p>Up</p>{user}')) == ["Up", "Up"]
    page = '<div style="--x:Symbol"><div style="font-family:var(--x)">Draft figure.</div></div>'
    assert _texts(_parse(page)) == []
    assert _texts(_parse(page.replace("var(--x)", "var(--y,Arial)"))) == ["Draft figure."]
    for style in (
        *("font-family:var(--x);--x:Symbol", "--x:var(--y);font-family:var(--x)"),
        *("--x:Symbol!important;--x:Arial;font-family:var(--x)", "--x:Webdings;font:9pt var(--x)"),
        "--x:Symbol;--X:Arial;font-family:var(--x)",
        f"--x:{'a ' * 600};font-family:Wingdings;font-family:var(--x)",
    ):
        assert _texts(_parse(f'<div style="{style}">Draft figure.</div>')) == [], style[:80]


def test_text_beside_signs_is_cited() -> None:
    page = '<div style="font-family:Wingdings"><font face="Arial">Results.</font>{}</div>'
    assert _texts(_parse(page.format("abcdef"))) == ["Results."]
    assert _texts(_parse(page.format("<b><span></b>abcdef"))) == ["Results."]
    # These letters are names of operators.
    for sign in ("\u211c", "\u2111", "\u2135"):
        assert _texts(_parse(f'<div style="font-family:Symbol">{sign}</div><p>Up</p>')) == ["Up"]


def test_a_part_that_goes_out_of_a_tiny_box_after_an_early_end_is_not_cited() -> None:
    page = '<div style="{}"><b style="display:block;{}"><div style="{}"></b>{}</div></div>'
    right = '<span style="float:right">Draft.</span>'
    for around, inner, style, text in (
        ("width:0", "width:90px", "", right),
        ("width:0", "width:90px", "float:right", "Draft."),
        ("height:0", "height:90px", "height:100%", '<i style="position:relative;top:0">Draft.</i>'),
    ):
        ended = _texts(_parse(page.format(around, inner, style, text)))
        plain = f'<div style="{around}"><div style="{style}">{text}</div></div>'
        assert ended == _texts(_parse(plain)), (around, style)
    assert _texts(_parse(page.format("width:0", "width:90px", "", right))) == []
    assert _texts(_parse(page.format("width:90px", "width:0", "", right))) == ["Draft."]


def test_a_part_that_goes_out_of_a_tiny_box_to_the_left_is_not_cited() -> None:
    box = '<div style="{}"><span style="{}">Draft.</span></div>'
    column, row = "display:flex;flex-direction:column", "display:flex"
    placed = "position:relative", "position:absolute;right:0"
    for around, style in (
        *((column, "align-self:flex-end"), ("", "float:right"), placed),
        ("", "display:flex;justify-content:flex-end"),
        (column, "align-self:inherit"),
        ("display:grid;grid-template-columns:0", "justify-self:end"),
        *(
            (f"display:grid;grid-template-columns:0;justify-items:start;place-items:{items}", "")
            for items in ("start legacy right", "start right legacy", "start end")
        ),
    ):
        assert _texts(_parse(box.format(f"{around};width:0", style))) == [], style
        # In a box that is only short, it stays on the page.
        for size in ("width:90px", "height:0", "width:90px;height:0"):
            if "columns" not in around:
                texts = _texts(_parse(box.format(f"{around};{size}", style)))
                assert texts == ["Draft."], (style, size)
    # An alignment that does not apply there, or not to the end, moves nothing.
    for around, style in (
        *(("", "float:left"), ("", "align-self:end"), ("", "justify-self:end")),
        *((row, "justify-self:end"), (row, "float:right"), (row, "align-self:end")),
        *(("display:grid", "justify-self:end"), (column, "justify-self:end")),
        (column, "align-self:flex-end;align-self:flex-start"),
        (column, "align-self:auto!important;align-self:flex-end"),
        *((f"{row};align-items:flex-end", ""), (f"{column};justify-content:end", "")),
        (f"{row};justify-content:end;justify-content:start", ""),
    ):
        assert _texts(_parse(box.format(f"{around};width:0", style))) == ["Draft."], (around, style)
    # A browser ignores what the property does not take.
    for around, ignored in (
        *(
            (f"{row};height:0;align-items:end", "auto"),
            (f"{row};height:0;align-items:end", "right"),
        ),
        *((f"{column};width:0;align-items:end", "left"), ("width:0", "space-between")),
        (f"{row};width:0;justify-content:end", "baseline"),
        (f"{row};width:0;place-content:end", "start auto"),
        (f"{row};height:0;align-items:end", "anchor-center"),  # Or it does the same.
        (f"{row};height:0;align-items:start;place-items:end right legacy", "left"),
        (f"{row};height:0;align-items:start;place-items:center legacy", "left"),
        (f"{row};height:0;align-items:start;place-items:end legacy right", "left"),
        (f"{row};height:0;align-items:start;place-items:center legacy right", "left"),
        (f"{row};height:0;align-items:start;place-items:center legacy center", "left"),
        (f"{row};height:0;align-items:first end", "left"),
    ):
        prop = around.split(";")[-1].split(":")[0]
        texts = _texts(_parse(box.format(f"{around};{prop}:{ignored}", "")))
        assert texts == (["Draft."] if prop == "width" else []), (around, ignored)
    reset = f"{row};width:0;justify-content:end;place-content:baseline"
    assert _texts(_parse(box.format(reset, ""))) == ["Draft."]
    kept = f"{column};width:0;align-items:start;align-items:right"
    assert _texts(_parse(box.format(kept, ""))) == ["Draft."]
    # In a short box, the other direction counts.
    for around, style, texts in (
        *((f"{row};justify-content:center", "", ["Draft."]), (f"{row};align-items:end", "", [])),
        *((f"{column};justify-content:end", "", []), (row, "align-self:flex-end", [])),
        *(
            ("display:grid;align-content:end", "", []),
            (f"{column};align-items:end", "", ["Draft."]),
        ),
        ("display:grid;place-content:start end", "", ["Draft."]),
        ("display:grid;place-content:end start", "", []),
        (f"{row};flex-wrap:wrap;align-content:end", "", []),
    ):
        assert _texts(_parse(box.format(f"{around};height:0", style))) == texts, (around, style)
    inner = (
        '<div style="width:0"><div style="width:90px"><b style="float:right">Seen.</b></div></div>'
    )
    assert _texts(_parse(inner)) == ["Seen."]
    inner = "width:90px;display:flex;justify-content:flex-end"
    assert _texts(_parse(box.format("width:0", inner))) == ["Draft."]
    # It may shrink as a part of such a box.
    assert _texts(_parse(box.format("display:flex;width:0", f"{inner};min-width:0"))) == []
    # One with a place of its own is placed from the box around it that has a position.
    right = '<span style="position:absolute;right:0">Draft.</span>'
    nested = f'<div style="position:relative;width:0"><div style="{{}}">{right}</div></div>'
    for place in ("", ";position:var(--p)", ";position:inherit", ";position:static"):
        assert _texts(_parse(nested.format(f"width:300px{place}"))) == [], place
    assert _texts(_parse(nested.format("width:300px;position:relative"))) == ["Draft."]
    # A box may be as low as the one around it.
    for outer, tied, texts in (
        *(("", "height:100%", []), ("", "height:inherit", []), (row, "", [])),
        *(("", "", ["Draft."]), ("", "height:90px", ["Draft."])),
    ):
        for own, style in ((f"{row};align-items:flex-end", ""), (row, "align-self:flex-end")):
            html = f'<div style="height:0;{outer}">{box.format(f"{own};{tied}", style)}</div>'
            assert _texts(_parse(html)) == texts, (outer, tied, style)
    # One that is not stretched, or has a height of its own, is not.
    ends = f"{row};align-items:flex-end"
    for outer, own, texts in (
        *((f"{row};align-items:flex-start", "", ["Draft."]), (f"{row};align-items:center", "", [])),
        *((row, "align-self:flex-start", ["Draft."]), (row, "align-self:auto", [])),
        (f"{row};align-items:flex-start", "align-self:stretch", []),
        (f"{row};align-items:flex-start", "height:100%", []),
        *(("", "height:1000px", ["Draft."]), ("", "height:1200px;height:inherit", [])),
        *(("", "height:inherit;height:1000px", ["Draft."]), ("", "min-height:100%", ["Draft."])),
    ):
        html = f'<div style="height:0;{outer}">{box.format(f"{ends};{own}", "")}</div>'
        assert _texts(_parse(html)) == texts, (outer, own)


@pytest.mark.parametrize("tag", ['<img style="width:1px">', "<embed>", '<input style="x:y">'])
def test_a_page_may_start_with_a_tag_that_never_closes(tag: str) -> None:
    assert _texts(parse_filing(f"{tag}<p>Text.</p>".encode())) == ["Text."]
    inside = f'<div>One <span style="display:block">and {tag} two.</span></div>'
    assert _texts(_parse(inside)) == ["One", "and two."]


@pytest.mark.parametrize(
    "root",
    [
        "<html hidden><body>",
        "<body style='display:none'>",
        "<body style='visibility:hidden'>",
        "<body><p>Before.</p><body hidden>",
    ],
)
def test_a_hidden_root_hides_the_whole_filing(root: str) -> None:
    filing = f"{root}<div>Secret</div><h1>Draft</h1><table><tr><td>Sum</td></tr></table></body>"
    parsed = parse_filing(filing.encode())
    assert _texts(parsed) == []
    assert _headings(parsed) == [ROOT_HEADING]


@pytest.mark.parametrize(
    "html",
    [
        "<div><b><i hidden>Draft</b>Secret</i></div>",
        '<section><div style="display:none"/><div>Secret</div></section>',
        "<div><details><summary>Review</summary>Draft</details></div>",
        "<dialog>Draft</dialog>",
        "<h1 hidden>Draft<h2></h2>",
        '<div>Seen<span style="visibility:hidden"/>Draft</div>',
        '<div><span style="display:none"><span/></span>Secret</div>',
        '<p style="visibility:hidden"><i style="visibility:visible;visibility:inherit">x</i></p>',
        "<h1 hidden>Draft</h2>",
    ],
)
def test_broken_or_closed_markup_shows_only_what_follows_it(html: str) -> None:
    parsed = _parse(html + "<p>Seen.</p>")
    assert [text for text in _texts(parsed) if text != "Seen"] == ["Seen."]
    assert _headings(parsed) == [ROOT_HEADING]


def test_a_heading_ends_the_unclosed_heading_before_it() -> None:
    parsed = _parse("<h1 hidden>Draft<h2>Results</h2><p>Seen.</p>")
    assert _headings(parsed) == [ROOT_HEADING, "Results"]
    assert _texts(parsed) == ["Seen."]


def test_an_element_can_reset_its_visibility_unless_a_parent_is_collapsed() -> None:
    child = '<i style="visibility:{}">Net</i>'
    hidden = '<p style="visibility:hidden">x' + child + "</p>"
    assert _texts(_parse(hidden.format("initial"))) == ["Net"]
    assert _texts(_parse(hidden.format("inherit"))) == []
    row = '<div style="display:table-row;visibility:collapse">' + child + "</div>"
    assert _texts(_parse(row.format("visible"))) == []


@pytest.mark.parametrize("zero", ["font-size:0", "font:0/0 a", "font-size:0pt"])
def test_text_with_its_own_size_shows_inside_a_size_of_zero(zero: str) -> None:
    """GoodRx and Basin set the size of a cell to zero and that of its text to 10pt."""
    cell = f'<td style="{zero}"><span style="font-size:10pt">Cash</span></td>'
    table = _parse(f"<table><tr>{cell}<td>5</td></tr></table>")
    assert _texts(table) == ["Cash 5"]
    inside = f'<div style="{zero}">Draft<span style="{{}}">Cash</span></div>'
    assert _texts(_parse(inside.format("font-size:10pt"))) == ["Cash"]
    for unset in (
        "font-size:calc(100%)",
        "font-size:0.5cap",
        "font-size:100%",
        "font-size:2em",
        "font-weight:bold",
        "visibility:visible",
    ):
        assert _texts(_parse(inside.format(unset))) == []
    assert _texts(_parse(inside.format("font-size:10pt;visibility:hidden"))) == []
    after = inside.format("font:100% / 12pt Arial")
    assert _texts(_parse(after)) == []
    root = (
        f'<!DOCTYPE html><body style="{zero}">Draft<p style="font-size:10pt">Cash</p><p>Draft</p>'
    )
    assert _texts(parse_filing(f"{root}<h1>Draft</h1></body>".encode())) == ["Cash"]


def test_a_table_does_not_inherit_a_font_size_of_zero_without_a_doctype() -> None:
    html = '<div style="font-size:0"><table><tr><td>Cash</td></tr></table></div>'
    assert _texts(parse_filing(html.encode())) == ["Cash"]
    assert _texts(parse_filing(f"<!DOCTYPE html>{html}".encode())) == []


def test_a_button_does_not_inherit_a_font_size_of_zero() -> None:
    html = '<div style="font-size:0"><button{}><p>Net revenue grew.</p></button></div>'
    for style, texts in (("", ["Net revenue grew."]), (' style="font-size:inherit"', [])):
        for doctype in ("", "<!DOCTYPE html>"):
            assert _texts(parse_filing((doctype + html.format(style)).encode())) == texts


def test_a_hidden_element_that_ends_early_hides_the_block_in_it_so_far() -> None:
    # A browser gives up after eight blocks, so that the text stays inside the hidden element.
    for blocks, texts in ((7, ["Up", "Later."]), (8, []), (9, [])):
        shown = '<div style="visibility:visible">Draft' + "<div>" * (blocks - 1)
        html = f'<b style="visibility:hidden">x{shown}</b>Up{"</div>" * blocks}<div>Later.</div>'
        assert _texts(_parse(html)) == texts, blocks
    for hiding, showing in (
        ("font-size:0", '<div style="font-size:12px">'),
        ("font-size:0", "<button>"),
        ("visibility:hidden", '<div style="visibility:visible">'),
    ):
        end = f"</{showing[1:].split(' ')[0].rstrip('>')}>"
        early = f'<div><b style="{hiding}">x{showing}Draft</b>Up{end}</div><div>Later.</div>'
        assert _texts(_parse(early)) == ["Up", "Later."], (hiding, showing)
        late = f'<div><b style="{hiding}">x{showing}Seen{end}</b></div>'
        assert _texts(_parse(late)) == ["Seen"], (hiding, showing)


def test_text_can_be_visible_in_an_invisible_body() -> None:
    html = '<body style="visibility:hidden">x<p style="visibility:visible">Cash</p>Draft</body>'
    assert _texts(parse_filing(html.encode())) == ["Cash"]


@pytest.mark.parametrize(
    "style",
    ["transform:matrix(1,0,0,1,0,0)", "left:-400pt", "color:transparent", "x:\\61", "x:(;y:1)"],
)
def test_a_doubtful_style_holds_back_new_passages_only(style: str) -> None:
    filing = "<h2>Results</h2><p>Net income</p>Prose<table><tr><td>Cash 42</td></tr></table>"
    parsed = parse_filing(f'<div style="{style}">{filing}</div>'.encode())
    assert _texts(parsed) == ["Cash 42", "Net income"]
    assert _headings(parsed) == [ROOT_HEADING, "Results"]


@pytest.mark.parametrize("late", ["font-size:0", "font-size:10pt"])
def test_a_late_body_tag_shows_nothing_that_is_hidden(late: str) -> None:
    hidden = '<div style="visibility:hidden;font-size:0">'
    assert _texts(_parse(f'{hidden}<body style="visibility:visible;{late}">Draft</div>')) == []


def test_a_table_that_sets_a_relative_size_keeps_the_zero_around_it() -> None:
    html = '<div style="font-size:0"><table style="font-size:100%"><tr><td>Draft</table></div>'
    assert _texts(parse_filing(html.encode())) == []


def test_a_hidden_column_group_ends_where_the_rows_begin() -> None:
    html = '<table><colgroup style="display:none"><col><tbody><tr><td>Cash</td></tr></table>'
    assert _texts(_parse(html)) == ["Cash"]


def test_a_declaration_that_a_browser_ignores_shows_nothing() -> None:
    inner = '<div style="visibility:visible !oops;font-size:10pt !oops">Draft</div>'
    for hidden in ("visibility:hidden", "font-size:0"):
        assert _texts(_parse(f'<div style="{hidden}">{inner}</div>')) == []


@pytest.mark.parametrize("size", ["10", "+10pt", "1vw", "1rem", "medium"])
def test_every_size_of_its_own_shows_text_without_a_doctype(size: str) -> None:
    html = f'<p style="font-size:0"><span style="font-size:{size}">Cash</span></p>'
    assert _texts(parse_filing(html.encode())) == ["Cash"]
    table = '<table style="mso-bidi-font-size:0"><tr><td>Debt</td></tr></table>'
    assert _texts(parse_filing(f'<div style="font-size:0">{table}</div>'.encode())) == ["Debt"]


def test_an_important_declaration_wins_whatever_follows() -> None:
    html = '<div style="visibility:hidden"><i style="{}!important;{}">Net</i></div>'
    visible, inherit = "visibility:visible", "visibility:inherit"
    assert _texts(_parse(html.format(visible, inherit))) == ["Net"]
    assert _texts(_parse(html.format(inherit, visible))) == []


def test_a_body_after_an_unclosed_head_still_hides() -> None:
    html = '<!DOCTYPE html><head><title>T</title><body style="visibility:hidden"><div>Draft</div>'
    assert _texts(parse_filing(html.encode())) == []


@pytest.mark.parametrize(
    "html",
    [
        *("<section>{}</section><section>{}</section>", "{}<hr>{}"),
        "<fieldset><legend>{}</legend>{}</fieldset>",
    ],
)
def test_every_block_is_its_own_passage(html: str) -> None:
    assert _texts(_parse(f"<div>{html.format('Sales', 'Costs')}</div>")) == ["Sales", "Costs"]


@pytest.mark.parametrize("hidden", ["visibility:hidden", "font-size:0"])
def test_a_reset_keeps_what_the_text_inherits(hidden: str) -> None:
    html = f'<div style="{hidden}"><p style="all:{{}}">Draft.</p></div>'
    for value in ("unset", "inherit", "revert", "revert-layer"):
        assert _texts(_parse(html.format(value))) == []
    assert _texts(_parse(html.format("initial"))) == ["Draft."]


@pytest.mark.parametrize(
    "style",
    ["opacity:0;opacity:calc(1)", "visibility:hidden;all:unset", "display:none;display:var(--d)"],
)
def test_a_last_value_that_cannot_be_told_removes_no_row(style: str) -> None:
    row = f'<table><tr style="{style}"><td>Cash</td></tr></table>'
    assert _texts(_parse(f'{row}<div style="{style}">Draft</div>')) == ["Cash"]


@pytest.mark.parametrize("size", ["calc(100% + 10pt)", "max(1em,10pt)", "1svw"])
def test_a_size_that_only_starts_from_the_one_around_it_is_its_own(size: str) -> None:
    cell = f'<td style="font-size:0"><i style="font-size:{size}">Cash</i></td>'
    assert _texts(_parse(f"<table><tr>{cell}<td>42</td></tr></table>")) == ["Cash 42"]


@pytest.mark.parametrize(
    ("doctype", "texts"),
    [
        ('html PUBLIC "-//W3C//DTD HTML 4.01 Transitional//EN"', ["Cash"]),
        ('html PUBLIC "-//W3C//DTD HTML 3.2 Final//EN"', ["Cash"]),
        ('html PUBLIC "-//W3C//DTD HTML 4.01//EN" "http://www.w3.org/TR/html4/strict.dtd"', []),
        ('html PUBLIC "-//W3C//DTD HTML 4.01 Transitional//EN" "http://x"', []),
        ('html PUBLIC "HTML"', ["Cash"]),
        ('html PUBLIC "HTML 5"', []),
        ('html PUBLIC "HTML\n"', []),
        ('html PUBLIC "-//W3O//DTD W3 HTML Strict 3.0//EN//\n"', []),
        ('html PUBLIC "-/W3C/DTD HTML 4.0 Transitional/EN\n"', []),
        ('html PUBLIC "-//W3O//DTD W3 HTML Strict 3.0//EN//"', ["Cash"]),
        ('html PUBLIC "-/W3C/DTD HTML 4.0 Transitional/EN"', ["Cash"]),
        ("html PUBLIC \"-//O'Reilly and Associates//DTD HTML 2.0//EN\" 'x'", ["Cash"]),
        ('html PUBLIC "-//Microsoft//DTD Internet Explorer 3.0 Tables//EN"', ["Cash"]),
        ('html PUBLIC "-//IETF//DTD HTML Strict Level 2//EN"', ["Cash"]),
        ('html PUBLIC "-//IETF//DTD Other//EN"', []),
        (
            'html SYSTEM "http://www.ibm.com/data/dtd/v11/ibmxhtml1-transitional.dtd"',
            ["Cash"],
        ),
        ('html SYSTEM "about:legacy-compat"', []),
        ("html PUBLIC", ["Cash"]),
        ("html x", ["Cash"]),
    ],
)
def test_an_old_doctype_is_none(doctype: str, texts: list[str]) -> None:
    html = '<div style="font-size:0"><table><tr><td>Cash</td></tr></table></div>'
    assert _texts(parse_filing(f"<!DOCTYPE {doctype}>{html}".encode())) == texts


@pytest.mark.parametrize(
    ("before", "texts"),
    [
        *((" \n<!-- x -->", []), ("\ufeff", []), ("<?xml version='1.0'?>", []), ("&#32;", [])),
        *(("Exhibit 99.1 ", ["Cash"]), ("&nbsp;", ["Cash"]), ("</p>", ["Cash"])),
        *(("<p></p>", ["Cash"]), ("<meta>", ["Cash"]), ("\ufeff ", []), ("\ufeff\ufeff", ["Cash"])),
        *((" \ufeff", ["Cash"]), ("&#xfeff;", ["Cash"]), ("\ufeff&#xfeff;", ["Cash"])),
        *(('<!DOCTYPE html PUBLIC "HTML">', ["Cash"]), ("<!DOCTYPE html>", [])),
    ],
)
def test_only_a_doctype_at_the_start_counts(before: str, texts: list[str]) -> None:
    html = '<div style="font-size:0"><table><tr><td>Cash</td></tr></table></div>'
    found = _texts(parse_filing(f"{before}<!DOCTYPE html>{html}".encode()))
    assert [text for text in found if text != "Exhibit 99.1"] == texts
    if texts == []:  # Nor does a later one.
        old = '<!DOCTYPE html PUBLIC "HTML">'
        assert _texts(parse_filing(f"{before}<!DOCTYPE html>{old}{html}".encode())) == []


def test_a_size_without_a_unit_is_in_pixels_where_there_is_no_doctype() -> None:
    def texts(style: str, doctype: str = "") -> list[str]:
        html = f'{doctype}<div style="{style}">Text.</div><p>Seen.</p>'
        return _texts(parse_filing(html.encode()))

    for style in ("height:1;overflow:hidden", "max-width:2;overflow:hidden", "font-size:1000"):
        assert texts(style) == ["Seen."]
        # Elsewhere a browser ignores such a size.
        assert texts(style, "<!DOCTYPE html>") == ["Text.", "Seen."]
    for style in ("font-size:64", "height:20;overflow:hidden", "line-height:1;overflow:hidden"):
        assert texts(style) == ["Text.", "Seen."]


def test_white_text_shows_on_the_background_around_it() -> None:
    white = '<div style="color:white">Results</div>'
    for around in ('div style="background:navy"', 'div style="background-color:#002060ff"'):
        assert _texts(_parse(f"<{around}>{white}</div>{white}")) == ["Results"]
    for inner in ("background:white", "background:white none", "background:#FFF repeat"):
        nested = f'<div style="background:navy"><div style="{inner};color:white">Draft</div></div>'
        assert _texts(_parse(nested)) == []
    # The color is inherited, so a background inside can hide the text too.
    around = '<div style="background:navy;color:white">Title<div style="{}">Draft</div></div>'
    for inner in ("background:white", "background:white;color:inherit"):
        assert _texts(_parse(around.format(inner))) == ["Title"]
    for inner in ("background:white;color:black", "background:teal", "color:#FF0000"):
        assert _texts(_parse(around.format(inner))) == ["Title", "Draft"]
    inside = '<div style="background:black"><font color="white">Up</font></div>'
    assert _texts(_parse(inside)) == ["Up"]
    navy = '<div style="color:white;background:navy">Up {} on</div>'
    assert _texts(_parse(navy.format('<span style="background:white">999</span>'))) == ["Up", "on"]
    # Browsers give these a light background and black text, whatever is around them.
    for tag in ("button", "dialog open"):
        own = (
            f'<div style="background:navy;color:white"><{tag} style="{{}}">Draft</{tag[:6]}></div>'
        )
        for css in (
            *("", ";background:foo", ";background:none;background-color:revert"),
            *(";background-image:none", ";background:none;all:revert"),
        ):
            assert _texts(_parse(own.format(f"position:static;color:white{css}"))) == [], css
        for css in (
            *("", "color:black", "color:white;background:navy", "color:white;background:none"),
            *("color:white;background:transparent", "color:white;background-color:transparent"),
            "color:white;background:none!important;background-color:revert",
        ):
            assert _texts(_parse(own.format(css))) == ["Draft"], css
    clear = '<div style="background:navy"><div style="background:none repeat">{}</div></div>'
    assert _texts(_parse(clear.format(white))) == ["Results"]
    # A browser ignores a background that is not valid.
    for paper in (
        *("black red", "black foo", "black, none", "black inherit", "transparent black"),
        *(
            "black 'a.png'",
            "black repeat-x repeat",
            "black left left",
            "black / auto",
            "0 black 0",
            "black 5",
            "black 1.2.3px 0",
            "black .px",
            "black repeat-x space",
            "black content-box",
            "black border-box content-box",
            "black;background-clip:content-box",
            "black;background-clip:content-box!important;background-clip:border-box",
            "black content-box;background:black bogus",
            "black;background-clip:content-box;--background-clip:border-box",
            "black center / cover center",
            "black left center top",
            "black 5px left",
            "fixed black fixed",
        ),
    ):
        assert _texts(_parse(f'<div style="background:{paper}">{white}</div>')) == []
    for paper in ("black", "#000", "none black"):
        assert _texts(_parse(f'<div style="background-image:{paper}">{white}</div>')) == []
    for paper in ("#000 red", "#000 none", "rgb(0,0,0) #000"):
        assert _texts(_parse(f'<div style="background-color:{paper}">{white}</div>')) == []
    for paper in (
        *("black none", "none black", "black 0% 0%", "black none repeat scroll 0% 0% / auto"),
        *("black url(a.png) repeat-x", "url(a.png) black"),
        *("rgb(0, 0, 0) no-repeat center top", "#000 left / cover", "none repeat 0 0 black"),
        *("#123456 center no-repeat", "center black no-repeat", "black repeat space"),
        "black content-box border-box",
        "black;background-clip:content-box;background-clip:border-box",
        *("navy content-box;background:black", "navy content-box;background:black no-repeat"),
        "black;background-clip:border-box!important;background-clip:content-box",
        *("black left 5px top 5px / cover fixed", "black -5px 0", "black bottom right"),
        *("no-repeat center / 5px auto black", "black padding-box", "black .5px 1.5em/contain"),
    ):
        assert _texts(_parse(f'<div style="background:{paper}">{white}</div>')) == ["Results"]
    # Browsers give a <mark> black letters on yellow.
    mark = '<div style="background:navy;color:white">On <mark style="{}">Up</mark></div>'
    for style in ("", "color:navy", "background:none;color:white", "background:navy;color:yellow"):
        assert _texts(_parse(mark.format(style))) == ["On Up"]
    for style in ("color:yellow", "background:bogus;color:yellow", "display:contents;color:navy"):
        assert _texts(_parse(mark.format(style))) == ["On"]
    ended = f'<div><b style="background:navy"><i>x</i></b>{white}</div>'
    assert "Results" not in _texts(_parse(ended))


def test_color_attributes_may_leave_out_the_number_sign() -> None:
    for white in ("#FFFFFF", "ffffff", "White"):
        assert _texts(_parse(f'<div><font color="{white}">Draft</font></div>')) == []
        page = f'<body bgcolor="{white}"><div style="color:white">Draft</div>'
        assert _texts(parse_filing(f"{page}<p>Seen.</p>".encode())) == ["Seen."]
    # Without the sign, each of three digits is a whole channel: "fff" is almost black.
    for page in ('<body bgcolor="fff"><div>', '<body bgcolor="000"><div><font color="fff">'):
        assert _texts(parse_filing(f"{page}Draft</div><p>Seen.</p>".encode())) == ["Seen."]
    assert _texts(_parse('<div><font color="fff">Up</font></div>')) == ["Up"]
    up = '<div><font color="ffffff">Up</font></div>'
    assert _texts(parse_filing(f'<body bgcolor="002060">{up}'.encode())) == ["Up"]
    # Browsers do not read bgcolor on a <div>.
    assert _texts(_parse(f'<div bgcolor="002060">{up}</div>')) == []


def test_an_unusual_color_attribute_is_doubtful() -> None:
    for color in ("fffffff", "chucknorris", "rgb(1,2,3)"):
        assert _texts(_parse(f'<div><font color="{color}">Draft</font></div>')) == []


def test_a_background_that_ends_early_ends_inside_the_blocks_in_it() -> None:
    html = '<b style="background:navy"><div style="color:red">Up</b><i> On</i></div>'
    assert _texts(_parse(f"<div>{html}</div>")) == ["Up On"]
    # The background of a line does not lie behind the blocks in it.
    assert _texts(_parse(f"<div>{html.replace('red', 'white')}</div>")) == []


@pytest.mark.parametrize("display", ["initial", "unset", "inline", "contents", "block"])
def test_a_dark_page_is_dark_whatever_its_display_is(display: str) -> None:
    page = (
        '<!DOCTYPE html><html style="{}"><body {}><div style="color:white">Up</div></body></html>'
    )
    dark = f"display:{display};background:navy"
    assert _texts(parse_filing(page.format(dark, "").encode())) == ["Up"]
    up = [] if display == "contents" else ["Up"]
    for body in (f'style="{dark}"', f'style="display:{display}" bgcolor="navy"'):
        assert _texts(parse_filing(page.format("", body).encode())) == up
        assert _texts(parse_filing(page.format("background:none", body).encode())) == up
    # Then the background of a body in a line does not lie behind the blocks in it.
    light = page.format("background:white", f'style="{dark}"').encode()
    assert _texts(parse_filing(light)) == (["Up"] if display == "block" else [])


def test_a_root_without_a_box_has_one_all_the_same() -> None:
    page = '<!DOCTYPE html><html style="display:contents;{}"><body><div>Draft</div><p>Draft</p>'
    assert _texts(parse_filing(page.format("background:#000").encode())) == ["Draft"]
    assert _texts(parse_filing(page.format("opacity:0").encode())) == []


def test_an_element_without_a_box_fades_nothing_inside_it() -> None:
    html = '<div style="display:contents;{}"><div>Up</div></div>'
    for style in ("opacity:0", "opacity:0.01"):
        assert _texts(_parse(html.format(style))) == ["Up"]
    assert _texts(_parse(html.format("zoom:0.01"))) == []
    for style in (
        *("margin-left:-100px", "height:0;overflow:hidden", "position:absolute;left:-999px"),
        *("clip-path:inset(100%)", "transform:scale(0)", "width:0;overflow:hidden", "filter:none"),
        "-webkit-mask-image:none;mask:none;background-clip:text",
    ):
        assert _texts(_parse(html.format(style))) == ["Up"]
    # What is inside it inherits these.
    for style in (
        *("text-indent:-1000px", "text-indent:-1000px;margin-left:1000px", "font-size:0"),
        *("visibility:hidden", "color:white", "-webkit-text-fill-color:white"),
    ):
        assert _texts(_parse(html.format(style))) == []


@pytest.mark.parametrize(
    ("display", "splits"),
    [
        *(("flow block", True), ("block flow", True), ("flow", True), ("ruby block", True)),
        *(("-webkit-box", True), ("-webkit-flex", True), ("list-item flow", True)),
        *(("flow-root inline", False), ("inline flow-root", False), ("ruby", False)),
        *(("list-item inline", False), ("-webkit-inline-flex", False)),
    ],
)
def test_the_order_of_display_keywords_does_not_matter(display: str, splits: bool) -> None:
    parsed = _parse(f'<div>Intro <span style="display:{display}">Up</span> on</div>')
    assert _texts(parsed) == (["Intro", "Up", "on"] if splits else ["Intro Up on"])


def test_a_color_that_a_browser_ignores_tells_no_text_from_its_background() -> None:
    html = '<div style="color:white"><div style="color:{}">Up</div></div>'
    for color in (
        *("rgb(0 0 0)", "rgb(0,0,0)", "rgb(0%, 0%, 0%)", "rgb(0% 0 0)", "rgba(0,0,0,.9)"),
        *("rgb(0 0 0 / 90%)", "hsl(0 0% 0%)", "hsl(0deg,0%,0%)", "hsl(0 0 0)", "rgb(+0 1e1 0)"),
        *("rgb( 0, 0, 0 )", "rgba( 0 0 0 / 90% )", "hsl( 0 0% 0% )"),
    ):
        assert _texts(_parse(html.format(color))) == ["Up"]
    for color in (
        *("rgb(0deg,0deg,0deg)", "rgb(0%,0,0)", "rgb(0,0,0/90%)", "rgb(0 0 0 .9)", "rgb(0,0)"),
        *("rgb(0px 0 0)", "hsl(0,0,0)", "hsl(0%,0%,0%)", "hsl(0 0deg 0)", "rgb(0 0, 0)"),
        *("rgb(0,0,0,)", "rgb(0 0 0 /)", "rgb(0.5.5 0 0)"),
    ):
        assert _texts(_parse(html.format(color))) == []


def test_many_nested_backgrounds_leave_the_one_behind_a_box_unknown() -> None:
    spans = "".join(f'<span style="background:rgb(9,{i},99)">' for i in range(0, 250, 10))
    assert _texts(_parse(f"<div>{spans}<div>Draft</div></div><p>Up</p>")) == ["Up"]


@pytest.mark.parametrize(
    ("html", "texts"),
    [
        ('<div style="display:contents;background:navy;color:white">Draft</div>', []),
        ('<span style="background:navy"><div style="color:white">Draft</div></span>', []),
        (
            '<span style="background:navy"><u><p>x</p><div style="color:white">Draft</div></u>',
            ["x"],
        ),
        ('<div style="height:1px;background:navy;color:white">Draft</div>', []),
        (
            'Income was <span style="display:contents;background:navy;color:white">Draft</span> on',
            ["Income was", "on"],
        ),
        *(
            (
                f'<div style="display:flex">{around}<b style="display:inline;background:navy">'
                '<div style="color:white">Up</div></b></div></div>',
                ["Up"],
            )
            for around in ("<div>", '<div style="display:contents">')[1:]
        ),
        *(
            (
                '<span style="background:navy">'
                f'<u style="display:{inline};color:white">Up</u></span>',
                ["Up"],
            )
            for inline in ("initial", "unset")
        ),
        (
            '<div style="width:400px;height:200px;aspect-ratio:2/1;background:navy;color:white">'
            "Up</div>",
            ["Up"],
        ),
        ('<div style="aspect-ratio:99/1;background:navy;color:white">Draft</div>', []),
        ('<span style="background:navy;color:white">Up</span>', ["Up"]),
        ('<span style="background:navy"><u style="color:white">Up</u></span>', ["Up"]),
        (
            '<div style="background:navy"><span><div style="color:white">Up</div></span></div>',
            ["Up"],
        ),
    ],
)
def test_a_background_counts_only_where_it_is_painted(html: str, texts: list[str]) -> None:
    assert _texts(_parse(f"<div>{html}</div>")) == texts


def test_visible_formatting_left_open_does_not_keep_a_hidden_item_open() -> None:
    items = '<li hidden>Draft<b style="font-size:12pt"><li><p>Shown</p>'
    assert _texts(_parse(f"<ul>{items}</ul><p>After</p>")) == ["Shown", "After"]


def test_a_table_stays_in_a_hidden_paragraph_without_a_doctype() -> None:
    html = '<p style="display:none"><table><tr><td><p>Draft 12</p></td></tr></table></p><p>Up.</p>'
    assert _texts(parse_filing(html.encode())) == ["Up."]
    assert "Draft 12" in _texts(parse_filing(f"<!DOCTYPE html>{html}".encode()))


@pytest.mark.parametrize(
    ("html", "texts"),
    [
        # The end of a form leaves the blocks inside it open.
        ("<form><div hidden>Draft</form> 999</div><div>Up</div>", ["Up"]),
        # They are still inside it.
        ("<form hidden>Draft<div>Draft</form> 999</div>Up", ["Up"]),
        ("<form hidden>Draft<b>Draft</form> 999</b><div>Up</div>", ["Up"]),
        ("<form><ul><li hidden>Draft</form> 999</ul>Up", ["Up"]),
        # A form inside another is ignored, even after a block ended the first.
        ("<form><form hidden>Up</form>", ["Up"]),
        ("<div><form></div></form><form hidden>Draft</form><div>Up</div>", ["Up"]),
        ("<template><form></template><form hidden>Draft</form><div>Up</div>", ["Up"]),
        (
            "<template><table><form></form></table></template><form hidden>Draft</form>"
            "<div>Up</div>",
            ["Up"],
        ),
        ("<noscript><p hidden>Draft</p></noscript><p>Up</p>", ["Up"]),
        (
            '<div style="font-size:0"><form><b style="font-size:9pt">Up</form></b>999</div>',
            ["Up"],
        ),
        (
            "<form hidden><table><tr><td></form></td></tr></table></form>Draft</div>",
            [],
        ),
        # No tag in a button ends a paragraph around it, and no button holds another.
        ("<p hidden>Draft<button><div>999</div></button></p><div>Up</div>", ["Up"]),
        ("<div><button hidden>Draft<button>Up</button></div>", ["Up"]),
        # Outside a table, its parts are ignored.
        ("<div hidden>Draft<tr></tr> 999</div><div>Up</div>", ["Up"]),
        ("<td hidden>Up</td><div>On</div>", ["Up", "On"]),
        # A browser reads these as text.
        *(
            (f"<div hidden>Draft<{tag}></div></{tag}> 999</div><div>Up</div>", ["Up"])
            for tag in ("noscript", "textarea", "xmp")
        ),
        ("<div hidden>Draft<plaintext></div></plaintext> 999", []),
        # A slash does not end one of them.
        *(
            (f"<div><{tag}/></div><div>Draft</div></{tag}><div>Up</div>", ["Up"])
            for tag in ("script", "title")
        ),
        # In a drawing or a formula it does, except where that holds HTML.
        *(
            (f"<{drawing}><title/></{drawing}><p>Up</p>{_ROW}", ["Cash 12", "Up"])
            for drawing in ("svg", "math", "svg><g", "math><mrow")
        ),
        (f"<svg/><p>Up</p>{_ROW}", ["Cash 12", "Up"]),
        ("<svg><desc><title/></svg><p>Draft</p></title></desc></svg><p>Up</p>", ["Up"]),
        ("<math><mi><title/></math><p>Draft</p></title></mi></math><p>Up</p>", ["Up"]),
        (
            '<math hidden><annotation-xml encoding="Text/HTML"><p>Draft</p></math><p>Up</p>',
            ["Up"],
        ),
        ("<math hidden><annotation-xml><p>Up</p>", ["Up"]),
        (
            "<math hidden><annotation-xml encoding='application/xhtml+xml'>"
            f"<p>Draft</p>{_ROW}</annotation-xml></math><p>Up</p>",
            ["Up"],
        ),
        ('<svg><font color="red" hidden/><p>Draft</p></font></svg><p>Up</p>', ["Up"]),
        # Any of these ends the drawing.
        ("<svg><p>Up</p><title/><p>Draft</p></title><p>On</p>", ["Up", "On"]),
        ('<svg style="display:none"><p>Up</p></svg>', ["Up"]),
        # So they open no table and no heading either.
        ("<noscript><table><tr><td>Draft</noscript><div>Up</div>", ["Up"]),
        ("<noscript><h2>Draft</noscript><div>Up</div>", ["Up"]),
        ("<table><tr><td>Up<noscript></table></noscript></td></tr></table>", ["Up"]),
    ],
)
def test_tags_end_and_open_elements_as_in_a_browser(html: str, texts: list[str]) -> None:
    assert _texts(_parse(html)) == texts


def test_a_table_directly_inside_a_hidden_one_ends_it() -> None:
    cash = "<table><tr><td>Cash 12</td></tr></table>"
    parsed = _parse(f"<table hidden><tr><td>Draft</td></tr>{cash}<p>Later.</p>")
    assert _texts(parsed) == ["Cash 12", "Later."]
    within = _parse(f"<table hidden><tr><td>Draft{cash}</td></tr></table><p>Later.</p>")
    assert _texts(within) == ["Later."]


def test_a_table_directly_inside_another_leaves_no_table_open() -> None:
    parsed = _parse(
        "<table><tr><td>A</td></tr><table><tr><td>Cash 12</td></tr></table>"
        "<div>Revenue grew.</div>"
    )
    assert _texts(parsed) == ["A", "Cash 12", "Revenue grew."]
    assert [table.rows for table in parsed.tables] == [(("A",),), (("Cash 12",),)]


@pytest.mark.parametrize(
    ("html", "texts"),
    [
        ('<div style="overflow:hidden"><div style="height:0">Draft</div></div>', []),
        ('<div style="height:0"><div style="overflow:hidden;height:100%">Draft</div></div>', []),
        ('<div style="overflow:hidden">Up</div><div style="height:0">On</div>', ["Up", "On"]),
        (
            '<div style="overflow:hidden"><div style="padding-left:7pt;text-indent:-7pt">Up</div>'
            "</div>",
            ["Up"],
        ),
        (
            '<div style="overflow:hidden;height:11in;width:8in;max-height:100%">'
            '<div style="height:0">Draft</div></div>',
            [],
        ),
        (
            '<div style="overflow:hidden;height:11in;width:50vw"><div style="height:0">Draft</div>'
            "</div>",
            [],
        ),
        (
            '<div style="display:flex"><div style="flex:0 0 0px;overflow:hidden">Draft</div></div>',
            [],
        ),
        ('<div style="flex:0 0 0;overflow:hidden">Draft</div>', []),
        ('<div style="flex-basis:0;overflow:hidden">Draft</div>', []),
        ('<div style="flex:1;overflow:hidden">Up</div>', ["Up"]),
        ('<div style="flex:1 1 0px;overflow:hidden">Up</div>', ["Up"]),
        ('<div style="flex-basis:0;flex-grow:1;overflow:hidden">Up</div>', ["Up"]),
        ('<div style="flex:none;overflow:hidden">Up</div>', ["Up"]),
        ('<div style="flex:0 0 auto;overflow:hidden">Up</div>', ["Up"]),
        ('<div style="flex:0 1 auto;overflow:hidden">Up</div>', ["Up"]),
        ('<div style="flex:0 0 min-content;overflow:hidden">Up</div>', ["Up"]),
        ('<div style="flex:0 0 0px;flex:1 bad;overflow:hidden">Draft</div>', []),
        ('<div style="flex-basis:0;flex:1 1 1 1;overflow:hidden">Draft</div>', []),
        ('<div style="flex-basis:0;flex:1 1 1;overflow:hidden">Draft</div>', []),
        ('<div style="flex-basis:0;flex:auto auto;overflow:hidden">Draft</div>', []),
        ('<div style="flex-basis:0;flex:1 0px 1;overflow:hidden">Draft</div>', []),
        ('<div style="flex-basis:0;flex:1 -1;overflow:hidden">Draft</div>', []),
        ('<div style="flex:0px 1 1;overflow:hidden">Up</div>', ["Up"]),
        ('<div style="flex:0 0 0px!important;flex:1;overflow:hidden">Draft</div>', []),
        ('<div style="flex-basis:0;flex-grow:var(--x);overflow:hidden">Draft</div>', []),
        # Such columns share the page.
        *(
            (
                f'<div style="display:grid;grid-template-columns:{size} 1fr;overflow:hidden">'
                "<div>Up</div><div>On</div></div>",
                texts,
            )
            for size, texts in (
                *(("1fr", ["Up", "On"]), ("0fr", []), ("99fr", []), ("3fr", ["Up", "On"])),
                *(("100%", []), ("auto", []), ("600px", []), ("[a]", [])),
            )
        ),
        # A box with a size of its own does not shrink around the one inside.
        (
            '<div style="overflow:hidden;height:11in;width:8in"><span style="width:1pt">Up</span>'
            "</div>",
            ["Up"],
        ),
        (
            '<div style="overflow:hidden"><table><tr><td style="width:1%">Cash</td></tr></table>'
            "Up</div>",
            ["Cash", "Up"],
        ),
    ],
)
def test_a_tiny_box_in_one_that_clips_is_doubtful(html: str, texts: list[str]) -> None:
    assert _texts(_parse(html)) == texts


def test_a_share_of_a_grid_may_be_small_next_to_one_that_another_rule_sets() -> None:
    html = '<div style="display:grid;overflow:hidden;height:9in;width:6in;{}"><div>Up</div></div>'
    for style in (
        "grid-template-rows:9999fr;grid-auto-rows:1fr",
        "grid-template-columns:100%;grid-auto-columns:1fr;grid-auto-flow:column",
        "grid-template-columns:100%;grid-auto-columns:1fr;grid-auto-flow:var(--f)",
        "grid-template:9999fr/1fr;grid-auto-rows:1fr",
        *("grid-auto-columns:0 1fr", "grid-auto-columns:100px 0"),
        "grid-template-rows:0.01fr",
    ):
        assert _texts(_parse(html.format(style))) == [], style
    unused = "grid-template-columns:1fr 1fr;grid-auto-columns:100% 1fr"
    for style in (
        *("grid-template-columns:12fr 12fr", "grid-template-columns:.4fr .4fr"),
        *("grid-template-rows:1fr 2fr", "grid-template-columns:1fr 1fr;grid-auto-rows:1fr"),
        *(unused, "grid-template-columns:1fr;grid-auto-columns:0;grid-auto-flow:row dense"),
        "grid-template-rows:1fr;grid-auto-rows:0;grid-auto-flow:column",
    ):
        assert _texts(_parse(html.format(style))) == ["Up"], style
    # It is not sure that the template counts.
    for rest in (
        *("grid-template-columns:none", "grid-template-columns:1fr bogus", "grid-auto-flow:column"),
        *("grid-template-areas:'a b c'", "grid-template:none", "grid-auto-columns:0"),
    ):
        columns = "grid-template-columns:1fr 1fr;grid-auto-columns:0"
        assert _texts(_parse(html.format(f"{columns};{rest}"))) == (
            ["Up"] if rest == "grid-auto-columns:0" else []
        ), rest
    for style in (
        "grid-template-columns:1fr bogus;grid-auto-columns:0",
        "grid-auto-columns:1fr;grid-auto-columns:0",
        "grid-template-rows:1fr;grid-auto-rows:0;grid-auto-flow:column column",
    ):
        assert _texts(_parse(html.format(style))) == [], style
    # A cell that fits the template adds no column, even if it clips what it holds.
    beside = '<div style="grid-column:1;overflow:hidden">On</div>'
    apart = html.replace("overflow:hidden;", "").replace("</div></div>", f"</div>{beside}</div>")
    parsed = _parse(apart.format("grid-template-columns:1fr;grid-auto-columns:0"))
    assert _texts(parsed) == ["Up", "On"]
    # A column that the grid adds for one cell may be where another one ends up.
    first = '<div style="{}">Up</div><div style="{}">On</div>'.format
    grid = "<div style='display:grid;grid-template-columns:1fr 1fr;grid-auto-columns:0'>{}</div>"
    for edge in ("overflow:hidden", "background:#ddd"):
        for lines in (
            *("-4", "3", "2/4", "x", "0", "span 3", "-1", "2/span 2", "auto/1", "auto/-3"),
            *("span 2/2", "span 2/-2", "1;grid-column:3", "var(--c)", "-2/span 2"),
        ):
            for cells in ((edge, f"grid-column:{lines}"), (f"grid-column:{lines}", edge)):
                assert _texts(_parse(grid.format(first(*cells)))) == [], (edge, lines)
        for lines in (
            *(
                "1",
                "2",
                "-3",
                "1/3",
                "1/-1",
                "-2",
                "-3/-1",
                "span 2",
                "1/span 2",
                "auto/-1",
                "auto",
            ),
            *("span 2/3", "span 2/-1", "2/2", "-3/span 2"),
        ):
            cells = grid.format(first(edge, f"grid-column:{lines}"))
            assert _texts(_parse(cells)) == ["Up", "On"], (edge, lines)
    # The text of a cell may go on beyond the background of the grid, or of one around it.
    cells = grid.format(first("grid-column:3", ""))
    colored = cells.replace("display:grid", "display:grid;background:#ddd")
    for painted in (colored, f'<div style="background:#ddd">{cells}</div>'):
        assert _texts(_parse(painted)) == []
    page = f'<body bgcolor="#eeeeee">{cells}'
    assert _texts(parse_filing(page.encode())) == ["Up", "On"]
    framed = f'<html style="background:#ddd">{page}'  # Here <body> is a box on the page.
    assert _texts(parse_filing(framed.encode())) == []
    # More backgrounds than are kept apart make the text doubtful.
    many = ";".join(f"background:#{shade:06x}" for shade in range(1, 40))
    assert _texts(_parse(grid.format(first(f"grid-column:3;{many}", "")))) == []
    # A cell may ask for a column that the template does not have.
    placed = html.replace("<div>Up", '<div style="grid-column:3">Up')
    assert _texts(_parse(placed.format(unused))) == []
    unclipped = placed.replace("overflow:hidden", "").format(unused)
    assert _texts(_parse(unclipped)) == ["Up"]
    inner = '<div style="overflow:hidden">Up</div>'
    assert _texts(_parse(unclipped.replace("Up", inner))) == []
    assert _texts(_parse(unclipped.replace("grid-column:3", "grid-column:3;overflow:hidden"))) == []
    assert _texts(_parse(placed.format("grid-template-columns:1fr 1fr 1fr"))) == ["Up"]


def test_an_element_that_ends_at_once_looks_for_no_end_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    searches = []

    class Counted:
        def search(self, source: str, start: int) -> None:
            searches.append(start)

    for tag in ("title", "script"):
        monkeypatch.setitem(parser_module._TEXT_ENDS, tag, Counted())
    drawing = f"<svg>{'<title/><script/>' * 50}</svg>"
    assert _texts(_parse(f"{drawing}<p>Up</p>")) == ["Up"]
    assert searches == []


def test_an_element_after_a_list_marker_does_not_copy_the_long_text_before_it() -> None:
    parser = parser_module._FilingHTMLParser()
    parser.feed(f"<div>{'word ' * 400_000}</div>\u2022<b>")
    tracemalloc.start()
    try:
        parser.feed('<b style="float:left"></b>' * 50)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 1_000_000  # Of the two million characters.


@pytest.mark.parametrize(
    "tag",
    [
        f'<b style="{"".join(f"color:#{color:06x};" for color in range(50_000))}">',
        f'<b style="{"".join(f"background-color:#{color:06x};" for color in range(50_000))}">',
        f"<b {' '.join(f'a{number}' for number in range(50_000))}>",
        f"<a href=x {' '.join(f'a{number}' for number in range(50_000))}>",
        f"<font size=5 {' '.join(f'a{number}' for number in range(50_000))}>",
    ],
    ids=["colors", "backgrounds", "attributes", "link", "font"],
)
def test_an_element_that_opens_again_is_not_read_again(tag: str) -> None:
    parser = parser_module._FilingHTMLParser()
    parser.feed(f"<div>{tag}x</div>")
    tracemalloc.start()
    try:
        parser.feed("<div>x</div>" * 50)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 200_000


def test_reopened_style_keeps_a_bounded_set_of_variables() -> None:
    css = "".join(f"--v{i}:red;" for i in range(50)) + "--icons:Wingdings"
    parser = parser_module._FilingHTMLParser()
    parser.feed(f'<div><b style="{css}">First</div>')
    parser.feed("<div>Second")
    assert len(parser._set_around) <= 16
    page = (
        f'<div><b style="{css}">First</div><div>Second'
        '<span style="font-family:var(--icons,Arial)">Draft</span>'
        '<span style="font-family:var(--unknown,Arial)"> shown.</span></b></div>'
        '<div style="font-family:var(--icons,Arial)">Later</div>'
    )
    assert _texts(_parse(page)) == ["First", "Second", "shown.", "Later"]
    before = '<div style="--icons:Wingdings">Before</div>'
    other = css.removesuffix("--icons:Wingdings")
    for tag in ("b", "div"):
        inside = (
            f'<{tag} style="{other}"><span style="font-family:var(--icons,Arial)">'
            f"Visible</span></{tag}>"
        )
        assert _texts(_parse(before + inside + "<div>After</div>")) == [
            "Before",
            "Visible",
            "After",
        ]


def test_how_far_down_a_line_is_in_a_box_that_clips() -> None:
    page = '<div style="height:{};overflow:hidden;{}">{}</div><div>Up</div>'
    raised = 'Costs<span style="vertical-align:14px">1</span>'
    cell, side = "<td><div>Cash</div></td>", "float:left;height:60px"
    row = f"<tr>{cell * 3}</tr>"
    for height, css, above, shows in (
        # What has no box takes no room, and a <br> that ends a block adds no line.
        ("60px", "", f"<div hidden>{'x ' * 50}</div>", True),
        ("60px", "", '<div style="display:none"><div>a</div><div>b</div></div>', True),
        ("60px", "", "<div>One.<br></div>", True),
        ("60px", "", "<div>One.<br><br></div>", False),
        # Lines count with the height that they have.
        ("792pt", "line-height:12pt", "<div>One.</div>" * 55, True),
        ("60px", "", "<div>1</div><div>2</div>", False),
        ("90px", "", '<div style="line-height:60px">One.</div>', False),
        ("100px", "", f'<div style="font-size:8px">{"small words here " * 10}</div>', True),
        # Text fills lines as wide as the box, and ends them only where it may.
        ("792pt", "", f"<div>{'Costs fell a bit more. ' * 48}</div>", True),
        ("60px", "width:100px", "<div>Revenue&nbsp;recognition&nbsp;policies</div>", True),
        ("60px", "width:100px", "<div>Revenue recognition policies</div>", False),
        ("50px", "white-space:pre", "<div>One.\nTwo.</div>", False),
        ("70px", "white-space:pre-line", "One.\n\n\n", False),
        ("70px", "white-space:normal", "One.\n\n\n", True),
        # Cells stand side by side.
        ("792pt", "", f"<table>{row * 20}</table>", True),
        ("120px", "", f"<table>{'<tr><td>A<br>B</td><td>5</td></tr>' * 3}</table>", False),
        # Boxes are as high as they are told, and margins that meet are one.
        ("60px", "", '<div style="height:10px">A<br>B<br>C</div>', True),
        ("70px", "", '<div style="max-height:20px;overflow:hidden">A<br>B<br>C</div>', True),
        ("70px", "", '<div style="min-height:60px">A</div>', False),
        ("120px", "", '<div style="min-height:100%">A</div>', False),
        ("120px", "", '<div style="min-height:100%;max-height:20px">A</div>', False),
        ("120px", "", '<div style="min-height:80%;min-height:10px">A</div>', True),
        ("120px", "", '<div style="min-height:20%">A</div>', True),
        ("120px", "", '<div><div style="height:100%">A</div></div>', False),
        # A height that is only limited tells no share, and a limit counts for a share too.
        (
            *("120px", "display:flow-root"),
            '<div style="height:auto"><div style="height:100%;max-height:20px">A</div></div>',
            True,
        ),
        (
            *("120px", "display:flow-root"),
            '<div><div style="height:100%;max-height:20px;min-height:100%">A</div></div>',
            False,
        ),
        # A shape tells the height of a box that does not.
        ("120px", "", '<div style="width:200px;aspect-ratio:1"></div>', False),
        ("120px", "", '<div style="width:200px;aspect-ratio:auto 2/1">A</div>', False),
        ("120px", "", '<div style="width:200px;aspect-ratio:1;height:20px">A</div>', True),
        ("120px", "", '<div style="width:200px;aspect-ratio:1;max-height:30px">A</div>', True),
        ("120px", "", '<div style="width:200px;aspect-ratio:1;aspect-ratio:auto">A</div>', True),
        ("60px", "", '<input style="width:100px;aspect-ratio:1">', False),
        # One that shrinks is only as wide as what it holds.
        ("60px", "width:400px", '<div style="display:inline-block;aspect-ratio:1">A</div>', True),
        ("60px", "width:400px", '<div style="display:table;aspect-ratio:1">A</div>', True),
        (
            *("90px", "width:400px"),
            '<div style="display:inline-flex;aspect-ratio:1"><img src="x" width="90"></div>',
            False,
        ),
        (
            *("90px", "width:400px"),
            '<div style="display:inline-block;aspect-ratio:1">'
            '<div style="float:left;width:90px;height:5px"></div></div>',
            False,
        ),
        (
            *("90px", "width:400px"),
            '<div style="width:max-content;aspect-ratio:1"><div style="display:inline-block">'
            '<div style="float:left;width:90px;height:5px"></div></div></div>',
            False,
        ),
        # What is beside its edges does not count.
        (
            *("90px", "width:400px"),
            '<div style="width:50px;margin:0 60px;box-sizing:border-box;aspect-ratio:1"></div>',
            True,
        ),
        (
            *("90px", "width:400px"),
            '<div style="display:inline-block;min-width:100px;aspect-ratio:1">A</div>',
            False,
        ),
        (
            *("90px", "width:400px"),
            '<div style="width:min-content;aspect-ratio:1"><div style="width:99px">A</div></div>',
            False,
        ),
        (
            *("90px", "width:400px"),
            '<div style="width:90px;padding:0 40px;box-sizing:border-box;aspect-ratio:1"></div>',
            False,
        ),
        # More than one property tells whether text wraps.
        ("60px", "width:400px", f'<div style="text-wrap:nowrap">{_LONG}</div>', True),
        ("60px", "width:400px", f'<div style="text-wrap-mode:nowrap">{_LONG}</div>', True),
        ("60px", "width:400px", f'<div style="text-wrap:balance">{_LONG}</div>', False),
        ("60px", "width:400px;text-wrap:nowrap", f"<div>{_LONG}</div>", True),
        (
            *("60px", "width:400px"),
            f'<div style="text-wrap:nowrap!important;white-space:normal">{_LONG}</div>',
            True,
        ),
        (
            *("40px", "width:400px"),
            f'<div style="white-space:nowrap;text-wrap:wrap">{_LONG}</div>',
            False,
        ),
        (
            *("40px", "width:400px"),
            f'<div style="white-space:nowrap;text-wrap:wrap;text-wrap-mode:told">{_LONG}</div>',
            False,
        ),
        (
            *("60px", "width:400px"),
            f'<div style="text-wrap:nowrap;white-space:normal">{_LONG}</div>',
            False,
        ),
        ("70px", "", '<div style="padding-bottom:30px">A</div>', False),
        ("70px", "", '<div style="border-top:30px solid">A</div>', False),
        ("140px", "", '<div style="margin:20px 0">A</div>' * 2, True),
        ("120px", "", '<div style="margin:20px 0">A</div>' * 2, False),
        ("90px", "", "<p>A</p><p>B</p>", False),
        # Those in a box of its own kind do not meet those around it.
        ("120px", "", '<p>A</p><div style="display:flow-root"><p>B</p></div>', False),
        ("120px", "", '<p>A</p><div style="overflow:hidden"><p>B</p></div>', False),
        ("120px", "", '<div style="display:flow-root"><p>B</p></div><p>A</p>', False),
        ("120px", "", "<p>A</p><div><p>B</p></div>", True),
        # A list in another has none.
        ("110px", "", "<ul><li>A<ul><li>B</ul></ul>", True),
        ("110px", "", "<ol><li>A<div><dl><dd>B</dl></div></ol>", True),
        ("110px", "", "<ul><li>A</ul><ul><li>B</ul>", False),
        ("110px", "", '<ul><li>A<ul style="margin:16px 0"><li>B</ul></ul>', False),
        # Cells are as wide as their attribute asks for.
        ("90px", "width:400px", f'<table><tr><td width="50">{_LONG}</td></tr></table>', False),
        (
            *("90px", "width:400px"),
            f'<table width="100%"><tr><td width="15%">{_LONG}</td><td>B</td></tr></table>',
            False,
        ),
        ("90px", "width:400px", f'<table width="80"><tr><td>{_LONG}</td></tr></table>', False),
        ("90px", "width:400px", f'<table width="390"><tr><td>{_LONG}</td></tr></table>', True),
        ("90px", "width:400px", '<table><tr><td width="0">A b c</td></tr></table>', True),
        *(
            ("60px", "width:400px", f'<table><tr><td width="1%">{text}</td></tr></table>', shows)
            for text, shows in (
                ("$", True),
                ("<div>(1,234.5)</div>", True),
                ("<span>12%</span>", True),
                ("1,234 5,678 9,012 3,456", False),
            )
        ),
        *(
            (
                *("100px", "width:400px"),
                f'<table style="{table}"><tr><td style="width:50px;{cell}">'
                "Internationalisation a a a a a a a a a a a a a a a a</td></tr></table>",
                shows,
            )
            for table, cell, shows in (
                ("", "", True),
                ("table-layout:fixed;width:50px", "", False),
                ("", "display:block", False),
                ("", "max-width:50px", False),
                ("", "word-break:break-all", False),
                ("", "overflow-wrap:anywhere", False),
            )
        ),
        (
            *("90px", "width:400px"),
            f'<table><tr><td width="50" style="width:390px">{_LONG}</td></tr></table>',
            True,
        ),
        (
            *("90px", "width:900px"),
            f'<table><tr><td width="50" nowrap>{_LONG}</td></tr></table>',
            True,
        ),
        # Items of a row wrap their text where they surely end.
        *(
            (
                *("100px", "width:400px"),
                f'<div style="display:flex"><div style="{css}">{text}</div></div>',
                shows,
            )
            for css, text, shows in (
                *(
                    (f"flex:0 0 60px;{css}", "Internationalisation" + " a" * 16, shows)
                    for css, shows in (
                        ("", True),
                        ("min-width:0", False),
                        ("width:60px", False),
                        ("max-width:60px", False),
                    )
                ),
                ("flex:0 0 60px", _LONG, False),
                ("flex:0 0 0", _LONG, False),
                ("flex:1 1 60px", _LONG, True),
                ("flex:0 0 60px;flex-grow:1", _LONG, True),
                ("flex-grow:1!important;flex:0 0 60px", _LONG, True),
                ("flex:0 0 60px;flex-grow:.1", _LONG, False),
                ("flex:0 0 60px;flex-grow:bad", _LONG, False),
                ("flex:1 1 60px;flex-grow:0", _LONG, False),
                ("flex:0 0 60px;flex-grow:calc(1)", _LONG, False),
                ("flex:0 0 390px", _LONG, True),
            )
        ),
        # A cell or an item gets no wider than the room that there is.
        *(
            ("70px", "width:400px", above.format("word " * 24), shows)
            for above, shows in (
                ('<table><tr><td width="5000">{}</td></tr></table>', False),
                ('<table><tr><td style="width:5000px">{}</td></tr></table>', False),
                ('<table width="1300"><tr><td width="5000">{}</td></tr></table>', True),
                ('<div style="display:flex"><div style="width:5000px">{}</div></div>', False),
                (
                    '<div style="display:flex;flex-wrap:wrap">'
                    '<div style="width:5000px"><div>{}</div></div></div>',
                    False,
                ),
                (
                    '<div style="display:flex"><div style="display:contents">'
                    '<div style="width:5000px">{}</div></div></div>',
                    False,
                ),
            )
        ),
        # A browser ignores the slash.
        ("100px", "", '<div style="height:40px"/>A</div>', True),
        ("90px", "", '<p style="margin:16px 0"/>A</p>', True),
        ("80px", "", '<div style="height:60px"/>A</div>', False),
        (
            "100px",
            "",
            '<div style="display:grid;row-gap:25px"><div/>A</div><div>B</div></div>',
            True,
        ),
        # A word may end a line at a <wbr>.
        *(
            ("60px", "", f'<div style="width:120px;{css}">{text}</div>', shows)
            for css, text, shows in (
                ("", "Consolidated<wbr>Statements", False),
                ("", "<wbr>ConsolidatedStatements", False),
                ("white-space:nowrap", "Consolidated<wbr>Statements", False),
                ("", "ConsolidatedStatements", True),
                ("", "ConsolidatedStatements<wbr>", True),
                ("", 'Consolidated<wbr style="display:none">Statements', True),
                # What does not wrap goes on in one line after it.
                ("white-space:nowrap", f"A<wbr>{_LONG}", False),
                ("white-space:nowrap", '<img width="90"><wbr><img width="90">', False),
                ("", "a<wbr>b", True),
            )
        ),
        ("80px", "", f'<div style="width:120px;white-space:nowrap">A<wbr>{_LONG}</div>', True),
        ("80px", "", f'<div style="width:120px"><nobr>A<wbr><b>B</b> {_LONG}</nobr></div>', True),
        (
            "80px",
            "",
            f'<div style="width:120px"><nobr>{_LONG}<wbr>{_LONG}<wbr>A</nobr></div>',
            False,
        ),
        # Attributes tell how far apart cells and pictures are.
        ("70px", "", '<table cellpadding="20"><tr><td>A</td></tr></table>', False),
        ("70px", "", '<table cellpadding="0"><tr><td>A</td></tr></table>', True),
        ("70px", "", '<table cellpadding="20"><tr><td style="padding:0">A</td></tr></table>', True),
        (
            *("70px", ""),
            '<table cellpadding="20"><tr><td style="padding-top:0">A</td></tr></table>',
            False,
        ),
        ("70px", "", '<table border="20"><tr><td>A</td></tr></table>', False),
        ("70px", "", '<table border="1"><tr><td>A</td></tr></table>', True),
        ("70px", "", '<table border="20" style="border:0"><tr><td>A</td></tr></table>', True),
        ("70px", "", '<table cellspacing="30"><tr><td>A</td></tr></table>', False),
        ("70px", "", '<table style="border-spacing:30px"><tr><td>A</td></tr></table>', False),
        # One that a browser does not show has none.
        *(
            ("90px", "", f"<table {attrs}><tr><td>A</td></tr></table>", shows)
            for attrs, shows in (
                ('hidden cellspacing="60"', True),
                ('style="display:none" cellspacing="60"', True),
                ('style="display:none;border-spacing:60px"', True),
                ('style="visibility:hidden" cellspacing="60"', False),
            )
        ),
        (
            *("90px", ""),
            '<div style="display:none"><table cellspacing="60"><tr><td>A</table></div>',
            True,
        ),
        # It may be that of what is around it.
        *(
            (
                *("70px", ""),
                f'<div style="{css}"><table cellspacing="30" style="{own}"><tr><td>A</table></div>',
                shows,
            )
            for css, own, shows in (
                ("", "border-spacing:inherit", True),
                ("", "border-spacing:unset", True),
                ("", "border-spacing:revert", True),
                ("", "border-spacing:revert-layer", False),
                ("border-spacing:30px", "border-spacing:inherit", False),
                ("border-spacing:30px", "border-spacing:revert", True),
                ("border-spacing:30px", "", False),
                ("border-spacing:calc(30px)", "border-spacing:inherit", False),
                (
                    "font-size:30px;border-spacing:1em",
                    "font-size:1px;border-spacing:inherit",
                    False,
                ),
                ("", "border-collapse:inherit!important", False),
                ("border-collapse:collapse", "border-collapse:inherit!important", True),
                ("border-collapse:collapse", "border-collapse:unset", True),
                ("border-collapse:collapse", "border-collapse:revert", False),
                ("border-collapse:collapse", "", False),
            )
        ),
        (
            *("170px", ""),
            '<table cellspacing="30"><tr><td><table style="border-spacing:inherit"><tr><td>A'
            "</table></table>",
            False,
        ),
        # The last valid one counts, but an important one goes first.
        *(
            (
                "70px",
                "",
                f'<table cellspacing="30" style="{css}"><tr><td>A</td></tr></table>',
                shows,
            )
            for css, shows in (
                ("border-spacing:0", True),
                ("border-spacing:30px 0", True),
                ("border-spacing:0 30px", False),
                ("border-spacing:-1px", False),
                ("border-spacing:0%", False),
                ("border-spacing:0 0 0", False),
                ("border-spacing:30px!important;border-spacing:0", False),
                ("border-spacing:0!important;border-spacing:30px", True),
                ("border-spacing:30px;border-spacing:bad", False),
                ("border-spacing:0;border-spacing:calc(30px)", False),
                ("font-size:30px;border-spacing:1em", False),
                ("font-size:.0001px;border-spacing:0em;border-spacing:calc(300px)", False),
                ("border-collapse:collapse;border-collapse:separate", False),
                ("border-collapse:separate!important;border-collapse:collapse", False),
                ("border-collapse:collapse!important;border-collapse:separate", True),
                ("border-collapse:collapse;border-collapse:bad", True),
                ("border-collapse:bad", False),
            )
        ),
        ("70px", "", '<table cellspacing="2"><tr><td>A</td></tr></table>', True),
        (
            *("70px", ""),
            '<table cellspacing="30" style="border-collapse:collapse"><tr><td>A</td></tr></table>',
            True,
        ),
        ("120px", "", '<img src="x" height="50" vspace="40">', False),
        ("120px", "", '<img src="x" height="50" vspace="5">', True),
        ("120px", "", '<img src="x" height="50" vspace="40" style="margin:0">', True),
        ("120px", "", '<img src="x" height="50" vspace="40" style="margin-top:0">', False),
        ("120px", "", '<img src="x" height="50" vspace="40" style="display:block">', False),
        ("120px", "", '<input type="image" src="x" height="50" vspace="40">', False),
        ("120px", "", '<img src="x" height="50" border="40">', False),
        ("110px", "width:400px", '<img src="x" width="190" height="50" hspace="15">' * 2, False),
        ("110px", "width:400px", '<img src="x" width="190" height="50" hspace="5">' * 2, True),
        # Not only pictures are as high as they ask for.
        *(
            ("300px", "", f"<{tag} height={high}></{tag.split()[0]}>", shows)
            for tag in ("video", "iframe", "canvas", "marquee")
            for high, shows in ((280, False), (50, True))
        ),
        ("170px", "", "<canvas></canvas>", False),
        ("300px", "", "<canvas></canvas>", True),
        ("170px", "", "<iframe></iframe>", False),
        ("300px", "", "<video></video>", False),
        ("300px", "", '<video hidden height="280"></video>', True),
        *(
            ("100px", "", f"<{video} height=50 style='{css}'></video>", shows)
            for video in ("video", "video width=300")
            for css, shows in (
                ("width:100%", True),
                ("width:200px", True),
                ("max-width:100%", True),
                ("height:auto", False),
                ("height:auto;width:100px", False),
                ("height:280px;width:1px", False),
            )
        ),
        ("100px", "", '<canvas width="50" height="50" style="width:200px"></canvas>', False),
        ("100px", "", '<iframe height="50" style="height:auto"></iframe>', False),
        *(
            ("300px", "", f'<{tag} style="display:{display}" height="280"></{tag}>', False)
            for tag in ("video", "canvas", "object")
            for display in ("flex", "grid", "block flow", "table-column", "-webkit-box")
        ),
        # A text field is as high as its rows.
        *(
            ("100px", "", f"<textarea {attrs}></textarea>", shows)
            for attrs, shows in (
                ("", True),
                ('rows="3"', True),
                ('rows="20"', False),
                ('rows=" 20.7"', False),
                ('rows="-20"', True),
                ('rows="99999999999"', False),
                ('rows="20" hidden', True),
                ('rows="20" style="height:20px"', True),
                ('style="height:200px"', False),
                ('rows="20" style="display:block"', False),
                ('rows="3" style="font-size:40px"', False),
                ('rows="3" style="line-height:60px"', False),
            )
        ),
        ("100px", "width:300px", '<textarea cols="20" rows="3"></textarea>' * 2, False),
        ("100px", "width:900px", '<textarea cols="20" rows="3"></textarea>' * 2, True),
        # So are the letters of a <font> as large as it asks for.
        *(
            (f"{high}px", "", f'<font size="{size}">A<br>B</font>', shows)
            for size, high, shows in (
                (7, 100, False),
                (7, 160, True),
                (9, 100, False),
                ("+4", 100, False),
                ("+1", 100, True),
                ("-9", 75, True),
                (1, 75, True),
                ("+ 4", 80, True),
                ("x", 80, True),
                ('7" style="font-size:16px', 80, True),
                ('1" style="font-size:48px', 100, False),
                ('7" style="font-size:bad', 100, False),
            )
        ),
        # But a table does not take them over, without a doctype.
        ("75px", "", '<font size="7"><table><tr><td>A</table></font>', True),
        ("120px", "", f'<font size="1"><table>{"<tr><td>A" * 5}</table></font>', False),
        ("120px", "", f'<div style="font-size:5px"><table>{"<tr><td>A" * 5}</table></div>', False),
        # The last float counts.
        *(
            ("110px", "", f'<{tag} style="{css}" width="100" height="100"></{tag}>', shows)
            for tag in ("iframe", "canvas")
            for css, shows in (
                ("float:left", True),
                ("float:left;float:none", False),
                ("float:none!important;float:left", False),
                ("float:none;float:left", True),
            )
        ),
        *(
            (
                *("110px", ""),
                f'<span style="display:{display};{css};width:9px;height:100px"></span>',
                shows,
            )
            for display in ("block", "flex", "inline-block")
            for css, shows in (
                ("float:left", True),
                ("float:left;float:none", False),
            )
        ),
        # An attribute may keep the text of a cell in one line.
        *(
            (
                "80px",
                "width:400px",
                f"<table><tr><{cell}>{_LONG} as told</{cell[:2]}></table>",
                shows,
            )
            for cell, shows in (
                ("td nowrap", True),
                ("th nowrap", True),
                ('td nowrap width="100"', True),
                ('td nowrap style="white-space:normal;width:100px"', False),
                ('td width="100"', False),
            )
        ),
        # They are boxes in a line in any case.
        ("300px", "", '<video style="display:var(--x)" height="280"></video>', False),
        *(
            ("300px", "", f'<{tag} style="display:{display}" height="280"></{tag}>', False)
            for tag in ("video", "canvas", "object")
            for display in (
                "inline",
                "initial",
                "unset",
                "inline flow",
                "in/**/line",
                "table",
                "ruby",
            )
        ),
        ("300px", "", '<video style="display:inline;display:none" height="280"></video>', True),
        ("300px", "", '<video style="display:none" height="280"></video>', True),
        ("300px", "", '<video height="280" style="height:50px"></video>', True),
        ("300px", "", '<canvas height="50" style="width:100%"></canvas>', False),
        ("80px", "", "<audio controls></audio>", False),
        ("80px", "", "<audio></audio>", True),
        ("300px", "", '<progress style="height:280px"></progress>', False),
        ("300px", "", "<progress></progress>", True),
        # A box may be wider than most pages.
        ("60px", "width:1600px", f"<div>{'word ' * 30}</div>", True),
        ("60px", "width:1600px", f"<div>{'word ' * 80}</div>", False),
        # No size is too much.
        ("20px", "font-size:1e999px", 'A <img src="x"> B', False),
        ("20px", "font-size:1e300em;line-height:1e300", 'A <img src="x"> B', False),
        ("300px", "", '<img src="x" height="50">', True),
        ("300px", "", '<img src="x">', False),
        ("300px", "", '<img src="x" height="50" style="width:9px">', True),
        ("300px", "", '<img src="x" height="50" style="height:80px">', True),
        ("300px", "", '<img src="x" height="50" style="height:auto">', False),
        ("300px", "", '<img src="x" height="50" style="height:calc(280px)">', False),
        ("300px", "", '<img src="x" height="50" style="block-size:auto">', False),
        ("300px", "", '<img src="x" height="50" style="h\\65ight:auto">', False),
        ("300px", "", '<img src="x" height="50" style="height:80px;height:bad">', True),
        ("300px", "", '<img src="x" height="50" style="min-height:calc(280px)">', False),
        # What has nothing to do with its height leaves that alone.
        ("300px", "", '<img src="x" height="50" style="line-height:1">', True),
        ("300px", "", '<img src="x" height="50" style="font-size:small">', True),
        ("300px", "", '<img src="x" height="50" style="min-height:10px">', True),
        ("300px", "", '<img src="x" height="50" style="max-height:100%">', True),
        ("300px", "", '<img src="x" height="900" style="max-height:50px">', True),
        ("300px", "", '<img src="x" height="20%">', True),
        ("300px", "", '<img src="x" height="95%">', False),
        ("300px", "", '<img src="x" style="height:200px;padding:60px 0">', False),
        (
            *("300px", ""),
            '<img src="x" style="box-sizing:border-box;height:200px;padding:60px 0">',
            True,
        ),
        ("300px", "", '<img src="x" height="280" style="position:absolute">', True),
        ("100px", "", '<img src="x" height="40" style="display:block">', True),
        ("100px", "", '<img src="x" height="40" style="display:block;margin:30px 0">', False),
        # So do other pictures, and fields.
        ("300px", "", '<input type="image" src="x" height="280">', False),
        ("300px", "", '<input type="image" src="x" height="50">', True),
        ("300px", "", '<embed src="x" height="280">', False),
        ("300px", "", '<embed src="x" height="50">', True),
        ("100px", "", "<div>A<input></div>", True),
        ("100px", "", '<div>A<input style="height:80px"></div>', False),
        ("300px", "", '<img src="x" height="50" style="min-height:280px">', False),
        ("300px", "", '<img src="x" height="50" style="margin-top:280px">', False),
        ("300px", "", '<img src="x" height="50" style="padding:140px 0">', False),
        # So are tables, rows and cells, which grow with what they hold.
        ("100px", "", "<table><tr><td>A</td></tr></table>", True),
        ("100px", "", '<table style="margin-bottom:60px"><tr><td>A</td></tr></table>', False),
        ("100px", "", '<table style="height:80px"><tr><td>A</td></tr></table>', False),
        ("100px", "", '<table style="height:calc(80px)"><tr><td>A</td></tr></table>', False),
        ("100px", "", '<table height="80"><tr><td>A</td></tr></table>', False),
        ("100px", "", '<table><tr height="80"><td>A</td></tr></table>', False),
        ("100px", "", '<table><tr><td height="80px">A</td></tr></table>', False),
        ("100px", "", '<table height="20"><tr><td>A</td></tr></table>', True),
        ("100px", "", '<table height="80" style="height:9px"><tr><td>A</td></tr></table>', True),
        ("150px", "", '<table style="height:20%"><tr><td>A</td></tr></table>', True),
        ("300px", "", '<table style="height:95%"><tr><td>A</td></tr></table>', False),
        ("150px", "", '<table><tr><td style="height:90%">A</td></tr></table>', True),
        (
            "300px",
            "",
            '<table style="min-height:9px;height:95%"><tr><td>A</td></tr></table>',
            False,
        ),
        (
            "300px",
            "",
            '<table style="min-height:280px;height:5%"><tr><td>A</td></tr></table>',
            False,
        ),
        ("300px", "", '<table style="min-height:9px;height:20%"><tr><td>A</td></tr></table>', True),
        # A margin may be a share of the width.
        ("100px", "width:100px", '<div style="margin-top:10%">A</div>', True),
        ("100px", "width:700px", '<div style="margin-top:10%">A</div>', False),
        # A browser shows nothing of a template.
        ("80px", "", f"<template>{'words here ' * 40}</template>", True),
        ("80px", "", '<div style="visibility:hidden">a<b>b</b><i>c</i><b>d</b></div>', True),
        # What stands at the side leaves room beside it, down to where that ends.
        ("80px", "", f'<div style="{side};width:50px">A</div>', True),
        ("80px", "", f'<div style="{side};width:98%">A</div>', False),
        ("80px", "", f'<div style="{side};width:50%">A</div>{"word " * 60}', False),
        ("80px", "", f'<div style="{side};width:50px">A</div><p style="clear:both">B</p>', False),
        ("80px", "", f'<div style="{side};width:50px">A</div><br clear="all">', False),
        (
            *("80px", ""),
            f'<div style="overflow:hidden"><div style="{side};width:50px">A</div></div>',
            False,
        ),
        ("100px", "", '<table><tr style="height:80px"><td>A</td></tr></table>', False),
        ("100px", "", '<table><tr><td style="padding:30px 0">A</td></tr></table>', False),
    ):
        texts = _texts(_parse(page.format(height, css, f"{above}<div>{raised}</div>")))
        assert ("Costs 1" in texts) is shows, (above, texts)
        assert texts[-1] == "Up", above
    # Several raises, or lowered parts, add up in a line, and push down what follows.
    for height, body, expected in (
        ("40px", 'Costs <span style="vertical-align:-13px">' * 3 + "10", ["Costs Costs"]),
        (
            "40px",
            '<div>Costs<span style="vertical-align:-19px">1</span></div><div>Late.</div>',
            ["Costs 1"],
        ),
        (
            "60px",
            '<div style="line-height:60px">A</div><div style="height:40px">Late.</div>',
            ["A"],
        ),
    ):
        assert _texts(_parse(page.format(height, "", body))) == [*expected, "Up"], body


def test_only_the_box_that_clips_limits_the_lines() -> None:
    tall, clip = "line-height:60px", "overflow:hidden"
    items = "".join(
        f'<div style="{clip};{tall}">{text}</div>' for text in ("One.", "Two.", "Three.")
    )
    grid = f'<div style="display:grid;{{}}">{items}</div>'
    for css, expected in (
        ("grid-template-rows:20px 100px", ["Two.", "Three."]),
        ("grid-template-rows:repeat(2,20px) 100px", ["Three."]),
        ("grid-template-rows:100px;grid-auto-rows:20px", ["One."]),
        ("grid-template:none / 1fr 1fr;grid-template-rows:20px 100px", []),
        ("grid-template-columns:1fr 1fr;grid-template-rows:20px 100px", ["Three."]),
        # The declaration that counts tells, and a browser ignores one that is not valid.
        ("grid-template-rows:20px;grid-template-rows:100px 20px 20px", ["One."]),
        ("grid-template-rows:20px 20px 20px!important;grid-template-rows:100px", []),
        ("grid-template-rows:20px 20px 20px;grid-template-rows:9foo", []),
        ("grid-auto-rows:20px;grid-auto-rows:none", []),
        ("grid-auto-rows:20px;grid-auto-rows:9foo", []),
        ("grid-auto-rows:20px;grid-auto-rows:9", []),
        ("grid-template-rows:20px 20px 20px;grid-template-rows:90", []),
        # A share is one of the height of the grid, if that is told.
        ("height:100px;grid-template-rows:20% 80%", ["Two.", "Three."]),
        ("grid-template-rows:20% 80%", ["Three."]),
    ):
        assert _texts(_parse(grid.format(css))) == expected, css
    for body, expected in (
        # The text may leave a row or a box that does not clip.
        (
            f'<div style="display:grid;grid-template-rows:20px 200px;height:220px;{clip}">'
            f'<div style="{tall}">Text.</div></div>',
            ["Text."],
        ),
        (
            f'<div style="height:792pt;{clip}"><div style="height:20px">'
            f'<div style="{tall}">Text.</div></div></div>',
            ["Text."],
        ),
        # One without a height of its own is as low as what it holds.
        (
            f'<div style="{clip}"><div style="height:20px"><div style="{tall}">A</div></div></div>',
            [],
        ),
        (
            '<div style="display:grid;grid-template-rows:20px">'
            f'<span style="{clip};{tall}">A</span></div>',
            [],
        ),
        # A box in a line clips only its own text.
        (
            f'<div>Costs fell. <span style="display:inline-block;height:20px;{clip};{tall}">'
            "Draft</span> Sales rose.</div>",
            ["Costs fell.", "Sales rose."],
        ),
    ):
        assert _texts(_parse(body)) == expected, body
    column = (
        '<div style="display:flex;height:99px;flex-direction:column">'
        '<div style="{}">Text.</div></div>'
    )
    for css, shows in (
        ("flex:0 0 20px;flex-basis:90px", True),
        ("flex:0 0 90px;flex-basis:20px", False),
        ("flex:0 0 20px;flex-basis:90foo", False),
        ("flex-basis:20px!important;flex:0 0 90px", False),
    ):
        texts = _texts(_parse(column.format(f"{clip};{tall};{css}")))
        assert texts == (["Text."] if shows else []), css


def test_sizes_that_hang_on_something_around_a_clipped_line() -> None:
    clip = "overflow:hidden"
    # A share of the width, and a size that hangs on that of the page.
    page = (
        '<div style="width:{}"><div style="height:20px;overflow:hidden;padding-bottom:20%">'
        "{}</div></div>"
    )
    tall = '<div style="line-height:60px">Text.</div>'
    assert _texts(_parse(page.format("50px", tall))) == []
    assert _texts(_parse(page.format("600px", tall))) == ["Text."]
    page = '<html style="font-size:{}"><body><div style="height:40px;overflow:hidden">{}</div>'
    for css in ("font-size:1rem;line-height:3", "line-height:3rem"):
        text = f'<div style="{css}">Text.</div>'
        assert _texts(parse_filing(page.format("40px", text).encode())) == [], css
        assert _texts(parse_filing(page.format("16px", text).encode())) == ["Text."], css
    # Without a line height, large letters still need a high line.
    for size, expected in (("99px", []), ("20px", ["Text."])):
        text = f'<div style="height:20px;{clip};font-size:{size}">Text.</div>'
        assert _texts(_parse(text)) == expected, size
    # A color that is not known leaves the border as it may be.
    border = f'<div style="height:20px;{clip};box-sizing:border-box;border:{{}}">Text.</div>'
    for value, expected in (
        ("10px solid CanvasText", []),
        ("10px solid;border:1px solid nonsense", []),
        ("1px solid ButtonBorder", ["Text."]),
    ):
        assert _texts(_parse(border.format(value))) == expected, value


def test_text_stands_at_the_lower_end_of_a_high_line() -> None:
    page = '<div style="height:{};overflow:hidden">{}</div><div>Up</div>'
    four = "A<br>B<br>C<br>D"
    for high in (
        '<img src="x" height="99{}">',
        '<embed src="x" height="99{}">',
        '<span style="display:inline-block;height:99px{}"></span>',
        '<span style="display:inline-block;height:99px;overflow:hidden{}">A</span>',
    ):
        high = high.replace("{}", "")
        assert "Text." not in _texts(_parse(page.format("40px", f"{high}Text."))), high
        assert "Text." not in _texts(_parse(page.format("40px", f"Text.{high}"))), high
        assert "Text." not in _texts(
            _parse(page.format("40px", f"<div>{high}</div><div>Text.</div>"))
        )
        assert "Text." in " ".join(_texts(_parse(page.format("200px", f"{high}Text.")))), high
        two = page.format("60px", f"First.<br>{high}Text.")
        assert _texts(_parse(two)) == ["First.", "Up"], high
    for high, height, shows in (
        ('<img src="x" height="99" style="vertical-align:top">', "40px", True),
        ('<img src="x" height="60" style="vertical-align:middle">', "60px", True),
        # So does an attribute.
        *(
            (f'<{tag} height="{high}" align="{align}">{end}', f"{height}px", shows)
            for tag, end in (
                ('img src="x"', ""),
                ('input type="image" src="x"', ""),
                ('embed src="x"', ""),
                ("iframe", "</iframe>"),
                ('object data="x"', "</object>"),
            )
            for align, high, height, shows in (
                ("top", 99, 40, True),
                ("TextTop", 99, 40, True),
                ("middle", 60, 60, True),
                ("absmiddle", 60, 60, True),
                ("center", 60, 60, True),
                ("middle", 160, 40, False),
                ("absbottom", 99, 40, False),
                ("bottom", 99, 40, False),
                ('top" style="vertical-align:bottom', 99, 40, False),
            )
        ),
        ('<video height="99" align="top"></video>', "40px", False),
        ('<img src="x" height="160" style="vertical-align:middle">', "40px", False),
        # A box with text stands in the line with the last line of that.
        ('<span style="display:inline-block;height:99px">A</span>', "40px", True),
        ('<span style="display:inline-block">A<br>B<br>C<br>D</span>', "40px", False),
        (
            f'<span style="display:inline-block;height:9px;vertical-align:top">{four}</span>',
            "40px",
            True,
        ),
        (f'<span style="display:inline-block;height:9px">{four}</span>', "40px", False),
        # It is not known how high it is, and a page has room for most of them.
        ('<img src="x">', "792pt", True),
        ('<img src="x" style="vertical-align:middle">', "792pt", True),
        ('<img src="x">', "40px", False),
        # This one is known.
        ('<img src="x" height="9999999">', "792pt", False),
        ('<img src="x" style="height:9999999px">', "792pt", False),
        ('<img src="x" height="9" style="min-height:9999999px">', "792pt", False),
        # Its width and its shape may tell.
        ('<img src="x" style="width:16px;aspect-ratio:1">', "40px", True),
        ('<img src="x" style="width:100%;max-width:60px;aspect-ratio:3 / 1">', "40px", True),
        ('<img src="x" style="width:90px;aspect-ratio:3/2">', "40px", False),
        ('<img src="x" style="width:16px;aspect-ratio:auto 1/1">', "40px", False),
        ('<img src="x" style="width:16px;aspect-ratio:1;aspect-ratio:9/x">', "40px", True),
        ('<img src="x" style="width:16px;aspect-ratio:1;aspect-ratio:auto">', "40px", False),
        ('<img src="x" style="width:16px;aspect-ratio:1;aspect-ratio:inherit">', "40px", False),
        ('<img src="x" style="width:16px;aspect-ratio:1;aspect-ratio:1e-2">', "40px", False),
        ('<img src="x" style="width:16px;aspect-ratio:1e0/1">', "40px", True),
        (
            '<span style="aspect-ratio:1"><img src="x" style="width:16px;aspect-ratio:inherit">'
            "</span>",
            *("40px", True),
        ),
        ('<img src="x" style="width:90px;aspect-ratio:1;aspect-ratio:-9/1">', "40px", False),
        ('<img src="x" style="width:90px;aspect-ratio:-3/1">', "40px", False),
        ('<img src="x" style="width:90px;aspect-ratio:1/0">', "40px", False),
        ('<img src="x" style="width:16px;aspect-ratio:.5/.5;aspect-ratio:1.2.3">', "40px", True),
        (f'<img src="x" style="width:90px;aspect-ratio:1/{"9" * 400}">', "40px", False),
        # A guess of its width does not tell.
        ('<img src="x" style="width:390px;max-width:60rem;aspect-ratio:9">', "40px", False),
        ('<img src="x" style="width:20px;min-width:30rem;aspect-ratio:9">', "40px", False),
        ('<img src="x" style="width:100%;aspect-ratio:30">', "40px", False),
        ('<img src="x" style="max-width:60px;aspect-ratio:3">', "40px", True),
        ('<img src="x" width="60" style="aspect-ratio:3">', "40px", True),
        ('<img src="x" width="60" style="width:auto;aspect-ratio:3">', "40px", False),
    ):
        texts = _texts(_parse(page.format(height, f"{high}Text.")))
        assert ("Text." in " ".join(texts)) is shows, high


def test_text_far_below_the_edge_of_a_low_box_is_cut_off() -> None:
    for above in (
        '<div style="height:99px"></div>{}',
        '<div style="min-height:99px"></div>{}',
        '<div style="padding-top:99px">{}</div>',
        '<div style="margin-top:99px">{}</div>',
        '<div style="border-top:99px solid"></div>{}',
        '<div style="margin-bottom:99px">A</div>{}',
        '<div style="float:left;width:9px;height:99px"></div><div style="clear:both">{}</div>',
        '<img src="x" height="99" width="9" style="float:left"><br clear="all">{}',
    ):
        page = (
            '<div style="height:{}px;overflow:hidden">' + above.format("Text.") + "</div><p>Up</p>"
        )
        assert "Text." not in _texts(_parse(page.format(20))), above
        assert "Text." in _texts(_parse(page.format(300))), above


def test_text_beside_something_high_is_not_cut_off() -> None:
    for side in (
        '<div style="float:left;width:9px;height:99px"></div>',
        '<img src="x" height="99" width="9" style="float:left">',
    ):
        page = f'<div style="width:400px;height:60px;overflow:hidden">{side}<div>Text.</div></div>'
        assert _texts(_parse(page + "<p>Up</p>")) == ["Text.", "Up"], side


def test_text_is_cut_off_in_a_box_of_any_kind() -> None:
    for tag, style in (
        ("div", ""),
        ("div", "display:inline-block"),
        ("span", "display:inline-block"),
        ("span", "position:absolute"),
        ("span", "float:left"),
    ):
        start = f'<{tag} style="height:40px;overflow:hidden;{style}"><img src="x" height="99">'
        assert _texts(_parse(f"{start}Text.</{tag}><p>Up</p>")) == ["Up"], (tag, style)
        assert _texts(_parse(f"<div style='display:flex'>{start}Text.</{tag}></div><p>Up</p>")) == [
            "Up"
        ], (tag, style)
        assert "Text." not in _texts(_parse(f"{start}Text.")), (tag, style)


@pytest.mark.parametrize(
    ("height", "above", "visible"),
    [
        # What has no box of its own leaves its children to the box that lays them out.
        (60, "<grid;grid-template-rows:50px 50px><contents><div>A</div><div>B</div>", False),
        (150, "<grid;grid-template-rows:50px 50px><contents><div>A</div><div>B</div>", True),
        (100, "<grid;row-gap:30px><contents><div>A</div><div>B</div><div>C</div>", False),
        (100, "<grid><contents>" + '<img src="x" height="40">' * 3, False),
        (100, "<flex><contents>" + '<img src="x" height="40">' * 3, True),
        (60, "<flex><contents>" + "<div>A</div>" * 5, True),
        # The last valid gap counts.
        (100, "<grid;gap:25px;row-gap:0><div>A</div><div>B</div><div>C</div>", True),
        (100, "<grid;row-gap:0;gap:25px><div>A</div><div>B</div><div>C</div>", False),
        (100, "<grid;row-gap:25px!important;gap:0><div>A</div><div>B</div><div>C</div>", False),
        (100, "<grid;gap:25px;row-gap:bad><div>A</div><div>B</div><div>C</div>", False),
        (100, "<grid;gap:25px;row-gap:-5px><div>A</div><div>B</div><div>C</div>", False),
        *(
            (100, f"<grid;gap:{gaps}><div>A</div><div>B</div><div>C</div>", visible)
            for gaps, visible in (
                ("25px;row-gap:0foo", False),
                ("25px;row-gap:5", False),
                ("25px;gap:0 0 0", False),
                ("25px;row-gap:0 0", False),
                ("0;row-gap:2.5e1px", False),
                ("25px;row-gap:inherit", True),
                ("0;row-gap:calc(25px)", False),
                ("25px;row-gap:0e0", True),
                ("25px;row-gap:unset", True),
            )
        ),
        # A flex box may stretch a picture, and its height with it.
        (100, '<flex><img src="x" style="width:16px;aspect-ratio:1;flex-grow:1">', False),
        (100, '<flex><img src="x" style="width:16px;aspect-ratio:1;flex-basis:200px">', False),
        (100, '<flex><img src="x" style="max-width:30px;aspect-ratio:1;flex-grow:1">', True),
        (100, '<flex><img src="x" style="width:16px;aspect-ratio:1">', True),
        (100, '<flex><img src="x" style="width:16px;aspect-ratio:1;flex:none">', True),
        (100, '<flex><img src="x" style="width:16px;aspect-ratio:1;flex:none;flex-grow:1">', False),
        (100, '<flex><img src="x" style="width:16px;aspect-ratio:1;flex:var(--x)">', False),
        # A share of a height that is not told adds nothing to that.
        *(
            (120, f"<{box};gap:{gap}><div>A</div><div>B</div><div>C</div>", True)
            for box in ("grid", "flex;flex-direction:column")
            for gap in ("5%", "40%")
        ),
        (60, "<grid;height:50px;gap:50%><div>A</div><div>B</div>", False),
        (100, '<grid><img src="x" style="width:16px;aspect-ratio:1">', True),
        *(
            (100, f"<grid;{gaps}><div>A</div><div>B</div><div>C</div>", visible)
            for gaps, visible in (
                ("gap:calc(20px + 20px)!important;row-gap:0!important", True),
                ("gap:calc(20px + 20px)!important;row-gap:0", False),
                ("row-gap:inherit;row-gap:calc(20px + 20px)", False),
            )
        ),
        (100, "<grid;row-gap:0><grid;row-gap:inherit><div>A</div><div>B</div><div>C</div>", True),
        (100, "<grid;gap:25px><grid;gap:inherit><div>A</div><div>B</div><div>C</div>", False),
        (
            70,
            "<grid;font-size:30px;row-gap:1em><div style='font-size:9px'>A</div>"
            "<div style='font-size:9px'>B</div>",
            False,
        ),
        # A place of its own does not take away the gaps.
        (100, "<grid;row-gap:25px><div style='grid-row:1'>A</div><div>B</div><div>C</div>", False),
        (100, "<grid><div style='grid-row:1'>A</div><div>B</div><div>C</div>", True),
        (100, "<grid;gap:25px;gap:normal><div>A</div><div>B</div><div>C</div>", True),
        (
            90,
            "<flex;flex-wrap:wrap;gap:9px;column-gap:bad>"
            + "<div style='width:197px;height:40px'>A</div>" * 2,
            False,
        ),
        (
            90,
            "<flex;flex-wrap:wrap;gap:9px;column-gap:0>"
            + "<div style='width:197px;height:40px'>A</div>" * 2,
            True,
        ),
        # Only the first line of a text is as high as what stands in that.
        (170, '<img src="x" width="50" height="60">' + "word " * 30, True),
        (110, '<img src="x" width="50" height="60">' + "word " * 30, False),
        # A width that cannot be told may be narrow, or fill the line.
        (90, f'<div style="max-width:5rem">{"word " * 12}</div>', False),
        (90, '<div style="float:left;height:70px;width:50px;min-width:98vw">A</div>', False),
        (90, '<img src="x" width="50" height="35" style="min-width:60rem">' * 2, False),
        (90, '<img src="x" width="50" height="35" style="min-width:5px">' * 2, True),
        (90, '<img src="x" height="40" style="max-width:100%">Beside.', True),
    ],
)
def test_what_moves_a_line_down_in_a_box_that_clips(height: int, above: str, visible: bool) -> None:
    ends = "</div>" * (above.count("<grid") + above.count("<flex") + above.count("<contents"))
    above = re.sub("<((?:grid|flex|contents)[^>]*)>", r'<div style="display:\1">', above)
    page = (
        f'<div style="width:400px;height:{height}px;overflow:hidden">{above}{ends}'
        '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
    )
    texts = _texts(_parse(page))
    assert ("Costs 1" in texts) is visible
    assert texts[-1] == "Up"


@pytest.mark.parametrize(
    ("before", "clear", "visible"),
    [
        ("left", "clear:right", True),
        ("left", "clear:left", False),
        ("left", "clear:inline-start", False),
        ("left", "clear:both", False),
        ("right", "clear:left", True),
        ("right", "clear:right", False),
        ("right", "clear:none", True),
    ],
)
def test_text_goes_on_below_the_side_that_it_clears(before: str, clear: str, visible: bool) -> None:
    page = (
        '<div style="width:400px;height:60px;overflow:hidden">'
        f'<div style="float:{before};width:50px;height:50px">A</div>{{}}</div>'
    )
    raised = 'Costs<span style="vertical-align:14px">1</span>'
    assert ("Costs 1" in _texts(_parse(page.format(f'<div style="{clear}">{raised}</div>')))) is (
        visible
    )
    side = clear.removeprefix("clear:").replace("inline-start", "left").replace("both", "ALL")
    assert ("Costs 1" in _texts(_parse(page.format(f'<br clear="{side}">{raised}')))) is visible


def test_a_short_text_fits_beside_a_wide_box() -> None:
    page = (
        '<div style="width:400px;height:60px;overflow:hidden">'
        '<div style="float:left;width:330px;height:50px">A</div>'
        '<div>{}<span style="vertical-align:14px">1</span></div></div>'
    )
    assert _texts(_parse(page.format("Tax"))) == ["A", "Tax 1"]
    assert _texts(_parse(page.format("Tax on all the income of the year"))) == ["A"]


def test_a_rule_keeps_the_text_above_it() -> None:
    raised = 'Costs were<span style="vertical-align:14px">1</span> 10'
    for text in (f"Revenue grew.<hr>{raised}", f"<div>Revenue grew.<hr>{raised}<br>Later.</div>"):
        page = f'<div style="height:50px;overflow:hidden">{text}</div><p>Up</p>'
        assert _texts(_parse(page)) == ["Revenue grew.", "Up"], text
    # One that does not end the line lets what follows move the text above it too.
    for how in (
        "hidden",
        'style="display:none"',
        'style="display:contents"',
        'style="display:inline-block;width:20px"',
        'style="float:left;width:20px"',
        'style="position:absolute;width:20px"',
    ):
        page = f'<div style="height:40px;overflow:hidden">Above.<hr {how}>{raised}</div><p>Up</p>'
        page = page.replace("14px", "34px")
        assert _texts(_parse(page)) == ["Up"], how


def test_usual_text_below_something_high_may_be_cut_off() -> None:
    page = '<div style="width:400px;height:100px;overflow:hidden">{}</div><p>Up</p>'
    image = '<img src="x" height="{}" style="display:block">'
    lines = "<div>One.</div><div>Two.</div><div>Three.</div>"
    assert _texts(_parse(page.format(image.format(95) + lines))) == ["Up"]
    assert _texts(_parse(page.format(image.format(60) + lines))) == ["One.", "Two.", "Up"]
    # A box in the line goes on below if it does not fit.
    second = '<span style="display:inline-block;width:300px">Second.</span>'
    for high in (
        '<img src="x" width="300" height="{}">',
        '<span style="display:inline-block;width:300px;height:{}px"></span>',
    ):
        assert _texts(_parse(page.format(high.format(90) + second))) == ["Up"], high
        assert _texts(_parse(page.format(high.format(60) + second))) == ["Second.", "Up"], high


def test_a_width_beyond_all_numbers_does_no_harm() -> None:
    far = "9" * 400
    for item in (
        f'<img src="x" height="9" width="{far}">',
        f'<img src="x" height="9" width="{far}%">',
        f'<img src="x" height="9" style="width:{far}px">',
        f'<img src="x" height="9" style="min-width:{far}%">',
        f'<img src="x" height="9" style="float:left;width:{far}em">',
        f'<div style="float:left;width:{far}px">A</div>',
        f'<span style="display:inline-block;margin:0 {far}px;width:{far}px">A</span>',
    ):
        page = f'<div style="height:90px;overflow:hidden">{item}Some text.</div><p>Up</p>'
        assert _texts(_parse(page))[-1] == "Up", item


def test_a_share_of_a_height_that_nothing_tells_is_none() -> None:
    page = (
        '<html><body><div><div style="height:50%;overflow:hidden"><div style="height:20px">'
        '<div style="line-height:100px">Text.</div></div></div></div>'
    )
    assert _texts(parse_filing(f"<!DOCTYPE html>{page}".encode())) == []
    # An older page takes it of the window.
    assert _texts(parse_filing(page.encode())) == ["Text."]


def test_a_link_takes_the_place_of_one_left_open() -> None:
    page = (
        "<div><{} style='--x:Wingdings'>First</div>"
        "<div><a href='#' style='font-family:var(--x,Arial)'>Two</a></div>"
    )
    assert _texts(_parse(page.format("a href='#'"))) == ["First", "Two"]
    assert _texts(_parse(page.format("b"))) == ["First"]


def test_elements_with_equal_attributes_share_them() -> None:
    parser = parser_module._FilingHTMLParser()
    parser.feed("<div><b a=1 c=2>x<b c=2 a=1>x</div>")
    first, second = (element.attrs for _, element in parser._unclosed)
    assert first is second and len(first) == 2


def test_a_link_does_not_add_the_style_sheet_before_it_again() -> None:
    parser = parser_module._FilingHTMLParser()
    parser.feed("<style>p{color:red}</style>" + '<link rel="stylesheet"><a rel="stylesheet">' * 50)
    assert parser._sheets == [["p{color:red}"]]


def test_a_margin_without_a_box_pulls_nothing_up() -> None:
    page = '<div>Up</div>{}<div style="background:white">On</div>'
    pull = "margin-bottom:-99px"
    for gone in (
        *(f'<div style="display:none;{pull}">A</div>', f'<div hidden style="{pull}">A</div>'),
        f'<div style="display:none"><div style="{pull}">A</div></div>',
        f'<div style="display:contents;{pull}"></div>',
    ):
        assert _texts(_parse(page.format(gone))) == ["Up", "On"], gone
    for there in (
        f'<div style="visibility:hidden;{pull}">A</div>',
        f'<div hidden="until-found" style="{pull}">A</div>',
        f'<div style="display:none;display:block;{pull}">A</div>',
    ):
        assert _texts(_parse(page.format(there))) == [], there


def test_many_shadow_roots_do_not_clear_the_same_places_again() -> None:
    # Going through all places for each root would take minutes.
    places = "".join(f'<slot name="{place}"></slot>' for place in range(40_000))
    root = '<template shadowrootmode="open">'
    roots = f"<p>{root}</template></p>" * 40_000
    assert _texts(_parse(f"<div>{root}{places}{roots}</template></div><p>Up</p>")) == ["Up"]


def test_a_cell_that_adds_a_track_does_not_look_at_every_box_around_it() -> None:
    class Counted(list[int]):
        reads = 0

        def __iter__(self) -> Iterator[int]:
            Counted.reads += 1
            return super().__iter__()

    parser = parser_module._FilingHTMLParser()
    parser._clips_at = Counted()
    grid = '<div style="display:grid;grid-template-columns:1fr;grid-auto-columns:0">'
    parser.feed('<div style="overflow:hidden">' * 50 + grid + '<p style="grid-column:3">x</p>' * 50)
    assert len(parser._clips_at) == 50 and Counted.reads == 0


def test_a_wide_gap_moves_text_out_of_a_box_that_clips() -> None:
    html = '<div style="display:grid;grid-template-columns:1fr 1fr;{}"><div>Up</div></div>'
    for gap in ("gap:900px", "column-gap:100%", "grid-gap:1em 600px", "gap:calc(100%)"):
        assert _texts(_parse(html.format(f"overflow:hidden;{gap}"))) == []
        assert _texts(_parse(html.format(gap))) == ["Up"]
    for gap in ("gap:1em", "gap:12pt 20px", "column-gap:normal", "--card-gap:90rem"):
        assert _texts(_parse(html.format(f"overflow:hidden;{gap}"))) == ["Up"]


def test_a_visibility_with_a_variable_may_show_a_paragraph_in_a_hidden_block() -> None:
    hidden = '<div style="visibility:hidden">'
    style = 'style="visibility:var(--v, visible)"'
    parsed = _parse(f"{hidden}<p {style}>Up</p><div {style}>Draft</div>Draft</div>")
    assert _texts(parsed) == ["Up"]


def test_a_reset_with_a_variable_keeps_a_size_of_zero_from_around_it() -> None:
    for tag in ("p", "h2", "div"):
        draft = f'<{tag} style="all:var(--x)">Draft</{tag}>'
        assert _texts(_parse(f'<div style="font-size:0">{draft}</div><p>Up</p>')) == ["Up"]


@pytest.mark.parametrize(
    ("html", "texts"),
    [
        ('<body link="#ffffff" vlink="#ffffff"><div><a href="x">Draft</a></div>', []),
        ('<body link="white"><div><a href="x">Draft</a> <a name="x">Up</a></div>', ["Up"]),
        ('<body link="white"><div><a href="x" style="color:black">Up</a></div>', ["Up"]),
        ('<div style="color:white"><a href="x">Up</a></div>', ["Up"]),
        # An invalid color leaves the link its own, and an earlier <body> counts.
        ('<body link="white"><div><a href="x" style="color:revert">Draft</a></div>', []),
        (
            '<body link="white"><body link="black" text="black"><div><a href="x">Draft</a></div>',
            [],
        ),
        (
            '<div style="background-color:#0000ee;color:white"><a href="x">Draft</a> Up</div>',
            ["Up"],
        ),
    ],
)
def test_a_link_has_a_color_of_its_own(html: str, texts: list[str]) -> None:
    assert _texts(parse_filing(html.encode())) == texts


def test_a_repeated_body_adds_only_attributes_that_no_earlier_one_set() -> None:
    draft = '<body text="white"><body text="black"><div>Draft</div><p>Up</p>'
    assert "Draft" not in _texts(parse_filing(draft.encode()))
    shown = '<body style="color:black"><body style="display:none"><p>Up</p>'
    assert _texts(parse_filing(shown.encode())) == ["Up"]
    for hiding in ("visibility:hidden", "font-size:0"):
        hidden = f'<body><body style="{hiding}"><p>Draft</p><p style="{_SHOWN}">Up</p>'
        assert _texts(parse_filing(hidden.encode())) == ["Up"]
    late = '<body style="visibility:visible"><html style="visibility:hidden"><p>Up</p>'
    assert _texts(parse_filing(late.encode())) == ["Up"]
    unused = '<template><body style="color:black"></template><body hidden style="color:red">'
    assert "Draft" not in _texts(parse_filing(f"{unused}<p>Draft</p>".encode()))


def test_a_head_without_an_end_tag_ends_where_the_body_begins() -> None:
    head = '<!doctype html><html><head style="display:none"><title>Filing</title>'
    for body in ("<p>Up</p>", "Text<p>Up</p>", "</body><p>Up</p>", "<div>Up</div>"):
        assert "Up" in _texts(parse_filing(f"{head}{body}</html>".encode()))
    late = f'{head}<meta name="a"><style></style><template><p>Draft</p></template></head><p>Up</p>'
    assert _texts(parse_filing(late.encode())) == ["Up"]


def test_a_late_body_with_the_usual_colors_hides_nothing() -> None:
    assert _texts(_parse('<div><body bgcolor="white" text="#000000">Up</div>')) == ["Up"]
    wrapped = '<DOCUMENT><TYPE>10-K<TEXT><html><body link="{}" vlink="purple"><div>Up</div>'
    assert _texts(parse_filing(wrapped.format("blue").encode())) == ["10-K", "Up"]
    # Without a link before the tag, the color changes no text.
    assert _texts(parse_filing(wrapped.format("white").encode())) == ["10-K", "Up"]
    linked = wrapped.replace("<html>", '<a href="x">Draft</a><html>')
    assert _texts(parse_filing(linked.format("white").encode())) == []
    assert "Up" in _texts(parse_filing(linked.format("blue").encode()))
    gray = '<div style="background:#ddd">{}</div><body link="#0000ee"><div>On</div>'
    assert _texts(_parse(gray.format("Up"))) == ["Up", "On"]
    assert _texts(_parse(gray.format('<a href="x">Up</a>'))) == ["Up", "On"]
    for block in (
        '<a href="x"><i style="background:navy"><div>Draft</div></i></a>',
        '<a href="x" style="background:navy"><div>Draft</div></a>',
    ):
        page = f'<div>{block}<body link="white"></div><p>Up</p>'
        assert _texts(_parse(page)) == ["Up"]
    inside = '<div><a href="x"><b style="background:navy">Draft</b></a><body link="navy"></div>'
    assert _texts(_parse(f"{inside}<p>Up</p>")) == ["Up"]
    navy = '<div style="background:navy"><a href="x">Draft</a><body link="navy"></div>'
    assert _texts(_parse(f"{navy}<p>Up</p>")) == ["Up"]


def test_a_late_body_that_leaves_text_readable_hides_nothing() -> None:
    for style in ("font-size:95%", "opacity:0.95", "zoom:90%", "font-size:0.9em;color:black"):
        wrapped = f'<DOCUMENT><TYPE>10-K<TEXT><html><body style="{style}"><div>Up</div>'
        assert _texts(parse_filing(wrapped.encode())) == ["10-K", "Up"]
        faint = f'{wrapped}<div style="opacity:0.1">Draft</div>'
        assert _texts(parse_filing(faint.encode())) == ["10-K", "Up"]


def test_a_late_body_that_may_hide_gives_no_new_passage() -> None:
    zoomed = '<DOCUMENT><TYPE>10-K<TEXT><html><body style="zoom:110%"><div>Up</div>'
    assert _texts(parse_filing(zoomed.encode())) == ["10-K", "Up"]
    above = '<div style="position:relative;top:9px">Draft<body style="zoom:9"></div>'
    assert _texts(_parse(f"{above}<p>Up</p>")) == ["Up"]
    turned = '<div><body style="zoom:9"><div style="position:relative;top:9px">Draft</div>'
    assert _texts(_parse(f"{turned}<div>Up</div>")) == ["Up"]
    for style in ("font-size:20%", "opacity:0.4", "rotate:180deg", "scale:3"):
        assert _texts(_parse(f'<div><body style="{style}">Draft</div><p>Up</p>')) == ["Up"]
    dark = '<html style="background:black"><body text="white"><div><body bgcolor="white">'
    assert _texts(_parse(f"{dark}Draft</div><p>Up</p>")) == ["Up"]
    link = '<div><a href="x">Draft</a><body link="white"></div><p>Up</p>'
    assert _texts(_parse(link)) == ["Up"]
    assert _texts(_parse('<div><body text="white">Draft</div><p>Up</p>')) == ["Up"]
    draft = '<div style="overflow:hidden;height:100%">Draft</div>'
    assert _texts(_parse(f'<div><body style="height:0">{draft}</div><p>Up</p>')) == ["Up"]


@pytest.mark.parametrize(
    "override",
    [
        *("display:\\62 lock", "d\\69splay:block", "display:b\\lock"),
        *("display:inline\\2d block", "all:\\2a", "display:\\62 lock!important"),
    ],
)
def test_an_escaped_override_may_show_a_hidden_paragraph(override: str) -> None:
    style = f'style="display:none;{override}"'
    assert _texts(_parse(f"<p {style}>Up</p><div {style}>Draft</div>")) == ["Up"]


@pytest.mark.parametrize(
    "style",
    [
        *("display:none;\\*:x", "display:none;colo\\72:red", "display:none!important;display:\\2a"),
        "display:none;display:\\2a!unimportant",
        *("display:none;x:\\;display:block", "x:\\;;display:none", "x:\\\\;display:none"),
        "display:none;display:bloc\\212a",
    ],
)
def test_an_escape_elsewhere_reveals_nothing(style: str) -> None:
    html = f'<div style="{style}">Draft</div>'
    assert _texts(_parse(f"{html}<p>Up</p>")) == ["Up"]
    if "212a" not in style:  # An unreadable value may be valid, so main's passage stays.
        assert _texts(_parse(f'<p style="{style}">Draft</p><p>Up</p>')) == ["Up"]


def test_an_escaped_number_is_no_number() -> None:
    for style in ("opacity:0;opacity:\\31", "font-size:0;font-size:1\\65 3px"):
        assert _texts(_parse(f'<div style="{style}">Draft</div><p>Up</p>')) == ["Up"]


def test_an_escaped_declaration_may_hide() -> None:
    assert _texts(_parse('<p style="display:n\\6fne">Draft</p><p>Up</p>')) == ["Up"]


def test_elements_that_open_again_together_add_one_range() -> None:
    left_open = "".join(f"<b hidden class=c{n}>" for n in range(100))
    parser = parser_module._FilingHTMLParser()
    parser.feed(f"<div>{left_open}</div>" + "<div>x</div>" * 50)
    parser.close()
    assert 0 < len(parser._styled_ranges["attribute"]) <= 51


@pytest.mark.parametrize(
    ("held", "texts"),
    [
        ("<b><span slot=a><p>Draft</p><div></b></div></span>", ["Up"]),
        ("<b><u slot=a><p>Draft</p></u><div></b></div>", ["Up"]),
        ("<b><span slot=a><p>Draft</p></span></b>", ["Up"]),
        # A browser moves this <div> out of the <b>, and so to its place.
        ("<b><div slot=a><p>Net</p></b></div>", ["Net", "Up"]),
        ("<b slot=a><span><p>Net</p><div></b></div></span>", ["Net", "Up"]),
    ],
)
def test_only_a_child_of_its_host_shows_in_a_place(held: str, texts: list[str]) -> None:
    root = "<template shadowrootmode=open><slot name=a></slot></template>"
    assert _texts(_parse(f"<div>{root}{held}</div><p>Up</p>")) == texts


def test_boxes_over_text_that_open_again_take_no_memory() -> None:
    box = "position:absolute;background:red"
    left_open = "".join(f'<b class=c{number} style="{box}">' for number in range(100))
    parser = parser_module._FilingHTMLParser()
    parser.feed(f"<div>{left_open}</div>")
    tracemalloc.start()
    try:
        parser.feed("<div>x</div>" * 200)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 500_000  # A range for each of them takes more than a million.
    # What lies outside any one of the boxes may be covered by it.
    blocks = "<div>One</div><div>Two</div>"
    cover = f'<div style="{box}">{{}}</div>'
    assert _texts(_parse(cover.format(blocks))) == ["One", "Two"]
    assert _texts(_parse(cover.format("One") + cover.format("Two"))) == []


def test_links_that_ended_take_no_memory() -> None:
    links = "".join(f"<a id=l{number}>x</a>" for number in range(20_000))
    parser = parser_module._FilingHTMLParser()
    parser.feed("<div>")
    tracemalloc.start()
    try:
        parser.feed(links)
        kept = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    assert kept < 1_000_000


def test_a_body_in_a_template_does_not_hide_the_filing() -> None:
    for tag in ("body", "html"):
        draft = f'<template><{tag} style="opacity:0"></template>'
        assert _texts(_parse(f"{draft}<p>Revenue grew.</p>")) == ["Revenue grew."]


def test_a_size_that_cannot_be_read_may_show_a_paragraph() -> None:
    long = f"calc(12px{' + 0px' * 180})"
    texts = f'<p style="font-size:{long}">Up</p><div style="font-size:{long}">Draft</div>'
    assert _texts(_parse(f'<div style="font-size:0">{texts}</div>')) == ["Up"]


def test_a_reset_with_a_variable_may_show_a_hidden_paragraph() -> None:
    for hiding in ("visibility:hidden", "font-size:0"):
        for reset in ("var(--reset,initial)", "var(--reset, unset)"):
            texts = f'<p style="all:{reset}">Up</p><div style="all:{reset}">Draft</div>'
            assert _texts(_parse(f'<div style="{hiding}">{texts}</div>')) == ["Up"]
    for hiding in ("display:none", "visibility:hidden", "opacity:0", "font-size:0"):
        style = f'style="{hiding};all:var(--reset, initial)"'
        assert _texts(_parse(f"<p {style}>Up</p><div {style}>Draft</div>")) == ["Up"]


def test_a_size_in_units_of_a_root_without_size_shows_no_new_passage() -> None:
    draft = '<div style="font-size:1rem">Draft</div>'
    root = '<!doctype html><html style="font-size:0"><body>'
    assert _texts(_parse(f"{root}{draft}</body></html>")) == []
    assert _texts(_parse(draft)) == ["Draft"]


def test_a_size_worked_out_from_the_line_height_may_show_a_paragraph() -> None:
    size = "font-size:calc(1lh + 1em)"
    parsed = _parse(
        f'<div style="font-size:0;line-height:12px"><p style="{size}">Revenue grew.</p></div>'
    )
    assert _texts(parsed) == ["Revenue grew."]


def test_a_form_directly_in_a_table_holds_none_of_its_rows() -> None:
    row = "<tr><td>Cash</td><td>12</td></tr>"
    parsed = _parse(f'<table><form style="display:none">{row}</form></table><div>Up</div>')
    assert _texts(parsed) == ["Cash 12", "Up"]
    # Nor does it end the paragraph around it, or lend its end tag to another form.
    assert _texts(_parse("<table><p hidden><form>Draft</p></table><div>Up</div>")) == ["Up"]
    other = "<form hidden><table><tr><td></form></td></tr><form></form></table>Draft"
    assert _texts(_parse(other)) == []
    within = _parse("<table><tr><td><form hidden>Draft</form>Cash</td></tr></table>")
    assert _texts(within) == []


def test_a_hidden_element_closed_after_its_form_does_not_open_again() -> None:
    parsed = _parse("<form><b hidden>Draft</form> 999</b><p>Revenue grew.</p><p>Later.</p>")
    assert _texts(parsed) == ["Revenue grew.", "Later."]
    crossed = "<form hidden><b><div>Draft</form></b></div><p>Revenue grew.</p><div>Later.</div>"
    assert _texts(_parse(crossed)) == ["Revenue grew.", "Later."]
    deeper = "<form hidden><b><i><div><u>Draft</form></b></i></u></div>"
    assert _texts(_parse(f"{deeper}<table><tr><td>Cash 1</td></tr></table>")) == ["Cash 1"]


@pytest.mark.parametrize(
    "before",
    [
        "",
        "<html><head><title>10-K</title></head>",
        "<div></div>",
        "<script>1</script>\n",
        "<ix:header></ix:header>",
        "<input type=Hidden>",
        "<svg><image/></svg>",
        "<svg><foreignObject><title>x</title></foreignObject></svg>",
        "<template>x</template>",
        "<title>1</title><template><br></template>",
    ],
)
def test_a_page_of_frames_shows_no_text(before: str) -> None:
    html = f"{before}<frameset><h1>Draft</h1><div>Draft</div><p>Draft</p></frameset><p>Draft</p>"
    parsed = parse_filing(f"{html}{_ROW}".encode())
    assert _texts(parsed) == []
    assert [section.heading for section in parsed.sections] == [ROOT_HEADING]


@pytest.mark.parametrize(
    "before",
    [
        "<body>",
        "</br>",
        "<svg><title>1</title></svg>",
        "Up",
        "<br>",
        "&nbsp;",
        "Up<template>x</template>",
        "<body></body><template>x</template>",
        "<table></table><template>x</template>",
        "<template>",
        "<svg>",
        "<ix:header>1</ix:header>",
        "<input>",
    ],
)
def test_a_browser_ignores_frames_after_other_content(before: str) -> None:
    # The tag then leaves the passages as they are.
    assert _texts(_parse("<div>Up</div><frameset></frameset><div>On</div>")) == ["Up", "On"]
    end = f"</{before[1:-1]}>" if before in ("<template>", "<svg>") else ""
    frames = f"{before}<frameset>{end}<p>Up</p></frameset>"
    parsed = parse_filing(f"{frames}<p>On</p>".encode())
    assert _texts(parsed)[-2:] == ["Up", "On"]


@pytest.mark.parametrize("tag", ["math", "select", "svg"])
def test_no_new_passage_comes_from_a_filing_with_a_formula_drawing_or_list(tag: str) -> None:
    # A browser shows only some of the text in one, and other tags end it.
    parsed = _parse(f"<div>Revenue was <{tag}>999</{tag}> 10.</div><p>Up</p>")
    assert _texts(parsed) == ["Up"]


def test_a_long_value_that_surely_hides_hides_paragraphs_too() -> None:
    long = f"0.{'0' * 2000}"
    for name in ("opacity", "font-size"):
        assert _texts(_parse(f'<p style="{name}:{long}">Draft</p><p>Up</p>')) == ["Up"]


@pytest.mark.parametrize(
    "display", ["flow block", "table inline", "list-item flow-root block", "flow list-item"]
)
def test_the_words_of_a_display_may_stand_in_any_order(display: str) -> None:
    assert _texts(_parse(f'<p style="display:none;display:{display}">Up</p>')) == ["Up"]
    twice = f'<p style="display:none;display:{display} {display}">Draft</p><p>Up</p>'
    assert _texts(_parse(twice)) == ["Up"]


def test_a_word_next_to_a_variable_in_a_reset_may_count() -> None:
    page = (
        '{}<div style="{};font-size:0;visibility:hidden">x<p style="all:{}">Cash</p></div><p>Up</p>'
    )
    for sheet, around, value in (
        *(("", "--x:", "var(--x) initial"), ("", "--x:", "initial var(--x)")),
        *(("", "--X :", "var(--X) initial"), ("", "--\\78 :", "var(--x) initial")),
        *(("", "", "var(--x, initial)"), ("", "", "var(--x) initial;--x:")),
        ("<style>:root { --x: }</style>", "", "var(--x) initial"),
    ):
        assert _texts(_parse(page.format(sheet, around, value))) == ["Cash", "Up"], (around, value)
        # It may not count either, so that nothing new is cited for it.
        new = page.replace("<p", "<div").replace("</p", "</div").format(sheet, around, value)
        assert "Cash" not in _texts(_parse(new)), (around, value)
    # Nothing sets the variable, or it is alone: it cannot hold such a word.
    for around, value in (
        *(("", "var(--x) initial"), ("--y:", "initial var(--x)"), ("--x:", "var(--x)")),
        *(("--x:", "var(--x) var(--y) initial"), ("color:var(--x)", "var(--x) initial")),
    ):
        assert _texts(_parse(page.format("", around, value))) == ["Up"], (around, value)


def test_a_later_value_settles_one_that_is_too_long() -> None:
    long = f"font-size:calc({'1px + ' * 300}1px)"
    assert _texts(_parse(f'<p style="{long};font-size:12px">Up</p>')) == ["Up"]
    assert _texts(_parse(f'<p style="{long};font-size:0">Draft</p><p>Up</p>')) == ["Up"]
    assert _texts(_parse(f'<p style="opacity:0.{"0" * 2000};opacity:1">Up</p>')) == ["Up"]


def test_nested_elements_multiply_what_they_shrink() -> None:
    for style in ("opacity:0.2", "transform:scale(0.2)", "scale:0.2 1", "zoom:20%"):
        around = f'<div style="{style}">Once<div style="opacity:0.3">{{}}</div>Again</div>'
        assert _texts(_parse(around.format("Draft"))) == ["Once", "Again"]
        ended = f'<div style="{style}">Once</div><div style="opacity:0.3">Up</div>'
        assert _texts(_parse(ended)) == ["Once", "Up"]
    # A perspective makes what lies deep small.
    for deep in ("transform:translate3d(0,0,-99px)", "translate:0 0 -99px"):
        for style, texts in (
            *(("perspective:1px", ["Up"]), ("-webkit-perspective:1px", ["Up"])),
            ("perspective:none", ["Draft", "Up"]),
        ):
            html = f'<div style="{style}"><div style="{deep}">Draft</div></div><div>Up</div>'
            assert _texts(_parse(html)) == texts, (style, deep)


@pytest.mark.parametrize(
    "size",
    [
        *("calc(12px + 1)", "calc(12px + 1banana)", "calc(12px+1em)", "calc(1em + 1)", "calc(12)"),
        *("min(12px, 1)", "max(12px 2px)", "clamp(1px, 2em)", "calc(12px,1px)", "calc(1em + 1s)"),
    ],
)
def test_a_size_that_a_browser_ignores_does_not_show_a_text(size: str) -> None:
    html = '<div style="font-size:0"><div style="font-size:{}">Draft</div></div><div>Up</div>'
    assert _texts(_parse(html.format(size))) == ["Up"]
    assert _texts(_parse(f'<div style="font-size:0;font-size:{size}">Draft</div>')) == []


@pytest.mark.parametrize("size", ["calc(12px + 1em)", "calc( 9pt - -1px )", "max(12px,2vw, 1em)"])
def test_a_calculated_size_shows_a_text(size: str) -> None:
    up = [] if "-" in size else ["Up"]
    assert _texts(_parse(f'<div style="font-size:{size}">Up</div>')) == up


def test_letters_that_stand_too_close_for_their_size_give_no_new_passage() -> None:
    html = '<div style="font-size:{};letter-spacing:{}">Up</div>'
    for size, space, shows in (
        *(("8px", "-2px", False), ("12pt", "-2px", True), ("6pt", "-0.17em", True)),
        *(("6pt", "-1.2pt", False), ("6pt", "-0.2em", False), ("8pt", "-0.95pt", True)),
        *(("12pt", "-3px;letter-spacing:normal", True), ("12pt", "-20%", False)),
        *(("12pt", "-99em;letter-spacing:0", True), ("12pt", "0;letter-spacing:1px", True)),
        *(
            ("12pt", "-3px!important;letter-spacing:0", False),
            ("12pt", "-9px;letter-spacing:.5px", True),
        ),
        *(("12pt", "-3px;letter-spacing:none", False), ("12pt", "-3px;letter-spacing:1x", False)),
        *(("12pt", "0;letter-spacing:-3px", False), ("12pt", "calc(1px - 9px)", False)),
        *(("12pt", "-9px;letter-spacing:var(--x)", False), ("12pt", "round(-9px, 1px)", False)),
    ):
        assert _texts(_parse(html.format(size, space))) == (["Up"] if shows else [])
    around = '<div style="letter-spacing:{}">Up<div style="{}">In</div>On</div>'
    for space, style, texts in (
        *(("-2px", "font-size:8px", ["Up", "On"]), ("-9px", "letter-spacing:0", ["In"])),
        *(("-9px", "letter-spacing:normal", ["In"]), ("-9px", "letter-spacing:inherit", [])),
        ("-0.15em", "font-size:8px", ["Up", "On"]),
    ):
        assert _texts(_parse(around.format(space, style))) == texts


def test_letter_spacing_needs_no_unit_in_a_page_without_a_doctype() -> None:
    html = '<div style="letter-spacing:{}">Up</div><p>On</p>'
    for space, old, new in (("-9", [], ["Up"]), ("-9px;letter-spacing:1", ["Up"], [])):
        page = html.format(space)
        assert _texts(parse_filing(page.encode())) == [*old, "On"]
        assert _texts(parse_filing(f"<!DOCTYPE html>{page}".encode())) == [*new, "On"]


def test_nested_font_sizes_multiply() -> None:
    small = '<div style="font-size:{}">'
    for size in ("0.2em", "20%", "font:0.2em/3 Arial"):
        style = size if ":" in size else f"font-size:{size}"
        html = f'<div style="{style}">' * 2
        assert _texts(_parse(f"{html}Draft</div>Up</div>")) == ["Up"]
    own = (
        f"{small.format('0.2em')}{small.format('10pt')}{small.format('0.5em')}Up</div></div></div>"
    )
    assert _texts(_parse(own)) == ["Up"]
    tiny = f"{small.format('1pt')}Up{small.format('0.5em')}Draft</div>{small.format('9pt')}On"
    assert _texts(_parse(tiny)) == ["Up", "On"]
    twice = small.format("0.2em") * 2
    for size in ("12pt", "medium", "1rem"):
        assert _texts(_parse(f"{twice}Draft{small.format(size)}Up</div>Draft</div></div>On")) == [
            *("Up", "On")
        ]
    assert _texts(_parse(f"{twice}{small.format('90%')}Draft</div></div></div>")) == []
    faint = f'<div style="opacity:0.2">{twice}{small.format("12pt")}Up</div></div></div>Up</div>'
    assert _texts(_parse(faint)) == ["Up", "Up"]
    larger = f"{small.format('200%')}{small.format('0.3em')}{small.format('0.3em')}Up"
    assert _texts(_parse(larger)) == ["Up"]


def test_an_element_fades_nothing_after_it() -> None:
    # The <b> goes on outside the faded element.
    reopened = '<div style="opacity:0.2"><div><b style="opacity:0.3">Draft</div></div>'
    assert _texts(_parse(f"{reopened}<div>Up</div>")) == ["Up"]
    ended = '<div><b style="opacity:0.2"><div>x</b><div style="opacity:0.3">Up</div></div></div>'
    assert "Up" in _texts(_parse(ended))
    # What makes it doubtful belongs to one of its openings.
    pair = '<i style="grid-area:1/1">x</i>' * 2
    inks, papers = (
        "".join(f"{name}:#{start + shade:06x};" for shade in range(10))
        for name, start in (("color", 0), ("background-color", 0xFFFF00))
    )
    for left_open in (
        f'<div><b style="display:grid">{pair}</div>',
        f'<div style="{papers}"><b style="{inks}">x</div>',
    ):
        assert _texts(_parse(f"{left_open}<div>Up</div>")) == ["Up"], left_open
    clipped = '<div><b style="{}"><div>x</b><div style="{}">Up</div></div></div>'
    for styles in (("overflow:hidden", "height:0"), ("height:0", "overflow:hidden")):
        assert "Up" in _texts(_parse(clipped.format(*styles)))
    inside = '<b style="opacity:0.2"><div style="opacity:0.3"><p>x</p>Draft<p>y</p></b>Up</div>'
    texts = _texts(_parse(inside))
    assert "Up" in texts and "Draft" not in texts


@pytest.mark.parametrize(
    "sheet",
    [
        *(
            "<style>p { display:block !important }</style>",
            "<style>p{display:\\62lock}</style>",
            "<ix:header><style>p{display:block!important}</style></ix:header>",
        ),
        *("<style>@IMPORT url(x.css)</style>", '<link rel="stylesheet" href="x.css">'),
    ],
)
def test_a_style_sheet_may_show_what_a_style_hides(sheet: str) -> None:
    for hiding in ('style="display:none"', "hidden", 'style="visibility:hidden"'):
        html = f"<p {hiding}>Up</p><div {hiding}>Draft</div><script>Draft</script>"
        assert _texts(_parse(sheet + html)) == ["Up"]
        assert _texts(_parse(html + sheet)) == ["Up"]


def test_an_animation_may_show_what_a_style_hides() -> None:
    sheet = "<style>@-webkit-keyframes f{{from{{}}to{{{}:1}}}}p{{animation:f 1s forwards}}</style>"
    for hiding in ('style="display:none"', 'style="opacity:0"'):
        html = f"<p {hiding}>{{}}</p><p>On</p>"
        assert _texts(_parse(sheet.format("opacity") + html.format("Up"))) == ["Up", "On"]
        assert _texts(_parse(sheet.format("top") + html.format("Draft"))) == ["On"]


@pytest.mark.parametrize(
    "sheet",
    [
        "p{color:black !important}",
        ".x{display:none!important}",
        "/* @keyframes x{to{opacity:1}} @import p{display:block!important} */",
        "/* !important */",
        "p:after{content:'\\2022 display:block!important'}",
        "@keyframes x{to{color:red}} p{opacity:1}",
    ],
)
def test_a_style_sheet_that_cannot_show_hidden_text_leaves_it_out(sheet: str) -> None:
    for hiding in ('style="display:none"', "hidden", 'style="visibility:hidden"'):
        spliced = f"<p>Income was <span {hiding}>999</span> million.</p>"
        html = f"<h1 {hiding}>Draft</h1><p {hiding}>Draft</p>{spliced}{_ROW}"
        parsed = _parse(f"<style>{sheet}</style>{html}")
        assert _texts(parsed) == ["Cash 12", "Income was", "million."]
        assert _headings(parsed) == [ROOT_HEADING]


def test_no_style_sheet_shows_what_an_important_style_hides() -> None:
    sheet = (
        "<style>@keyframes x{to{opacity:1;visibility:visible;font-size:9pt}}"
        "p{display:block!important;all:unset!important}</style>"
    )
    for hiding in ("display:none", "opacity:0", "visibility:hidden", "font-size:0"):
        assert _texts(_parse(f'{sheet}<p style="{hiding}">Up</p><p>On</p>')) == ["Up", "On"]
        html = f'{sheet}<p style="{hiding}!important">Draft</p><p>On</p>'
        assert _texts(_parse(html)) == ["On"]
    # Opacity needs a box, which a sheet can take away.
    for priority in ("", "!important"):
        faded = f'<p style="opacity:0{priority}">Up</p><p style="display:none{priority}">Draft</p>'
        assert _texts(_parse(f"<style>p{{display:contents}}</style>{faded}")) == ["Up"]
        assert _texts(_parse(f"<style>p{{display:flex}}</style>{faded}<p>On</p>")) == ["On"]
    both = '<p style="display:none;opacity:0{}">{}</p><p>On</p>'
    rule = "<style>p{{display:{}}}</style>".format
    assert _texts(_parse(rule("contents") + both.format("", "Draft"))) == ["On"]
    assert _texts(_parse(rule("contents") + both.format("!important", "Draft"))) == ["On"]
    assert _texts(_parse(rule("block!important") + both.format("!important", "Draft"))) == ["On"]
    assert _texts(_parse(rule("contents!important") + both.format("!important", "Up"))) == [
        "Up",
        "On",
    ]
    column = '<p style="display:table-column;opacity:0">Draft</p><p>On</p>'
    assert _texts(_parse(rule("contents") + column)) == ["On"]
    # An element inside only inherits it.
    inside = f'{sheet}<p style="visibility:hidden!important">Draft <b>up</b></p>'
    assert _texts(_parse(inside)) == ["up"]
    body = f'{sheet}<html><body style="display:none!important"><p>Draft</p>'
    assert _texts(parse_filing(body.encode())) == []


@pytest.mark.parametrize(
    "css",
    ["display:n/*x*/one", "dis/*x*/play:none", "visibility:hid/*x*/den", "font-size:0/*x*/px"],
)
def test_a_comment_inside_a_word_breaks_it_as_in_a_browser(css: str) -> None:
    assert _texts(_parse(f'<p style="{css}">Up</p>')) == ["Up"]


@pytest.mark.parametrize(
    ("css", "shown"),
    [
        *(("visibility:visible;color:rgb(", True), ("color:red);visibility:visible", True)),
        *(("color:rgb(;visibility:visible", False), ("visibility:visible;display:none;a:(", False)),
        ("background:url(a(b);visibility:visible;font:(;", True),
        ("visibility:visible;display:block);display:none", False),
    ],
)
def test_a_bracket_without_a_partner_spoils_only_its_own_declaration(css: str, shown: bool) -> None:
    around = '<div style="visibility:hidden"><p style="{}">Up</p></div><p>On</p>'
    assert _texts(_parse(around.format(css))) == ["Up"] * shown + ["On"]


def test_a_plain_rule_shows_only_what_an_attribute_hides() -> None:
    sheet = "<style>.b{display:inline-block}</style>"
    for hiding in ("hidden", 'hidden style="color:red"', 'hidden style="display:revert"'):
        assert _texts(_parse(f"{sheet}<p {hiding}>Up</p><div {hiding}>Draft</div>")) == ["Up"]
    for hiding in (
        *('style="display:none"', 'hidden style="opacity:0"', 'style="opacity:0"'),
        'hidden="until-found"',
        'hidden="Until-Found" style="display:block"',
    ):
        assert _texts(_parse(f"{sheet}<p {hiding}>Draft</p><p>Up</p>")) == ["Up"]
    root = f"{sheet}<html hidden><body"
    assert _texts(parse_filing(f"{root}><p>Up</p>".encode())) == ["Up"]
    assert _texts(parse_filing(f'{root} style="display:none"><p>Up</p>'.encode())) == []
    for other in ("@media all{p{margin:0}}", ".display{margin:0}", "p{-x-display:block}"):
        html = f"<style>{other}</style><p hidden>Draft</p><p>Up</p>"
        assert _texts(_parse(html)) == ["Up"]


def test_a_display_does_not_show_what_a_browser_hides_until_it_is_found() -> None:
    html = '<p hidden="until-found" style="{}">Draft</p><div>On</div>'
    for style in (
        "display:block",
        "display:flex",
        "display:flow-root!important",
        "display:inline-block",
    ):
        assert _texts(_parse(html.format(style))) == ["On"]
    for style in (
        *("display:inline", "display:contents", "display:block;content-visibility:visible"),
        *("display:table", "display:unset"),
    ):
        assert _texts(_parse(html.format(style))) == ["Draft", "On"]
    for style in (
        *("content-visibility:hidden", "content-visibility:bogus"),
        "content-visibility:hidden!important;content-visibility:visible",
        *("display:inline;float:left", "display:unset;position:absolute"),
    ):
        assert _texts(_parse(html.format(f"display:block;{style}"))) == ["On"]
    item = '<div style="display:flex"><p hidden="until-found" style="display:{}">Draft</p></div>'
    assert _texts(_parse(item.format("inline"))) == []
    assert _texts(_parse(item.format("contents"))) == ["Draft"]
    for rule in ("content-visibility:visible", "display:contents", "display:inline"):
        sheet = f"<style>p{{{rule}}}</style>"
        assert _texts(_parse(sheet + html.format(""))) == ["Draft"]
    other = html.replace("until-found", " until-found")
    assert _texts(_parse(other.format("display:block"))) == ["Draft", "On"]


def test_a_shadow_root_may_hide_the_text_beside_it() -> None:
    html = '<div><template shadowrootmode="{}"></template>Draft</div><p>Up</p>'
    for mode in ("open", "closed", "OPEN"):
        assert _texts(_parse(html.format(mode))) == ["Up"]
    assert _texts(_parse(html.format("none"))) == ["Draft", "Up"]
    inside = '<div>Income was <span><template shadowrootmode="open"></template>999</span> on.</div>'
    hidden = _parse("<div>Income was <span hidden>999</span> on.</div><p>Up</p>")
    assert _texts(_parse(f"{inside}<p>Up</p>")) == _texts(hidden)
    assert _texts(_parse(f"<template>{html.format('open')}</template><div>On</div>")) == ["On"]
    root = '<template shadowrootmode="open">{}</template>'
    for host in ("<p>Draft{}</p>", "<h2>Draft{}</h2>", "<x-y><p>Draft</p>{}</x-y>"):
        for hides in ("", "<i>x</i>", "<template><slot></slot></template>"):
            parsed = _parse(f"{host.format(root.format(hides))}<p>Up</p>")
            assert _texts(parsed) == ["Up"]
            assert "Draft" not in [section.heading for section in parsed.sections]
        shows = _parse(host.format(root.format("<b><slot></slot></b>")))
        assert "Draft" in [*_texts(shows), *(section.heading for section in shows.sections)]
    for slot in (
        *("<slot hidden></slot>", '<slot style="display:none"></slot>', "<slot name=a></slot>"),
        *("<p hidden><slot></slot></p>", '<slot style="visibility:hidden"></slot>'),
        *("<slot hidden></slot><slot></slot>", '<slot style="font-size:0"></slot>'),
    ):
        assert _texts(_parse(f"<p>Draft{root.format(slot)}</p><p>Up</p>")) == ["Up"]
    for slot in ('<slot name=""></slot>', "<slot name=a></slot><slot></slot>"):
        assert _texts(_parse(f"<p>Up{root.format(slot)}</p>")) == ["Up"]
    twice = f"<p>Up{root.format('<slot></slot>')}{root.format('')}</p>"
    assert _texts(_parse(twice)) == ["Up"]
    cell = f"<table><tr><td>Cash 1{root.format('')}</td></tr></table>"
    assert _texts(_parse(cell)) == ["Cash 1"]


def test_a_named_place_in_a_shadow_root_shows_only_what_is_for_it() -> None:
    root = '<template shadowrootmode="open">{}</template>'
    one, both = '<slot name="a"></slot>', '<slot name="a"></slot><slot></slot>'
    child = '<p slot="{}">Revenue</p><p>Other</p>'
    for slots, name, texts in (
        *((one, "a", ["Revenue"]), (one, "b", []), (one, "A", []), (one, "", [])),
        *((both, "a", ["Revenue", "Other"]), (both, "b", ["Other"])),
        *((both, "", ["Revenue", "Other"]), ("<slot></slot>", "a", ["Other"])),
        *((f'<slot name="a" hidden></slot>{one}', "a", []), (f"<p hidden>{one}</p>", "a", [])),
    ):
        for html in (
            root.format(slots) + child.format(name),
            child.format(name) + root.format(slots),
        ):
            assert _texts(_parse(f"<div>{html}</div><p>Up</p>")) == [*texts, "Up"]
    nested = f'<div>{root.format(one)}<i><p slot="a">Draft</p></i></div><p>Up</p>'
    assert _texts(_parse(nested)) == ["Up"]


def test_an_element_that_opens_again_is_laid_out_anew() -> None:
    costs = '<div>Costs<span style="vertical-align:14px">1</span></div></div><div>Up</div>'
    for size, height, visible in ((30, 120, True), (30, 90, False), (8, 90, False)):
        page = (
            f'<div style="font-size:{size}px">'
            '<b style="display:flex;flex-direction:column;row-gap:2em">x</div>'
            f'<div style="height:{height}px;overflow:hidden"><i>A</i><i>B</i></b>{costs}'
        )
        assert ("Costs 1" in _texts(_parse(page))) is visible, (size, height)


def test_a_formatting_element_keeps_its_place_when_it_opens_again() -> None:
    root = '<template shadowrootmode="open"><slot></slot></template>'
    for html in (
        f'<p><b slot="a">x</p><p>{root}Draft</b></p><p>Up</p>',
        f'<p>{root}<b slot="a">Draft<i>Draft</b></i></p><p>Up</p>',
        f'<section>{root}<b slot="a"><p>Draft</b></p></section><p>Up</p>',
    ):
        assert "Draft" not in " ".join(_texts(_parse(html)))


def test_the_end_of_a_paragraph_ends_a_drawing_in_a_template() -> None:
    for tag in ("p", "br"):
        html = f"<template><svg><template></{tag}></template><div>Draft</div></svg></template>"
        assert _texts(_parse(f"{html}<div>Draft</div><p>Up</p>")) == ["Up"]


def test_a_place_inside_another_one_shows_nothing_for_sure() -> None:
    root = '<template shadowrootmode="open">{}</template>'
    a = '<slot name="a"></slot>'
    for held in (
        *(f'<slot name="b">{a}</slot>', f"<slot><i>{a}</i></slot>"),
        *(f"<div>{root.format('')}{a}</div>", f"<div>{a}{root.format('')}</div>"),
        f"<div>{root.format('')}<i>{a}</i></div>",
        f"<b><div>{root.format('')}</b>{a}</div>",
    ):
        html = f'<div>{root.format(held)}<p slot="a">Draft</p><p slot="b">Up</p></div><p>On</p>'
        assert "Draft" not in _texts(_parse(html))


def test_a_drawing_in_a_template_changes_nothing_outside_it() -> None:
    for tag in ("svg", "math", "select"):
        for inner in (f"<{tag}></{tag}>", f"<{tag}>"):
            assert _texts(_parse(f"<template>{inner}</template><div>Up</div>")) == ["Up"]
        root = f'<div><template shadowrootmode="open"><{tag}></{tag}></template></div>'
        assert _texts(_parse(f"{root}<div>Draft</div>")) == []
    # These tags end the drawing, and the <template> in it too.
    for tag in ("div", "p", "table", 'font color="red"'):
        for html in (f"<svg><template><{tag}>x", f"<svg><template><svg><template><{tag}><svg>"):
            assert "Up" in _texts(_parse(f"<p>Up</p>{html}"))
    # A browser ends the <template> later than it seems to end here.
    for inner in ("<![CDATA[></template>", '<style><a title="</style></template>">'):
        html = f"<template><svg>{inner}<div>Draft</div>]]></svg></template><p>Up</p>"
        assert _texts(_parse(html)) == ["Up"]


def test_a_shadow_root_with_a_slash_stays_open() -> None:
    html = '<div>Draft</div><div><template shadowrootmode="open"/>{}</template></div><p>Up</p>'
    for held in ('<i style="position:fixed;inset:0"></i>', "<style>:host{inset:0}</style>"):
        assert _texts(_parse(html.format(held))) == ["Up"]
    slot = '<p>Up<template shadowrootmode="open"/><slot></slot></template></p>'
    assert _texts(_parse(slot)) == ["Up"]
    assert _texts(_parse("<template/><div>Draft</div></template><div>Up</div>")) == ["Up"]


def test_an_empty_shadow_root_hides_only_the_text_beside_it() -> None:
    html = '<div>Up</div><div><template shadowrootmode="open">{}</template>Draft</div><div>On</div>'
    assert _texts(_parse(html.format(""))) == ["Up", "On"]
    # What else it holds may lie over any text.
    for held in ("Over", '<i style="position:fixed;inset:0"></i>', "<style>:host{inset:0}</style>"):
        assert _texts(_parse(html.format(held))) == []


def test_a_style_sheet_in_a_shadow_root_may_show_the_element_around_it() -> None:
    html = (
        "<div hidden>{}<style>:host{{display:block}}</style><slot></slot></template><p>Up</p></div>"
    )
    assert _texts(_parse(html.format('<template shadowrootmode="open">'))) == ["Up"]
    assert _texts(_parse(html.format("<template>"))) == []
    outer = html.format('<template><div><template shadowrootmode="open">')
    assert _texts(_parse(f"{outer}</template></div></template>")) == []


@pytest.mark.parametrize(
    ("style", "shows"),
    [
        *(("position:absolute;position:static", True), ("position:static;position:fixed", False)),
        *(("position:absolute!important;position:static", False), ("float:left;float:none", True)),
        *(("position:absolute;position:bogus", False), ("position:absolute;all:initial", True)),
        *(("float:left;float:bogus", False), ("float:left;all:hidden", False)),
        *(("float:left;position:relative", False), ("position:absolute;position:sticky", True)),
        *(("content-visibility:visible;all:hidden;display:block", True),),
        *(("content-visibility:hidden;all:visible;display:block", False),),
    ],
)
def test_the_last_valid_place_tells_whether_a_text_waits_to_be_found(
    style: str, shows: bool
) -> None:
    html = f'<p hidden="until-found" style="display:inline;{style}">Up</p><p>On</p>'
    assert _texts(_parse(html)) == (["Up", "On"] if shows else ["On"])


def test_a_text_that_waits_to_be_found_shows_by_its_own_style() -> None:
    html = '<p hidden="until-found" style="{}">Up</p><p>On</p>'
    for style in ("visible", "auto", "visible;all:hidden", "hidden;content-visibility:visible"):
        assert _texts(_parse(html.format(f"content-visibility:{style}"))) == ["Up", "On"]
    for style in (
        *("hidden", "bogus", "visible;content-visibility:hidden", "hidden;all:visible"),
        *("revert-layer", "visible;all:revert-layer"),
    ):
        assert _texts(_parse(html.format(f"content-visibility:{style}"))) == ["On"]
    plain = html.replace("until-found", "")
    assert _texts(_parse(plain.format("content-visibility:visible"))) == ["On"]


def test_a_place_that_is_not_known_gives_no_new_passage() -> None:
    html = '<div hidden="until-found" style="display:inline;{}">Draft</div><div>On</div>'
    for style in ("position:inherit", "float:inherit", "position:var(--x)", "all:var(--x)"):
        assert _texts(_parse(html.format(style))) == ["On"]


def test_a_formatting_element_shows_again_outside_the_box_that_hides_it() -> None:
    html = '<div style="display:{}"><b hidden="until-found" style="display:inline">Draft</div>'
    for display in ("flex", "grid"):
        assert _texts(_parse(f"{html.format(display)}<p>Up</b></p>")) == ["Up"]
        again = f'{html.format(display)}<div style="display:flex">Draft</b></div><p>Up</p>'
        assert _texts(_parse(again)) == ["Up"]


def test_what_is_hidden_until_it_is_found_may_inherit_a_display_that_shows_it() -> None:
    html = '<style>p{{display:{}}}</style><b><p hidden="until-found">Up</p></b>'
    assert _texts(_parse(html.format("inherit"))) == ["Up"]
    assert _texts(_parse(html.format("block"))) == []
    own = '<div hidden="until-found" style="display:inherit">Draft</div>'
    assert _texts(_parse(own)) == []


def test_a_style_sheet_in_mere_text_shows_nothing() -> None:
    for sheet in (
        '<link rel="stylesheet" href="x.css">',
        "<style>p{display:block!important}</style>",
    ):
        page = f'<noscript>{sheet}</noscript><p style="display:none">Draft</p><p>Up</p>'
        assert _texts(_parse(page)) == ["Up"]


@pytest.mark.parametrize(
    "text",
    [
        *(
            '<a title="</noscript>">{}</a>',
            "<!-- </noscript>{} -->",
            "<style></noscript></style>{}",
        ),
        *('<a title="</NoScript\n>">{}</a>', "</a </noscript>{}", '\n\n<i title="</noscript/>">{}'),
    ],
)
def test_a_style_sheet_may_come_after_the_end_of_mere_text(text: str) -> None:
    for sheet in ("<style>div{display:none}</style>", '<link rel="stylesheet" href="x.css">'):
        for end in ("</noscript>", ""):
            page = f"<p>Up</p><div>Draft</div><noscript>{text.format(sheet)}{end}"
            assert _texts(_parse(page)) == ["Up"]


def test_a_script_in_a_comment_in_a_script_has_an_end_of_its_own() -> None:
    html = "<p>Up</p><script>{}<script></script><div>Draft</div>--></script>"
    assert _texts(_parse(html.format("<!--"))) == ["Up"]
    for held in ("<!-- a --> <!-- -- <SCRIPT/", "<!--\n<script "):
        assert _texts(_parse(f"<p>Up</p><script>{held}</script><div>Draft</div>--></script>")) == [
            "Up"
        ]
    for held in ("<!-- x -->", "<!-- x --> <script>", "<!--> <script>", "<!---> <script>"):
        assert _texts(_parse(f"<script>{held}</script><div>Up</div>")) == ["Up"]
    for held in ("<script>", "<!-- <scripts>"):
        assert _texts(_parse(f"<script>{held}</script><div>Up</div>")) == ["Up"]


def test_a_style_sheet_in_text_that_ends_as_in_a_browser_changes_nothing() -> None:
    style = "<style>div{display:none}</style>"
    for text in (style, f'<a title="</noscriptx>">{style}</a>', f"\n<!-- x -->\n{style}\n"):
        for end in ("</noscript>", "</NOSCRIPT >"):
            page = f"<title>x</title>\n<p>On</p><noscript>{text}{end}<div>Up</div>"
            assert _texts(_parse(page)) == ["On", "Up"]
    assert _texts(_parse("<div>Up</div><title/>x</title><p>On</p>")) == ["Up", "On"]
    assert _texts(_parse("<div>Up</div><textarea/>x</textarea><p>On</p>")) == ["Up", "x", "On"]


def test_a_header_that_ends_in_its_template_changes_nothing_after_it() -> None:
    for tag in ("template", "noscript"):
        header = f"<{tag}><ix:header>{{}}</ix:header></{tag}><div>Up</div>"
        assert _texts(_parse(header.format(""))) == ["Up"]


def test_a_style_sheet_after_a_header_in_a_template_may_count() -> None:
    header = "<div>Draft</div><template><ix:header></template>"
    for sheet in ("<style>div{display:none}</style>", '<link rel="stylesheet" href="a.css">'):
        for end in ("", "</ix:header>"):
            assert "Draft" not in _texts(_parse(f"{header}{end}{sheet}"))


def test_a_style_sheet_in_a_template_changes_nothing_outside_it() -> None:
    for inner in (
        *("<style>div{color:red}</style>", '<link rel="stylesheet" href="a.css">'),
        '<meta name="color-scheme" content="dark">',
        "<style>p{display:block!important}</style>",
    ):
        page = f'<template>{inner}</template><p style="display:none">Draft</p><div>Up</div>'
        assert _texts(_parse(page)) == ["Up"]
    late = "<template><style>div{color:red}</style></template><style>p{margin:0}</style>"
    assert _texts(_parse(f"{late}<div>Draft</div><p>Up</p>")) == ["Up"]


def test_a_style_sheet_may_show_what_an_element_inherits() -> None:
    cell = '<td style="font-size:0"><span class="t">Cash</span></td>'
    row = f"<table><tr>{cell}<td>12</td></tr></table>"
    assert _texts(_parse(f"<style>.t{{font-size:10pt}}</style>{row}")) == ["Cash 12"]
    around = '<div style="visibility:hidden"><p>Up</p>Draft</div>'
    assert _texts(_parse(f"<style>p{{visibility:visible}}</style>{around}")) == ["Up"]
    # Neither shows what a style of its own hides.
    sheet = "<style>p{font-size/**/:10pt;visibility:visible}</style>"
    for hiding in ("display:none", "visibility:hidden", "font-size:0"):
        assert _texts(_parse(f'{sheet}<p style="{hiding}">Draft</p><p>Up</p>')) == ["Up"]
        inside = f'{sheet}<p style="{hiding}">Draft <b>up</b></p><p>Up</p>'
        assert _texts(_parse(inside)) == (["Up"] if hiding == "display:none" else ["up", "Up"])
    for other in ("p{font-family:Arial}", "@media all{p{margin:0}}", ".font{margin:0}"):
        assert _texts(_parse(f"<style>{other}</style>{around}<p>On</p>")) == ["On"]


@pytest.mark.parametrize(
    "font",
    [
        *("10px Arial/1", "bold bold 10px Arial", "1001 10px Arial", "bold 700 10px Arial"),
        *("italic italic 10px Arial", "italic oblique 10px Arial", "10deg 10px Arial"),
        *("small-caps small-caps 10px Arial", "condensed condensed 10px Arial"),
        *("condensed expanded 10px Arial", "normal normal normal normal normal 10px Arial"),
        *("italic 10deg 10px Arial", "oblique 95deg 10px Arial"),
    ],
)
def test_invalid_font_shorthand_cannot_restore_hidden_text(font: str) -> None:
    for tag in ("p", "div"):
        assert _texts(_parse(f'<{tag} style="font-size:0;font:{font}">Draft</{tag}>')) == []
    assert _texts(_parse(f'<p style="font:{font.replace("10px", "0")}">Revenue</p>')) == ["Revenue"]


def test_a_font_that_a_browser_may_ignore_hides_nothing() -> None:
    page = '<p style="font:{}">Revenue increased.</p>'
    for font in (
        *("0/1bogus Arial", "0/var(--missing) Arial", "0/-1 Arial", "0/12foo Arial"),
        *("0/inherit Arial", "0/1/2 Arial", "0 Arial,", "0 Arial 9", "0/1 inherit"),
        *("0 Arial,,serif", "0 'Arial' serif", "0 Arial, initial"),
        *("0/calc(foo) Arial", "0/calc(1 + 1px) Arial", "0/-0.1 Arial", "0/-01 Arial"),
    ):
        assert _texts(_parse(page.format(font))) == ["Revenue increased."], font
        # A browser that ignores it keeps the size that was set before, unless a variable counts.
        before = _texts(_parse(f'<p style="font-size:0;font:{font}">Revenue increased.</p>'))
        assert before == ([] if "(" not in font else ["Revenue increased."]), font
        # But it may count.
        assert _texts(_parse(f'<div style="font:{font}">Draft</div>')) == [], font
    for font in (
        *("0 Arial", "0/1 Arial", "0/normal Arial", "0/120% Arial", "0 / 1.2em Arial"),
        *("0/12pt 'Times New Roman', Times, serif", "bold 0/0 -apple-system,Arial"),
        *("0 Times New Roman", "0 Arial , sans-serif", "italic 0 ＭＳ明朝"),
        *("italic bold 0 / 1 Arial", "normal normal 0 Arial"),
        *("italic small-caps bold condensed 0 Arial", "oblique 5deg bold 0 Arial"),
        *("0/-0 Arial", "0/-0.0px Arial", "0/calc(1) Arial", "0/calc(1.2em + 2px) Arial"),
        *("0/min(1em,2px) Arial", "0 inherit Foo", "0 Arial, Foo default"),
    ):
        assert _texts(_parse(page.format(font))) == [], font
        shown = f'<div style="font:{font.replace("0", "9pt", 1)}">Revenue increased.</div>'
        assert _texts(_parse(shown)) == ["Revenue increased."], font


@pytest.mark.parametrize("tag", ["title", "script", "style"])
def test_display_does_not_make_svg_metadata_citable(tag: str) -> None:
    note = f'<svg><{tag} style="display:inline">Draft</{tag}></svg>'
    text = f"Revenue {note} increased."
    paragraph = _parse(f"<p>{text}</p>")
    assert "Draft" in paragraph.text
    assert _texts(paragraph) == ["Revenue", "increased."]
    assert _texts(_parse(f"<table><tr><td>{text}</td></tr></table>")) == []


def test_a_style_may_show_what_browsers_hide_with_a_style() -> None:
    page = '<p>Revenue <{0} style="display:{1}">increased</{0}> this year.</p>'
    for tag in ("title", "style", "script", "noframes", "rp"):
        for shown in ("inline", "block", "contents", "initial", "unset", "var(--x)"):
            if tag == "style" and shown == "var(--x)":
                continue  # A sheet may set it.
            assert _texts(_parse(page.format(tag, shown))) == ["Revenue increased this year."]
        for hidden in ("none", "revert", "revert-layer", "foo"):
            assert _texts(_parse(page.format(tag, hidden))) == ["Revenue", "this year."]
    for tag in ("title", "script"):  # A variable may hide it all the same.
        inside = page.format(tag, "var(--x)")
        assert _texts(_parse(f'<div style="--x:none">{inside}</div>')) == ["Revenue", "this year."]
        # Without a value in its place, an unset one leaves the element in the line.
        for other in ("--y:none", "font-family:Arial,Times"):
            inside = page.format(tag, f"var(--x);{other}")
            assert _texts(_parse(inside)) == ["Revenue increased this year."], other
        unset = page.format(tag, "var(--x,none)")
        assert _texts(_parse(unset)) == ["Revenue", "this year."]
        # Nothing sets it here, so that the value in its place counts.
        unset = page.format(tag, "var(--x, inline)")
        assert _texts(_parse(unset)) == ["Revenue increased this year."]
    for tag in ("template", "iframe", "noembed", "noscript", "canvas"):
        assert _texts(_parse(page.format(tag, "inline"))) == ["Revenue", "this year."]


def test_a_repeated_root_tag_counts_with_the_earlier_ones() -> None:
    for tag, page in (
        ("body", "<html><body{}><p>Results</p><body{}><body{}></html>"),
        ("html", "<html{}><body><p>Results</p><html{}><html{}></body></html>"),
    ):
        shown, gone, hidden = ' style="display:block"', ' style="display:none"', " hidden"
        for marks in ((shown, hidden, ""), (hidden, shown, ""), ("", hidden, shown)):
            assert _texts(_parse(page.format(*marks))) == ["Results"], (tag, marks)
        for marks in ((shown, gone, ""), (shown, "", gone)):
            assert _texts(_parse(page.format(*marks))) == ["Results"], (tag, marks)
        for marks in (("", hidden, ""), (gone, hidden, shown), ("", "", gone), (hidden, "", "")):
            assert _texts(_parse(page.format(*marks))) == [], (tag, marks)
        color = ' style="color:red"'
        for marks in ((color, hidden, ""), (hidden, color, shown)):
            assert _texts(_parse(page.format(*marks))) == [], (tag, marks)


def test_a_style_may_show_a_closed_dialog() -> None:
    dialog = "<dialog {}><p>Up</p>Draft</dialog><p>After</p>"
    assert _texts(_parse(dialog.format('style="display:block"'))) == ["Up", "After"]
    for closed in ("", 'style="display:revert"', 'style="color:red"'):
        assert _texts(_parse(dialog.format(closed))) == ["After"]


def test_a_faint_color_adds_to_what_fades() -> None:
    faint = "color:rgba(0,0,0,0.3)"
    assert _texts(_parse(f'<div style="opacity:0.3;{faint}">Draft</div><p>Up</p>')) == ["Up"]
    nested = '<div style="{}">One<div style="{}">Two</div></div>'
    assert _texts(_parse(nested.format("opacity:0.3", faint))) == ["One"]
    assert _texts(_parse(nested.format(faint, "opacity:0.3"))) == ["One"]
    unsure = "opacity:0.3;color:black;color:inherit"
    assert _texts(_parse(nested.format(faint, unsure))) == ["One"]
    # A color replaces the one around it.
    assert _texts(_parse(nested.format(faint, faint))) == ["One", "Two"]
    assert _texts(_parse(nested.format(faint, "opacity:0.3;color:black"))) == ["One", "Two"]


def test_another_style_sheet_shows_nothing_that_a_style_hides() -> None:
    sheet = '<style><!-- p { margin: 0 } --></style><a rel="stylesheet"></a>'
    assert _texts(_parse(f'{sheet}<p style="display:none">Draft</p><p>Up</p>')) == ["Up"]


def test_nested_elements_add_up_their_moves() -> None:
    left = '<div style="margin-left:-40px">'
    assert _texts(_parse(f"{left}One{left}Two{left}Draft</div></div></div>")) == ["One", "Two"]
    assert _texts(_parse(f"{left}One</div>" * 5)) == ["One"] * 5
    hanging = '<div style="margin-left:90px;text-indent:-90px">'
    assert _texts(_parse(f"{hanging}One{hanging}Two{hanging}Up</div></div></div>")) == [
        *("One", "Two", "Up")
    ]
    indent = '<div style="text-indent:-90px">Up<div style="margin-left:-90px">Draft</div></div>'
    assert _texts(_parse(indent)) == ["Up"]


def test_a_move_inside_a_turned_element_may_go_anywhere() -> None:
    for turn in ("rotate:180deg", "transform:scale(9)"):
        for edge in ("top", "inset-block-start", "inset-inline-start"):
            inside = f'<div style="{edge}:9px;position:relative">Draft</div>'
            html = f'<div style="{turn}">Up<div>Up</div>{inside}</div><div>On</div>'
            assert _texts(_parse(html)) == ["Up", "Up", "On"]


def test_nested_elements_add_up_their_moves_up() -> None:
    up = '<div style="position:relative;top:-9px">'
    assert _texts(_parse(f"{up}One{up}Two{up}Draft</div></div></div>")) == ["One", "Two"]
    assert _texts(_parse(f"{up}One</div>" * 5)) == ["One"] * 5


def test_a_body_that_fades_or_shrinks_the_page_hides_what_it_holds() -> None:
    for style in ("opacity:0.05", "zoom:20%;opacity:0.3"):
        for before in ("", "<body>", "<div>"):
            html = f'{before}<body style="{style}"><div>Draft</div><p>Up</p>'
            assert "Draft" not in _texts(parse_filing(html.encode()))


def test_a_dark_color_scheme_gives_no_new_passage() -> None:
    white = '<body style="background:white"><div>Draft</div><p>Up</p>'
    for dark in ('<html style="color-scheme:dark">', '<meta name="color-scheme" content="dark">'):
        assert _texts(parse_filing(f"{dark}{white}".encode())) == ["Up"]
    light = '<html style="color-scheme:light"><meta name="color-scheme" content="light">'
    assert _texts(parse_filing(f"{light}{white}".encode())) == ["Draft", "Up"]


def test_text_that_a_low_box_cannot_reach_is_cited() -> None:
    page = "<div {}</div><div>One.</div><div>Two.</div><div>Three.</div>"
    for box in ('style="height:0">Note.', 'style="line-height:0">Note.'):
        assert _texts(_parse(page.format(box))) == ["Two.", "Three."], box
        assert _texts(_parse(f'<div style="font:10pt Arial">{page.format(box)}</div>'))[-1:] == [
            "Three."
        ]
        small = page.format(box).replace("<div>", '<div style="font-size:8px">')
        assert _texts(_parse(small)) == ["Three."], box
        tight = page.format(box).replace("<div>", '<div style="line-height:8px">')
        assert _texts(_parse(tight)) == [], box
        floating = page.format(box).replace("<div>", '<div style="float:left">', 1)
        assert "Two." not in _texts(_parse(floating)), box
        assert _texts(_parse(page.format(box) + page.format(box)))[-1:] == ["Three."]
    for box in (
        'style="height:0">Note that this text is on several lines on a phone.',
        'style="height:0"><h1>Note.</h1>',
        'style="height:0;font-size:60px">Note.',
        'style="height:0;font-size:9px;font-size:60px">Note.',
        *(
            f'style="height:0;font-size:{size}">Note.'
            for size in ("calc(0.9em + 5em)", "max(0.9em,6em)", "1.9ic", "1.5vw", "0.9rem", "large")
        ),
        'style="height:0"><font size="7">Note.</font>',
        'style="height:0;line-height:9">Note.',
        'style="height:0;padding-top:40px">Note.',
        'style="height:0">Note.<br>More.<br>Last.',
        'style="height:0"><div>Note.</div><div>More.</div>',
    ):
        assert "Two." not in _texts(_parse(page.format(box))), box
    for around in ('<div style="width:20px">', "<h1>", '<div style="font-size:60px">'):
        low = f'{around}<div style="height:0">Note.</div></{around[1:4].strip(" >")}>'
        assert "Two." not in _texts(_parse(low + "<div>One.</div><div>Two.</div>")), around


def test_text_that_a_low_box_cannot_reach_is_cited_in_any_page() -> None:
    lines = "<div>One.</div><div>Two.</div><div>Three.</div><div>Four.</div>"
    for low in ("height:0", "line-height:0"):
        page = f'<div style="{low}">Note.</div>{lines}'
        for whole in (page, f"<!DOCTYPE html>{page}", f"<html><body>{page}</body></html>"):
            spans = parse_filing(whole.encode()).spans
            assert [span.text for span in spans] == ["Two.", "Three.", "Four."], whole
        for style in ("margin:20px", "margin:0 auto", "padding:0 0.5in", "margin-top:300pt"):
            assert _texts(_parse(f'<div style="{style}">{page}</div>'))[-1:] == ["Four."], style
        # In a narrow column it may take any number of lines.
        for style in ("margin:0 101px", "padding-left:20%", "margin-left:inherit", "margin:9vw"):
            assert _texts(_parse(f'<div style="{style}">{page}</div>')) == [], style
        nested = '<div style="padding:0 30px">' * 4 + page + "</div>" * 4
        assert _texts(_parse(nested)) == []
        padded = page.replace(low, f"{low};padding-top:60px")
        assert _texts(_parse(padded)) == []


def test_only_new_lines_end_the_reach_of_a_low_box() -> None:
    low = '<div style="height:0">Note.</div>'
    for line in (
        *("One <s>two</s> three", "One <ins>two</ins> three", "One <code>two</code> three"),
        *("One<wbr>two<wbr>three", "One <span>two</span> three", "One <img> two <img> three"),
        *("One <div hidden>x</div> two", 'One<br style="display:none">two', "One <x-a>two</x-a>"),
        'One <div style="display:inline">two</div> <div style="display:inline">three</div>',
        'One <div style="display:inline-block">two</div>',
        *("One <span hidden><br></span>two", 'One <b style="display:none"><i><br></i></b>two'),
        *("One <button>two</button> three", "One <marquee>two</marquee> three"),
        "One <button>two<br>three</button> four",
    ):
        assert _texts(_parse(f"{low}<div>{line}</div>")) == [], line
        assert _texts(_parse(f"{low}<div>{line}</div><div>Next.</div>")) == ["Next."], line
    assert _texts(_parse(f"{low}<div>One.<br>Two.</div><div>Next.</div>"))[-1] == "Next."
    for style in ("float:left", "display:inline-block", "display:inline-table"):
        for inside in ("<br>", "<div></div>", "<p></p>"):
            apart = f'<div>One <span style="{style}">{inside}</span>two</div>'
            assert _texts(_parse(low + apart)) == [], (style, inside)
    columns = "".join(f'<div style="float:left">{text}</div>' for text in ("Q1", "Q2", "Q3", "Net"))
    assert _texts(_parse(low + columns)) == []
    # A margin in a line may push the rest of it to the next one.
    wide = '<b style="margin-left:90px">x</b> ' * 9
    for box in (
        f'<div style="height:0">{wide}</div>',
        f'<div style="height:0"><i>{wide}</i></div>',
    ):
        assert _texts(_parse(f"{box}<div>One.</div>" + "<div>Two.</div>" * 9)) == []


def test_each_kind_of_block_and_line_break_starts_a_line_after_a_low_box() -> None:
    low = '<div style="height:0">Note.</div>'
    for lines in (
        '<span style="display:block">One.</span><span style="display:block">Two.</span>',
        '<div style="display:flow-root">One.</div><div style="display:flow-root">Two.</div>',
        '<div>One.</div><br style="clear:both">Two.',
        '<div>One.</div><br style="page-break-before: always;">Two.',
        *("<div>One.</div>Two.", "<div><div>One.</div></div>Two."),
    ):
        assert _texts(_parse(low + lines))[-1:] == ["Two."], lines
    assert _texts(_parse(f'{low}One <br style="clear:both;display:none">two.')) == []
    assert _texts(_parse(f"{low}One <span hidden><div>x</div></span>two.")) == []
    for style in ("margin:0", "margin:0;padding:0", "page-break-before:always", "mso-a:b"):
        page = f'<body style="{style}">{low}<div>One.</div><div>Two.</div>'
        assert [span.text for span in parse_filing(page.encode()).spans] == ["Two."], style
    ignored = low.replace("height:0", "height:0;logical-height:9px")
    assert _texts(_parse(f"{ignored}<div>One.</div><div>Two.</div>")) == ["Two."]


def test_leading_inline_fact_is_part_of_the_same_overlapping_line() -> None:
    low = '<div style="height:0">Revenue fell 12%.</div>'
    other = "<div><ix:nonNumeric>Revenue</ix:nonNumeric> rose 12%.</div>"
    assert _texts(_parse(f"{low}{other}<div>Next.</div>")) == ["Next."]


@pytest.mark.parametrize(
    ("between", "shows"),
    [
        ("<div>{}</div>", True),
        ("<div><section>{}</section></div>", True),
        ('<div style="font-size:10pt">{}</div>', True),
        ('<div style="Margin:0 20px; color:red;width:50px;"><div style="">{}</div></div>', True),
        ('<div style="font-size:10pt;float:left">{}</div>', False),
        ('<div style="color:red/**/;/**/float:left">{}</div>', False),
        ('<div style="color:red;transform:scale(1)">{}</div>', False),
        ('<div style="text-indent:20px">{}</div>', False),
        ('<div style="overflow:hidden">{}</div>', False),
        ('<div style="float:left">{}</div>', False),
        ('<div style="display:flow-root"><div>{}</div></div>', False),
        ('<div style="columns:2"><div>{}</div></div>', False),
    ],
)
def test_a_deeper_spanner_has_the_whole_width_through_plain_blocks(
    between: str, shows: bool
) -> None:
    spanner = '<div style="column-span:all;columns:8">Revenue grew.</div>'
    page = f'<div style="columns:8">{between.format(spanner)}</div>'
    assert _texts(_parse(page)) == (["Revenue grew."] if shows else [])


def test_zero_line_height_directly_inside_columns_uses_one_column_width() -> None:
    text = "Revenue grew and costs fell in the quarter."
    page = '<div style="{};line-height:0">{}</div>'
    assert _texts(_parse(page.format("columns:3", text))) == []
    assert _texts(_parse(page.format("columns:3", "Revenue grew."))) == ["Revenue grew."]
    assert _texts(_parse(page.format("columns:1", text))) == [text]
    assert _texts(_parse(page.format("columns:3;white-space:nowrap", text))) == [text]


def test_zero_line_height_can_overlap_even_short_text_in_a_narrow_box() -> None:
    text = "Revenue <b>declined</b> last quarter."
    box = '<div style="font:16px/0 monospace;width:{}ch">' + text + "</div>"
    assert _texts(_parse(box.format(10))) == []
    assert _texts(_parse(box.format(60))) == ["Revenue declined last quarter."]
    assert _texts(_parse(box.format(-10))) == ["Revenue declined last quarter."]
    nested = f'<div style="width:10ch"><div style="line-height:0">{text}</div></div>'
    assert _texts(_parse(nested)) == []
    for parent, child in (
        ("width:10ch", "width:60ch"),
        ("width:10ch", "white-space:nowrap"),
        ("width:10ch;white-space:nowrap", ""),
    ):
        page = f'<div style="{parent}"><div style="line-height:0;{child}">{text}</div></div>'
        assert _texts(_parse(page)) == ["Revenue declined last quarter."], (parent, child)
    for width in (
        "width:10ch;width:60ch",
        "width:60ch!important;width:10ch",
        "width:10ch;min-width:60ch",
        "max-width:10ch;max-width:none",
        "width:10ch;white-space:nowrap",
    ):
        page = f'<div style="font:16px/0 monospace;{width}">{text}</div>'
        assert _texts(_parse(page)) == ["Revenue declined last quarter."], width


def test_any_width_tells_whether_a_low_line_wraps() -> None:
    text = "Revenue declined last quarter."
    page = '<div style="line-height:0;{}">' + text + "</div>"
    for width in (
        *("width:80px", "width:60pt", "width:1in", "width:5em", "max-width:80px", "width:10%"),
        *("width:9vw", "width:min-content", "width:calc(1px + 1em)", "padding:0 370px"),
        *("width:400px;font-size:40px", "width:400px;font-size:300%", "width:80px;min-width:9px"),
    ):
        assert _texts(_parse(page.format(width))) == [], width
        nested = f'<div style="{width}">{page.format("")}</div>'
        assert _texts(_parse(nested)) == [], width
    for width in (
        *("width:400px", "width:300pt", "width:5in", "width:30em", "width:50%", "width:auto"),
        *("width:80px;min-width:400px", "width:80px;white-space:nowrap", "margin:0 auto"),
        *("width:80px;white-space:pre", "width:300px;font-size:8pt", "max-width:none"),
    ):
        assert _texts(_parse(page.format(width))) == [text], width
    child = f'<div style="width:10ch">{page.format("width:400px")}</div>'
    assert _texts(_parse(child)) == [text]
    spaces = page.format("width:320px").replace(" declined ", " " * 40 + "declined" + " " * 40)
    assert _texts(_parse(spaces)) == [text]


def test_line_breaks_that_a_style_keeps_lie_over_each_other() -> None:
    lines = "Revenue was 123.\nCosts were 456."
    for style in ("pre", "pre-line", "pre-wrap", "break-spaces", "preserve nowrap", "var(--x)"):
        page = f'<div style="line-height:0;white-space:{style}">{{}}</div>'
        for text in (
            lines,
            lines.replace("\n", "<b>\n</b>"),
            lines.replace("\n", "\n<b>") + "</b>",
        ):
            assert _texts(_parse(page.format(text))) == [], (style, text)
        assert _texts(_parse(page.format("\nRevenue rose.\n"))) == ["Revenue rose."], style
    assert _texts(_parse(f'<pre style="line-height:0"><div>{lines}</div></pre>')) == []
    for style in ("normal", "nowrap", "initial"):
        page = f'<div style="line-height:0;white-space:{style}">{lines}</div>'
        assert _texts(_parse(page)) == [lines.replace("\n", " ")], style


def test_collapsed_space_counts_toward_wrapping_across_inline_markup() -> None:
    box = '<div style="font:16px/0 monospace;width:10ch">{}</div>'
    for words in ("Sales climb", "Sales <b>climb</b>", "<b>Sales</b> <i>climb</i>"):
        assert _texts(_parse(box.format(words))) == [], words
    assert _texts(_parse(box.format("Sales<b>climb</b>"))) == ["Sales climb"]


def test_a_long_word_can_overflow_a_thin_line_without_wrapping() -> None:
    box = '<div style="font:16px/0 monospace;width:80px">Consolidated</div>'
    assert _texts(_parse(box)) == ["Consolidated"]
    split = box.replace("width:", "word-break:break-all;width:")
    assert _texts(_parse(split)) == []
    assert _texts(_parse(split.replace("width:", "word-break:normal;width:"))) == ["Consolidated"]
    assert _texts(_parse(split.replace("width:", "overflow-wrap:normal;width:"))) == []
    page = '<div style="line-height:0;width:80px;{}">Consolidated</div>'
    around = '<div style="{}"><div style="line-height:0;width:80px">Consolidated</div></div>'
    for style in (
        *("line-break:anywhere", "line-break:var(--x,anywhere)", "word-break:var(--x,break-all)"),
        *("overflow-wrap:var(--x, anywhere)", "word-wrap:break-word", "hyphens:auto"),
        *("word-break:break-all;word-break:foo", "--x:a;word-break:var(--x)"),
        "line-break:anywhere!important;line-break:auto",
        *("-epub-word-break:break-all", "-webkit-line-break:anywhere", "-ms-word-wrap:break-word"),
        *("-webkit-hyphens:auto", "-moz-hyphens:var(--x,auto)", "hyphens:auto;-ms-hyphens:none"),
        "word-break:break-all;-ms-word-break:var(--x,normal)",
        *("word-break:break-all;-ms-word-break:var(--x)", "hyphens:auto;-ms-hyphens:var(--x,none)"),
    ):
        assert _texts(_parse(page.format(style))) == [], style
        assert _texts(_parse(around.format(style))) == [], style
    for style in (
        *("line-break:strict", "line-break:anywhere;line-break:auto", "word-break:var(--x)"),
        *(f"word-break:break-all;word-break:{reset}" for reset in ("revert", "revert-layer")),
        *("overflow-wrap:anywhere;overflow-wrap:revert", "hyphens:auto;hyphens:manual"),
        *("-webkit-hyphens:auto;hyphens:none", "-webkit-line-break:after-white-space"),
    ):
        assert _texts(_parse(page.format(style))) == ["Consolidated"], style
    inside = around.replace("line-height:0;", "line-height:0;word-break:revert;")
    assert _texts(_parse(inside.format("word-break:break-all"))) == []


def test_a_low_line_may_end_at_a_break_that_does_not_show() -> None:
    box = '<div style="line-height:0;width:80px">{}</div>'
    for sign in ("&ZeroWidthSpace;", "&shy;"):
        for words in (
            "{}<b>Statements</b>",
            "<b>{}Statements</b>",
            "<b>{}</b>Statements",
            "{}Statements",
        ):
            text = "Consolidated" + words.format(sign)
            assert _texts(_parse(box.format(text))) == [], text
        assert len(_texts(_parse(box.format(f"Consolidated{sign}")))) == 1
    for whole in ("Consolidated<b>Statements</b>", "Consolidated<b>&NoBreak;Statements</b>"):
        assert len(_texts(_parse(box.format(whole)))) == 1, whole


def test_a_style_that_keeps_spaces_may_still_wrap_a_low_line() -> None:
    page = '<div style="line-height:0;width:80px;{}">Revenue declined last quarter.</div>'
    lines = page.replace("Revenue declined", "Rev.\nNet").replace("80px", "400px")
    for style in ("preserve", "preserve-breaks", "break-spaces", "preserve!important", "foo"):
        kept = f"white-space-collapse:{style}"
        assert _texts(_parse(page.format(kept))) == [], style
        assert _texts(_parse(lines.format(f"white-space:normal;{kept}"))) == [], style
        assert _texts(_parse(lines.format(f"white-space:nowrap;{kept}"))) == [], style
    long = f'<div style="line-height:0;white-space-collapse:preserve">{"Costs fell. " * 20}</div>'
    assert _texts(_parse(long)) == []


def test_only_the_size_that_counts_tells_whether_a_low_line_wraps() -> None:
    text = "Revenue declined last quarter."
    page = '<div style="line-height:0;width:400px;font-size:{}">' + text + "</div>"
    for size in (
        *("inherit", "initial", "unset", "60px;font-size:10px", "10px!important;font-size:60px"),
        *("10px;font-size:60foo", "60px;font:9pt Arial", "60px;font-size:inherit"),
    ):
        assert _texts(_parse(page.format(size))) == [text], size
    for size in ("10px;font-size:60px", "60px!important;font-size:10px", "60px;font-size:var(--x)"):
        assert _texts(_parse(page.format(size))) == [], size
    low = '<div style="height:0;font-size:{}">Note.</div><div>One.</div><div>Two.</div>'
    assert _texts(_parse(low.format("60px;font-size:16px"))) == ["Two."]
    assert _texts(_parse(low.format("16px;font-size:60px"))) == []


def test_other_blocks_start_a_line_after_a_low_box() -> None:
    low = '<div style="height:0">Note.</div>'
    for tag in "address article blockquote dd dt li section center figure header main ul".split():
        blocks = f"<{tag}>One.</{tag}><{tag}>Two.</{tag}>"
        assert _texts(_parse(low + blocks + "<p>Up.</p>")) == ["Two.", "Up."], tag
        inline = blocks.replace(f"<{tag}>", f'<{tag} style="display:inline">')
        assert _texts(_parse(f"{low}<div>{inline}</div>")) == [], tag
        floating = blocks.replace(f"<{tag}>", f'<{tag} style="float:left">')
        assert _texts(_parse(low + floating)) == [], tag
    items = "<ul><li>One.</li><li>Two.</li><li>Three.</li></ul><div>Next.</div>"
    assert _texts(_parse(low + items)) == ["Two.", "Three.", "Next."]


def test_all_from_another_function_hides_no_less() -> None:
    page = '<div style="visibility:hidden"><p style="all:{}">Draft</p></div>'
    for value in (
        "env(safe-area-inset-top)",
        "attr(a)",
        "var(--x, var(--y))",
        "var(--x,var(--y,var(--z)))",
    ):
        assert _texts(_parse(page.format(value))) == [], value
    assert _texts(_parse(page.format("var(--x, var(--y, initial))"))) == ["Draft"]


def test_one_line_is_not_over_itself() -> None:
    line = '<div style="line-height:0">{}</div>'
    assert _texts(_parse(line.format("Net <b>income</b> rose."))) == ["Net income rose."]
    pre = '<div style="font:16px/0 monospace;white-space:pre">{}</div>'
    assert _texts(_parse(pre.format("Revenue was 123." * 3 + "\n" + "Revenue was 456." * 3))) == []
    for text in (
        "Net<br>income",
        'Net <b style="display:block">income</b>',
        '<b style="display:block">Net</b> income',
        f"Net <b>{'income ' * 14}</b>",
        f"Net {'<b>income</b> ' * 14}",
    ):
        assert _texts(_parse(line.format(text))) == [], text


def test_a_height_that_a_browser_ignores_hides_nothing() -> None:
    for prop in ("logical-height", "max-logical-height", "-webkit-height", "-webkit-block-size"):
        page = f'<div style="{prop}:0">Revenue rose.</div><div>Next.</div>'
        assert _texts(_parse(page)) == ["Revenue rose.", "Next."], prop
    for low in ("height:-1px", "max-height:-1px", "line-height:-1", "height:-0.5em"):
        texts = _texts(_parse(f'<div style="{low}">Revenue rose.</div><div>One.</div>'))
        assert texts == ["Revenue rose.", "One."], low


def test_a_long_value_is_doubtful_and_read_in_linear_time() -> None:
    long = "1." * 500_000  # Quadratic work on it would take hours.
    for name in ("margin", "left", "zoom", "font-size", "color", "font", "font-family"):
        for value in (long, "1/" * 500_000):
            assert _texts(_parse(f'<div style="{name}:{value}">Draft</div><div>Up</div>')) == ["Up"]


def test_a_visible_row_group_shows_in_a_collapsed_table() -> None:
    group = '<tbody style="visibility:visible"><tr><td>Cash</td></tr></tbody>'
    assert _texts(_parse(f'<table style="visibility:collapse">{group}</table>')) == ["Cash"]


def test_a_template_ends_the_table_left_open_in_it() -> None:
    assert _texts(_parse("<template><table><tr><td>Draft</template><p>Up.</p>")) == ["Up."]


@pytest.mark.parametrize(
    "html",
    [
        "<div><h2>Results</div><div>Revenue grew.</div>",
        "<table><tr><td><h2>Results</td></tr></table><div>Revenue grew.</div>",
        "<table><tr><td><h2>Results<td></table><div>Revenue grew.</div>",
    ],
)
def test_a_heading_left_open_ends_with_the_element_around_it(html: str) -> None:
    parsed = _parse(html)
    assert "Revenue grew." in _texts(parsed)
    assert [section.heading for section in parsed.sections][1:] == ["Results"]


@pytest.mark.parametrize("left_open", ["<table><tr><td>Draft", "<table><tr>", "<h2>Draft"])
def test_what_a_template_leaves_open_does_not_swallow_later_blocks(left_open: str) -> None:
    after = f"<template>{left_open}</template><div>Revenue grew.</div>"
    assert _texts(_parse(after)) == ["Revenue grew."]


def test_a_table_left_open_in_a_template_does_not_end_the_one_around_it() -> None:
    inner = "<template><table><tr><td>Draft</template>"
    parsed = _parse(f"<table><tr><td>A{inner}</td><td>B</td></tr></table>")
    assert [table.rows for table in parsed.tables] == [(("A", "B"),)]


@pytest.mark.parametrize("hiding", ["hidden", 'style="display:none"', 'style="font-size:0"'])
@pytest.mark.parametrize(
    ("html", "texts"),
    [
        ("<div>Up <div><b {}>Draft</div> 999 million.</div>", ["Up"]),
        ("<p><b {}>Draft</p><p>Draft.</p>", []),
        ("<div><span><b {}>Draft</span> 999</div><div>Draft</div>", []),
        ("<div><div><b {}>Draft</div> 999 <i>x</i></b> Up</div>", ["Up"]),
        ("<ul><li><b {}>Draft<li>Draft</b> Up</ul>", ["Up"]),
        (
            '<div>Up <div><font {}>Draft<font face="a">a<font face="b">b<font face="c">c</div>'
            " 999</div>",
            ["Up"],
        ),
        ("<div><div><b {}>Draft</div><marquee>999</marquee></b> Up</div>", ["Up"]),
        (
            "<div><div><b {}>Draft</div><button style=font-size:inherit>999</button></b> Up</div>",
            ["Up"],
        ),
        # Only three that are alike open again, so none pushes out the hidden one.
        ("<div><div><b {}><b><b><b>Draft</div> 999</div>", []),
        ("<div><div><b {}><b><b><b>Draft</div></b></b></b> 999</b> Up</div>", ["Up"]),
        # The end of a cell or a template ends it for good.
        ("<table><tr><td><b {}>Draft</td></tr></table><div>Up</div>", ["Up"]),
        ("<template><div><b {}>Draft</div></template><div>Up</div>", ["Up"]),
    ],
)
def test_an_unclosed_hidden_formatting_element_hides_what_follows(
    html: str, texts: list[str], hiding: str
) -> None:
    assert _texts(_parse(html.format(hiding))) == texts


@pytest.mark.parametrize("tag", ["a", "nobr"])
def test_a_link_ends_the_open_one_before_it(tag: str) -> None:
    html = f"<p><{tag} hidden>Draft<{tag}>Shown</{tag}> text.</p><p>Later.</p>"
    assert _texts(_parse(html)) == ["Shown text.", "Later."]
    closed = f'<div><{tag} style="display:none"/>Draft<{tag}>Shown</{tag}></div><div>Later.</div>'
    assert _texts(_parse(closed)) == ["Shown", "Later."]


def test_too_many_unclosed_elements_hold_back_new_passages() -> None:
    many = "".join(f"<b class=c{i}>" for i in range(120))
    assert _texts(_parse(f"<div><div><b hidden>{many}Draft</div> 999</div>")) == []


@pytest.mark.parametrize("tag", ["audio", "canvas", "meter", "object", "progress", "video"])
def test_fallback_text_is_not_a_passage(tag: str) -> None:
    html = f"<div>Up <{tag}>999</{tag}> on</div><{tag}>Draft</{tag}><div>Later.</div>"
    assert _texts(_parse(html)) == ["Up", "on", "Later."]


def test_a_font_size_attribute_shows_text_inside_a_size_of_zero() -> None:
    zero = '<div style="font-size:0"><font size="{}"{}><p>Revenue grew.</p></font></div>'
    for size in ("3", "+1", " 7pt"):
        assert _texts(_parse(zero.format(size, ""))) == ["Revenue grew."]
    assert _texts(_parse(zero.format("bogus", ""))) == []
    assert _texts(_parse(zero.format("3", ' style="font-size:0"'))) == []


def test_visible_colors_show_inside_white_text() -> None:
    for inner in ("color:black", "background:navy"):
        html = f'<div style="color:white">Draft<div style="{inner}">Revenue grew.</div></div>'
        assert _texts(_parse(html)) == ["Revenue grew."]


@pytest.mark.parametrize(
    "sheet",
    [
        "<style>.x{display:none}</style>",
        "<style>.x{color:navy}</style><style>div{background:navy}</style>",
        '<link rel="stylesheet" href="a.css">',
        "<ix:header><style>.x{display:none}</style></ix:header>",
    ],
)
def test_a_style_sheet_holds_back_new_passages_only(sheet: str) -> None:
    table = "<table><tr><td>Revenue</td><td>5</td></tr></table>"
    html = f'{sheet}<div class="x">Draft figure.</div>{table}<p>Seen.</p>'
    assert _texts(_parse(html)) == ["Revenue 5", "Seen."]


def test_text_that_waits_for_a_script_or_an_old_browser_is_not_a_passage() -> None:
    for tag in ("div popover", 'div popover="manual"', "noframes", "noembed", "iframe"):
        assert _texts(_parse(f"<{tag}>Draft</{tag.split()[0]}><div>Up</div>")) == ["Up"]


def test_a_template_in_a_heading_does_not_end_it() -> None:
    parsed = _parse("<h2>Item 7<template>x</template> Results</h2><div>Up</div>")
    assert [section.heading for section in parsed.sections][1:]
    assert _texts(parsed) == ["Up"]


def test_a_line_height_size_restores_text_but_is_doubtful() -> None:
    zero = '<div style="font-size:0;line-height:12px">{}</div>'
    assert _texts(_parse(zero.format('<p style="font-size:1lh">Revenue grew.</p>'))) == [
        "Revenue grew."
    ]
    assert _texts(_parse(zero.format('<div style="font-size:1lh">Draft</div>'))) == []
    assert _texts(_parse(zero.format('<p style="font-size:-1lh">Draft</p>'))) == []


@pytest.mark.parametrize(
    "block",
    [
        "Revenue grew in every région this year.<br><br>" * 400,
        "Revenue grew in every région this year. " * 400,
        "é" * 9000,
        "Costs " + '<div style="display:inline">$12345</div>' * 2000,
    ],
)
def test_a_long_block_is_split_into_passages_that_can_be_embedded(block: str) -> None:
    parsed = _parse(f"<div>{block}</div>")
    texts = _texts(parsed)
    assert len(texts) > 1 and all(0 < len(text.encode()) <= 8192 for text in texts)
    if "$" in block:
        assert " ".join(texts).split() == ["Costs", *["$12345"] * 2000]
        return
    assert "".join("".join(texts).split()) == "".join(block.replace("<br>", "").split())
    if " " in block:  # Only between words.
        assert " ".join(texts).split() == block.replace("<br>", " ").split()


def test_the_hidden_attribute_hides_whatever_the_style_says() -> None:
    html = '<p hidden style="color:red">Draft.</p><p>Seen.</p>'
    assert _texts(_parse(html)) == ["Seen."]


def test_a_hidden_fact_is_kept_but_its_paragraph_is_not_a_passage() -> None:
    parsed = _parse(_IX_HEADER + f"<div hidden>Assets were {_FACT.format('7')}.</div><p>Seen.</p>")
    assert [fact.raw_text for fact in parsed.facts] == ["7"]
    assert sorted(_texts(parsed)) == ["7", "Seen."]


def test_a_hidden_figure_that_fills_its_row_is_not_offered_as_prose() -> None:
    """Retrieval takes any span for prose that is not the anchor of a row."""
    row = f"<tr><td style='display:none'>{_FACT.format('777')}</td></tr>"
    parsed = _parse(_IX_HEADER + f"<table>{row}</table>")
    anchor = str(uuid.uuid5(uuid.UUID(parsed.tables[0].id), "row|0"))
    assert [(span.id, span.text) for span in parsed.spans] == [(anchor, "777")]
    assert parsed.facts[0].span_id == anchor
    nil = row.replace("contextRef", 'xsi:nil="true" contextRef')
    assert _texts(_parse(_IX_HEADER + f"<table>{nil}</table>")) == []


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("sec_excerpt_*.html")), ids=lambda p: p.stem)
def test_committed_sec_excerpts_verify(path: pathlib.Path) -> None:
    _verify(parse_filing(path.read_bytes()))


def test_a_heading_left_open_at_the_end_of_the_filing_has_a_section() -> None:
    for end in ("", "</body></html>"):
        parsed = _parse(f"<h1>Risk Factors</h1><p>x</p><h2>Results<div>Revenue grew.</div>{end}")
        assert [section.heading for section in parsed.sections][1:] == ["Risk Factors", "Results"]
        (span,) = (span for span in parsed.spans if span.text == "Revenue grew.")
        assert span.section_id == parsed.sections[-1].id


def test_a_fact_lies_in_one_section_when_a_heading_opens_in_it() -> None:
    def fact(content: str) -> str:
        return f"{_IX_HEADER}<p>Before.</p><div>{_FACT.format(content)}</div><p>After.</p>"

    for content, titles in (
        ("7<h2>Results</h2>8", ["Results"]),
        ("7<h2>Results</h2>8<h2>Costs</h2>9", ["Results", "Costs"]),
    ):
        parsed = _parse(fact(content))  # It checks the section of each span.
        assert [section.heading for section in parsed.sections][1:] == titles
        (found,), first = parsed.facts, parsed.sections[1]
        assert found.section_id == first.id and first.start_char == found.start_char
        (after,) = (span for span in parsed.spans if span.text == "After.")
        assert after.section_id == parsed.sections[-1].id
    (found,) = _parse(f"{_IX_HEADER}<p>x</p>{_FACT.format('7<h2>Results<div>8</div>')}").facts
    assert found.raw_text.startswith("7")


@pytest.mark.parametrize(
    ("content", "title"),
    [
        (f"0<h2>Results</h2><p>Up.</p>{_ROW}<h2>Costs</h2><p>Down.</p>", "Results"),
        (f"0<h2>Results</h2><p>Up.</p><h2>Costs</h2>{_ROW}", "Results"),
        (f"0{_ROW}<p>Up.</p><h2>Costs</h2><p>Down.</p>", "Costs"),
        (f"{_ROW}<p>Up.</p><h2>Costs</h2><p>Down.</p>", "Costs"),
    ],
)
def test_a_table_in_a_fact_that_holds_headings_keeps_its_rows(content: str, title: str) -> None:
    fact = _FACT.replace(">{", ' format="ixt:fixed-zero">{').format(content)
    parsed = _parse(f"{_IX_HEADER}<h2>First</h2><p>Before.</p>{fact}<p>After.</p>{_ROW}")
    titles = {section.id: section.heading for section in parsed.sections}
    found = {span.text: titles[span.section_id] for span in parsed.spans}
    assert found["Up."] == title and found["Before."] == "First" and found["After."] == "Costs"
    rows = [titles[span.section_id] for span in parsed.spans if span.text == "Cash 12"]
    assert rows == [title, "Costs"] == [titles[table.section_id] for table in parsed.tables]


@pytest.mark.parametrize("within", ["", _ROW])
def test_a_table_after_a_fact_whose_last_heading_is_open_keeps_its_rows(within: str) -> None:
    fact = _FACT.replace(">{", ' format="ixt:fixed-zero">{')
    fact = fact.format(f"0<h2>Results</h2><p>Up.</p><h2>Costs{within}")
    parsed = _parse(f"{_IX_HEADER}{fact}{_ROW}<p>After.</p>")
    titles = {section.id: section.heading for section in parsed.sections}
    rows = [titles[span.section_id] for span in parsed.spans if span.text == "Cash 12"]
    assert rows == ["Results"] * bool(within) + ["Costs"]
    assert rows == [titles[table.section_id] for table in parsed.tables]


def test_a_heading_left_open_takes_only_the_text_before_its_first_block() -> None:
    blocks = "<div>Revenue grew.</div><div>Costs fell.</div>"
    for html, titles in (
        (f"<div><h2>Results{blocks}</div>", ["Results"]),
        (f"<div><h2><div>Results</div>{blocks}</div>", ["Results"]),
        ("<div><h2>Results<p>Revenue grew.</p><p>Costs fell.</p></div>", ["Results"]),
        (f"<h2>Results{blocks}<h2>Costs</h2>", ["Results", "Costs"]),
    ):
        parsed = _parse(f"{html}<p>On</p>")
        assert _texts(parsed) == ["Revenue grew.", "Costs fell.", "On"]
        assert _headings(parsed) == [ROOT_HEADING, *titles]
    hidden = '<div hidden>Draft</div><div style="display:none">Draft</div>'
    parsed = _parse(f"<div><h2>{hidden}<div>Results</div>{blocks}</div><p>On</p>")
    assert _texts(parsed) == ["Revenue grew.", "Costs fell.", "On"]
    assert _headings(parsed) == [ROOT_HEADING, "Results"]
    parsed = _parse(f"<div><h2>{hidden}</div><p>On</p>")
    assert (_texts(parsed), _headings(parsed)) == (["On"], [ROOT_HEADING])
    parsed = _parse(f"<h2>Results{blocks}</h2><p>On</p>")
    assert _texts(parsed) == ["On"]
    assert _headings(parsed) == [ROOT_HEADING, "Results\nRevenue grew.\nCosts fell."]


@pytest.mark.parametrize(
    ("html", "texts"),
    [
        ("<div><h2>Results<p>Revenue grew.</p></div><p>On</p>", ["Revenue grew.", "On"]),
        ("<h2>Results<p>Revenue grew.</p></h2><p>On</p>", ["Revenue grew.", "On"]),
        ("<div><h2>A<p>Up</p><h3>B<p>On</p></div>", ["Up", "On"]),
        ("<p>One<h2>H</h2>Two</p><p>On</p>", ["One", "H\nTwo", "On"]),
        (f"<div><h2>Results{_ROW}</div><p>On</p>", ["Cash 12", "On"]),
        (f"{_IX_HEADER}<h2>Assets {_FACT.format(5)}</h2><p>On</p>", ["On", "5"]),
        (f"{_IX_HEADER}<div><h2>Assets {_FACT.format(5)}</div><p>On</p>", ["On", "5"]),
    ],
)
def test_a_passage_lies_in_the_section_of_a_heading_around_it(html: str, texts: list[str]) -> None:
    assert _texts(_parse(html)) == texts  # Which checks the sections too.


def test_a_painted_box_over_other_text_gives_no_new_passage() -> None:
    box = '<div>Draft</div><p>Up</p><div style="{}">{}</div>'
    for style in (
        *("position:absolute;top:0;left:0;width:100%;height:99px", "position:fixed;top:0"),
        *("position:relative;top:-99px;height:99px", "margin-top:-99px;height:99px"),
        *("transform:translateY(-50px)", "position:relative;top:50px", "position:sticky"),
    ):
        assert _texts(_parse(box.format(f"{style};background:white", ""))) == ["Up"]
        inside = '<div style="background:white;height:99px"></div>'
        assert _texts(_parse(box.format(style, inside))) == ["Up"]
    grid = (
        '<div style="display:grid"><div style="{}">A</div><div style="{};background:white">B</div>'
    )
    grid += "</div><div>Up</div>"
    for place, other in (
        *(("grid-area:1/1", "grid-area:1/1"), ("grid-area:1/1", "grid-row:1;grid-column:1")),
        *(("grid-area:x", "grid-area:y"), ("grid-area:1/1", "grid-area:1/1/2/3")),
        *(("grid-area:1/1", "grid-area:var(--a)"), ("grid-area:2/2", "grid-area:-1/-1")),
        *(("grid-area:1/1", "grid-area:01/+1"), ("grid-area:1/1", "grid-area:1 var(--x)")),
        ("grid-area:9999999/1", "grid-area:9999998/1"),
        *(
            ("grid-area:1/1", "grid-row:auto/2;grid-column:auto/2"),
            ("grid-area:autox", "grid-area:y"),
        ),
        ("grid-area:1/1", "grid-row-end:2;grid-column-end:2"),
        ("grid-area:1/1", "grid-row:1;grid-column:2;grid-column-start:1"),
        ("grid-area:1/1;grid-area:1/2", "grid-area:1/2"),
        ("grid-row:1/3;grid-column:1", "grid-row:2;grid-column:1"),
    ):
        assert _texts(_parse(grid.format(place, other))) == ["Up"]
        inner = grid.replace('grid"><div', 'grid"><div style="display:contents"><div', 1)
        assert "A" not in _texts(_parse(inner.format(place, other)))
    for place, other in (
        *(("grid-area:1/1", "grid-area:1/2"), ("grid-column:1", "grid-column:1")),
        *(("grid-row:1", "grid-row:1"), ("grid-area:1/1", "grid-column:1"), ("", "grid-area:1/1")),
        ("grid-row:1;grid-column:span 2", "grid-row:1;grid-column:span 2"),
        ("grid-area:auto", "grid-area:auto"),
    ):
        assert _texts(_parse(grid.format(place, other))) == ["A", "B", "Up"]
    alone = '<div style="grid-column:1;grid-row:1;background:white">A</div><div>Up</div>'
    assert _texts(_parse(alone)) == ["A", "Up"]
    # HTML ignores the slash of such a tag, which stands for one element all the same.
    for first, name in (
        *(
            ('<img style="grid-area:1/1" src="a.png"/>', ""),
            ('<div style="grid-area:1/1"/>Up', "div"),
        ),
        ('<b style="grid-area:1/1"/>Up', "b"),
    ):
        end, up = (f"</{name}>", ["Up"]) if name else ("", [])
        for place, texts in (("1/2", [*up, "On"]), ("1/1", [])):
            pair = f'{first}{end}<div style="grid-area:{place}">On</div>'
            assert _texts(_parse(f'<div style="display:grid">{pair}</div>')) == texts, pair
    cells = '<div style="background:white">Up</div>' * 2
    assert _texts(_parse(f'<div style="display:grid;grid-row-gap:9px">{cells}</div>')) == ["Up"] * 2
    for style in ("position:relative;top:0.6em;background:black", "position:absolute;top:0"):
        assert _texts(_parse(box.format(style, ""))) == ["Draft", "Up"]
    after = '<div style="position:absolute">Up</div><div style="background:white">On</div>'
    assert _texts(_parse(after)) == ["Up", "On"]
    # Some filings hold everything in such a box. A word in it paints only behind itself.
    page = '<div style="position:absolute;top:0pt;width:100%"><div>Up <span style="{}">on</span>'
    assert _texts(_parse(page.format("background:#ffff00"))) == ["Up on"]
    assert _texts(_parse(page.format("background:#ffff00;padding:99px"))) == []
    assert (
        _texts(_parse(f"{page.format('background:#ffff00;display:block')}</div></div>After")) == []
    )


@pytest.mark.parametrize(
    "paint",
    [
        '<img style="background:white;height:99px">',
        *("<iframe></iframe>", "<video>x</video>", '<embed src="a.swf">'),
        '<div style="border-top:99px solid white"></div>',
        '<span style="float:left;width:999px;height:999px;background:white"></span>',
        '<div style="background:url(a.png)"></div>',
        '<div style="border-style:solid;border-width:1px var(--w)"></div>',
        '<div style="border:var(--w) solid rgb(calc((((9)))) 9 9)"></div>',
        '<div style="backdrop-filter:contrast(0)"></div>',
        '<div style="border:1px solid;border-image-source:url(a.png)"></div>',
        '<div style="border:1px solid;border-image-source:var(--image)"></div>',
        '<div style="-webkit-backdrop-filter:blur(9px)"></div>',
        '<div style="background-image:linear-gradient(white,white)"></div>',
        '<table background="a.png"><tr><td></td></tr></table>',
        '<table><tr><td background="a.png"></td></tr></table>',
        '<table><col background="a.png"><tr><td></td></tr></table>',
        '<table><col style="background:white"><tr><td></td></tr></table>',
        '<table><col bgcolor="white"><tr><td></td></tr></table>',
        *('<hr color="white" size="99">', '<hr noshade size="99">'),
        '<hr color="white" style="height:99px">',
        '<table background="a.png" style="background-color:transparent"><tr><td></td></tr></table>',
        '<table background="a.png" style="background-image:12px"><tr><td></td></tr></table>',
        '<table background="a.png" style="background:none;background:url(b.png)"></table>',
        '<hr color="white" size="99" style="background-image:none">',
        # These hide a cell, but not the paint of a column.
        *(
            f'<table><col bgcolor="white" style="{css}"><tr><td></td></tr></table>'
            for css in ("visibility:hidden", "opacity:0", "display:table-column")
        ),
        '<table><colgroup style="visibility:hidden"><col bgcolor="white"></colgroup></table>',
    ],
)
def test_other_paint_in_a_box_over_other_text_gives_no_new_passage(paint: str) -> None:
    box = f'<div>Draft</div><div style="{{}}">{paint}</div><p>Up</p>'
    assert _texts(_parse(box.format("position:absolute;top:0"))) == ["Up"]
    assert "Draft" in _texts(_parse(box.format("margin:0")))


@pytest.mark.parametrize(
    "paint",
    [
        '<table style="display:none"><col bgcolor="white"><tr><td></td></tr></table>',
        '<table hidden><col bgcolor="white"><tr><td></td></tr></table>',
        '<table style="visibility:hidden"><col bgcolor="white"><tr><td></td></tr></table>',
        '<table><col bgcolor="white" style="display:none"><tr><td></td></tr></table>',
        '<table><col bgcolor="white" hidden><tr><td></td></tr></table>',
        '<table><colgroup bgcolor="white" style="display:none"></colgroup></table>',
        '<table><colgroup style="display:none"><col bgcolor="white"></colgroup></table>',
        *(
            f'<table background="a.png" style="{css}"><tr><td></td></tr></table>'
            for css in ("background-image:none", "background:none", "background:transparent")
        ),
        '<hr color="white" size="99" style="background:none">',
    ],
)
def test_paint_that_does_not_show_covers_nothing(paint: str) -> None:
    box = f'<div>Results</div><div style="position:absolute;top:0">{paint}</div><p>Up</p>'
    assert _texts(_parse(box)) == ["Results", "Up"]


def test_an_open_dialog_may_cover_what_follows() -> None:
    page = "<dialog open{}>Final</dialog><div>Draft</div><p>Up</p>"
    for css in (
        *("width:100%", "position:fixed", "position:inherit", "position:foo", "position:revert"),
        *("position:static;position:absolute", "position:absolute!important;position:static"),
    ):
        assert _texts(_parse(page.format(f' style="{css}"'))) == ["Up"]
    for css in (
        *("position:static", "position:relative", "position:initial", "position:unset"),
        *("position:absolute;position:static!important", "position:absolute;position:static"),
    ):
        assert _texts(_parse(page.format(f' style="{css}"'))) == ["Final", "Draft", "Up"]
    assert _texts(_parse("<dialog>Final</dialog><div>Results</div>")) == ["Results"]


def test_a_box_that_paints_nothing_covers_nothing() -> None:
    over = '<div style="position:absolute;background:white">Draft</div>'
    for hiding in ("style=display:none", "style=opacity:0", "style=visibility:hidden", "hidden"):
        assert _texts(_parse(f"<div {hiding}>{over}</div><div>Up</div>")) == ["Up"]
    assert _texts(_parse(f"<template>{over}</template><div>Up</div>")) == ["Up"]
    frame = '<iframe style="position:absolute;{}"></iframe><div>Up</div>'
    assert _texts(_parse(frame.format("display:none"))) == ["Up"]
    assert _texts(_parse(frame.format("top:0"))) == []
    contents = over.replace("position", "display:contents;position")
    assert _texts(_parse(f"{contents}<div>Up</div>")) == ["Draft", "Up"]
    shown = over.replace("position", "visibility:visible;position")
    assert _texts(_parse(f'<div style="visibility:hidden">{shown}</div><div>Up</div>')) == []
    # A static box stays in its place.
    static = '<div style="position:static;top:-32px;background:white">On</div>'
    assert _texts(_parse(f"<div>Up</div>{static}<div>Up</div>")) == ["Up", "On", "Up"]


def test_text_that_blends_into_a_translucent_background_gives_no_new_passage() -> None:
    page = '<div style="background:{}"><div style="background:{};color:{}">Draft</div></div>'
    gray = "rgb(128,128,128)"
    for paper in ("rgba(255,255,255,0.5)", "#ffffff80", "hsla(0,0%,100%,0.5)"):
        assert _texts(_parse(page.format("black", paper, gray))) == []
        assert _texts(_parse(page.format("black", paper, "red"))) == ["Draft"]
        assert _texts(_parse(page.format("white", paper, gray))) == ["Draft"]


@pytest.mark.parametrize(
    ("css", "pulls"),
    [
        *(("margin-bottom:calc(12px + 4px)", False), ("margin-bottom:calc(20px - 4px)", False)),
        *(("margin-bottom:calc(4px - 40px)", True), ("margin-bottom:calc(-1 * 40px)", True)),
        *(("margin:-99px 0 calc(1px + 1px)", False), ("margin:0 0 calc(1px - 99px) 0", True)),
        *(("margin:0 var(--m)", True), ("margin-bottom:max(1px, 2px)", False)),
        ("box-shadow:0 0 1px rgb(var(--shadow-rgb, 0 0 0) / .2)", False),
        ("box-shadow:0 0 1px color-mix(in srgb, rgb(0 0 0) 50%, var(--c))", False),
        *(("box-shadow:0 0 0 var(--size) white", True), ("outline:1px solid var(--c)", False)),
        ("outline:var(--w) solid white", True),
        *(("outline:var(--w) solid rgb(255,255,255)", True), ("outline-width:var(--w)", True)),
        *(("margin-bottom:calc(10% - 100px)", True), ("margin-bottom:calc(9px - 1%)", True)),
        *(("margin-bottom:calc(9vmin - 99px)", True), ("margin-bottom:calc(9cqmin - 99px)", True)),
        *(("margin-bottom:calc(9in - 9in)", False), ("margin-bottom:calc(9in - 25cm)", True)),
        ("margin-bottom:calc(9000px - 9999px)", True),
        ("outline:var(--w) solid rgb(calc((((9)))) 9 9)", True),
        ("border:1px solid;border-image:url(a.png) 1/9px/calc(99px)", True),
        ("border:1px solid;border-image:linear-gradient(red 0%, blue 100%) 30", False),
        ("border:1px solid;border-image:url(a/b/c99.png) 30/9px/5px", False),
        ("backdrop-filter:none", False),
        *(("outline:1px solid var(--c, var(--d))", False), ("outline:1px solid attr(a)", False)),
        *(("margin-bottom:calc(9em - 40px)", True), ("margin-bottom:calc(9px * cos(9))", True)),
        *(("margin-bottom:calc(2 * 4px)", False), ("margin:0 0 max(((((1px)))), 2px)", True)),
    ],
)
def test_a_length_that_can_be_told_covers_only_if_it_is_large(css: str, pulls: bool) -> None:
    after = '<div style="background:white">B</div><div>On</div>'
    parsed = _parse(f'<div>Up</div><div style="{css}">A</div>{after}')
    # The margin above only hides what it moves.
    kept = [text for text in _texts(parsed) if text != "A"]
    assert kept == ([] if pulls else ["Up", "B", "On"])


def test_moves_and_shadows_that_may_cover_text_give_no_new_passage() -> None:
    white = "background:white"
    for html in (
        f'<div style="margin-top:-15px"><div style="margin-top:-15px;{white}">over</div></div>',
        '<div style="position:relative;top:15px"><div style="position:relative;top:15px">'
        f'<div style="{white}">over</div></div></div>',
        '<div style="box-shadow:0 0 0 99px white">over</div>',
        '<div style="outline:99px solid white">over</div>',
        *(
            f'<div style="position:relative;border:1px solid;{image}">over</div>'
            for image in (
                "border-image:linear-gradient(white,white) 1/99px/99px",
                "border-image:linear-gradient(white 0%,white 100%) 1/9px/9",
                "border-image:url(a/b.png) 1;border-image-outset:99px",
                "border-image:url(a.png) 1/9px/9e1",
                "border-image:var(--image)",
            )
        ),
        '<div style="-webkit-box-shadow:0 0 0 99px white">over</div>',
        '<div style="box-shadow:var(--shadow)">over</div>',
        f'<div style="opacity:0;margin-bottom:-99px">A</div><div style="{white}">B</div>',
        '<div style="position:relative">'
        f'<div style="position:inherit;top:-15px;margin-top:-15px;{white}">over</div></div>',
        '<div style="top:1e999px"><div style="position:relative;top:99px">'
        f'<div style="{white}">over</div></div></div>',
        f'<div style="margin-bottom:calc(0px - 99px)">A</div><div style="{white}">B</div>',
        f'<div style="margin:0 0 calc(0px - 99px) 0">A</div><div style="{white}">B</div>',
        f'<span style="padding:50px;{white}">over</span>',
        f'<hr style="position:absolute;top:0;height:99px;{white}">',
        f'<div style="margin-bottom:-99px">A</div><div style="position:relative;{white}">B</div>',
        f'<div style="margin:0 0 -99px">A</div><div style="{white}">B</div>',
    ):
        assert _texts(_parse(f"<div>Draft</div>{html}<p>Up</p>")) == ["Up"]
    for html in (
        f'<div style="margin-top:-5px"><div style="margin-top:-5px;{white}">over</div></div>',
        '<div style="box-shadow:0 4px 10px #00000033">over</div>',
        '<img src="logo.png" style="position:absolute;top:0">',
        f'<div style="margin-bottom:-2px">over</div><div style="{white}"></div>',
        f'<div style="margin:-99px 0 0;visibility:visible">over</div><div style="{white}"></div>',
    ):
        assert "Up" in _texts(_parse(f"<div>Up</div>{html}"))


def test_a_block_inside_a_line_does_not_split_the_passage() -> None:
    line = '<div>Net income was <div style="{}">$50</div> million.</div><div>On</div>'
    for inline in ("display:inline", "display:contents", "display:block;display:inline flow"):
        assert _texts(_parse(line.format(inline))) == ["Net income was\n$50\nmillion.", "On"]
    for block in ("display:block", "display:inline;display:block", "color:navy"):
        assert _texts(_parse(line.format(block))) == ["Net income was", "million.", "On"]
    # A tag that ends such a block with its own element ends the line too.
    span = '<span style="display:block">Revenue grew.'
    for html in (
        *(f"<b>{span}</b> Costs fell.", f"<i><b>{span}</i> Costs fell.</b>"),
        *(f"<i>{span}<i></i></i> Costs fell.", f"<b><i>{span}</b></i> Costs fell."),
    ):
        assert _texts(_parse(f"<div>{html}</div>")) == ["Revenue grew.", "Costs fell."]
    blocks = '<span style="display:block">Up</span><span style="display:block">On</span>'
    assert _texts(_parse(f"<div><b hidden>Draft<div></b>{blocks}</div></div>")) == ["Up", "On"]
    # So does one that ends another with its name.
    for tag, style in (("a", "display:block"), ("a", "float:left"), ("nobr", "display:block")):
        again = f'<div><{tag}/>Revenue grew.<{tag} style="{style}">Costs fell.</{tag}></div>'
        assert _texts(_parse(again)) == ["Revenue grew.", "Costs fell."], (tag, style)
    dashes = '<div>Tax <b>—</b> <b>—</b><span style="display:block">Costs fell.</span></div>'
    assert _texts(_parse(dashes)) == ["Tax — —", "Costs fell."]
    joined = f"<div><b>{span.replace('block', 'inline-block')}</b> Costs fell.</div>"
    assert _texts(_parse(joined)) == ["Revenue grew. Costs fell."]
    hidden = '<div hidden><b style="display:block">Draft</div>Revenue grew.</b>Costs fell.'
    assert _texts(_parse(f"<div>{hidden}</div>")) == ["Revenue grew.", "Costs fell."]
    # What has no box, or a place of its own beside the text, ends no line.
    for beside in (
        *('<img src="a" style="display:none;position:absolute">', '<img style="float:left">'),
        *(
            '<input type="Hidden" style="display:block">',
            '<span hidden style="float:left">x</span>',
        ),
        '<span style="display:none"><b style="display:block">x</b></span>',
        '<template><img style="display:block"></template>',
    ):
        amount = "".join(_texts(_parse(f"<div>Net revenue was {beside} $10,000</div>")))
        assert amount.startswith("Net revenue was") and amount.endswith("$10,000"), beside
    for between in ("display:block", "display:block;visibility:hidden"):
        parsed = _parse(f'<div>Net revenue <img style="{between}"> Costs</div>')
        assert _texts(parsed) == ["Net revenue", "Costs"]
    bullet = '<div><b><span style="display:block">•</b> One.</div>'
    assert _texts(_parse(bullet)) == ["• One."]
    for apart in ("float:left", "position:absolute", "position:fixed"):
        columns = f'<div style="display:inline;{apart}">One</div>' * 2
        assert _texts(_parse(columns)) == ["One", "One"]
    for joined in ("display:inline;float:none", "display:contents;float:left"):
        assert _texts(_parse(line.format(joined)))[0] == "Net income was\n$50\nmillion."
    for flex in ("inline-flex", "inline grid", "grid inline"):
        for figure in (
            f'<span style="display:{flex}"><b>12%</b></span>',
            f'<b style="display:{flex}">12%</b>',
        ):
            parsed = _parse(f"<div>Revenue rose {figure} this year.</div>")
            assert _texts(parsed) == ["Revenue rose 12% this year."]
    for word in ("None.", "Yes.", "2025.", "Civil."):
        spans = f'<span style="display:block">{word}</span><span style="display:block">On</span>'
        assert _texts(_parse(f"<div>{spans}</div>"))[-1] == "On"
    for spread in ("flex", "grid"):
        children = f'<div style="display:{spread}">{{}}</div>'.format
        assert _texts(_parse(children('<div style="display:inline">One</div>' * 2))) == ["One"] * 2
        assert _texts(_parse(children('<div style="display:contents">One</div>' * 2))) == [
            "One\nOne"
        ]
        for marker in (
            "\u2022",
            "o",
            "xxxviii.",
            "xliii.",
            "(a)",
            "(aa)",
            "(ccc)",
            "1.",
        ):  # As in 58 of the filings seen.
            item = f'<span>{marker}</span><div style="display:inline">Net income</div>'
            assert _texts(_parse(children(item))) == [f"{marker}\nNet income"]
    for spread in ("display:block", "display:table-cell", "float:left", "position:absolute"):
        span = f'<span style="{spread}">{{}}</span>'
        assert _texts(_parse(f"<div>{span.format('One')}{span.format('Two')}</div>")) == [
            "One",
            "Two",
        ]
        nested = f"<div>One <b>two {span.format('three')} four</b> five</div>"
        assert _texts(_parse(nested)) == ["One two", "three", "four five"]
        item = f"<div>{span.format('(iv)')}Net {span.format('income')}</div>"
        assert _texts(_parse(item)) == ["(iv) Net", "income"]
        assert _texts(_parse(f"<p>{span.format('One')}{span.format('Two')}</p>")) == ["One Two"]
    for joined in ("display:inline-block", "display:contents;float:left", "color:navy"):
        span = f'<span style="{joined}">One</span>'
        assert _texts(_parse(f"<div>{span}{span}</div>")) == ["One One"]
    inline = '<div style="display:inline">'
    assert _texts(_parse(f"<p>One.{inline}Two.</div> Three.")) == ["One.", "Two.\nThree."]
    assert _texts(_parse(f"{inline}<p>One.</div> Two.")) == ["One.", "Two."]
    items = '<div style="display:inline">One</div><p>Two</p><li style="display:inline">Three</li>'
    assert _texts(_parse(f"{items} four")) == ["One", "Two", "Three\nfour"]


def test_markup_that_a_browser_reads_as_text_still_separates_the_text() -> None:
    fallback = "<noscript><div>Enable scripting</div></noscript>"
    parsed = _parse(f"Reader{fallback}<div>Revenue grew.</div>")
    assert parsed.text == "Reader\nEnable scripting\nRevenue grew.\n"
    assert _texts(parsed) == ["Reader", "Revenue grew."]
