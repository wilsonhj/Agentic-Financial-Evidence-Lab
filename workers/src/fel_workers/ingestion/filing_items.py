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

# (item number, start of the title), in the order of the form. Text is compared
# without case, spaces and punctuation, because inline markup can split a word
# ("Ris k Factors") and filers vary the punctuation.
_MANAGEMENT: Final = "managements?discussionandanalysis"
_MARKET_RISK: Final = "(?:quantitativeandqualitative|qualitativeandquantitative)disclosures?"
_RESERVED: Final = "(?:removedand)?reserved"
_Outline = tuple[tuple[str, str], ...]
_TEN_K: Final[_Outline] = (
    ("1", "(?:descriptionof)?(?:our)?business"),
    ("1a", "riskfactors"),
    ("1b", "unresolvedstaffcomments"),
    ("1c", "cybersecurity"),
    ("2", "(?:descriptionof)?propert(?:y|ies)"),
    ("3", "legalproceedings"),
    ("4", f"(?:minesafetydisclosures?|submissionofmatters|{_RESERVED})"),
    ("4a", r"(?:information\w{0,20})?executiveofficers"),
    ("5", "marketfor"),
    ("6", f"(?:selected(?:consolidated)?financialdata|{_RESERVED})"),
    ("7", _MANAGEMENT),
    ("7a", _MARKET_RISK),
    ("8", "(?:consolidated)?financialstatements"),
    ("9", "changesinanddisagreements"),
    ("9a", "controlsandprocedures"),
    ("9b", "otherinformation"),
    ("9c", "disclosures?regardingforeign"),
    ("10", "directors"),
    ("11", "executivecompensation"),
    ("12", "securityownership"),
    ("13", "certainrelationships"),
    ("14", "principal(?:independent)?account(?:ing|ant)"),
    # Item 16 (Form 10-K Summary, normally "None") opens no section: many filers
    # print the financial statements of Item 15 after it.
    ("15", "exhibits?"),
)
_TEN_Q: Final[_Outline] = (
    (
        "1",
        "(?:unaudited)?(?:interim)?(?:condensed)?(?:consolidated)?(?:interim)?financialstatements",
    ),
    ("2", _MANAGEMENT),
    ("3", _MARKET_RISK),
    ("4", "controlsandprocedures"),
    ("1", "legalproceedings"),
    ("1a", "riskfactors"),
    ("2", "unregisteredsales"),
    ("3", "defaultsuponseniorsecurities"),
    ("4", f"(?:minesafetydisclosures?|submissionofmatters|{_RESERVED})"),
    ("5", "otherinformation"),
    ("6", "exhibits?"),
)
# The only words that may follow the start of a title. Any other word, such as a
# verb or "report", makes the text a sentence about the item and not its heading.
# So does a joining word at the end: the sentence goes on in the next block.
_JOINING_WORDS: Final = "about and by certain for of on our regarding related relating the"
_TITLE_WORDS: Final = (
    "accountants? accounting analysis beneficial changes? common company compensation"
    " condensed conditions? consolidated continued corporate corporation data description"
    " directors? disagreements disclosures? dividends? equity executive fees financial"
    " foreign governance holders? independence index information inspections? interests?"
    " issuers? jurisdictions? liquidity management market matters officers? operations?"
    " owners? ownership partnership policy proceeds procedures purchases? registrants?"
    " relations? relationships? repurchases? results? risks? sales? schedules?"
    " securit(?:y|ies) services? shares? statements? stock strategy supplement(?:al|ary)"
    " transactions? trust unaudited units? use voting"
    " reportsonform8k thatprevent toavote withaccountants"
)
_TITLE_END: Final = (
    f"(?:(?:{_JOINING_WORDS.replace(' ', '|')})*(?:{_TITLE_WORDS.replace(' ', '|')}))*"
)
# Without these a filing has no usable outline, whatever its text lists.
_REQUIRED: Final = {_TEN_K: (0, 10, 12), _TEN_Q: (0, 1)}
_PART: Final = "(?:part(?:i{1,3}|iv)(?:financialinformation|otherinformation)?)?"
# A line that starts like an Item heading: a number, then no lowercase word
# ("Item 7 of our report"), comma or longer number ("Item 601", "Item 5.02").
_GAP: Final = r"[^\S\n]*+"
_ITEM_LINE: Final = re.compile(
    rf"^[ \u200b]*(?i:(?:part{_GAP}(?:i{_GAP}){{0,2}}[iv]\b[^\w\n]*"
    rf"(?:(?:financial|other) information[^\w\n]*)?)?"
    rf"i\s?t\s?e\s?m(?:s{_GAP}(?P<many>\d{{1,2}})(?!\d)"
    rf"|{_GAP}(?:no\b[. ]*)?(?P<one>\d{{1,2}}{_GAP}(?:[a-c]\b)?)))"
    rf"(?(many)|(?!\d|\.\d|{_GAP}(?:[a-z0-9,;)]|[A-C]\b)))",
    re.MULTILINE,
)
# A sentence that goes on in lowercase, but not a list that starts with "a.".
_GOES_ON: Final = re.compile(r"[\s\u200b]*+(?![a-z]{1,3}[.)])[a-z]")
_SUB_ITEM: Final = re.compile(rf"{_GAP}\([a-z]\)", re.IGNORECASE)


def _squash(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.replace("&", " and ")).lower()


def _title(text: str) -> str:
    return _squash(re.sub(r"\([^)]*\)", "", text))


def _item_lines(text: str) -> list[tuple[int, str, str]]:
    """Return the end, number and following text of each line that starts like a heading.

    A sub-item, "Item 5(a)", has no following text.

    Item 16 opens no section (see _TEN_K), so it is left out.
    """
    lines = [
        (
            line.end(),
            _squash(line["many"] or line["one"]),
            (
                ""
                if _SUB_ITEM.match(text, line.end())
                else _title(text[line.end() : line.end() + MAX_HEADING_CHARS])
            ),
        )
        for line in _ITEM_LINE.finditer(text)
    ]
    return [line for line in lines if line[1] != "16"]


def _outline_of(
    text_length: int,
    squashed: str,
    lines: Sequence[tuple[int, str, str]],
    blocks: Sequence[tuple[int, str]],
    outline: _Outline,
) -> list[int]:
    headings = [
        re.compile(f"{_PART}item{number}(?:{title}){_TITLE_END}") for number, title in outline
    ]
    found: list[tuple[int, int]] = []  # (outline position, block position)
    for block, (_, content) in enumerate(blocks):
        for index, heading in enumerate(headings):
            if heading.fullmatch(content) is None:
                continue
            if found and index < found[-1][0]:
                found = []  # A contents list precedes the filing itself.
            if not found or index > found[-1][0]:
                found.append((index, block))
            elif content.replace("continued", "") != blocks[found[-1][1]][1]:
                return []  # A page repeats a heading as it is, so one is a reference.
            break
    positions = {index for index, _ in found}
    if not positions.issuperset(_REQUIRED[outline]):
        return []
    # An item that the filing names but that has no heading would silently
    # extend the item before it.
    for index, (number, title) in enumerate(outline):
        if index not in positions and re.search(f"item{number}(?:{title})", squashed):
            return []
    starts = [blocks[block][0] for _, block in found]
    numbers = [outline[index][0] for index, _ in found]
    in_form = Counter(number for number, _ in outline)
    listed = Counter(number for end, number, _ in lines if end <= starts[0])
    if (listed & in_form) - Counter(numbers):
        return []
    # Within a section, only its own heading or a sub-item may follow. The number
    # alone is not enough if a later part of the form uses it again.
    for end, number, following in lines:
        section = bisect_right(starts, end) - 1
        if section < 0:
            continue
        index = found[section][0]
        if following:
            belongs = re.match(outline[index][1], following) is not None
        else:
            belongs = number not in (later for later, _ in outline[index + 1 :])
        if number != numbers[section] or not belongs:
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
        content = _title(text[start:end])
        # Prose names an item in other ways ("Item 8, ...", "Item 8 of ..." or
        # "Item 8. “...”"), or goes on after the title.
        if (
            "item" in content
            and _ITEM_LINE.match(text[start:end])
            and not re.search('["“”]', text[start:end])
            and not _GOES_ON.match(text, end)
        ):
            contents.append((start, content))
    if not contents:
        return []
    squashed = _squash(text)
    lines = _item_lines(text)
    for outline in (_TEN_K, _TEN_Q):
        if starts := _outline_of(len(text), squashed, lines, contents, outline):
            return starts
    return []
