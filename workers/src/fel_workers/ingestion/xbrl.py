"""XBRL fact normalization (T0104).

Turns raw inline-XBRL occurrences into financial-fact/v1-shaped records:

- decimal string values (never binary floats), with the display scale
  applied so the stored value is the full unscaled amount (output scale 0);
- iXBRL transformation-registry formats resolved through a CLOSED registry
  (``_FORMAT_TRANSFORMS``): num-dot-decimal, num-comma-decimal, fixed-zero,
  fixed-empty (registry policy: reject, never silently zero), numwordsen
  (English number words), with parenthesized-negative and dash-as-zero
  handling; an UNKNOWN format fails closed with ``UNKNOWN_FORMAT`` — never a
  silent guess;
- non-finite decimals (NaN/sNaN/Infinity) rejected fail-closed;
- sign attributes resolved;
- units mapped from XBRL measures (iso4217:USD -> USD);
- instant/duration periods and explicit and typed dimensions from the fact
  context;
- duplicate detection within a filing: facts with one key whose values agree
  within their stated ``decimals`` (XBRL "consistent duplicates", such as a
  table's 1,818 million and the prose's $1.8 billion) link to the most precise
  one and keep their own reported value; conflicting values fail closed; and
- restatement linkage: a fact whose key matches an earlier filing's fact but
  whose canonical value differs records ``restates`` -> the superseded fact id.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date
from decimal import Context, Decimal, InvalidOperation, localcontext
from types import MappingProxyType

from fel_workers.ingestion.errors import NormalizationError, ReasonCode
from fel_workers.ingestion.parser import ID_NAMESPACE, InlineFact, ParsedDocument

__all__ = [
    "NORMALIZER_VERSION",
    "NormalizationError",
    "PriorFact",
    "NormalizedFact",
    "decimal_str",
    "map_unit",
    "parse_fact_value",
    "fact_key",
    "normalize_facts",
]

NORMALIZER_VERSION = "fel-xbrl/1.1.2"

_UNIT_MEASURES = {
    "iso4217:usd": "USD",
    "iso4217:eur": "EUR",
    "iso4217:gbp": "GBP",
    "iso4217:jpy": "JPY",
    "xbrli:shares": "shares",
    "shares": "shares",
    "xbrli:pure": "pure",
    "pure": "pure",
}


@dataclass(frozen=True)
class PriorFact:
    """Canonical fact from an earlier published document version."""

    fact_id: str
    value: str


@dataclass(frozen=True)
class NormalizedFact:
    """financial-fact/v1 record plus persistence-side linkage fields."""

    id: str
    entity_id: str
    document_version_id: str
    concept: str
    label: str | None
    value: str
    unit: str
    scale: int
    period_type: str
    period_instant: date | None
    period_start: date | None
    period_end: date | None
    dimensions: Mapping[str, str]
    source_span_id: str
    reported_or_derived: str
    confidence: float
    fact_key: str
    duplicate_of: str | None
    restates: str | None

    def to_contract(self) -> dict[str, object]:
        """Contract financial-fact/v1 shape (value as decimal string)."""
        period: dict[str, object] = {"type": self.period_type}
        if self.period_type == "instant" and self.period_instant is not None:
            period["instant"] = self.period_instant.isoformat()
        if self.period_start is not None:
            period["start"] = self.period_start.isoformat()
        if self.period_end is not None:
            period["end"] = self.period_end.isoformat()
        record: dict[str, object] = {
            "entity_id": self.entity_id,
            "concept": self.concept,
            "value": self.value,
            "unit": self.unit,
            "scale": self.scale,
            "period": period,
            "dimensions": dict(self.dimensions),
            "source_span_id": self.source_span_id,
            "reported_or_derived": self.reported_or_derived,
            "confidence": self.confidence,
        }
        if self.label is not None:
            record["label"] = self.label
        return record


def decimal_str(value: Decimal) -> str:
    """Render a Decimal as the contract's plain decimal string (no exponent)."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def map_unit(measure: str) -> str:
    """Map an XBRL unit to the contract unit label.

    ``measure`` is a single measure or the parser's composed form: measures
    joined with ``*`` (multiply) and one ``/`` between numerator and
    denominator (``iso4217:USD/xbrli:shares`` becomes ``USD/shares``). Each
    measure is mapped independently, so single-measure units are unchanged.
    """
    return "/".join(
        "*".join(_UNIT_MEASURES.get(m.lower(), m) for m in side.split("*"))
        for side in measure.split("/")
    )


class _ValueRejected(Exception):
    """Internal: a transform rejects the value with a stable reason code."""

    def __init__(self, reason_code: ReasonCode, detail: str) -> None:
        super().__init__(detail)
        self.reason_code = reason_code
        self.detail = detail


# Dash glyphs commonly used for "zero / not applicable" in filings.
_DASH_TEXTS = frozenset({"-", "‐", "–", "—", "−"})


def _numeric(text: str, *, thousands: str, decimal_sep: str) -> Decimal:
    """Shared numeric transform body with dash-as-zero handling."""
    if text in _DASH_TEXTS:
        return Decimal(0)
    cleaned = text.replace(" ", "").replace(" ", "").replace(thousands, "")
    if decimal_sep != ".":
        cleaned = cleaned.replace(decimal_sep, ".")
    if not cleaned:
        raise _ValueRejected(ReasonCode.EMPTY_FACT_VALUE, "has no numeric text")
    return Decimal(cleaned)  # InvalidOperation propagates to the caller


def _num_dot_decimal(text: str) -> Decimal:
    """ixt:num-dot-decimal — ',' thousands, '.' decimal (e.g. '1,234.56')."""
    return _numeric(text, thousands=",", decimal_sep=".")


def _num_comma_decimal(text: str) -> Decimal:
    """ixt:num-comma-decimal — '.' thousands, ',' decimal (e.g. '1.234,56')."""
    return _numeric(text, thousands=".", decimal_sep=",")


def _fixed_zero(text: str) -> Decimal:
    """ixt:fixed-zero — the value is zero regardless of the display text."""
    return Decimal(0)


def _fixed_empty(text: str) -> Decimal:
    """ixt:fixed-empty — REGISTRY POLICY: reject, never silently zero.

    fixed-empty declares "this element carries no numeric value"; storing 0
    would fabricate a number, so it fails closed into quarantine.
    """
    raise _ValueRejected(
        ReasonCode.EMPTY_FACT_VALUE,
        "uses ixt:fixed-empty (declares no numeric value); registry policy " "is reject, not zero",
    )


_ONES = {
    word: number
    for number, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen"
        " fourteen fifteen sixteen seventeen eighteen nineteen".split()
    )
}
_TENS = {
    word: number * 10
    for number, word in enumerate(
        "twenty thirty forty fifty sixty seventy eighty ninety".split(), start=2
    )
}
_LARGE_SCALES = (("billion", 10**9), ("million", 10**6), ("thousand", 10**3))
# One hyphen, or spaces with an optional comma, and only between two words: a
# leading "-" would be a sign, which must not be dropped.
_WORD_SEPARATOR = re.compile(r",?\s+|[-\u2010\u2011]")


def _digit_word(word: str) -> bool:
    return 1 <= _ONES.get(word, 0) <= 9


def _words_below_thousand(words: list[str]) -> int:
    hundreds = 0
    if len(words) >= 2 and words[1] == "hundred" and _digit_word(words[0]):
        hundreds, words = _ONES[words[0]] * 100, words[2:]
        if not words:
            return hundreds
        if words[0] == "and":
            words = words[1:]
    if len(words) == 1 and words[0] in _ONES:
        return hundreds + _ONES[words[0]]
    if len(words) == 1 and words[0] in _TENS:
        return hundreds + _TENS[words[0]]
    if len(words) == 2 and words[0] in _TENS and _digit_word(words[1]):
        return hundreds + _TENS[words[0]] + _ONES[words[1]]
    raise _ValueRejected(
        ReasonCode.UNPARSEABLE_FACT_VALUE, "is not a number written in English words"
    )


def _num_words_en(text: str) -> Decimal:
    """ixt-sec:numwordsen — 'twenty-five', 'two hundred and five', 'no'."""
    words = _WORD_SEPARATOR.split(text.lower())
    if words in (["no"], ["none"]):
        return Decimal(0)
    total = 0
    for name, size in _LARGE_SCALES:
        if name in words:
            split = words.index(name)
            total += _words_below_thousand(words[:split]) * size
            words = words[split + 1 :]
            if not words:
                return Decimal(total)
            if words[0] == "and":
                words = words[1:]
    return Decimal(total + _words_below_thousand(words))


# CLOSED transform registry, keyed by the format's local name (namespace
# prefix stripped, lowercased). Formats outside the registry — including
# ixt:num-unit-decimal, deliberately unregistered — fail closed with
# UNKNOWN_FORMAT; a transform must be added here before such filings ingest.
_FORMAT_TRANSFORMS: dict[str, Callable[[str], Decimal]] = {
    "num-dot-decimal": _num_dot_decimal,
    "numdotdecimal": _num_dot_decimal,
    "num-comma-decimal": _num_comma_decimal,
    "numcommadecimal": _num_comma_decimal,
    "fixed-zero": _fixed_zero,
    "fixedzero": _fixed_zero,
    "fixed-empty": _fixed_empty,
    "fixedempty": _fixed_empty,
    "zerodash": lambda text: Decimal(0),
    "numdash": lambda text: Decimal(0),
    "numwordsen": _num_words_en,
}


# Rounding to more than a trillion, or to more than 12 places, is not credible.
_MAX_ACCURACY = 12


@contextmanager
def _every_digit_of(value: Decimal) -> Iterator[Context]:
    """Decimal rounds results to 28 digits by default; make room for all of them."""
    with localcontext() as context:
        # Bounds add digits down to half a unit of the finest accuracy.
        digits = len(value.as_tuple().digits) + 2 * _MAX_ACCURACY + 2
        context.prec = max(context.prec, digits)
        yield context


def parse_fact_value(fact: InlineFact) -> Decimal:
    """Resolve display text + format + sign + scale into the unscaled value.

    The fact's iXBRL ``format`` attribute selects a transform from the
    closed registry; a fact without a format gets the plain num-dot-decimal
    rendering. Parenthesized values ('(1,234)') are negative; a lone dash is
    zero; non-finite decimals (NaN/sNaN/Infinity) are rejected fail-closed
    so they can never reach the database CHECK constraint.
    """
    transform: Callable[[str], Decimal] = _num_dot_decimal
    if fact.format is not None:
        local = fact.format.rsplit(":", 1)[-1].strip().lower()
        registered = _FORMAT_TRANSFORMS.get(local)
        if registered is None:
            raise NormalizationError(
                ReasonCode.UNKNOWN_FORMAT,
                f"fact '{fact.concept}' uses unregistered iXBRL format "
                f"{fact.format!r}; add a transform to the registry before "
                "ingesting (fail closed — a guessed locale corrupts "
                "magnitudes silently)",
            )
        transform = registered
    text = fact.raw_text.strip()
    negative = False
    if len(text) >= 2 and text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()
    try:
        magnitude = transform(text)
        if not magnitude.is_finite():
            raise NormalizationError(
                ReasonCode.NONFINITE_FACT_VALUE,
                f"fact '{fact.concept}' has non-finite value "
                f"{fact.raw_text!r}; NaN/Infinity are never storable",
            )
        with _every_digit_of(magnitude) as context:
            if not (
                context.Emin <= fact.scale <= context.Emax
                and context.Emin <= magnitude.adjusted() + fact.scale <= context.Emax
            ):
                raise NormalizationError(
                    ReasonCode.INVALID_SCALE,
                    f"fact '{fact.concept}' has out-of-range scale {fact.scale}",
                )
            if negative:
                magnitude = -magnitude
            if fact.sign == "-":
                magnitude = -magnitude
            return magnitude.scaleb(fact.scale)
    except _ValueRejected as exc:
        raise NormalizationError(
            exc.reason_code,
            f"fact '{fact.concept}' at chars {fact.start_char}-" f"{fact.end_char} {exc.detail}",
        ) from exc
    except InvalidOperation as exc:
        raise NormalizationError(
            ReasonCode.UNPARSEABLE_FACT_VALUE,
            f"fact '{fact.concept}' has unparseable value {fact.raw_text!r}",
        ) from exc


# Typed dimension values are free text, so the key's own separators are escaped.
_KEY_ESCAPES = str.maketrans({"%": "%25", "|": "%7C", ";": "%3B", "=": "%3D"})
# fact_key is indexed with a uuid, and PostgreSQL refuses a B-tree entry over
# 2704 bytes. Keys that fit stay literal so that they match stored ones.
_MAX_KEY_BYTES = 2676


def fact_key(
    concept: str,
    unit: str,
    *,
    period_type: str,
    period_instant: date | None,
    period_start: date | None,
    period_end: date | None,
    dimensions: Mapping[str, str],
) -> str:
    """Deterministic dedupe/restatement key (concept, unit, period, dims)."""
    period_repr = (
        f"instant:{period_instant}"
        if period_type == "instant"
        else f"duration:{period_start}:{period_end}"
    )
    dims_repr = ";".join(f"{k}={dimensions[k].translate(_KEY_ESCAPES)}" for k in sorted(dimensions))
    key = f"{concept}|{unit}|{period_repr}|{dims_repr}"
    if len(key.encode()) > _MAX_KEY_BYTES:
        key = f"sha256:{hashlib.sha256(key.encode()).hexdigest()}"
    return key


def _stated_accuracy(decimals: str | None) -> int | None:
    """The ``decimals`` attribute as a number; ``None`` (as for ``INF``) is exact."""
    match = re.fullmatch(r"([+-]?)0*([0-9]{1,2})", (decimals or "").strip())
    return int(match[1] + match[2]) if match else None


def _credible_accuracy(value: Decimal, stated: int | None) -> int | None:
    """``stated``, or ``None`` (exact) when ``value`` cannot be such a rounding.

    1499 is not a multiple of a thousand, so it was not rounded to one. Calling
    it exact keeps a wrong accuracy from excusing a difference between values.
    """
    if stated is None or abs(stated) > _MAX_ACCURACY:
        return None
    with _every_digit_of(value) as context:
        if value.adjusted() + stated > context.Emax:
            raise NormalizationError(
                ReasonCode.INVALID_SCALE,
                f"duplicate fact exceeds the decimal range at decimals={stated}",
            )
        units = value.scaleb(stated)
    return stated if units == units.to_integral_value() else None


def _rounding_interval(value: Decimal, accuracy: int | None) -> tuple[Decimal, Decimal]:
    """The range of exact amounts that ``value`` can be a rounding of."""
    if accuracy is None:
        return value, value
    half_unit = Decimal(5).scaleb(-accuracy - 1)
    with _every_digit_of(value):
        return value - half_unit, value + half_unit


def _conflict(first: NormalizedFact, second: NormalizedFact) -> NormalizationError:
    return NormalizationError(
        ReasonCode.INCONSISTENT_DUPLICATE,
        f"fact '{first.concept}' ({first.fact_key}) appears twice with "
        f"conflicting values {first.value} (span {first.source_span_id}) "
        f"and {second.value} (span {second.source_span_id}); the filing "
        "needs manual review",
    )


def _canonical_duplicate(group: list[tuple[NormalizedFact, int | None]]) -> NormalizedFact:
    """The most precise of the facts sharing one key; reject if they conflict.

    They agree when one exact amount could round to every reported value, and
    values stated to the same accuracy are equal. The first occurrence of the
    most precise value is canonical.
    """
    if len({fact.value for fact, _ in group}) == 1:
        return group[0][0]
    by_stated: dict[int | None, NormalizedFact] = {}
    for fact, stated in group:
        same = by_stated.setdefault(stated, fact)
        if same.value != fact.value:
            raise _conflict(same, fact)
    credible = [(fact, _credible_accuracy(Decimal(fact.value), stated)) for fact, stated in group]
    intervals = [
        (_rounding_interval(Decimal(fact.value), accuracy), fact) for fact, accuracy in credible
    ]
    (lower, _), highest = max(intervals, key=lambda entry: entry[0][0])
    (_, upper), lowest = min(intervals, key=lambda entry: entry[0][1])
    if lower > upper:
        raise _conflict(lowest, highest)
    precise, _ = max(credible, key=lambda entry: (entry[1] is None, entry[1] or 0))
    return next(fact for fact, _ in group if fact.value == precise.value)


def normalize_facts(
    parsed: ParsedDocument,
    *,
    entity_id: str,
    document_version_id: str,
    prior_facts: Mapping[str, PriorFact] | None = None,
) -> list[NormalizedFact]:
    """Normalize a parsed filing's inline facts (see module docstring).

    ``prior_facts`` maps fact keys to the latest canonical fact from earlier
    published filings of the same entity; a differing value records the
    restatement linkage.
    """
    prior = prior_facts or {}
    by_key: dict[str, list[tuple[NormalizedFact, int | None]]] = {}
    out: list[NormalizedFact] = []
    for fact in parsed.facts:
        context = parsed.contexts[fact.context_ref]
        measure = parsed.units[fact.unit_ref]
        unit = map_unit(measure)
        value = parse_fact_value(fact)
        if context.instant is not None:
            period_type = "instant"
            period_instant: date | None = context.instant
            period_start = period_end = None
        elif context.start is not None and context.end is not None:
            period_type = "duration"
            period_instant = None
            period_start, period_end = context.start, context.end
        else:
            raise NormalizationError(
                ReasonCode.INVALID_PERIOD_STRUCTURE,
                f"context '{context.id}' for fact '{fact.concept}' has "
                "neither an instant nor a complete start/end duration",
            )
        key = fact_key(
            fact.concept,
            unit,
            period_type=period_type,
            period_instant=period_instant,
            period_start=period_start,
            period_end=period_end,
            dimensions=context.dimensions,
        )
        ordinal = len(out)
        normalized = NormalizedFact(
            id=str(uuid.uuid5(ID_NAMESPACE, f"{document_version_id}|fact|{ordinal}|{key}")),
            entity_id=entity_id,
            document_version_id=document_version_id,
            concept=fact.concept,
            label=None,
            value="0" if value.is_zero() else decimal_str(value),
            unit=unit,
            scale=0,
            period_type=period_type,
            period_instant=period_instant,
            period_start=period_start,
            period_end=period_end,
            dimensions=MappingProxyType(dict(context.dimensions)),
            source_span_id=fact.span_id,
            reported_or_derived="reported",
            confidence=1.0,
            fact_key=key,
            duplicate_of=None,
            restates=None,
        )
        by_key.setdefault(key, []).append((normalized, _stated_accuracy(fact.decimals)))
        out.append(normalized)
    canonical = {key: _canonical_duplicate(group) for key, group in by_key.items()}
    linked: list[NormalizedFact] = []
    for normalized in out:
        chosen = canonical[normalized.fact_key]
        earlier = prior.get(normalized.fact_key)
        linked.append(
            replace(
                normalized,
                duplicate_of=None if normalized is chosen else chosen.id,
                restates=(
                    earlier.fact_id
                    if earlier is not None and Decimal(earlier.value) != Decimal(chosen.value)
                    else None
                ),
            )
        )
    return linked
