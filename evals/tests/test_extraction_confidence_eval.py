"""Offline extraction-confidence evaluation harness proofs."""

from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from fel_workers.extraction.hashing import sha256_hex
from harness.extraction_confidence_eval import (
    CaseValidationError,
    mock_case,
    prompt_bundle_hash,
    run_case,
    schema,
    score_definition_hash,
    validate_case_manifest,
    validate_case_series,
)
from migrate import main as migrate


def test_case_manifest_schema_is_committed_and_mock_case_validates() -> None:
    committed = json.loads(
        Path("evals/datasets/extraction-confidence/case-manifest.schema.json").read_text()
    )
    assert committed == schema()
    case = mock_case()
    assert validate_case_manifest(case) is case
    assert case["prompt"]["template_hash"] == prompt_bundle_hash()
    assert case["score_definition"]["score_definition_hash"] == score_definition_hash()


def test_case_manifest_rejects_original_score_definition() -> None:
    case = mock_case()
    case["score_definition"]["version"] = "validation-features-v1"
    with pytest.raises(CaseValidationError, match="score_definition"):
        validate_case_manifest(case)


@pytest.mark.parametrize(
    "remove",
    [
        "max_calls",
        "max_input_tokens",
        "max_output_tokens",
        "max_cost_usd",
        "max_wall_seconds",
    ],
)
def test_every_budget_field_is_required(remove: str) -> None:
    case = mock_case()
    del case["budget"][remove]
    with pytest.raises(CaseValidationError, match="budget"):
        validate_case_manifest(case)


@pytest.mark.parametrize(("cost", "valid"), [("1.5", True), ("0", False), ("2.000001", False)])
def test_budget_cost_is_a_decimal_within_worker_limits(cost: str, valid: bool) -> None:
    case = mock_case()
    case["budget"]["max_cost_usd"] = cost
    if valid:
        validate_case_manifest(case)
    else:
        with pytest.raises(CaseValidationError, match="max_cost_usd"):
            validate_case_manifest(case)


def test_source_prompt_model_and_score_hashes_are_enforced() -> None:
    case = mock_case()
    case["source"]["source_hash"] = "sha256:" + "0" * 64
    with pytest.raises(CaseValidationError, match="source.source_hash"):
        validate_case_manifest(case)

    case = mock_case()
    case["prompt"]["template_hash"] = "sha256:" + "0" * 64
    with pytest.raises(CaseValidationError, match="prompt.template_hash"):
        validate_case_manifest(case)

    case = mock_case()
    case["model"]["model"] = "other-model"
    with pytest.raises(CaseValidationError, match="model.model_hash"):
        validate_case_manifest(case)

    case = mock_case()
    case["ontology"]["ontology_hash"] = "sha256:" + "0" * 64
    with pytest.raises(CaseValidationError, match="ontology.ontology_hash"):
        validate_case_manifest(case)

    case = mock_case()
    case["workflow"]["workflow_hash"] = "sha256:" + "0" * 64
    with pytest.raises(CaseValidationError, match="workflow.workflow_hash"):
        validate_case_manifest(case)

    case = mock_case()
    case["score_definition"]["score_definition_hash"] = "sha256:" + "0" * 64
    with pytest.raises(CaseValidationError, match="score_definition"):
        validate_case_manifest(case)


def train_case():
    train = mock_case()
    train["case_id"] = "train-case"
    train["split"]["name"] = "train"
    train["as_of"] = "2026-03-31T23:59:59Z"
    train["source"]["published_at"] = train["as_of"]
    return train


def test_series_rejects_issuer_overlap_across_declared_splits() -> None:
    train = train_case()
    evaluation = mock_case()
    with pytest.raises(CaseValidationError, match="issuer overlap"):
        validate_case_series([train, evaluation])


def test_series_rejects_source_reused_under_another_issuer() -> None:
    train = train_case()
    train["issuer"]["issuer_id"] = "other-issuer"
    with pytest.raises(CaseValidationError, match="source overlap"):
        validate_case_series([train, mock_case()])


@pytest.mark.parametrize(
    ("name", "published_at"),
    [
        ("calibration", "2026-04-01T00:30:00+01:00"),
        ("evaluation", "2026-07-01T00:30:00+01:00"),
    ],
)
def test_series_rejects_publication_in_an_earlier_utc_split(name: str, published_at: str) -> None:
    case = mock_case()
    case["issuer"]["issuer_id"] = "other-issuer"
    case["source"]["text"] = "Distinct filing"
    case["source"]["source_hash"] = sha256_hex("Distinct filing")
    case["source"]["published_at"] = published_at
    case["split"]["name"] = name
    if name == "calibration":
        case["as_of"] = "2026-06-30T23:59:59Z"
    with pytest.raises(CaseValidationError, match="source.published_at"):
        validate_case_series([train_case(), case])


def test_committed_case_matches_generated_case_and_publication_window() -> None:
    committed = json.loads(Path("evals/datasets/extraction-confidence/mock-case.json").read_text())
    assert validate_case_manifest(committed) == mock_case()
    assert committed["source"]["published_at"] == "2026-07-01T00:00:00Z"


def test_series_requires_one_time_partition() -> None:
    other = mock_case()
    other["case_id"] = "other"
    other["split"]["train_end_date"] = "2026-03-01"
    with pytest.raises(CaseValidationError, match="partition"):
        validate_case_series([mock_case(), other])


@pytest.mark.parametrize("name", ["train", "calibration", "evaluation"])
def test_as_of_must_fall_in_declared_utc_split(name: str) -> None:
    case = mock_case()
    case["split"]["name"] = name
    if name == "evaluation":
        case["as_of"] = "2026-07-01T00:00:00+01:00"
    with pytest.raises(CaseValidationError, match="as_of"):
        validate_case_manifest(case)


@pytest.mark.parametrize("value", ["not-date", "2026-07-01", "2026-07-01T10:00:00"])
def test_manifest_requires_an_explicit_time_zone(value: str) -> None:
    case = mock_case()
    case["as_of"] = value
    with pytest.raises(CaseValidationError, match="as_of"):
        validate_case_manifest(case)


def test_future_source_and_malformed_calibration_are_rejected_before_execution() -> None:
    case = mock_case()
    case["source"]["published_at"] = "2026-07-01T00:00:01Z"
    with pytest.raises(CaseValidationError, match="published_at"):
        validate_case_manifest(case)
    case = mock_case()
    case["calibration"]["pinset"] = {}
    with pytest.raises(CaseValidationError, match="pinset"):
        validate_case_manifest(case)


def test_time_overlap_is_rejected() -> None:
    case = mock_case()
    case["split"]["calibration_start_date"] = "2026-03-31"
    with pytest.raises(CaseValidationError, match="overlap"):
        validate_case_manifest(case)


def test_cli_never_uses_the_app_database(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from harness import extraction_confidence_eval as harness

    case = tmp_path / "input.json"
    case.write_text("{}")
    monkeypatch.setattr(
        sys, "argv", ["eval", "run", "--case", str(case), "--out", str(tmp_path / "out")]
    )
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    monkeypatch.setenv("FEL_DATABASE_URL", "postgresql://unused.invalid/app")
    monkeypatch.setattr(harness, "run_case", lambda *_: pytest.fail("used application database"))
    with pytest.raises(SystemExit) as error:
        harness.main()
    assert error.value.code == 2


@pytest.mark.parametrize("configured", [False, True])
def test_live_lane_refused_before_seeding_even_when_configured(
    monkeypatch: pytest.MonkeyPatch, configured: bool
) -> None:
    from harness import extraction_confidence_eval as harness

    case = mock_case()
    case["model"]["provider"] = "openai"
    case["model"]["model"] = "gpt-4.1-2025-04-14"
    # Repin the identity after changing the model; prices remain explicit.
    from harness.extraction_confidence_eval import model_identity_hash

    case["model"]["model_hash"] = model_identity_hash(case["model"])
    validate_case_manifest(case)
    if configured:
        monkeypatch.setenv("FEL_EVAL_OPENAI_API_KEY", "mock-only")
    else:
        monkeypatch.delenv("FEL_EVAL_OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(harness, "_seed_case_source", lambda *_: pytest.fail("seeded live case"))
    with pytest.raises(CaseValidationError, match="mock"):
        run_case("postgresql://unused.invalid/fel", case)


@pytest.fixture()
def confidence_database(monkeypatch: pytest.MonkeyPatch) -> str:
    base = os.environ.get("TEST_DATABASE_URL")
    if not base:
        if os.environ.get("FEL_REQUIRE_DB") == "1":
            pytest.fail("FEL_REQUIRE_DB=1 requires TEST_DATABASE_URL for confidence eval")
        pytest.skip("TEST_DATABASE_URL not configured")
    name = "fel_confidence_eval_" + uuid4().hex
    parsed = urlsplit(base)
    url = urlunsplit(parsed._replace(path="/" + name))
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        assert migrate(["--database-url", url]) == 0
        monkeypatch.delenv("PGHOSTADDR", raising=False)
        monkeypatch.delenv("PGSERVICE", raising=False)
        yield url
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.mark.parametrize("output_budget", [20000, 1024])
def test_mock_case_runs_end_to_end_in_disposable_database(
    confidence_database: str, output_budget: int
) -> None:
    case = copy.deepcopy(mock_case())
    case["budget"]["max_output_tokens"] = output_budget
    result = run_case(confidence_database, case)
    assert result["usage"]["calls_used"] == 3
    assert result["usage"]["output_tokens_used"] == 384
    assert result["case_id"] == case["case_id"]
    assert result["budget"] == case["budget"]
    assert result["source_hash"] == case["source"]["source_hash"]
    assert result["prompt_hash"] == case["prompt"]["template_hash"]
    assert result["model_hash"] == case["model"]["model_hash"]
    assert result["score_definition_hash"] == case["score_definition"]["score_definition_hash"]
    assert len(result["proposals"]) == 1
    proposal = result["proposals"][0]
    assert proposal["kind"] == "kpi"
    assert proposal["state"] == "needs_review"
    assert proposal["record_confidence"] == "0.800"
    assert set(proposal["field_confidences"]) == {
        "identity_scope",
        "content_value",
        "period",
        "evidence_support",
    }
    assert proposal["validation_summary"]["confidence"]["artifact"]["version"] == "mock-eval-v2"
    assert proposal["validation_summary"]["blockers"] == []
    with psycopg.connect(confidence_database) as conn:
        job = conn.execute(
            "SELECT status,attempts,queue FROM jobs WHERE id=%s", (result["job_id"],)
        ).fetchone()
    assert job == ("succeeded", 1, "confidence-eval-" + result["run_id"])
