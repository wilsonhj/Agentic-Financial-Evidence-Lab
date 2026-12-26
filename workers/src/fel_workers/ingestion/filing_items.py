"""Find the standard Item headings of a 10-K or 10-Q in its text (#478).

Real filings mark "Item 1A. Risk Factors" with styled <div> elements, so only
the words identify the heading. A wrong section is worse than none: it puts a
false label on every citation in it. The outline is therefore used only when
it is complete, in the order of the form, and explains every line that starts
like an Item heading, whatever title follows. Otherwise the caller keeps one
section for the whole document.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Sequence
from typing import Final

__all__ = ["MAX_HEADING_CHARS", "find_item_headings"]

MAX_HEADING_CHARS: Final = 300

# (item number, start of the title, rest of the title), in the order of the
# form. Text is compared without case, spaces and punctuation, because inline
# markup can split a word ("Ris k Factors") and filers vary the punctuation.
_MANAGEMENT: Final = ("managements?discussionandanalysis", r"(?:of\w{0,40}operations?)?")
_MARKET_RISK: Final = (
    "(?:quantitativeandqualitative|qualitativeandquantitative)disclosures?",
    r"(?:about|of|on)\w{0,20}risks?",
)
_SUPPLEMENTARY: Final = "(?:andsupplementary(?:financial)?(?:data|information|schedules?))?"
_RESERVED: Final = "(?:removedand)?reserved"
_Outline = tuple[tuple[str, str, str], ...]
_TEN_K: Final[_Outline] = (
    ("1", "(?:descriptionof)?(?:our)?business", "(?:description)?"),
    ("1a", "riskfactors", ""),
    ("1b", "unresolvedstaffcomments", ""),
    ("1c", "cybersecurity", r"(?:\w*disclosures?)?"),
    ("2", "(?:descriptionof)?propert(?:y|ies)", ""),
    ("3", "legalproceedings", ""),
    ("4", f"(?:minesafetydisclosures?|submissionofmatters|{_RESERVED})", r"(?:\w*holders)?"),
    ("4a", r"(?:information\w{0,20})?executiveofficers", r"(?:ofthe(?:registrant|company))?"),
    ("5", "marketfor", r"\w*securities"),
    ("6", f"(?:selected(?:consolidated)?financialdata|{_RESERVED})", ""),
    ("7", *_MANAGEMENT),
    ("7a", *_MARKET_RISK),
    ("8", "(?:consolidated)?financialstatements", _SUPPLEMENTARY),
    ("9", "changesinanddisagreements", r"\w*disclosures?"),
    ("9a", "controlsandprocedures", ""),
    ("9b", "otherinformation", ""),
    ("9c", "disclosuresregardingforeign|disclosureregardingforeign", r"\w*inspections?"),
    ("10", "directors", r"\w*governance"),
    ("11", "executivecompensation", ""),
    ("12", "securityownership", r"\w*matters"),
    ("13", "certainrelationships", r"\w*(?:independence|transactions)"),
    ("14", "principal(?:independent)?account(?:ing|ant)", r"\w*services"),
    # Item 16 (Form 10-K Summary, normally "None") opens no section: many filers
    # print the financial statements of Item 15 after it.
    ("15", "exhibits?", r"\w*schedules?"),
)
_TEN_Q: Final[_Outline] = (
    (
        "1",
        "(?:unaudited)?(?:interim)?(?:condensed)?(?:consolidated)?(?:interim)?financialstatements",
        f"(?:{_SUPPLEMENTARY}|unaudited)",
    ),
    ("2", *_MANAGEMENT),
    ("3", *_MARKET_RISK),
    ("4", "controlsandprocedures", ""),
    ("1", "legalproceedings", ""),
    ("1a", "riskfactors", ""),
    ("2", "unregisteredsales", r"\w*(?:proceeds|securities)"),
    ("3", "defaultsuponseniorsecurities", ""),
    ("4", f"(?:minesafetydisclosures?|submissionofmatters|{_RESERVED})", r"(?:\w*holders)?"),
    ("5", "otherinformation", ""),
    ("6", "exhibits?", r"\w{0,40}"),
)
# Without these a filing has no usable outline, whatever its text lists.
_REQUIRED: Final = {_TEN_K: (0, 10, 12), _TEN_Q: (0, 1)}
_TEN_Q_PART_ONE: Final = 4  # Its first items. Part II uses their numbers again.
_PART: Final = "(?:part(?:i{1,3}|iv)(?:financialinformation|otherinformation)?)?"
# A line that starts like an Item heading: a number, then no lowercase word
# ("Item 7 of our report"), comma or longer number ("Item 601", "Item 5.02").
_GAP: Final = r"[^\S\n]*"
_ITEM_LINE: Final = re.compile(
    rf"^[ \u200b]*(?i:(?:part{_GAP}[iv]+\b[^\w\n]*(?:(?:financial|other) information[^\w\n]*)?)?"
    rf"i\s?t\s?e\s?m(?:s{_GAP}(?P<many>\d{{1,2}})(?!\d)"
    rf"|{_GAP}(?:no\b[. ]*)?(?P<one>\d{{1,2}}{_GAP}(?:[a-c]\b)?)))"
    rf"(?(many)|(?!\d|\.\d|{_GAP}(?:[a-z0-9,;)]|[A-C]\b)))",
    re.MULTILINE,
)
_PART_TWO_LINE: Final = re.compile(
    rf"^[^\w\n]*(?i:part{_GAP}ii)\b(?=[^\w\n]*$|[^\w\n]*(?i:other information|i\s?t\s?e\s?m)\b)",
    re.MULTILINE,
)


def _squash(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.replace("&", " and ")).lower()


def _item_lines(text: str) -> list[tuple[int, str]]:
    """Return the end and the item number of each line that starts like a heading.

    Item 16 opens no section (see _TEN_K), so it is left out.
    """
    lines = [
        (line.end(), _squash(line["many"] or line["one"])) for line in _ITEM_LINE.finditer(text)
    ]
    return [(end, number) for end, number in lines if number != "16"]


def _outline_of(
    text_length: int,
    squashed: str,
    lines: Sequence[tuple[int, str]],
    part_two: Sequence[int],
    blocks: Sequence[tuple[int, str]],
    outline: _Outline,
) -> list[int]:
    headings = [
        re.compile(f"{_PART}item{number}(?:{title}){rest}") for number, title, rest in outline
    ]
    found: list[tuple[int, int]] = []  # (outline position, block position)
    for block, (_, content) in enumerate(blocks):
        for index, heading in enumerate(headings):
            if heading.fullmatch(content) is None:
                continue
            if found and index < found[-1][0]:
                found = []  # A contents list precedes the filing itself.
            if not found or index > found[-1][0]:  # Else a page repeats the heading.
                found.append((index, block))
            break
    positions = {index for index, _ in found}
    if not positions.issuperset(_REQUIRED[outline]):
        return []
    # An item that the filing names but that has no heading would silently
    # extend the item before it.
    for index, (number, title, _) in enumerate(outline):
        if index not in positions and re.search(f"item{number}(?:{title})", squashed):
            return []
    starts = [blocks[block][0] for _, block in found]
    numbers = [outline[index][0] for index, _ in found]
    in_form = Counter(number for number, _, _ in outline)
    listed = Counter(number for end, number in lines if end <= starts[0])
    if (listed & in_form) - Counter(numbers):
        return []
    for end, number in lines:
        section = bisect_right(starts, end) - 1
        if section < 0:
            continue
        if number != numbers[section]:
            return []
        if outline is _TEN_Q and found[section][0] < _TEN_Q_PART_ONE:
            if bisect_right(part_two, starts[section]) < bisect_right(part_two, end):
                return []
    # Some filers put an index of items beside the report instead of in it.
    outside = starts[0] + text_length - starts[-1]
    return starts if outside * 2 <= text_length else []


def find_item_headings(text: str, blocks: Sequence[tuple[int, int]]) -> list[int]:
    """Return the start of each Item heading, or nothing if the outline is unsure.

    ``text`` has spaces in place of hidden text. ``blocks`` are the ranges that
    may hold a heading, in document order.
    """
    contents: list[tuple[int, str]] = []
    for start, end in blocks:
        content = _squash(re.sub(r"\([^)]*\)", "", text[start:end]))
        # Prose names an item in other ways ("Item 8, ..." or "Item 8 of ...").
        if "item" in content and _ITEM_LINE.match(text[start:end]):
            contents.append((start, content))
    if not contents:
        return []
    squashed = _squash(text)
    lines = _item_lines(text)
    part_two = [line.end() for line in _PART_TWO_LINE.finditer(text)]
    for outline in (_TEN_K, _TEN_Q):
        if starts := _outline_of(len(text), squashed, lines, part_two, contents, outline):
            return starts
    return []
