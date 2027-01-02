"""T0104: XBRL normalization — scale/sign/unit/period/dimensions, decimal
string values, duplicate detection, and restatement linkage."""

from __future__ import annotations

import itertools
import pathlib
import random
import re
from datetime import date
from decimal import Decimal, localcontext
from types import MappingProxyType

import pytest

from fel_workers.ingestion.errors import ReasonCode
from fel_workers.ingestion.parser import (
    InlineFact,
    ParsedDocument,
    ParseError,
    SourceSpan,
    XbrlContext,
    parse_filing,
    text_hash,
)
from fel_workers.ingestion.xbrl import (
    NormalizationError,
    PriorFact,
    decimal_str,
    fact_key,
    map_unit,
    normalize_facts,
    parse_fact_value,
)

FIXTURES = pathlib.Path(__file__).parent / "fixtures"


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


VALUE_PATTERN = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")
ENTITY = "00000000-0000-0000-0000-000000000001"
VERSION = "11111111-1111-1111-1111-111111111111"


def _fact(
    raw_text: str,
    *,
    scale: int = 0,
    sign: str | None = None,
    format: str | None = None,
    decimals: str | None = None,
) -> InlineFact:
    return InlineFact(
        concept="us-gaap:Revenues",
        context_ref="c1",
        unit_ref="u1",
        scale=scale,
        decimals=decimals,
        sign=sign,
        format=format,
        raw_text=raw_text,
        span_id="span-1",
        section_id="sec-1",
        start_char=0,
        end_char=len(raw_text),
    )


def _document(facts: list[InlineFact], contexts: dict[str, XbrlContext]) -> ParsedDocument:
    spans = tuple(
        SourceSpan(
            id=f.span_id,
            section_id=f.section_id,
            start_char=f.start_char,
            end_char=f.end_char,
            text_hash=text_hash(f.raw_text),
            text=f.raw_text,
        )
        for f in facts
    )
    return ParsedDocument(
        content_hash="0" * 64,
        parser_version="fel-parser/test",
        text=" ".join(f.raw_text for f in facts),
        sections=(),
        spans=spans,
        tables=(),
        contexts=MappingProxyType(contexts),
        units=MappingProxyType({"u1": "iso4217:USD"}),
        facts=tuple(facts),
    )


DURATION_CTX = XbrlContext(
    id="c1",
    instant=None,
    start=date(2026, 1, 1),
    end=date(2026, 3, 31),
    dimensions=MappingProxyType({}),
)


def test_scale_and_comma_stripping() -> None:
    assert parse_fact_value(_fact("1,250", scale=6)) == Decimal("1250000000")


def test_sign_attribute_negates() -> None:
    assert parse_fact_value(_fact("450", scale=3, sign="-")) == Decimal("-450000")


def test_fractional_values_survive_scaling() -> None:
    assert decimal_str(parse_fact_value(_fact("1.25", scale=2))) == "125"
    assert decimal_str(parse_fact_value(_fact("0.4525", scale=2))) == "45.25"


def test_unparseable_and_empty_values_fail_closed() -> None:
    with pytest.raises(NormalizationError) as excinfo:
        parse_fact_value(_fact("N/A"))
    assert excinfo.value.reason_code == "UNPARSEABLE_FACT_VALUE"
    with pytest.raises(NormalizationError) as excinfo:
        parse_fact_value(_fact("  "))
    assert excinfo.value.reason_code == "EMPTY_FACT_VALUE"


def test_format_num_dot_decimal_transform() -> None:
    """Finding 6: explicit ixt:num-dot-decimal — ',' thousands, '.' decimal."""
    assert parse_fact_value(_fact("1,234.56", format="ixt:num-dot-decimal")) == Decimal("1234.56")


def test_format_num_comma_decimal_transform() -> None:
    """Finding 6: ixt:num-comma-decimal — '1.234,56' is 1234.56, not 1.234."""
    assert parse_fact_value(_fact("1.234,56", format="ixt:num-comma-decimal")) == Decimal("1234.56")
    assert parse_fact_value(_fact("1.234,56", format="ixt:num-comma-decimal", scale=3)) == Decimal(
        "1234560"
    )


def test_format_fixed_zero_transform() -> None:
    """Finding 6: ixt:fixed-zero is zero regardless of the display text."""
    assert parse_fact_value(_fact("anything", format="ixt:fixed-zero")) == Decimal(0)


def test_format_fixed_empty_rejects_instead_of_zeroing() -> None:
    """Finding 6: fixed-empty declares NO numeric value; storing 0 would
    fabricate a number, so it fails closed."""
    with pytest.raises(NormalizationError) as excinfo:
        parse_fact_value(_fact("", format="ixt:fixed-empty"))
    assert excinfo.value.reason_code == "EMPTY_FACT_VALUE"


def test_parenthesized_negative_values() -> None:
    """Finding 6: '(1,234)' renders a negative value in filings."""
    assert parse_fact_value(_fact("(1,234)")) == Decimal("-1234")
    assert parse_fact_value(_fact("(1,234)", scale=3)) == Decimal("-1234000")
    assert parse_fact_value(_fact("(1.234,56)", format="ixt:num-comma-decimal")) == Decimal(
        "-1234.56"
    )


def test_dash_is_zero() -> None:
    """Finding 6: a lone dash glyph (any common variant) means zero."""
    for dash in ("-", "–", "—", "−"):
        assert parse_fact_value(_fact(dash)) == Decimal(0)


def test_unknown_format_fails_closed() -> None:
    """Finding 6: an unregistered iXBRL transform must never be guessed."""
    with pytest.raises(NormalizationError) as excinfo:
        parse_fact_value(_fact("1,250", format="ixt:num-unit-decimal"))
    assert excinfo.value.reason_code == "UNKNOWN_FORMAT"
    assert "num-unit-decimal" in excinfo.value.diagnostic


@pytest.mark.parametrize("literal", ["NaN", "sNaN", "Infinity", "-Infinity"])
def test_nonfinite_decimals_fail_closed(literal: str) -> None:
    """Finding 7: NaN/sNaN/Infinity/-Infinity parse as valid Decimals but can
    never be stored; they must raise NormalizationError, not corrupt data or
    crash on scaleb."""
    with pytest.raises(NormalizationError) as excinfo:
        parse_fact_value(_fact(literal, scale=3))
    assert excinfo.value.reason_code == "NONFINITE_FACT_VALUE"


def test_decimal_str_never_uses_exponent_or_float() -> None:
    """Property: for a wide range of decimal magnitudes, the rendered value
    is a plain decimal string that round-trips exactly."""
    rng = random.Random(20260713)
    for _ in range(500):
        digits = rng.randint(1, 24)
        magnitude = Decimal(rng.randint(0, 10**digits))
        shift = rng.randint(-6, 12)
        sign = rng.choice([1, -1])
        value = (magnitude * sign).scaleb(shift)
        text = decimal_str(value)
        assert VALUE_PATTERN.match(text), text
        assert Decimal(text) == value


def test_map_unit() -> None:
    assert map_unit("iso4217:USD") == "USD"
    assert map_unit("xbrli:shares") == "shares"
    assert map_unit("xbrli:pure") == "pure"
    assert map_unit("utr:sqft") == "utr:sqft"


def test_duration_and_instant_periods() -> None:
    doc = parse_filing(fixture_bytes("synthetic_10q.html"))
    facts = normalize_facts(doc, entity_id=ENTITY, document_version_id=VERSION)
    by_concept = {f.concept: f for f in facts if f.duplicate_of is None and not f.dimensions}
    revenue = by_concept["us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"]
    assert revenue.period_type == "duration"
    assert (revenue.period_start, revenue.period_end) == (date(2026, 1, 1), date(2026, 3, 31))
    assert revenue.value == "1250000000"
    assets = by_concept["us-gaap:Assets"]
    assert assets.period_type == "instant"
    assert assets.period_instant == date(2026, 3, 31)
    assert assets.value == "8400000000"
    charges = by_concept["us-gaap:RestructuringCharges"]
    assert charges.value == "-450000"
    shares = by_concept["us-gaap:WeightedAverageNumberOfSharesOutstandingBasic"]
    assert shares.unit == "shares"
    assert shares.value == "120000000"


def test_dimensions_separate_fact_keys() -> None:
    doc = parse_filing(fixture_bytes("synthetic_10q.html"))
    facts = normalize_facts(doc, entity_id=ENTITY, document_version_id=VERSION)
    revenue_facts = [
        f
        for f in facts
        if f.concept == "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"
    ]
    keys = {f.fact_key for f in revenue_facts}
    assert len(keys) == 2, "segmented and consolidated revenue must not collide"
    segmented = [f for f in revenue_facts if f.dimensions]
    assert segmented[0].dimensions == {
        "us-gaap:StatementBusinessSegmentsAxis": "syn:WidgetSegmentMember"
    }
    assert segmented[0].value == "700000000"


def test_duplicate_detection_collapses_identical_values() -> None:
    doc = parse_filing(fixture_bytes("synthetic_10q.html"))
    facts = normalize_facts(doc, entity_id=ENTITY, document_version_id=VERSION)
    duplicates = [f for f in facts if f.duplicate_of is not None]
    assert len(duplicates) == 1
    canonical = {f.id: f for f in facts}[duplicates[0].duplicate_of]
    assert canonical.fact_key == duplicates[0].fact_key
    assert canonical.value == duplicates[0].value == "1250000000"


@pytest.mark.parametrize(("first", "second"), [("0", "-0.00"), ("-0.00", "0"), ("0", "0")])
def test_zero_revenue_duplicates_link(first: str, second: str) -> None:
    raw = fixture_bytes("synthetic_10q.html")
    for amount in (first, second):
        raw = raw.replace(b">1,250</ix:nonFraction>", f">{amount}</ix:nonFraction>".encode(), 1)
    doc = parse_filing(raw)
    facts = normalize_facts(doc, entity_id=ENTITY, document_version_id=VERSION)
    revenue = [f for f in facts if f.concept.startswith("us-gaap:Revenue") and not f.dimensions]
    canonical, duplicate = revenue
    assert canonical.value == duplicate.value == "0"
    assert canonical.duplicate_of is None
    assert duplicate.duplicate_of == canonical.id
    assert duplicate.source_span_id != canonical.source_span_id


def test_prior_signed_zero_is_not_restated() -> None:
    doc = _document([_fact("0")], {"c1": DURATION_CTX})
    key = normalize_facts(doc, entity_id=ENTITY, document_version_id=VERSION)[0].fact_key
    prior = {key: PriorFact(fact_id="earlier", value="-0")}
    facts = normalize_facts(doc, entity_id=ENTITY, document_version_id=VERSION, prior_facts=prior)
    assert facts[0].restates is None


def test_conflicting_duplicate_fails_closed() -> None:
    facts = [_fact("100"), _fact("200")]
    doc = _document(facts, {"c1": DURATION_CTX})
    with pytest.raises(NormalizationError) as excinfo:
        normalize_facts(doc, entity_id=ENTITY, document_version_id=VERSION)
    assert excinfo.value.reason_code == "INCONSISTENT_DUPLICATE"
    assert "conflicting values" in excinfo.value.diagnostic


def test_restatement_linkage_records_superseded_fact() -> None:
    doc = _document([_fact("1,300", scale=6)], {"c1": DURATION_CTX})
    key = fact_key(
        "us-gaap:Revenues",
        "USD",
        period_type="duration",
        period_instant=None,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 3, 31),
        dimensions={},
    )
    prior = {key: PriorFact(fact_id="prior-fact-id", value="1250000000")}
    facts = normalize_facts(doc, entity_id=ENTITY, document_version_id=VERSION, prior_facts=prior)
    assert facts[0].restates == "prior-fact-id"
    # Same value -> no restatement.
    unchanged = normalize_facts(
        doc,
        entity_id=ENTITY,
        document_version_id=VERSION,
        prior_facts={key: PriorFact(fact_id="prior-fact-id", value="1300000000")},
    )
    assert unchanged[0].restates is None


def test_context_without_period_fails_closed() -> None:
    broken = XbrlContext(
        id="c1", instant=None, start=date(2026, 1, 1), end=None, dimensions=MappingProxyType({})
    )
    with pytest.raises(NormalizationError) as excinfo:
        normalize_facts(
            _document([_fact("1")], {"c1": broken}),
            entity_id=ENTITY,
            document_version_id=VERSION,
        )
    assert excinfo.value.reason_code == "INVALID_PERIOD_STRUCTURE"


def test_to_contract_matches_financial_fact_v1() -> None:
    doc = parse_filing(fixture_bytes("synthetic_10q.html"))
    facts = normalize_facts(doc, entity_id=ENTITY, document_version_id=VERSION)
    for fact in facts:
        record = fact.to_contract()
        required = {
            "entity_id",
            "concept",
            "value",
            "unit",
            "scale",
            "period",
            "source_span_id",
            "reported_or_derived",
        }
        assert required <= set(record)
        assert isinstance(record["value"], str)
        assert VALUE_PATTERN.match(record["value"])
        assert record["reported_or_derived"] == "reported"
        period = record["period"]
        assert isinstance(period, dict)
        assert period["type"] in ("instant", "duration")
        if period["type"] == "duration":
            assert "start" in period and "end" in period
        else:
            assert "instant" in period


# ---------------------------------------------------------------------------
# iXBRL unit parsing: ``xbrli:divide`` and multi-measure units (issue #411).
#
# A per-share unit (``iso4217:USD`` over ``xbrli:shares``) used to collapse to
# its last ``xbrli:measure`` (``shares``), so EPS and dividends-per-share facts
# were stored with the wrong unit. These tests pin the composed representation:
# ``<numerator>/<denominator>`` with ``*`` joining several measures on one side.
# Helpers are prefixed ``_units_`` to stay local to this section.
# ---------------------------------------------------------------------------

_UNITS_ENTITY = "00000000-0000-4000-8000-0000000000e1"
_UNITS_VERSION = "00000000-0000-4000-8000-0000000000d1"


def _units_filing(units_xml: str, unit_ref: str = "u") -> bytes:
    return f"""<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"
 xmlns:xbrli="http://www.xbrl.org/2003/instance">
<body>
<div style="display:none"><ix:header><ix:resources>
<xbrli:context id="c1"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">1</xbrli:identifier></xbrli:entity>
<xbrli:period><xbrli:startDate>2027-01-01</xbrli:startDate><xbrli:endDate>2027-03-31</xbrli:endDate></xbrli:period></xbrli:context>
{units_xml}
</ix:resources></ix:header></div>
<h1>Units</h1>
<p>Diluted EPS was <ix:nonFraction name="us-gaap:EarningsPerShareDiluted"
 contextRef="c1" unitRef="{unit_ref}" decimals="2">1.25</ix:nonFraction>.</p>
</body></html>""".encode()


def _units_unit(units_xml: str) -> str:
    return parse_filing(_units_filing(units_xml)).units["u"]


def test_divide_unit_keeps_numerator_and_denominator() -> None:
    unit = _units_unit(
        '<xbrli:unit id="u"><xbrli:divide>'
        "<xbrli:unitNumerator><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unitNumerator>"
        "<xbrli:unitDenominator><xbrli:measure>xbrli:shares</xbrli:measure></xbrli:unitDenominator>"
        "</xbrli:divide></xbrli:unit>"
    )
    assert unit == "iso4217:USD/xbrli:shares"
    assert map_unit(unit) == "USD/shares"


def test_divide_unit_reaches_normalized_fact() -> None:
    parsed = parse_filing(
        _units_filing(
            '<xbrli:unit id="u"><xbrli:divide>'
            "<xbrli:unitNumerator><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unitNumerator>"
            "<xbrli:unitDenominator><xbrli:measure>xbrli:shares</xbrli:measure>"
            "</xbrli:unitDenominator></xbrli:divide></xbrli:unit>"
        )
    )
    (fact,) = normalize_facts(parsed, entity_id=_UNITS_ENTITY, document_version_id=_UNITS_VERSION)
    assert fact.unit == "USD/shares"
    assert fact.value == "1.25"
    assert fact.period_end == date(2027, 3, 31)


@pytest.mark.parametrize(
    ("measure", "stored", "mapped"),
    [
        ("iso4217:USD", "iso4217:USD", "USD"),
        ("xbrli:shares", "xbrli:shares", "shares"),
        ("xbrli:pure", "xbrli:pure", "pure"),
    ],
)
def test_single_measure_unit_is_unchanged(measure: str, stored: str, mapped: str) -> None:
    unit = _units_unit(f'<xbrli:unit id="u"><xbrli:measure>{measure}</xbrli:measure></xbrli:unit>')
    assert unit == stored
    assert map_unit(unit) == mapped


def test_multi_measure_multiply_unit_is_joined_deterministically() -> None:
    forward = _units_unit(
        '<xbrli:unit id="u"><xbrli:measure>iso4217:USD</xbrli:measure>'
        "<xbrli:measure>xbrli:shares</xbrli:measure></xbrli:unit>"
    )
    reverse = _units_unit(
        '<xbrli:unit id="u"><xbrli:measure>xbrli:shares</xbrli:measure>'
        "<xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>"
    )
    assert forward == reverse == "iso4217:USD*xbrli:shares"
    assert map_unit(forward) == "USD*shares"


def test_multi_measure_numerator_and_denominator() -> None:
    unit = _units_unit(
        '<xbrli:unit id="u"><xbrli:divide><xbrli:unitNumerator>'
        "<xbrli:measure>iso4217:USD</xbrli:measure><xbrli:measure>ns:Barrel</xbrli:measure>"
        "</xbrli:unitNumerator><xbrli:unitDenominator>"
        "<xbrli:measure>xbrli:shares</xbrli:measure><xbrli:measure>ns:Year</xbrli:measure>"
        "</xbrli:unitDenominator></xbrli:divide></xbrli:unit>"
    )
    assert unit == "iso4217:USD*ns:Barrel/ns:Year*xbrli:shares"
    assert map_unit(unit) == "USD*ns:Barrel/ns:Year*shares"


def test_namespaced_custom_measures_pass_through() -> None:
    unit = _units_unit(
        '<xbrli:unit id="u"><xbrli:divide>'
        "<xbrli:unitNumerator><xbrli:measure>iso4217:EUR</xbrli:measure></xbrli:unitNumerator>"
        "<xbrli:unitDenominator><xbrli:measure>acme:Widget</xbrli:measure></xbrli:unitDenominator>"
        "</xbrli:divide></xbrli:unit>"
    )
    assert unit == "iso4217:EUR/acme:Widget"
    assert map_unit(unit) == "EUR/acme:Widget"


def test_divide_does_not_leak_into_next_unit() -> None:
    parsed = parse_filing(
        _units_filing(
            '<xbrli:unit id="u"><xbrli:divide>'
            "<xbrli:unitNumerator><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unitNumerator>"
            "<xbrli:unitDenominator><xbrli:measure>xbrli:shares</xbrli:measure>"
            "</xbrli:unitDenominator></xbrli:divide></xbrli:unit>"
            '<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>'
        )
    )
    assert parsed.units == {"u": "iso4217:USD/xbrli:shares", "usd": "iso4217:USD"}


@pytest.mark.parametrize(
    "body",
    [
        # Missing denominator.
        "<xbrli:divide><xbrli:unitNumerator><xbrli:measure>iso4217:USD</xbrli:measure>"
        "</xbrli:unitNumerator></xbrli:divide>",
        # Missing numerator.
        "<xbrli:divide><xbrli:unitDenominator><xbrli:measure>xbrli:shares</xbrli:measure>"
        "</xbrli:unitDenominator></xbrli:divide>",
        # Empty denominator.
        "<xbrli:divide><xbrli:unitNumerator><xbrli:measure>iso4217:USD</xbrli:measure>"
        "</xbrli:unitNumerator><xbrli:unitDenominator></xbrli:unitDenominator></xbrli:divide>",
        # Empty divide.
        "<xbrli:divide></xbrli:divide>",
        # Measure directly inside a divide.
        "<xbrli:divide><xbrli:measure>iso4217:USD</xbrli:measure>"
        "<xbrli:unitNumerator><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unitNumerator>"
        "<xbrli:unitDenominator><xbrli:measure>xbrli:shares</xbrli:measure>"
        "</xbrli:unitDenominator></xbrli:divide>",
        # A divide mixed with a top-level measure.
        "<xbrli:measure>iso4217:USD</xbrli:measure><xbrli:divide><xbrli:unitNumerator>"
        "<xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unitNumerator><xbrli:unitDenominator>"
        "<xbrli:measure>xbrli:shares</xbrli:measure></xbrli:unitDenominator></xbrli:divide>",
        # Two numerators.
        "<xbrli:divide><xbrli:unitNumerator><xbrli:measure>iso4217:USD</xbrli:measure>"
        "</xbrli:unitNumerator><xbrli:unitNumerator><xbrli:measure>iso4217:EUR</xbrli:measure>"
        "</xbrli:unitNumerator><xbrli:unitDenominator><xbrli:measure>xbrli:shares</xbrli:measure>"
        "</xbrli:unitDenominator></xbrli:divide>",
        # Repeated sides must be rejected even when the first one is empty.
        "<xbrli:divide><xbrli:unitNumerator/><xbrli:unitNumerator>"
        "<xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unitNumerator>"
        "<xbrli:unitDenominator><xbrli:measure>xbrli:shares</xbrli:measure>"
        "</xbrli:unitDenominator></xbrli:divide>",
        "<xbrli:divide><xbrli:unitNumerator><xbrli:measure>iso4217:USD</xbrli:measure>"
        "</xbrli:unitNumerator><xbrli:unitDenominator/><xbrli:unitDenominator>"
        "<xbrli:measure>xbrli:shares</xbrli:measure></xbrli:unitDenominator></xbrli:divide>",
    ],
)
def test_malformed_divide_is_rejected_not_collapsed(body: str) -> None:
    with pytest.raises(ParseError) as excinfo:
        parse_filing(_units_filing(f'<xbrli:unit id="u">{body}</xbrli:unit>'))
    assert excinfo.value.reason_code == ReasonCode.UNKNOWN_UNIT


def test_more_than_one_divide_in_a_unit_is_rejected() -> None:
    divide = (
        "<xbrli:divide><xbrli:unitNumerator><xbrli:measure>iso4217:USD</xbrli:measure>"
        "</xbrli:unitNumerator><xbrli:unitDenominator><xbrli:measure>xbrli:shares</xbrli:measure>"
        "</xbrli:unitDenominator></xbrli:divide>"
    )
    with pytest.raises(ParseError) as excinfo:
        parse_filing(_units_filing(f'<xbrli:unit id="u">{divide}{divide}</xbrli:unit>'))
    assert excinfo.value.reason_code == ReasonCode.UNKNOWN_UNIT
    assert "more than one xbrli:divide" in str(excinfo.value)


@pytest.mark.parametrize(
    "stray",
    [
        "<xbrli:divide><xbrli:unitNumerator></xbrli:unitNumerator></xbrli:divide>",
        "<xbrli:unitNumerator><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unitNumerator>",
        "<xbrli:unitDenominator></xbrli:unitDenominator>",
    ],
)
def test_divide_markup_outside_a_unit_is_a_typed_error(stray: str) -> None:
    # Must be a typed ParseError (quarantinable), never a bare KeyError. A valid
    # unit "u" follows so the error cannot come from an undefined unitRef.
    valid = '<xbrli:unit id="u"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>'
    with pytest.raises(ParseError) as excinfo:
        parse_filing(_units_filing(stray + valid))
    assert excinfo.value.reason_code == ReasonCode.UNKNOWN_UNIT
    assert "outside" in str(excinfo.value)


def test_empty_unit_element_leaves_the_unit_undefined() -> None:
    # An xbrli:unit with no measures composes to nothing and is not recorded
    # (existing behaviour), so a fact referencing it fails as an unknown unit.
    with pytest.raises(ParseError) as excinfo:
        parse_filing(_units_filing('<xbrli:unit id="u"/>'))
    assert excinfo.value.reason_code == ReasonCode.UNKNOWN_UNIT
    assert "undefined unit" in str(excinfo.value)


# -- Real filings (issue #477): fixtures are verbatim excerpts of public filings ------


def _normalize_excerpt(name: str, prior: dict[str, PriorFact] | None = None):
    return normalize_facts(
        parse_filing(fixture_bytes(name)),
        entity_id=ENTITY,
        document_version_id=VERSION,
        prior_facts=prior,
    )


def test_number_words_in_a_real_filing_are_read_as_numbers() -> None:
    facts = _normalize_excerpt("sec_excerpt_crm_20260731.html")
    values = {f.concept: f.value for f in facts}
    assert values["us-gaap:LossContingencyNewClaimsFiledNumber"] == "13"  # "Thirteen"
    assert values["us-gaap:LossContingencyNumberOfPlaintiffs"] == "25"  # "twenty-five"


@pytest.mark.parametrize(
    ("words", "expected"),
    [
        ("no", "0"),
        ("None", "0"),
        ("zero", "0"),
        ("one", "1"),
        ("nineteen", "19"),
        ("fifty", "50"),
        ("twenty\u2011nine", "29"),
        ("one hundred", "100"),
        ("two hundred and five", "205"),
        ("three thousand, four hundred fifty-six", "3456"),
        ("one million two thousand", "1002000"),
    ],
)
def test_number_words(words: str, expected: str) -> None:
    fact = _fact(words, format="ixt-sec:numwordsen")
    assert decimal_str(parse_fact_value(fact)) == expected


@pytest.mark.parametrize(
    "words",
    [
        "",
        "several",
        "five three",
        "twenty eleven",
        "twenty zero",
        "hundred",
        "one hundred and",
        "one thousand two million",
        "about five",
        "-five",
        "\u2212five",
        "five-",
        "twenty--five",
        "5",
    ],
)
def test_unreadable_number_words_fail_closed(words: str) -> None:
    with pytest.raises(NormalizationError) as excinfo:
        parse_fact_value(_fact(words, format="ixt-sec:numwordsen"))
    assert excinfo.value.reason_code == ReasonCode.UNPARSEABLE_FACT_VALUE


def test_rounded_restatement_of_a_table_value_is_a_duplicate() -> None:
    # The table says 1,818 (millions); the prose says $1.8 billion.
    precise, rounded = _normalize_excerpt("sec_excerpt_crm_20230731.html")
    assert (precise.value, precise.duplicate_of) == ("1818000000", None)
    assert (rounded.value, rounded.duplicate_of) == ("1800000000", precise.id)


def test_most_precise_value_is_canonical_when_the_rounded_one_comes_first() -> None:
    # The prose ($2.1 billion) precedes the table (2,143 millions).
    rounded, precise = _normalize_excerpt("sec_excerpt_crm_20250131.html")
    assert (precise.value, precise.duplicate_of) == ("2143000000", None)
    assert (rounded.value, rounded.duplicate_of) == ("2100000000", precise.id)


def test_rounded_duplicate_is_not_a_restatement() -> None:
    name = "sec_excerpt_crm_20230731.html"
    key = _normalize_excerpt(name)[0].fact_key
    unchanged = {key: PriorFact(fact_id="earlier", value="1818000000")}
    assert [f.restates for f in _normalize_excerpt(name, unchanged)] == [None, None]
    # The earlier filing reported a different amount that happens to equal the rounding.
    changed = {key: PriorFact(fact_id="earlier", value="1800000000")}
    assert [f.restates for f in _normalize_excerpt(name, changed)] == ["earlier", "earlier"]


def _normalize_duplicates(*facts: InlineFact):
    return normalize_facts(
        _document(list(facts), {"c1": DURATION_CTX}),
        entity_id=ENTITY,
        document_version_id=VERSION,
    )


def test_duplicate_accuracy_scaling_overflow_is_quarantined() -> None:
    with localcontext() as context:
        context.Emax = 9  # The amount fits, but checking tenths would exceed the limit.
        with pytest.raises(NormalizationError) as excinfo:
            _normalize_duplicates(
                _fact("1250", scale=6, decimals="1"), _fact("1200", scale=6, decimals="-6")
            )
        assert excinfo.value.reason_code == ReasonCode.INVALID_SCALE


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_fact("0", decimals="0"), _fact("1", decimals="0")),
        (_fact("1818", decimals="0"), _fact("1900", decimals="-2")),  # not a rounding of it
        (_fact("1818", decimals="0"), _fact("1800", decimals="INF")),
        (_fact("1818", decimals="0"), _fact("1800")),  # no stated accuracy
        (_fact("1818", decimals="0"), _fact("1800", decimals="about -2")),
        (_fact("1818", decimals="0"), _fact("1800", decimals="-999999999999")),
        # An implausible accuracy must not let a value agree with everything.
        (_fact("1818", decimals="0"), _fact("1800", decimals="-99")),
        (_fact("1818", decimals="0"), _fact("0", decimals="-99")),
        # 5 cannot be an amount rounded to the nearest thousand.
        (_fact("400", decimals="0"), _fact("5", decimals="-3")),
        # Rounding the same amount to the same place gives one value, not two.
        (_fact("2", decimals="0"), _fact("3", decimals="0")),
        (_fact("1000", decimals="-3"), _fact("999", decimals="-3")),
        # 1499 is not a multiple of a thousand, so it was not rounded to one.
        (_fact("1499", decimals="-3"), _fact("1998", decimals="INF")),
        # A whole unit apart, in more digits than Decimal's default precision.
        (
            _fact("1000000000000000.000000000001", decimals="12"),
            _fact("1000000000000000.000000000002", decimals="INF"),
        ),
        (
            _fact("1500.0000000000000000000000001", decimals="INF"),
            _fact("1000", decimals="-3"),
        ),
    ],
)
def test_values_that_rounding_does_not_explain_still_conflict(
    first: InlineFact, second: InlineFact
) -> None:
    for pair in ((first, second), (second, first)):
        with pytest.raises(NormalizationError) as excinfo:
            _normalize_duplicates(*pair)
        assert excinfo.value.reason_code == ReasonCode.INCONSISTENT_DUPLICATE


@pytest.mark.parametrize("decimals", ["-2", "-002", " -2 ", "-" + "0" * 5000 + "2"])
def test_equivalent_spellings_of_an_accuracy_agree(decimals: str) -> None:
    facts = _normalize_duplicates(_fact("1818", decimals="0"), _fact("1800", decimals=decimals))
    assert facts[1].duplicate_of == facts[0].id


def test_rounded_midpoint_agrees_in_either_direction() -> None:
    # Filers round 2.5 to either 2 or 3; both agree with it.
    for rounded in ("2", "3"):
        facts = _normalize_duplicates(_fact("2.5", decimals="1"), _fact(rounded, decimals="0"))
        assert facts[1].duplicate_of == facts[0].id


def test_every_duplicate_must_agree_with_every_other_in_any_order() -> None:
    # 14.9 and 20 (to the nearest ten) each agree with 15, but not with each other.
    trio = (_fact("15", decimals="0"), _fact("14.9", decimals="1"), _fact("20", decimals="-1"))
    for order in itertools.permutations(trio):
        with pytest.raises(NormalizationError) as excinfo:
            _normalize_duplicates(*order)
        assert excinfo.value.reason_code == ReasonCode.INCONSISTENT_DUPLICATE


def test_equal_values_keep_the_first_occurrence_canonical() -> None:
    first, second = _normalize_duplicates(_fact("1800", decimals="-2"), _fact("1800", decimals="0"))
    assert first.duplicate_of is None
    assert second.duplicate_of == first.id


def test_typed_dimensions_keep_separate_amounts_apart() -> None:
    facts = _normalize_excerpt("sec_excerpt_crm_20260731.html")
    axis = "us-gaap:StatementOfIncomeLocationBalanceAxis"
    compensation = [
        (f.value, dict(f.dimensions))
        for f in facts
        if f.concept == "us-gaap:ShareBasedCompensation"
    ]
    assert compensation == [
        ("147000000", {axis: "us-gaap:CostOfGoodsAndServicesSold"}),
        ("301000000", {axis: "us-gaap:ResearchAndDevelopmentExpense"}),
    ]


def test_typed_only_value_is_not_a_company_total() -> None:
    (fact,) = _normalize_excerpt("sec_excerpt_snow_20230430.html")
    assert fact.value == "0.57"
    assert dict(fact.dimensions) == {
        "us-gaap:RevenueRemainingPerformanceObligationExpectedTimingOfSatisfactionStartDateAxis": (
            "2023-05-01"
        )
    }


def test_empty_typed_member_still_marks_the_value_as_dimensional() -> None:
    raw = re.sub(
        rb"(<xbrldi:typedMember[^>]*>).*?(</xbrldi:typedMember>)",
        rb'\1<us-gaap:date.domain xsi:nil="true"/>\2',
        fixture_bytes("sec_excerpt_snow_20230430.html"),
    )
    (context,) = parse_filing(raw).contexts.values()
    assert list(context.dimensions.values()) == [""]


def _typed_member_value(content: bytes) -> str:
    raw = re.sub(
        rb"(<xbrldi:typedMember[^>]*>).*?(</xbrldi:typedMember>)",
        lambda match: match[1] + content + match[2],
        fixture_bytes("sec_excerpt_snow_20230430.html"),
        flags=re.DOTALL,
    )
    (context,) = parse_filing(raw).contexts.values()
    (value,) = context.dimensions.values()
    return value


def test_typed_member_ignores_layout_whitespace() -> None:
    assert _typed_member_value(b"\n  <x:d>1</x:d>\n") == "1"
    assert _typed_member_value(b"<x:d/>") == ""


def test_typed_member_with_several_elements_is_rejected() -> None:
    # Flattened to text, 1 and 23 would pass for 12 and 3.
    with pytest.raises(ParseError) as excinfo:
        _typed_member_value(b"<x:d><x:a>1</x:a><x:b>23</x:b></x:d>")
    assert excinfo.value.reason_code == ReasonCode.UNKNOWN_CONTEXT


def test_value_keeps_every_digit_through_sign_and_scale() -> None:
    digits = "1234567890.12345678901234567890123"
    fact = _fact(digits, decimals="INF", scale=3, sign="-")
    assert str(parse_fact_value(fact)) == "-1234567890123.45678901234567890123"


def test_fact_key_separators_inside_a_typed_value_cannot_collide() -> None:
    period = {
        "period_type": "instant",
        "period_instant": date(2026, 3, 31),
        "period_start": None,
        "period_end": None,
    }
    one_axis = fact_key("c", "USD", dimensions={"a:X": "1;a:Y=2"}, **period)
    two_axes = fact_key("c", "USD", dimensions={"a:X": "1", "a:Y": "2"}, **period)
    assert one_axis != two_axes


@pytest.mark.parametrize("part", ["concept", "unit", "dimension"])
def test_fact_key_stays_short_enough_to_index_and_still_distinguishes(part: str) -> None:
    long_text = "\u20ac" * 3000
    keys = set()
    for value in (long_text, long_text + "x"):
        parts = {"concept": "c", "unit": "USD", "dimension": "d", part: value}
        keys.add(
            fact_key(
                parts["concept"],
                parts["unit"],
                period_type="instant",
                period_instant=date(2026, 3, 31),
                period_start=None,
                period_end=None,
                dimensions={"a:X": parts["dimension"]},
            )
        )
    assert len(keys) == 2
    # PostgreSQL refuses a B-tree entry over 2704 bytes.
    assert all(len(key.encode()) < 2704 for key in keys)


def test_fact_key_that_already_fits_the_index_is_left_literal() -> None:
    # Stored keys must keep matching, or a restatement of them would be missed.
    member = "a:" + "M" * 2640
    key = fact_key(
        "c",
        "USD",
        period_type="instant",
        period_instant=date(2026, 3, 31),
        period_start=None,
        period_end=None,
        dimensions={"a:X": member},
    )
    assert key == f"c|USD|instant:2026-03-31|a:X={member}"
