"""#478: prose and Item headings in filings that use <div> instead of <p> and <h1>-<h6>."""

from __future__ import annotations

import hashlib
import pathlib

import pytest

from fel_workers.ingestion.parser import ROOT_HEADING, ParsedDocument, parse_filing

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
BODY = "We depend on a small number of customers for most of our revenue. "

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


def _headings(parsed: ParsedDocument) -> list[str]:
    return [section.heading for section in parsed.sections]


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
        '<div style="display:none"/>',
        "<p hidden>",
        "<div><span hidden></div>",
        "<div hidden></span></p></div>",
    ],
)
def test_a_hiding_tag_that_ends_does_not_hide_the_rest_of_the_filing(stray: str) -> None:
    assert _texts(_parse(f"{stray}<div>Seen.</div><p>Also.</p>")) == ["Seen.", "Also."]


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
    assert _headings(_parse(empty + _filing(TEN_Q))) == [ROOT_HEADING, *TEN_Q]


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
    items = _parse("<h1 hidden>Draft</h1>" + _filing(TEN_K))
    assert _headings(items) == [ROOT_HEADING, *TEN_K]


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
        ("<dl><dd hidden>Draft<dl><dt>Inner</dl>Tail<dt>Shown</dl>", ["Shown"]),
        ("<dl><dd hidden><table><tr><td><dt>Draft</td></tr></table>x<dt>Shown</dl>", ["Shown"]),
        ("<ul><li hidden><section><li>Draft</section>x<li>Shown</ul>", ["Shown"]),
        ("<ul><li hidden>Draft<div>x<li>Shown</ul>", ["Shown"]),
        ("<table><tr hidden><td><p>Draft</p><tr><td><p>Cash 12</p></table>", ["Cash 12"]),
        ("<table><tr><td hidden><p>Draft</p><td><p>Cash 12</p></table>", ["Cash 12"]),
        ("<table><tbody hidden><tr><td><p>x</p><tbody><tr><td><p>y</p></table>", ["y"]),
        (
            "<table><tr hidden><td><table><tr><td><p>x</p></table><p>y</p><tr><td><p>z</p></table>",
            ["z"],
        ),
    ],
)
def test_optional_end_tags_bound_what_is_hidden(html: str, texts: list[str]) -> None:
    assert _texts(_parse(html)) == texts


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


def test_a_visible_row_in_a_collapsed_table_stays_hidden() -> None:
    row = '<tr style="visibility:visible"><td><p>Draft</p></td></tr>'
    for table in (row, f"<tbody>{row}</tbody>"):
        html = f'<table style="visibility:collapse">{table}</table><p>Seen.</p>'
        assert _texts(_parse(html)) == ["Seen."]
    shown = f'<tbody style="visibility:visible">{row}</tbody>'
    html = f'<table style="visibility:collapse">{shown}</table>'
    assert _texts(_parse(html)) == ["Draft"]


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


def test_the_first_of_two_equal_attributes_counts() -> None:
    first = '<div style="display:none" style="color:red">Secret.</div>'
    assert _texts(_parse(first + "<p>Seen.</p>")) == ["Seen."]
    assert _texts(_parse('<p style="color:red" style="display:none">Seen.</p>')) == ["Seen."]


@pytest.mark.parametrize(
    ("style", "hidden"),
    [
        ("display: /*a;b*/ none", True),
        ("--marker:'/*';display:none", True),
        ("--marker:'/*';display:/*a;b*/none", True),
        ("display:none;/* SEC filing override */display:block", False),
        ("/* display:none */", False),
        ("--marker:';display:none'", False),
        ("display:none;display:bogus", True),
        ("display:none;display:", True),
        ("display:none;display:bl ock", True),
        ("display:none;display:in/**/line", True),
        ("visibility:hidden;visibility:bogus", True),
        ("visibility:hidden;visibility:inherit", False),
        ("display:'none'", False),
        ("display:none;display:block 'x'", True),
        ("visibility:hidden;visibility:revert-layer", False),
        ("display:none!important;display:block", True),
        ("display:none;display:block ! important", False),
    ],
)
def test_css_comments_and_strings_do_not_change_what_a_style_hides(
    style: str, hidden: bool
) -> None:
    html = f'<div style="{style}">Text.</div><p>Seen.</p>'
    assert _texts(_parse(html)) == (["Seen."] if hidden else ["Text.", "Seen."])


def test_the_hidden_attribute_hides_whatever_the_style_says() -> None:
    html = '<p hidden style="display:block">Draft.</p><p>Seen.</p>'
    assert _texts(_parse(html)) == ["Seen."]


def test_a_hidden_fact_is_kept_but_its_paragraph_is_not_a_passage() -> None:
    parsed = _parse(_IX_HEADER + f"<div hidden>Assets were {_FACT.format('7')}.</div><p>Seen.</p>")
    assert [fact.raw_text for fact in parsed.facts] == ["7"]
    assert sorted(_texts(parsed)) == ["7", "Seen."]


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("sec_excerpt_*.html")), ids=lambda p: p.stem)
def test_committed_sec_excerpts_verify(path: pathlib.Path) -> None:
    _verify(parse_filing(path.read_bytes()))


# -- Item sections -----------------------------------------------------------

TEN_K = [
    "Item 1. Business",
    "Item 1A. Risk Factors",
    "Item 2. Properties",
    "Item 3. Legal Proceedings",
    "Item 5. Market for Registrant’s Common Equity, Related Stockholder Matters and Issuer"
    " Purchases of Equity Securities",
    "Item 7. Management’s Discussion and Analysis of Financial Condition and Results of Operations",
    "Item 8. Financial Statements and Supplementary Data",
    "Item 9A. Controls and Procedures",
    "Item 15. Exhibits and Financial Statement Schedules",
]
TEN_Q = [
    "Item 1. Financial Statements (Unaudited)",
    "Item 2. Management's Discussion and Analysis of Financial Condition and Results of Operations",
    "Item 4. Controls and Procedures",
    "Item 1. Legal Proceedings",
    "Item 1A. Risk Factors",
    "Item 2. Unregistered Sales of Equity Securities and Use of Proceeds",
    "Item 6. Exhibits",
]


def _toc(items: list[str]) -> str:
    rows = "".join(
        f"<tr><td>{number}.</td><td>{title}</td><td>{page}</td></tr>"
        for page, (number, title) in enumerate((item.split(". ", 1) for item in items), 3)
    )
    return f"<table>{rows}</table>"


def _div(text: str) -> str:
    return f"<div><span>{text}</span></div>"


def _filing(items: list[str], toc: str | None = None) -> str:
    return (_toc(items) if toc is None else toc) + "".join(
        _div(item) + _div(BODY * 9) for item in items
    )


@pytest.mark.parametrize("items", [TEN_K, TEN_Q], ids=["10-K", "10-Q"])
def test_item_headings_become_sections_and_the_contents_table_does_not(items: list[str]) -> None:
    parsed = _parse(_filing(items))
    assert _headings(parsed) == [ROOT_HEADING, *items]
    root = parsed.sections[0]
    for section in parsed.sections[1:]:
        assert section.parent_id == root.id
        assert section.heading_path == (ROOT_HEADING, section.heading)
        assert parsed.text[section.start_char :].startswith(section.heading)
    by_id = {section.id: section.heading for section in parsed.sections}
    passages = [span for span in parsed.spans if span.text.startswith("We depend")]
    assert [by_id[span.section_id] for span in passages] == items


def test_a_contents_list_made_of_divs_is_skipped() -> None:
    toc = "".join(_div(item) for item in TEN_K)
    assert _headings(_parse(_filing(TEN_K, toc))) == [ROOT_HEADING, *TEN_K]


def test_part_prefix_dash_and_split_words_are_recognised() -> None:
    items = ["PART I ITEM 1—BUSINESS", "Item 1A – Ris k Factors", *TEN_K[2:]]
    assert _headings(_parse(_filing(items, _toc(TEN_K)))) == [ROOT_HEADING, *items]


@pytest.mark.parametrize(
    "variant",
    [
        "Item 3. Quantitative & Qualitative Disclosures About Market Risk",
        "ITEM 3: Qualitative and Quantitative Disclosure about Market Risks",
        "Item 3 — Quantitative and Qualitative Disclosures, About Market Risk (Unaudited)",
    ],
)
def test_ordinary_title_variants_are_recognised(variant: str) -> None:
    items = [*TEN_Q[:2], variant, *TEN_Q[2:]]
    assert _headings(_parse(_filing(items, _toc(TEN_Q)))) == [ROOT_HEADING, *items]


@pytest.mark.parametrize(
    "heading",
    [
        "Item 3. Our Exposure to Rates",
        "Item 3. Our Exposure to Rates. " + BODY * 9,  # Heading and text in one block.
        "ITEM 3",
        "Item 3 Exposure",
        "Part I, Item 3: exposure",
        "Items 3 and 4. Exposure and Controls",
        "\u200bI tem 3. Exposure",
        "Item No. 3. Exposure",
        "PART I - FINANCIAL INFORMATION Item 3. Exposure",
    ],
)
def test_an_unrecognised_item_heading_keeps_one_section(heading: str) -> None:
    html = _filing(TEN_Q).replace(_div(TEN_Q[2]), _div(heading) + _div(BODY) + _div(TEN_Q[2]))
    assert _headings(_parse(html)) == [ROOT_HEADING]
    listed = _toc(TEN_Q).replace("</table>", f"<tr><td>{heading}</td></tr></table>")
    assert _headings(_parse(_filing(TEN_Q, listed))) == [ROOT_HEADING]


def test_item_references_and_sub_items_do_not_disturb_the_outline() -> None:
    prose = (
        "Item 9 of our report.",
        "Item 601 of Regulation S-K.",
        "Item 5.02 Departure of Directors",
        "Part I, Item 1A of our report",
    )
    extra = "".join(map(_div, prose))
    html = _filing(TEN_Q).replace(_div(TEN_Q[2]), extra + _div(TEN_Q[2]))
    html = html.replace(_div(TEN_Q[6]), _div("Item 2 (a) Overview") + _div(TEN_Q[6]))
    assert _headings(_parse(html)) == [ROOT_HEADING, *TEN_Q]


@pytest.mark.parametrize(
    "extra",
    [
        "<div hidden>Item 3. Draft</div>",
        "<div hidden><div>Page</div>Item 3. Draft</div>",
        "<div>Item 601(b)(10) of Regulation S-K requires disclosure.</div>",
        "<div>Items 601(b)(10) and 601(b)(31) of Regulation S-K.</div>",
    ],
)
def test_hidden_item_lines_and_regulation_items_keep_the_outline(extra: str) -> None:
    html = _filing(TEN_Q).replace(_div(TEN_Q[3]), extra + _div(TEN_Q[3]))
    assert _headings(_parse(html)) == [ROOT_HEADING, *TEN_Q]


@pytest.mark.parametrize(
    ("following", "reference"),
    [
        (6, "Item 8, “Financial Statements and Supplementary Data,” Note 5 describes our hedges."),
        (6, "Item 8. “Financial Statements and Supplementary Data” describes our hedges in it."),
        (5, "Item 7, “Management’s Discussion and Analysis,” explains how rates hit operations."),
        (5, "Item 7. “Management’s Discussion and Analysis” explains how rates hit our operations"),
        (5, "Item 7. “Management’s Discussion and Analysis” of this report discusses operations."),
        (1, "Item 1A, “Risk Factors,” in our Quarterly Report (Form 10-Q)."),
        (1, "Item 1A. “Risk Factors” in our Quarterly Report (Form 10-Q)."),
        (1, "Item 1A. “Risk Factors” of the Report."),
        (1, "Item 1A. “Risk Factors”"),
        (1, "Item 1A. Risk Factors</div><div>for details."),
        (5, "Item 7. Management’s Discussion and Analysis</div><div>and Results of Operations"),
        (1, "Item 1A. “Risk Factors” of our</div><div>prior Form 10-K describes these risks."),
        (1, "Item 1A. “Risk Factors” of our company</div><div>describes these risks."),
        (1, "Item 1A. Risk Factors in our Quarterly Report (Form 10-Q)."),
        (8, "Item 15. Exhibits are filed with the financial statement schedules."),
    ],
)
def test_a_sentence_about_the_next_item_is_not_its_heading(following: int, reference: str) -> None:
    heading = _div(TEN_K[following])
    html = _filing(TEN_K).replace(heading, _div(reference) + _div(BODY) + heading)
    assert _headings(_parse(html)) in ([ROOT_HEADING, *TEN_K], [ROOT_HEADING])


def test_a_visible_item_line_after_hidden_text_still_needs_a_section() -> None:
    odd = "<div><span hidden>Draft</span>Item 3. Our Exposure to Rates</div>"
    html = _filing(TEN_Q).replace(_div(TEN_Q[3]), odd + _div(TEN_Q[3]))
    assert _headings(_parse(html)) == [ROOT_HEADING]


@pytest.mark.parametrize(
    ("position", "heading"),
    [
        (5, "Item 7. Management’s Discussion and Analysis of Consolidated Financial Condition"),
        (6, "Item 8. Financial Statements and Supplementary Data and Schedules"),
        (7, "Item 7A. Quantitative and Qualitative Disclosures Regarding Market Risk"),
        (3, "Item 4A. Executive Officers of the Corporation"),
        (4, "Item 5. Market for the Registrant's Common Equity and Related Stockholder Matters"),
    ],
)
def test_other_wordings_of_a_heading_open_its_section(position: int, heading: str) -> None:
    number = heading.split()[1].strip(".,")
    items = [i for i in TEN_K if i.split()[1].strip(".") != number]
    items.insert({"7A": 6, "4A": 4}.get(number, position), heading)
    assert _headings(_parse(_filing(items, toc=""))) == [ROOT_HEADING, *items]


def test_a_list_right_after_a_heading_does_not_make_it_a_sentence() -> None:
    html = _filing(TEN_Q).replace(_div(TEN_Q[2]), _div(TEN_Q[2]) + _div("a. Evaluation"))
    assert _headings(_parse(html)) == [ROOT_HEADING, *TEN_Q]


def test_a_reference_to_part_two_does_not_end_a_part_one_item() -> None:
    again = _div("Part II, Item 1A of this report discusses these risks.")
    again += _div(f"{TEN_Q[1]} (Continued)")
    html = _filing(TEN_Q).replace(_div(TEN_Q[2]), again + _div(TEN_Q[2]))
    assert _headings(_parse(html)) == [ROOT_HEADING, *TEN_Q]


def test_part_two_items_of_a_10_q_are_not_taken_for_part_one_items() -> None:
    first, second = TEN_Q[:3], "Item 4. {}"
    for title, sections in (
        ("Submission of Matters to a Vote of Security Holders", 4),
        ("Votes of Our Holders", 0),
        ("Changes in Securities", 0),
        ("(a) Election of Directors", 0),
    ):
        items = "".join(_div(i) + _div(BODY * 9) for i in first)
        for part in ("", "PART II</div><div>", "PART <b>I</b>I, "):
            html = items + _div(part + second.format(title)) + _div(BODY * 9)
            assert len(_headings(_parse(html))) == 1 + sections, title


def test_a_heading_repeated_on_later_pages_opens_one_section() -> None:
    again = _div("Item 1A. Risk Factors (Continued)") + _div(BODY)
    html = _filing(TEN_K).replace(_div("Item 2. Properties"), again + _div("Item 2. Properties"))
    assert _headings(_parse(html)) == [ROOT_HEADING, *TEN_K]


def test_a_heading_laid_out_as_a_table_opens_the_section_of_its_own_row() -> None:
    title = TEN_K[5].split(". ", 1)[1]
    boxed = f"<table><tr><td>Item 7.</td><td>{title}</td></tr></table>"
    parsed = _parse(_filing(TEN_K).replace(_div(TEN_K[5]), boxed))
    assert _headings(parsed) == [ROOT_HEADING, *TEN_K]
    table, section = parsed.tables[-1], parsed.sections[6]
    row = next(s for s in parsed.spans if s.start_char == section.start_char)
    assert row.section_id == table.section_id == section.id


def test_tables_rows_and_facts_belong_to_the_item_that_holds_them() -> None:
    table = f"<table><tr><td>Cash</td><td>{_FACT.format('12')}</td></tr></table>"
    parsed = _parse(_IX_HEADER + _filing(TEN_K).replace(_div(TEN_K[7]), table + _div(TEN_K[7])))
    financials = next(s for s in parsed.sections if s.heading == TEN_K[6])
    assert parsed.tables[-1].section_id == financials.id
    (fact,) = parsed.facts
    assert fact.section_id == financials.id
    assert {s.section_id for s in parsed.spans if "12" in s.text} == {financials.id}


@pytest.mark.parametrize(
    "html",
    [
        pytest.param(_div("Item 7 describes our results.") + _div(BODY), id="prose reference"),
        pytest.param(_toc(TEN_K) + _div(BODY), id="contents only"),
        pytest.param(
            _filing([item for item in TEN_K if "Item 3" not in item], _toc(TEN_K)),
            id="listed item without a heading",
        ),
        pytest.param(_filing([*TEN_K[:5], TEN_K[6], TEN_K[5], *TEN_K[7:]]), id="out of order"),
        pytest.param(_filing(TEN_K) + _div(BODY) * 200, id="report placed after the last item"),
        pytest.param(_div(BODY) * 200 + _filing(TEN_K), id="index placed after the report"),
        pytest.param(
            _filing(TEN_K).replace(_div(TEN_K[2]), f"<p>before{_div(TEN_K[2])}after</p>"),
            id="paragraph across a heading",
        ),
    ],
)
def test_an_uncertain_outline_keeps_one_section(html: str) -> None:
    assert _headings(_parse(html)) == [ROOT_HEADING]


def test_financial_statements_after_item_16_are_not_labelled_form_10_k_summary() -> None:
    parsed = _parse(_filing(TEN_K) + _div("Item 16. Form 10-K Summary") + _div("None.") * 9)
    assert _headings(parsed) == [ROOT_HEADING, *TEN_K]


def test_a_hidden_heading_opens_no_section() -> None:
    hidden = _filing(TEN_K).replace(_div(TEN_K[2]), f"<div hidden>{TEN_K[2]}</div>")
    assert _headings(_parse(hidden)) == [ROOT_HEADING]


def test_html_headings_take_precedence_over_item_text() -> None:
    assert _headings(_parse("<h1>Report</h1>" + _filing(TEN_K))) == [ROOT_HEADING, "Report"]
