"""HTML/iXBRL filing parser (T0103).

Stdlib-only (``html.parser``); no new root dependency. Produces:

- a canonical whitespace-normalized text rendering with deterministic
  character offsets;
- a section hierarchy (heading path + document order) from h1-h6 headings;
- stable source spans (contract source-span/v1): deterministic UUIDv5 ids,
  character offsets into the canonical text, and a sha256 text hash. Prose
  outside tables gets one span per ``<p>`` or, in filings laid out with
  ``<div>``, one per run of text between block boundaries (issue #478).
  Text that the filing hides from its reader with an attribute or an inline
  style is never a passage. Style sheets are not read: a filing that has one
  gets no spans for its ``<div>`` runs;
- extracted tables (caption, header row, body rows) with nested-table
  support — both the outer and inner tables are emitted, outer rows intact;
- raw inline-XBRL facts (nesting supported via a fact stack) with their
  contexts (period + dimensions) and units. Nil or content-empty facts
  (e.g. self-closing ``<ix:nonFraction xsi:nil="true"/>``) never fail the
  filing: they are skipped and recorded as per-fact diagnostics on the
  :class:`ParsedDocument` (explicit-nil representation was rejected because
  downstream fact values are NOT NULL decimal strings by contract).

Malformed sources raise :class:`ParseError` carrying a stable reason code
and an actionable diagnostic; the pipeline turns that into a quarantine row
(T0106, FR-ING-007).

Content hashes use the repository-wide ``sha256:<hex>`` format everywhere
(same format the DB CHECK constraints expect); the pipeline hashes the raw
bytes once and passes the hash through.
"""

from __future__ import annotations

import colorsys
import functools
import hashlib
import itertools
import math
import operator
import re
import unicodedata
import uuid
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from html.parser import HTMLParser
from types import MappingProxyType
from typing import NamedTuple, NoReturn

from fel_workers.ingestion.errors import ParseError, ReasonCode

__all__ = [
    "PARSER_VERSION",
    "ID_NAMESPACE",
    "ROOT_HEADING",
    "ParseError",
    "Section",
    "SourceSpan",
    "ExtractedTable",
    "XbrlContext",
    "InlineFact",
    "ParsedDocument",
    "parse_filing",
    "sha256_hex",
    "text_hash",
]

_UNIT_TOP = "top"
_UNIT_DIVIDE = "divide"
_UNIT_NUMERATOR = "numerator"
_UNIT_DENOMINATOR = "denominator"


def _empty_unit_measures() -> dict[str, list[str]]:
    return {_UNIT_TOP: [], _UNIT_NUMERATOR: [], _UNIT_DENOMINATOR: []}


PARSER_VERSION = "fel-parser/1.3.0"
# ADR-0021 §3.3: target reader bound, not an ingestion truncation threshold.
_READER_SPAN_LIMIT = 10_000

ID_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://financial-evidence-lab.dev/ingestion")

_HEADING_LEVELS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
_BLOCK_TAGS = frozenset({"p", "div", "li", "tr", "table", "caption", *_HEADING_LEVELS})
# Their text reaches the canonical rendering, but no reader sees it as prose.
_UNSEEN_TAGS = frozenset("title style script template iframe noembed noframes".split())
# Browsers hide these with a style only, so that another one may show them.
_SHOWABLE_TAGS = frozenset("title style script noframes rp".split())
# In these a browser reads every tag but the end tag as text.
_TEXT_TAGS = tuple(
    "title iframe noembed noframes noscript plaintext script style textarea xmp".split()
)
_TEXT_ENDS = {tag: re.compile(rf"</{tag}(?=[ \t\n\r\f/>])", re.IGNORECASE) for tag in _TEXT_TAGS}
_SCRIPT_MARK = re.compile(r"<!--(?!-?>)|-->|<s(?=cript[ \t\n\r\f/>])", re.IGNORECASE)
# A browser shows something else, or nothing, in place of what these hold.
_REPLACED_TAGS = frozenset("audio canvas meter noscript progress rp video".split())
# Nothing of what these hold is ever part of the page, whatever a style says.
_MUTE_TAGS = frozenset("audio canvas iframe meter progress template video".split())
# A browser shows their text only in some cases.
_SELDOM_SEEN_TAGS = frozenset(
    "bdo datalist details fencedframe marquee object".split()  # A <bdo> turns its text around.
)
# These paint a box of their own, whatever becomes of the text in them.
_MEDIA_TAGS = frozenset("canvas embed iframe object video".split())
_VOID_TAGS = frozenset(
    "area base basefont bgsound br col embed hr img input keygen link meta param source track"
    " wbr".split()
)
# A browser ends an open <p> at any of these, whether or not </p> follows.
_ENDS_PARAGRAPH = _BLOCK_TAGS | frozenset(
    "address article aside blockquote center dd details dialog dir dl dt fieldset figcaption"
    " figure footer form header hgroup hr listing main menu nav ol plaintext pre search section"
    " summary ul xmp".split()
)
_CELLS = ("td", "th")
_ROW_GROUPS = ("tbody", "thead", "tfoot")
_TABLE_PARTS = frozenset(("caption", "colgroup", "tr", *_CELLS, *_ROW_GROUPS))
# A style that puts a block inside a line, and those that are passages of their own.
_INSIDE_LINE = ("inline", "inline flow", "flow inline", "contents", "initial", "unset")
_OWN_PASSAGES = ("p", "table", "tr", "caption", *_HEADING_LEVELS)
_BLOCK_DISPLAY = re.compile(
    r"(?<![\w-])(?:-webkit-(?:box|flex)|block|flow|flex|grid|table|list-item)"
)
_LIST_MARKER = re.compile(
    r"\W+|o\s*|\((?:[a-z]{2}|([a-z])\1{2,3})\)\s*"
    r"|\(?(?:[0-9]{1,3}|[a-z]|(?=[ivxlc])(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3}))[.)]\s*",
    re.IGNORECASE,
)
# A letter or a sign of these classes may turn around the order of the numbers in its block.
_RIGHT_TO_LEFT = frozenset(("AL", "AN", "R", "RLE", "RLI", "RLO"))
# The end tag of a block ends nothing outside one of these.
_SCOPES = ("caption", *_CELLS, "applet", "marquee", "object")
_MAX_COLUMNS = 100  # How many columns of a table may tell how wide their cells are.
_MAX_UNCLOSED = 100  # Not a rule of browsers: it bounds the work on a hostile filing.
_UNENDED = 8  # A browser never quite ends a formatting element that holds so many blocks.
_MARKERS = (*_SCOPES, "template")  # An unclosed formatting element ends with these.
_BLOCKS = _ENDS_PARAGRAPH | {*_SCOPES, *_ROW_GROUPS, "button", "template", "html", "body"}
# The other blocks go inside no formatting element that a browser would have to reopen.
_REOPENS = ("applet", "button", "marquee", "object", "xmp")
_ENDED_FORM = "ended form"  # Stands for one that still holds open blocks.
# Start tag -> the open elements of the same list or table that it ends.
_ENDS_ITEM = {"li": ("li",), **dict.fromkeys(("dd", "dt"), ("dd", "dt"))}
# What may be left open when another part of a <ruby> starts.
_ENDS_RUBY_PART = ("dd", "dt", "li", "optgroup", "option", "p", "rb", "rp", "rt")
_ENDS_TABLE_PART = {
    **dict.fromkeys(_CELLS, (*_CELLS, "caption", "colgroup")),
    "tr": ("tr", *_CELLS, "caption", "colgroup"),
    **dict.fromkeys(_ROW_GROUPS, (*_ROW_GROUPS, "tr", *_CELLS, "caption", "colgroup")),
    "colgroup": ("caption", "colgroup"),
}
# The end tag of one of these takes effect even while a block inside it is open.
_FORMATTING_TAGS = frozenset("a b big code em font i nobr s small strike strong tt u".split())
# Inside a drawing or a formula, these hold HTML again.
_HTML_IN_DRAWING = ("foreignobject", "desc", "mi", "mn", "mo", "ms", "mtext")
# Any of these ends the drawing or the formula that it stands in.
_ENDS_DRAWING = frozenset(
    "b big blockquote body br center code dd div dl dt em embed h1 h2 h3 h4 h5 h6 head hr i img li"
    " listing menu meta nobr ol p pre ruby s small span strike strong sub sup table tt u ul"
    " var".split()
)
# After text or one of these, a browser ignores a <frameset>.
_BEFORE_NO_FRAMESET = frozenset(
    "applet area body br button dd dt embed hr iframe image img input keygen li listing marquee"
    " object pre select table textarea wbr xmp".split()
)
# Of the usual elements, only these can have a shadow root.
_SHADOW_HOSTS = frozenset(
    "article aside blockquote body div footer h1 h2 h3 h4 h5 h6 header main nav p section"
    " span".split()
)
# None of these begins the body of a page.
_HEAD_TAGS = frozenset(
    "base basefont bgsound head html link meta noframes noscript script style template"
    " title".split()
)
# Retrieval embeds no longer text, and one such passage would stop a filing's index.
_MAX_RUN_BYTES = 8192
# Filers hide these in thousands of cells. They show nothing even when visible.
_ZERO_WIDTH = "\u200b\u200c\u200d\u2060\ufeff\u00ad"
# None can hide anything itself, and a "/*" inside a string opens no comment.
_CSS_STRING_OR_COMMENT = re.compile(
    r"""(['"])(?:(?!\1)[^\\\r\n\f]|\\.)*+(\1)?|/\*.*?(?:\*/|$)|(?<![\w-])url\([^()'"\\]*\)""",
    re.DOTALL | re.IGNORECASE,
)
_SPACING = ("letter-spacing", "word-spacing")
_SIDES = ("top", "right", "bottom", "left")
_LETTER = 10  # About how many pixels wide a letter of the usual size is, at most.
_MAX_VALUE = 1000  # No filer writes a longer one; it bounds the work.
_LOGICAL_SIDES = tuple(
    f"{axis}{end}" for axis in ("block", "inline") for end in ("", "-start", "-end")
)
# About how many pixels a unit is; those of the font, a line or the window are typical.
_PIXELS = {
    **{"": 1, "%": 1, "px": 1, "pt": 4 / 3, "pc": 16, "in": 96, "cm": 38, "mm": 3.8, "q": 1},
    **{f"{root}{unit}": 16 for root in ("", "r") for unit in ("em", "ex", "ch", "ic", "cap", "lh")},
    **{
        f"{of}{side}": 10
        for of in ("v", "sv", "lv", "dv", "cq")
        for side in ("w", "h", "i", "b", "min", "max")
    },
}
_LENGTH = re.compile(
    r"(?<![0-9.a-z])([0-9]++(?:\.[0-9]*+)?|\.[0-9]++)"
    rf"({'|'.join(unit for unit in _PIXELS if unit not in ('', '%', 'px', 'pt'))})(?![a-z])"
)
_INCHES = re.compile(r"[-+]?[0-9.]++(?:in|cm)")
_LONG_ZERO = re.compile(r"[-+]?0*+(?:\.0++)?([a-z]{0,4}|%)")
_ZERO = re.compile(r"(?:.* )?[+-]?(?:0+(?:\.0*)?|\.0+)(?:e.*|[a-z%]*)(?:[ /].*)?")
_FAR = (
    r"[0-9.]e[-+]?[0-9]|(?<![.0-9])[0-9]{4}|-0*[1-9][0-9.]*+(?:in|cm)"
    r"|-0*[1-9][0-9][0-9.]*+(?!pt|px|%)"
    r"|(?<![.0-9])[0.]*+[1-9][0-9.]*+(?:[sld]?v|cq)(?:w|h|i|b|min|max)"  # Of the window or a box.
)
# A scale of a tenth or more and a move that stays near.
_FACTOR = (
    r" ?(?:0*+[1-9][0-9]{1,3}+(?:\.[0-9]*+)?%"
    r"|0*+[1-9][0-9]?+(?:\.[0-9]*+)?(?![0-9%])|0*+\.[1-9][0-9]*+(?!%)) ?"
)
# A percentage is one of the element, which may be as wide as the page.
_SHIFT = r" ?-?(?:[0-9]{1,2}(?:\.[0-9]*+)?(?:pt|px)?|(?:[0-4]?[0-9](?:\.[0-9]*+)?|50(?:\.0*+)?)%) ?"
# The CSS properties that can hide text, with the values that may do so. A value that
# cannot be judged counts. Browsers ignore properties that CSS does not define.
_MAY_HIDE = {
    **dict.fromkeys(
        (
            *("all", "clip", "clip-path", "filter", "mask", "mask-image", "animation"),
            *(
                "inset",
                "inset-block",
                "inset-inline",
                "offset",
                "offset-path",
                "mix-blend-mode",
                "perspective",  # It makes what lies deep small.
                "-webkit-perspective",
                "background-blend-mode",
                "-webkit-mask",
                "-webkit-mask-image",
                "-webkit-filter",
            ),
            *("-webkit-text-security", "-webkit-clip-path", "-webkit-line-clamp"),
            *("content", "mask-border", "mask-border-source", "border-shape"),
            *("-webkit-mask-box-image", "-webkit-mask-box-image-source"),
        ),
        re.compile(r"(?!(?:auto|none|normal)$).*"),
    ),
    # Without a width, a color does nothing. One around it is doubtful itself.
    **dict.fromkeys(
        ("-webkit-text-stroke", "-webkit-text-stroke-width"),
        re.compile(
            r"(?!(?:(?:[-+]?(?:0++(?:\.0*+)?|\.0++)(?:[a-z]{1,4})?|#[0-9a-f]++|(?:rgb|hsl)a?\([^()]*\)"
            r"|(?!thin|medium|thick)[a-z-]++)(?: (?!$)|$)){1,2}$).*"
        ),
    ),
    "content-visibility": re.compile(r"(?!(?:auto|visible)$).*"),
    "unicode-bidi": re.compile(r".*(?:override|\().*"),  # It turns the text around.
    "direction": re.compile(r".*(?:rtl|\().*"),
    # Which way anything moves text that runs up or down is not worked out.
    **dict.fromkeys(
        ("writing-mode", "-webkit-writing-mode", "-epub-writing-mode"),
        re.compile(r"(?:vertical|sideways|tb).*|.*\(.*"),
    ),
    # More than one shadow may fill the gaps between the letters.
    "text-shadow": re.compile(r"(?!(?:(?:rgb|hsl)a?\([^()]*\)|[^(),])*+$).*"),
    **dict.fromkeys(
        ("transform", "-webkit-transform"),
        re.compile(
            # Repeated functions add up.
            r".*(scale|translate).*\1.*|"
            rf"(?!(?:none|(?:(?:scale(?:x|y|3d)?\({_FACTOR}(?:,{_FACTOR}){{0,2}}\)|rotatez?\([^()]*\)"
            rf"|translate(?:x|y|3d)?\({_SHIFT}(?:,{_SHIFT}){{0,2}}\)) ?)+)$).*"
        ),
    ),
    "rotate": re.compile(r"(?!(?:z )?[-+0-9.a-z]+(?: z)?$).*"),
    "scale": re.compile(rf"(?!(?:none|{_FACTOR}(?: {_FACTOR}){{0,2}})$).*"),
    "translate": re.compile(rf"(?!(?:none|{_SHIFT}(?: {_SHIFT}){{0,2}})$).*"),
    **dict.fromkeys(("opacity", "display", "visibility"), re.compile(r".*\(.*")),
    # It overrides the color of every element inside.
    "-webkit-text-fill-color": re.compile(r"(?!currentcolor$).*"),
    # Four or eight digits, or a fourth number, are an opacity.
    **dict.fromkeys(
        ("color",),
        re.compile(
            r"transparent|#[0-9a-f]{3}0|#[0-9a-f]{6}0[0-9a-f]"
            r"|(?!(?:rgb|hsl)a?\([^,/()]*(?:,[^,/()]*,[^,/()]*)?"
            r"(?:[,/] ?(?:[1-9][0-9.]*|0?\.[1-9][0-9]*|[1-9][0-9][0-9.]*%) ?)?\)$).*\(.*"
        ),
    ),
    **dict.fromkeys(("contain", "container-type"), re.compile(r".*(?:strict|size).*")),
    "font-size-adjust": re.compile(
        r"(?!(?:none|from-font|(?:[a-z-]+ )?(?:0?\.[1-9][0-9]*|[1-9](?:\.[0-9]*)?))$).*"
    ),
    # A wide border pushes the text away. A color may hold many digits too.
    **dict.fromkeys(
        (
            f"{border}{part}"
            for border in (
                "border",
                *(f"border-{side}" for side in (*_SIDES, *_LOGICAL_SIDES)),
                *(f"-webkit-border-{side}" for side in ("before", "after", "start", "end")),
            )
            for part in ("", "-width")
        ),
        re.compile(
            r"(?:.*(?:[ )]|#[0-9a-f]++|(?<![0-9.])(?=[+.])))?"
            r"\+?(?:0*[1-9][0-9]{3}|[0-9.]++e[-+0-9]).*"
            r"|.*(?<![a-z-])(?!(?:rgba?|hsla?|hwb|(?:ok)?l(?:ab|ch)|color)\()[a-z-]++\(.*"
        ),
    ),
    "line-height": re.compile(rf".*(?:\(|{_FAR}).*|[0-9]{{3,}}(?:\.[0-9]*)?"),
    # A tenth to a hundred times. Browsers take zero for one, and filers fit a page to the window.
    "zoom": re.compile(
        r"(?!(?:normal|reset|0+%?|0*\.[1-9][0-9]*|0*[1-9][0-9]?(?:\.[0-9]*)?"
        r"|0*[1-9][0-9]{1,3}(?:\.[0-9]*)?%"
        r"|min\(1, ?calc\(\(100vw - [0-9]{1,2}px\) ?/ ?[0-9]{3}p[tx]\)\))$).*"
    ),
    # Moved off the page. Filers lift page numbers by small negative tops.
    **dict.fromkeys(
        (
            *("top", "bottom"),
            *(
                f"{edge}{side}"
                for edge in ("margin", "padding")
                for side in ("", *(f"-{side}" for side in (*_SIDES, *_LOGICAL_SIDES)))
            ),
            *(
                f"-webkit-{edge}-{side}"
                for edge in ("margin", "padding")
                for side in ("before", "after", "start", "end")
            ),
        ),
        re.compile(
            rf".*(?:\(|-[0-9]{{3}}|-[0-9]{{2}}(?:\.[0-9]*)?%|(?<![.0-9])[2-9][0-9]{{2}}(?:\.[0-9]*)?%|{_FAR}).*"
        ),
    ),
    **dict.fromkeys(
        (
            *("left", "right", "transform-origin", "-webkit-transform-origin"),
            *(f"inset-{side}" for side in _LOGICAL_SIDES if side.count("-")),
        ),
        re.compile(rf".*(?:\(|-[0-9]{{2}}|[0-9]{{3}}(?:\.[0-9]*)?%|{_FAR}).*"),
    ),
    **dict.fromkeys(
        _SPACING, re.compile(rf".*(?:\(|-[0-9]{{2}}|-0*[1-9][0-9.]*+(?!pt|px|%)|{_FAR}).*")
    ),
    # A smaller one is judged by the margin and padding beside it.
    "text-indent": re.compile(
        rf".*(?:\(|-[3-9][0-9]{{2}}|(?<![.0-9])[0-9]{{3}}(?:\.[0-9]*)?%|{_FAR}).*"
    ),
    "z-index": re.compile(r".*-.*"),
    # An inner shadow covers the background, but not the text.
    **dict.fromkeys(
        ("box-shadow", "-webkit-box-shadow"), re.compile(r".*(?:inset|var\(|env\(|attr\().*")
    ),
    "color-scheme": re.compile(r".*(?:dark|\().*"),  # Text is then white by default.
    "outline-offset": re.compile(r".*[-(].*"),  # An outline inside the box covers the text.
}
_BOX = (
    *("height", "max-height", "width", "max-width", "line-height"),
    *("block-size", "max-block-size", "inline-size", "max-inline-size"),
    *(f"-webkit-{limit}logical-{side}" for limit in ("", "max-") for side in ("height", "width")),
    *("grid", "grid-template", "column-height"),
    *(f"grid-{kind}-{track}" for kind in ("auto", "template") for track in ("rows", "columns")),
)
# A line through the text covers it only with a color or thickness of its own.
_PLAIN_LINE = re.compile(
    r"(?:(?:none|underline|overline|line-through|blink|solid|double|dotted|dashed|wavy|auto|all"
    r"|from-font|currentcolor|initial|inherit|unset|revert|revert-layer)(?: |$))+"
)
_LINES = ("underline", "overline", "line-through")
_LINED_TAGS = ("u", "ins", "s", "strike", "del", "abbr", "acronym")
_LINE_SIZES = re.compile(
    r"(?<![0-9])((?:[0-9]++(?:\.[0-9]++)?|\.[0-9]++)(?:e[-+]?[0-9]++)?)([a-z]++|%)"
)
_ESCAPE = re.compile(r"\\(?:([0-9a-f]{1,6})[ \t\r\n\f]?|([^0-9a-f\r\n\f]))")
# An escaped mark, such as "\;", counts for nothing, and neither does one in a URL.
_CSS_MARK = re.compile(r"\\[^\r\n\f]?|(?<![\w-])url\([^)]*\)?|[][(){};]")
# What in a style sheet may show text that a filing hides, by what hides it. Only an
# important rule or an animation goes before a style, and neither before an important one.
_SETS = r"(?<![\w-])(?:{})\s*+:"
_SETS_ANY = re.compile(_SETS.format("display|visibility|(?:-webkit-)?opacity|font|font-size|all"))
_KEYFRAMES = re.compile(r"@(?:-[a-z]+-)?keyframes[^{}@]*+\{(?:[^{}]*+\{[^{}]*+\}?)*+")
_IMPORTANT = rf"{_SETS_ANY.pattern}(?!\s*+none)[^;{{}}!:]*+!\s*+important"
# Without a box of its own, an element shows its text whatever its opacity is.
_NO_BOX = _SETS.format("display") + r"\s*+(?:contents|var\()"
_MAY_SHOW = {
    "style": re.compile(_IMPORTANT),
    "faint": re.compile(f"{_IMPORTANT}|{_NO_BOX}"),
    "faded": re.compile(_NO_BOX),
    "gone": re.compile(rf"{_NO_BOX}[^;{{}}!:]*+!\s*+important"),
    "attribute": re.compile(rf"{_SETS.format('display|all')}(?!\s*+none)"),
    # A rule may also give it a display with which nothing hides it.
    "until found": re.compile(
        rf"{_SETS.format('content-visibility|all')}|{_NO_BOX}|{_SETS.format('display')}\s*+"
        r"(?:(?:flow )?inline(?!-(?:block|flex|grid))|table(?!-cell)|ruby|math|initial|unset"
        r"|inherit)"
    ),
    # An element inherits its visibility and font size, unless a rule sets them.
    "around": re.compile(_SETS.format("font|font-size|visibility|all")),
}
# With one of these, a browser can leave out what the box holds.
_SKIPS_CONTENT = re.compile(
    r".*(?:flow-root|flex|grid|inline-block|table-cell|-webkit-box).*"
    r"|(?!.*(?:inline|math|ruby|table)).*(?:block|flow|list-item).*"
)
_CLIPS = re.compile(r".*(?:hidden|clip|auto|scroll).*")
# What browsers accept for the properties that surely hide or show. "?" is a value that
# cannot be told here: it undoes an earlier one, and the text is doubtful.
_INHERITS = ("inherit", "unset", "revert", "revert-layer")
_NO_MEDIA_BOX = ("", "none", "contents", "by attribute")
_MEDIA_IN_LINE = re.compile(
    r"(?:.* )?(?:-webkit-)?inline\b.*|math|run-in|ruby|initial|unset|inherit|revert.*|\?"
)
_VISIBILITY = {
    **{value: value for value in ("visible", "hidden", "collapse")},
    "initial": "visible",
    "?": "visible",  # Perhaps, so that the element is doubtful but not left out.
}
_NUMBER = r"[-+]?(?:[0-9]++(?:\.[0-9]++)?|\.[0-9]++)(?:e[-+]?[0-9]++)?"
# Two or three of these words may stand in any order.
_DISPLAY_WORDS = [
    *itertools.product(
        ("", "block", "inline"),
        ("flow", "flow-root", "flex", "grid", "table", "ruby", "math"),
    ),
    *itertools.product(("", "block", "inline"), ("", "flow", "flow-root"), ("list-item",)),
]
_DISPLAYS = {
    " ".join(filter(None, order))
    for words in _DISPLAY_WORDS
    for order in itertools.permutations(words)
}
_OWN_UNIT = r"p[txc]|in|cm|mm|q|r(?:em|ex|ch|ic|cap|lh)|(?:[sld]?v|cq)(?:w|h|i|b|min|max)"
_RELATIVE_UNIT = r"em|ex|ch|ic|cap|%"
# The CSS properties that may show what a flex or a grid box holds in another order.
_ORDERS = {
    "flex-direction": "(?:row|column)(?:-reverse)?",
    "flex-wrap": "nowrap|wrap(?:-reverse)?",
    "order": "[-+]?[0-9]+",
    "-webkit-box-direction": "normal|reverse",
    "-webkit-box-ordinal-group": "[+]?0*[1-9][0-9]*",
}
_OF_AN_ITEM = {"order", "-webkit-box-ordinal-group"}  # The others are those of the box.
_USUAL_ORDER = re.compile("|row|column|nowrap|wrap|normal|[-+]?0+|initial|unset|revert(?:-layer)?")
# The CSS properties that may let a word go on in the next line, and their values that do.
_SPLITS = {
    "word-break": ("break-all", "break-word", "?"),
    "overflow-wrap": ("anywhere", "break-word", "?"),
    "line-break": ("anywhere", "?"),
    "hyphens": ("auto", "?"),
}
_SPLITS_PREFIX = re.compile(
    "^-(?:webkit|moz|ms|epub)-(?=(?:word-break|word-wrap|line-break|hyphens)$)"
)
_SOFT_BREAKS = frozenset("\u200b\u00ad")  # A line may end at these, although they do not show.
_VALID = {
    **{
        name: re.compile(rf"{values}|initial|inherit|unset|revert(?:-layer)?|\?")
        for name, values in _ORDERS.items()
    },
    "display": re.compile(
        rf"none|contents|block|{'|'.join(sorted(_DISPLAYS))}"
        r"|inline(?:-block|-flex|-grid|-table)?|-webkit-(?:inline-)?(?:box|flex)|ruby-text"
        r"|table-(?:row|cell|caption|column|(?:row|header|footer|column)-group)"
        r"|initial|inherit|unset|revert(?:-layer)?|\?"
    ),
    "opacity": re.compile(rf"{_NUMBER}%?|initial|inherit|unset|revert(?:-layer)?|\?"),
    "visibility": re.compile(r"visible|hidden|collapse|initial|inherit|unset|revert(?:-layer)?|\?"),
    "font-size": re.compile("zero|own|relative"),
    "word-break": re.compile(
        r"normal|break-all|keep-all|break-word|auto-phrase|initial|inherit|unset"
        r"|revert(?:-layer)?|\?"
    ),
    "overflow-wrap": re.compile(
        r"normal|anywhere|break-word|initial|inherit|unset|revert(?:-layer)?|\?"
    ),
    "line-break": re.compile(
        r"auto|loose|normal|strict|anywhere|initial|inherit|unset|revert(?:-layer)?|\?"
    ),
    "hyphens": re.compile(r"none|manual|auto|initial|inherit|unset|revert(?:-layer)?|\?"),
    "white-space": re.compile(
        r"normal|nowrap|pre(?:-line|-wrap)?|break-spaces|initial|unset|inherit|\?|[a-z-]+ [a-z-]+"
    ),
    "text-wrap-mode": re.compile(
        r"wrap|nowrap|initial|inherit|unset|revert(?:-layer)?|\?"  # Or white-space tells.
    ),
    "letter-spacing": re.compile(
        rf"normal|0|{_NUMBER}(?:{_OWN_UNIT}|{_RELATIVE_UNIT}|lh)"
        r"|initial|inherit|unset|revert(?:-layer)?|\?"
    ),
    "vertical-align": re.compile(
        rf"baseline|sub|super|text-top|text-bottom|middle|top|bottom|0|{_NUMBER}(?:{_OWN_UNIT}|{_RELATIVE_UNIT}|lh)"
        r"|initial|inherit|unset|revert(?:-layer)?|\?"
    ),
    "content-visibility": re.compile(
        r"visible|auto|hidden|initial|inherit|unset|revert(?:-layer)?|\?"
    ),
    "column-span": re.compile(r"all|none|initial|inherit|unset|revert(?:-layer)?|\?"),
    "clear": re.compile(
        r"none|left|right|both|inline-(?:start|end)|initial|inherit|unset|revert(?:-layer)?|\?"
    ),
    "float": re.compile(
        r"none|left|right|inline-(?:start|end)|initial|inherit|unset|revert(?:-layer)?|\?"
    ),
    "position": re.compile(
        r"static|relative|absolute|fixed|(?:-webkit-)?sticky"
        r"|initial|inherit|unset|revert(?:-layer)?|\?"
    ),
}
_PREFIXED = re.compile(
    "^-webkit-(?=(?:flex-(?:direction|flow|wrap)|order|columns|column-(?:count|width|gap|span))$)"
)
_SIZE = re.compile(rf"({_NUMBER})([a-z]*|%)")
_SIDE = re.compile(rf"0|auto|{_NUMBER}(?:p[txc]|in|cm|mm|q|r?em|ex|ch|%)")
# The CSS properties that move text to the left or right, by what they move.
_SIDEWAYS = {
    **{name: name for name in ("text-indent", "margin", "padding", "left", "right", "translate")},
    **{"margin-left": "margin", "padding-left": "padding"},
    **dict.fromkeys(("transform", "-webkit-transform"), "transform"),
    **dict.fromkeys(("margin-inline", "margin-inline-start", "-webkit-margin-start"), "start"),
    **dict.fromkeys(("inset-inline", "inset-inline-start"), "inset"),
    "inset-inline-end": "right",
}
_SURE_LENGTH = rf"(?:0|{_NUMBER}(?:p[txc]|in|cm|mm|q|r?em|ex|ch|%))"
# The values that a browser surely takes, so that they replace an earlier one.
_SURE_MOVES = {
    "transform": re.compile(
        r"none|initial|unset|revert"
        rf"|translate(?:[xy]\( ?{_SURE_LENGTH}|\( ?{_SURE_LENGTH}(?: ?, ?{_SURE_LENGTH})?) ?\)"
    ),
    "translate": re.compile(rf"none|initial|unset|revert|{_SURE_LENGTH}(?: {_SURE_LENGTH})?"),
    "text-indent": re.compile(rf"initial|{_SURE_LENGTH}"),
}
_BESIDE = re.compile(
    r"left|right|inset(?:-inline(?:-start|-end)?)?"
    r"|margin(?:-left|-right|-inline(?:-start|-end)?)?|-webkit-margin-(?:start|end)"
)
# The same for those that move it up.
_UPWARD = {
    **{name: name for name in ("top", "bottom", "margin", "translate")},
    **{"margin-top": "margin", "inset-block-end": "bottom"},
    **dict.fromkeys(("transform", "-webkit-transform"), "transform"),
    **dict.fromkeys(("margin-block", "margin-block-start", "-webkit-margin-before"), "before"),
    **dict.fromkeys(("inset-block", "inset-block-start"), "inset"),
}
# What moves a part of a line up or down, by the side that it is measured from.
_ALOFT = {
    **dict.fromkeys(("top", "inset-block-start"), ("top",)),
    **dict.fromkeys(("bottom", "inset-block-end"), ("bottom",)),
    **dict.fromkeys(("inset", "inset-block"), ("top", "bottom")),
}
# These may push text out of a box that is too small for it, to the left or up.
_ALIGNS = re.compile(
    r"(?:-webkit-)?(?:align|justify|place)-(?:content|items|self)|-webkit-box-(?:align|pack)"
)
_PUSHES = re.compile(
    r"(?<![\w-])(?<!(?<!un)safe )"
    r"(?:(?:flex-|self-)?end|(?:anchor-)?center|right|last|inherit)(?![\w-])|\("
)
# The alignments that a browser takes for each property, and all the words that it knows.
_EDGES = r"(?:(?:un)?safe )?(?:(?:flex-)?(?:start|end)|center"
_SPREADS = r"normal|stretch|space-(?:between|around|evenly)"
_BASELINE = r"(?:first |last )?baseline"
_ITEMS = rf"normal|stretch|{_BASELINE}|{_EDGES}|self-(?:start|end)"
_ALIGNED = {
    name: re.compile(values)
    for name, values in {
        "align-content": rf"{_SPREADS}|{_BASELINE}|{_EDGES})",
        "justify-content": rf"{_SPREADS}|{_EDGES}|left|right)",
        "align-items": rf"{_ITEMS})",
        "justify-items": rf"{_ITEMS}|left|right)"
        r"|legacy(?: (?:left|right|center))?|(?:left|right|center) legacy",
        "align-self": rf"auto|anchor-center|{_ITEMS})",
        "justify-self": rf"auto|anchor-center|{_ITEMS}|left|right)",
        "box-align": r"start|end|center|baseline|stretch",
        "box-pack": r"start|end|center|justify",
    }.items()
}
_COPIES = re.compile("initial|inherit|unset|revert(?:-layer)?")
_STAYS = re.compile(rf"{_BASELINE}|{_EDGES}|self-(?:start|end))")
# Not every browser takes "anchor-center" for the same properties, or "first end" at all, so
# that they are left out.
_ALIGNMENT_WORDS = re.compile(
    rf"(?:(?:(?:un)?safe|(?:first |last )?baseline|normal|stretch|auto|justify|legacy"
    rf"|left|right|center|(?:flex-|self-)?(?:start|end)|space-(?:between|around|evenly)"
    rf"|{_COPIES.pattern})(?: |$))+"
)
# The properties that make a box narrow, and those that make it short.
_WIDTHS = re.compile(r".*(?:width|inline-size|-columns)|grid(?:-template)?|text-indent")
# Such a height comes from what the box holds.
_HELD_HEIGHT = re.compile(
    r"auto|initial|unset|revert(?:-layer)?|(?:-webkit-)?(?:min|max|fit)-content"
)
_OWN_HEIGHT = re.compile(r"(?:min-)?(?:height|block-size)|-webkit-(?:min-)?logical-height")
_UP_AND_DOWN = ("top", "bottom")
# The longer names come first.
_EDGE_SIDES = {
    **{"block-start": ("top",), "block-end": ("bottom",), "block": ("top", "bottom")},
    **{"inline-start": ("left",), "inline-end": ("right",), "inline": ("left", "right")},
}
_NO_SHRINK = r"[+]?(?:0+(?:\.0+)?|\.0+)"
_STIFF = re.compile(rf"none|[+]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+) {_NO_SHRINK} (?:auto|content)")
_NEVER_SHRINKS = re.compile(rf"none|[0-9.]+ {_NO_SHRINK}(?: .+)?")
# The width of a box with one of these is not worked out from what it holds.
_BENDS = re.compile(r"all|aspect-ratio|contain(?:er(?:-type)?)?|.*(?:column(?:s|-.+)|writing-mode)")
# These do not keep what is in a block from spanning the columns around it.
_LETS_SPAN = re.compile(
    r"(?:font|background|margin|padding|border|text-decoration)(?:-[a-z-]+)?"
    r"|text-align|text-transform|color|line-height|(?:letter|word)-spacing|(?:min-|max-)?width|clear|"
)
_PLAIN_COLUMNS = re.compile(
    r"\s*(?:-webkit-)?(?:columns|column-count)\s*:\s*([2-9]|[1-9][0-9])\s*(?:;\s*)?", re.ASCII
)
# What a browser surely takes as a flex shorthand, if it knows the unit.
_SURE_FLEX = re.compile(
    r"none|auto|initial|[0-9.]+(?: [0-9.]+)?(?: (?:[0-9.]+(?:[a-z]+|%)|0|auto|content))?"
)
# A browser sets these apart by a line, if no style tells it how far.
_LISTS = ("dir", "dl", "menu", "ol", "ul")
_SET_APART = frozenset(
    ("blockquote", "dir", "dl", "figure", "listing", "menu", "ol", "p", "pre", "ul", "xmp")
)
# Browser defaults: font size relative to the parent, then block margins in em.
_HEADING_METRICS = {
    "h1": ("2em", 0.67),
    "h2": ("1.5em", 0.83),
    "h3": ("1.17em", 1.0),
    "h4": ("1em", 1.33),
    "h5": ("0.83em", 1.67),
    "h6": ("0.67em", 2.33),
}
# No line ends inside such text.
_ONE_WORD = re.compile("[A-Za-z0-9\\xa0\\u00c0-\\u024f\\u202f\\u2060]*")
# The parts of a text that hold no place to end a line.
_UNBROKEN = re.compile(r"\(?[A-Za-z0-9\xa0\u00c0-\u024f$%.,]+\)?")
_HEIGHTS = re.compile(r"(?!line-).*(?:height|block-size|-rows)|grid(?:-template)?")
_ABSOLUTE_UNITS = {
    **{"px": 1, "pt": 96 / 72, "pc": 16, "in": 96},
    **{"cm": 96 / 2.54, "mm": 96 / 25.4, "q": 96 / 101.6},
}
_DOWNWARD = ("margin", "margin-bottom", "margin-block", "margin-block-end", "-webkit-margin-after")
_START = re.compile(r"(?:-webkit-)?(?:margin|padding)-(?:inline|start)")
# Text with no other style and in no other tags is as high as its lines, or lower.
_PLAIN_STYLES = frozenset(
    "background-color break-after break-before break-inside clear color font font-family font-size"
    " font-style font-weight orphans page-break-after page-break-before page-break-inside"
    " text-align text-decoration widows".split()
)
# So it is between margins that leave it enough room.
_SPACED = re.compile(r"(margin|padding)(-top|-bottom|-left|-right)?")
_SPACE = re.compile(rf"auto|0|({_NUMBER})(p[txc]|in|cm|mm|q|r?em)")
_FONT_UNIT = re.compile(r"\(|(?<=[0-9.])[a-z%]+")
_BREAK_STYLE = re.compile(
    rf"(?:\s*(?:{'|'.join(sorted(_PLAIN_STYLES))})\s*:[^;:/\\(]*+(?:;|$))*+\s*"
)
_FONT_UNITS = frozenset("px pt pc in cm mm q em %".split())
_INLINE_TAGS = frozenset("a abbr acronym b cite em font i small span strong sub sup u".split())
_PLAIN_TAGS = (
    _INLINE_TAGS
    | {"body", "div", "html", "p", "ix:nonnumeric", "ix:nonfraction"}
    | frozenset(
        "address article aside blockquote center dd dir dl dt figcaption figure footer form header"
        " hgroup li main menu nav ol section summary ul".split()
    )
)
# These leave some room beside what they hold.
_INSET_TAGS = frozenset("blockquote dd dir dl figure menu ol ul".split())
# These are blocks unless a style tells otherwise. The parts of a table are not told apart here.
_LINE_TAGS = _ENDS_PARAGRAPH - {"caption", "details", "dialog", "search", "table", "tr"}
_LOW = re.compile(r"(?:-webkit-)?(max-)?(?:height|block-size|logical-height)")
_LINE_WIDTH = re.compile(r"(min-|max-)?(?:width|inline-size)|-webkit-(min-|max-)?logical-width")
# The values that a browser takes for the height of a box or of a line.
_A_HEIGHT = (
    rf"(?:(?!-(?![0.]*+(?![0-9.]))){_NUMBER}(?:{_OWN_UNIT}|{_RELATIVE_UNIT}|r?lh)?"
    r"|.*\(.*|initial|inherit|unset|revert(?:-layer)?|"
)
_INTRINSIC = r"(?:min|max|fit)-content|stretch|-webkit-fill-available)"
_HEIGHT = {
    "": re.compile(rf"{_A_HEIGHT}auto|{_INTRINSIC}"),
    "max-": re.compile(rf"{_A_HEIGHT}none|{_INTRINSIC}"),
    "line-height": re.compile(rf"{_A_HEIGHT}normal)"),
}
# Their letters look like signs. "Segoe UI Symbol" shows letters.
_SYMBOL_FONT = (
    r"(?:(?:wingdings|webdings|marlett|zapf ?dingbats|itc zapf dingbats|monotype sorts)(?![a-z])"
    r"|symbol(?=[\s'\"]*+(?:,|!|$)))"
)
_SYMBOLS = re.compile(rf"[\s'\"]*+{_SYMBOL_FONT}", re.IGNORECASE)
_TINY_SIZE = {"in": 0.01, "cm": 0.03, "mm": 0.3, "pc": 0.1}
# Sums of lengths, with the spaces that a browser needs. Others are not checked here.
_SUM = (
    rf" ?{_NUMBER}(?:{_OWN_UNIT}|{_RELATIVE_UNIT}|lh)"
    rf"(?: [+-] {_NUMBER}(?:{_OWN_UNIT}|{_RELATIVE_UNIT}|lh))*+ ?"
)
_LENGTHS = re.compile(
    rf"calc\({_SUM}\)|(?:min|max)\({_SUM}(?:,{_SUM})*+\)|clamp\({_SUM},{_SUM},{_SUM}\)"
)
_LINE_HEIGHTS = re.compile(
    rf" ?/ ?(?:normal|(?!-(?![0.]*+(?![0-9.]))){_NUMBER}(?:%|{_OWN_UNIT}|{_RELATIVE_UNIT}|r?lh)?"
    rf"|calc\( ?{_NUMBER} ?\)|{_LENGTHS.pattern})"
)
_OWN_SIZES = re.compile(r"(?:xx?-)?small|medium|(?:x{1,3}-)?large")
_FONT_NAMES = frozenset("caption icon menu message-box small-caption status-bar initial".split())
# What may stand before the size in the font shorthand.
_FONT_LOOK = re.compile(
    r"normal|italic|oblique|small-caps|bold(?:er)?|lighter|0*[1-9][0-9.]*|-?[0-9.]+deg"
    r"|(?:(?:ultra|extra|semi)-)?(?:condensed|expanded)"
)
_FONT_KINDS = {
    **{"normal": "", "italic": "style", "oblique": "style", "small-caps": "variant"},
    **dict.fromkeys(("bold", "bolder", "lighter"), "weight"),
}
_NO_FAMILY = "(?:inherit|initial|unset|revert|revert-layer|default)(?= ?(?:,|$))"
_FAMILY = rf"(?:\"\"|''|(?!{_NO_FAMILY})(?:--|-?[a-z_\x80-\U0010ffff])[a-z0-9_\x80-\U0010ffff-]*+"
_FAMILY += r"(?: (?:--|-?[a-z_\x80-\U0010ffff])[a-z0-9_\x80-\U0010ffff-]*+)*+)"
_FAMILIES = re.compile(rf"{_FAMILY}(?: ?, ?{_FAMILY})*+")
# These put in a value from elsewhere.
_UNTOLD = re.compile(r"(?<![a-z-])(?:var|env|attr)\(")
_HELD = r"\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)"
_VARIABLE = re.compile(rf"(?<![a-z-])(?:var|env|attr){_HELD}")
_TAKES_VARIABLE = re.compile(r"(?<![a-z-])var\( ?(--[^ (),]*+)")
_ONLY_VARIABLES = re.compile(r"var\( ?--[^ (),]++(?: ?, ?var\( ?--[^ (),]++)++(?: ?\))++")
_SETS_VARIABLE = re.compile(r"(?<![^\s;{}])(--[^\s:;(){},]*+)\s*+:")
_ONE_VARIABLE = re.compile(r"var\( ?(--[^ (),]*+) ?(?:,([^()]*+))?\)")
_FALLBACK = re.compile(r"var\( ?(--[^ (),]*+) ?(?:, ?([a-z-]++) ?)?\)")
_COLOR_FUNCTION = re.compile(
    rf"(?<![a-z-])(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color|color-mix|light-dark){_HELD}"
)
# What only a box has. Colors, fonts and the like reach what is inside an element without one.
_OF_A_BOX = re.compile(
    r"\s*(?:-webkit-)?(?:(?:margin|padding|border|outline|background|inset|overflow|mask|clip|flex"
    r"|grid|transform|contain|columns?|perspective)(?:-[a-z-]+)?|(?:min-|max-)?(?:width|height"
    r"|inline-size|block-size)|top|right|bottom|left|position|float|box-shadow|(?:backdrop-)?filter"
    r"|translate|rotate|scale|aspect-ratio|content-visibility)\s*:"
)
_WORD = re.compile(rf"(?:[^ ()]|{_HELD})+")
_LINE_HEIGHT = re.compile(r" ?/ ?(?:[a-z]+\([^()]*\)|[^ ()]+)")
_MAY_BE_ZERO = re.compile(r"var|-|min|clamp|(?<![.0-9])[.0]++(?![0-9])")
_QUOTED = r"""("[^"]*"|'[^']*')"""
_BLANK = r"[ \t\n\f\r]"
# Any other doctype, and one with these identifiers, makes a page like one without a doctype.
_DOCTYPE = re.compile(
    rf"doctype{_BLANK}*html{_BLANK}*(?:(?<={_BLANK})"
    rf"(?:public{_BLANK}*{_QUOTED}|system(?={_BLANK}*[\"'])){_BLANK}*(?:{_QUOTED}.*)?)?",
    re.DOTALL,
)
_QUIRKS = re.compile(
    r"html\Z|-//w3o//dtd w3 html strict 3\.0//en//\Z|-/w3c/dtd html 4\.0 transitional/en\Z"
    r"|\+//silmaril//dtd html pro v0r11 19970101//"
    r"|-//(?:as|advasoft ltd)//dtd html 3\.0 aswedit \+ extensions//"
    r"|-//ietf//dtd html (?:2\.0(?: strict)?(?: level [12])?|2\.1e|3(?:\.0|\.2(?: final)?)?)//"
    r"|-//ietf//dtd html(?: strict)?(?: level [0-3])?//"
    r"|-//metrius//dtd metrius presentational//"
    r"|-//microsoft//dtd internet explorer [23]\.0 (?:html(?: strict)?|tables)//"
    r"|-//netscape comm\. corp\.//dtd (?:strict )?html//"
    r"|-//o'reilly and associates//dtd html (?:2\.0|extended (?:relaxed )?1\.0)//"
    r"|-//sq//dtd html 2\.0 hotmetal \+ extensions//"
    r"|-//softquad software//dtd hotmetal pro 6\.0::19990601::extensions to html 4\.0//"
    r"|-//softquad//dtd hotmetal pro 4\.0::19971010::extensions to html 4\.0//"
    r"|-//spyglass//dtd html 2\.0 extended//"
    r"|-//sun microsystems corp\.//dtd hotjava (?:strict )?html//"
    r"|-//w3c//dtd html (?:3 1995-03-24|3\.2(?: draft| final|s draft)?)//"
    r"|-//w3c//dtd html (?:4\.0 (?:frameset|transitional)|experimental (?:19960712|970421))//"
    r"|-//w3c//dtd w3 html//|-//w3o//dtd w3 html 3\.0//"
    r"|-//webtechs//dtd mozilla html(?: 2\.0)?//"
)
_QUIRKS_SYSTEM = "http://www.ibm.com/data/dtd/v11/ibmxhtml1-transitional.dtd"
_Rgb = tuple[float, float, float]
_BLACK: _Rgb = (0, 0, 0)
_WHITE: _Rgb = (255, 255, 255)
_LINK: _Rgb = (0, 0, 238)
_VISITED: _Rgb = (85, 26, 139)
_NAMES = """
aliceblue f0f8ff antiquewhite faebd7 aqua 00ffff aquamarine 7fffd4 azure f0ffff beige f5f5dc
bisque ffe4c4 black 000000 blanchedalmond ffebcd blue 0000ff blueviolet 8a2be2 brown a52a2a
burlywood deb887 cadetblue 5f9ea0 chartreuse 7fff00 chocolate d2691e coral ff7f50
cornflowerblue 6495ed cornsilk fff8dc crimson dc143c cyan 00ffff darkblue 00008b darkcyan
008b8b darkgoldenrod b8860b darkgray a9a9a9 darkgreen 006400 darkgrey a9a9a9 darkkhaki bdb76b
darkmagenta 8b008b darkolivegreen 556b2f darkorange ff8c00 darkorchid 9932cc darkred 8b0000
darksalmon e9967a darkseagreen 8fbc8f darkslateblue 483d8b darkslategray 2f4f4f darkslategrey
2f4f4f darkturquoise 00ced1 darkviolet 9400d3 deeppink ff1493 deepskyblue 00bfff dimgray
696969 dimgrey 696969 dodgerblue 1e90ff firebrick b22222 floralwhite fffaf0 forestgreen 228b22
fuchsia ff00ff gainsboro dcdcdc ghostwhite f8f8ff gold ffd700 goldenrod daa520 gray 808080
green 008000 greenyellow adff2f grey 808080 honeydew f0fff0 hotpink ff69b4 indianred cd5c5c
indigo 4b0082 ivory fffff0 khaki f0e68c lavender e6e6fa lavenderblush fff0f5 lawngreen 7cfc00
lemonchiffon fffacd lightblue add8e6 lightcoral f08080 lightcyan e0ffff lightgoldenrodyellow
fafad2 lightgray d3d3d3 lightgreen 90ee90 lightgrey d3d3d3 lightpink ffb6c1 lightsalmon ffa07a
lightseagreen 20b2aa lightskyblue 87cefa lightslategray 778899 lightslategrey 778899
lightsteelblue b0c4de lightyellow ffffe0 lime 00ff00 limegreen 32cd32 linen faf0e6 magenta
ff00ff maroon 800000 mediumaquamarine 66cdaa mediumblue 0000cd mediumorchid ba55d3
mediumpurple 9370db mediumseagreen 3cb371 mediumslateblue 7b68ee mediumspringgreen 00fa9a
mediumturquoise 48d1cc mediumvioletred c71585 midnightblue 191970 mintcream f5fffa mistyrose
ffe4e1 moccasin ffe4b5 navajowhite ffdead navy 000080 oldlace fdf5e6 olive 808000 olivedrab
6b8e23 orange ffa500 orangered ff4500 orchid da70d6 palegoldenrod eee8aa palegreen 98fb98
paleturquoise afeeee palevioletred db7093 papayawhip ffefd5 peachpuff ffdab9 peru cd853f pink
ffc0cb plum dda0dd powderblue b0e0e6 purple 800080 rebeccapurple 663399 red ff0000 rosybrown
bc8f8f royalblue 4169e1 saddlebrown 8b4513 salmon fa8072 sandybrown f4a460 seagreen 2e8b57
seashell fff5ee sienna a0522d silver c0c0c0 skyblue 87ceeb slateblue 6a5acd slategray 708090
slategrey 708090 snow fffafa springgreen 00ff7f steelblue 4682b4 tan d2b48c teal 008080
thistle d8bfd8 tomato ff6347 turquoise 40e0d0 violet ee82ee wheat f5deb3 white ffffff
whitesmoke f5f5f5 yellow ffff00 yellowgreen 9acd32
""".split()
_NAMED_COLORS = dict(zip(_NAMES[::2], _NAMES[1::2], strict=True))
_NAMED_COLORS |= {"window": "ffffff", "canvas": "ffffff", "windowtext": "000000"}
_NO_COLORS = frozenset(("inherit", "unset", "revert", "revert-layer", "none", "transparent"))
_HEX = re.compile("[0-9a-f]{3}|[0-9a-f]{6}")
_COLOR_IN = re.compile(r"#[0-9a-f]+|(?:rgb|hsl)a?\([^()]*\)|[a-z-]+\(?")
_IMAGES = re.compile(r"url\(|(?:-webkit-)?(?:repeating-)?(?:linear|radial|conic)-gradient\(")
# The parts of a background, each of which it may have once, in any order. A browser ignores
# one with two colors. The '' is an image.
_PLACE = r"(?:0|-?(?:[0-9]++(?:\.[0-9]++)?|\.[0-9]++)(?:px|pt|em|%))"
_PAPER_PART = re.compile(
    r"(?:(?P<color>color)|(?P<image>none|'')|(?P<fixed>scroll|fixed|local)"
    r"|(?P<repeat>repeat-[xy]|(?:no-repeat|repeat|space|round)"
    r"(?: (?:no-repeat|repeat|space|round))?)"
    r"|(?P<box>(?:border|padding|content)-box(?: (?:border|padding|content)-box)?)"
    rf"|(?P<place>(?:(?:left|right) {_PLACE} (?:top|bottom) {_PLACE}"
    rf"|(?:left|center|right|{_PLACE}) (?:top|center|bottom|{_PLACE})"
    rf"|(?:top|center|bottom) (?:left|center|right)|left|center|right|top|bottom|{_PLACE})"
    rf"(?: ?/ ?(?:cover|contain|(?:auto|(?!-){_PLACE})(?: (?:auto|(?!-){_PLACE}))?))?))(?: |$)"
)
_PLAIN_TRACKS = re.compile(
    r"(?:(?:auto|0|(?:[0-9]++(?:\.[0-9]++)?|\.[0-9]++)(?:px|pt|pc|in|cm|mm|r?em|ex|ch|%|fr))"
    r"(?: |$))+"
)
# The last one tells where its color ends: before the padding, if it is the content.
_BOXES = re.compile(r"(?<![\w-])(border|padding|content)-box(?![\w-])")
_COLOR_WORD = re.compile("[a-z]+|#[0-9a-f]+")
_PLAIN_PAPER = re.compile(
    rf"none|initial|#(?:[0-9a-f]{{3,4}}|[0-9a-f]{{6}}|[0-9a-f]{{8}})|{'|'.join(_NAMED_COLORS)}"
)
_UNREADABLE: _Rgb = (-1, -1, -1)  # Text of this color, or on it, may not be seen.
# Browsers give these a background of their own, and black text.
_OWN_PAPERS: dict[str, _Rgb] = {"button": (239, 239, 239), "dialog": _WHITE, "mark": (255, 255, 0)}
_MAX_COLORS = 16  # No filer gives one element more; it bounds the work.
_MAX_VARIABLES = 16  # Bound the names counted each time a formatting element opens again.
# Browsers read bgcolor on these only.
_BGCOLOR_TAGS = frozenset(
    ("body", "col", "colgroup", "table", "tr", "marquee", *_CELLS, *_ROW_GROUPS)
)
_BRACKETS = {")": "(", "]": "[", "}": "{"}
ROOT_HEADING = "(document)"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def text_hash(text: str) -> str:
    """Contract source-span/v1 text hash: ``sha256:<hex>`` of UTF-8 text."""
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class Section:
    id: str
    parent_id: str | None
    heading: str
    heading_path: tuple[str, ...]
    order: int
    start_char: int
    end_char: int


@dataclass(frozen=True)
class SourceSpan:
    """Contract source-span/v1 plus the covered text (in-memory only)."""

    id: str
    section_id: str
    start_char: int
    end_char: int
    text_hash: str
    text: str


@dataclass(frozen=True)
class ExtractedTable:
    id: str
    section_id: str
    order: int
    caption: str | None
    headers: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class XbrlContext:
    id: str
    instant: date | None
    start: date | None
    end: date | None
    dimensions: Mapping[str, str]


@dataclass(frozen=True)
class InlineFact:
    """Raw ix:nonFraction occurrence before normalization (T0104 input)."""

    concept: str
    context_ref: str
    unit_ref: str
    scale: int
    decimals: str | None
    sign: str | None
    format: str | None
    """iXBRL transformation registry format (e.g. ``ixt:num-comma-decimal``);
    None means the plain default numeric rendering."""
    raw_text: str
    span_id: str
    section_id: str
    start_char: int
    end_char: int


@dataclass(frozen=True)
class ParsedDocument:
    content_hash: str
    """``sha256:<hex>`` of the raw source bytes (repository-wide format)."""
    parser_version: str
    text: str
    sections: tuple[Section, ...]
    spans: tuple[SourceSpan, ...]
    tables: tuple[ExtractedTable, ...]
    contexts: Mapping[str, XbrlContext]
    units: Mapping[str, str]
    facts: tuple[InlineFact, ...]
    diagnostics: tuple[str, ...] = ()
    """Per-fact non-fatal diagnostics (e.g. skipped nil/empty facts)."""

    @property
    def reader_warning(self) -> str | None:
        """Check the target span count before publishing a new parsed version."""
        if len(self.spans) > _READER_SPAN_LIMIT:
            return (
                f"READER_TOO_LARGE: {len(self.spans)} spans exceed the "
                f"{_READER_SPAN_LIMIT} target limit"
            )
        return None


@dataclass
class _MutableSection:
    heading: str
    heading_path: tuple[str, ...]
    level: int
    order: int
    start_char: int
    parent_index: int | None
    end_char: int = 0
    # Where the blocks in a heading without an end tag end. The first one is the heading.
    ends: list[int] = field(default_factory=list)


@dataclass
class _RawFactState:
    attrs: dict[str, str | None]
    start: int
    end: int


@dataclass
class _TableState:
    order: int
    section_index: int
    heading_start: int | None = None  # Of the open heading that holds it.
    caption: str | None = None
    headers: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    row_ranges: list[tuple[int, int]] = field(default_factory=list)
    row_start: int = 0
    current_row: list[str] | None = None
    current_row_is_header: bool = True
    cell_parts: list[str] | None = None
    in_caption: bool = False


@dataclass
class _Style:
    """What an element does to the text in it."""

    unseen: bool = False  # Whatever a style sheet says.
    hidden_by: str = ""  # What leaves it out: final or one of _MAY_SHOW.
    final_text: bool = False  # The same for the text in no other element inside it.
    left_out: bool = False
    gone: bool = False  # It surely has no box, not even that of a column.
    contents: bool = False  # It has no box of its own.
    inline: bool = False  # It is a block that a style puts inside a line of text.
    inline_box: bool = False  # A box with its own lines that fits into an outer line,
    own_lines: bool = False  # or one that stands between such lines.
    detached: bool = False  # Absolute or fixed position, outside normal flow.
    floated: bool = False  # It stands at the side of what follows, and of others like it.
    side: str = ""  # Which side that is, if it is told.
    clears: str = ""  # It goes on below those at this side, or at "both".
    flow_root: bool = False  # It is as high as those in it.
    stands: str = ""  # How it stands in its line, if by a word.
    beyond: tuple[float, ...] = (0.0, 0.0, 0.0, 0.0)
    edged: tuple[float, ...] = (0.0, 0.0, 0.0, 0.0)  # The same without the margins.
    """The margins and edges at its sides, outside its width: in each of _UNITS_OF."""
    em: float = field(default=16.0, compare=False)  # How many pixels high its own letters are,
    rem: float = field(default=16.0, compare=False)  # and those of the page, once that is known.
    bases: tuple[str, ...] = ()  # What it may start from as an item in a row,
    grows: bool = False  # and whether it surely gets wider than that,
    may_grow: bool = False  # or may.
    stays: bool = False  # Whether it surely does not get narrower.
    bends: bool = False  # What it holds does not tell how wide it is.
    cell_gap: tuple[float, int] | None = None
    """How far the rows of a table are apart, and in which of _UNITS_OF."""
    joined: float | None = None  # Whether they are not, or 2 if that is as around it.
    cells_apart: float = field(default=0.0, compare=False)  # The same where it is, in pixels,
    cells_join: bool = field(default=False, compare=False)
    rows_high: float | None = None  # How high all rows of a grid are, or else the least.
    rows_told: float = 0.0  # How high those are together that tell.
    rows_unsure: bool = False  # They may be higher than that, whatever they hold.
    columns_wide: float = 0.0  # How wide its columns are together that tell,
    columns_told: bool = False  # and whether all do.
    balanced: int = 0  # Number of equal columns in an otherwise unstyled block.
    text_columns: tuple[float, str, bool] | None = None  # Count, width, and a default gap.
    spans_columns: bool = False
    table_part: str = ""  # What part of a table it is shown as, unless something moves it.
    stretches: bool = False  # It gets wider for a long word.
    rigid: bool = False  # Its cells do not, or may not.
    fixes: bool = False  # It is a table that surely has a fixed layout, if it tells its width.
    gaps: tuple[tuple[float, int], ...] = ((0.0, 0), (0.0, 0))
    """The spaces between rows and between items, as told, with one of _UNITS_OF."""
    row_gap: tuple[float, int] = field(default=(0.0, 0), compare=False)  # The same where it is,
    column_gap: tuple[float, int] = field(default=(0.0, 0), compare=False)  # in pixels or shares.
    box: bool = False  # It is no part of a line, or a box of its own in one.
    breaks: bool = False  # It is a block, whatever its tag is.
    unboxed: bool = False  # Neither it nor what it holds has a box.
    alone: bool = False  # Its text surely has lines of its own.
    cell: str = ""  # Where in a grid it puts itself.
    needs: tuple[float, float] = (0, 0)  # The rows and columns that a grid must have for it.
    placed: bool = False  # In a grid it has a place of its own.
    ordered: bool = False  # In a flex or a grid box it may stand before or after its place.
    copies: bool = False  # It is a flex or a grid box if the element around it is one.
    grid: bool = False
    seeks: bool = False  # As an item of a flex or a grid box it is hidden until it is found.
    folds: bool = False  # It is a table column that shows none of its cells.
    lays: bool = False  # It is a flex or a grid box, and each element in it is a box.
    spreads: bool = False  # It makes a block of each element in it, side by side perhaps.
    clips: bool = False  # Text beyond the box is not shown, and the box may be of any size.
    tiny: bool = False  # The box may be too small for text.
    cuts: bool = False  # Text beyond the box is not shown, whatever its size,
    cuts_low: bool = False  # and that goes for text below it.
    line_drawn: bool | None = None  # Whether it draws a line along its text, if it tells,
    line_up: bool | None = None  # and whether such a line stands higher than usual.
    enough: tuple[float, float] = (math.inf, math.inf)
    """With more rows or columns than these, one of them may be too small for text."""
    """A browser shows nothing of it."""
    doubtful: bool = False
    """A reader may not see it: it may be clipped, moved away or transparent."""
    visibility: str | None = None
    """The CSS visibility that it sets: visible, hidden or collapse."""
    inks: frozenset[_Rgb | None] | None = None
    """The text colors that it may set. None among them is the color around it."""
    papers: frozenset[_Rgb | None] | None = None
    """The same for its background, without images."""
    veils: frozenset[tuple[_Rgb, float]] = frozenset()
    """The colors of its background that let the one around it show through."""
    ink: float | None = None
    """The opacity of the text color, if it sets one."""
    squeeze: tuple[float, float] | None = None
    """How much closer its letters stand, in pixels and in font sizes, if it sets that."""
    shrink: float = 1.0
    """How much of the size and the opacity around it is left, at most all of it."""
    size: str | None = None
    """Its font size, if it sets one: zero, own, or relative to that around it."""
    font: float = 1.0
    """How large that is, next to the size around it or to the usual one."""
    moved: float = 0.0
    """About how many pixels it moves its text to the left, as a negative number."""
    indent: float | None = None
    """The same for the first line, if it sets an indent."""
    lifted: float = 0.0
    """The same for a move up."""
    turns: bool = False  # It rotates or enlarges what it holds, and so any move in it.
    zooms: bool = False  # It enlarges the whole layout of what it holds.
    shifts: bool = False  # It moves its text in some direction.
    floats: bool = False  # It may lie over other text.
    paints: bool = False  # It has a background or a thick border.
    strays: float = 0.0
    """How many pixels it may lie away from its place, over other text."""
    pulls: bool = False  # It moves what follows up over what is above it.
    beside: float = 0.0
    """How many pixels it moves over what is beside it in a line."""
    beside_as_box: float = 0.0
    """The same as an item of a flex or a grid box."""
    aloft: tuple[float, float] = (0.0, 0.0)
    """How many pixels it moves up, and down, from its line."""
    baseline_shift: float = 0.0  # A vertical alignment, independent of positioned offsets.
    baseline_share: float = 0.0  # A share of the element's computed line height.
    highs: tuple[tuple[float, bool], ...] = ()
    """How high it and its content are at most, in pixels or as shares of that around it."""
    floor: float = 0.0  # The same, at least.
    own_height: str = ""  # That which a style asks for,
    most_height: str = ""  # and the most that it allows,
    reach: float = 0.0  # How far down it may push what follows, whatever it holds,
    reach_share: float = 0.0  # also as a share of the height around it.
    shape: float = 0.0  # Its width by its height as told, or infinite if it is inherited.
    ratio: float = field(default=0.0, compare=False)  # The same where it is.
    edges: tuple[float, float, float] = (0.0, 0.0, 0.0)
    """How high its padding is above and below its content, and its borders."""
    border_box: bool = False  # Its height holds these too.
    wraps: bool = False  # It lays out its items in lines that grow with them.
    stiff: bool = False  # As an item in a column, it is as high as what it holds,
    basis: float = math.inf  # or it may start from this height.
    fixed: bool = False  # It is as high as the first of these heights, whatever it holds.
    edge_units: tuple[int, int] = (0, 0)  # In which of _UNITS_OF that is told.
    margins: tuple[float | None, float | None] = (None, None)
    """How far it is from what is above and below it, if a style tells."""
    margin_units: tuple[int, int] = (0, 0)  # In which of _UNITS_OF that is told.
    rows: tuple[tuple[float | None, ...], float | None, int] | None = None
    """How high its rows are, and those that it adds, and how many columns it has; if known."""
    line_height: str = ""  # The winning line-height, including a font shorthand.
    line_size: str = ""  # Its font size for resolving a line height.
    sets: frozenset[str] = frozenset()  # The variables that it may set.
    row: float | None = None  # The least height of a row of its grid, if one may have its own.
    hops: tuple[float, float] = (0.0, 0.0)
    """The same by a transform, which moves only a box."""
    by_height: bool = False  # Its offsets are shares of the height of the box around it.
    height: float | None = None
    """About how many pixels high its box is, if it does not take that from what it holds."""
    narrow: bool = False  # Its box may be narrower than text,
    wide: bool = False  # or is surely not,
    short: bool = False  # or it may be lower,
    tied: bool = False  # or as low as the box around it.
    low: bool = False  # What follows may lie over its text.
    thin: bool | None = None  # The same for its lines, or None as around it.
    rough: bool = field(default=False, compare=False)  # Its text may have any height.
    widths: dict[str, str] = field(default_factory=dict, compare=False)
    """The least, usual and largest width that it asks for, to tell if a low line wraps."""
    scale: tuple[float, float] = field(default=(0, 0), compare=False)
    """How large its font may be, next to the usual one, and to that around it; or 0."""
    white_space: str = ""  # How it wraps and keeps spaces, if it tells.
    wraps_by: str = "told"  # Whether it wraps, if not as that tells.
    splits: dict[str, bool] = field(default_factory=dict, compare=False)
    """Whether each of the properties that it sets lets a word go on in the next line."""
    starts_line: bool = False  # It is a block, which stands on lines of its own.
    padded: bool = field(default=False, compare=False)  # Its text may start lower in it.
    inset: float = field(default=0.0, compare=False)
    """How many pixels narrower than the box around it it is, at most."""
    symbols: bool | None = None  # Its font shows signs in place of letters, or as around it.
    anchors: bool = False  # Those with a place of their own in it are placed from its sides.
    placed_right: bool = False  # Its place is measured from the right side only.
    pushes: bool = False  # In a box too narrow for it, it goes out to the left.
    lifts: bool = False  # What it holds goes out of it at the top if it is too low.
    floats_right: bool = False  # So it does, unless it is an item of a flex or a grid box.
    aligned: frozenset[str] = frozenset()  # How it is aligned to the end as such an item.
    alone_aligned: bool = False  # It has an alignment of its own as such an item.
    loose: frozenset[str] = frozenset()  # The alignments that surely stretch nothing.
    axis: str = ""  # What lays out the items in it: a grid, a row, a column, or it is not told.

    def changes(self) -> bool:
        """Whether it changes the size, the opacity or the place of its text."""
        return (
            self.shrink < 1
            or min(self.moved, self.lifted) < 0
            or self.turns
            or self.zooms
            or self.shifts
            or (self.size, self.indent, self.ink, self.squeeze) != (None, None, None, None)
        )

    def settle(self, parent: _Style, em: float, rem: float) -> None:
        """Set the sizes that depend on the element around it, or on its letters."""
        self.em, self.rem = em, rem
        self.ratio = parent.ratio if self.shape == math.inf else self.shape
        scales = {_LETTERS: em / 16, _PAGE_LETTERS: rem / 16}
        settled = []
        for (far, unit), (around, share) in zip(
            self.gaps, (parent.row_gap, parent.column_gap), strict=True
        ):
            if unit == _INHERITED:
                settled.append((max(far, around), share))
            else:
                settled.append((far * scales.get(unit, 1), unit if unit == _SHARE else 0))
        self.row_gap, self.column_gap = settled
        far, unit = self.cell_gap or (0, _INHERITED)
        if far < 1e6:  # Or else it is not known.
            far = parent.cells_apart if unit == _INHERITED else far * scales.get(unit, 1)
        self.cells_apart = far
        self.cells_join = parent.cells_join if self.joined in (None, 2) else bool(self.joined)


class _Sides(NamedTuple):
    """Where boxes at the side of the text stand."""

    start: float = 0.0  # Where the last ones start,
    end: float = 0.0  # where they end,
    used: float = 0.0  # and how wide they are.
    left: float = 0.0  # Where those at the left end,
    right: float = 0.0  # and those at the right.

    def below(self, side: str) -> float:
        """Where it goes on below those at a side."""
        return {"": 0, "left": self.left, "right": self.right}.get(side, self.end)

    def ending(self, end: float, side: str) -> _Sides:
        """The same with one more that ends there."""
        left = self.left if side == "right" else max(self.left, end)
        right = self.right if side == "left" else max(self.right, end)
        return self._replace(end=max(self.end, end), left=left, right=right)


@dataclass
class _Columns:
    """What the columns of a table tell about how wide its cells are."""

    widths: list[str] = field(default_factory=list)  # As in CSS, or "" if it is not told.
    first: int = -1  # Where the last group of them starts, while it holds no column.
    usual: str = ""  # How wide the columns in that group are, if they do not tell.
    held: dict[int, float] = field(default_factory=dict)
    """Up to which row an earlier cell takes up a column."""
    row: int = -1  # The row that is looked at,
    taken: int = 0  # and how many columns its cells have taken up.
    most: int = 0  # In how many columns a cell has started so far.

    def following(self, row: int) -> int:
        """The column of the next cell in a row."""
        if row != self.row:
            self.row, self.taken = row, 0
        while self.held.get(self.taken, -1) >= row:
            self.taken += 1  # A cell of an earlier row is there.
        return self.taken


@dataclass(slots=True)
class _Run:
    """Cells that stand side by side."""

    start: float  # Where they start,
    area: float  # and how much all text took up before them.
    between: bool = False  # Something else stands in a cell of its own beside them.


class _Line(NamedTuple):
    """Where a line is that stands in a box which limits the height."""

    down: float = 0.0  # In pixels from the start of that box.
    high: float = 0.0  # How high it is as far as it goes, or 0 without anything in it.
    used: float = 0.0  # How much of its width is taken.
    margin: float = 0.0  # That of the box above. Those that meet are one.
    breakable: bool = False  # A single word may span several inline elements.
    gap: bool = False  # A collapsed space between inline elements.
    start: int = 0  # Where its text starts.
    sunk: bool = False  # Something high in it moves its text out of the box.
    broken: float = -1  # Where the last <wbr> is in it, if any. Any text may end a line there.


@dataclass(slots=True)
class _OpenElement:
    tag: str
    start: int
    style: _Style
    attrs: frozenset[tuple[str, str | None]] = frozenset()
    # What makes the text doubtful together with the elements around this one.
    boxed: bool = False
    changed: bool = False
    unboxed: bool = False  # It, or an element around it, has no box.
    thin: bool = False  # The lines in it may lie over each other.
    low: bool = False  # It, or a box around it, may be too low for its text.
    rough: bool = False  # Its text may have any height.
    line_width: float = 800  # How many pixels its lines may be wide,
    letter: float = 1.0  # and how large its letters, next to the usual ones.
    column_width: float | None = None  # Inside one text column, not the whole box.
    span_width: float | None = None  # That of the box around it whose columns one may span.
    white_space: str = "normal"
    splits: dict[str, bool] = field(default_factory=dict)  # As above, with those around it.
    starts_line: bool = False  # What follows it stands on a new line.
    inset: float = 0.0  # How many pixels narrower than the page it is, at most.
    beside: bool = False  # It may stand next to what comes before it.
    symbols: bool = False  # Its letters look like signs.
    squeezes: bool = False  # It is a grid with a track that may be too small for text.
    holds_edge: bool = False  # Something in it clips its text, or has a background.
    painted: bool = False  # It, or an element around it but not the page, has a background.
    holds_html: bool = False
    foreign: bool = False  # It belongs to a drawing or a formula.
    covers: bool = False  # It, or a box in it, may hide the text that it lies over.
    shadow: bool = False  # It shows in place of all else in the element around it.
    # Whether each place in it shows what the element around holds for it, by name.
    places: dict[str, bool] = field(default_factory=dict)
    shown: list[str] = field(default_factory=list)  # Those that show so far.
    # The places in the first such element that it has. A second is an ordinary <template>.
    rooted: dict[str, bool] | None = None
    slot: str = ""  # The place in it for which this element is.
    links: bool = False  # It is an <a> with an address.
    line_up: bool = False  # A line that is drawn along its text stands higher than usual.
    sized: bool = False  # It is a <font> with a size.
    placed: list[tuple[int, int, str]] = field(default_factory=list)  # Such elements in it.
    unshown: bool = False  # It, or one around it in the same <template>, shows nothing.
    replaced: bool = False  # A <template> in it shows in its place, in that of another one.
    sought: bool = (
        False  # It is an item of a flex or a grid box here, and hidden until it is found.
    )
    lays_at: int = -1  # The flex or grid box that lays out the elements in it.
    clip_at: int = -1  # The nearest box that clips the lines inside it.
    limited_at: int = -1  # A box that restrains the height within a clip.
    available: float = math.inf  # The height available in that box, if known.
    definite: float | None = None  # The height of the box around its text, if that is told.
    shared: float | None = None  # The same if it is not only limited: shares are of this.
    began: float = 0.0  # Where what it holds starts, in pixels.
    tall: bool = False  # A line in it is so much higher than usual that others may not fit.
    row: tuple[bool, float | None] = (False, None)  # Whether its row is known, and its height.
    items: int | None = 0  # How many elements it has laid out so far, if in order.
    most: float = 0.0  # Where the longest cell of this table row ends.
    stacked: bool = False  # It has laid out one below the other so far.
    extra: float = 0.0  # How much of the gaps in it does not make it higher.
    area: float = 0.0  # How much all text that wraps took up before it,
    word: float = 0.0  # and how wide the longest word was in the box around it.
    words: float = 0.0  # How wide the longest words of the boxes side by side in it are.
    run: _Run | None = None  # The cells in it that stand side by side so far.
    spanning: float = 0.0  # What the text takes up of the cells in it that span more rows,
    last: float = -1  # and the last of these rows.
    columns: _Columns | None = None  # Those of this table, if they are told.
    rows: int = 0  # How many rows of this table have ended,
    spans: dict[float, float] | None = None
    """and how far down the cells go that span up to one of the next."""
    cell_padding: float = 0.0  # What this table asks for around the text in its cells.
    cell_gap: float = 0.0  # How much further than usual the rows of this table are apart.
    before: tuple[_Line, _Sides, _OpenElement, int | None, bool, float] | None = None
    """What to go on with, as if it had not been there."""
    row_top: float = 0.0  # The start of a row of side-by-side items.
    widest: float = 0.0  # Width of the longest completed line inside this box.
    plain_lines: int = 0  # Single-line blocks that can be balanced across columns.
    stretches: bool = False  # It gets wider for a long word,
    spreads: bool = False  # or for all of its text.
    nested: bool = False  # It is a list in another.
    row_end: float | None = None  # The furthest end of the earlier items in that row.
    outer_line: _Line | None = None  # Where the line around it was before it.
    floats: _Sides | None = None  # Those beside it in the box around it.
    float_at: _Sides | None = None  # The same with this one.
    raised: float = 0.0  # Nested inline lifts accumulate on the same line.
    line: float = 0.0  # About how high its lines are, or 0 if that is usual or not known.
    spacing: float = 0.0  # The same in font sizes, if it asks for that.
    font_pixels: float = 16.0
    strut: float = 0.0  # About how high a line is that holds a part of it.
    block_at: int = -1  # The block in whose lines its text stands.
    ruled_at: int = -1  # Where the last rule in it is. Another passage starts there.
    sunk_from: int = -1  # From such a place on, something may move its text out of the box.
    narrow: bool = False  # The box around its text may be too narrow for that,
    narrows: bool = False  # or that around what has a place of its own in it.
    short: bool = False  # The same for its height.
    height: float | None = None  # That of the box around its text, as above.
    aside: float = 0.0  # How many pixels it and those around it move aside in their line.
    aloft: tuple[float, float] = (0.0, 0.0)  # The same up, and down.
    around: int = -1  # If it ended early, where to look for the element around it.
    cells: set[str] | None = None  # The places in it that are taken.

    @property
    def text_width(self) -> float:
        return self.line_width if self.column_width is None else self.column_width


def _is_nil(attrs: Mapping[str, str | None]) -> bool:
    return (attrs.get("nil") or "").strip().lower() in ("true", "1")


def _name_or_string(quoted: str) -> str:
    return " wingdings " if _SYMBOLS.match(quoted[1:-1]) else ' "" '


def _plain_css(css: str) -> str:
    """The CSS in lower case, without its comments, and with '' for each URL and "" for a string.

    The name of any symbol font stays, as one of them.
    """
    return _CSS_STRING_OR_COMMENT.sub(
        # A string makes a value invalid; a comment only separates words.
        lambda found: (
            (_name_or_string(found[0]) if found[2] else "\\")
            if found[1]
            else " " if found[0][0] == "/" else " '' "
        ),
        css,
    ).lower()


def _declarations(css: str) -> tuple[list[str], str, bool]:
    """Split a style as a browser does.

    Return the declarations, the one that an open bracket leaves without an end, and
    whether any brackets hold a semicolon or do not pair up.
    """
    found: list[str] = []
    held: list[str] = []
    start, valid, odd = 0, True, False
    for match in _CSS_MARK.finditer(css):
        mark = match[0]
        if mark in _BRACKETS.values():
            held.append(mark)
        elif mark == ";" and not held:
            if valid:
                found.append(css[start : match.start()])
            start, odd, valid = match.end(), odd or not valid, True
        elif mark in _BRACKETS and held and held[-1] == _BRACKETS[mark]:
            held.pop()
        elif mark == ";" or mark in _BRACKETS or "(" in mark[4:]:
            valid = False
    if held:
        return found, css[start:] if valid else "", True
    return found + [css[start:]] * valid, "", odd or not valid


def _may_show(css: str) -> set[str]:
    """What a style sheet may show that a filing hides, by what hides it."""
    css = _plain_css(css)
    if "\\" in css or "@import" in css:
        return set(_MAY_SHOW)
    shown = {kind for kind, rule in _MAY_SHOW.items() if rule.search(css)}
    if any(map(_SETS_ANY.search, _KEYFRAMES.findall(css))):
        shown |= {"style", "faint"}
    return shown


# With commas or without, the numbers and percentages that a browser takes.
_PER = f"{_NUMBER}%"
_CHANNELS = re.compile(
    rf"rgba?\( ?(?:{_NUMBER} ?, ?{_NUMBER} ?, ?{_NUMBER}|{_PER} ?, ?{_PER} ?, ?{_PER})"
    rf"(?: ?, ?{_NUMBER}%?)? ?\)"
    rf"|hsla?\( ?{_NUMBER}(?:deg)? ?, ?{_PER} ?, ?{_PER}(?: ?, ?{_NUMBER}%?)? ?\)"
    rf"|(?:rgba?\( ?{_NUMBER}%?|hsla?\( ?{_NUMBER}(?:deg)?) {_NUMBER}%? {_NUMBER}%?"
    rf"(?: ?/ ?{_NUMBER}%?)? ?\)"
)


def _rgb(value: str) -> tuple[_Rgb, float]:
    """Read a CSS color and its opacity."""
    digits = _NAMED_COLORS.get(value) or (value[1:] if value.startswith("#") else "")
    if re.fullmatch("[0-9a-f]{3,4}|[0-9a-f]{6}|[0-9a-f]{8}", digits):
        if len(digits) < 6:
            digits = "".join(2 * digit for digit in digits)
        channels = bytes.fromhex(digits.ljust(8, "f"))
        return (channels[0], channels[1], channels[2]), channels[3] / 255
    if not _CHANNELS.fullmatch(value):
        return _UNREADABLE, 1  # A browser ignores a color that is not valid.
    parts = [
        re.fullmatch(rf"({_NUMBER})(%|deg)?", part)
        for part in re.split(r"[ ,/]+", value.partition("(")[2].strip(") "))
    ]
    numbers = [min(max(float(part[1]), -1e6), 1e6) for part in parts if part]
    if len(numbers) != len(parts) or len(parts) not in (3, 4):
        return _UNREADABLE, 1
    percent = [part is not None and part[2] == "%" for part in parts]
    opacity = numbers[3] / (100 if percent[3] else 1) if parts[3:] else 1
    if value.startswith("hsl"):
        saturation, lightness = (min(max(number / 100, 0), 1) for number in numbers[1:3])
        red, green, blue = colorsys.hls_to_rgb(numbers[0] % 360 / 360, lightness, saturation)
        return (red * 255, green * 255, blue * 255), opacity
    red, green, blue = (
        min(max(number * 2.55 if per else number, 0), 255)
        for number, per in zip(numbers[:3], percent, strict=False)
    )
    return (red, green, blue), opacity


def _html_color(value: str) -> _Rgb:
    """Read the color of an HTML attribute, which may leave out the "#"."""
    value = value.strip().lower()
    if _HEX.fullmatch(value):
        # Each of three digits is then a whole channel, unlike after a "#".
        value = "#" + (value if len(value) == 6 else "".join(f"0{digit}" for digit in value))
    # A browser makes some color of anything else.
    return _rgb(value)[0] if value in _NAMED_COLORS or len(value) in (4, 7) else _UNREADABLE


def _paper(value: str, veils: set[tuple[_Rgb, float]]) -> set[_Rgb | None]:
    """The colors that a CSS background may have. None is the one around it.

    Add those that let it show through to the veils, with their opacity.
    """
    papers: set[_Rgb | None] = set()
    for found in _COLOR_IN.findall(value):
        if found in _NAMED_COLORS or found[0] == "#" or found[-1] == ")":
            color, opacity = _rgb(found)
            if 0 < opacity < 1 and color != _UNREADABLE:
                veils.add((color, opacity))
            papers |= {color} if opacity >= 1 else {color, None} if opacity > 0 else {None}
        elif found == "transparent" or _IMAGES.fullmatch(found):  # It may be small.
            papers.add(None)
        elif found == "currentcolor" or found[-1] == "(":
            papers.add(_UNREADABLE)
    if not _is_usual_paper(value):
        papers.add(None)  # A browser may ignore it.
    return papers or {None}


def _is_usual_paper(value: str) -> bool:
    """Whether a browser surely accepts this background, if it does so with its colors."""
    for found in _COLOR_IN.findall(value):
        if found in _NAMED_COLORS or found[0] == "#" or found[-1] == ")":
            value = value.replace(found, "color", 1)
    at = 0
    seen: set[str | None] = set()
    while at < len(value):
        part = _PAPER_PART.match(value, at)
        if part is None or part.lastgroup in seen:
            return False
        at = part.end()
        seen.add(part.lastgroup)
    return True


def _alike(some: Iterable[_Rgb], others: Collection[_Rgb]) -> bool:
    """Whether a reader could not tell one of these colors from one of the others."""
    return any(
        _UNREADABLE in (one, other)
        or all(abs(a - b) <= 16 for a, b in zip(one, other, strict=True))
        for one in some
        for other in others
    )


def _font_size(name: str, value: str, unitless: bool) -> tuple[str, bool]:
    """Whether a CSS size is zero, own or relative, or "" if a browser ignores it; and any doubt."""
    if name == "font":
        if value in _FONT_NAMES or value in _INHERITS:
            return "relative" if value in _INHERITS else "own", False
        line_height = _LINE_HEIGHT.search(value)
        value = _LINE_HEIGHT.sub("", value, count=1)
        if line_height and not _LINE_HEIGHTS.fullmatch(line_height[0]):
            return "own" if "(" in line_height[0] else "", True  # A browser ignores it all.
    if "(" in value:
        known = name == "font-size" and re.match(r"(?:calc|min|max|clamp)\(", value)
        relative = re.search(rf"[0-9.](?:{_RELATIVE_UNIT})(?![a-z])", value)
        absolute = re.search(rf"[0-9.](?:{_OWN_UNIT})(?![a-z])|{_UNTOLD.pattern}", value)
        # The line height and the container around it are not tracked.
        line = re.search(r"[0-9.](?:r?lh|cq[a-z]+)(?![a-z])", value)
        # A browser ignores one that is not valid.
        unsure = _MAY_BE_ZERO.search(value) is not None or not _LENGTHS.fullmatch(value)
        if known and relative and not absolute and not line:
            return "relative", unsure
        lengths = re.findall(rf"({_NUMBER})({_OWN_UNIT})(?![a-z])", value)
        tiny = all(float(number) * _PIXELS[unit] < 1 for number, unit in lengths)
        return "own", not known or unsure or tiny or line is not None
    if name == "font":  # The font family comes last.
        words = value.split(" ")
        look = 0
        kinds: list[str] = []
        while look < len(words) and _FONT_LOOK.fullmatch(words[look]):
            word = words[look]
            if word.endswith("deg"):  # Of a slant, right behind it.
                angle = re.fullmatch(_NUMBER, word[:-3]) and abs(float(word[:-3])) <= 90
                if not angle or not look or words[look - 1] != "oblique":
                    return "", True
            else:
                kinds.append(_FONT_KINDS.get(word, "weight" if word[0].isdigit() else "width"))
                if word[0].isdigit() and not (
                    re.fullmatch(_NUMBER, word) and 1 <= float(word) <= 1000
                ):
                    return "", True
            look += 1
        named = [kind for kind in kinds if kind]
        if len(kinds) > 4 or len(named) > len(set(named)):  # Each may stand there once.
            return "", True
        if look > len(words) - 2 or re.match("[-+.]?[0-9]", words[look + 1]):
            return "", False
        # A line height must follow the size, never a family name or a weight.
        if line_height and line_height.start() != len(" ".join(words[: look + 1])):
            return "", True
        if not _FAMILIES.fullmatch(" ".join(words[look + 1 :])):
            return "", True  # As above.
        value = words[look]
    if size := _SIZE.fullmatch(value):
        number, unit = float(size[1]), size[2]
        valid = re.fullmatch(rf"{_OWN_UNIT}|{_RELATIVE_UNIT}|lh", unit) or (
            not unit and (number == 0 or (unitless and name == "font-size"))
        )
        if number < 0 or not valid:
            return "", False
        if number == 0:
            return "zero", False
        if (
            number * (0.16 if unit == "%" else _PIXELS[unit]) >= 1000
        ):  # Too large to be on the page.
            return "own", True
        # Too small to read: less than a pixel, or a tenth of the size around it. Many
        # filings set 1pt around a spacer or around text with a size of its own.
        if re.fullmatch(_RELATIVE_UNIT, unit):
            return "relative", number < (10 if unit == "%" else 0.1)
        if unit in ("lh", "rlh") or unit[:2] == "cq":  # As above.
            return "own", True
        return "own", number < (0.1 if unit[:1] == "r" else _TINY_SIZE.get(unit, 1))
    if _OWN_SIZES.fullmatch(value) or (value == "initial" and name == "font-size"):
        return "own", False
    if value in ("smaller", "larger") or (value in _INHERITS and name == "font-size"):
        return "relative", False
    return "", False


def _font_factor(value: str, *, own: bool) -> float:
    """How large a font size is, at least: next to that around it, or else to the usual one."""
    if own:
        size = re.search(rf"(?<![a-z0-9.])({_NUMBER})({_OWN_UNIT}|$)(?![a-z])", value)
        return min(float(size[1]) * _PIXELS[size[2]] / 16, 1) if size and "(" not in value else 1
    if "(" in value and re.search("[*/]", value):
        return 0  # It is not worked out here.
    found = re.findall(rf"({_NUMBER})({_RELATIVE_UNIT})(?![a-z])", _LINE_HEIGHT.sub("", value))
    sizes = [float(n) * {"em": 1, "%": 0.01}.get(unit, 0.5) for n, unit in found]
    return min(sizes, default=0.8 if value == "smaller" else 1)


def _in_pixels(length: re.Match[str]) -> str:
    return f"{min(float(length[1]) * _PIXELS[length[2]], 99999):.0f}px"


def _in_two_units(value: str) -> tuple[str, str]:
    """A CSS value as it is, and with its lengths in pixels."""
    return value, _LENGTH.sub(_in_pixels, value)


def _is_tiny(size: str, *, pixels: bool = False) -> bool:
    """Whether a box of this size, or one that cannot be told here, may be too small for text.

    A bare number stands for pixels, or else for lines of text.
    """
    known = _SIZE.fullmatch(size)
    if "(" in size or known is None:
        return "(" in size
    if known[2] == "fr":
        return False  # See below.
    unit = _PIXELS.get(known[2], 0) if known[2] or pixels else 16
    return float(known[1]) * unit < 3


def _low_sizes(name: str, value: str) -> list[tuple[str, str]]:
    """The heights that a declaration sets, by what they are of."""
    if name in _BOX and (box := _LOW.fullmatch(name)):
        return [(box[1] or "", value)]
    if name == "font" and value not in _INHERITS:  # It sets the usual height, or its own.
        found = _LINE_HEIGHT.search(value)
        return [("line-height", found[0].strip(" /") if found else "normal")]
    if name in ("font", "line-height"):
        return [("line-height", value)]
    return []


def _space(value: str) -> float | None:
    """The widest of these margins in pixels, or None if one is negative or not known."""
    sides = [_SPACE.fullmatch(side) for side in value.split(" ")]
    widths = [float(side[1] or 0) * _PIXELS[side[2] or ""] if side else -1 for side in sides]
    return max(widths) if min(widths) >= 0 else None


def _line_width(value: str, around: float, letter: float, *, unknown: float = 0) -> float:
    """Estimate a width, distinguishing unresolvable lengths from an explicit zero."""
    if value in ("auto", "none", "max-content", "fit-content", "stretch", *_INHERITS, "initial"):
        return around
    size = _SIZE.fullmatch(value)
    if size is None:
        return unknown
    if size[2] == "%":
        return min(around * float(size[1]) / 100, 1e6)
    if size[2] in ("em", "ch"):
        return min(float(size[1]) * (16 if size[2] == "em" else _LETTER) * letter, 1e6)
    told = size[2] in ("", "px", "pt", "pc", "in", "cm", "mm", "q")
    return min(float(size[1]) * _PIXELS[size[2]], 1e6) if told else unknown


# These make a box as wide as what it holds.
_SHRUNK = ("min-content", "max-content", "fit-content")
_TOLD_LENGTH = rf"{_NUMBER}(?:px|pt|pc|in|cm|mm|q|r?em|ex|ch|v[wh]|%)"
_WIDE_SUM = re.compile(
    rf"calc\({_TOLD_LENGTH}(?: [-+] {_TOLD_LENGTH})*\)"
)  # A browser surely takes it.
_NO_GAP = ("normal", "initial", "unset", "revert", "revert-layer")
# In text that runs from left to right. A block of another kind gives no new passages.
_SIDE_OF = {"left": "left", "inline-start": "left", "right": "right", "inline-end": "right"}
# With "auto", the picture itself tells.
_RATIO = re.compile(rf"(?!-)({_NUMBER})(?: ?/ ?(?!-)({_NUMBER}))?")


# What a size is told in, other than in pixels.
_SHARE, _LETTERS, _PAGE_LETTERS, _INHERITED = range(1, 5)
_UNITS_OF = {"%": _SHARE} | {
    f"{root}{unit}": _PAGE_LETTERS if root else _LETTERS
    for root in ("", "r")
    for unit in ("em", "ex", "ch", "ic", "cap", "lh")
}


def _unit_of(value: str) -> int:
    size = _SIZE.fullmatch(value)
    return _UNITS_OF.get(size[2], 0) if size else _INHERITED if value == "inherit" else 0


def _column_sizes(name: str, value: str) -> dict[str, str]:
    """The shorthand resets whichever of the count and width it omits."""
    sizes: dict[str, str] = {}
    parts = value.split(" ")
    if len(parts) > (2 if name == "columns" else 1):
        return {}
    for part in parts:
        if part in ("auto", "initial", "unset", "revert", "revert-layer"):
            continue
        if re.fullmatch(r"[+]?0*[1-9][0-9]*", part):
            key = "column-count"
        elif (size := _SIZE.fullmatch(part)) and size[2] in _PIXELS and size[2] != "%":
            if not size[2] and float(size[1]):
                return {}  # Only zero is a width without a unit.
            key = "column-width"
        else:
            return {}
        if key in sizes or name not in ("columns", key) or part.startswith("-"):
            return {}
        sizes[key] = part
    for key in ("column-count", "column-width") if name == "columns" else (name,):
        sizes.setdefault(key, "")
    return sizes


def _gap(value: str, gaps: list[str], most: int, at: int) -> float | None:
    """How wide one of the gaps between rows or columns is, or None if a browser ignores them."""
    if value == "inherit":
        return 0
    if "(" in value:
        return 1e6  # It cannot be told here.
    sizes = [None if gap in _NO_GAP else _SIZE.fullmatch(gap) for gap in gaps]
    if len(gaps) > most:
        return None
    for gap, size in zip(gaps, sizes, strict=True):
        if gap not in _NO_GAP and (size is None or gap[0] == "-"):
            return None
        if size and (not size[2] and float(size[1]) or size[2] not in _PIXELS):
            return None
    return _offset(gaps[at], False)


def _start_widths(
    style: _Style, around: float, letter: float, usual: float, content: float, unknown: float
) -> list[float]:
    """How wide an item of a flex row may be before it grows or shrinks."""
    return [
        _within(
            style,
            (
                usual
                if basis in ("auto", "initial", "unset", "revert", "revert-layer")
                else (
                    content
                    if basis.endswith("content")
                    else _line_width(basis, around, letter, unknown=unknown)
                )
            ),
            *(around, letter),
        )
        for basis in style.bases[:_MAX_BASES]
    ]


def _told_width(attrs: Mapping[str, str | None], name: str = "width") -> str:
    """The width, or another size, that an attribute asks for."""
    given = re.match(r"\s*([0-9]+(?:\.[0-9]+)?)(%?)", attrs.get(name) or "")
    return given[1] + (given[2] or "px") if given else ""


def _pixels_of(attrs: Mapping[str, str | None], name: str) -> float:
    """The same for one that is always in pixels."""
    return min(float(_told_width(attrs, name).rstrip("%px") or 0), 1e6)


def _asked_for(tag: str, attrs: Mapping[str, str | None], padding: float) -> str:
    """The CSS for what the attributes of an element ask for. Its own style goes first."""
    if tag in _CELLS:
        css = "white-space:nowrap;" if "nowrap" in attrs else ""
        return css + (f"padding:{padding}px;" if padding else "")
    if tag in _SIDE_SPACE:
        return _SIDE_SPACE[tag]
    if tag == "font":
        size = re.match(r"[ \t\n\f\r]*([-+]?)([0-9]+)", attrs.get("size") or "")
        if size is None:
            return ""
        number = min(int(size[2][:9]), 9) * (-1 if size[1] == "-" else 1) + 3 * bool(size[1])
        return f"font-size:{_FONT_SIZES[min(max(number, 1), 7) - 1]}px;"
    side = (attrs.get("align") or "").lower()
    floats = f"float:{side};" if side in ("left", "right") else ""
    stands = f"vertical-align:{_STANDS[side]};" if side in _STANDS else floats
    if tag == "table":
        border = _pixels_of(attrs, "border")
        css = f"border:{border}px solid transparent;" if border > 1 else ""
        if floats and (wide := _told_width(attrs)):
            floats += f"width:{wide};"
        return css + floats
    if "hidden" in attrs:
        return ""
    css, wide, high = "", _told_width(attrs), _told_width(attrs, "height")
    if tag in ("img", "embed", "object", "input"):
        if tag == "input" and (attrs.get("type") or "").lower() != "image":
            return ""
        css = stands
        apart = _told_width(attrs, "vspace") or "0", _told_width(attrs, "hspace") or "0"
        if apart != ("0", "0"):
            css += f"margin:{apart[0]} {apart[1]};"
        if border := _pixels_of(attrs, "border"):
            css += f"border:{border}px solid transparent;"
    if tag == "marquee":
        return f"height:{high};" if high else ""
    unknown = "calc(1px)"
    if tag == "object":
        high = high or (unknown if "data" in attrs else "")
        return css + (
            f"display:inline-block;width:{wide or '300px'};height:{high};" if high else ""
        )
    if tag == "audio" and "controls" not in attrs:
        return ""
    own = (attrs.get("style") or "").lower()
    if tag == "textarea":
        rows, columns = (int(_pixels_of(attrs, name)) or usual for name, usual in _FIELD.items())
        # A line is 15 pixels high, unless a style tells.
        high = unknown if re.search(r"font|line|\\", own) else f"{15 * rows + 6}px"
        return f"display:inline-block;width:{8 * columns + 22}px;height:{high};"
    if tag in _USUAL_SIZES:
        usual_wide, usual_high = _USUAL_SIZES[tag]
        if tag not in ("canvas", "iframe", "video"):
            wide = high = ""  # These have no such attributes.
        # The width of a canvas may tell its height.
        high = unknown if tag == "canvas" and "width" in own else high or usual_high
        css = f"display:inline-block;width:{wide or usual_wide};height:{high};"
        css += stands if tag == "iframe" else ""
    return css


def _columns_of(attrs: Mapping[str, str | None], name: str) -> int:
    """How many columns a cell or a column stands for, as far as they are looked at."""
    told = re.match(r"[ \t\n\f\r]*\+?([0-9]+)", attrs.get(name) or "")
    return min(int(told[1][:9]) or 1, _MAX_COLUMNS) if told else 1


def _rows_of(attrs: Iterable[tuple[str, str | None]]) -> float:
    """How many rows a cell spans."""
    told = re.match(r"[ \t\n\f\r]*\+?([0-9]+)", dict(attrs).get("rowspan") or "1")
    rows = int(told[1][:9]) if told else 1
    return rows or math.inf  # Or else it goes on to the end of its group.


# The space that a browser leaves beside what they hold, if nothing else tells.
_SIDE_SPACE = {
    **dict.fromkeys(("blockquote", "figure"), "margin-left:40px;margin-right:40px;"),
    **dict.fromkeys(("dir", "menu", "ol", "ul"), "padding-left:40px;"),
    "dd": "margin-left:40px;",
    "fieldset": "margin:0 2px;border:2px solid transparent;padding:.35em .75em .625em;",
}
# What starts another row of a table, and what puts anything else in it into a cell.
_NEW_ROWS = (
    *("table-row", "table-row-group", "table-header-group", "table-footer-group"),
    "table-caption",
)
_HOLD_ROWS = ("table", "inline-table", *_NEW_ROWS[:4])
_TABLE_DISPLAYS = {
    **{"tr": "table-row", "tbody": "table-row-group"},
    **{"thead": "table-header-group", "tfoot": "table-footer-group"},
    **dict.fromkeys(_CELLS, "table-cell"),
}
# Where a picture stands in its line, by its attribute.
_STANDS = {
    **{"top": "top", "texttop": "text-top", "absbottom": "bottom"},
    **dict.fromkeys(("middle", "center", "absmiddle", "abscenter"), "middle"),
}
_FONT_SIZES = (10, 13, 16, 18, 24, 32, 48)
_FIELD = {"rows": 2, "cols": 20}


# How wide and high a browser makes them, if nothing else tells.
_USUAL_SIZES = {
    "audio": ("300px", "54px"),
    "canvas": ("300px", "150px"),
    "iframe": ("304px", "154px"),
    "meter": ("80px", "16px"),
    "progress": ("160px", "16px"),
    "video": ("300px", "calc(1px)"),
}
_TAKE_ROOM = frozenset(("object", "textarea", *_USUAL_SIZES))


def _bounded_width(style: _Style, around: float, letter: float, default: float) -> float:
    """Apply CSS widths to a box or image, with the minimum taking precedence."""
    told = style.widths.get("")
    width = default if told is None else _line_width(told, around, letter)
    return _within(style, width, around, letter)


def _within(style: _Style, width: float, around: float, letter: float) -> float:
    """Apply the least and the most width."""
    widths = style.widths
    if "max-" in widths:
        # One that is not known may be narrow.
        width = min(width, _line_width(widths["max-"], around, letter, unknown=200))
    if "min-" in widths and widths["min-"] not in (
        "auto",
        "initial",
        "unset",
        "revert",
        "revert-layer",
    ):
        width = max(width, _line_width(widths["min-"], around, letter, unknown=around))
    return width


def _high(value: str) -> tuple[float, bool] | None:
    """How high a box is, in pixels or as a share of that around it, or None if it grows."""
    size = _SIZE.fullmatch(value)
    if size:
        share = size[2] == "%"
        return (float(size[1]) / 100 if share else _offset(value, True)), share
    if "(" in value:
        return 20, False  # It may be as low as a line.
    return None if value == "none" or _HELD_HEIGHT.fullmatch(value) else (1, True)


_MINMAX = re.compile(r"\bminmax\( *([^(), ]+) *, *([^(), ]+) *\)")


def _row_limits(rows: str) -> str:
    """A minimum is not a clipping edge. Use only a simple minmax track's upper bound."""
    rows = re.sub(
        rf"\bminmax\( *(?:{_NUMBER}(?:[a-z]+|%)?|auto|min-content|max-content) *, *"
        rf"({_NUMBER}(?:[a-z]+|%)?|auto|min-content|max-content) *\)",
        r"\1",
        rows,
    )
    return re.sub(r"\brepeat\( *[1-9][0-9]* *, *([^(),]+)\)", r"\1", rows)


def _expand_tracks(rows: str) -> str:
    """Unroll only bounded, fixed-count repeats before measuring the tracks."""
    return re.sub(
        r"\brepeat\( *([1-9][0-9]?) *, *((?:[^()]|\([^()]*\))+)\)",
        lambda times: (
            " ".join([times[2].strip()] * int(times[1]))
            if int(times[1]) * len(times[2].split()) <= 1000
            else times[0]
        ),
        rows,
    )


def _unsure_rows(rows: str) -> bool:
    """Whether these rows may be higher together than their upper bounds tell."""
    rows = _expand_tracks(rows)
    for low, high in _MINMAX.findall(rows):
        least, most = _SIZE.fullmatch(low), _SIZE.fullmatch(high)
        if (
            least
            and float(least[1])
            and not (most and most[2] == least[2] and float(most[1]) >= float(least[1]))
        ):
            return True
    return "(" in _MINMAX.sub("", rows)


def _row_list(rows: str) -> list[float | None] | None:
    """How high each of these rows is, or None if it grows; or no list if that is not sure."""
    sizes = _row_limits(_expand_tracks(rows)).split()
    if sizes == ["none"]:
        return []
    for row in sizes:
        size = _SIZE.fullmatch(row)
        told = size and row[0] != "-" and (size[2] in _PIXELS or size[2] == "fr")
        if size and not size[2] and float(size[1]):
            told = False
        if not told and row not in ("auto", "min-content", "max-content"):
            return None
    if not sizes:
        return None
    # A share of the height of the grid is less than nothing.
    return [
        (-float(row[:-1]) / 100 if row[-1] == "%" else _offset(row, False)) or None for row in sizes
    ]


def _lowest_row(tracks: Mapping[str, Sequence[str]]) -> float | None:
    """The least of the heights that the rows of a grid may have, but for those that grow."""
    rows = _row_limits(" ".join((*tracks.get("template-rows", ()), *tracks.get("auto-rows", ()))))
    sizes = [size[0] for size in re.finditer(rf"{_NUMBER}(?:[a-z]+|%)", rows)]
    # One that is a share of an unknown height may be as low as a line.
    heights = [20 if size[-1] == "%" else _offset(size, False) for size in sizes]
    if _UNTOLD.search(rows):
        heights.append(20)  # It may be as low as a line.
    return min((height for height in heights if height > 0), default=None)


def _font_list(value: str, customs: dict[str, bool], may_set: Callable[[str], bool]) -> str:
    """Even a missing last family invalidates the list without a fallback."""
    pieces: list[str] = []
    start = 0
    for match in _VARIABLE.finditer(value):
        pieces.append(value[start : match.start()])
        start = match.end()
        ref = _ONE_VARIABLE.fullmatch(match[0])
        if ref and ref[1] in customs:
            pieces.append("serif" if customs[ref[1]] else "wingdings")
        elif ref and not may_set(ref[1]):
            if ref[2] is None:
                return "inherit"
            pieces.append(ref[2].strip())
        else:  # Something else sets it, perhaps to a font of signs.
            pieces.append("wingdings")
    pieces.append(value[start:])
    return "".join(pieces)


def _shows_signs(text: str) -> bool:
    """Whether a symbol font may show any of it as signs.

    Such a font has no letters after those of Latin-1 but its own, operators that are named
    by a letter, and Greek ones that look so.
    """
    return any(
        (c <= "\xff" and not c.isspace())
        or "\u2100" <= c <= "\u214f"
        or unicodedata.category(c) == "Co"
        for c in text
    )


def _font_scale(value: str, *, own: bool) -> float:
    """How large a font size may be: next to that around it, or else to the usual one."""
    named = "medium small x-small xx-small smaller".split()
    if value in _FONT_NAMES or value in (*_INHERITS, *named):
        return 1
    units = set(_FONT_UNIT.findall(_LINE_HEIGHT.sub("", value)))
    if not units or not units <= _FONT_UNITS:
        return 100  # It is not worked out here.
    sizes = re.findall(rf"(?<![a-z0-9.])({_NUMBER})([a-z]+|%)", _LINE_HEIGHT.sub("", value))
    shares = {"em": 1.0, "%": 0.01}
    known = (float(n) * (_PIXELS[unit] / 16 if own else shares.get(unit, 100)) for n, unit in sizes)
    return max(known, default=100)


def _is_low(size: str, *, line: bool) -> bool:
    """Whether a box or a line of this height, or one that is unknown, is less than half a line."""
    known = _SIZE.fullmatch(size)
    if known is None or "(" in size:
        return "(" in size
    if known[2] == "%":  # The height around a box is not looked up.
        return line and float(known[1]) < 50
    return float(known[1]) * (_PIXELS.get(known[2], 16) if known[2] or not line else 16) < 8


def _font_parts(font: str) -> tuple[str, str]:
    """The size and families in a valid font shorthand."""
    words = _LINE_HEIGHT.sub("", font, count=1).split(" ")
    look = 0
    while look < len(words) and _FONT_LOOK.fullmatch(words[look]):
        look += 1
    return (words[look] if look < len(words) else ""), " ".join(words[look + 1 :])


def _line_font(value: str, parent: float, root: float) -> float:
    """Estimate pixels for the line, not the upper bound used for wrapping."""
    if not value or value in _INHERITS:
        return parent
    if size := _SIZE.fullmatch(value):
        scale = {"": 1, "rem": root, "em": parent, "%": parent / 100}
        unit = scale.get(size[2], _ABSOLUTE_UNITS.get(size[2]))
        # It may be infinite.
        return min(min(float(size[1]), 1e6) * unit, 1e6) if unit is not None else parent
    # Estimate unknown sizes from the parent, not the upper bound on letter width.
    return {
        "xx-small": 9,
        "x-small": 10,
        "small": 13,
        "medium": 16,
        "initial": 16,
        "large": 18,
        "x-large": 24,
        "xx-large": 32,
        "xxx-large": 48,
        "smaller": parent / 1.2,
        "larger": parent * 1.2,
    }.get(value, parent)


def _holds_script(script: str) -> bool:
    """Whether a script has another in an open comment, whose end tag does not end both."""
    commented = False
    for mark in _SCRIPT_MARK.findall(script):
        if commented and mark in ("<s", "<S"):
            return True
        commented = mark == "<!--" or (commented and mark != "-->")
    return False


def _starves(tracks: str) -> bool:
    """Whether a track of a grid may get too small a share of the space that others leave."""
    for sizes in (axis.split() for axis in tracks.split("/")):
        shares = [float(size[:-2]) for size in sizes if re.fullmatch(rf"{_NUMBER}fr", size)]
        # Together they take all of it only if they add up to one or more.
        if shares and (len(shares) < len(sizes) or min(shares) < 0.05 * max(sum(shares), 1)):
            return True
    return False


def _squeezes(tracks: str, *, pixels: bool) -> bool:
    """Whether a track of a grid may be too small for text."""
    return _starves(tracks) or any(
        _is_tiny(size, pixels=pixels) for size in re.split("[ /]+", tracks)
    )


def _adds_small_tracks(
    tracks: Mapping[str, Sequence[str]], *, pixels: bool
) -> tuple[bool, tuple[float, float]]:
    """Whether a grid adds a track that may be too small.

    Otherwise, it does so for a cell that needs more rows or columns than these. A grid fills
    the tracks of its template first, and then adds some in one direction only. Without a
    template it adds them all.
    """
    flow = " / ".join(tracks.get("auto-flow", ["row"]))
    itself, enough = False, [math.inf, math.inf]
    for index, (way, across) in enumerate((("rows", "column"), ("columns", "row"))):
        if added := tracks.get(f"auto-{way}"):
            template = tracks.get(f"template-{way}", ["none"])
            fixed = [] if template in (["none"], ["initial"]) else template
            combined = " ".join([*fixed, *added])
            if not _squeezes(_row_limits(combined) if way == "rows" else combined, pixels=pixels):
                continue
            # Only then is it sure which tracks there are.
            sure = (
                "template-areas" not in tracks
                and len(fixed) == 1
                and _PLAIN_TRACKS.fullmatch(fixed[0])
            )
            if sure and re.fullmatch(rf"(?:dense )?{across}(?: dense)?", flow):
                enough[index] = len(fixed[0].split())
            else:
                itself = True
    return itself, (enough[0], enough[1])


def _escaped(found: re.Match[str]) -> str:
    return chr(min(int(found[1], 16), 0x10FFFF)) if found[1] else found[2]


def _unescaped(css: str, plain: str = "[A-Za-z]") -> str | None:
    """The CSS without its escapes, or None if one may not stand for a plain letter.

    After a digit it starts a unit, as "e" would not.
    """
    for found in _ESCAPE.finditer(css):
        if (
            not re.fullmatch(plain, _escaped(found))
            or css[max(found.start() - 1, 0) : found.start()].isdigit()
        ):
            return None
    css = _ESCAPE.sub(_escaped, css).lower()
    return None if "\\" in css else css


def _flex(value: str) -> tuple[float, str]:
    """How much a flex shorthand surely lets a box grow, and the size that it starts from."""
    words = [(word, _SIZE.fullmatch(word)) for word in value.split(" ")]
    numbers = [float(size[1]) for _, size in words if size and not size[2]]
    sizes = [word for word, size in words if "(" in word or (size and size[2])]
    kinds = "".join(
        ("b" if size[2] else "n") if size else "b" if word in ("auto", "content") else "?"
        for word, size in words
    )
    valid = re.fullmatch("nn?b?|bn?n?|nnn", kinds) and "-" not in value
    basis = sizes[0] if sizes else "0px" if valid and "b" not in kinds else "auto"
    if not valid or (kinds == "nnn" and numbers[2]):
        return 0, basis
    return numbers[0] if numbers else 1, basis


_MAX_BASES = 16  # No filer gives one element more. Each box that it goes on in looks at them.


def _that_count(bases: Sequence[tuple[str, bool, bool]]) -> tuple[str, ...]:
    """The sizes that a flex item may start from, by the declarations that may count."""
    counting = []
    any_important = any(mark for _, mark, _ in bases)
    # An important one that surely counts leaves out all that are not.
    settled = any(mark and surely for _, mark, surely in bases)
    for value, mark, surely in reversed(bases):
        # Those that a browser may ignore leave it to the ones before them.
        if mark or not settled:
            if value[0] != "-":
                counting.append(value)
            if surely and (mark or not any_important):
                break
    return tuple(dict.fromkeys(counting))


def _least_basis(bases: Sequence[str]) -> float:
    """The least size that a box in a column may start from."""
    sizes = (20 if "(" in basis else _offset(basis, True) or math.inf for basis in bases)
    return min(sizes, default=math.inf)


def _offset(value: str, unitless: bool) -> float:
    """About how many pixels it is, on a page that is a thousand wide."""
    size = _SIZE.fullmatch(value)
    if size is None or not (size[2] or unitless):
        return 0
    number = min(max(float(size[1]), -1e6), 1e6)  # It may be infinite.
    return number * (10 if size[2] == "%" else _PIXELS.get(size[2], 0))


def _thickest(name: str, value: str) -> float:
    """About how thick a border or an outline is."""
    value = _COLOR_FUNCTION.sub(" ", value)
    told = _VARIABLE.sub(" ", value)
    if "(" in told and _UNTOLD.search(value):
        return 1e6  # The brackets are too deep to tell what the variable sets.
    # These hold one width only, so that a variable next to one is something else.
    if re.fullmatch("outline|border(?:-(?:[a-z]+|(?:block|inline)-[a-z]+))?", name) and (
        not name.endswith(("width", "image")) and any(map(_SIZE.fullmatch, told.split()))
    ):
        value = told
    return _farthest(value, False)


def _aside(name: str, value: str, unitless: bool) -> dict[str, float | None]:
    """About how many pixels a declaration moves an element over what is beside it.

    It holds each side that the declaration sets, None for one that it sets to auto, and
    nothing if a browser ignores it.
    """
    margin = "margin" in name
    sides = _WORD.findall(value) or [value]
    most = 4 if name in ("margin", "inset") else 2 if name.endswith("inline") else 1
    for part in sides:
        size = _SIZE.fullmatch(part)
        if len(sides) > most or not (
            "(" in part
            or part == "auto"
            or (len(sides) == 1 and part in ("initial", *_INHERITS))
            or (size and (size[2] in _PIXELS and (size[2] or unitless or not float(size[1]))))
        ):
            return {}
    if most == 4:
        right = sides[1] if len(sides) > 1 else sides[0]
        parts = {"left": sides[3] if len(sides) > 3 else right, "right": right}
    elif most == 2:
        parts = {"left": sides[0], "right": sides[-1]}
    else:
        parts = {"left" if name.endswith(("left", "start")) else "right": value}
    moves: dict[str, float | None] = {}
    for side, part in parts.items():
        if not margin and part in ("auto", "initial", "unset", "revert", "revert-layer"):
            moves[side] = None
            continue
        move = _offset(part, unitless)
        move = max(-move, 0) if margin else abs(move)
        told = "(" not in part or (margin and "-" not in part and not _UNTOLD.search(part))
        if not told or part == "inherit":
            move = 1e6
        moves[f"margin-{side}" if margin else side] = move
    return moves


@dataclass
class _Move:
    """How far declarations move an element over what is beside it, by the one that counts."""

    far: float | None = None  # None is for auto.
    important: bool = False
    least: float = 0.0  # What an important one asks for that a browser may ignore.

    def take(self, far: float | None, important: bool, sure: bool) -> None:
        if self.important and not important:
            return  # Another one counts, whatever this one is.
        if not sure:
            # It may count or not, so that it neither ends an earlier move nor keeps one out.
            self.far = max(far or 0, self.far or 0)
            self.least = max(self.least, far or 0) if important else self.least
        else:
            self.far, self.important = far, important
            self.least = 0 if important else self.least

    def total(self) -> float | None:
        return self.far if self.far is None and not self.least else max(self.far or 0, self.least)


def _clip_edges(
    edges: defaultdict[str, _Move], name: str, value: str, important: bool, unitless: bool
) -> None:
    """Track the padding and the painted border widths of a box that may clip."""
    kind, *rest = name.split("-")
    logical = next((side for side in _EDGE_SIDES if name.startswith(f"{kind}-{side}")), "")
    sides = _EDGE_SIDES.get(logical, _SIDES)
    if logical:
        rest = rest[logical.count("-") + 1 :]
    elif rest and rest[0] in _SIDES:
        sides = (rest.pop(0),)
    spaces = kind in ("padding", "margin") and not rest
    if value in ("initial", "unset", "revert", "revert-layer"):
        value = "0" if spaces else "medium" if rest == ["width"] else "none"
    of_width = kind == "border" and rest == ["width"]
    if (spaces or of_width) and ("(" in value or value == "inherit"):
        for side in sides:  # It may move the text to the edge, or leave no room behind it.
            far = 0 if kind == "padding" and side in ("bottom", "right") else 1e6
            edges[f"{'width' if of_width else kind}-{side}"].take(far, important, True)
            edges[f"{kind}-{side}-unit"].take(0, important, True)
        return
    parts = _COLOR_FUNCTION.sub("currentcolor", value).split()
    if kind == "margin":
        parts = ["0" if part == "auto" or part[0] == "-" else part for part in parts]
    styles = {"solid", "dotted", "dashed", "double", "groove", "ridge", "inset", "outset"}
    widths = {"thin": 1.0, "medium": 3.0, "thick": 5.0}

    def length(part: str) -> bool:
        size = _SIZE.fullmatch(part)
        if not size or float(size[1]) < 0:
            return False
        if not size[2]:
            return unitless or not float(size[1])
        return size[2] in _PIXELS and (spaces or size[2] != "%")

    sure = True
    if kind == "border" and not rest:
        # An invalid shorthand cannot clear an earlier valid border.
        sizes = [p for p in parts if p in widths or length(p)]
        lines = [p for p in parts if p in styles or p in ("none", "hidden")]
        colors = [p for p in parts if p not in sizes and p not in lines]
        if max(map(len, (sizes, lines, colors))) > 1 or not all(map(_COLOR_WORD.fullmatch, colors)):
            return
        # Not every word is a color.
        sure = all(
            color in ("transparent", "currentcolor")
            or (_PLAIN_PAPER.fullmatch(color) and color not in ("none", "initial"))
            for color in colors
        )
        width = sizes[0] if sizes else "medium"
        for side in sides:
            painted = float(not styles.isdisjoint(parts))
            edges["style-" + side].take(painted, important, sure)
        parts, rest = [width], ["width"]
    if kind == "border" and rest in (["width"], ["style"]):
        kind = rest[0]
    elif not spaces:
        return
    if not 1 <= len(parts) <= len(sides):
        return
    if kind == "style":
        if not set(parts) <= styles | {"none", "hidden"}:
            return
    elif not all(length(p) or (kind == "width" and p in widths) for p in parts):
        return
    # One to four values in top/right/bottom/left order.
    for i, side in enumerate(sides):
        part = parts[i if i < len(parts) else i % 2 if len(parts) > 1 else 0]
        if kind == "style":
            amount = float(part in styles)
        elif kind == "width" and part in widths:
            amount = widths[part]
        else:
            amount = _offset(part, unitless)
        edges[kind + "-" + side].take(amount, important, sure)
        edges[f"{kind}-{side}-unit"].take(_unit_of(part), important, sure)


def _alignments(name: str, value: str) -> dict[str, tuple[bool, bool, bool]]:
    """What a declaration aligns, whether to the end, whether a browser surely takes it, and
    whether it surely stretches nothing.

    It holds nothing if a browser surely ignores it.
    """
    kind, _, what = name.removeprefix("-webkit-").partition("-")
    kinds = ("align", "justify") if kind == "place" else (kind,)
    # A shorthand holds one value for both, or one for each. A value may be two words.
    words = value.split(" ")
    splits = [(value, value)]
    if len(kinds) > 1 and len(words) < 7:
        splits += [(" ".join(words[:n]), " ".join(words[n:])) for n in range(1, len(words))]
    if name == "place-content":  # One baseline is for the first of them.
        splits.append((value, "start"))
    for parts in splits:
        if _COPIES.fullmatch(value) or all(
            _ALIGNED[f"{one}-{what}"].fullmatch(part)
            for one, part in zip(kinds, parts[: len(kinds)], strict=True)
        ):
            sure = True
            break
    else:
        if _ALIGNMENT_WORDS.fullmatch(value):
            return {}
        parts, sure = (value, value), False
    return {
        f"{one}-{what}": (
            _PUSHES.search(part) is not None,
            sure,
            _STAYS.fullmatch(part) is not None,
        )
        for one, part in zip(kinds, parts, strict=False)
    }


def _shifted(place: str, positions: set[str], first: _Move, last: _Move) -> float:
    """How far offsets from two sides move an element with this position."""
    near, far = first.total(), last.total()
    if place == "relative":  # Then the first one goes first.
        return near if near is not None else far or 0
    # A position from a variable does not count, unless another may.
    if place.endswith(("inherit", "sticky")) or (
        place == "?" and not positions.isdisjoint(("relative", "sticky", "-webkit-sticky"))
    ):
        return max(near or 0, far or 0)
    return 0


def _spills(name: str, value: str) -> bool:
    """Whether a border image may reach out of its box by a line or more."""
    if _UNTOLD.search(value):
        return True
    value = re.sub(rf"[-a-z]*(?:url|gradient|image|set|fade){_HELD}", " ", value)
    if "(" in value:
        return True
    parts = value.split("/")
    outset = value if name.endswith("outset") else parts[2] if len(parts) > 2 else ""
    # A bare number is a multiple of the width of the border.
    sizes = filter(None, map(_SIZE.fullmatch, outset.split()))
    bare = any(not size[2] and float(size[1]) for size in sizes)
    return bare or _farthest(outset, False) >= 20


_LINE = re.compile("[+]?0*[1-9][0-9]{0,2}")  # Of a grid. A browser may limit larger ones.
_ANY_LINE = re.compile("[-+]?0*[1-9][0-9]{0,2}")
_SPAN = re.compile("span ([1-9][0-9]{0,2})|([1-9][0-9]{0,2}) span")
_FREE_LINE = re.compile("|auto|initial|unset|span .*|.* span")


def _lines(places: Mapping[str, set[str]]) -> dict[str, str] | None:
    """The lines of a grid between which it puts itself, or None if that takes more to tell."""
    lines: dict[str, str] = {}
    for name, values in places.items():
        parts = re.split(" ?/ ?", " / ".join(values))
        if name == "grid-area":
            names = ["grid-row-start", "grid-column-start", "grid-row-end", "grid-column-end"]
            if len(parts) == 1 and not (_LINE.match(parts[0]) or _FREE_LINE.fullmatch(parts[0])):
                return None  # One name stands for all four lines.
        else:
            names = (
                [name] if name.endswith(("-start", "-end")) else [f"{name}-start", f"{name}-end"]
            )
        if len(values) > 1 or "(" in "".join(values) or not lines.keys().isdisjoint(names):
            return None
        lines.update(zip(names, parts, strict=False))
    return lines


def _cell(lines: Mapping[str, str] | None) -> str:
    """The cell of a grid between these lines, or "?" if that takes more to tell.

    Without a row and a column of its own it gets a free place, and this is empty.
    """
    if lines is None:
        return "?"
    cell = []
    for way in ("grid-row", "grid-column"):
        start, end = lines.get(f"{way}-start", ""), lines.get(f"{way}-end", "")
        if _FREE_LINE.fullmatch(start) and _FREE_LINE.fullmatch(end):
            return ""
        simple = _LINE.fullmatch(start) and end in ("", "auto")
        cell.append(str(int(start)) if simple else "?")
    return "?" if "?" in cell else "/".join(cell)


def _reach(start: str, end: str) -> float:
    """How many tracks a grid needs so that it adds none for what stands between these lines."""
    end = "" if end == start else end
    first, last = (int(line) if _ANY_LINE.fullmatch(line) else 0 for line in (start, end))
    spans = [_SPAN.fullmatch(line) for line in (start, end)]
    for line, number, span in zip((start, end), (first, last), spans, strict=True):
        if not (number or span or line in ("", "auto", "initial", "unset")):
            return math.inf
    across = next((int(span[1] or span[2]) for span in spans if span), 1)
    if first and last:
        across = 1
    needs: list[float] = [across]
    if first:  # A negative number counts from the last line.
        needs.append(first + across - 1 if first > 0 else -first - 1)
        needs.append(math.inf if 0 < -first <= across else 0)
    if last:
        needs.append(last - 1 if last > 0 else -last + across - 1)
        needs.append(math.inf if 0 < last <= across else 0)
    return max(needs)


def _pulls(name: str, value: str, unitless: bool) -> bool:
    """Whether a margin may move what follows up by a line or more."""
    if _UNTOLD.search(value):
        return True
    sides = _WORD.findall(value) or [value]
    if "".join(sides).replace(" ", "") != value.replace(" ", ""):
        return True  # The brackets are too deep to tell the sides apart.
    below = sides[2 if name == "margin" and len(sides) > 2 else 0 if name == "margin" else -1]
    if total := re.fullmatch(r"calc\( ?([-+.0-9a-z% ]+)\)", below):
        terms = re.split(r" ([-+]) ", f" + {total[1].strip()}")[1:]
        sizes = [_SIZE.fullmatch(term) for term in terms[1::2]]
        if all(sizes):
            moved = 0.0
            for sign, size in zip(terms[::2], filter(None, sizes), strict=True):
                length = float(size[1]) * (-1 if sign == "-" else 1)
                # How large a relative length is cannot be told, so that it makes up for nothing.
                if length < 0 and size[2] not in _ABSOLUTE_UNITS:
                    return True
                moved += length * _ABSOLUTE_UNITS.get(size[2], 0)
            return not moved > -20  # Which it is not either if it is not a number.
    if "(" in below:  # Without a minus sign, none of these is negative.
        functions = set(re.findall(r"([-a-z0-9]*)\(", below))
        return "-" in below or not functions <= {"calc", "clamp", "max", "min"}
    return _offset(below, unitless) <= -20


def _farthest(value: str, unitless: bool) -> float:
    """About how many pixels the longest length in it is, or many if it cannot be told."""
    value = _COLOR_FUNCTION.sub(" ", value)
    if _UNTOLD.search(value):
        return 1e6
    lengths = (
        abs(_offset(size, unitless)) for size in re.findall(r"(?<![-+.#\w%])[-+.0-9a-z%]+", value)
    )
    return max(lengths, default=0)


def _factor(value: str) -> float:
    """The smallest number or percentage in it, or one if that is smaller."""
    found = re.findall(r"(?<![a-z0-9.])([0-9]++(?:\.[0-9]*+)?|\.[0-9]++)(%?)(?![a-z0-9.])", value)
    factors = (float(number) / (100 if percent else 1) for number, percent in found)
    return min((1.0, *filter(None, factors)))


def _enlarges(value: str) -> bool:
    """Whether a number or percentage in it is above one."""
    found = re.findall(r"(?<![a-z0-9.])([0-9]++(?:\.[0-9]*+)?)(%?)(?![a-z0-9.])", value)
    return "(" not in value and any(float(size) > (100 if per else 1) for size, per in found)


def _flex_flow(name: str, value: str) -> dict[str, str]:
    """What a declaration of these sets the direction and the wrap of a flex box to."""
    names = [name] if name != "flex-flow" else ["flex-direction", "flex-wrap"]
    if value in ("initial", *_INHERITS):
        return dict.fromkeys(names, value)
    parts: dict[str, str] = {}
    for word in value.split(" "):
        part = next((part for part in names if re.fullmatch(_ORDERS[part], word)), "")
        if not part or part in parts:  # A browser ignores it, unless it knows more than this.
            return dict.fromkeys(names, "?") if re.search(r"reverse|\(", value) else {}
        parts[part] = word
    return dict.fromkeys(names, "initial") | parts


_WRAP_STYLES = "auto|balance|stable|pretty"
_WRAPS = re.compile(rf"((?:no)?wrap)(?: (?:{_WRAP_STYLES}))?|(?:{_WRAP_STYLES})(?: ((?:no)?wrap))?")


def _wrapping(spaces: str, mode: str, around: str) -> str:
    """How text wraps and keeps spaces, if another property may tell whether it wraps."""
    if mode == "told":
        return spaces
    collapses = spaces in ("normal", "nowrap", "initial")
    if mode == "nowrap" or (mode in _INHERITS and around in ("nowrap", "pre")):
        return "nowrap" if collapses else "pre"
    return "normal" if collapses else "pre-wrap" if spaces == "pre" else spaces


def _unsettle(wins: dict[str, tuple[bool, str]], name: str, important: bool) -> None:
    """Note that a declaration which cannot be read may set this property to any value."""
    name = {"font": "font-size", "-webkit-opacity": "opacity"}.get(name, name)
    name = _PREFIXED.sub("", name)
    names = {"flex-direction", "flex-wrap"} if name == "flex-flow" else {name}
    for changed in _VALID if name == "all" else names & _VALID.keys():
        if important or not wins.get(changed, (False, ""))[0]:
            # Its own size, perhaps, so that a size of zero around it hides nothing for sure.
            wins[changed] = (important, "own" if changed == "font-size" else "?")


def _style(
    tag: str,
    attrs: Mapping[str, str | None],
    variables: set[str],
    *,
    set_around: Callable[[str], bool],
    unitless: bool = False,
    boxless: bool = False,
) -> _Style:
    """Judge an element by its tag, its attributes and its own CSS.

    Without a doctype, a browser takes a size without a unit for pixels. An element
    without a box ignores what its style says about one. The variables are all those that
    may be set so far, with "?" for any. This adds its own. Those set around the element
    are the ones that count in it.
    """
    style = _Style(unseen=tag in _UNSEEN_TAGS | _REPLACED_TAGS)
    # A style may show these all the same.
    hidden = "hidden" in attrs or (tag == "dialog" and "open" not in attrs)
    style.doubtful = tag in _SELDOM_SEEN_TAGS or hidden or "popover" in attrs
    style.doubtful |= (attrs.get("dir") or "").lower() == "rtl"  # Numbers may change places.
    css = _plain_css(attrs.get("style") or "")
    if tag == "div" and not boxless and (count := _PLAIN_COLUMNS.fullmatch(css)):
        style.balanced = int(count[1])
    style.sets = frozenset(_SETS_VARIABLE.findall(css))
    variables.update(style.sets, "?" if "\\" in css else "")
    declarations, left_open, odd = _declarations(css)
    if boxless:
        declarations = [text for text in declarations if not _OF_A_BOX.match(text)]
    # An escape, an open string or a bracket around a ";" cannot be read here.
    style.doubtful |= odd or "\\" in css
    # The last valid declaration of a property counts, but an important one goes first.
    # Every color that a declaration sets counts, as text may hide in any of them.
    inks: set[_Rgb | None] = set()
    papers: set[_Rgb | None] = set()
    veils: set[tuple[_Rgb, float]] = set()
    painted = False
    opacities: list[float] = []  # Of the text colors.
    if ink := attrs.get("color" if tag == "font" else "text") if tag in ("font", "body") else None:
        inks.add(_html_color(ink))
        opacities.append(1)
    if tag in _BGCOLOR_TAGS and (paper := attrs.get("bgcolor")):
        papers.add(_html_color(paper))
        painted = True
    wins: dict[str, tuple[bool, str]] = {}
    if hidden:
        wins["display"] = (False, "by attribute")
    if tag == "font" and re.match(r"\s*[-+]?[0-9]", attrs.get("size") or ""):
        wins["font-size"] = (False, "own")
    limits = tiny = clips = lined = shrinks = False
    struck = tag in ("del", "s", "strike")
    usual_line = tag in _LINED_TAGS or (tag == "a" and "href" in attrs)
    line_drawn, line_thick, line_up = _Move(), _Move(0), _Move()
    cuts_low = spread = False
    grows: list[float] = []
    growths: list[tuple[str, bool, bool]] = []  # The same as below, with "?" if not known.
    fonts: dict[str, float] = {}
    starts_tiny = False
    own_sizes: dict[str, bool] = {}
    shrinking: dict[str, float] = {}
    offsets: dict[str, float] = {}  # The least that each may be.
    lifts: dict[str, float] = {}
    positions: set[str] = set()
    unsure = False  # Whether they may not count.
    floated = widened = casts = flat = bends = False
    inside = (False, False)  # Whether that is important, and paint ends before the padding.
    clipped = (False, False)  # Whether that is important, and paint may be in the letters only.
    hangs = False  # Whether a line may start an inch or more to the left.
    cleared = (False, False)  # Whether that is important, and it surely has no color of its own.
    # The same, and whether its font shows signs in place of letters, if it sets one.
    face = (attrs.get("face") or "")[:_MAX_VALUE] if tag == "font" else ""
    faces: tuple[bool, bool | None] = (False, _SYMBOLS.match(face) is not None if face else None)
    # Nothing in its style may make its text higher than a line.
    usual = tag != "font" or "size" not in attrs
    lows: dict[str, tuple[bool, bool | None]] = {}  # The same, and it may be too low for a line.
    heights_won: dict[str, str] = {}
    widths: dict[str, tuple[bool, str]] = {}  # The same for its widths, by what they limit.
    scaled = False  # Whether an important size counts.
    keeps_spaces = False
    keeps_lines = tag in ("listing", "plaintext", "pre", "textarea", "xmp")
    # The variables that it sets itself, and whether each surely names a font with letters.
    customs: dict[str, bool] = {}
    places: dict[str, set[str]] = {}  # In a grid.
    tracks: dict[str, list[str]] = {}  # All that are set for one, by the rest of the name.
    # Filers place logos and charts this way, so an image does not count.
    painted_over = tag in _MEDIA_TAGS
    # Any background that its style surely sets replaces this one.
    old_paint = (tag in _BGCOLOR_TAGS and bool(attrs.get("background"))) or (
        tag == "hr" and ("color" in attrs or "noshade" in attrs)
    )
    asides: dict[str, float] = {}  # How far the offsets move it, if the position lets them.
    strays: dict[str, float] = {}
    # The same to one side, by what sets it.
    beside: defaultdict[str, _Move] = defaultdict(_Move)
    rises: defaultdict[str, _Move] = defaultdict(_Move)  # The same up, and down.
    sinks: defaultdict[str, _Move] = defaultdict(_Move)
    shares: dict[str, bool] = {}  # Whether they are shares of a height.
    unshared: set[str] = set()  # Those that an important function may set.
    aligns: defaultdict[str, _Move] = defaultdict(_Move)  # What is aligned to the end.
    tall, least = _Move(), 0.0
    border_box = _Move()
    floor, floor_share = _Move(), _Move()
    least_is_computed = False
    row_gap, ratio = _Move(0), _Move(0)
    stiff, based = (False, False, False), False
    bases: list[tuple[str, bool, bool]] = []  # With whether each is important, and surely valid.
    rows_won: dict[str, tuple[bool, str]] = {}
    edges: defaultdict[str, _Move] = defaultdict(_Move)
    column_gap = _Move()
    gap_units = {"row": _Move(), "column": _Move()}
    cell_gap, cell_unit, joined = _Move(), _Move(), _Move()
    layouts = set[str]()
    if tag == "hr":
        for side in _UP_AND_DOWN:
            edges["style-" + side] = _Move(1)
            edges["width-" + side] = _Move(1)
    ties = _Move()  # More than nothing if its height may be that of the box around it.
    stretched: defaultdict[str, _Move] = defaultdict(_Move)  # The same as an item.
    narrow = short = False
    for declaration in declarations:
        if "\\" in declaration:
            before, _, after = declaration.partition(":")
            name, plain = (_unescaped(before, "[A-Za-z-]") or "").strip(), _unescaped(after)
            if plain is None:
                _, mark, priority = after.partition("!")
                important = (_unescaped(priority) or "").strip() == "important"
                if important or not mark:
                    _unsettle(wins, name, important)
                continue
            declaration = f"{name}:{plain}"
        name, _, value = declaration.partition(":")
        value, mark, priority = value.partition("!")
        name, value, priority = (
            " ".join(filter(None, re.split(r"[ \t\r\n\f]", text)))  # No other space counts.
            for text in (name, value, priority)
        )
        if value in ("", "?") or priority != ("important" if mark else ""):
            continue  # A browser ignores it.
        if name.startswith("--"):
            named = len(value) <= _MAX_VALUE and _FAMILIES.fullmatch(value.lower())
            customs[name.lower()] = customs.get(name.lower(), True) and bool(
                named and not _SYMBOLS.match(value)
            )
            continue  # A variable does nothing by itself.
        name = "opacity" if name == "-webkit-opacity" else _PREFIXED.sub("", name)
        whole = _SPLITS_PREFIX.sub("", name).replace("word-wrap", "overflow-wrap")
        prefixed = whole in _SPLITS and name not in ("word-wrap", whole)
        name = whole
        if len(value) > _MAX_VALUE and (zero := _LONG_ZERO.fullmatch(value)):
            value = f"0{zero[1]}"
        if len(value) > _MAX_VALUE:
            style.doubtful = True
            _unsettle(wins, name, bool(mark))
            continue
        if name in _MAY_HIDE and name != "letter-spacing":  # Only the last one of these counts.
            # A zoom is no length, but may be worked out from some.
            both = (value,) if name == "zoom" else _in_two_units(value)
            may_hide = any(map(_MAY_HIDE[name].fullmatch, both))
            if name == "text-indent" and _INCHES.fullmatch(value):
                hangs, may_hide = may_hide, _MAY_HIDE[name].fullmatch(both[-1]) is not None
            style.doubtful |= may_hide
        if name in ("display", *_SPLITS) and (instead := _FALLBACK.fullmatch(value)):
            # Nothing sets the variable, so that the value in its place counts, if any.
            other = "unset" if instead[2] is None else instead[2]
            if variables.isdisjoint(("?", instead[1])) and _VALID[name].fullmatch(other):
                value = other
        if name == "text-wrap":
            name = "text-wrap-mode"
            if wrap := _WRAPS.fullmatch(value):
                value = wrap[1] or wrap[2] or "wrap"
        if prefixed and value not in _SPLITS[name] and _VALID[name].fullmatch(value):
            continue  # Only some browsers know such a name, so that it may not undo a split.
        if _BESIDE.fullmatch(name):
            for side, far in _aside(name, value, unitless).items():
                beside[side].take(far, bool(mark), "(" not in value)
        for side in _ALOFT.get(name, ()):
            for far in _aside("left", value, unitless).values():
                if rises[side].important and not mark:
                    continue
                if "(" in value:  # It may count, and is no share that is told here.
                    shares[side] = False
                    unshared.update((side,) if mark else ())
                elif side not in unshared:
                    shares[side] = value.endswith("%")
                down = _offset(value, unitless) * (1 if side == "top" else -1)
                told = far is not None and far < 1e6
                for step, aloft in ((-down, rises), (down, sinks)):
                    aloft[side].take(max(step, 0) if told else far, bool(mark), "(" not in value)
        if _ALIGNS.fullmatch(name):
            for aligned, (at_end, valid, stays) in _alignments(name, value).items():
                aligns[aligned].take(float(at_end), bool(mark), valid)
                stretched[aligned].take(float(not stays), bool(mark), valid)
        if name.endswith("box-sizing") and (
            "(" in value or value in ("border-box", "content-box", "initial", *_INHERITS)
        ):
            may_be = "(" in value or value in ("border-box", "inherit")
            known = name in ("box-sizing", "-webkit-box-sizing")
            if known or may_be:  # Only some browsers know another name.
                border_box.take(float(may_be), bool(mark), known)
        if name.startswith(("padding", "border", "margin")):
            _clip_edges(edges, name, value, bool(mark), unitless)
        if _OWN_HEIGHT.fullmatch(name):
            length = _SIZE.fullmatch(value)
            if length and not (length[2] or unitless or not float(length[1])):
                continue  # A browser ignores it.
            told = length is not None and length[2] != "%"
            pixels_high = _offset(value, unitless) if told else 1000.0  # As for a share.
            if "min" in name:
                floor.take(pixels_high if told else 0, bool(mark), True)
                share = float(length[1]) / 100 if length and length[2] == "%" else 0
                floor_share.take(share, bool(mark), True)
                least_is_computed = least_is_computed or "(" in value
                least = max(least, pixels_high if length or "(" in value else 0)
            elif length or "(" in value:
                tall.take(pixels_high, bool(mark), "(" not in value)
                ties.take(float(not told), bool(mark), "(" not in value)
            elif _HELD_HEIGHT.fullmatch(value):
                tall.take(None, bool(mark), True)
                ties.take(None, bool(mark), True)
            else:  # It may be the height of what is around the box.
                tall.take(1000.0, bool(mark), False)
                ties.take(1.0, bool(mark), False)
        edge, left = _SIDEWAYS.get(name, ""), value.split(" ")[0]
        if name in ("margin", "padding"):
            sides = value.split(" ")
            left = sides[3] if len(sides) == 4 else sides[1] if len(sides) > 1 else value
            unsure = unsure or len(sides) > 4 or not all(map(_SIDE.fullmatch, sides))
        elif edge == "transform":
            move = re.search(r"translate(?:x|3d)?\( ?([^(), ]*)", value)
            left = move[1] if move else "0"
        if edge:
            style.doubtful |= left == "inherit" and edge != "text-indent"  # As above.
            offset = _offset(left, unitless and edge not in ("transform", "translate"))
            offsets[edge] = min(offsets.get(edge, math.inf), offset if edge != "right" else -offset)
            if edge in _SURE_MOVES:
                away = max(-offset, 0) if edge == "text-indent" else abs(offset)
                valid = _SURE_MOVES[edge].fullmatch(value) is not None
                beside[edge].take(away, bool(mark), valid)
        if rise := _UPWARD.get(name, ""):
            up = value.split(" ")[0]
            style.doubtful |= up == "inherit"
            if rise == "translate":
                up = value.split(" ")[1] if " " in value else "0"
            elif rise == "transform":
                move = re.search(r"translate(?:y\(|(?:3d)?\([^(),]*,) ?([^(), ]*)", value)
                up = move[1] if move else "0"
            lift = _offset(up, unitless and rise not in ("transform", "translate"))
            if rise in ("transform", "translate") and up.endswith("%"):
                lift /= 50  # Of its own height, which is that of a line or more.
            lifts[rise] = min(lifts.get(rise, 0), lift if rise != "bottom" else -lift)
            if rise in ("transform", "translate"):
                valid = _SURE_MOVES[rise].fullmatch(value) is not None
                rises[rise].take(max(-lift, 0), bool(mark), valid)
                sinks[rise].take(max(lift, 0), bool(mark), valid)
        if name in ("right", "bottom", "inset-inline-end", "inset-block-end"):
            # From the far edge, so that the near one may be off the page.
            style.doubtful |= _offset(value, unitless) >= (1000 if value.endswith("%") else 500)
        if name in _SIDES or name.startswith("inset"):
            asides[name] = max(asides.get(name, 0), _farthest(value, unitless))
        elif edge in ("transform", "translate"):
            strays[edge] = max(strays.get(edge, 0), _farthest(value, False))
        elif name in _DOWNWARD:
            style.pulls |= _pulls(name, value, unitless)
        if name in (
            "box-shadow",
            "-webkit-box-shadow",
            "outline",
            "outline-width",
            "outline-offset",
        ):
            reach = _farthest(value, False) if "shadow" in name else _thickest(name, value)
            casts = casts or reach >= 20
        elif name.endswith("backdrop-filter"):  # It changes what lies behind the box.
            painted_over = painted_over or value not in ("none", "initial")
        elif name.endswith(("border-image", "border-image-source", "border-image-outset")):
            painted_over = painted_over or re.search(r"\"\"|''|\(", value) is not None
            casts = casts or (not name.endswith("source") and _spills(name, value))
        elif name.startswith("border") and not name.endswith(
            ("collapse", "color", "radius", "spacing", "style")
        ):
            painted_over = painted_over or _thickest(name, value) >= 20
        elif name in ("background", "background-image"):
            painted_over = painted_over or re.search("\"\"|''|gradient|image", value) is not None
            # Only a value that is surely valid resets how the paint is clipped.
            clip = re.search(r"(?<![\w-])(?:text|border-area)(?![\w-])", value) is not None
            within = _BOXES.findall(value)[-1:] == ["content"]
            valid = name == "background" and "(" not in value and _is_usual_paper(value)
            no_image = name == "background-image" and value in ("none", "initial")
            clears = valid or (name == "background" and value == "transparent")
            if clears or (no_image and tag != "hr"):  # The paint of a rule is a color.
                old_paint = False
            if (within or valid) and (mark or not inside[0]):
                inside = (bool(mark), within)
            if clip or (name == "background" and _PLAIN_PAPER.fullmatch(value)):
                clipped = (bool(mark), clip) if mark or not clipped[0] else clipped
        elif name.startswith("padding") and not name.endswith(("left", "right")):
            widened = widened or _farthest(value, unitless) >= 20
        elif name.endswith("background-clip"):  # The paint may be inside the letters only.
            clip = re.search(r"text|border-area|\(", value) is not None
            known = name in ("background-clip", "-webkit-background-clip")
            within = value == "content-box"
            if known and (within or value in ("border-box", "padding-box", "initial")):
                inside = (bool(mark), within) if mark or not inside[0] else inside
            if clip or (known and re.fullmatch("(?:border|padding|content)-box|initial", value)):
                clipped = (bool(mark), clip) if mark or not clipped[0] else clipped
        elif name.startswith(("grid-area", "grid-row", "grid-column")):
            if not name.endswith("gap"):
                places.setdefault(name, set()).add(value)
        elif name in ("float", "-webkit-float"):
            floated = floated or value not in ("none", "initial")
        if name in (*_SIDES, "translate") or name.startswith("inset"):
            style.shifts |= re.search("[1-9]", value) is not None
        elif name in ("rotate", "scale", "zoom"):
            style.turns |= name == "rotate" and re.search("[1-9]", value) is not None
            style.turns |= name == "scale" and _enlarges(value)
            style.zooms |= name == "zoom" and _enlarges(value)
        elif edge == "transform":
            style.shifts |= re.search(r"translate[^()]*\([^()]*[1-9]", value) is not None
            style.turns |= re.search(r"rotate[^()]*\([^()]*[1-9]", value) is not None
            style.turns |= any(map(_enlarges, re.findall(r"scale[^()]*\(([^()]*)\)", value)))
        # These may replace the left margin or padding, and such a box may have none.
        unsure = unsure or _START.match(name) is not None
        unsure = unsure or (name == "display" and re.match("table-|contents", value) is not None)
        if name == "position":
            positions.add(value)
        if name in ("scale", "zoom"):
            shrinking[name] = min(shrinking.get(name, 1), _factor(value))
        elif name in ("transform", "-webkit-transform"):
            scales = " ".join(re.findall(r"scale[a-z0-9]*\(([^()]*)\)", value))
            shrinking["transform"] = min(shrinking.get("transform", 1), _factor(scales))
        if name in ("all", "background", "background-color") and (mark or not cleared[0]):
            bare = value in ("transparent", "initial", "unset") or (
                name == "background" and _is_usual_paper(value) and _paper(value, set()) == {None}
            )
            cleared = (bool(mark), bare and name != "all")
        if name in ("color", "background-color") and _HEX.fullmatch(value):
            # Only without a doctype does a browser accept a color that lacks the "#".
            (inks if name == "color" else papers).update((_rgb(f"#{value}")[0], None))
            painted |= name != "color"
        elif name == "color":
            around = value in _NO_COLORS or value == "currentcolor"
            if not around:
                opacities.append(min(max(_rgb(value)[1], 0), 1))
            inks.add(_BLACK if value == "initial" else None if around else _rgb(value)[0])
        elif name == "background-color" and value not in (*_NO_COLORS, *_NAMED_COLORS, "initial"):
            one = _COLOR_IN.fullmatch(value) and (value[0] == "#" or "(" in value)
            papers |= _paper(value, veils) if one else {_UNREADABLE}
            painted = True
        elif name in ("background", "background-color") or (
            name == "background-image" and value != "none"
        ):
            papers |= _paper(value, veils)
            papers |= {None} if name == "background-image" else set()  # It takes no color.
            painted = True
        if name in ("flex-direction", "flex-flow", "flex-wrap"):
            for part, setting in _flex_flow(name, value).items():
                if mark or not wins.get(part, (False, ""))[0]:
                    wins[part] = (bool(mark), setting)
            continue
        if name in ("columns", "column-count", "column-width"):
            style.doubtful |= "(" in value
            for part, setting in _column_sizes(name, value).items():
                if mark or not wins.get(part, (False, ""))[0]:
                    wins[part] = (bool(mark), setting)
        ignored = name == "font" and not _font_size(name, value, unitless)[0]
        if name in ("font", "font-family") and not ignored and (mark or not faces[0]):
            if name == "font-family" and _UNTOLD.search(value):
                value = _font_list(
                    value,
                    customs,
                    lambda name: "?" in variables or name in style.sets or set_around(name),
                )
            family = _font_parts(value)[1] if name == "font" else value
            if value in _INHERITS:
                faces = (bool(mark), None)
            elif name == "font" or value == "initial" or _FAMILIES.fullmatch(value):
                faces = (bool(mark), _SYMBOLS.match(family) is not None)
        heights = [] if ignored else _low_sizes(name, value)
        if margin := _SPACED.fullmatch(name):
            widest = _space(value)
            usual = usual and widest is not None
            style.padded |= margin[1] == "padding"
            style.inset += 0 if margin[2] in ("-top", "-bottom") else 2 * (widest or 0)
        elif name == "display" and value in ("block", "flow-root", "inline", "list-item"):
            pass
        elif name not in _PLAIN_STYLES and name != "line-height" and not heights:
            # A browser ignores these.
            usual = usual and (_LOW.fullmatch(name) is not None or name.startswith("mso-"))
        for of, height in heights:
            line = of == "line-height"
            plain_number = re.fullmatch(_NUMBER, height) and float(height) != 0
            if (plain_number and not line and not unitless) or not _HEIGHT[of].fullmatch(height):
                continue  # A browser ignores it.
            if mark or not lows.get(of, (False, None))[0]:
                too_low: bool | None = _is_low(height, line=line)
                if line and height in _INHERITS:
                    too_low = None
                usual = usual and (too_low is not False or height in ("normal", "auto", "none"))
                lows[of] = (bool(mark), too_low)
                heights_won[of] = height
        if name in ("font", "font-size"):
            size, doubtful = _font_size(name, value, unitless)
            if size in ("own", "relative"):
                factor = _font_factor(value, own=size == "own")
                fonts[size] = min(fonts.get(size, math.inf), factor)
                scale = _font_scale(value, own=size == "own")
                if mark or not scaled:
                    scaled = bool(mark)
                    style.line_size = _font_parts(value)[0] if name == "font" else value
                    earlier = style.scale if doubtful else (0.0, 0.0)  # It may count after all.
                    style.scale = (
                        max(earlier[0], scale if size == "own" else 0),
                        max(earlier[1], scale if size == "relative" else 0),
                    )
            value = size
            name, style.doubtful = "font-size", style.doubtful or doubtful
        elif name in _VALID and "(" in value:
            sums = name == "opacity" and re.match(r"(?:calc|min|max|clamp)\(", value)
            told = not (
                sums
                or name in _ORDERS
                or name in ("letter-spacing", "vertical-align")
                or _UNTOLD.search(value)
            )
            value = "" if told else "?"
        elif (
            name in ("letter-spacing", "vertical-align")
            and unitless
            and re.fullmatch(_NUMBER, value)
        ):
            value += "px"
        # A variable may stand for any of these values.
        untold = name == "all" and _UNTOLD.search(value) is not None
        taken = _TAKES_VARIABLE.findall(value) if untold else []
        resets = untold or (name == "all" and value in ("initial", *_INHERITS))
        # If every fallback is itself a missing variable, the reset is invalid at
        # computed-value time. Visibility and font size then come from the parent.
        missing_chain = (
            untold
            and "?" not in variables
            and variables.isdisjoint(taken)
            and _ONLY_VARIABLES.fullmatch(value) is not None
            and value.count(")") == len(taken)
        )
        for changed in _VALID if resets else (name,):
            # Without a fallback, a variable alone leaves what is inherited: it cannot hold one
            # of the words for this. It can be empty, so that a word next to it counts, unless
            # nothing sets it.
            inherits = (
                missing_chain
                or (untold and "," not in value)
                and (
                    _VARIABLE.fullmatch(value) is not None
                    or ("?" not in variables and not variables.issuperset(taken))
                )
            )
            new = (
                value if not untold else "inherit" if inherits and changed == "visibility" else "?"
            )
            if resets and changed == "font-size":
                new = "own" if value == "initial" or (untold and not inherits) else "relative"
            if changed in _VALID and _VALID[changed].fullmatch(new):
                if mark or not wins.get(changed, (False, ""))[0]:
                    wins[changed] = (bool(mark), new)
                    if name == "white-space" and (
                        mark or not wins.get("text-wrap-mode", (False, ""))[0]
                    ):
                        wins["text-wrap-mode"] = (bool(mark), "told")
        if width := _LINE_WIDTH.fullmatch(name):
            limit = width[1] or width[2] or ""
            allowed = _HEIGHT["max-" if limit == "max-" else ""]
            if allowed.fullmatch(value) and (mark or not widths.get(limit, (False, ""))[0]):
                widths[limit] = (bool(mark), value)
        keeps_spaces |= name == "white-space-collapse" and value != "collapse"
        if name in _BOX and name != "line-height":
            length = _SIZE.fullmatch(value)
            told = length is not None and length[2] in ("px", "pt", "pc", "in", "cm", "mm", "q")
            if name in ("height", "width"):
                own_sizes[name] = told and own_sizes.get(name, True)
            shrinks = shrinks or not (told or name in ("height", "width") or value == "none")
        bends = bends or _BENDS.fullmatch(name) is not None
        if name in ("flex", "-webkit-flex"):
            grow, basis = _flex(value)
            based = based or basis not in ("auto", "content")
            start = _SIZE.fullmatch(basis)
            surely = _SURE_FLEX.fullmatch(value) and (not start or start[2] in _PIXELS)
            bases.append((basis, bool(mark), bool(surely)))
            if mark or not stiff[0]:
                stiff = (
                    bool(mark),
                    _STIFF.fullmatch(value) is not None,
                    bool(surely) and _NEVER_SHRINKS.fullmatch(value) is not None,
                )
            grows.append(grow)
            growths.append((str(grow) if surely else "?", bool(mark), bool(surely)))
            starts_tiny = starts_tiny or _is_tiny(basis)
        elif name in ("flex-basis", "-webkit-flex-basis"):
            starts_tiny = starts_tiny or _is_tiny(value)
            based = based or value not in ("auto", "content", "initial", "unset")
            start = _SIZE.fullmatch(value)
            surely = value in ("auto", "content", "initial", "unset") or (
                start and start[2] in _PIXELS and value[0] != "-"
            )
            bases.append((value, bool(mark), bool(surely)))
        elif name in ("flex-shrink", "-webkit-flex-shrink"):
            if mark or not stiff[0]:
                stays = re.fullmatch(_NO_SHRINK, value) is not None
                stiff = bool(mark), stays, stays
        elif name in ("flex-grow", "-webkit-flex-grow"):
            grows.append(float(value) if re.fullmatch(_NUMBER, value) else 0)
            if "(" in value or value in _INHERITS:
                growths.append(("?", bool(mark), "(" not in value))
            elif re.fullmatch(_NUMBER, value) and value[0] != "-":
                growths.append((value, bool(mark), True))
        if name.removeprefix("-webkit-").startswith("text-decoration"):
            plain = _COLOR_FUNCTION.sub("currentcolor", value)
            struck = struck or re.search(r"line-through|\(|inherit|revert", plain) is not None
            lined = lined or _PLAIN_LINE.fullmatch(value) is None
            is_whole = name.endswith("text-decoration")
            spread = spread or re.search("double|wavy", value) is not None
            if is_whole or name.endswith("-line"):
                if re.search(r"line|\(|inherit", plain):
                    line_drawn.take(1, bool(mark), True)
                elif value in ("none", "initial", "unset") or value.startswith("revert"):
                    line_drawn.take(float(usual_line and value[0] == "r"), bool(mark), True)
            line_sizes = [
                # Letters may be of any size, and one of theirs grows with them.
                float(number) * (_PIXELS[unit] if unit in _ABSOLUTE_UNITS else 1e6)
                for number, unit in _LINE_SIZES.findall(re.sub("#[0-9a-f]+", "", plain))
            ]
            if line_sizes or (name.endswith("-thickness") and value == "inherit"):
                line_told = _SIZE.fullmatch(value)
                line_sure = (
                    line_told is not None
                    and line_told[2] in _PIXELS
                    and name.endswith("-thickness")
                )
                line_thick.take(max(line_sizes, default=1e6), bool(mark), line_sure)
            elif value in ((*_LINES, "none") if is_whole else ("auto", "from-font", "initial")):
                line_thick.take(0, bool(mark), is_whole or name.endswith("-thickness"))
        if name == "text-underline-offset":
            line_told = _SIZE.fullmatch(value)
            # Lines that stand much lower than usual may cover the next line together.
            low_by = line_told is None or line_told[2] not in _ABSOLUTE_UNITS
            low_by = low_by or not -0.01 < _offset(value, False) < 6
            if "(" in value or (line_told and low_by and float(line_told[1])):
                line_up.take(1, bool(mark), "(" not in value)
            elif value in ("auto", "initial") or (
                line_told and line_told[2] and line_told[2] in _PIXELS
            ):
                line_up.take(0, bool(mark), True)
            elif value in _INHERITS:
                line_up.take(None, bool(mark), True)
        if name.startswith("overflow") and _CLIPS.fullmatch(value):
            clips = True
            cuts_low = cuts_low or value != "clip" or not name.endswith(("-x", "-inline"))
        if name in ("contain", "content-visibility"):
            cuts_low = cuts_low or re.search("paint|content|auto", value) is not None
            clips = clips or cuts_low
        # Whether text fits a larger box cannot be told without laying out the page. Some
        # filings lay out every page in such a box, so the text in one is not doubtful.
        if name in ("grid", "grid-template"):
            for way, sizes in zip(("rows", "columns"), value.split("/"), strict=False):
                tracks.setdefault(f"template-{way}", []).append(sizes.strip())
            tracks.setdefault("template-areas", []).append(value)  # It may set them too.
        elif name.startswith(("grid-auto-", "grid-template-")):
            tracks.setdefault(name[5:], []).append(value)
            if mark or not rows_won.get(name[5:], (False, ""))[0]:
                rows_won[name[5:]] = bool(mark), value
        if name in _BOX and not name.startswith("grid-auto-"):  # For those, see below.
            pixels = unitless and name != "line-height"
            sizes = _row_limits(value) if name == "grid-template-rows" else value
            if name == "grid-template-columns":
                sizes = _expand_tracks(sizes)
            small = any(_is_tiny(size, pixels=pixels) for size in re.split("[ /]+", sizes))
            small = small or (name.startswith("grid") and _starves(sizes))
            tiny = tiny or small
            narrow = narrow or (small and _WIDTHS.fullmatch(name) is not None)
            short = short or (small and _HEIGHTS.fullmatch(name) is not None)
        if name.endswith("gap"):  # A wide one moves what comes after it out of the box.
            # CSS whitespace was normalized to ASCII spaces. NBSP is not a separator.
            gaps = value.split(" ")
            tiny = tiny or "(" in value or any(_offset(gap, False) > 50 for gap in gaps)
            for way, apart_by, at in (("row", row_gap, 0), ("column", column_gap, -1)):
                for_two = name in ("gap", "grid-gap")
                if for_two or name in (f"{way}-gap", f"grid-{way}-gap"):
                    far = _gap(value, gaps, 2 if for_two else 1, at)
                    if far is not None:
                        # A normal gap between text columns is one em, not zero.
                        normal = way == "column" and gaps[at] in _NO_GAP
                        apart_by.take(None if normal else far, bool(mark), "(" not in value)
                        gap_units[way].take(_unit_of(gaps[at]), bool(mark), "(" not in value)
        if name == "border-spacing":
            gaps = value.split(" ")
            if "(" in value:
                cell_gap.take(1e6, bool(mark), False)
            elif value == "revert-layer" or (value == "revert" and tag != "table"):
                cell_gap.take(None, bool(mark), True)
            elif value in ("initial", "revert", *_INHERITS):
                cell_gap.take(2 * (value == "revert"), bool(mark), True)
                inherits = value in ("inherit", "unset")
                cell_unit.take(_INHERITED * inherits, bool(mark), True)
            elif len(gaps) <= 2 and all(
                (told_gap := _SIZE.fullmatch(gap))
                and gap[0] != "-"
                and told_gap[2] in _PIXELS
                and told_gap[2] != "%"
                and (told_gap[2] or unitless or not float(told_gap[1]))
                for gap in gaps
            ):
                cell_gap.take(_offset(gaps[-1], unitless), bool(mark), True)
                cell_unit.take(_unit_of(gaps[-1]), bool(mark), True)
        if name == "border-collapse" and (
            "(" in value or value in ("collapse", "separate", "initial", *_INHERITS)
        ):
            of_table = value == "revert-layer" or (value == "revert" and tag != "table")
            as_around = value in ("inherit", "unset")
            joins = None if of_table else 2 if as_around else float(value == "collapse")
            joined.take(joins, bool(mark), True)
        if name == "table-layout":
            layouts.add(value)
        if name == "aspect-ratio":
            flat = flat or value != "auto"
            image = (attrs.get("type") or "").lower() == "image"
            if tag not in ("img", "embed") and not image:  # They may have their own shape.
                value = value.removeprefix("auto ").removesuffix(" auto")
            if told_ratio := _RATIO.fullmatch(value):
                across, down = (min(float(told_ratio[i] or 1), 1e6) for i in (1, 2))
                ratio.take(across / down if down else 0, bool(mark), True)
            elif "auto" in value or "(" in value or value in (*_NO_GAP, "inherit"):
                # Another one tells, if any.
                ratio.take(math.inf if value == "inherit" else 0, bool(mark), True)
        # A line may start near the far edge of its box.
        tiny = tiny or (name == "text-indent" and _offset(value, unitless) >= 500)
        limits = limits or tiny or (name == "text-indent" and "-" in value)
    if tracks:
        itself, style.enough = _adds_small_tracks(tracks, pixels=unitless)
        limits, tiny = limits or itself, tiny or itself
        narrow, short = narrow or itself, short or itself
    style.cuts, style.cuts_low = clips, clips and cuts_low
    papers |= {None} if inside[1] else set()
    painted_over |= old_paint
    if tag in _OWN_PAPERS:
        inks = inks or {_BLACK}
        if not boxless:
            papers |= {_OWN_PAPERS[tag]} if papers <= {None} and not cleared[1] else set()
            painted = True
    if tag == "dialog":
        place = wins.setdefault("position", (False, "absolute"))[1]  # As browsers place it.
        if place in ("static", "initial", "unset", "relative"):
            positions = {"relative" if place == "relative" else "static"}
        else:
            positions.add("absolute")
    style.doubtful |= clipped[1]
    if places:
        lines = _lines(places)
        style.cell = _cell(lines)
        rows, columns = (
            (
                math.inf
                if lines is None
                else _reach(lines.get(f"{way}-start", ""), lines.get(f"{way}-end", ""))
            )
            for way in ("grid-row", "grid-column")
        )
        style.needs = rows, columns
        style.placed = lines is None or not set(lines.values()) <= {"", "auto", "initial", "unset"}
    if flat and not (own_sizes.get("height") and own_sizes.get("width")):
        limits = tiny = narrow = short = True  # It may be so flat that the text does not fit.
    if starts_tiny and min(grows, default=0) < 0.1:  # Any of them may be the one that counts.
        limits = tiny = narrow = short = True
    if left_open:  # The end of the style closes the bracket.
        name, _, value = left_open.partition(":")
        _unsettle(wins, (_unescaped(name, "[A-Za-z-]") or "").strip(), "!" in value)
    told_drawn, told_up = line_drawn.total(), line_up.total()
    style.line_drawn = None if told_drawn is None else told_drawn > 0
    style.line_up = None if told_up is None else told_up > 0
    style.doubtful |= (clips and limits) or (struck and lined)
    # A thick line under or over it covers it, or the text of the next line.
    if usual_line if style.line_drawn is None else style.line_drawn:
        style.doubtful |= (line_thick.total() or 0) > (1 if spread else 3)
    # A box of its own height and width does not shrink around what it holds.
    style.clips = clips and (shrinks or not (own_sizes.get("height") and own_sizes.get("width")))
    # The parts of a table grow with what they hold.
    grown = tag in ("table", "tr", *_CELLS)
    style.tiny = tiny and not grown
    style.narrow, style.short = narrow and not grown, short and not grown
    style.wide = grown or (own_sizes.get("width", False) and not narrow)
    style.height = None if tall.total() is None else max(tall.total() or 0, least)

    # Overflow clips at the padding edge. Trailing padding can still show text.
    def inset(start: str, end: str) -> float:
        used = 0.0
        for side in (start, end):
            if edges["style-" + side].total():
                width_px = edges["width-" + side].total()
                used += 3 if width_px is None else width_px
        return used

    style.floor = floor.total() or 0

    def units(kind: str) -> tuple[int, int]:
        above, below = (int(edges[f"{kind}-{side}-unit"].total() or 0) for side in _UP_AND_DOWN)
        return above, below

    style.edge_units = units("padding")
    style.margins = edges["margin-top"].total(), edges["margin-bottom"].total()
    top, bottom = (edges[f"padding-{side}"].total() or 0 for side in _UP_AND_DOWN)
    style.edges = top, bottom, inset("top", "bottom")
    style.own_height, style.most_height = heights_won.get("", ""), heights_won.get("max-", "")
    natural = tag in _TAKE_ROOM and bool(style.own_height) and _high(style.own_height) is None
    computed = least_is_computed or natural or "(" in style.own_height
    style.reach = 1e6 if computed else min(style.floor, 999_999)
    style.gaps = (
        (row_gap.total() or 0, int(gap_units["row"].total() or 0)),
        (column_gap.total() or 0, int(gap_units["column"].total() or 0)),
    )
    style.shape = ratio.total() or 0
    if (cells_apart := cell_gap.total()) is not None:
        style.cell_gap = cells_apart, int(cell_unit.total() or 0)
    style.joined = joined.total()
    style.rigid = not layouts <= {"auto", "initial", "unset"}
    style.fixes = layouts == {"fixed"}
    style.margin_units = units("margin")
    if tag == "table" or not grown:
        style.reach_share = floor_share.total() or 0
    if grown:  # It grows with what it holds, so that its height is the least that it has.
        style.margins = style.margins if tag == "table" else (0, 0)
        given = re.match(r"\s*([0-9]+(?:\.[0-9]+)?)(%?)", attrs.get("height") or "")
        height = style.own_height or (given[1] + (given[2] or "px") if given else "")
        told_high = _high(height or "none")
        if told_high is not None and "(" not in height:
            if told_high[1]:
                style.reach_share = max(style.reach_share, told_high[0]) if tag == "table" else 0
            else:
                style.reach = max(style.reach, told_high[0])
    if not grown:
        limits_high = (_high(heights_won.get(of, "none")) for of in ("", "max-"))
        style.highs = tuple(high for high in limits_high if high is not None)
        style.fixed = _high(heights_won.get("", "none")) is not None
        style.border_box = bool(border_box.total())
        style.stiff = stiff[1] and not based
        style.stays, style.bends = stiff[2] and not bends, bends
        style.bases = _that_count(bases)
        style.basis = _least_basis(style.bases)
        counting = _that_count(growths)
        # It takes only a part of the room with less than one.
        style.grows = bool(counting) and all(far != "?" and float(far) >= 1 for far in counting)
        style.may_grow = any(far == "?" or float(far) > 0 for far in counting)
    if clips and style.border_box:
        left_edge = (edges["padding-left"].total() or 0) + inset("left", "right")
        if left_edge:
            minimum = _offset(widths.get("min-", (False, ""))[1], unitless)
            for limit in ("", "max-"):
                declared = widths.get(limit, (False, ""))[1]
                if (match := _SIZE.fullmatch(declared)) and match[2] in _ABSOLUTE_UNITS:
                    style.doubtful |= max(minimum, _offset(declared, unitless)) - left_edge < 3
    style.line_height = heights_won.get("line-height", "")
    style.tied = bool(ties.total())
    style.thin = lows.pop("line-height", (False, None))[1]
    style.low = not grown and least < 8 and any(may_be for _, may_be in lows.values())
    style.symbols = faces[1]
    style.rough = not usual or max(style.scale) > 1 or odd or bool(left_open) or style.doubtful
    if style.height is None and (tag in _CELLS or flat):
        style.height = 1000  # It is as high as its row, or takes its height from its width.
    # A formatting element may open again in every block, so its style stays small.
    if max(len(inks), len(papers)) > _MAX_COLORS:
        style.doubtful = True
        inks = {_UNREADABLE} if len(inks) > _MAX_COLORS else inks
        papers = {_UNREADABLE} if len(papers) > _MAX_COLORS else papers
    style.inks = frozenset(inks) if inks else None
    style.ink = min(opacities, default=None)
    style.papers = frozenset(papers) if painted else None
    style.veils = frozenset(veils)
    won = {name: value for name, (_, value) in wins.items()}
    if won.get("column-count") or won.get("column-width"):
        style.text_columns = (
            float(won.get("column-count") or "inf"),
            won.get("column-width", ""),
            column_gap.total() is None,
        )
    style.widths = {limit: width for limit, (_, width) in widths.items()}
    if tag in ("table", *_CELLS) and "" not in style.widths and "nowrap" not in attrs:
        told_wide = _told_width(attrs)
        if told_wide and float(told_wide.rstrip("%px")):
            style.widths[""] = told_wide
    style.wraps_by = won.get("text-wrap-mode", "told")
    usual_space = "pre" if keeps_lines else "nowrap" if tag == "nobr" else ""
    style.white_space = won.get("white-space", usual_space)
    style.splits = {
        name: won[name] in splits
        for name, splits in _SPLITS.items()
        if won.get(name, "inherit") not in _INHERITS
    }
    if style.white_space in _INHERITS:
        style.white_space = ""
    if keeps_spaces or style.white_space == "?" or " " in style.white_space:
        style.white_space = "pre-wrap"  # It may keep the lines, and wrap them.
    space = won.get("letter-spacing", "inherit")
    if space == "?" or any(map(_MAY_HIDE["letter-spacing"].fullmatch, _in_two_units(space))):
        style.doubtful = True
    if space not in _INHERITS:
        length = _SIZE.fullmatch(space)
        number, unit = (max(-float(length[1]), 0), length[2]) if length else (0, "")
        if re.fullmatch(_RELATIVE_UNIT, unit):
            style.squeeze = 0, number * (0.01 if unit == "%" else 1)
        else:
            style.squeeze = number * _PIXELS[unit], 0
    style.size = won.get("font-size")
    style.font = fonts.get(style.size or "", 1)
    style.visibility = _VISIBILITY.get(won.get("visibility", ""))
    display = won.get("display", "")
    if tag == "textarea" and display == "contents":
        display = "none"  # It never shows what it holds without its box.
    if tag in _TAKE_ROOM and display not in _NO_MEDIA_BOX and not hidden:
        # They are boxes in any case, whatever they hold.
        display = "inline-block" if _MEDIA_IN_LINE.fullmatch(display) else "block"
    by_attribute = display == "by attribute" or (display.startswith("revert") and hidden)
    if tag in _SHOWABLE_TAGS and display not in ("", "by attribute", "revert", "revert-layer"):
        style.unseen = display == "?"  # Something that may be set may hide it again.
        style.doubtful = True
    # Browsers hide what such a box holds, unless it is part of a line.
    until_found = until = (attrs.get("hidden") or "").lower() == "until-found"
    until_found &= won.get("content-visibility", "hidden") in ("hidden", "revert-layer")
    found = until and not until_found  # Its own style shows it.
    # A box that floats or has a place of its own is a block after all.
    apart = floated or not positions.isdisjoint(("absolute", "fixed"))
    in_line_only = display in _INSIDE_LINE and display != "contents"
    place, side = won.get("position", ""), won.get("float", "")
    placed = place in ("absolute", "fixed") or side.startswith(("left", "right", "inline"))
    style.detached = place in ("absolute", "fixed")
    style.floated = placed and not style.detached
    usual_part = display in ("", "revert", "revert-layer")
    style.table_part = (_TABLE_DISPLAYS.get(tag, "") if usual_part else display) * (not placed)
    if style.floated:
        style.side = _SIDE_OF.get(side, "")
    clear = won.get("clear", "none")
    if clear not in ("none", "initial", "unset"):
        style.clears = _SIDE_OF.get(clear, "both")
    style.doubtful |= (
        until_found and in_line_only and not {place, side}.isdisjoint(("inherit", "?"))
    )
    style.seeks = until_found and in_line_only and not placed
    until_found &= (
        by_attribute or (in_line_only and placed) or _SKIPS_CONTENT.fullmatch(display) is not None
    )
    seen = 1.0
    if opacity := re.match(_NUMBER, won.get("opacity", "")):
        seen = float(opacity[0]) / (100 if won["opacity"].endswith("%") else 1)
    if tag == "html" and display in _INSIDE_LINE:
        display = "block"  # A browser gives the root a box all the same.
    style.gone = display == "none" or (by_attribute and not until)
    dropped = display in ("none", "table-column", "table-column-group")
    style.left_out = (
        dropped
        or (seen <= 0 and display != "contents")  # Which has no box of its own.
        # A collapsed row does not even show its visible cells.
        or (style.visibility == "collapse" and display.startswith("table-"))
    )
    final = {name for name, (important, _) in wins.items() if important}
    if dropped and "display" in final:
        style.hidden_by = "final"
    elif dropped and seen <= 0 and "opacity" in final:
        style.hidden_by = "gone"
    elif seen <= 0 and not dropped and display != "contents":
        style.hidden_by = "faded" if "opacity" in final else "faint"
    elif until_found and not style.left_out:
        style.left_out, style.hidden_by = True, "until found"
    elif style.left_out or by_attribute:
        style.hidden_by = "style" if style.left_out else "attribute"
    style.final_text = (style.visibility == "hidden" and "visibility" in final) or (
        style.size == "zero" and "font-size" in final
    )
    in_line = "inline" in display
    style.lays = re.search("flex|grid|-box", display) is not None
    style.flow_root = clips or style.lays or display.startswith(("flow-root", "table"))
    style.spreads = style.lays and not in_line
    style.grid = "grid" in display
    style.copies = display == "inherit"
    turned = {name for name in _ORDERS if not _USUAL_ORDER.fullmatch(won.get(name, ""))}
    if re.fullmatch("[+]?0*1", won.get("-webkit-box-ordinal-group", "")):
        turned.remove("-webkit-box-ordinal-group")
    style.doubtful |= style.lays and not turned <= _OF_AN_ITEM
    ends = frozenset(name for name, move in aligns.items() if move.total())
    direction = won.get("flex-direction", "row")
    across = down = False
    if not style.lays:
        pass
    elif style.grid:
        # A track grows with what it holds, unless it has a size of its own.
        items = ends if tracks else frozenset()
        across = "justify-content" in ends or "justify-items" in items
        down = "align-content" in ends or "align-items" in items
        style.axis = "sized grid" if tracks else "grid"
        style.row = _lowest_row(tracks)
        known = tracks.keys() <= {"template-rows", "auto-rows", "template-columns"}
        known = known and "none" not in tracks.get("auto-rows", ())
        if known and all(_row_list(sizes) is not None for sizes in sum(tracks.values(), [])):
            set_rows, added, side_by_side = (
                _row_list(rows_won.get(way, (False, "none"))[1]) or []
                for way in ("template-rows", "auto-rows", "template-columns")
            )
            if len(added) < 2:
                more = added[0] if added else None
                style.rows = tuple(set_rows), more, max(len(side_by_side), 1)
                style.columns_wide = sum(width or 0 for width in side_by_side)
                style.columns_told = min((wide or 0 for wide in side_by_side), default=0) > 0
        sized = [*tracks.get("template-rows", ()), *tracks.get("auto-rows", ())]
        style.rows_unsure = any(
            re.search(r"[1-9(]", sizes) and (style.rows is None or _unsure_rows(sizes))
            for sizes in sized
        )
        told_rows = [high or 0 for high in style.rows[0]] if style.rows else []
        style.rows_told = sum(max(high, 0) for high in told_rows)
        style.rows_high = sum(told_rows) if min(told_rows, default=0) > 0 else style.row
    elif "-box" in display:
        style.axis = "box"
        across = down = not ends.isdisjoint(("box-pack", "box-align"))
    else:
        style.axis = {"initial": "row", "unset": "row", "revert": "row"}.get(direction, direction)
        wraps = won.get("flex-wrap", "nowrap") not in ("nowrap", "initial", "unset", "revert")
        style.wraps = won.get("flex-wrap", "").startswith("wrap")
        across = "justify-content" in ends
        down = "align-items" in ends or (wraps and "align-content" in ends)
        if style.axis.startswith("column"):
            across, down = down, across
        elif not style.axis.startswith("row"):
            across = down = across or down
    style.doubtful |= (style.narrow and across) or (style.short and down)
    style.ordered = not turned.isdisjoint(_OF_AN_ITEM)
    style.folds = style.visibility == "collapse" and (
        display in ("", "?", "inherit", "revert", "revert-layer", "contents")
        or display.startswith("table-column")
        or (by_attribute and until)
    )
    style.contents = display == "contents"
    if style.contents and not boxless:
        return _style(tag, attrs, variables, set_around=set_around, unitless=unitless, boxless=True)
    unseen = style.unseen and tag not in _MUTE_TAGS and display == ""  # As browsers have it.
    style.unboxed = dropped or unseen or (by_attribute and not until)
    style.alone = display in ("", "block") and tag in _BLOCKS and tag not in ("applet", "object")
    style.starts_line = not apart and (
        display in ("block", "flow-root", "list-item") or (display == "" and tag in _LINE_TAGS)
    )
    # The line goes on beside an image with a place of its own.
    aside = apart and tag in _VOID_TAGS
    style.breaks = not (style.contents or aside) and (
        apart
        or (_BLOCK_DISPLAY.search(display) is not None and not in_line)
        or (tag == "legend" and display in ("", "?"))
    )
    style.inline = tag not in _OWN_PASSAGES and (
        style.contents or (display in _INSIDE_LINE and not apart)
    )
    style.left_out |= by_attribute and not found
    style.doubtful |= won.get("opacity") == "inherit"  # It fades the text once more.
    # A table inside may inherit a collapse.
    style.doubtful |= style.visibility == "collapse"
    if unsure or tag in _TABLE_PARTS:
        offsets = {name: min(offset, 0) for name, offset in offsets.items()}
    # Only these surely make up for a move to the left.
    sure = {"margin", "padding"}
    if positions and positions <= {"relative", "absolute", "fixed"}:
        sure.add("left")
    offsets = {name: offset if name in sure else min(offset, 0) for name, offset in offsets.items()}
    # From the right edge of the page, it moves nothing off the left one.
    if positions and positions <= {"absolute", "fixed"}:
        offsets.pop("right", None)
    if positions == {"static"}:  # Then only margins and transforms move it.
        for edge in ("left", "right", "top", "bottom", "inset"):
            offsets.pop(edge, None)
            lifts.pop(edge, None)
    indent = offsets.pop("text-indent", None)
    moved = sum(offsets.values())
    style.moved = min(moved, 0)
    style.indent = None if indent is None else min(indent + max(moved, 0), 0)
    style.doubtful |= hangs and (style.indent or 0) < 0  # Nothing here makes up for it.
    if positions <= {"absolute", "fixed"}:  # Only a relative one moves up from its place.
        lifts.pop("bottom", None)
    style.lifted = sum(lifts.values())
    strays["margin"] = -lifts.get("margin", 0) - lifts.get("before", 0)
    # An offset moves nothing without a position.
    style.strays = sum(strays.values()) + sum(
        () if positions.isdisjoint(("relative", "inherit")) else asides.values()
    )
    style.floats |= casts
    # Some filings lay out every page in boxes with a position from a variable. To doubt
    # those would leave out all their text, so a box that hides text that way is missed.
    style.floats |= not positions.isdisjoint(("absolute", "fixed", "sticky"))
    box = tag in _BLOCKS if display in ("", "?") else display not in _INSIDE_LINE
    box = box or apart or tag in _VOID_TAGS or style.breaks
    style.box = box and not style.contents
    style.inline_box = in_line and style.box and not placed
    style.spans_columns = won.get("column-span") == "all" and style.box and not (in_line or placed)
    # An earlier float or position may still count for what lies over it, but not for this.
    blocky = _BLOCK_DISPLAY.search(display) is not None and not display.startswith("table-")
    style.own_lines = blocky and not (in_line or placed)
    # A cell does, and an item of a row that is told only where it starts from.
    least_wide = style.widths.get("min-", "auto") == "auto" and "" not in style.widths
    style.stretches = "max-" not in style.widths and (
        display in ("", "table-cell")
        if tag in _CELLS
        else bool(style.bases) and least_wide and not style.cuts
    )
    if edges:
        outside_it, edged = [0.0] * 4, [0.0] * 4
        holds = style.border_box and ("" in style.widths or bool(style.bases))
        for sort in ("margin",) if holds else ("margin", "padding"):
            for edge in (f"{sort}-left", f"{sort}-right"):
                unit = int(edges[edge + "-unit"].total() or 0)
                (outside_it if sort == "margin" else edged)[unit] += edges[edge].total() or 0
        edged[0] += 0 if holds else inset("left", "right")
        style.beyond, style.edged = tuple(map(operator.add, outside_it, edged)), tuple(edged)
    if style.contents:
        style.papers, style.veils = None, frozenset()
    elif style.papers is not None and style.tiny:
        style.papers |= {None}  # The text goes on beyond the box.
    # The background of a word lies behind that word only.
    filled = (style.papers or {None}) != {None} and (box or widened or style.floats)
    style.paints = not style.contents and (filled or painted_over or casts)
    from_left, from_right = (beside.pop(side, _Move()) for side in ("left", "right"))
    shifted = _shifted(place, positions, from_left, from_right)
    style.pushes = across
    style.lifts = down
    if place in ("absolute", "fixed"):
        style.placed_right = from_left.total() is None and from_right.total() is not None
        if style.height is None:  # Two offsets may set it.
            style.height, style.tied = 1000, True
    # A position from a variable, or from the box around it, may be none.
    style.anchors = place in ("relative", "absolute", "fixed", "sticky", "-webkit-sticky")
    style.floats_right = side.startswith(("right", "inline-end", "?"))
    style.aligned = ends & {"align-self", "justify-self"}
    style.loose = frozenset(name for name, move in stretched.items() if move.total() == 0)
    style.alone_aligned = "align-self" in stretched
    risen, sunk = (_shifted(place, positions, way["top"], way["bottom"]) for way in (rises, sinks))
    style.aloft = risen, sunk
    if not (style.contents or style.breaks):
        align = won.get("vertical-align", "baseline")
        if align in ("?", "inherit"):
            style.baseline_shift = 1e6  # It might lie outside its line.
        elif align.endswith("%"):
            # A percentage uses the line height, not the height of the containing box.
            style.baseline_share = float(align[:-1]) / 100
        else:
            style.baseline_shift = _offset(align, False)
            style.stands = align if align in ("top", "text-top", "middle") else ""
    style.hops = (
        sum(rises[name].total() or 0 for name in ("transform", "translate")),
        sum(sinks[name].total() or 0 for name in ("transform", "translate")),
    )
    first = "top" if rises["top"].total() is not None else "bottom"
    style.by_height = shares.get(first, False) if place == "relative" else any(shares.values())
    # A part of a line that is no box of its own ignores the others.
    moves = {"left": shifted, **{name: move.total() or 0 for name, move in beside.items()}}
    style.beside_as_box = sum(moves.values())
    style.beside = sum(
        move for name, move in moves.items() if style.box or name.endswith(("left", "right"))
    )
    style.floats |= widened and not box  # Its background lies over the lines around it.
    if style.contents:  # Only a zoom reaches what is inside an element without a box.
        style.shrink = shrinking.get("zoom", 1.0)
    else:
        style.shrink = math.prod(shrinking.values(), start=min(max(seen, 0), 1))
    return style


class _FilingHTMLParser(HTMLParser):
    """Single-pass walk building canonical text, sections, spans, and facts."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._pos = 0
        # How far down the text is, in pixels, from the start of the box that limits it.
        self._down = 0.0
        self._line_high = 0.0  # How high the line is that has text here, or 0 without one.
        self._line_used = 0.0  # Estimated width used on this line inside a clip.
        self._breakable = False  # A single word may span several inline elements.
        self._clip_gap = False  # A collapsed space between inline elements.
        self._margin = 0.0  # That of the box above. Those that meet are one.
        self._line_start, self._sunk = 0, False  # As in _Line.
        self._broken: float = -1
        # How many square pixels all text so far takes up that wraps, and the width of the
        # longest word in the box that is open.
        self._area = self._word = 0.0
        self._slashed = False  # Whether the next element opens twice.
        self._opened_twice: _OpenElement | None = None
        self._floats = _Sides()
        self.sections: list[_MutableSection] = [
            _MutableSection(
                heading=ROOT_HEADING,
                heading_path=(ROOT_HEADING,),
                level=0,
                order=0,
                start_char=0,
                parent_index=None,
            )
        ]
        self._section_stack: list[int] = [0]
        self.paragraph_ranges: list[tuple[int, int]] = []
        self._run_starts: set[int] = set()  # The ranges that are not a <p>.
        self.tables: list[_TableState] = []
        # Nested-table support: a stack so an inner <table> never drops the
        # outer one (finding: nested tables lost the outer table's rows).
        self._table_stack: list[_TableState] = []
        self._table_count = 0
        self.raw_facts: list[_RawFactState] = []
        # Nested ix:nonFraction support: a stack so an inner fact never
        # drops the outer fact.
        self._fact_stack: list[tuple[dict[str, str | None], int]] = []
        self._heading_start: int | None = None
        self._heading_ends: list[int] = []  # Where the blocks in it with text end.
        self._block_ended = False  # Whether the last tag ended one that is not inline.
        self._line_ended = False  # Whether it ended an inline tag that a style makes a block.
        self._heading_level = 0
        self._block_start: int | None = None
        # The open run of text outside tables, and whether it holds a letter.
        self._run_start: int | None = None
        self._run_has_letter = False
        self._signs: list[tuple[int, int]] = []  # The text that a font may show as signs.
        self._open: list[_OpenElement] = []
        self._open_at: defaultdict[str, list[int]] = defaultdict(list)  # tag -> indexes in _open
        self._blocks_at: list[int] = []  # Indexes in _open of the _BLOCKS.
        self._bounds_at: list[int] = []  # The same without <address>, <div> and <p>.
        self._visibility_at: list[int] = []  # Those that set a visibility.
        self._sized_at: list[int] = []  # Those that set a font size.
        # Those that set a color, with the text colors and backgrounds that apply in them,
        # and whether a reader could take one for the other.
        # The index of an element, its colors, whether they blend, and the backgrounds around
        # the inline elements here. Those of their own do not lie behind a box in them.
        self._colors: list[tuple[int, frozenset[_Rgb], frozenset[_Rgb], bool, frozenset[_Rgb]]] = []
        self._link_papers: frozenset[_Rgb] = frozenset()  # The colors behind the links so far.
        self._root_attrs: dict[str, dict[str, str | None]] = {"html": {}, "body": {}}
        self._root_colored = False  # Whether <html> or <body> set an unusual color.
        # The colors of links, which <body> may change.
        self._links: dict[str, _Rgb] = {"link": _LINK, "vlink": _VISITED}
        self._clips_at: list[int] = []
        self._tiny_at: list[int] = []
        self._reopened = ""  # The tag that is opened again, as its slash counts for nothing.
        self._pushed = ""  # The last tag that opened an element.
        self._grids_at: list[int] = []  # Those that may add a track that is too small.
        self._floats_at: list[int] = []
        self._inert_at: list[int] = []  # Those that show nothing at all.
        # What is left of the opacity and size, and of the font size, in each open element
        # that changes them, how far the text and its first line are moved, the opacity of
        # the text color, how far the text is moved up, whether anything turns it, how much
        # closer its letters stand in pixels, and
        # whether it is too faint or small to read.
        self._changed: list[
            tuple[int, float, float, float, float, float, float, bool, float, bool, float]
        ] = []
        # Where the last of the boxes that may cover text starts, and where the first ends.
        self._covers: tuple[int, int] | None = None
        self._pulled = False  # Whether what follows may lie over what is above it.
        # The index of the form that the next </form> ends, or -1 for one that ended at once.
        self._form: int | None = None
        self._inline_at: list[int] = []  # Those in neither _BLOCKS nor _FORMATTING_TAGS.
        # Formatting elements that ended without an end tag, with the innermost of the
        # _MARKERS around them. A browser opens them again at the next text there.
        self._unclosed: list[tuple[int, _OpenElement]] = []
        self._invisible_from = 0
        self._invisible_by: str | None = None  # The kind of what hides the text, if any.
        self._blended_from: int | None = None
        self._hidden_ranges: list[tuple[int, int]] = []
        # Hidden unless a style sheet differs, and the kinds of these that one may show.
        self._styled_ranges: dict[str, list[tuple[int, int]]] = {
            kind: [] for kind in ("final", *_MAY_SHOW)
        }
        self._sheets: list[list[str]] = []
        self._source = ""
        self._lines: list[int] = []  # Where each line of it starts.
        self._text_end = -1  # Where a browser ends the tag that makes tags mere text.
        self._sheet: list[str] = []  # The latest, which may be in a <template>.
        self._shown: set[str] = set()
        self._variables: set[str] = set()
        self._set_around: dict[str, int] = {}  # How many of the open elements set each.
        self._large_sets: dict[int, frozenset[str]] = {}
        self._doctype = False
        self._starts = True  # Nothing but comments and white space before here.
        self._doubtful_ranges: list[tuple[int, int]] = []
        self._may_be_frameset = True  # Nothing before here rules it out.
        self._in_body = False
        # What a late <html> or <body> leaves of the size and the opacity of all text.
        self._root_left = 1.0
        self._root_zoomed = self._has_moved = False
        self._root_hidden_by: dict[str, str] = {}  # By tag.
        self._text_at = -1  # Where the last text is that may show.
        self._low_from: int | None = None  # Where a box or a line starts that is too low for it.
        self._low_lines: float = 0  # How many lines that text may have,
        self._lines_over: float = 0  # and how many of the usual height have followed.
        self._lies_under = False  # Whether other text may lie over it.
        self._low_is_rough = False  # Whether it may be of any height.
        self._low_holds = False  # Whether the low box here holds something so far.
        self._starts_line = True  # Whether the next text may start a line,
        self._surely_starts_line = False  # and whether it does.
        self._line_length = 0.0  # How many pixels long the line is so far.
        self._one_word = True
        self._line_gap = False
        self._soft_break = False  # Whether the line may end behind the text so far.
        self._root = _Style()  # Of <html> and <body>, which hold the whole filing.
        # iXBRL header (hidden resources) state.
        self._in_ix_header = False
        self.contexts: dict[str, XbrlContext] = {}
        self.units: dict[str, str] = {}
        self._context_id: str | None = None
        self._context_period: dict[str, date] = {}
        self._context_dims: dict[str, str] = {}
        self._unit_id: str | None = None
        # Measures of the unit being parsed, by position: top-level (a plain
        # or multiply unit), or the numerator / denominator of an
        # ``xbrli:divide``. ``_unit_side`` is the side currently open.
        self._unit_measures: dict[str, list[str]] = _empty_unit_measures()
        self._unit_side: str = _UNIT_TOP
        self._unit_divide_seen = False
        self._unit_sides_seen: set[str] = set()
        self._in_unit = False
        self._capture_kind: str | None = None
        self._capture_parts: list[str] = []
        self._capture_elements = 0
        self._capture_dimension: str | None = None

    # -- canonical text helpers ------------------------------------------------

    def _append(self, piece: str) -> None:
        self._parts.append(piece)
        self._pos += len(piece)

    def _append_data(self, data: str) -> None:
        normalized = " ".join(data.split())
        if not normalized:
            return
        if self._parts and not self._parts[-1].endswith((" ", "\n")):
            self._append(" ")
        self._append(normalized)

    def _newline(self) -> None:
        if self._parts and not self._parts[-1].endswith("\n"):
            self._append("\n")

    @property
    def canonical_text(self) -> str:
        return "".join(self._parts)

    def _continues_line(self, index: int, tag: str) -> bool:
        """Whether this open element is a block with this tag that stands inside a line."""
        element = self._open[index] if index >= 0 else None
        if element is None or element.tag != tag or not element.style.inline:
            return False
        return not self._breaks(index)

    def _around(self, index: int) -> int:
        """Where the element around this one is, past those that ended early, or -1."""
        passed, at = [], index - 1
        while at >= 0 and not self._open[at].tag:
            passed.append(at)
            at = self._open[at].around
        for each in passed:  # They never open again, so that the next search is short.
            self._open[each].around = at
        return at

    def _breaks(self, index: int) -> bool:
        """Whether a style makes this open element a block that ends the passage."""
        style = self._open[index].style
        around = self._around(index)
        spread = around >= 0 and self._open[around].style.spreads and not style.contents
        if self._open[index].unboxed or not (style.breaks or spread):
            return False
        # Filers set the marker of a list item next to its text this way.
        start = self._pos if self._run_start is None else self._run_start
        near = ""
        if 0 < self._pos - start < 13:  # A part may be long, or no more than a space.
            near = "".join(part[-12:] for part in self._parts[-12:])[start - self._pos :]
        return _LIST_MARKER.fullmatch(near) is None

    def _end_run(self, end: int) -> None:
        """Make the text from the last block boundary to this one a passage.

        Page numbers, rules and lone markers have no letter and are left out.
        """
        if self._heading_start is not None:
            if end > (self._heading_ends[-1] if self._heading_ends else self._heading_start):
                self._heading_ends.append(end)
        start, self._run_start = self._run_start, None
        if start is not None and self._run_has_letter:
            self.paragraph_ranges.append((start, end))
            self._run_starts.add(start)
        self._run_has_letter = False

    def _note_overlap(self, data: str, raw: str, around: _OpenElement | None) -> None:
        """Doubt the text of a box or a line that is too low for it, with what may lie over it.

        That ends once as many lines of the usual height follow as it may have itself.
        """
        low = around is not None and (around.low or around.thin)
        self._low_holds |= low
        starts, self._starts_line = self._starts_line, False
        surely, self._surely_starts_line = self._surely_starts_line, False
        self._text_at = self._pos
        if self._low_from is not None and (starts or not low):
            solid = surely and not (low or self._table_stack or self._floats_at)
            solid = solid and not (around and around.beside)
            if solid and self._lines_over >= self._low_lines:
                self._doubtful_ranges.append((self._low_from, self._pos))
                self._low_from = None
            else:
                self._lies_under = True
                if solid:
                    left, font = self._changed[-1][1:3] if self._changed else (1.0, 1.0)
                    # A line of its own height that is not too low has at least 0.4 of the usual.
                    share = 0.4 if around and around.rough else 1
                    self._lines_over += min(left * font, 1) * share
        if around and around.thin and not around.low:
            keeps = around.white_space in ("pre", "pre-wrap", "break-spaces")
            # Inline markup can split a word or surround a collapsed separator.
            gap = not starts and (self._line_gap or raw[0].isspace())
            self._line_gap = raw[-1].isspace()
            # Those inside the text are no letters, so that they need no look here.
            breaks = self._soft_break or not _SOFT_BREAKS.isdisjoint(raw[: raw.index(data[0])])
            self._soft_break = not _SOFT_BREAKS.isdisjoint(raw[raw.rindex(data[-1]) :])
            self._one_word = (
                (starts or self._one_word)
                and not (gap or (breaks and not starts))
                and data.isascii()
                and data.isalnum()
                and not any(around.splits.values())
            )
            length = (
                (len(data if keeps else " ".join(data.split())) + gap) * _LETTER * around.letter
            )
            self._line_length = length + (0 if starts else self._line_length)
            if starts or self._low_from is None:
                self._note_low(self._pos, 1)
            kept = around.white_space not in ("normal", "nowrap", "initial") and "\n" in data
            wraps = not self._one_word and around.white_space not in ("nowrap", "pre")
            if kept or (wraps and self._line_length > around.text_width):
                self._lies_under = True

    def _note_low(self, start: int, lines: int) -> None:
        """Note text that is higher than its box or line. What follows may lie over it."""
        if self._low_from is None:
            self._low_from, self._low_lines, self._lies_under = start, 0, False
        self._low_from, self._lines_over = min(self._low_from, start), 0
        self._low_lines += math.inf if self._low_is_rough or self._table_stack else lines

    def _open_element(self, tag: str, attrs: Mapping[str, str | None]) -> None:
        # A tag inside a <template> does not end an element outside it.
        unseen = max(map(self._innermost, _UNSEEN_TAGS))
        template = self._innermost("template")
        if (
            self._reads_tags_as_text()
            or (tag in ("html", "body") and template >= 0)
            or (tag in _TABLE_PARTS and max(template, self._innermost("table")) < 0)
            or (tag == "form" and self._form is not None and template < 0)
        ):
            return  # A browser ignores it.
        ends_drawing = tag in _ENDS_DRAWING or (
            tag == "font" and not attrs.keys().isdisjoint(("color", "face", "size"))
        )
        while ends_drawing and self._in_drawing():
            self._close_from(max(self._innermost("svg"), self._innermost("math")))
        template = self._innermost("template")  # That may have ended one.
        self._note_frames(tag, attrs)
        # Other rules tell what these show and what ends them. No filing seen has one.
        if template < 0 or self._open[template].shadow:
            self._root.doubtful |= tag in ("math", "select", "svg")
        in_table = self._innermost("table") > max(
            unseen, *map(self._innermost, ("caption", *_CELLS))
        )
        if tag == "form" and in_table:
            if template < 0:
                self._form = -1
            return  # It ends at once, and nothing else does.
        # By the older rules, a table stays inside the paragraph.
        ends_paragraph = tag in _ENDS_PARAGRAPH and (tag != "table" or self._doctype)
        if ends_paragraph and self._innermost("p") > unseen:
            self._close_element("p")
        # Only an item that no other block separates from the new one ends here.
        bound = self._bounds_at[-1] if self._bounds_at else -1
        if bound > unseen and self._open[bound].tag in _ENDS_ITEM.get(tag, ()):
            self._close_from(bound)
        if tag in _HEADING_LEVELS and self._open and self._open[-1].tag in _HEADING_LEVELS:
            self._close_from(len(self._open) - 1)
        if tag in ("rb", "rp", "rt", "rtc") and self._innermost("ruby") > max(
            unseen, *map(self._innermost, ("math", "svg", "table", *_SCOPES))
        ):
            ends = (*_ENDS_RUBY_PART, "rtc") if tag in ("rb", "rtc") else _ENDS_RUBY_PART
            while self._open[-1].tag in ends:
                self._close_from(len(self._open) - 1)
        if tag not in _HEAD_TAGS:
            self._end_head()
        if tag == "table" and in_table:
            self._close_from(self._innermost("table"))  # Only a cell or caption holds one.
            while len(self._table_stack) > len(self._open_at["table"]):
                self.tables.append(self._table_stack.pop())
        table = max(unseen, self._innermost("table"))
        group = self._innermost("colgroup") if tag == "col" else -1
        in_gone = group > table and self._open[group].style.gone
        drawn = self._in_drawing()  # There, these names mean nothing.
        for name in () if drawn else _ENDS_TABLE_PART.get(tag, ()):
            if self._innermost(name) > table:
                self._close_from(self._innermost(name))
        if tag in ("col", *_TABLE_PARTS) and not drawn:
            # A browser puts anything else that is open there in front of the table.
            holders = [self._innermost("table")]
            if tag in ("tr", *_CELLS):
                holders += map(self._innermost, _ROW_GROUPS)
            if tag in _CELLS:
                holders.append(self._innermost("tr"))
            held = max(unseen, *map(self._innermost, ("caption", *_CELLS)))
            if held < holders[0] and max(holders) + 1 < len(self._open):
                self._close_from(max(holders) + 1, implied=True)
        here = self._around(len(self._open))
        if not drawn and here >= 0 and self._open[here].limited_at >= 0:
            padding = 0.0
            if tag in _CELLS:
                padding = self._open[self._innermost("table")].cell_padding
            css = _asked_for(tag, attrs, padding)
            if tag in _CELLS and not ("nowrap" in attrs or _told_width(attrs)):
                css += self._width_of_columns(attrs)
            if css:
                attrs = {**attrs, "style": css + (attrs.get("style") or "")}
        if in_table and tag in ("col", "colgroup"):
            style = _style(
                tag,
                attrs,
                self._variables,
                set_around=functools.partial(self._is_set_around, tag),
                unitless=not self._doctype,
            )
            opens = not self._slashed  # Or else it opens again.
            if self._open[table].limited_at >= 0 and not style.gone and opens:
                self._note_columns(self._open[table], tag, attrs, style, group > table)
            # A column paints if its table shows, whatever its own visibility or opacity.
            paints = not (self._inert_at or style.gone or in_gone)
            paints = paints and self._visibility() == "visible"
            paints = paints and (style.paints or (style.papers or {None}) != {None})
            if self._floats_at and paints:
                self._open[self._floats_at[-1]].covers = True
            if style.folds:
                # Which cells it hides is not worked out, so that the whole table is left out.
                style = self._open[table].style
                style.left_out, style.hidden_by = True, style.hidden_by or "style"
        # A void tag never closes, and </body> does not close what is still open.
        if tag in _VOID_TAGS:
            # It may cover text.
            shown = tag != "input" or (attrs.get("type") or "").lower() != "hidden"
            paints = tag == "hr" and ("color" in attrs or "noshade" in attrs)
            styled = tag in ("hr", "img", "input") and shown and "style" in attrs
            positioned = tag == "embed" or paints or styled
            here = self._around(len(self._open))
            rule = tag == "hr" and here >= 0 and self._open[here].limited_at >= 0
            positioned |= rule
            image = tag in ("img", "embed") or (
                tag == "input" and (attrs.get("type") or "").lower() == "image"
            )
            line_part = shown and (image or tag in ("br", "input", "wbr")) and here >= 0
            clipped = (
                line_part and self._open[here].limited_at >= 0 and not self._open[here].unboxed
            )
            # Direct flex and grid items are boxes, including unstyled images.
            layout_image = (
                clipped
                and image
                and (
                    self._laid_by(self._open[here]).style.grid
                    or self._laid_by(self._open[here]).style.axis.startswith(("column", "row"))
                )
            )
            positioned |= layout_image
            void_style = None
            if positioned or (clipped and "style" in attrs):
                void_style = _style(
                    tag,
                    attrs,
                    self._variables,
                    set_around=functools.partial(self._is_set_around, tag),
                    unitless=not self._doctype,
                )
            gone = "hidden" in attrs and (attrs["hidden"] or "").lower() != "until-found"
            if void_style is not None:
                gone = void_style.unboxed or void_style.contents
            if clipped and not gone:
                holder = self._open[here]
                host = self._laid_by(holder)
                if host.run is not None:
                    self._stand_between(host)
                    if tag == "wbr":
                        self._line_high = max(self._line_high, holder.strut)
                if void_style is not None:
                    page = self._open_at["html"]
                    page_font = self._open[page[0]].font_pixels if page else 16
                    own_font = _line_font(void_style.line_size, holder.font_pixels, page_font)
                    void_style.settle(holder.style, own_font, page_font)
                if tag not in ("br", "wbr") or holder.strut >= 2 * holder.available:
                    self._check_line(holder)
                if tag == "br":
                    holder.widest = max(holder.widest, self._line_used)
                    self._line_high = self._line_high or holder.strut
                    self._end_line()
                    self._margin = 0
                    side = (attrs.get("clear") or "").strip().lower()
                    side = "both" if side == "all" else side
                    if side not in ("both", "left", "right"):
                        side = ""
                    if void_style and void_style.clears:
                        side = void_style.clears
                    self._note_far(holder, self._floats.below(side) - self._down)
                    self._down = max(self._down, self._floats.below(side))
                elif tag == "wbr":
                    self._broken, self._soft_break = self._line_used, True
                elif not (void_style and void_style.detached):
                    if layout_image and void_style is not None:
                        if self._laid_by(holder).style.wraps and "" not in void_style.widths:
                            if width := _told_width(attrs):
                                void_style.widths[""] = width
                        # The ordinary box path below adds its margins and edges.
                        high = self._picture_height(tag, attrs, void_style, holder)
                        box = self._open[holder.limited_at]
                        box.tall |= box.available < 2 * high < 2e6 or self._sinks(box, high, high)
                        margins = self._margins_of(void_style, holder)
                        high -= sum(self._edges_of(void_style, holder))
                        void_style.reach = high - sum(far or 0 for far in margins)
                    else:
                        self._place_picture(tag, attrs, void_style, holder)
            if positioned and void_style is not None:
                if rule:
                    size = (attrs.get("size") or "").strip()
                    if not void_style.fixed and size.isascii() and size.isdigit():
                        least = min(float(size), 1e6) - void_style.edges[2]
                        void_style.reach = max(void_style.reach, least)
                    # The default rule has a half-em margin on either side of its border.
                    gap = self._open[here].font_pixels / 2
                    top, bottom = void_style.margins
                    void_style.margins = top if top is not None else gap, (
                        bottom if bottom is not None else gap
                    )
                apart = void_style.starts_line and void_style.box and not void_style.unboxed
                if rule and apart and not (void_style.floated or void_style.detached):
                    self._open[self._open[here].block_at].ruled_at = self._pos
                line, floats = self._line(), self._floats
                self._push(tag, void_style, frozenset(attrs.items()))
                self._close_from(len(self._open) - 1)
                if clipped and not layout_image:  # Its height and float count already.
                    self._go_on(line)
                    self._floats = floats
        else:
            repeated = tag in self._root_attrs and bool(self._open_at[tag])
            if tag in self._root_attrs:
                # Such a tag adds only the attributes that no earlier one has set.
                attrs = {k: v for k, v in attrs.items() if k not in self._root_attrs[tag]}
                self._root_attrs[tag].update(attrs)
            style = _style(
                tag,
                attrs,
                self._variables,
                set_around=functools.partial(self._is_set_around, tag),
                unitless=not self._doctype,
            )
            # A display override may show these in HTML, but not inside an SVG drawing.
            if (
                drawn
                and tag in ("title", "script", "style")
                and self._innermost("svg") > self._innermost("math")
            ):
                style.unseen = True
            if tag == "body":
                # Even in a line it colors the whole page, unless <html> has a color.
                html = self._innermost("html")
                plain = html < 0 or (self._open[html].style.papers or {None}) == {None}
                style.box = style.box or (plain and not style.contents)
                self._links |= {
                    name: _html_color(color) for name in self._links if (color := attrs.get(name))
                }
            elif tag == "a" and "href" in attrs and (style.inks is None or None in style.inks):
                style.inks = (style.inks or frozenset()) | set(self._links.values())
            if tag in ("html", "body"):
                if not attrs.keys().isdisjoint(("hidden", "style")):
                    # An earlier tag may have set the other one, which counts too.
                    merged = self._root_attrs[tag]
                    if len(merged) > len(attrs):
                        whole = _style(
                            tag,
                            merged,
                            self._variables,
                            set_around=functools.partial(self._is_set_around, tag),
                            unitless=not self._doctype,
                        )
                    else:
                        whole = style
                    was_hidden = self._root_hidden_by.pop(tag, None) is not None
                    if whole.left_out:
                        self._root_hidden_by[tag] = whole.hidden_by
                    self._root.doubtful |= was_hidden and not whole.left_out
                    style.left_out = False  # This is told for the whole page at its end.
                self._count_variables(style, 1)  # Those of a second tag count to the end too.
                self._root.doubtful |= style.doubtful
                self._root_colored |= not (
                    (style.inks or set()) <= {_BLACK} and (style.papers or set()) <= {_WHITE}
                )
                # Sizes in units of the root are then zero too.
                self._root.doubtful |= tag == "html" and style.size == "zero"
                roots = len(self._open_at["html"]) + len(self._open_at["body"])
                late = len(self._open) > roots or (tag == "html" and bool(self._open_at["body"]))
                if repeated or late:
                    # A late tag adds to the root and shows nothing that is hidden here.
                    self._root.doubtful |= style.visibility == "hidden" or style.size == "zero"
                    self._root.doubtful |= (
                        style.clips or style.tiny or max(style.squeeze or (0,)) > 0
                    )
                    self._root_left *= style.shrink * min(style.font, 1)
                    self._root_left *= 1 if style.ink is None else style.ink
                    self._root.doubtful |= self._root_left < 0.5 or style.turns
                    self._root_zoomed |= style.zooms
                    # It enlarges the moves of what is above it too.
                    self._root.doubtful |= style.zooms and self._has_moved
                    self._root.doubtful |= style.moved + style.lifted + (style.indent or 0) < 0
                    # Filers often set the colors that a browser starts with. They change
                    # nothing unless an earlier tag set others.
                    colors = filter(None, map(attrs.get, self._links))
                    linked = set(map(_html_color, colors))
                    self._root.doubtful |= _alike(linked, self._link_papers)
                    self._root.doubtful |= bool(style.inks or style.papers) and self._root_colored
                    style = (
                        _Style() if late else _Style(visibility=style.visibility, size=style.size)
                    )
            elif tag == "table" and style.size is None and not self._doctype:
                style.size = "own"  # Without a doctype, a table does not inherit the font size.
            elif tag == "button" and style.size is None:
                style.size = "own"
            elif tag in ("tr", *_ROW_GROUPS):
                # A collapsed row or row group does not even show its visible cells.
                around = self._visibility()
                implied = tag == "tr" and self._open and self._open[-1].tag == "table"
                if (style.visibility or around) == "collapse" or (implied and around == "collapse"):
                    style.left_out = True
                    style.hidden_by = style.hidden_by or "style"
            if tag in ("a", "button", "nobr"):  # None holds another.
                self._close_element(tag)
            if tag in _REOPENS or (tag not in _BLOCKS and tag not in _UNSEEN_TAGS):
                self._reopen()
            if tag == "form" and template < 0:
                self._form = len(self._open)
            self._push(tag, style, frozenset(attrs.items()))
            if tag in _CELLS and self._open[-1].limited_at >= 0:
                if not (self._open[-1].unboxed or self._open[-1].before):
                    self._take_columns(attrs)
            if tag == "table" and self._open[-1].limited_at >= 0 and not self._open[-1].unboxed:
                self._open[-1].cell_padding = _pixels_of(attrs, "cellpadding")
                # About as much as usual counts with each row.
                self._open[-1].cell_gap = 0 if style.cells_join else max(style.cells_apart - 2, 0)
                self._down += self._open[-1].cell_gap
            if tag == "template":
                self._start_shadow(attrs)
            elif tag == "slot" and template >= 0:
                # Only the first with a name shows what the element around holds for it.
                name, shown = attrs.get("name") or "", not self._open[-1].unshown
                root = self._open[self._innermost("template")]
                if shown and name not in root.places:
                    root.shown.append(name)
                root.places.setdefault(name, shown)
                # What it holds itself shows only if nothing is there for it.
                self._open[-1].unshown = True
            self._track_visibility()

    def _waiting(self) -> list[_OpenElement]:
        """Take the unclosed formatting elements that belong here, the latest first."""
        marker = max(map(self._innermost, _MARKERS)) if self._unclosed else -1
        waiting = []
        while self._unclosed and self._unclosed[-1][0] == marker:
            waiting.append(self._unclosed.pop()[1])
        return waiting

    def _wait(self, elements: list[_OpenElement]) -> None:
        """Keep these for the next text. A browser keeps three at most that are alike."""
        marker = max(map(self._innermost, _MARKERS))
        kept: list[_OpenElement] = []
        alike: defaultdict[object, int] = defaultdict(int)
        known: dict[object, frozenset[tuple[str, str | None]]] = {}
        for element in elements:
            # Equal ones become the same, so that to compare them next time takes no time.
            element.attrs = known.setdefault(element.attrs, element.attrs)
            alike[element.tag, element.attrs] += 1
            if alike[element.tag, element.attrs] <= 3:
                kept.append(element)
        if len(kept) > _MAX_UNCLOSED:
            self._root.doubtful = True
            del kept[_MAX_UNCLOSED:]
        self._unclosed += [(marker, element) for element in reversed(kept)]

    def _reopen(self) -> None:
        if self._unclosed and self._innermost("table") <= max(map(self._innermost, _MARKERS)):
            for element in reversed(self._waiting()):
                self._push(element.tag, element.style, element.attrs, element)
            self._track_visibility()

    def _is_set_around(self, tag: str, name: str) -> bool:
        """Whether what is around this tag may set a variable."""
        if name in self._set_around:
            return True
        if len(self._large_sets) > _MAX_UNCLOSED:
            return name in self._variables
        if any(name in names for names in self._large_sets.values()):
            return True
        if not self._unclosed or (tag in _BLOCKS and tag not in _REOPENS):
            return False
        # Those that ended with a block are opened again around this one.
        marker = self._unclosed[-1][0]
        waiting = itertools.takewhile(lambda held: held[0] == marker, reversed(self._unclosed))
        # A link takes the place of one that waits.
        return any(
            name in element.style.sets for _, element in waiting if not tag == element.tag == "a"
        )

    def _count_variables(self, style: _Style, step: int) -> None:
        # A formatting tag can open again in every block. Keep large sets by
        # reference so we never recount all their names on each open and close.
        if len(style.sets) > _MAX_VARIABLES:
            if step > 0:
                self._large_sets[id(style.sets)] = style.sets
            else:
                del self._large_sets[id(style.sets)]
            return
        for name in style.sets:
            self._set_around[name] = self._set_around.get(name, 0) + step
            if not self._set_around[name]:
                del self._set_around[name]

    def _layout_hosts(self, index: int, outside: _OpenElement | None) -> None:
        element = self._open[index]
        style = element.style
        outer = outside.lays_at if outside and style.contents else -1
        element.lays_at = index if style.lays else outer
        placed = style.box or (outside is not None and outside.lays_at >= 0 and not style.contents)
        element.clip_at = index if style.cuts and placed else outside.clip_at if outside else -1

    def _inherit_text_style(
        self, element: _OpenElement, outside: _OpenElement | None, in_box: bool
    ) -> None:
        """Inherit from the live parent, including after an early formatting end."""
        tag, style = element.tag, element.style
        host = outside if outside is not None else _OpenElement(tag, 0, _Style())
        element.unshown = (host.unshown and not host.shadow) or (
            element.replaced
            or style.left_out
            or style.unseen
            or style.size == "zero"
            or style.visibility in ("hidden", "collapse")
        )
        # A line is as high as the block around it asks for, or higher.
        thin = style.thin if style.box or not style.thin else None
        element.thin = host.thin if thin is None else thin
        element.symbols = host.symbols if style.symbols is None else style.symbols
        element.line_up = host.line_up if style.line_up is None else style.line_up
        if element.line_up:  # A line that this element draws may cover its text.
            lined_tag = tag in _LINED_TAGS or element.links
            element.boxed |= lined_tag if style.line_drawn is None else style.line_drawn
        element.low = host.low or (style.low and style.box)
        inset = 80 * (tag in _INSET_TAGS and host.limited_at < 0)  # Or its style has it.
        element.inset = host.inset + style.inset + inset
        element.rough = (
            host.rough
            or style.rough
            or tag not in _PLAIN_TAGS
            or element.inset > 200  # Its text may take more lines than usual.
        )
        element.white_space = _wrapping(
            style.white_space or host.white_space, style.wraps_by, host.white_space
        )
        element.splits = {**host.splits, **style.splits} if style.splits else host.splits
        letter = max(style.scale[0], style.scale[1] * host.letter) or host.letter
        if tag in ("big", *_HEADING_LEVELS) or (element.sized and style.size is None):
            letter *= 3  # Its own size is not looked up.
        element.letter = letter = min(letter, 100)
        # Set the font before _enter_box resolves the default top margin.
        page = self._open_at["html"]
        root = (
            self._open[page[0]].font_pixels if page and self._open[page[0]] is not element else 16
        )
        size = style.line_size
        if not size and style.size is None and tag in _HEADING_METRICS:
            size = _HEADING_METRICS[tag][0]
        element.font_pixels = _line_font(size, host.font_pixels, root)
        if tag == "table" and style.size == "own" and not size:
            element.font_pixels = 16  # Without a doctype, it starts over with the usual size.
        style.settle(host.style, element.font_pixels, root)
        if tag == "table":  # Its own attribute goes before what is around it.
            if style.cell_gap is None:
                told_gap = _told_width(dict(element.attrs), "cellspacing") or "2"
                style.cells_apart = min(float(told_gap.rstrip("%px")), 1e6)
            style.cells_join &= style.joined is not None
        line_width = host.text_width
        if host.span_width is not None:
            if style.spans_columns:
                line_width = host.span_width
            styles = (dict(element.attrs).get("style") or "").lower().split(";")
            names = (declaration.partition(":")[0].strip() for declaration in styles)
            if tag in _PLAIN_TAGS and all(map(_LETS_SPAN.fullmatch, names)):
                element.span_width = host.span_width
        element.line_width = line_width
        if in_box:
            sides = style.inset
            if tag in _SIDE_SPACE and host.limited_at >= 0:
                sides = self._beyond(style, host)
            usual = _bounded_width(style, line_width, letter, max(line_width - sides, 0))
            in_row = self._laid_by(host).style.axis.startswith("row")
            stays = in_row and style.stays and not style.detached
            if in_row and len(style.bases) > _MAX_BASES and not element.unboxed:
                element.boxed = True
                # In a box that clips, it may move what comes after it too.
                self._root.doubtful |= host.limited_at >= 0
            if style.bases and not style.grows and in_row:
                starts = _start_widths(style, line_width, letter, usual, usual, 200)
                usual = max(min(*starts, 1e6 if stays else line_width), 1)
            cell = tag in _CELLS or style.table_part == "table-cell"
            if cell or (in_row and not stays):  # It shrinks to the room that there is.
                usual = min(usual, line_width or 200)
                least = _SIZE.fullmatch(style.widths.get("min-", ""))
                if least and least[2] in _ABSOLUTE_UNITS and not style.border_box:
                    usual = max(usual, _offset(least[0], False))
            # The text of one that has no width of its own stands in one line.
            element.spreads = stays and not style.widths
            element.spreads &= all(basis in ("auto", "content", "initial") for basis in style.bases)
            sizes = [_SIZE.fullmatch(width) for width in style.widths.values()]
            told = "" in style.widths and all(
                size and (size[2] in _ABSOLUTE_UNITS or not size[2]) for size in sizes
            )
            element.line_width = min(usual, 1e6 if told else max(800, line_width))
            if style.text_columns and not style.lays:
                element.span_width = element.line_width
                count, measure, normal = style.text_columns
                gap, unit = style.column_gap
                if normal:
                    gap = element.font_pixels
                elif unit == _SHARE:
                    gap *= element.line_width / 1000
                room = element.line_width + gap
                if measure:
                    width = _line_width(
                        measure, element.line_width, letter, unknown=_offset(measure, False)
                    )
                    count = min(count, max(1, room // (max(1, width) + gap)))
                # At less than a short word per column, the words may overlap.
                if count > 1:
                    element.column_width = max(0, room / count - gap)
                    element.boxed |= element.column_width < 2 * element.font_pixels
        if tag in _PLAIN_TAGS and tag != "table" and not (style.detached or host.style.grid):
            narrowed = style.widths or style.bases or style.cuts or style.beyond[_SHARE]
            element.spreads |= host.spreads and not (narrowed or style.bends)
        # Some boxes get wider for their longest word, and so do the usual ones in them.
        table = self._innermost("table") if style.stretches and tag in _CELLS else -1
        element.stretches = (
            style.stretches and not (table >= 0 and self._open[table].style.rigid)
        ) or (host.stretches and not (style.widths or style.bases or style.cuts))
        # In a box in a line, what starts a line does so only there.
        own_line = style.box and not style.starts_line
        own_line = own_line and (not style.alone or tag in ("button", "marquee"))
        element.beside = (
            host.beside or style.lays or style.floats or style.inline or bool(self._floats_at)
        ) or (own_line and tag not in ("body", "html"))
        if element.low or element.thin:
            within = (host.low or host.thin) and (self._low_is_rough or tag not in _INLINE_TAGS)
            in_line = style.inset > 0 and not style.box  # It makes the line longer.
            self._low_is_rough = element.rough or style.padded or within or in_line
        element.starts_line = (
            style.box and style.starts_line and not (element.beside or element.unshown)
        )

    def _set_room(self, index: int, outside: _OpenElement | None, lays_at: int) -> None:
        """Tell how much room the boxes around its text have, also after an early end."""
        element = self._open[index]
        style = element.style
        in_box = style.box or lays_at >= 0
        # An item may be as low as the box that lays it out.
        tied = not in_box or style.tied or (lays_at >= 0 and style.height is None)
        if tied and in_box and not style.tied:  # Not if its alignment lets it keep its height.
            laid_by = self._open[lays_at].style
            if laid_by.axis.startswith("row") or "grid" in laid_by.axis:
                aligned = style if style.alone_aligned else laid_by
                own = "align-self" if style.alone_aligned else "align-items"
                tied = own not in aligned.loose
        element.short = (in_box and style.short) or (tied and outside is not None and outside.short)
        element.narrow = (in_box and style.narrow) or (
            outside is not None and outside.narrow and not (in_box and style.wide)
        )
        element.narrows = element.narrow or (
            outside is not None and outside.narrows and not style.anchors
        )
        around_it = outside.height if outside is not None else None
        element.height = style.height if in_box else around_it
        if lays_at >= 0 and style.height is None:
            element.height = 1000  # The box around it may stretch it.
        element.boxed |= (style.lifts and element.short) or self._goes_out(style, outside, lays_at)
        element.boxed |= lays_at >= 0 and style.ordered
        # One that is cut off only at its sides may still reach below a box around it that clips.
        cut_low = style.cuts_low or (style.cuts and element.limited_at not in (-1, index))
        if cut_low and (lays_at >= 0 or (outside is not None and outside.beside)):
            # A share may be lower than its text, if that tells what it is a share of.
            is_told = outside is not None and outside.style.fixed and outside.shared is not None
            if lays_at >= 0 and self._open[lays_at].style.grid:
                is_told = self._row_at(element, lays_at) is not None
            element.boxed |= not is_told and any(share and far < 1 for far, share in style.highs)
        # In a line, one with a place of its own may stand before what comes first.
        if lays_at >= 0 and self._open[lays_at].style.grid and style.placed:
            element.boxed |= outside is None or not outside.style.spreads
        self._limit_height(index, outside, lays_at, tied)
        self._set_lines(index, outside, lays_at)

    def _row_at(self, element: _OpenElement, lays_at: int) -> float | None:
        """How high the row of a grid is that an item stands in, if that is told."""
        host = self._open[lays_at].style if lays_at >= 0 else None
        if host is None or not host.grid or host.row is None:
            return None
        return element.row[1] if element.row[0] else host.row

    def _limit_height(
        self, index: int, outside: _OpenElement | None, lays_at: int, tied: bool
    ) -> None:
        """Tell where a box that clips may do so. Without a height of its own it grows."""
        element = self._open[index]
        style = element.style
        element.definite = outside.definite if outside is not None else None
        around = element.shared = outside.shared if outside is not None else None
        element.limited_at = outside.limited_at if outside is not None else -1
        element.available = outside.available if outside is not None else math.inf
        if not (style.box or lays_at >= 0):
            return
        holds_edges = style.border_box
        row = self._row_at(element, lays_at)
        around = around if row is None else row
        told = around is not None or not any(share for _, share in style.highs)
        untold = self._doctype or (outside is not None and outside.style.lays)
        # On a page that is a thousand pixels high, if it is not known what it is a share of.
        page = around if around is not None else 1000
        highs = [far * page if share else far for far, share in style.highs]
        if not told and untold:  # Then it is none, but for pages as old as most filings.
            highs = [far for far, share in style.highs if not share]
            told = style.fixed and not style.highs[0][1]
        if not highs and tied and lays_at >= 0:
            # The box that lays it out may stretch it or shrink it to its own height.
            host = self._open[lays_at]
            in_column = host.style.axis.startswith("column")
            grows = style.stiff if in_column else host.style.wraps
            high = host.definite if host.style.row is None and not grows else host.style.row
            if element.row[0] and host.style.row is not None:
                high = element.row[1]
            if in_column and style.basis < (high or math.inf):
                highs = [style.basis]
            elif high is not None:
                highs, holds_edges = [high], True
        if not highs and style.row is not None:
            highs = [style.rows_high or style.row]
        element.definite = element.shared = None
        if not highs:
            return
        above, below, borders = self._edges_of(style, outside)
        content = max(min(highs), style.floor)
        if holds_edges:
            content = max(content - above - below - borders, 0)
        if told:
            element.definite = content
            # One that is laid out may be stretched up to its limit.
            stands = style.fixed or not style.highs or lays_at >= 0
            element.shared = content if stands else None
        # A box that does not clip is a limit only where the one that does shrinks around it.
        clip = element.clip_at
        limits = clip == index or (element.limited_at < clip and self._open[clip].definite is None)
        room = element.available
        laid_by = self._open[lays_at].style if lays_at >= 0 else None
        below_rows = laid_by is not None and laid_by.grid and laid_by.row is not None
        filled = element.limited_at >= 0 and (
            below_rows or self._open[element.limited_at].tall  # Rows above take room too.
        )
        if filled:
            room -= self._down - self._open[element.limited_at].began
        if limits and content + below <= room:
            element.limited_at, element.available = index, content + below
        # Its text starts at the edge that clips it.
        element.boxed |= style.cuts and style.border_box and content + below < 3

    def _set_lines(self, index: int, outside: _OpenElement | None, lays_at: int) -> None:
        """Tell how high the lines of an element are."""
        element = self._open[index]
        style = element.style
        host = outside if outside is not None else _OpenElement("", 0, _Style())
        page = self._open_at["html"]
        root = self._open[page[0]].font_pixels if page and page[0] < index else 16
        font = element.font_pixels
        element.line, element.spacing = host.line, host.spacing
        if size := _SIZE.fullmatch(style.line_height):
            units = {"em": font, "%": font / 100, "rem": root}
            factor = units.get(size[2], _PIXELS.get(size[2], math.inf))
            element.line = float(size[1]) * factor
            element.spacing = float(size[1]) if size[2] == "" else 0
        elif "(" in style.line_height:
            element.line, element.spacing = math.inf, 0
        elif style.line_height not in ("", *_INHERITS):
            element.line = element.spacing = 0
        if element.spacing:
            element.line = element.spacing * font
        if math.isnan(element.line):  # None of an unknown unit.
            element.line = 0
        # Without a height of their own, lines are a little higher than their letters.
        strut = min(element.line or 1.2 * font, 1e6)
        starts = style.starts_line or (element.tag in _BLOCKS and not style.inline)
        starts = (style.box and starts) or element.limited_at == index
        if outside is None or lays_at >= 0 or starts:
            element.block_at, element.strut = index, strut
        else:  # A line is as high as the block around it asks for, or higher.
            element.block_at, element.strut = host.block_at, max(strut, host.strut)

    def _edges_of(self, style: _Style, outside: _OpenElement | None) -> tuple[float, float, float]:
        """How high the padding is above and below what a box holds, and its borders."""
        above, below, borders = style.edges
        scales, units = self._scales(style, outside), style.edge_units
        return above * scales[units[0]], below * scales[units[1]], borders

    @staticmethod
    def _scales(style: _Style, outside: _OpenElement | None) -> tuple[float, ...]:
        """What to multiply sizes by that are told in pixels, or in one of _UNITS_OF.

        They were read as on a page a thousand pixels wide with letters of the usual size.
        """
        width = outside.line_width if outside is not None else 800
        return 1, width / 1000, style.em / 16, style.rem / 16

    def _beyond(self, style: _Style, outside: _OpenElement | None) -> float:
        """How wide the margins and edges at the sides of a box are."""
        return float(sum(map(operator.mul, style.beyond, self._scales(style, outside))))

    def _row_of(self, style: _Style, host: _OpenElement) -> tuple[bool, float | None]:
        """Whether it is known in which row of a grid the next element is, and its height."""
        # A grid gives an inline child a cell of its own too.
        if style.detached:
            return False, None  # It does not take up a grid cell.
        if style.contents or style.placed or style.cell or style.ordered:
            host.items = None
        if host.items is None or host.style.rows is None:
            return False, None
        rows, more, columns = host.style.rows
        row = host.items // columns
        host.items += 1
        high = rows[row] if row < len(rows) else more
        if high is not None and high < 0:
            high = -high * host.definite if host.definite is not None else 20
        return True, high

    def _line(self) -> _Line:
        return _Line(
            *(self._down, self._line_high, self._line_used, self._margin),
            *(self._breakable, self._clip_gap),
            start=self._line_start,
            sunk=self._sunk,
            broken=self._broken,
        )

    def _go_on(self, line: _Line) -> None:
        """Go on with a line that something interrupted."""
        self._down, self._line_high, self._line_used, self._margin = line[:4]
        self._breakable, self._clip_gap, self._line_start, self._sunk, self._broken = line[4:]

    def _end_line(self) -> None:
        self._down += self._line_high
        self._line_high = self._line_used = 0
        if self._sunk and self._line_start < self._pos:
            self._doubtful_ranges.append((self._line_start, self._pos))
        self._line_start, self._sunk, self._broken = self._pos, False, -1

    def _add_to_line(
        self,
        holder: _OpenElement,
        high: float,
        style: _Style | None,
        end: float | None = None,
    ) -> None:
        """Make a line as high as something in it. The text stands at the lower end of that.

        Or it stands where the last line in it ends.
        """
        box = self._open[holder.limited_at]
        far = high if end is None else end
        if self._doctype:  # The text around it takes up room even if there is none.
            self._line_high = max(self._line_high, holder.strut)
        if style and style.stands:
            far = high / 2 if style.stands == "middle" else 0
        self._line_high = max(self._line_high, high, far)
        # What takes up most of the box may leave no room for the usual text either.
        box.tall |= box.available < 2 * high < 2e6
        if self._sinks(box, high, far):
            box.tall = self._sunk = True

    def _sinks(self, box: _OpenElement, high: float, far: float) -> bool:
        """Whether something so high moves what is so far down in its line out of the box."""
        # It is not known how high some pictures are. Only a page has room for most of them.
        known = high < 1e6 or box.available < 600
        return known and self._down - box.began + far > box.available

    def _picture_across(
        self, attrs: Mapping[str, str | None], style: _Style | None, holder: _OpenElement
    ) -> float:
        """How wide a picture is, or 0 if nothing tells."""
        across = _told_width(attrs)
        width = _line_width(across, holder.line_width, holder.letter) if across else 0
        return (
            _bounded_width(style, holder.line_width, holder.letter, width)
            if style is not None and style.widths
            else width
        )

    def _most_width(self, attrs: Mapping[str, str | None], style: _Style, flexed: bool) -> float:
        """How wide a picture is at most in pixels, or 0 if nothing surely tells.

        A flex box may make it wider than it asks for, but not than it allows.
        """

        def pixels(value: str) -> float:
            size = _SIZE.fullmatch(value)
            told = size is not None and size[2] in ("", "px", "pt", "pc", "in", "cm", "mm", "q")
            return _offset(value, True) if told else 0

        widths = style.widths
        given = "" if "" in widths else _told_width(attrs)
        usual = "" if flexed else widths.get("", given)
        most = [pixels(value) for value in (usual, widths.get("max-", ""))]
        width = min((far for far in most if far > 0), default=0)
        least = widths.get("min-", "auto")
        if least in ("auto", "initial", "unset", "revert", "revert-layer"):
            return width
        # One that cannot be told may be wider.
        return max(width, pixels(least)) if pixels(least) else 0

    def _place_picture(
        self,
        tag: str,
        attrs: Mapping[str, str | None],
        style: _Style | None,
        holder: _OpenElement,
    ) -> None:
        """Tell how far down it goes on with a picture or a field in a line, or beside it."""
        high = self._picture_height(tag, attrs, style, holder)
        width = self._picture_across(attrs, style, holder)
        if style and style.starts_line:
            self._end_line()
            self._down = max(self._down, self._floats.below(style.clears))
            self._add_to_line(holder, high, style)
            self._end_line()
            self._margin = 0
            return
        if style and style.floated:
            if width:
                floats = self._stand_aside(width + self._beyond(style, holder), style, holder)
                self._floats = floats.ending(floats.start + high, style.side)
            else:
                self._line_high = max(self._line_high, high)
            return
        self._margin = 0  # The margins on either side no longer meet.
        if style:
            width += self._beyond(style, holder)
        gap = holder.font_pixels / 4 if self._clip_gap and self._line_used else 0
        self._clip_gap = False
        fits = self._line_used + gap + width <= holder.line_width
        wraps = holder.white_space not in ("nowrap", "pre") or self._broken >= 0
        if width and self._line_used and not fits and wraps:
            self._end_line()
        self._add_to_line(holder, high, style)
        self._line_used += width + (gap if self._line_used else 0)

    def _stand_aside(self, width: float, style: _Style, outside: _OpenElement) -> _Sides:
        """Where boxes at the side are with one more, but not yet where that ends.

        It stands beside those before it if there is room, or else below.
        """
        floats = self._floats
        top = max(self._down, floats.below(style.clears))
        if top >= floats.end:
            floats = floats._replace(start=top, end=top, used=0)
        elif top > self._down:
            floats = floats._replace(start=max(floats.start, top))
        if floats.used and floats.used + width > outside.line_width:
            floats = floats._replace(start=floats.end, used=0)
        return floats._replace(used=floats.used + width)

    def _picture_height(
        self,
        tag: str,
        attrs: Mapping[str, str | None],
        style: _Style | None,
        holder: _OpenElement,
    ) -> float:
        """How high a picture or a field makes its line, or a million if that is not known."""

        def pixels(value: str) -> float:
            size = _SIZE.fullmatch(value)
            if size is None or (size[2] == "%" and holder.shared is None):
                return 1e6
            if size[2] == "%":
                return min(float(size[1]) / 100 * (holder.shared or 0), 999_999)
            return min(_offset(value, True), 999_999)

        given = re.match(r"\s*([0-9]+(?:\.[0-9]+)?)(%?)", attrs.get("height") or "")
        high = pixels(given[1] + (given[2] or "px")) if given else 1e6
        field = tag == "input" and (attrs.get("type") or "").lower() != "image"
        if field:
            high = 22
        if style is None:
            return high
        if style.own_height and not (field and style.own_height == "auto"):
            high = pixels(style.own_height)
        untold = holder.shared is None and (self._doctype or holder.style.lays)
        automatic = style.own_height in ("", "auto") or (untold and style.own_height[-1] == "%")
        if (high >= 1e6 or field) and automatic:
            # Its width tells its height, if something tells its shape.
            flexed = self._laid_by(holder).style.axis.startswith(("column", "row"))
            flexed &= style.may_grow or any(basis != "auto" for basis in style.bases)
            across = self._most_width(attrs, style, flexed)
            if style.ratio and across:
                high = min(max(across / style.ratio, 22 * field), 999_999)
        if style.most_height:
            high = min(high, pixels(style.most_height))
        high, edges = max(high, style.reach), sum(self._edges_of(style, holder))
        if high >= 1e6:
            return high
        high = max(high, edges) if style.border_box else high + edges
        return min(high + sum(far or 0 for far in self._margins_of(style, holder)), 999_999)

    def _margins_of(
        self, style: _Style, outside: _OpenElement | None
    ) -> tuple[float | None, float | None]:
        scales, (top, bottom) = self._scales(style, outside), style.margins
        if style.table_part == "table-cell" and outside is not None and not outside.style.lays:
            return 0, 0
        return (
            None if top is None else top * scales[style.margin_units[0]],
            None if bottom is None else bottom * scales[style.margin_units[1]],
        )

    def _note_columns(
        self,
        table: _OpenElement,
        tag: str,
        attrs: Mapping[str, str | None],
        style: _Style,
        grouped: bool,
    ) -> None:
        """Note how wide a <col> or <colgroup> makes its columns."""
        columns = table.columns = table.columns or _Columns()
        told = style.widths.get("", "")
        if "" not in style.widths and "*" not in (attrs.get("width") or ""):
            told = _told_width(attrs)
        width = told if _SIZE.fullmatch(told) else ""
        if width and _line_width(width, 100, _LETTER) < 1:
            width = "1px"  # It is as narrow as its longest word.
        if tag == "colgroup":
            columns.first, columns.usual = len(columns.widths), width
        elif grouped:
            if columns.first >= 0:  # The columns in a group stand for it.
                del columns.widths[columns.first :]
                columns.first = -1
            width = width or ("" if "" in style.widths else columns.usual)
        room = _MAX_COLUMNS - len(columns.widths)
        columns.widths += [width] * min(_columns_of(attrs, "span"), room)
        told_width = table.style.widths.get("", "")
        if (
            room
            and table.style.fixes
            and (_SIZE.fullmatch(told_width) or _WIDE_SUM.fullmatch(told_width))
        ):
            sizes = [_SIZE.fullmatch(wide or "0px") for wide in columns.widths]
            if all(size and size[2] in _ABSOLUTE_UNITS for size in sizes):
                # Such a table gets as wide as its columns.
                wide = sum(_line_width(size[0], 0, _LETTER) for size in sizes if size)
                table.line_width = max(table.line_width, wide)

    def _width_of_columns(self, attrs: Mapping[str, str | None]) -> str:
        """The CSS for the width that its columns give a cell, if they tell."""
        table = self._open[self._innermost("table")]
        if (columns := table.columns) is None:
            return ""
        first = columns.following(table.rows)
        around = table.line_width or 200
        told = [
            _line_width(width, around, table.letter) if width else 0 for width in columns.widths
        ]
        after = first + _columns_of(attrs, "colspan")
        own = told[first:after]
        if own and all(own) and min(after, columns.most) <= len(told):
            # They become narrower if there is no room for all of them.
            return f"width:{sum(own) * min(around / sum(told), 1):.2f}px;"
        # It takes no more than what the others leave, or what its own columns tell.
        rest = sum(told) - sum(own)
        least = max(sum(own) * min(around / max(sum(told), 1), 1), 1)
        return f"width:{max(around - rest, least):.2f}px;" if rest else ""

    def _take_columns(self, attrs: Mapping[str, str | None]) -> None:
        """Note which columns a cell takes up."""
        table = self._open[self._innermost("table")]
        if (columns := table.columns) is None:
            return
        first = columns.following(table.rows)
        columns.most = max(columns.most, first + 1)
        columns.taken = first + _columns_of(attrs, "colspan")
        if (spans := _rows_of(attrs.items())) > 1:
            for column in range(first, min(columns.taken, _MAX_COLUMNS)):
                columns.held[column] = table.rows + spans - 1

    def _row_gap(self, host: _OpenElement) -> float:
        """How far the next row of a box is from the last one."""
        far, unit = host.style.row_gap
        if unit != _SHARE:
            return far
        if host.definite is not None:
            return far * host.definite / 1000
        # It moves what is in the box, by a share of a height that does not count it.
        host.extra += far
        return far

    def _note_far(self, holder: _OpenElement, far: float) -> None:
        """Note a space that moves most of what follows out of a box that limits its height."""
        if holder.limited_at >= 0:
            box = self._open[holder.limited_at]
            box.tall |= box.available < 2 * far

    def _default_margin(self, element: _OpenElement) -> float:
        if element.nested:
            return 0
        if element.tag in _HEADING_METRICS:
            return element.font_pixels * _HEADING_METRICS[element.tag][1]
        return element.font_pixels if element.tag in _SET_APART else 0

    def _part(self, far: float) -> None:
        """Set two boxes apart by a margin."""
        self._down += max(far - self._margin, 0)
        self._margin = max(far, self._margin)

    def _laid_by(self, holder: _OpenElement) -> _OpenElement:
        """The box that lays out what an element holds. It may have none of its own."""
        wraps = holder.style.contents and holder.lays_at >= 0
        return self._open[holder.lays_at] if wraps else holder

    def _is_apart(self, element: _OpenElement) -> bool:
        """Whether a box starts a line inside one that limits its height."""
        if element.limited_at < 0 or element.unboxed:
            return False
        style = element.style
        if style.contents:
            return False
        return (
            element.outer_line is not None
            or element.row_end is not None
            or style.table_part.startswith("table-")
            or style.starts_line
            or style.own_lines
            or (element.tag in _BLOCKS and not style.inline)
        )

    def _enter_box(self, element: _OpenElement, outside: _OpenElement | None) -> None:
        """Tell how far down an element starts what it holds."""
        lists = (self._open_at[tag] for tag in _LISTS if element.tag in _LISTS)
        element.nested = any(at and self._open[at[0]] is not element for at in lists)
        if outside is None or outside.limited_at < 0:
            self._go_on(_Line(start=self._pos))
            self._floats = _Sides()
        element.limited_at = outside.limited_at if outside is not None else -1
        boxed = not (element.unboxed or element.style.contents)
        if outside is not None and element.limited_at >= 0 and boxed:
            outside = self._laid_by(outside)
            style, host = element.style, outside.style
            sided = style.floated and not host.lays and "" in style.widths and element.line_width
            wrap_item = host.axis.startswith("row") and host.wraps
            if style.detached or sided or (style.inline_box and not host.lays) or wrap_item:
                # Lay out its contents separately, then return to the surrounding line.
                element.outer_line = self._line()
                down = self._down
                if sided:
                    width = element.line_width + self._beyond(style, outside)
                    element.float_at = self._stand_aside(width, style, outside)
                    down = element.float_at.start
                self._go_on(_Line(down, start=self._pos))
            elif host.axis.startswith("column") or (host.grid and not element.row[0]):
                # Without a known grid row, count the box rather than losing its height.
                self._end_line()
                if outside.stacked:
                    self._down += self._row_gap(outside)
                outside.stacked = True
                if outside.items is not None:
                    outside.items += 1
                element.row_end = self._down  # Even a span occupies its own row.
                self._margin = 0
            elif (host.axis.startswith("row") and not host.wraps) or element.row[0]:
                self._end_line()
                if (
                    element.row[0]
                    and host.rows
                    and outside.items
                    and (outside.items - 1) % host.rows[2] == 0
                ):
                    outside.row_top = self._down + (
                        self._row_gap(outside) if outside.items > 1 else 0
                    )
                element.row_end = max(self._down, outside.row_top + (element.row[1] or 0))
                self._down, self._margin = outside.row_top, 0
        element.area = self._area
        cell = outside is not None and self._is_cell(element, outside)
        if outside is not None and outside.run is not None and boxed and not cell:
            if not element.style.detached:
                self._stand_between(outside, element.style.table_part)
            elif outside.style.table_part not in _HOLD_ROWS:
                outside.run = None  # The next cell has a table of its own around it.
        if self._is_apart(element):
            element.word, self._word = self._word, 0
            self._end_line()
            if element.tag in _ROW_GROUPS and (at := self._innermost("table")) >= 0:
                self._end_group(self._open[at])  # The rows before it may have no tag for theirs.
            cleared = 0 if element.float_at else self._floats.below(element.style.clears)
            alone = element.style.flow_root or element.outer_line or element.row_end is not None
            if alone or element.tag in ("table", *_CELLS):
                element.floats, self._floats = self._floats, _Sides()
            if outside is not None and cell:
                if outside.run is not None:
                    if outside.run.between:
                        outside.most = max(outside.most, self._down)
                        outside.run.between = False
                elif outside.style.table_part == "table-row":
                    outside.most = max(outside.most, self._down)
                    outside.run = _Run(outside.began, outside.area)
                else:
                    if outside.style.table_part not in ("table", "inline-table"):
                        joined = element.style.cells_join  # It has a table of its own around it.
                        self._down += 0 if joined else element.style.cells_apart
                    outside.most, outside.words = self._down, 0
                    outside.run = _Run(self._down, element.area)
                self._down, self._margin = outside.run.start, 0
            above, _, borders = self._edges_of(element.style, outside)
            top = self._margins_of(element.style, outside)[0]
            if top is None:
                top = self._default_margin(element)
            self._part(top)
            self._note_far(element, max(top + above + borders, cleared - self._down))
            # Its margin lies beside what it goes on below.
            self._down = max(self._down, cleared)
            if element.floats is not None:
                self._margin = 0  # What it holds is apart from what is around it.
            if above + borders:
                self._down, self._margin = self._down + above + borders / 2, 0
            if element.nested and outside is not None and outside.tag == "li":
                if outside.began == self._down and not self._doctype:
                    self._down += outside.strut  # The mark of the item has its own line then.
            if style.table_part in ("table", "inline-table") and element.tag != "table":
                self._down += 0 if style.cells_join else style.cells_apart
        element.began = element.most = element.row_top = self._down

    def _end_group(self, table: _OpenElement) -> None:
        """No cell goes on below the group of rows that it is in."""
        if table.spans:
            self._down, table.spans = max(self._down, *table.spans.values()), None
        if table.columns:
            table.columns.held.clear()

    def _stand_between(self, host: _OpenElement, part: str = "") -> None:
        """Go on after the cells in a box with something that is none itself."""
        run, whole = host.run, host.style.table_part
        if run is None:
            return
        if whole in _HOLD_ROWS and (part not in _NEW_ROWS or whole == "table-row"):
            if not run.between:  # It is in a cell all the same.
                self._end_line()
                self._down, self._margin, run.between = run.start, 0, True
            return
        self._end_line()
        self._go_below(host)

    def _go_below(self, host: _OpenElement) -> None:
        """Go on below the cells in a box."""
        if host.run is not None and host.run.between:
            self._down = max(self._down, host.most)
            if host.tag != "tr" and not host.style.cells_join:
                self._down += host.style.cells_apart
        host.run = None

    def _is_cell(self, element: _OpenElement, outside: _OpenElement) -> bool:
        """Whether it stands beside the other cells of a row."""
        return element.style.table_part == "table-cell" and not outside.style.lays

    def _leave_box(self, element: _OpenElement) -> None:
        """Tell how far down it goes on after an element that ends."""
        if not self._is_apart(element):
            if self._sunk and element.limited_at >= len(self._open):
                self._end_line()  # Nothing goes on with a line of a box that ends.
            return
        used = max(element.widest, self._line_used)
        sides, floated = self._floats, False
        if element.floats is not None:
            floated = sides != _Sides()
            used = max(used, self._line_used + sides.used)
        elif sides.end >= element.began:
            floated = sides != _Sides()
        self._end_line()
        if element.floats is not None:
            self._down, self._floats = max(self._down, self._floats.end), element.floats
        outside = self._open[self._around(len(self._open))] if self._open else None
        if outside is not None:
            outside = self._laid_by(outside)
        self._down -= element.extra
        style = element.style
        word = max(self._word, element.words)
        room = max(element.line_width or 200, word, style.columns_wide)
        room = style.columns_wide if style.columns_told else room
        at = self._innermost("table")
        table = self._open[at] if element.tag != "table" and at >= 0 else element
        no_cells = element.run is None
        self._go_below(element)
        if element.tag == "tr" or style.grid or style.axis.startswith("row"):
            # The boxes in it share its width, so that their text takes more lines than alone.
            shared = self._area - element.area
            if table.spans and element.last in table.spans:
                # That goes for the cells that span more rows too, but they end later.
                end = element.began + shared / room
                table.spans[element.last] = max(table.spans[element.last], end)
            shared -= element.spanning
            element.most = max(element.most, element.began + shared / room)
            self._down = max(self._down, element.most)
        elif style.table_part == "table-row":
            self._down = max(self._down, element.most)
        elif element.tag in ("table", *_ROW_GROUPS):
            # No cell goes on below the group that it is in.
            self._end_group(table)
        elif style.table_part in ("table", "inline-table") and no_cells:
            # What is no cell of it stands in one all the same.
            self._down += 0 if style.cells_join else style.cells_apart
        if style.grid and style.rows:
            gaps = self._row_gap(element) * max(len(style.rows[0]) - 1, 0)
            self._down = max(self._down, element.began + style.rows_told + gaps)
        high = self._down - element.began
        if outside is not None and outside.style.balanced:
            if (
                element.tag == "div"
                and not element.attrs
                and used > 0
                and not element.widest  # No nested block that might span all columns.
                and math.isclose(high, outside.strut)
            ):
                outside.plain_lines += 1
        if style.balanced and element.plain_lines and not floated:
            # Only shorten the box when *all* its height is explained by
            # plain lines that fit between the default one-em column gaps.
            gaps = (style.balanced - 1) * element.font_pixels
            if used * style.balanced + gaps <= element.line_width and math.isclose(
                high, element.plain_lines * element.strut
            ):
                high = math.ceil(element.plain_lines / style.balanced) * element.strut
        lines = self._down
        if outside is not None and not element.outer_line:
            wide = element.line_width if "" in style.widths else used
            outside.widest = max(outside.widest, wide + self._beyond(style, outside))
        cell = outside is not None and self._is_cell(element, outside)
        if element.definite is not None and style.highs and cell:
            high = max(high, element.definite if style.fixed else 0)  # It grows.
        elif element.definite is not None and style.highs:
            high = element.definite if style.fixed else min(high, element.definite)
            self._margin = 0
            self._area = element.area  # Its text does not make it higher.
        least = style.reach
        if style.ratio and not cell and element.tag not in (*_CELLS, "tr", *_ROW_GROUPS):
            if not style.fixed or element.definite is None:  # Its shape tells how high it is.
                across, edges = element.line_width, 0.0
                shrinks = element.outer_line or style.table_part in ("table", "inline-table")
                told_width = style.widths.get("", "" if shrinks else "auto")
                if outside is not None and told_width in ("", *_SHRUNK):
                    # The pictures that such a box lays out are not measured, and floats may
                    # stand in more rows.
                    held = outside.line_width if style.lays or floated else used
                    across = _within(style, held, outside.line_width, element.letter)
                if style.border_box:
                    across += sum(map(operator.mul, style.edged, self._scales(style, outside)))
                    edges = sum(self._edges_of(style, outside))
                by_shape = max(across / style.ratio - edges, 0)
                if style.highs and element.definite is not None:
                    by_shape = min(by_shape, element.definite)
                least = max(least, min(by_shape, 1e6))
        if outside is not None:
            # Rows and cells share out the height of their table.
            share, around, high_share = style.reach_share, outside.shared, 0.0
            if around is None:
                known = self._doctype or outside.style.lays
                around = 0 if known else self._open[outside.limited_at].available
                if style.fixed and any(of for _, of in style.highs):
                    high_share = min(far * around if of else far for far, of in style.highs)
            if share or high_share:
                far = min(max(share * around, high_share), 1e6)
                if style.border_box:
                    far -= sum(self._edges_of(style, outside))
                least = max(least, far)
        self._down = element.began + max(high, least)
        told = element.definite if style.fixed and style.highs else 0
        far = max(told or 0, least)
        if element.tag in ("img", "embed", "input"):
            self._margin = 0  # Its top and bottom margins cannot collapse through it.
        if element.tag == "tr" and element.before is None:
            if table.spans:
                self._down = max(self._down, table.spans.pop(table.rows, 0))
            table.rows += 1
            self._down += 4 + table.cell_gap  # The space between two rows.
        _, below, borders = self._edges_of(style, outside)
        if below + borders:
            self._down, self._margin = self._down + below + borders / 2, 0
        if element.floats is not None:
            self._margin = 0
        bottom = self._margins_of(style, outside)[1]
        bottom = bottom if bottom is not None else self._default_margin(element)
        self._part(bottom)
        if outside is not None and not element.outer_line:
            self._note_far(outside, far + below + borders + bottom)
        if element.row_end is not None:
            self._down = max(self._down, element.row_end)
            if element.row[1] is not None:
                self._down = element.row_end  # What it holds may go on below its row.
            self._margin = 0
        if element.outer_line:
            end = self._down
            self._go_on(element.outer_line)
            if element.float_at:
                self._floats = element.float_at.ending(end, style.side)
            elif not style.detached and outside is not None:
                high = end - self._down
                width = element.line_width if "" in style.widths else used
                if outside.style.wraps and style.bases:
                    around, letter, least = outside.line_width, element.letter, min(used, width)
                    width = max(_start_widths(style, around, letter, width, used, around))
                    if style.widths.get("min-", "auto") == "auto" and not style.cuts:
                        width = max(width, least)  # Its longest word takes no more.
                width += self._beyond(style, outside)
                gap = outside.font_pixels / 4 if self._clip_gap and style.inline_box else 0
                if outside.style.wraps:
                    gap, unit = outside.style.column_gap
                    gap *= outside.line_width / 1000 if unit == _SHARE else 1
                self._clip_gap = False
                if (
                    self._line_used
                    and self._line_used + gap + width > outside.line_width
                    and (
                        outside.style.wraps
                        or outside.white_space not in ("nowrap", "pre")
                        or self._broken >= 0
                    )
                ):
                    self._end_line()
                    self._line_start = element.start
                    if outside.style.wraps:
                        self._down += self._row_gap(outside)
                # Its last line stands in the line around it, if that is not cut off.
                ends = style.cuts or element.start == self._pos
                end = high if ends else lines - element.outer_line.down
                self._add_to_line(outside, high, style, end)
                self._line_used += width + (gap if self._line_used else 0)
                self._margin = 0
        self._word = max(self._word, element.word)
        if outside is not None and (cell or outside.style.axis.startswith("row")):
            fixed = outside.style.inline_box and "" in style.widths and not cell
            outside.words += max(word, element.line_width) if fixed else word
            self._word = element.word
            # It takes no room from the others.
            stays = not cell and (style.stays or element.line_width > outside.line_width)
        else:
            stays = False
        spans = _rows_of(element.attrs) if cell and element.tag in _CELLS else 1
        if outside is not None and spans > 1:
            groups = [held for held in self._open[at + 1 :] if held.tag in _ROW_GROUPS]
            if outside.style.table_part != "table-row" or any(it.style.lays for it in groups):
                spans = 1  # The cell is in a row of its own.
        wider = outside is not None and element.line_width > (outside.line_width or 200)
        if style.detached or stays or wider or element.row[1] is not None:
            self._area = element.area
        if outside is not None and cell:
            if spans > 1:
                outside.spanning += self._area - element.area
                outside.last = max(outside.last, table.rows + spans - 1)
                last = table.rows + spans - 1
                table.spans = table.spans or {}
                table.spans[last] = max(table.spans.get(last, 0), self._down)
                self._down = outside.most
            outside.most = self._down = max(outside.most, self._down)
            real = outside.tag == "tr" and outside.style.table_part == "table-row"
            if not real and outside.run is not None:
                # It is a row that no element stands for, or that none but its style tells.
                shared = self._area - outside.run.area
                room = max(outside.line_width or 200, outside.words)
                outside.most = max(outside.most, outside.run.start + shared / room)
                self._down = outside.most + (0 if style.cells_join else style.cells_apart)

    def _fill_line(self, data: str, around: _OpenElement) -> None:
        """Tell how far down it goes on after some text."""
        text = bool(data.strip(" \t\r\n\f"))
        if text and around.style.grid:
            around.items = None  # It takes up a place of its own.
        if around.limited_at < 0 or around.unboxed or around.tag in _MUTE_TAGS:
            return
        if text:
            self._stand_between(self._laid_by(around))
        kept = around.white_space not in ("normal", "nowrap", "initial")
        for number, part in enumerate(re.split("\r\n?|\n", data) if kept else (data,)):
            if number:
                self._line_high = self._line_high or around.strut
                self._end_line()
            words = " ".join(re.split("[ \t\r\n\f]+", part)).strip(" ")
            if not words:
                self._clip_gap |= bool(part)
                continue
            self._margin = 0
            self._line_high = max(self._line_high, around.strut)
            if not self._line_used:
                self._breakable = False
            gap = self._line_used > 0 and (self._clip_gap or part[0] in " \t\r\n\f")
            self._clip_gap = part[-1] in " \t\r\n\f"
            self._breakable |= gap or any(around.splits.values())
            self._breakable |= _ONE_WORD.fullmatch(words) is None
            letter = _LETTER * min(around.font_pixels / 16, 100)
            self._line_used += (len(words) + gap) * letter
            width = around.line_width or 200  # It is not known, and may be narrow.
            end, left = self._floats.end, width - self._floats.used
            if self._down < end:  # The text goes on beside what stands at the side, or below.
                if left < max(100, width / 4) and 1.2 * self._line_used > left:
                    self._down = end
                else:
                    width = left
            wraps = self._breakable and around.white_space not in ("nowrap", "pre")
            wraps &= not around.spreads
            if not any(around.splits.values()):
                longest = max(map(len, _UNBROKEN.findall(words)), default=0)
                self._word = max(self._word, longest * letter)
                if wraps and around.stretches:
                    width = max(width, longest * letter)
            if wraps:
                self._area += (len(words) + gap) * letter * around.strut
            if not wraps and 0 <= self._broken and self._line_used > width >= 1:
                around.widest = max(around.widest, self._broken)
                self._down += self._line_high
                self._line_high = around.strut
                self._line_used -= self._broken  # The rest goes on in the next line.
                self._broken = -1
            if wraps and self._line_used > width >= 1:
                self._broken = -1
                around.widest = max(around.widest, width)
                more = math.ceil(self._line_used / width) - 1
                # Something high stands in the first of these lines only.
                self._down += self._line_high + (more - 1) * around.strut
                self._line_high = around.strut
                self._line_used -= more * width

    def _fits(self, element: _OpenElement, moved: float) -> bool:
        """Whether a line that is so much higher here surely fits the box that limits it."""
        box = self._open[element.limited_at]
        # The letters stand in the middle of a higher line.
        letters = min(1.2 * element.font_pixels, element.strut)
        end = self._down - box.began + moved + (element.strut + letters) / 2
        return end <= element.available

    def _check_line(self, element: _OpenElement, raised: float = 0) -> None:
        """Doubt the block here if a box around it may clip the line that it has now.

        A browser centers the text in a tall line, below what shows of a low box. A part
        that is raised moves the rest down. Both move what follows in the box too.
        """
        if element.limited_at < 0 or element.unboxed:
            return
        box, line = self._open[element.limited_at], element.strut
        if raised or line >= 2 * element.available:
            box.tall = True
            hidden = not raised or not self._fits(element, raised)
            self._line_high = max(self._line_high, raised + line)
        else:
            box.tall |= line >= max(40, element.available / 2)
            hidden = box.tall and not self._fits(element, 0)
        block = self._open[element.block_at]
        if not hidden:
            return
        if block.ruled_at < 0:
            block.boxed = True
        elif block.sunk_from < 0:
            block.sunk_from = block.ruled_at

    def _push(
        self,
        tag: str,
        style: _Style,
        attrs: frozenset[tuple[str, str | None]],
        before: _OpenElement | None = None,
    ) -> None:
        """Open an element, or open it again as it was before."""
        index, foreign = len(self._open), self._in_drawing()
        around = self._around(index)
        lays_at = self._open[around].lays_at if around >= 0 and not style.contents else -1
        boxed_in = (style.box or lays_at >= 0) and self._colors_here()[4]
        # The style may be used again elsewhere, so that what holds only here stays out of it.
        outside = self._open[around] if around >= 0 else None
        unboxed = self._is_unboxed(style, outside)
        crowded = False
        if style.inks is not None or style.papers is not None or boxed_in:
            crowded = self._set_colors(index, style)
        self._open_at[tag].append(index)
        self._pushed = tag
        if tag in _BLOCKS:
            self._blocks_at.append(index)
            if tag not in ("address", "div", "p"):
                self._bounds_at.append(index)
        elif tag not in _FORMATTING_TAGS:
            self._inline_at.append(index)
        if style.visibility is not None:
            self._visibility_at.append(index)
        if style.size in ("zero", "own"):
            self._sized_at.append(index)
        # A box takes its size from the one inside it, or from the one around it.
        for boxes in (self._clips_at, self._tiny_at, self._grids_at):
            while boxes and not self._open[boxes[-1]].tag:
                boxes.pop()  # It ended early.
        boxed = crowded or bool((style.tiny and self._clips_at) or (style.clips and self._tiny_at))
        in_box = style.box or lays_at >= 0
        if style.clips:
            self._clips_at.append(index)
        if style.tiny:
            self._tiny_at.append(index)
        if style.clips or (style.papers or {None}) != {None}:
            for at in reversed(self._grids_at):
                if self._open[at].holds_edge:
                    break  # And so do those around it.
                self._open[at].holds_edge = True
                self._open[at].boxed |= self._open[at].squeezes
        if min(style.enough) < math.inf:
            self._grids_at.append(index)
        changed = self._set_change(index, style)
        strayed = self._changed[-1][-1] if style.strays and self._changed else 0
        if style.floats or strayed >= 20:  # Filers move notes and rules by less than a line.
            self._floats_at.append(index)
        self._open.append(_OpenElement(tag, self._pos, style, attrs, boxed, changed, unboxed))
        self._count_variables(style, 1)
        self._open[-1].sought = style.seeks and lays_at >= 0
        if before is not None:
            self._open[-1].slot, self._open[-1].links = before.slot, before.links
            self._open[-1].sized = before.sized
        elif attrs:
            self._open[-1].slot = dict(attrs).get("slot") or ""
            self._open[-1].links = tag == "a" and any(name == "href" for name, _ in attrs)
            self._open[-1].sized = tag == "font" and any(name == "size" for name, _ in attrs)
        parent = self._open[around]  # Or itself, if there is none.
        self._open[-1].foreign = foreign
        self._inherit_text_style(self._open[-1], outside, in_box)
        if self._open[-1].low or self._open[-1].thin:
            self._low_holds &= outside is not None and (outside.low or outside.thin)
        self._starts_line |= style.box
        self._surely_starts_line |= self._open[-1].starts_line
        # The background of the page is that of <html>, or else that of <body>.
        html = self._innermost("html") if tag == "body" else -1
        apart = html >= 0 and (self._open[html].style.papers or {None}) != {None}
        self._open[-1].painted = parent.painted or (
            (apart or tag not in ("html", "body")) and (style.papers or {None}) != {None}
        )
        if self._open[-1].links:
            self._note_link(self._colors_here()[2])
        self._layout_hosts(index, outside)
        if style.rows_unsure and self._clips_at and self._clips_at[0] < index:
            self._open[self._clips_at[0]].boxed = True  # It may cut off what comes after them.
        in_grid = lays_at >= 0 and self._open[lays_at].style.grid
        # The track that a grid adds for one element may be where another ends up.
        if in_grid and any(map(operator.gt, style.needs, self._open[lays_at].style.enough)):
            grid = self._open[lays_at]
            grid.squeezes = True
            grid.boxed |= (
                grid.holds_edge
                or grid.painted
                or grid.style.cuts
                or (bool(self._clips_at) and self._clips_at[0] < lays_at)  # The outermost.
            )
        if self._slashed and outside is not None and before is None:
            host = self._laid_by(outside)
            line = self._line(), self._floats
            self._open[-1].before = *line, host, host.items, host.stacked, host.extra
            self._opened_twice, self._slashed = self._open[-1], False
        if lays_at >= 0 and self._open[lays_at].style.grid and not unboxed:
            self._open[-1].row = self._row_of(style, self._open[lays_at])
        self._enter_box(self._open[-1], outside)
        self._set_room(index, outside, lays_at)
        around_it = outside.height if outside is not None else None
        # A part of a line that moves may change places with another.
        beside = style.beside_as_box if lays_at >= 0 else style.beside
        # A share of a height that comes from what the box holds is nothing.
        share = (around_it or 0) / 1000 if style.by_height else 1
        up, down = (far * share for far in style.aloft)
        if in_box:
            up, down = up + style.hops[0], down + style.hops[1]
        if (tag not in _BLOCKS or style.inline) and not self._breaks(index):
            # A raised span can push its neighbours below the clip. A lowered span
            # can itself be clipped. Without a clip the line can grow to fit both.
            if outside and outside.limited_at >= 0 and lays_at < 0 and not unboxed:
                shift = style.baseline_shift
                if style.baseline_share:
                    shift = style.baseline_share * (self._open[-1].line or 18)
                raised = shift + outside.raised
                self._open[-1].raised = raised
                if raised >= 14:
                    self._check_line(self._open[-1], raised)
                if shift < 0 and raised < 0:
                    if not self._fits(self._open[-1], -raised):
                        down -= raised
                        self._open[outside.limited_at].tall = True
                        self._line_high = max(self._line_high, self._open[-1].strut - raised)
                    elif raised <= -14:
                        # The lowered figure fits but lengthens the line, so
                        # the next block may fall below the clip.
                        self._check_line(self._open[-1], -raised)
            if style.line_height:
                self._check_line(self._open[-1])
            # Small moves add up.
            self._open[-1].aside = beside + (outside.aside if outside is not None else 0)
            if outside is not None:
                up, down = up + outside.aloft[0], down + outside.aloft[1]
            self._open[-1].aloft = up, down
            # Two lines change places only if one of them goes down, or up by a line. Filers
            # move footnote marks up by up to 1.1 of their size, and down by a fifth of it.
            size = min(self._changed[-1][2], 1) * 16 if self._changed else 16
            self._open[-1].boxed |= up >= min(1.15 * size, 14) or down > min(0.3 * size, 4)
            self._open[-1].boxed |= self._open[-1].aside > 5
        # How a box that copies the one around it orders what it holds is not looked into.
        self._open[-1].boxed |= style.copies and (parent.style.lays or parent.style.contents)
        if style.cell and in_grid and tag != self._reopened:
            grid = self._open[lays_at]
            grid.cells = grid.cells or set()
            # One of two elements in the same place may hide the other.
            if grid.cells and (style.cell == "?" or not grid.cells.isdisjoint(("?", style.cell))):
                grid.boxed = True
            grid.cells.add(style.cell)
        inert = style.left_out or style.unseen or (style.seeks and lays_at >= 0)
        shows = not self._inert_at and (not inert or (tag in _MEDIA_TAGS and not style.left_out))
        shows = shows and self._visibility() == "visible"
        if inert:
            self._inert_at.append(index)
        paints = shows and (style.paints or (lays_at >= 0 and (style.papers or {None}) != {None}))
        if self._floats_at and paints:
            self._open[self._floats_at[-1]].covers = True
        # Even if it does not show, as it may take up its place all the same.
        self._pulled |= style.pulls and not unboxed
        self._root.doubtful |= self._pulled and paints
        if tag == "annotation-xml":
            encoding = dict(attrs).get("encoding") or ""
            self._open[-1].holds_html = encoding.lower() in ("text/html", "application/xhtml+xml")

    def _goes_out(self, style: _Style, outside: _OpenElement | None, lays_at: int) -> bool:
        """Whether an element may leave a box that is too small for it to the left, or up."""
        narrow = outside is not None and outside.narrow
        if style.placed_right and outside is not None and outside.narrows:
            return True
        if lays_at < 0:
            return narrow and ((style.pushes and not style.wide) or style.floats_right)
        box = self._open[lays_at].style
        across, down = "justify-self" in style.aligned, "align-self" in style.aligned
        if box.axis.startswith("row"):
            across = False
        elif box.axis.startswith("column"):
            across, down = down, False
        elif box.axis in ("grid", "box"):
            across = down = False  # The tracks grow with what they hold.
        elif box.axis != "sized grid":
            across = down
        return (narrow and (style.pushes or across)) or (self._open[lays_at].short and down)

    def _is_unboxed(self, style: _Style, outside: _OpenElement | None) -> bool:
        """Whether an element with this style has no box inside this other one."""
        return style.unboxed or (
            outside is not None and (outside.unboxed or outside.tag in _MUTE_TAGS)
        )

    def _set_change(self, index: int, style: _Style) -> bool:
        """Note how small, faint and far off an element makes its text.

        Return whether that is too much for a reader.
        """
        if not style.changes():
            return False
        usual = (1.0, 1.0, 0.0, 0.0, 1.0, 0.0, False, 0.0, False, 0.0)
        around = self._changed[-1][1:] if self._changed else usual
        left, font, moved, indent, ink, lifted, turned, closer, was_faint, strayed = around
        left *= style.shrink
        if style.size is not None:
            font = font * style.font if style.size == "relative" else style.font
        self._has_moved |= style.shifts or min(style.moved, style.lifted, style.indent or 0) < 0
        moved += style.moved
        lifted += style.lifted
        turned = turned or style.turns or style.zooms or self._root_zoomed
        indent = indent if style.indent is None else style.indent
        if style.ink is not None:
            ink = min(ink, style.ink) if None in (style.inks or ()) else style.ink
        strayed += style.strays
        # Filers set tiny sizes of their own around text with another one.
        shrinks = min(style.shrink, ink) < 1 or (style.size == "relative" and style.font < 1)
        # A size or a color of its own can make a text readable again.
        faint = left * min(font, 1) * ink * self._root_left < 0.1 and (shrinks or was_faint)
        if style.squeeze is not None:
            closer = max(style.squeeze[0], style.squeeze[1] * 16 * font)
        # From about a fifth of the font size, letters lie over each other.
        faint = faint or (closer > 0 and closer >= 3 * font)
        self._changed.append(
            (index, left, font, moved, indent, ink, lifted, turned, closer, faint, strayed)
        )
        astray = turned and (style.shifts or min(style.moved, style.lifted) < 0)
        # Filers lift page numbers by a few points.
        return astray or moved + indent <= -100 or lifted <= -20

    def _end_head(self) -> None:
        """Close a head without an end tag, as anything that belongs in the body does."""
        if self._open and self._open[-1].tag == "head":
            self._close_from(len(self._open) - 1)

    def _note_frames(self, tag: str, attrs: Mapping[str, str | None]) -> None:
        if self._in_drawing():
            return
        in_template = self._innermost("template") >= 0
        if tag == "frameset":
            # A browser then shows no text of the whole page, or else ignores the tag.
            self._root.unseen |= self._may_be_frameset and not in_template
            return
        self._in_body |= tag not in _HEAD_TAGS and not in_template
        if tag != "input" or (attrs.get("type") or "").lower() != "hidden":
            self._rule_out_frames(tag in _BEFORE_NO_FRAMESET)

    def _rule_out_frames(self, found: bool) -> None:
        # What a <template> holds counts only once the body has begun.
        if found and (self._in_body or self._innermost("template") < 0):
            self._may_be_frameset = False

    def _in_drawing(self) -> bool:
        """Whether the rules of a drawing or a formula, not those of HTML, count here."""
        drawing = max(self._innermost("svg"), self._innermost("math"))
        if drawing < 0:
            return False
        note = self._innermost("annotation-xml")
        if note > drawing and self._open[note].holds_html:
            return False
        return drawing > max(map(self._innermost, _HTML_IN_DRAWING))

    def _start_shadow(self, attrs: Mapping[str, str | None]) -> None:
        """Note whether the <template> just opened shows in place of what is beside it."""
        if (attrs.get("shadowrootmode") or "").lower() not in ("open", "closed"):
            return
        host_at = self._around(len(self._open) - 1)
        host = self._open[host_at] if host_at >= 0 else None
        if host is None or host.tag == "html":
            self._root.doubtful = True  # A <body> without a tag may be around it.
            return
        # A tag with a hyphen is one that a page may define.
        may_host = host.tag in _SHADOW_HOSTS or "-" in host.tag
        around = self._open_at["template"][-2:-1]
        if may_host and host.rooted is None and all(self._open[at].shadow for at in around):
            self._open[-1].shadow, host.rooted = True, self._open[-1].places
            for at in around:  # It shows in place of what the outer one may have in it.
                host.unshown = host.replaced = True
                outer = self._open[at]
                outer.places.update(dict.fromkeys(outer.shown, False))
                outer.shown.clear()

    def _reads_tags_as_text(self) -> bool:
        return any(map(self._open_at.__getitem__, _TEXT_TAGS))

    def _innermost(self, tag: str) -> int:
        return self._open_at[tag][-1] if self._open_at[tag] else -1

    def _close_element(self, tag: str) -> None:
        """Close the nearest such element and, as a browser does, all inside it.

        A browser ignores the end tag of most inline elements that hold an open
        block, and one that would end a table cell or table around it.
        """
        if tag in ("html", "body", "plaintext"):
            return  # What follows still belongs to them.
        if self._reads_tags_as_text() and tag not in _TEXT_TAGS:
            return
        if tag in _HEADING_LEVELS:  # The end tag of any heading ends the open one.
            tag = max(_HEADING_LEVELS, key=self._innermost)
        index = self._innermost(tag)
        if tag in _FORMATTING_TAGS and self._unclosed:
            waiting = self._waiting()
            ended = next((i for i, element in enumerate(waiting) if element.tag == tag), None)
            if ended is not None:
                del waiting[ended]
            self._wait(waiting)
            if ended is not None:
                return
        if tag == "form" and self._innermost("template") < 0:
            form, self._form = self._form, None
            if form != index:
                return  # An earlier end tag counted, even if it could not end the form.
        if index < 0:
            return
        within = max(self._innermost("template"), self._innermost("table"))
        cell = max(within, *map(self._innermost, _SCOPES))
        if tag not in _BLOCKS:
            bound = self._blocks_at[-1] if self._blocks_at else -1
        elif tag in ("table", "template"):
            bound = self._innermost("template")
        else:
            table_part = tag in ("caption", "tr", *_CELLS, *_ROW_GROUPS)
            bound = within if table_part else cell
            if tag == "li":
                bound = max(bound, self._innermost("ul"), self._innermost("ol"))
            elif tag == "p":
                bound = max(bound, self._innermost("button"))
            elif tag == "form" and self._innermost("template") < 0:
                if index >= bound:
                    self._end_form(index)
                return
        if index >= bound:
            self._close_from(index)
        elif tag in _FORMATTING_TAGS and index > cell:
            self._end_formatting(index)

    def _end_form(self, index: int) -> None:
        """End a form while the other blocks inside it stay open, as a browser does.

        They are still inside it, so what hides the form hides them until they end.
        """
        while self._open[-1].tag in ("dd", "dt", "li", "p", "rp", "rt"):
            self._close_from(len(self._open) - 1)
        if index == len(self._open) - 1:
            self._close_from(index)
            return
        for indexes in (self._blocks_at, self._bounds_at):
            del indexes[bisect_left(indexes, index)]
        self._open_at["form"].pop()
        self._open_at[_ENDED_FORM].append(index)
        self._open[index].tag = _ENDED_FORM

    def _trim_ended_boxes(self) -> None:
        # Text may follow an early end without another start tag to clear the stacks.
        for boxes in (self._floats_at, self._inert_at):
            while boxes and not self._open[boxes[-1]].tag:
                boxes.pop()

    def _end_formatting(self, index: int) -> None:
        """End one element while the blocks inside it stay open.

        As in a browser, the inline elements inside it end too, except other
        formatting elements.
        """
        if len(self._blocks_at) - bisect_left(self._blocks_at, index) >= _UNENDED:
            # It opens the element again for the text that follows.
            self._root.doubtful |= self._open[index].style != _Style()
        # It opens it once more around what the first of the blocks holds so far.
        hides, block = (
            self._open[index].style,
            self._open[self._blocks_at[bisect_left(self._blocks_at, index)]],
        )
        if (hides.size == "zero" and block.style.size == "own") or (
            hides.visibility in ("hidden", "collapse") and block.style.visibility == "visible"
        ):
            self._doubtful_ranges.append((block.start, self._pos))
        ended = [index]
        while self._inline_at and self._inline_at[-1] > index:
            ended.append(self._inline_at.pop())
        for i in ended:  # While what is around each of them can still be told.
            self._note_placed(i, self._open[i])
        colored = changed = False
        boxes = [self._open[i] for i in ended]
        for i in ended:
            changed = changed or self._open[i].style.changes()
            colored = colored or bool(self._open[i].style.inks or self._open[i].style.papers)
            self._record_hidden(self._open[i])
            self._count_variables(self._open[i].style, -1)
            self._open_at[self._open[i].tag].pop()
            self._open_at[""].append(i)
            self._open[i] = _OpenElement("", self._pos, _Style(), around=i - 1)
        for element in (*boxes[1:], boxes[0]):
            if self._is_apart(element):
                self._leave_early(element, index)
        self._trim_ended_boxes()
        inside = []
        while colored and self._colors and self._colors[-1][0] >= index:
            inside.append(self._colors.pop()[0])
        if len(inside) > _MAX_UNCLOSED:
            self._root.doubtful = True
            del inside[:-_MAX_UNCLOSED]
        for i in reversed(inside):
            if self._open[i].tag:
                self._open[i].boxed |= self._set_colors(i, self._open[i].style)
        inside = []
        while changed and self._changed and self._changed[-1][0] >= index:
            inside.append(self._changed.pop()[0])
        if len(inside) > _MAX_UNCLOSED:
            self._root.doubtful = True
            del inside[:-_MAX_UNCLOSED]
        for i in reversed(inside):
            element = self._open[i]
            if element.tag and self._set_change(i, element.style) != element.changed:
                self._record_hidden(element)
                element.start, element.changed = self._pos, not element.changed
        # Walk only surviving elements. An arbitrary number of inline tags may have
        # ended together, leaving empty slots between a block and its new parent.
        inside = []
        around = self._around(len(self._open))
        while around > index and len(inside) < _MAX_UNCLOSED:
            inside.append(around)
            around = self._around(around)
        if around > index:
            self._root.doubtful = True
        else:
            outside = self._open[around] if around >= 0 else None
            rough = self._low_is_rough and self._low_holds
            for i in reversed(inside):
                element = self._open[i]
                element.unboxed = self._is_unboxed(element.style, outside)
                lays_at = outside.lays_at if outside and not element.style.contents else -1
                self._layout_hosts(i, outside)
                self._inherit_text_style(element, outside, element.style.box or lays_at >= 0)
                self._set_room(i, outside, lays_at)
                outside = element
            self._low_is_rough |= rough  # What the box held before still counts.
        self._track_visibility()

    def _leave_early(self, element: _OpenElement, index: int) -> None:
        """End a box while blocks in it stay open. A browser puts them around it instead."""
        around, seen = self._around(len(self._open)), 0
        while around > index:
            block, seen = self._open[around], seen + 1
            if block.outer_line or block.row_end is not None or seen > _MAX_UNCLOSED:
                return  # Where those go on is not worked out.
            around = self._around(around)
        if element.outer_line:
            # The first of them starts on a line of its own.
            line, start = self._line(), element.outer_line.down
            self._go_on(element.outer_line)
            self._end_line()
            if self._doctype and not (element.float_at or element.style.detached):
                self._down += element.strut  # The start of it stays before that block.
            element.outer_line = self._line()
            moved = self._down - start
            element.began += moved
            self._go_on(line._replace(down=line.down + moved))
        self._leave_box(element)

    def _close_from(self, index: int, *, implied: bool = False) -> None:
        """Close this element and all inside it. Its own end tag did so, unless it is implied."""
        target = index
        while index and self._open[index - 1].tag in (_ENDED_FORM, ""):
            index -= 1
        unclosed: list[_OpenElement] = []
        while len(self._open) > index:
            if self._open[-1].tag not in _ENDS_PARAGRAPH:
                self._line_ended |= self._breaks(len(self._open) - 1)
            element = self._open.pop()
            self._leave_box(element)
            if element.before is not None:
                line, self._floats, host, items, stacked, extra = element.before
                host.items, host.stacked, host.extra = items, stacked, extra
                self._go_on(line)
            self._count_variables(element.style, -1)
            self._open_at[element.tag].pop()
            for indexes in (
                self._blocks_at,
                self._bounds_at,
                self._visibility_at,
                self._sized_at,
                self._clips_at,
                self._tiny_at,
                self._grids_at,
                self._floats_at,
                self._inert_at,
                self._inline_at,
            ):
                if indexes and indexes[-1] == len(self._open):
                    indexes.pop()
            self._trim_ended_boxes()
            self._record_hidden(element)
            self._note_placed(len(self._open), element)
            if element.shadow:  # What it holds may lie over any text.
                self._root.doubtful |= self._pos > element.start
            self._block_ended |= element.tag in _ENDS_PARAGRAPH and not element.style.inline
            if element.tag in _MARKERS:
                unclosed.clear()
            elif element.tag in _FORMATTING_TAGS and len(self._open) > target - implied:
                unclosed.append(element)
        while self._colors and self._colors[-1][0] >= index:
            self._colors.pop()
        while self._changed and self._changed[-1][0] >= index:
            self._changed.pop()
        while self._unclosed and self._unclosed[-1][0] >= index:
            self._unclosed.pop()
        if unclosed:
            self._wait([*self._waiting(), *unclosed])
        self._track_visibility()

    def _note_placed(self, index: int, element: _OpenElement) -> None:
        """Note what ends here for the shadow root of the element around it."""
        around = self._around(index) if element.slot else -1
        if around >= 0:
            self._open[around].placed.append((element.start, self._pos, element.slot))

    def _record_hidden(self, element: _OpenElement) -> None:
        style = element.style
        if element.sunk_from >= 0:
            self._doubtful_ranges.append((element.sunk_from, self._pos))
        self._surely_starts_line |= element.starts_line
        if style.low and style.box and self._text_at >= element.start and not self._inert_at:
            self._note_low(element.start, 1 + (self._pos - element.start) // 20)
        if element.covers:
            start, end = self._covers or (0, self._pos)
            self._covers = max(start, element.start), min(end, self._pos)
        if element.rooted is not None:
            # What has no place in the <template> does not show.
            at = element.start
            for start, end, name in (*element.placed, (self._pos, self._pos, "")):
                if not element.rooted.get("") and at < start:
                    self._hidden_ranges.append((at, start))
                if not element.rooted.get(name) and start < end:
                    self._hidden_ranges.append((start, end))
                at = end
        if style.unseen:
            ranges = self._hidden_ranges
        elif style.left_out:
            ranges = self._styled_ranges[style.hidden_by]
        elif element.sought:
            ranges = self._styled_ranges["until found"]
        elif style.doubtful or element.boxed or element.changed:
            ranges = self._doubtful_ranges
        else:
            return
        found = (element.start, self._pos)
        # Many elements may open again and end together. One range does for all.
        if found[0] < found[1] and ranges[-1:] != [found]:
            ranges.append(found)

    def _visibility(self) -> str | None:
        """The visibility here, by the innermost element that sets one."""
        # The elements that ended early set nothing any more.
        while self._visibility_at and self._open[self._visibility_at[-1]].style.visibility is None:
            self._visibility_at.pop()
        return (
            self._open[self._visibility_at[-1]].style.visibility
            if self._visibility_at
            else "visible"
        )

    def _colors_here(
        self,
    ) -> tuple[int, frozenset[_Rgb], frozenset[_Rgb], bool, frozenset[_Rgb]]:
        while self._colors and not self._open[self._colors[-1][0]].tag:
            self._colors.pop()  # That element ended early.
        if self._colors:
            return self._colors[-1]
        return -1, frozenset((_BLACK,)), frozenset((_WHITE,)), False, frozenset()

    def _set_colors(self, index: int, style: _Style) -> bool:
        """Note the colors in an element. Return whether they are too many to tell."""
        _, ink_around, paper_around, _, outside = self._colors_here()
        at = self._around(index)
        laid_out = at >= 0 and not style.contents and self._open[at].lays_at >= 0
        if style.box or laid_out:
            paper_around, outside = paper_around | outside, frozenset()
        elif style.papers is not None:
            outside |= paper_around
            if len(outside) > _MAX_COLORS:
                outside = frozenset((_UNREADABLE,))
        around = (ink_around, paper_around)
        inks, papers = (
            (
                outer
                if own is None
                else frozenset(color for color in own if color)
                | (outer if None in own else frozenset())
            )
            for own, outer in zip((style.inks, style.papers), around, strict=True)
        )
        if len(style.veils) <= _MAX_COLORS:
            papers |= {
                (
                    below[0] + part * (r - below[0]),
                    below[1] + part * (g - below[1]),
                    below[2] + part * (b - below[2]),
                )
                for (r, g, b), part in style.veils
                for below in (papers | around[1]) - {_UNREADABLE}
            }
        crowded = len(inks) + len(papers) + len(style.veils) > _MAX_COLORS
        if crowded:
            inks, papers = around
        self._colors.append((index, inks, papers, _alike(inks, papers), outside))
        if self._open_at["a"]:
            self._note_link(papers)
        return crowded

    def _note_link(self, papers: frozenset[_Rgb]) -> None:
        """Note the colors that the text of a link may lie on."""
        self._link_papers |= papers
        if len(self._link_papers) > _MAX_COLORS:
            self._link_papers = frozenset((_UNREADABLE,))

    def _shows_text(self) -> bool:
        """Whether text here is visible and has a size."""
        while self._sized_at and self._open[self._sized_at[-1]].style.size is None:
            self._sized_at.pop()
        return self._visibility() == "visible" and (
            not self._sized_at or self._open[self._sized_at[-1]].style.size == "own"
        )

    def _track_visibility(self) -> None:
        """Start or end a hidden range where the text turns invisible or visible."""
        by = None
        if not self._shows_text():
            hiding = self._sized_at[-1:] if self._visibility() == "visible" else []
            hiding = hiding or self._visibility_at[-1:]
            by = "style" if hiding == [len(self._open) - 1] else "around"
            if by == "style" and self._open[-1].style.final_text:
                by = "final"
        if by != self._invisible_by:
            if self._invisible_by and self._invisible_from < self._pos:
                self._styled_ranges[self._invisible_by].append((self._invisible_from, self._pos))
            self._invisible_from, self._invisible_by = self._pos, by
        blended = self._colors_here()[3] or bool(self._changed and self._changed[-1][-2])
        if blended and self._blended_from is None:
            self._blended_from = self._pos
        elif not blended and self._blended_from is not None:
            self._doubtful_ranges.append((self._blended_from, self._pos))
            self._blended_from = None

    def _merge_hidden_ranges(self) -> None:
        if self._reads_tags_as_text() and self._text_end >= 0:
            self._root.doubtful = True  # As in handle_endtag().
        # As in a browser, an element without an end tag hides all that follows.
        self._close_from(0)
        if self._root.unseen:
            self._hidden_ranges = [(0, self._pos)]
        # A rule that shows one of <html> and <body> does not show the other.
        for kind in self._root_hidden_by.values():
            self._styled_ranges[kind].append((0, self._pos))
        if self._covers:
            # What a box covers cannot be told without a layout, but it is outside the box.
            # Some filings hold all their text in one.
            text = self.canonical_text
            start, end = self._covers
            self._root.doubtful |= bool(text[:start].strip() or text[end:].strip())
        if self._low_from is not None and self._lies_under:
            self._doubtful_ranges.append((self._low_from, self._pos))
        if self._root.doubtful:
            self._doubtful_ranges = [(0, self._pos)]
        for sheet in self._sheets:
            self._shown |= _may_show("".join(sheet))
        surely, unsure = list(self._hidden_ranges), list(self._doubtful_ranges)
        for kind, ranges in self._styled_ranges.items():
            (unsure if kind in self._shown else surely).extend(ranges)
        self._hidden = self._merged(surely)
        self._unsure = self._merged(surely + unsure)

    def _merged(self, ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
        merged: list[tuple[int, int]] = []
        for start, end in sorted(ranges):
            if merged and start <= merged[-1][1]:
                start, end = merged[-1][0], max(end, merged[-1][1])
                merged.pop()
            merged.append((start, end))
        text = self.canonical_text
        return [(a, b) for a, b in merged if text[a:b].strip(_ZERO_WIDTH + " \n")]

    def visible_parts(self, start: int, end: int, *, surely: bool = False) -> list[tuple[int, int]]:
        """Split a range around the text that the filing hides, or may hide."""
        return _outside(self._unsure if surely else self._hidden, start, end)

    def _skip_hidden_titles(self) -> None:
        """Let the first block that shows be the title of a heading without an end tag."""
        text = self.canonical_text
        titles = []
        for section in self.sections:
            before = section.start_char
            for end in section.ends:
                parts = self.visible_parts(before, end)
                if any(text[a:b].strip(_ZERO_WIDTH + " \n") for a, b in parts):
                    if end > section.ends[0]:
                        section.heading = text[section.start_char : end].strip()
                        titles.append((section.start_char, end))
                    break
                before = end
        if titles:
            self.paragraph_ranges = [
                (start, end)
                for start, end in self.paragraph_ranges
                if start not in self._run_starts
                or not (at := bisect_right(titles, (start, self._pos)))
                or start >= titles[at - 1][1]
            ]

    def _cut_hidden_text(self) -> None:
        text = self.canonical_text
        visible: list[tuple[int, int]] = []
        for start, end in self.paragraph_ranges:
            # Losing a passage is safer than citing one that a reader may not see. Rows,
            # headings and each <p> were cited before, and doubt does not remove them.
            run = start in self._run_starts
            parts = self.visible_parts(start, end, surely=run)
            # As in _end_run, but the letter must be one that the reader sees as such.
            letters = (piece for a, b in parts for piece in _outside(self._signs, a, b))
            if not run or any(any(map(str.isalpha, text[a:b])) for a, b in letters):
                if run:
                    parts = [piece for a, b in parts for piece in _split_long(text, a, b)]
                visible += parts
        self.paragraph_ranges = visible

    def _drop_hidden_sections(self) -> None:
        text = self.canonical_text
        headings, self.sections = self.sections[1:], self.sections[:1]
        self._section_stack = [0]
        moved = [0]  # Old section index -> the section that is open without it.
        for section in headings:
            start = section.start_char
            parts = self.visible_parts(start, start + len(section.heading))
            heading = "".join(text[a:b] for a, b in parts).strip()
            if heading.strip(_ZERO_WIDTH + " \n"):
                self._open_section(section.level, heading, start)
            moved.append(len(self.sections) - 1)
        for table in self.tables:
            table.section_index = moved[table.section_index]

    def close(self) -> None:
        super().close()
        self._end_run(self._pos)
        if self._heading_start is not None:  # No tag ended it.
            self._close_heading()
        self._merge_hidden_ranges()
        self._skip_hidden_titles()
        self._cut_hidden_text()
        self._drop_hidden_sections()

    # -- HTMLParser hooks --------------------------------------------------------

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._starts = False
        attr_map = dict(reversed(attrs))  # The first of two equal names counts.
        tag = self._usual(tag)
        if tag in _TEXT_TAGS and (self._in_drawing() or self._open_at["select"]):
            self._root.doubtful = True  # There a browser reads the tags in it.
        template = self._innermost("template")
        shadow = template >= 0 and self._open[template].shadow
        self._root.doubtful |= shadow  # As above.
        # What an ordinary one holds changes nothing on the page, and nor does mere text.
        inert = (template >= 0 and not shadow) or self._reads_tags_as_text()
        if tag == "style":
            self._sheet = []
        if not inert and (tag == "style" or "stylesheet" in (attr_map.get("rel") or "").lower()):
            self._root.doubtful = True  # Its rules may hide any text.
            if tag == "link":
                self._shown.update(_MAY_SHOW)
            elif tag == "style":
                self._sheets.append(self._sheet)
        if (
            not inert
            and tag == "meta"
            and (attr_map.get("name") or "").strip().lower() == "color-scheme"
        ):
            self._root.doubtful |= "dark" in (attr_map.get("content") or "").lower()
        if tag == "ix:header":
            self._note_frames(tag, attr_map)
            self._in_ix_header = True
            return
        if self._in_ix_header:
            self._note_frames(tag, attr_map)
            self._start_header_tag(tag, attr_map)
            return
        if self._reads_tags_as_text() and not tag.startswith("ix:"):
            if tag in _BLOCK_TAGS:
                self._newline()
            return
        before = self._pos
        if tag not in _INLINE_TAGS:
            self._starts_line = True
            here = self._around(len(self._open))
            around = self._open[here] if here >= 0 else None
            self._surely_starts_line |= (
                tag == "br"
                and "hidden" not in attr_map
                and _BREAK_STYLE.fullmatch((attr_map.get("style") or "").lower()) is not None
                and not (around and (around.unshown or around.beside))
            )
            if around and (around.low or (around.thin and tag != "br")):
                self._low_is_rough = self._low_holds = True
        if tag in _BLOCK_TAGS:
            self._newline()
        self._block_ended = False
        self._line_ended = False
        self._pushed = ""
        self._open_element(tag, attr_map)
        # It may have ended another one with this name. A void tag is closed again by now.
        opened = self._pushed == tag and tag not in _VOID_TAGS
        if self._line_ended:
            self._end_run(before)
        if tag in _TEXT_TAGS and opened:
            text = self.get_starttag_text() or ""
            if self._open[-1].foreign and text.endswith("/>"):  # In a drawing it ends at once.
                self._text_end = self._offset()
            else:
                after = self._offset() + len(text)
                end = _TEXT_ENDS[tag].search(self._source, after)
                self._text_end = end.start() if end else -1
                if tag == "script":
                    held = self._source[after : end and end.start()]
                    self._root.doubtful |= _holds_script(held)
        inline = self._continues_line(len(self._open) - 1, tag) and not self._block_ended
        if tag in _ENDS_PARAGRAPH:
            if not inline:
                self._end_run(before)
        elif opened and self._breaks(len(self._open) - 1):
            self._end_run(before)
        self._end_heading_left_open(tag)
        if tag in _HEADING_LEVELS:
            self._heading_start, self._heading_ends = self._pos, []
            self._heading_level = _HEADING_LEVELS[tag]
        elif tag == "p":
            self._block_start = self._pos
        elif tag == "table":
            self._table_stack.append(
                _TableState(
                    order=self._table_count,
                    section_index=self._section_stack[-1],
                    heading_start=self._heading_start,
                )
            )
            self._table_count += 1
        elif self._table_stack and tag == "caption":
            table = self._table_stack[-1]
            table.in_caption = True
            table.cell_parts = []
        elif self._table_stack and tag == "tr":
            table = self._table_stack[-1]
            table.current_row = []
            table.row_start = self._pos
            table.current_row_is_header = True
        elif self._table_stack and tag in ("td", "th"):
            table = self._table_stack[-1]
            table.cell_parts = []
            if tag == "td":
                table.current_row_is_header = False
        elif tag == "ix:nonfraction":
            self._fact_stack.append(
                (
                    {
                        "name": attr_map.get("name"),
                        "contextref": attr_map.get("contextref"),
                        "unitref": attr_map.get("unitref"),
                        "scale": attr_map.get("scale"),
                        "decimals": attr_map.get("decimals"),
                        "sign": attr_map.get("sign"),
                        "format": attr_map.get("format"),
                        "nil": attr_map.get("xsi:nil"),
                    },
                    self._pos,
                )
            )

    def unknown_decl(self, data: str) -> None:
        # In a drawing, a browser reads a CDATA section to its own end.
        self._root.doubtful |= self._in_drawing()

    def handle_decl(self, decl: str) -> None:
        """Browsers read a page with an old doctype, or with none, by other rules."""
        found = _DOCTYPE.fullmatch(decl.lower())
        if found and self._starts:
            public, system = (found[1] or "")[1:-1], found[2]
            old = (system or "")[1:-1] == _QUIRKS_SYSTEM or _QUIRKS.match(public)
            old = old or (
                system is None
                and public.startswith(
                    ("-//w3c//dtd html 4.01 transitional//", "-//w3c//dtd html 4.01 frameset//")
                )
            )
            self._doctype = not old
        self._starts = False

    def feed(self, data: str) -> None:
        self._source = data  # It comes in one piece.
        if re.search(r"<(?:style|link)\b", data, re.IGNORECASE):
            self._variables.add("?")
        super().feed(data)

    def _offset(self) -> int:
        """Where the tag that is read here starts in the source."""
        if not self._lines:
            self._lines = [0, *(found.end() for found in re.finditer("\n", self._source))]
        line, column = self.getpos()
        return self._lines[line - 1] + column

    def _usual(self, tag: str) -> str:
        """The name of this start tag, as HTML has another one for images."""
        return "img" if tag == "image" and not self._in_drawing() else tag

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = self._usual(tag)
        if tag in ("template", *_TEXT_TAGS) and not self._in_ix_header and not self._in_drawing():
            self.handle_starttag(tag, attrs)  # An element holds only one <template> that shows.
            return
        ends = tag in ("svg", "math") or self._in_drawing()
        # HTML ignores the slash, so the element stays open.
        self._slashed = not ends and tag not in _VOID_TAGS
        super().handle_startendtag(tag, attrs)
        if self._opened_twice is not None:
            self._opened_twice.before = None
        self._opened_twice = None
        self._slashed = False
        ends = tag in ("svg", "math") or self._in_drawing()
        if ":" not in tag and not self._in_ix_header and not ends and tag not in _VOID_TAGS:
            self._reopened = tag
            self._open_element(tag, dict(reversed(attrs)))
            self._reopened = ""

    def handle_endtag(self, tag: str) -> None:
        self._starts = False
        if tag in ("body", "br", "html") and not self._reads_tags_as_text():
            self._end_head()
            self._in_body |= self._innermost("template") < 0
            self._rule_out_frames(tag == "br")  # It makes a line.
        # These end a drawing in a browser, and may end more with it.
        self._root.doubtful |= tag in ("br", "p") and self._in_drawing()
        if tag == "ix:header":
            self._in_ix_header = False
            return
        if self._in_ix_header:
            # It ends the header too, which is not worked out here.
            self._root.doubtful |= tag in ("template", *_TEXT_TAGS) and bool(self._open_at[tag])
            self._end_header_tag(tag)
            return
        if self._reads_tags_as_text() and tag not in _TEXT_TAGS and not tag.startswith("ix:"):
            if tag in _BLOCK_TAGS:
                self._newline()
            return
        if tag in _TEXT_TAGS and self._open_at[tag] and self._offset() != self._text_end:
            self._root.doubtful = True  # A browser ends the text elsewhere, as in an attribute.
        index = self._innermost(tag)
        inline = self._continues_line(index, tag)
        breaks = index >= 0 and tag not in _ENDS_PARAGRAPH and self._breaks(index)
        self._block_ended = self._line_ended = False
        self._close_element(tag)
        breaks = breaks or self._line_ended
        self._starts_line |= breaks or tag not in _INLINE_TAGS
        if breaks or (tag in _ENDS_PARAGRAPH and (self._block_ended or not inline)):
            self._end_run(self._pos)
        if tag == "template":  # It ends the table and the heading left open in it.
            del self._table_stack[len(self._open_at["table"]) :]
            if not any(map(self._open_at.__getitem__, _HEADING_LEVELS)):
                self._heading_start = None
        if tag not in _HEADING_LEVELS:
            self._end_heading_left_open(tag)
        if tag in _HEADING_LEVELS and self._heading_start is not None:
            # All of its text is the heading, but a <p> in it is a passage too.
            inside: list[tuple[int, int]] = []
            while self.paragraph_ranges and self.paragraph_ranges[-1][0] >= self._heading_start:
                inside.append(self.paragraph_ranges.pop())
            kept = [found for found in reversed(inside) if found[0] not in self._run_starts]
            self.paragraph_ranges += kept
            self._heading_ends = []
            self._close_heading()
        elif tag == "p" and self._block_start is not None:
            end = self._pos
            if end > self._block_start:
                # The paragraph already covers the blocks and runs inside it.
                while self.paragraph_ranges and self.paragraph_ranges[-1][0] >= self._block_start:
                    self.paragraph_ranges.pop()
                self.paragraph_ranges.append((self._block_start, end))
                self._run_starts.discard(self._block_start)
            self._block_start = None
        elif self._table_stack and tag == "caption":
            table = self._table_stack[-1]
            table.caption = "".join(table.cell_parts or []).strip() or None
            table.cell_parts = None
            table.in_caption = False
        elif self._table_stack and tag in ("td", "th"):
            table = self._table_stack[-1]
            if table.current_row is not None:
                table.current_row.append("".join(table.cell_parts or []).strip())
            table.cell_parts = None
        elif self._table_stack and tag == "tr":
            table = self._table_stack[-1]
            row = table.current_row
            if row is not None:
                if table.current_row_is_header and not table.headers:
                    table.headers = row
                else:
                    table.rows.append(row)
                    table.row_ranges.append((table.row_start, self._pos))
            table.current_row = None
        elif self._table_stack and tag == "table":
            # Pop the innermost table; the outer table (if any) resumes with
            # its rows intact.
            self.tables.append(self._table_stack.pop())
        elif tag == "ix:nonfraction" and self._fact_stack:
            attr_map, start = self._fact_stack.pop()
            self.raw_facts.append(
                _RawFactState(
                    attrs=attr_map,
                    start=start,
                    end=self._pos,
                )
            )
        if tag in _BLOCK_TAGS:
            self._newline()

    def _note_turn(self, around: _OpenElement | None) -> None:
        """Doubt the block here, as a sign in its text turns around what follows in it."""
        if around is not None and (around.unboxed or around.tag in _MUTE_TAGS):
            return
        block = self._open[self._blocks_at[-1]] if self._blocks_at else None
        if block is None or not block.style.alone:
            self._root.doubtful = True
        else:
            block.boxed = True

    def handle_data(self, data: str) -> None:
        if self._starts:
            # A browser takes off a byte order mark, if the page starts with it.
            marked = self._source.startswith("\ufeff") and self.getpos() == (1, 0)
            self._starts = not data[marked:].strip(" \t\r\n\f")
        if data.strip(" \t\r\n\f\0"):  # A browser takes a non-breaking space for text.
            self._end_head()
            # The rules of HTML take a <title> for part of the head, but not one in a drawing.
            if not self._reads_tags_as_text() or self._open[-1].foreign:
                self._in_body |= self._innermost("template") < 0
                self._rule_out_frames(True)
        if self._in_ix_header:
            if self.cdata_elem == "style":
                self._sheet.append(data)
            if self._capture_kind is not None:
                self._capture_parts.append(data)
            return
        if not data.isspace():
            self._reopen()  # Unclosed formatting tells how the text looks, and whether it shows.
        here = self._around(len(self._open))
        around = self._open[here] if here >= 0 else None
        if not data.isascii() and not _RIGHT_TO_LEFT.isdisjoint(
            map(unicodedata.bidirectional, set(data))
        ):
            self._note_turn(around)
        signs = around is not None and around.symbols and _shows_signs(data)
        if self._table_stack and self._table_stack[-1].cell_parts is not None:
            cell_parts = self._table_stack[-1].cell_parts
            normalized = " ".join(data.split())
            if normalized:
                if cell_parts and not cell_parts[-1].endswith(" "):
                    cell_parts.append(" ")
                cell_parts.append(normalized)
        elif not self._table_stack and (self._heading_start is None or self._heading_ends):
            if self._run_start is None and not data.isspace():
                # After text in the same line, a space comes first.
                self._run_start = self._pos + (
                    bool(self._parts) and not self._parts[-1].endswith((" ", "\n"))
                )
            self._run_has_letter |= not signs and any(map(str.isalpha, data))
        if self._open_at["style"]:
            self._sheet.append(data)
        spaces = around.white_space if around else "normal"
        keeps = spaces not in ("normal", "nowrap", "initial")
        self._starts_line |= keeps and "\n" in data[: len(data) - len(data.lstrip())]
        if not data.isspace():
            text = data.strip(_ZERO_WIDTH + " \n\xa0")
            self._soft_break |= not text and not _SOFT_BREAKS.isdisjoint(data)
            if text and not self._inert_at and self._shows_text():
                self._note_overlap(text, data, around)
                self._starts_line |= keeps and "\n" in data[len(data.rstrip()) :]
        elif around and around.thin and not self._inert_at and self._shows_text():
            self._line_gap = True
        if around is not None:
            self._fill_line(data, around)
            if data.strip(" \t\r\n\f"):
                self._check_line(around)
        start = self._pos
        self._append_data(data)
        if signs:
            self._signs.append((start, self._pos))
            if len(data.strip(_ZERO_WIDTH + " \n\xa0")) > 3:
                self._doubtful_ranges.append((start, self._pos))

    # -- headings / sections -------------------------------------------------------

    def _end_heading_left_open(self, tag: str) -> None:
        """End a heading without an end tag of its own where the element around it ends.

        The blocks after the first one with text are not part of it.
        """
        if self._heading_start is None:
            return
        others = sum(len(self._open_at[heading]) for heading in _HEADING_LEVELS)
        if tag in _HEADING_LEVELS:
            others -= 1  # The tag has just opened this one.
        if others <= 0:
            self._close_heading()

    def _close_heading(self) -> None:
        start = self._heading_start if self._heading_start is not None else self._pos
        end = self._heading_ends[0] if self._heading_ends else self._pos
        heading = self.canonical_text[start:end].strip()
        level = self._heading_level
        self._heading_start = None
        if heading:
            self._open_section(level, heading, start)
            self.sections[-1].ends = self._heading_ends

    def _open_section(self, level: int, heading: str, start: int) -> None:
        while len(self._section_stack) > 1 and (
            self.sections[self._section_stack[-1]].level >= level
        ):
            self._section_stack.pop()
        parent_index = self._section_stack[-1]
        section = _MutableSection(
            heading=heading,
            heading_path=(*self.sections[parent_index].heading_path, heading),
            level=level,
            order=len(self.sections),
            start_char=start,
            parent_index=parent_index,
        )
        self.sections.append(section)
        self._section_stack.append(section.order)

    # -- iXBRL header (contexts and units) ------------------------------------------

    def _start_header_tag(self, tag: str, attr_map: dict[str, str | None]) -> None:
        if self._capture_kind == "dimension-member":
            # A typed member is one element holding text. Flattening several
            # would let different members share a value.
            self._capture_elements += 1
            if self._capture_elements > 1:
                raise ParseError(
                    ReasonCode.UNKNOWN_CONTEXT,
                    f"context '{self._context_id}' has a dimension member with nested or "
                    f"repeated elements ({tag}); only a single text value is supported",
                )
        if tag == "xbrli:context":
            self._context_id = attr_map.get("id")
            self._context_period = {}
            self._context_dims = {}
        elif tag in ("xbrli:instant", "xbrli:startdate", "xbrli:enddate"):
            self._capture_kind = tag.removeprefix("xbrli:")
            self._capture_parts = []
        elif tag in ("xbrldi:explicitmember", "xbrldi:typedmember"):
            self._capture_kind = "dimension-member"
            self._capture_parts = []
            self._capture_elements = 0
            self._capture_dimension = attr_map.get("dimension")
        elif tag == "xbrli:unit":
            self._unit_id = attr_map.get("id")
            self._in_unit = True
            self._unit_measures = _empty_unit_measures()
            self._unit_side = _UNIT_TOP
            self._unit_divide_seen = False
            self._unit_sides_seen.clear()
        elif tag in ("xbrli:divide", "xbrli:unitnumerator", "xbrli:unitdenominator") and (
            not self._in_unit
        ):
            # Same class as a misplaced numerator inside a unit: reject with the
            # typed error so the job is quarantined, not crashed.
            raise ParseError(
                ReasonCode.UNKNOWN_UNIT,
                f"{tag} appears outside an xbrli:unit; the ix:header resources are malformed",
            )
        elif tag == "xbrli:divide":
            if self._unit_divide_seen:
                self._malformed_unit("has more than one xbrli:divide")
            self._unit_divide_seen = True
            self._unit_side = _UNIT_DIVIDE
        elif tag in ("xbrli:unitnumerator", "xbrli:unitdenominator"):
            side = _UNIT_NUMERATOR if tag == "xbrli:unitnumerator" else _UNIT_DENOMINATOR
            if self._unit_side != _UNIT_DIVIDE or side in self._unit_sides_seen:
                self._malformed_unit(f"has a misplaced or repeated {tag}")
            self._unit_sides_seen.add(side)
            self._unit_side = side
        elif tag == "xbrli:measure":
            self._capture_kind = "measure"
            self._capture_parts = []

    def _end_header_tag(self, tag: str) -> None:
        captured = "".join(self._capture_parts).strip()
        if tag in ("xbrli:instant", "xbrli:startdate", "xbrli:enddate"):
            kind = tag.removeprefix("xbrli:")
            try:
                self._context_period[kind] = date.fromisoformat(captured)
            except ValueError as exc:
                raise ParseError(
                    ReasonCode.INVALID_PERIOD_DATE,
                    f"context '{self._context_id}' has unparseable {kind} "
                    f"value {captured!r}; expected an ISO date",
                ) from exc
            self._capture_kind = None
        elif tag in ("xbrldi:explicitmember", "xbrldi:typedmember"):
            # A typed member holds its value in a child element. Keep its axis
            # even when that is empty: without it the fact would pass for a
            # company total (issue #477).
            if self._capture_dimension and (captured or tag == "xbrldi:typedmember"):
                self._context_dims[self._capture_dimension] = captured
            self._capture_kind = None
            self._capture_dimension = None
        elif tag == "xbrli:measure":
            if self._unit_side == _UNIT_DIVIDE:
                self._malformed_unit("has an xbrli:measure directly inside xbrli:divide")
            if self._unit_id and captured:
                self._unit_measures[self._unit_side].append(captured)
            self._capture_kind = None
        elif tag in ("xbrli:unitnumerator", "xbrli:unitdenominator"):
            self._unit_side = _UNIT_DIVIDE
        elif tag == "xbrli:divide":
            self._unit_side = _UNIT_TOP
        elif tag == "xbrli:context":
            if self._context_id:
                self.contexts[self._context_id] = XbrlContext(
                    id=self._context_id,
                    instant=self._context_period.get("instant"),
                    start=self._context_period.get("startdate"),
                    end=self._context_period.get("enddate"),
                    dimensions=MappingProxyType(dict(self._context_dims)),
                )
            self._context_id = None
        elif tag == "xbrli:unit":
            if self._unit_id:
                composed = self._compose_unit()
                if composed:
                    self.units[self._unit_id] = composed
            self._unit_id = None
            self._in_unit = False

    def _malformed_unit(self, problem: str) -> NoReturn:
        raise ParseError(
            ReasonCode.UNKNOWN_UNIT,
            f"unit '{self._unit_id}' {problem}; the ix:header resources are malformed",
        )

    def _compose_unit(self) -> str:
        """Compose the unit's measures into one deterministic string.

        A plain unit stays its single measure. Several measures on one side
        multiply: they are sorted (multiplication commutes) and joined with
        ``*``. An ``xbrli:divide`` renders ``numerator/denominator``. A divide
        missing a side, or mixed with top-level measures, is rejected rather
        than silently keeping one measure (issue #411).
        """
        top = self._unit_measures[_UNIT_TOP]
        numerator = self._unit_measures[_UNIT_NUMERATOR]
        denominator = self._unit_measures[_UNIT_DENOMINATOR]
        if not self._unit_divide_seen:
            return "*".join(sorted(top))
        if top:
            self._malformed_unit("mixes top-level xbrli:measure with xbrli:divide")
        if not numerator or not denominator:
            self._malformed_unit("has an xbrli:divide without both a numerator and a denominator")
        return "*".join(sorted(numerator)) + "/" + "*".join(sorted(denominator))


def _trim_range(text: str, start: int, end: int) -> tuple[int, int]:
    """Shrink a range so it covers no leading/trailing whitespace."""
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def _outside(ranges: list[tuple[int, int]], start: int, end: int) -> list[tuple[int, int]]:
    """Split a range around those of these that lie in it. They are in order, and apart."""
    parts = []
    cut = bisect_right(ranges, start, key=lambda found: found[1])
    while cut < len(ranges) and ranges[cut][0] < end:
        parts.append((start, ranges[cut][0]))
        start, cut = ranges[cut][1], cut + 1
    return [(a, b) for a, b in (*parts, (start, end)) if a < b]


def _split_long(text: str, start: int, end: int) -> list[tuple[int, int]]:
    """Split a range between words where it is too long to embed."""
    pieces: list[tuple[int, int]] = []
    while True:
        start, end = _trim_range(text, start, end)
        limit = text[start : min(end, start + _MAX_RUN_BYTES)].encode()[:_MAX_RUN_BYTES]
        cut = start + len(limit.decode(errors="ignore"))
        if cut >= end:
            return [*pieces, (start, end)]
        if not text[cut].isspace():
            space = max(text.rfind(" ", start, cut), text.rfind("\n", start, cut))
            cut = space if space > start else cut
        pieces.append((start, cut))
        start = cut


def parse_filing(
    raw: bytes, *, id_seed: str | None = None, content_hash: str | None = None
) -> ParsedDocument:
    """Parse filing bytes into hierarchy, spans, tables, and raw iXBRL facts.

    ``id_seed`` scopes the deterministic UUIDv5 identifiers; the pipeline
    passes the document-version id so section/span ids are unique per parsed
    version while staying byte-for-byte stable across identical reruns. The
    default seed (content hash + parser version) keeps standalone parses
    reproducible.

    ``content_hash`` (``sha256:<hex>``) lets the caller pass the hash it
    already computed so the bytes are hashed exactly once end-to-end; when
    omitted the parser computes it.
    """
    if content_hash is None:
        content_hash = "sha256:" + sha256_hex(raw)
    seed = id_seed if id_seed is not None else f"{content_hash}|{PARSER_VERSION}"
    try:
        html = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ParseError(
            ReasonCode.ENCODING_ERROR,
            f"source is not valid UTF-8 (byte offset {exc.start}); "
            "re-fetch the document or register the correct encoding",
        ) from exc

    parser = _FilingHTMLParser()
    parser.feed(html)
    parser.close()

    text = parser.canonical_text
    if not text.strip():
        raise ParseError(
            ReasonCode.EMPTY_DOCUMENT,
            "no textual content found after parsing; the source is likely "
            "truncated or not an HTML filing",
        )

    facts_at = {
        _trim_range(text, fact.start, fact.end)
        for fact in parser.raw_facts
        if not _is_nil(fact.attrs)
    }
    whole_facts: list[tuple[int, int]] = []  # Those that overlap count as one.
    for start, end in sorted(facts_at):
        if whole_facts and start < whole_facts[-1][1]:
            start, end = whole_facts[-1][0], max(end, whole_facts.pop()[1])
        whole_facts.append((start, end))

    def fact_around(start: int) -> tuple[int, int] | None:
        before = bisect_right(whole_facts, start, key=lambda found: found[0]) - 1
        return whole_facts[before] if before >= 0 and start < whole_facts[before][1] else None

    total = len(text)
    section_ids: list[str] = []
    sections: list[Section] = []
    ordered = parser.sections
    for section in ordered:
        section_ids.append(str(uuid.uuid5(ID_NAMESPACE, f"{seed}|section|{section.order}")))
    # A fact lies in one section: that of the first heading in it. Those of others follow it.
    starts = [0]
    for before, section in itertools.pairwise(ordered):
        fact_range = fact_around(section.start_char)
        if fact_range is None:
            starts.append(section.start_char)
        else:
            starts.append(fact_range[before.start_char >= fact_range[0] and len(starts) > 1])
    for index, section in enumerate(ordered):
        parent_id = section_ids[section.parent_index] if section.parent_index is not None else None
        sections.append(
            Section(
                id=section_ids[index],
                parent_id=parent_id,
                heading=section.heading,
                heading_path=section.heading_path,
                order=section.order,
                start_char=starts[index],
                end_char=starts[index + 1] if index + 1 < len(starts) else total,
            )
        )

    span_by_range: dict[tuple[int, int], SourceSpan] = {}

    def section_at(start: int) -> Section:
        # A heading starts its section where it opens, but only once it ends.
        return sections[bisect_right(starts, start) - 1]

    def add_span(start: int, end: int, span_id: str | None = None) -> SourceSpan:
        # The UUID identifies a range, which a fact and a paragraph may share.
        key = (start, end)
        if key in span_by_range:
            return span_by_range[key]
        covered = text[start:end]
        if span_id is None:
            span_id = str(uuid.uuid5(ID_NAMESPACE, f"{seed}|span|{start}|{end}"))
        span = SourceSpan(
            id=span_id,
            section_id=section_at(start).id,
            start_char=start,
            end_char=end,
            text_hash=text_hash(covered),
            text=covered,
        )
        span_by_range[key] = span
        return span

    # Register rows first so a paragraph or fact with the same range shares
    # the row's anchor. The version-scoped table UUID and original body index
    # are available to retrieval without changing tables_meta.rows.
    tables: list[ExtractedTable] = []
    for table in sorted(parser.tables, key=lambda t: t.order):
        table_id = uuid.uuid5(ID_NAMESPACE, f"{seed}|table|{table.order}")
        table_section = (
            sections[table.section_index]
            if table.heading_start is None
            else section_at(table.heading_start)
        )
        if table.row_ranges:  # A fact may have moved the section away from its heading.
            first_row = _trim_range(text, *table.row_ranges[0])[0]
            heading_at = first_row if table.heading_start is None else table.heading_start
            if fact_around(first_row) or fact_around(heading_at):
                table_section = section_at(first_row)
        tables.append(
            ExtractedTable(
                id=str(table_id),
                section_id=table_section.id,
                order=table.order,
                caption=table.caption,
                headers=tuple(table.headers),
                rows=tuple(tuple(row) for row in table.rows),
            )
        )
        for index, (start, end) in enumerate(table.row_ranges):
            start, end = _trim_range(text, start, end)
            if not table_section.start_char <= start < end <= table_section.end_char:
                continue
            # Block tags introduce newlines. Nested tables contribute text
            # to the rendering but not the outer cells: never cite that mix.
            if text[start:end].split() != " ".join(table.rows[index]).split():
                continue
            # Nor a row with text that the reader cannot see: a span has no gaps.
            # A fact keeps its span, so a row with only that fact keeps its anchor:
            # without it, retrieval would take the hidden figure for prose.
            if (start, end) not in facts_at and parser.visible_parts(start, end) != [(start, end)]:
                continue
            add_span(start, end, str(uuid.uuid5(table_id, f"row|{index}")))

    for start, last in parser.paragraph_ranges:
        while start < last:  # A heading inside it splits it.
            stop = min(last, section_at(start).end_char)
            first, end = _trim_range(text, start, stop)
            if end > first:
                add_span(first, end)
            start = stop

    facts: list[InlineFact] = []
    diagnostics: list[str] = []
    # Stable document order regardless of nesting (inner facts close first).
    ordered_raw_facts = sorted(parser.raw_facts, key=lambda f: (f.start, -f.end))
    for raw_fact in ordered_raw_facts:
        attrs = raw_fact.attrs
        start, end = _trim_range(text, raw_fact.start, raw_fact.end)
        concept = attrs.get("name")
        is_nil = _is_nil(attrs)
        if is_nil or end <= start:
            # A nil or content-empty fact (commonly a self-closing element)
            # must not quarantine the filing: skip it and record a per-fact
            # diagnostic instead (see module docstring for the rationale).
            diagnostics.append(
                f"skipped {'nil' if is_nil else 'empty'} inline fact "
                f"'{concept or '(unnamed)'}' at chars {start}-{end}"
            )
            continue
        context_ref = attrs.get("contextref")
        unit_ref = attrs.get("unitref")
        if not concept or not context_ref or not unit_ref:
            raise ParseError(
                ReasonCode.INCOMPLETE_FACT,
                f"inline fact at chars {start}-{end} is missing one of "
                "name/contextRef/unitRef; the iXBRL markup is malformed",
            )
        if context_ref not in parser.contexts:
            raise ParseError(
                ReasonCode.UNKNOWN_CONTEXT,
                f"inline fact '{concept}' references undefined context "
                f"'{context_ref}'; the ix:header resources are missing or "
                "truncated",
            )
        if unit_ref not in parser.units:
            raise ParseError(
                ReasonCode.UNKNOWN_UNIT,
                f"inline fact '{concept}' references undefined unit "
                f"'{unit_ref}'; the ix:header resources are missing or "
                "truncated",
            )
        scale_text = attrs.get("scale")
        try:
            scale = int(scale_text) if scale_text else 0
        except ValueError as exc:
            raise ParseError(
                ReasonCode.INVALID_SCALE,
                f"inline fact '{concept}' has non-integer scale {scale_text!r}",
            ) from exc
        span = add_span(start, end)
        facts.append(
            InlineFact(
                concept=concept,
                context_ref=context_ref,
                unit_ref=unit_ref,
                scale=scale,
                decimals=attrs.get("decimals"),
                sign=attrs.get("sign"),
                format=attrs.get("format"),
                raw_text=text[start:end],
                span_id=span.id,
                section_id=span.section_id,
                start_char=start,
                end_char=end,
            )
        )

    return ParsedDocument(
        content_hash=content_hash,
        parser_version=PARSER_VERSION,
        text=text,
        sections=tuple(sections),
        spans=tuple(span_by_range.values()),
        tables=tuple(tables),
        contexts=MappingProxyType(dict(parser.contexts)),
        units=MappingProxyType(dict(parser.units)),
        facts=tuple(facts),
        diagnostics=tuple(diagnostics),
    )
