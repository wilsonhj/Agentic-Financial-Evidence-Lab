"""Sink-specific redaction for error text that reaches durable storage.

Two sinks record exception text: ``jobs.error`` (``queue.fail``) and
``extraction_run_steps.error`` (a failed stage record). They need different
policies. Extraction-step errors can contain quoted document values, so their
sanitizer masks every quoted literal. The generic queue also serves ingestion
jobs whose quoted job kinds, tickers, accessions and series IDs are important
to operators, so its sanitizer masks credential shapes without destroying
those identifiers. Queue callers must not interpolate arbitrary payloads.

This lives outside ``fel_workers.extraction`` on purpose: ``queue`` is generic
job infrastructure and must not import from a single job kind's package.

Two rules, both needed:

Both sanitizers collapse whitespace and cap stored text. Credential shapes
(``key=value``, mappings such as ``{'api_key': 'value'}``,
``Authorization: <scheme> <credential>``, ``Bearer <token>`` and URL
userinfo ``scheme://user:pass@host``) are masked in both. Only :func:`redact_error_text`, the
strict extraction-step policy, masks every quoted run positionally.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from heapq import merge
from operator import itemgetter

MAX_ERROR_CHARS = 256
# Redaction input is bounded to this many characters (or four times the output
# limit, if larger) before any pattern runs, so a runaway message cannot make the
# redactor scan megabytes. Every pattern is linear, so the bound is generous: the
# stored text is capped far lower. When the bound cuts the text, the trailing
# partial token is dropped too (see ``_bound``), because a secret cut in half
# no longer matches the credential patterns and whitespace collapse can pull
# text from near the bound into the stored message.
MAX_INPUT_CHARS = 65536
# Whitespace only: a comma or semicolon can sit inside a credential (a DSN
# password, for one), and cutting there would separate it from the ``@`` that
# lets the URL pattern recognise it.
_TOKEN_BOUNDARY = frozenset(" \t\r\n\f\v")
_TRUNCATED = "...[truncated]"

# Every pattern below is linear in the input. Each character of a quoted value
# is matched by exactly one alternative (a backslash pair, or a character that
# is neither a backslash nor the delimiter); keys are one possessive token
# checked for a sensitive word by lookahead, so ``secret-secret-...`` is
# scanned once; and no repeated group can match the same text two ways.
_KEY_CHARS = r"[A-Za-z0-9_-]"
_SENSITIVE_WORD = r"(?:secret|api[_-]?key|password|passwd|token|authorization)"
_KEY_TOKEN = rf"(?={_KEY_CHARS}*?{_SENSITIVE_WORD}){_KEY_CHARS}++"


def _quoted(name: str, *, unclosed_to_line_end: bool = False) -> str:
    """A quoted literal with escapes, as a regex fragment.

    The body has one parse. If no closing quote follows (a value ending in a
    literal backslash, such as ``'C:\\dir\\'``) the fallback runs to the last
    matching quote on the line, which is what the former backtracking did.

    With ``unclosed_to_line_end`` (credential values only), a value without a
    real closing quote is masked to the end of the line instead. That covers a
    value cut by the input bound and a truncated mapping repr such as
    ``{'password': 'SECRET``; without it the bare-value rule would mask only
    the first word. The last-quote fallback is not used here, because an
    escaped quote inside the value (``'a \\' b``) would end the match early and
    leave the later words visible. Quoted values never span lines, so the rest
    of the text is kept. Ordinary quoted literals keep the closing-quote
    requirement, so a lone apostrophe in prose does not mask the rest of its
    line.
    """
    fallback = r"[^\n]*+" if unclosed_to_line_end else rf"[^\n]*(?P={name})"
    return rf"(?P<{name}>['\"])" rf"(?:(?:(?!(?P={name}))[^\\\n]|\\.)*(?P={name})|{fallback})"


# Mapping/JSON reprs put a closing quote between the key and separator. Values
# may use the opposite quote, contain escaped delimiters, or carry a Python
# bytes/string prefix. One pattern covers quoted and unquoted keys; the scanner
# below decides how much of an unquoted value to consume after classifying the
# key, so masking one weak key cannot hide a stronger assignment later on the
# same line.
_CREDENTIAL_ASSIGNMENT = re.compile(
    rf"""
      (?:
        (?P<quoted_key_quote>['"])
        (?P<quoted_key>{_KEY_TOKEN})
        (?P=quoted_key_quote)
        |
        (?P<bare_key>(?<!{_KEY_CHARS}){_KEY_TOKEN})
      )
      \s*[:=]\s*
      (?:
        [bBrRuUfF]{{0,2}}
        {_quoted("value_quote", unclosed_to_line_end=True)}
        |
        # Only consume an opening container delimiter so a weak outer key
        # cannot swallow the first key in a nested mapping.
        (?P<bare_value>(?P<scheme>(?:bearer|basic)\s+)?(?:[{{\[]|[^\s,;}}\]]+|[,;}}\]]))
      )
    """,
    re.IGNORECASE | re.VERBOSE,
)
_LINE_END = re.compile(r"[\r\n]")
_STRONG_CREDENTIAL_SUFFIXES = (
    "secret",
    "secret_key",
    "secretkey",
    "api_key",
    "apikey",
    "access_key",
    "accesskey",
    "password",
    "passwd",
    "token",
    "authorization",
)


_FINAL_METADATA_QUALIFIERS = frozenset(
    {
        "count",
        "len",
        "length",
        "size",
        "type",
        "kind",
        "name",
        "id",
        "status",
        "state",
        "expiry",
        "expires",
        "ttl",
        "url",
        "uri",
    }
)
_CREDENTIAL_KEY_PARTS = frozenset(
    {"secret", "apikey", "password", "passwd", "token", "authorization"}
)


def _clearly_credential_key(key: str) -> bool:
    """Whether an unquoted value may be masked through its line end.

    Broad key detection also catches operational names such as ``token_count``;
    those keep the old one-token mask so diagnostics after them survive. A key
    that is, ends in, or is wholly composed around a credential word is
    unambiguous enough that over-masking the rest of its line is safer than
    exposing part of a multi-word value. Metadata-qualified names such as
    ``api_key_id`` are not themselves credentials, so they keep the old shape.
    """
    normalized = key.lower().replace("-", "_")
    # A plural key can introduce a whole list, not just the opening bracket.
    if normalized.removesuffix("s").endswith(_STRONG_CREDENTIAL_SUFFIXES):
        return True
    parts = [part for part in normalized.split("_") if part]
    if not parts or parts[-1] in _FINAL_METADATA_QUALIFIERS:
        return False
    if any(part in _CREDENTIAL_KEY_PARTS for part in parts):
        return True
    return any(
        parts[index] == "api" and parts[index + 1] == "key" for index in range(len(parts) - 1)
    )


def _assignment_masks(text: str) -> Iterator[tuple[int, int, str]]:
    """Yield assignment ranges in source order with a linear scan.

    Quoted values end at their closing quote (or line end when unclosed). An
    unquoted value for a clearly credential-shaped key, or one explicitly
    prefixed by Bearer/Basic, is ambiguous with ordinary prose; for those the
    scanner skips through the line end. Weak operational names consume only
    their first value token, which keeps following diagnostics readable and
    still allows a later credential on the same line to be seen.
    """
    pos = 0
    for match in _CREDENTIAL_ASSIGNMENT.finditer(text):
        # A key inside the masked line can have its value on the next line.
        if match.end() <= pos:
            continue
        end = match.end()
        value = match.group("bare_value")
        if value is not None:
            key = match.group("quoted_key") or match.group("bare_key")
            # A query string can embed a second, stronger assignment inside
            # the same token; don't expose its suffix or any following words.
            # Container openers are tokens of their own. Never stop the
            # mask at the opening bracket, even for an ambiguous key.
            if (
                value in {"[", "{"}
                or match.group("scheme")
                or "&" in value
                or _clearly_credential_key(key)
            ):
                line_end = _LINE_END.search(text, end)
                end = line_end.start() if line_end is not None else len(text)
        yield match.start(), end, "[redacted]"
        pos = end


_AUTH_SCHEME = re.compile(r"\b(?:bearer|basic)\s+\S[^\r\n]*", re.IGNORECASE)
# ``Authorization: <scheme> <credential...>``: the whole header value is masked,
# not just its first token. A quoted value (mapping/JSON repr) runs to its
# paired closing quote, so multi-token credentials such as Digest parameters or
# ``Token abc SECRET`` are covered; an unquoted value runs to the end of the
# line. This also covers schemes beyond Bearer and Basic.
# The quoted body always succeeds (closing quote, line end or end
# of text), and a lone backslash before a newline is its own alternative.
_AUTHORIZATION_HEADER = re.compile(
    r"""
      (?:(?P<authz_key_quote>['"])authorization(?P=authz_key_quote)|\bauthorization\b)
      \s*[:=]\s*
      (?:
        (?P<authz_quote>['"])
        (?:(?!(?P=authz_quote))[^\\\n]|\\[^\n]|\\(?![^\n]))*
        (?:(?P=authz_quote)|(?=[\r\n])|\Z)
        |
        [^\r\n]*
      )
    """,
    re.IGNORECASE | re.VERBOSE,
)
# ``scheme://user:pass@host`` for any scheme: mask the whole userinfo, up to the
# last ``@`` before ``/``, ``?`` or ``#``, so a password that itself contains
# ``@`` is fully covered. Try the password form first so an embedded @ before
# a space cannot end the match early. Stop at the first colon to scan the
# password only once. Requiring that colon keeps an ordinary URL
# followed by unrelated text and an ``@`` from being treated as credentials.
# The scheme length is bounded so each start position scans a constant window
# (no quadratic backtracking over long ``a+a+a+`` runs).
_URL_USERINFO = re.compile(
    r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]{0,31}://)" r"(?:[^\s:/?#]*:[^/?#\r\n]*@|[^\s/?#]*@)"
)
_QUOTED = re.compile(_quoted("lit_quote"))


def _literal_masks(
    text: str, credentials: list[tuple[int, int, str]]
) -> Iterator[tuple[int, int, str]]:
    """Pair visible quotes without letting a credential open a literal."""
    chars = list(text)
    for start, end, _ in credentials:
        # Preserve offsets and line boundaries for the subsequent range merge.
        chars[start:end] = re.sub(r"[^\r\n]", " ", text[start:end])
    visible = "".join(chars)
    # A credential can contain a stray quote or hide a real closing quote.
    # Merge both pairings independently so neither can consume the opening
    # delimiter of the next literal in the other scan.
    views = (text, visible) if credentials else (text,)
    positions = [0] * len(views)
    for opener in re.finditer(r"""['"]""", visible):
        start = opener.start()
        for index, view in enumerate(views):
            if start < positions[index]:
                continue
            literal = _QUOTED.match(view, start)
            if literal:
                positions[index] = literal.end()
                yield start, literal.end(), "'[redacted]'"


def _mask_credentials(message: str, *, mask_quotes: bool = False) -> str:
    """Combine overlapping masks before changing the original text.

    A URL can overlap a later assignment, and masking a line tail can remove
    a quoted literal's closing delimiter. Each rule needs the intact input.
    Merging a fixed number of ordered streams keeps the scan linear.
    """
    text = str(message)
    masks = merge(
        ((m.start(), m.end(), "[redacted]") for m in _AUTHORIZATION_HEADER.finditer(text)),
        _assignment_masks(text),
        ((m.start(), m.end(), "[redacted]") for m in _AUTH_SCHEME.finditer(text)),
        ((m.end("scheme"), m.end() - 1, "[redacted]") for m in _URL_USERINFO.finditer(text)),
        key=itemgetter(0),
    )
    if mask_quotes:
        credentials = list(masks)
        masks = merge(credentials, _literal_masks(text, credentials), key=itemgetter(0))
    pieces: list[str] = []
    pos = 0
    for start, end, replacement in masks:
        if start >= pos:
            pieces.extend((text[pos:start], replacement))
        pos = max(pos, end)
    pieces.append(text[pos:])
    return "".join(pieces)


def _url_scheme_char(char: str) -> bool:
    return char.isascii() and (char.isalnum() or char in "+.-")


def _partial_url_userinfo_start(text: str) -> int | None:
    """Start of an end-anchored URL credential prefix missing its ``@``.

    This runs only after the input bound has already cut the message. A password
    with spaces leaves a prefix such as ``postgresql://u:FAKE`` after the normal
    whitespace-tail drop. Ordinary host/port text can have the same shape, but
    the message is already truncated; dropping the ambiguous suffix is safer
    than storing part of a password. Only the last ``://`` can reach the end
    because ``/`` ends the userinfo scan, so the check is one linear pass.
    """
    marker = text.rfind("://")
    if marker < 1:
        return None
    start = marker
    while start > 0 and _url_scheme_char(text[start - 1]):
        start -= 1
    scheme = text[start:marker]
    if (
        not scheme
        or len(scheme) > 32
        or not scheme[0].isascii()
        or not scheme[0].isalpha()
        or not all(_url_scheme_char(char) for char in scheme)
    ):
        return None

    rest = text[marker + 3 :]
    # An @ before the cut can be inside the password, not its delimiter.
    if not rest:
        return None
    colon_at: int | None = None
    for index, char in enumerate(rest):
        if char in _TOKEN_BOUNDARY or char in "/?#":
            break
        if char == ":":
            colon_at = index
            break
    if colon_at is None:
        return None
    if any(char in "/?#\r\n" for char in rest[colon_at + 1 :]):
        return None
    return start


def _bound(message: str, limit: int) -> tuple[str, bool]:
    """Cut the input to what can matter, and say whether anything was cut.

    A cut can land inside a credential. The cut-off tail, back to the last
    whitespace, is dropped as well, so no fragment of a
    secret that the patterns can no longer recognise survives the cut.
    """
    text = str(message)
    cap = max(MAX_INPUT_CHARS, 4 * limit)
    if len(text) <= cap:
        return text, False
    end = cap
    while end > 0 and text[end - 1] not in _TOKEN_BOUNDARY:
        end -= 1
    partial_url = _partial_url_userinfo_start(text[:end])
    if partial_url is not None:
        end = partial_url
    return text[:end], True


def _collapse_and_cap(message: str, *, limit: int, cut: bool = False) -> str:
    text = " ".join(message.split())
    if len(text) > limit or (cut and not text.endswith(_TRUNCATED)):
        text = text[: max(0, limit - len(_TRUNCATED))] + _TRUNCATED
    return text


def redact_error_text(message: str, *, limit: int = MAX_ERROR_CHARS) -> str:
    """Strict policy: mask credentials and all quoted document literals."""
    text, cut = _bound(message, limit)
    text = _mask_credentials(text, mask_quotes=True)
    return _collapse_and_cap(text, limit=limit, cut=cut)


def redact_job_error_text(message: str, *, limit: int = MAX_ERROR_CHARS) -> str:
    """Queue policy: mask credentials while retaining operational identifiers.

    This intentionally preserves quoted values. Generic job errors use quoted
    job kinds, tickers, accessions and FRED series IDs for diagnosis; payloads
    and document-derived values must instead be removed at their source.
    """
    text, cut = _bound(message, limit)
    return _collapse_and_cap(_mask_credentials(text), limit=limit, cut=cut)


__all__ = ["MAX_ERROR_CHARS", "redact_error_text", "redact_job_error_text"]
