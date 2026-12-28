"""Question parsing for the facts lane: period hints and bounded run time."""

from __future__ import annotations

import time
from dataclasses import replace

import pytest

from fel_retrieval.fact_search import fact_inputs


@pytest.mark.parametrize(
    "question,quarters",
    [
        ("Compare Q1 2024 vs Q3 2023 revenue", ["2023Q3", "2024Q1"]),
        ("Compare Q1 2023 vs Q3 2024 revenue", ["2023Q1", "2024Q3"]),
        ("Revenue in 2024 Q1, 2023 Q3", ["2023Q3", "2024Q1"]),
        ("Third quarter of fiscal 2025 revenue", ["2025Q3"]),
        ("Q1 and Q3 2024 revenue", ["2024Q1", "2024Q3"]),
        ("Q1 2024 vs 2023 revenue", ["2023Q1", "2024Q1"]),
        ("In 2024, what was Q2 revenue?", ["2024Q2"]),
        ("Q2 revenue", ["Q2"]),
        ("First-quarter 2024 revenue", ["2024Q1"]),
        ("Compare Q1-2024 vs Q3-2023 revenue", ["2023Q3", "2024Q1"]),
        ("Compare Q1–2024 vs Q3 — 2023 revenue", ["2023Q3", "2024Q1"]),
        ("Compare 2024–Q1 vs 2023-Q3 revenue", ["2023Q3", "2024Q1"]),
        ("Revenue from Q1 2023 - Q1 2024", ["2023Q1", "2024Q1"]),
    ],
)
def test_each_quarter_keeps_its_own_year(question: str, quarters: list[str]) -> None:
    inputs = fact_inputs(question)
    assert inputs is not None and inputs.quarters == quarters


_H1 = "2024-01-01/2024-06-30"


@pytest.mark.parametrize(
    "question,periods,days,years",
    [
        ("Revenue from January 1, 2024 to June 30, 2024", [_H1], [182], []),
        ("Revenue between 2024-01-01 and 2024-06-30", [_H1], [182], []),
        ("Revenue 2024-01-01 through 2024-09-30", ["2024-01-01/2024-09-30"], [274], []),
        (
            "Revenue from January 1, 2021 to December 31, 2023",
            *(["2021-01-01/2023-12-31"], [365], [2021, 2022, 2023]),
        ),
        # The year may stand only beside the last date.
        ("Revenue between January 1 and June 30, 2024", [_H1], [182], []),
        ("Revenue, January 1 – June 30, 2024", [_H1], [182], []),
        ("Revenue from Oct. 1 to March 31, 2024", ["2023-10-01/2024-03-31"], [183], []),
        (
            "Revenue from January 1 to June 30, 2024 and 2023",
            *([_H1, "2023-01-01/2023-06-30"], [181, 182], []),
        ),
        (
            "Compare revenue from January 1, 2024 to June 30, 2024 "
            "with July 1, 2023 to September 30, 2023",
            *([_H1, "2023-07-01/2023-09-30"], [92, 182], []),
        ),
        # Two dates that no word joins into a range.
        (
            "Goodwill at June 30, 2024 and June 30, 2023",
            *(["2024-06-30", "2023-06-30"], [], []),
        ),
        (
            "Goodwill at January 1, 2024 and June 30, 2024",
            *(["2024-01-01", "2024-06-30"], [], []),
        ),
        ("Goodwill at December 31 and June 30, 2024", ["2024-12-31", "2024-06-30"], [], []),
    ],
)
def test_a_date_range_keeps_its_own_start_and_end(
    question: str, periods: list[str], days: list[int], years: list[int]
) -> None:
    inputs = fact_inputs(question)
    assert inputs is not None
    assert (inputs.periods, inputs.days, inputs.years) == (periods, days, years)


@pytest.mark.parametrize(
    "question,days",
    [
        ("Net sales for the 13 weeks ended November 1, 2025", [91]),
        ("Net sales for the thirteen and thirty-nine weeks ended November 1, 2025", [91, 273]),
        ("Net sales for the fifty-two weeks ended January 31, 2026", [364]),
        ("Net sales, 12-week quarter", [84]),
    ],
)
def test_weeks_name_a_length_and_never_a_metric(question: str, days: list[int]) -> None:
    inputs = fact_inputs(question)
    assert inputs is not None and inputs.days == days
    assert inputs.terms.split()[0] == "revenue" and "week" not in inputs.terms


@pytest.mark.parametrize(
    "question,periods,days",
    [
        # A month's last day closes one period; it does not open the next.
        (
            "How did quarterly revenue change from March 31, 2020 to December 31, 2020?",
            *(["2020-03-31", "2020-12-31"], [91]),
        ),
        ("Goodwill between March 31 and June 30, 2020", ["2020-03-31", "2020-06-30"], [92]),
        ("Revenue change from 2022-12-31 to 2024-12-31", ["2022-12-31", "2024-12-31"], [365]),
        # More than a year keeps the years between its ends.
        ("Revenue from 2022-12-31 to 2024-12-31", ["2022-12-31/2024-12-31"], [365]),
        # So does any date in a question about a change ...
        (
            "How much did annual revenue grow from January 1, 2023 to December 30, 2023?",
            *(["2023-01-01", "2023-12-30"], [365]),
        ),
        ("Revenue decline from March 28 to June 27, 2020", ["2020-03-28", "2020-06-27"], [92]),
        # ... unless the range is what is compared.
        (
            "Compare revenue from January 1 to June 30, 2024 with 2022",
            *([_H1, "2022-01-01/2022-06-30"], [181, 182]),
        ),
        ("Revenue from January 1 to June 30, 2024 versus Q1 2023", [_H1], [182]),
        ("Comparable revenue from January 1 to June 30, 2024", [_H1], [182]),
        # The length of more than a year counts only when the question names no other.
        ("Quarterly revenue from 2022-03-31 to 2024-03-31", ["2022-03-31/2024-03-31"], [91]),
        (
            "Difference in quarterly revenue between March 31, 2022 and March 31, 2024",
            *(["2022-03-31", "2024-03-31"], [91]),
        ),
    ],
)
def test_a_change_between_two_dates_is_not_one_period(
    question: str, periods: list[str], days: list[int]
) -> None:
    inputs = fact_inputs(question)
    assert inputs is not None and (inputs.periods, inputs.days) == (periods, days)


@pytest.mark.parametrize(
    "question,plain",
    [
        ("Revenue for the F\u0130RST quarter of 2024?", "Revenue for the FIRST quarter of 2024?"),
        ("Revenue for the f\u0131rst quarter of 2024", "Revenue for the first quarter of 2024"),
        ("Revenue from \u017fep 1 to Oct 31, 2024", "Revenue from sep 1 to Oct 31, 2024"),
        ("Revenue, 13 wee\u212as, 2024", "Revenue, 13 weeKs, 2024"),
    ],
)
def test_letters_that_match_ascii_without_case_are_read_as_ascii(question: str, plain: str) -> None:
    inputs, expected = fact_inputs(question), fact_inputs(plain)
    assert inputs is not None and expected is not None
    assert replace(inputs, literal=plain) == expected
    assert inputs.literal == question


_PIECES = [
    *("F\u0130RST quarter ", "\u017fep 1 to ", "\u0130", "\u0131", "\u017f", "\u212a"),
    *("March 31 to ", "change ", "revenue from contracts with customers "),
    *(" ", "\t\n", "'", "’", "-", "–", ",", "0", "2", "20", "2024", "2024 ", "a", "and ", ", and"),
    *("and", " and", "fy", "FY ", "FY 2023 ", "FY '", "fiscal ", "fiscal year ", "q1", "Q1 "),
    *(
        "Q1 2024 ",
        "Q1-2024",
        "Q1 - ",
        "2024-Q1",
        "2024 Q1 ",
        "first quarter ",
        "filed ",
        "filed on ",
        "filed in 2024 ",
    ),
    *("due ", "due in 2030 ", "since ", "since 1900 ", "from ", "between ", "1900 to 2099 "),
    *(
        "jan ",
        "January 1 ",
        "January 1 to ",
        "January 1 and ",
        "January 1, 2024 ",
        "January 1, 2024 to ",
        "January 1, 2024 and ",
        "2024-01-01",
    ),
    *("2024-01-01/", "2024-01-01 to ", "three ", "three and six months ", "13 weeks ", "13 "),
    *("fifty two ", "first-", "net sales "),
    *("class ", "US ", "R & D"),
    *("aB", "Aa", "vs. ", "&", "or ", "to ", "ended ", "Revenue "),
]
_ENDS = ["", "202X", "2023 to FY 202X", " January 1, 2024", " months", "!"]


def test_a_range_over_millennia_names_only_years_that_a_filing_can_have() -> None:
    # Every fact is compared with every quarter, so the list must stay short.
    inputs = fact_inputs("revenue Q1 Q2 Q3 Q4 from 0001-01-01 to 9999-12-31")
    assert inputs is not None
    assert (inputs.years[0], inputs.years[-1]) == (1900, 2099)
    assert len(inputs.quarters) == 800


def test_the_longest_question_is_parsed_in_bounded_time() -> None:
    gap = " " * 1988
    slowest, slowest_question = 0.0, ""
    questions = [f"Revenue FY{gap}2023 to FY{gap}202X"]
    questions += [
        start + (piece * 4000)[: 4000 - len(start) - len(end)] + end
        for piece in _PIECES
        for start in ("", "Revenue from FY 2023 ")
        for end in _ENDS
    ]
    questions += [
        f"Revenue {a * (1900 // len(a))}2023{b * (1900 // len(b))}202X"
        for a in _PIECES
        for b in _PIECES
    ]
    for question in questions:
        start_time = time.process_time()
        fact_inputs(question)
        taken = time.process_time() - start_time
        if taken > slowest:
            slowest, slowest_question = taken, question
    print(f"slowest {slowest * 1000:.1f} ms of {len(questions)}: {slowest_question[:60]!r}")
    # Ordinary time is a few milliseconds; the margin is for a busy host.
    assert slowest < 0.5, slowest_question[:200]
