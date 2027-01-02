"""Magnitude-suffix, full-consumption, declared-scale and declared-sign guards.

PR #145 review blockers 1, 2, 3 and 6. Every case here is a wrong *number* —
the failure mode a review pipeline cannot catch, because a proposal carrying a
plausible figure at the wrong order of magnitude looks exactly like a correct
one. The contract convention under test is mantissa + exponent, which is what
`packages/contracts/fixtures/extraction-payloads.valid.json` itself stores
(`{"raw_value": "$100 million", "value": "100", "scale": 6}`).
"""

from __future__ import annotations

from decimal import Decimal, localcontext
from typing import Any

import pytest

from fel_workers.extraction.normalize import normalize_payload, parse_numeric
from fel_workers.extraction.types import NORMALIZER_BLOCKERS_KEY
from fel_workers.extraction.validate import validate_proposals
from fel_workers.extraction.validate.range import SCALE_MAX, SCALE_MIN, range_errors

_RUN_ID = "11111111-1111-4111-8111-111111111111"


# ---------------------------------------------------------------------------
# Blocker 1 — the suffix table was incomplete and case-confused.
# ---------------------------------------------------------------------------

# (raw_value, expected mantissa, expected exponent). Every row that was WRONG at
# PR #145 head is marked; the rest are the rows that were already right and must
# stay right.
_SUFFIX_CASES: list[tuple[str, str, int]] = [
    # -- already correct, kept as regression guards --------------------------
    ("$4.2M", "4.2", 6),
    ("$4.2 million", "4.2", 6),
    ("$100 millions", "100", 6),
    ("$5m", "5", 6),
    ("3.0 billion", "3.0", 9),
    ("$2B", "2", 9),
    ("4.1 billions", "4.1", 9),
    ("1.2k", "1.2", 3),
    ("7k", "7", 3),
    ("3.5 thousand", "3.5", 3),
    ("$4,200 thousand", "4200", 3),
    # -- WRONG at head: 'bn' fell off the table, so scale collapsed to 0 -----
    ("$4.2bn", "4.2", 9),
    ("US$4.2 bn", "4.2", 9),
    ("$4.2 BN", "4.2", 9),
    # -- WRONG at head: 'MM' is millions by filing convention, not 0 --------
    ("$4.2 MM", "4.2", 6),
    ("6 mm", "6", 6),
    ("$18 mn", "18", 6),
    # -- WRONG at head: trillions had no entry at all ----------------------
    ("1.2 trillion", "1.2", 12),
    ("3 trillions", "3", 12),
    ("9 tn", "9", 12),
    # -- already correct: the \b anchor rejects unit words ------------------
    ("150 bps", "150", 0),
    ("45 basis points", "45", 0),
    ("5 basis points", "5", 0),
    ("12 months", "12", 0),
    ("18 months", "18", 0),
    # -- WRONG at head: 'm/m' is month-over-month, it must NOT scale -------
    ("100 m/m", "100", 0),
    ("100 M/M", "100", 0),
    ("2.5 y/y", "2.5", 0),
    ("1 q/q", "1", 0),
    ("4 b/b", "4", 0),
    # A genuine per-unit rate keeps its exponent: the ratio guard is keyed on
    # the same token repeating, not on the slash alone.
    ("$5bn/yr", "5", 9),
    # A bare 't' is tons/tonnes in filings, never trillions.
    ("9 t", "9", 0),
]


@pytest.mark.parametrize(("raw", "mantissa", "exponent"), _SUFFIX_CASES)
def test_magnitude_suffix_table(raw: str, mantissa: str, exponent: int) -> None:
    value, scale, _sign = parse_numeric(raw)
    assert (value, scale) == (
        Decimal(mantissa),
        exponent,
    ), f"{raw!r} -> ({value}, {scale}), expected ({mantissa}, {exponent})"


def test_every_suffix_exponent_is_a_decimal_magnitude() -> None:
    """thousand=3, million=6, billion=9, trillion=12 — no SI 'm=milli' leaks in."""
    from fel_workers.extraction.normalize.numeric import _SCALE_SUFFIX

    assert set(_SCALE_SUFFIX.values()) == {3, 6, 9, 12}
    # Case folding: uppercase filing notation resolves to the same exponent.
    for token, exponent in _SCALE_SUFFIX.items():
        assert parse_numeric(f"1 {token.upper()}")[1] == exponent


# ---------------------------------------------------------------------------
# Blocker 2 — a non-consuming match silently truncated the magnitude.
# ---------------------------------------------------------------------------

# Each of these returned a wrong magnitude at head (the value in the comment),
# because `re.search` took the first token and discarded the remainder.
_TRUNCATING_CASES = [
    ("12,34,567", "12"),
    ("4,200,00", "4200"),
    ("1,23", "1"),
    ("$ 1 234 567", "1"),
    ("1e6", "1"),
    ("1.2.3", "1.2"),
    (",234", "234"),
]


@pytest.mark.parametrize(("raw", "head_value"), _TRUNCATING_CASES)
def test_partial_numeric_match_fails_closed(raw: str, head_value: str) -> None:
    """A number we cannot read in full raises instead of guessing its magnitude."""
    with pytest.raises(ValueError) as excinfo:
        parse_numeric(raw)
    message = str(excinfo.value)
    assert "unconsumed numeric remainder" in message or "malformed grouped number" in message
    del head_value


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Full-consumption must not start rejecting well-formed input.
        ("4200000", Decimal("4200000")),
        ("1,234,567", Decimal("1234567")),
        ("$1,234.50", Decimal("1234.50")),
        ("12345.67", Decimal("12345.67")),
        ("-1234", Decimal("-1234")),
        ("(1,234)", Decimal("-1234")),
        ("$(2,500) thousand", Decimal("-2500")),
        (".5", Decimal("0.5")),
        ("0.5", Decimal("0.5")),
        ("999", Decimal("999")),
        ("0", Decimal("0")),
        ("-2.5%", Decimal("-2.5")),
        # Prose around a single number is fine — only leftover DIGITS are fatal.
        ("US$4.2 bn", Decimal("4.2")),
        ("approximately $120 million", Decimal("120")),
        ("$4.2 million.", Decimal("4.2")),
    ],
)
def test_full_consumption_keeps_well_formed_values(raw: str, expected: Decimal) -> None:
    value, _scale, _sign = parse_numeric(raw)
    assert value == expected


# ---------------------------------------------------------------------------
# Blockers 3 and 6 — declared scale / sign were never validated against the value.
# ---------------------------------------------------------------------------


def _kpi(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": "extraction-payload/v1",
        "kind": "kpi",
        "entity_id": "11111111-1111-4111-8111-111111111111",
        "issuer_label": "Example SaaS",
        "metric_id": "arr",
        "raw_value": "1234",
        "value": "1234",
        "unit": "USD",
        "currency": "USD",
        "scale": 0,
        "sign": "positive",
        "period": {"type": "instant", "instant": "2026-06-30"},
        "dimensions": {},
        "qualifiers": {"currency": "USD", "construction": "reported_arr", "scope": "consolidated"},
        "reported_or_derived": "reported",
    }
    payload.update(overrides)
    return payload


def _summary_blockers(payload: dict[str, Any]) -> list[str]:
    result = validate_proposals(run_id=_RUN_ID, payloads=[payload])
    assert result.proposals, "payload produced no draft to inspect"
    return list(result.proposals[0].validation_summary["blockers"])


@pytest.mark.parametrize(
    ("scale", "expected_blocker"),
    [
        (99, "scale out of range: 99"),
        (SCALE_MAX + 1, f"scale out of range: {SCALE_MAX + 1}"),
        (-3, "scale out of range: -3"),
        (SCALE_MIN - 1, f"scale out of range: {SCALE_MIN - 1}"),
        ("6", "scale must be int"),
        (True, "scale must be int"),
    ],
)
def test_implausible_declared_scale_is_blocked_not_applied(
    scale: Any, expected_blocker: str
) -> None:
    """A model-declared exponent is checked BEFORE it is used, and never raises.

    At PR #145 head `payload.py` forced `scale = 0`, so a declared 99 multiplied
    the value into a 100-digit integer and a declared -3 silently divided it by
    1000 — and `range_errors`' two messages were unreachable, with zero coverage
    anywhere in the repo. The exponent is now carried, so the payload is blocked
    for review instead of being rewritten, and the value keeps its mantissa.
    """
    out = normalize_payload(_kpi(scale=scale))

    # The mantissa is untouched: no inflation, no silent division.
    assert out["value"] == "1234"
    # Reported as a blocker rather than an exception — the pipeline expects blockers.
    assert expected_blocker in out[NORMALIZER_BLOCKERS_KEY]
    # And range_errors, previously unreachable, now fires on the live path too.
    assert expected_blocker in range_errors(out)
    # It reaches the reviewer through validation_summary, exactly once.
    blockers = _summary_blockers(out)
    assert blockers.count(expected_blocker) == 1
    result = validate_proposals(run_id=_RUN_ID, payloads=[out])
    assert result.proposals[0].validation_summary["ok"] is False


@pytest.mark.parametrize("scale", [SCALE_MIN, 3, 6, 9, SCALE_MAX])
def test_valid_declared_scale_is_carried_without_a_blocker(scale: int) -> None:
    """Boundary values inside the bound are honoured silently, exponent preserved."""
    out = normalize_payload(_kpi(scale=scale))
    assert out["scale"] == scale
    assert out["value"] == "1234"
    assert NORMALIZER_BLOCKERS_KEY not in out
    assert range_errors(out) == []


def test_field_text_suffix_overrides_a_declared_scale_without_compounding() -> None:
    """A suffix in the field's own text is authoritative; the two never multiply."""
    out = normalize_payload(_kpi(raw_value="$4.2 million", value="$4.2 million", scale=3))
    assert (out["value"], out["scale"]) == ("4.2", 6)


def test_guidance_range_bounds_are_restated_onto_one_exponent() -> None:
    """One payload carries one `scale`, so mixed-magnitude bounds are reconciled."""
    out = normalize_payload(
        {
            "schema_version": "extraction-payload/v1",
            "kind": "guidance",
            "shape": "range",
            "entity_id": "11111111-1111-4111-8111-111111111111",
            "issuer_label": "Example SaaS",
            "metric_id": "revenue",
            "raw_value": "$900 million to $1.2 billion",
            "low": "900 million",
            "high": "1.2 billion",
            "unit": "USD",
            "currency": "USD",
            "period": {"type": "forecast", "end": "2027-06-30"},
            "dimensions": {},
            "qualifiers": {},
        }
    )
    # Smallest exponent wins, so every restatement is an exact left shift.
    assert (out["low"], out["high"], out["scale"]) == ("900", "1200", 6)
    # And the ordering the range validator depends on survives the restatement.
    assert Decimal(out["low"]) < Decimal(out["high"])


def test_declared_sign_that_contradicts_the_value_is_blocked() -> None:
    """Blocker 6: the loss -> profit inversion, relocated to the declared sign.

    At head `out["sign"] = out.get("sign") or sign` let a model-declared
    `positive` stand over a value normalizing to -1234.5, with zero blockers.
    """
    out = normalize_payload(_kpi(raw_value="(1,234.50)", value="-1234.50", sign="positive"))

    assert out["value"] == "-1234.5"
    # The value is the authoritative number, so the derived sign wins ...
    assert out["sign"] == "negative"
    # ... and the disagreement is reported rather than silently overwritten.
    assert out[NORMALIZER_BLOCKERS_KEY] == [
        "sign contradicts value: declared positive, value is negative"
    ]
    blockers = _summary_blockers(out)
    assert "sign contradicts value: declared positive, value is negative" in blockers


@pytest.mark.parametrize(
    ("value", "declared"),
    [("1234", "positive"), ("-1234", "negative"), ("0", "zero")],
)
def test_agreeing_declared_sign_produces_no_blocker(value: str, declared: str) -> None:
    out = normalize_payload(_kpi(value=value, raw_value=value, sign=declared))
    assert out["sign"] == declared
    assert NORMALIZER_BLOCKERS_KEY not in out


def test_unknown_declared_sign_is_blocked() -> None:
    out = normalize_payload(_kpi(sign="up"))
    assert out["sign"] == "positive"
    assert out[NORMALIZER_BLOCKERS_KEY] == ["sign must be positive/negative/zero: 'up'"]


def test_normalizer_blockers_survive_renormalization() -> None:
    """Re-normalizing (which crash-resume does) neither loses nor duplicates them."""
    once = normalize_payload(_kpi(raw_value="(1,234.50)", value="-1234.50", sign="positive"))
    twice = normalize_payload(once)
    assert twice[NORMALIZER_BLOCKERS_KEY] == once[NORMALIZER_BLOCKERS_KEY]
    assert twice["value"] == once["value"]
    assert twice["scale"] == once["scale"]


def test_normalizer_blockers_never_reach_the_persisted_payload_or_its_hash() -> None:
    """The metadata key is `_`-prefixed, so it is stripped before schema/persist."""
    out = normalize_payload(_kpi(scale=99))
    result = validate_proposals(run_id=_RUN_ID, payloads=[out])
    draft = result.proposals[0]
    assert NORMALIZER_BLOCKERS_KEY not in draft.payload
    clean = normalize_payload(_kpi(scale=99))
    clean.pop(NORMALIZER_BLOCKERS_KEY)
    # Same content-address whether or not the blocker metadata rode along.
    assert (
        draft.raw_payload_hash
        == validate_proposals(run_id=_RUN_ID, payloads=[clean]).proposals[0].raw_payload_hash
    )


# ---------------------------------------------------------------------------
# A declared scale that contradicts the magnitude stated in raw_value.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "value", "scale"),
    [
        ("$100 million", "100", 9),
        ("$100 million", "100", 3),
        ("$100 million", "100", 0),
        ("$100 million", "100", None),
        ("$100 million", "100000000", 6),
        ("$100 million", "100 billion", 6),
        ("approximately $4.2bn", "4.2", 6),
        ("$100 million in FY2026", "100", 9),
        ("$100 million, up 100%", "100", 0),
        ("$100 million, up 100 percent", "100", 0),
        ("$100 million, up 100 bps", "100", 0),
        ("$100 million, up 100 basis points", "100", 0),
        ("$100 million, up 100％", "100", 0),
        ("$100 million, a 100-percent increase", "100", 0),
        ("$100 million, up 100 %", "100", 0),
        ("100% of $100 million", "100", 0),
        ("$500 million in FY2026", "500", 0),
        ("$500 million in 2026", "500", 0),
        ("Up from FY2025 to $500 million", "20", 9),
        ("2025 approximately $20 million", "20", 8),
        ("2025 $20 million", "20", 8),
        ("$3 million in Q3", "3", 0),
        ("$100-million revenue target", "100", 9),
        ("$100-million revenue target", "100", 0),
        ("Fiscal 2026 – $5 million", "5", 9),
        ("Revenue of $45,200 (in thousands), including $1.2 million from acquisitions", "45200", 6),
        ("a $100 million percentage-of-completion contract", "100", 9),
        ("$100 million BP investment", "100", 9),
        ("FY2025 (in millions), sales $3 million", "2025", 6),
        ("Year ended December 31, 2025 (in millions), sales $3 million", "2025", 6),
        ("As of December 31, 2025 (in millions), sales $3 million", "2025", 6),
    ],
)
def test_scale_contradicting_raw_value_is_blocked(raw: str, value: str, scale: int | None) -> None:
    out = normalize_payload(_kpi(raw_value=raw, value=value, scale=scale))

    assert any(b.startswith("scale contradicts raw_value") for b in _summary_blockers(out))
    assert normalize_payload(out) == out


@pytest.mark.parametrize(
    ("raw", "value", "scale"),
    [
        ("$100 million", "100", 6),
        ("FY2026 (in millions): 100", "100", 6),
        ("Year ended December 31, 2025 (in millions): Revenue 100", "100", 6),
        ("As of December 31, 2025 (in millions): Revenue 100", "100", 6),
        ("$100 million", "100000000", 0),
        ("$4.2 million", "4200", 3),
        ("$(4.2) million", "-4.2", 6),
        ("$4,200", "4200", 3),
        ("Revenue of $45,200 (in thousands), including $1.2 million from acquisitions", "45200", 3),
        ("12,500 customers generating $5 million", "12500", 0),
        ("Net loss (45,200) (in thousands), including $1.2 million in costs", "-45200", 3),
        ("no number here", "100", 9),
    ],
)
def test_scale_consistent_with_raw_value_is_not_blocked(raw: str, value: str, scale: int) -> None:
    out = normalize_payload(_kpi(raw_value=raw, value=value, scale=scale))

    assert not any(b.startswith("scale ") for b in out.get(NORMALIZER_BLOCKERS_KEY, []))


@pytest.mark.parametrize(
    ("raw", "unit", "value"),
    [
        ("Ten customers with ARR above $100k", "count", "10"),
        ("Ten subscribers with ARR above $100k", "subscribers", "10"),
        ("Two customers, each with more than 1 million users", "count", "2"),
        ("Up 150 bps on 5 million subscriptions", "BPS", "150"),
        ("Up 150 bps on 5 million subscriptions", "basis points", "150"),
        ("Ten customers with ARR above 100k USD", "count", "10"),
        ("Ten customers with ARR above 100k USD.", "count", "10"),
        ("Ten customers with ARR of $50-100k", "count", "10"),
        ("Ten customers with ARR of 50 to 100 thousand USD", "count", "10"),
        ("78% of $100 million", "ratio", "0.78"),
        ("Net retention of 120% across 1.2 million subscribers", "ratio", "1.2"),
        ("Net retention of 120% across 1.2 million subscribers", "pure", "1.2"),
        ("Up 150 bps on 5 million subscriptions", "bps", "150"),
        ("Margin expanded 150 basis points on $100 million of revenue", "bps", "150"),
    ],
)
def test_nonmonetary_field_is_not_scaled_by_a_dollar_amount(
    raw: str, unit: str, value: str
) -> None:
    out = normalize_payload(_kpi(raw_value=raw, unit=unit, value=value, scale=0, currency=None))
    assert not any(b.startswith("scale ") for b in out.get(NORMALIZER_BLOCKERS_KEY, []))


def test_derived_arr_does_not_compare_annualized_value_to_monthly_input() -> None:
    row = _kpi(raw_value="MRR of $5 million", value="60", scale=6, reported_or_derived="derived")
    assert not any(
        b.startswith("scale ") for b in normalize_payload(row).get(NORMALIZER_BLOCKERS_KEY, [])
    )


def test_guidance_floor_does_not_require_a_ceiling() -> None:
    out = normalize_payload(
        _kpi(kind="guidance", shape="floor", raw_value="at least $2 million", low="2", scale=6)
    )
    assert not any(b.startswith("scale ") for b in out.get(NORMALIZER_BLOCKERS_KEY, []))


@pytest.mark.parametrize(
    ("unit", "value"), [("USD/share", "0.85"), ("cents", "85"), ("cents/share", "85")]
)
def test_eps_in_cents_is_not_contradicted_by_revenue(unit: str, value: str) -> None:
    out = normalize_payload(
        _kpi(
            raw_value="EPS 85 cents on revenue of $100 million",
            unit=unit,
            value=value,
            scale=0,
        )
    )
    assert not any(b.startswith("scale ") for b in out.get(NORMALIZER_BLOCKERS_KEY, []))


def test_declared_currency_with_freeform_unit_still_checks_dollar_magnitude() -> None:
    out = normalize_payload(_kpi(raw_value="$100 million", unit="dollars", value="100", scale=9))
    assert any(b.startswith("scale ") for b in out.get(NORMALIZER_BLOCKERS_KEY, []))


@pytest.mark.parametrize(
    ("raw", "unit", "currency", "low", "high", "scale"),
    [
        ("EPS 85 to 90 cents on revenue of $100 million", "USD/share", "USD", ".85", ".90", 0),
        ("EPS $0.85 to 90 cents on revenue of $100 million", "USD/share", "USD", ".85", ".90", 0),
        ("EPS $0.85 to 90 cents on revenue of $100 million", "cents", "USD", "85", "90", 0),
        ("between 5 and 3 million subscribers", "subscribers", None, "3", "5", 6),
    ],
)
def test_both_bounds_share_the_unit_after_a_range(
    raw: str, unit: str, currency: str | None, low: str, high: str, scale: int
) -> None:
    out = normalize_payload(
        _kpi(
            kind="guidance",
            shape="range",
            raw_value=raw,
            unit=unit,
            currency=currency,
            low=low,
            high=high,
            scale=scale,
        )
    )
    assert not any(b.startswith("scale ") for b in out.get(NORMALIZER_BLOCKERS_KEY, []))


def test_separate_dollar_metric_does_not_hide_sized_count() -> None:
    out = normalize_payload(
        _kpi(
            raw_value="Customers: 2 million — $100 million revenue",
            unit="count",
            value="2",
            scale=9,
            currency=None,
        )
    )
    assert any(b.startswith("scale ") for b in out.get(NORMALIZER_BLOCKERS_KEY, []))


@pytest.mark.parametrize("currency", [None, "USD"])
@pytest.mark.parametrize("scale", [0, 3, 6])
@pytest.mark.parametrize("comparison", ["$100 million", "100 million USD", "$50-100 million"])
def test_dollar_comparator_cannot_substitute_for_a_sized_count(
    scale: int, comparison: str, currency: str | None
) -> None:
    out = normalize_payload(
        _kpi(
            raw_value=f"100 thousand customers with ARR above {comparison}",
            unit="count",
            value="100",
            scale=scale,
            currency=currency,
        )
    )
    blocked = any(b.startswith("scale ") for b in out.get(NORMALIZER_BLOCKERS_KEY, []))
    assert blocked == (scale != 3)


@pytest.mark.parametrize(
    ("raw", "low", "high", "scale", "blocked"),
    [
        ("$120 million to $125 million", "120", "125", 6, []),
        ("Revenue $100 million to $120 million and EPS $0.50 to $0.60", "0.50", "0.60", 0, []),
        ("$120 to $125 million", "120", "125", 6, []),
        ("$120-$125 million", "120", "125", 6, []),
        ("between $120 and $125 million", "120", "125", 6, []),
        ("$900 million to $1.2 billion", "900", "1200", 6, []),
        ("$120 million, plus or minus $2 million", "118", "122", 6, []),
        ("$120 ± $2 million", "118", "122", 6, []),
        ("$2,000,000 ± $100 thousand", "1.9", "2.1", 6, []),
        ("$120 +/- $2 million", "118", "122", 6, []),
        ("$120 plus or minus $2 million", "118", "122", 6, []),
        ("$120 ± $2 million", "118", "122", 9, ["low", "high"]),
        ("Net loss of $2 million plus or minus $1.9 million", "-3.9", "-.1", 6, []),
        ("Net loss of $2 million plus or minus $1.9 million", ".1", "3.9", 6, []),
        ("Guidance ($2 million ± $1.9 million)", ".1", "3.9", 6, []),
        ("−$1.9 million ± $2 million", "-3.9", ".1", 6, []),
        ("−$1.9 million ± $2 million", "-.1", "3.9", 6, ["low"]),
        ("$5 million ± 5%, versus $4.9 million last year", "4.75", "5.25", 6, []),
        ("$5 million ± 5%, versus $4.9 million last year", ".1", "9.9", 6, ["low"]),
        ("$2 million ± $1.9 million, vs $4 million last year", ".1", "3.9", 6, []),
        ("$2 million plus or minus $1.9 million", ".1", "3.9", 6, []),
        ("$2 million plus or minus $1.9 million", ".1", "3.9", 9, ["low", "high"]),
        ("net loss $150 to $120 million", "120", "150", 6, []),
        ("net loss $150 to $120 million", "120", "150", 0, ["low", "high"]),
        (
            "Revenue $120 million plus or minus $2 million, expenses $5 million to $8 million",
            "118",
            "122",
            6,
            [],
        ),
        ("Revenue $120M ± $2M with capex $3M–$5M", "118", "122", 6, []),
        ("Revenue $120M ± $2M with capex $3M–$5M", "118", "122", 9, ["low", "high"]),
        ("$50,000 to $1.2 million", "0.5", "1.2", 6, ["low"]),
        ("$500 to $1 million", "500", "1 million", 0, []),
        ("$500 to $1 million", "500", "1", 6, ["low"]),
        ("a loss of $500 to $1 million", "-500", "-1", 6, []),
        ("$50,000 to $1.2 million", "0.05", "1.2", 6, []),
        ("$0 to $5 million", "0", "5", 6, []),
        ("$900,000 to $1.2 million", "900", "1200", 3, []),
        ("\u2212$80 million to $5 million", "-80", "5", 6, []),
        ("\u2212$80 million to $5 million", "-80", "50", 6, ["high"]),
        ("\u2013$80 million to $5 million", "-80", "50", 6, ["high"]),
        ("$5 million to $80 million", "50", "80", 6, ["low"]),
        ("between $5 million and $80 million", "50", "80", 6, ["low"]),
        ("$5 million–$80 million", "50", "80", 6, ["low"]),
        ("$5 million-$80 million", "50", "80", 6, ["low"]),
        ("$5 million to $80 million, compared with $60 million last year", "50", "80", 6, ["low"]),
        ("up from $60 million, now $5 million to $80 million", "50", "80", 6, ["low"]),
        ("$5 million to $80 million or $50 million to $90 million", "50", "90", 6, []),
        ("a loss of $80 million to a profit of $5 million", "-80", "50", 6, ["high"]),
        ("a loss of $1 million to $20 million", "-20", "-1", 6, []),
        ("$120- to $125-million", "120", "125", 6, []),
        ("-$80 million to -$5 million", "-80", "-5", 6, []),
        ("($80) million to ($5) million", "-80", "-5", 6, []),
        ("$80 million to approximately $95 million", "80", "95", 6, []),
        ("-$80 to -$5 million", "-80", "-5", 6, []),
        ("$80 to approximately $95 million", "80", "95", 6, []),
        ("between -$80 and -$5 million", "-80", "-5", 6, []),
        ("-$80 million to -$5 million", "-80", "-50", 6, ["high"]),
        ("($80) million to ($5) million", "-80", "-50", 6, ["high"]),
        ("$5 million to approximately $80 million", "50", "80", 6, ["low"]),
        ("$120 million, subject to a $2 million variance", "118", "122", 6, []),
        ("$120 million, subject to a $2 million variance", "118", "122", 9, ["low", "high"]),
        ("$80 million net loss to a $5 million profit", "-80", "50", 6, ["high"]),
        ("($20) to $0 million", "-20", "0", 6, []),
        ("($20) to $0 million", "-20", "0", 0, ["low"]),
        ("$120- to $125-million", "120", "125", 0, ["low", "high"]),
        ("$120 million to $125 million", "120", "125", 9, ["low", "high"]),
        ("$120 to $125 million", "120", "125", 0, ["low", "high"]),
        ("$900 million to $1.2 billion", "900", "1.2", 6, ["high"]),
    ],
)
def test_range_bounds_are_checked_against_raw_value(
    raw: str, low: str, high: str, scale: int, blocked: list[str]
) -> None:
    out = normalize_payload(
        _kpi(kind="guidance", shape="range", raw_value=raw, low=low, high=high, scale=scale)
    )

    found = [b for b in out.get(NORMALIZER_BLOCKERS_KEY, []) if b.startswith("scale ")]
    assert [b.split()[3].rstrip(":") for b in found] == blocked


@pytest.mark.parametrize("precision", [5, 28])
def test_scale_comparison_is_exact_just_inside_tenfold_boundary(precision: int) -> None:
    with localcontext() as context:
        context.prec = precision
        out = normalize_payload(
            _kpi(raw_value="$1.000000000000000000000000000001 million", value="10", scale=6)
        )
    assert not any(b.startswith("scale ") for b in out.get(NORMALIZER_BLOCKERS_KEY, []))


def test_long_whitespace_runs_neither_stall_nor_change_parsing() -> None:
    # Regression for the normalize/review stall: the number regexes carry nested
    # optional '\s*' groups, which redistribute a long whitespace run among
    # themselves on a failing scan — polynomial in the run length, so a crafted
    # raw_value with a few hundred spaces stalled the scan for seconds to
    # minutes while proposals were locked. Whitespace runs are now collapsed to
    # one space before scanning, which is interchangeable for '\s*'/'\s+'
    # matching. Use CPU time so a busy CI runner cannot exhaust the budget
    # simply by descheduling the test process.
    from time import process_time

    from fel_workers.extraction.normalize.numeric import stated_magnitudes

    started = process_time()
    value, scale, _sign = parse_numeric("$100" + " " * 400 + "million")
    assert (value, scale) == (Decimal("100"), 6)

    trailing = stated_magnitudes("$100 million" + " " * 400 + "x")
    assert [m.amount for m in trailing] == [Decimal("100000000")]

    separated = stated_magnitudes("100" + " " * 400 + "5 million")
    assert [m.amount for m in separated] == [Decimal("100"), Decimal("5000000")]

    ranged = stated_magnitudes("$120" + " " * 200 + "to" + " " * 200 + "$125 million")
    assert [m.amount for m in ranged] == [Decimal("120000000"), Decimal("125000000")]
    assert [m.opens_range for m in ranged] == [True, False]

    with pytest.raises(ValueError, match="no numeric token"):
        parse_numeric("no digits" + " " * 400 + "here")
    assert process_time() - started < 2.0
