"""Offline/mock-first extraction-confidence evaluation harness.

The harness validates an issuer/time-disjoint case manifest, seeds canonical
source rows in a disposable migrated PostgreSQL database, executes the durable
worker path, and emits deterministic scoring facts. Mock transport is the only
transport exercised in tests. The OpenAI lane is intentionally explicit: it
reads only ``FEL_EVAL_OPENAI_API_KEY`` when a case selects ``openai``.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
from jsonschema import Draft202012Validator, FormatChecker  # type: ignore[import-untyped]
from psycopg.rows import dict_row

from fel_providers.interfaces import StructuredLLMProvider
from fel_providers.mocks import MockSecClient
from fel_providers.openai_structured import OpenAIStructuredProvider
from fel_workers.consumer import run_worker
from fel_workers.extraction.confidence.artifacts import (
    ConfidenceArtifactError,
    parse_confidence_pinset,
)
from fel_workers.extraction.confidence.features import CHECK_CATALOG, SCORE_DEFINITION_VERSION
from fel_workers.extraction.hashing import hash_json, sha256_hex
from fel_workers.extraction.isotonic import fit
from fel_workers.extraction.roles.base import load_role_specs
from fel_workers.extraction.types import STAGE_ORDER, WORKFLOW_VERSION
from fel_workers.queue import enqueue
from fel_workers.storage import LocalDirStorageProvider, apply_worker_db_role
from harness.extraction_cross_stack import ScopedMock

SCHEMA_VERSION = "extraction-confidence-eval-case/v1"
SCHEMA_PATH = (
    Path(__file__).resolve().parents[1]
    / "datasets"
    / "extraction-confidence"
    / "case-manifest.schema.json"
)
EVAL_CREDENTIAL_NAME = "FEL_EVAL_OPENAI_API_KEY"
MOCK_SOURCE_TEXT = "ARR was $100 million as of June 30, 2026."


class CaseValidationError(ValueError):
    """A case or case series cannot be used for a reproducible evaluation."""


def schema() -> dict[str, Any]:
    return dict(json.loads(SCHEMA_PATH.read_text()))


def prompt_bundle_hash() -> str:
    """Hash the exact versioned prompt/schema bundle the worker sends."""
    specs = load_role_specs()
    return hash_json(
        {
            role.value: {
                "schema_name": spec.schema_name,
                "schema_version": spec.schema_version,
                "json_schema": spec.json_schema,
                "instructions": spec.instructions,
            }
            for role, spec in sorted(specs.items(), key=lambda item: item[0].value)
        }
    )


def score_definition_hash() -> str:
    return hash_json({"version": SCORE_DEFINITION_VERSION, "checks": list(CHECK_CATALOG)})


def ontology_hash() -> str:
    path = (
        Path(__file__).resolve().parents[2]
        / "packages"
        / "ontology"
        / "fel_ontology"
        / "data"
        / "saas-metrics.v1.json"
    )
    return hash_json(json.loads(path.read_text()))


def workflow_hash() -> str:
    return hash_json({"version": WORKFLOW_VERSION, "stage_order": list(STAGE_ORDER)})


def model_identity_hash(model: dict[str, Any]) -> str:
    return hash_json(
        {
            "provider": model["provider"],
            "model": model["model"],
            "input_price_per_million": model["input_price_per_million"],
            "cached_input_price_per_million": model["cached_input_price_per_million"],
            "output_price_per_million": model["output_price_per_million"],
        }
    )


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise CaseValidationError(message)


def _utc_timestamp(value: str, field: str) -> datetime:
    # jsonschema's optional date-time checker is not in the locked runtime.
    try:
        timestamp = datetime.fromisoformat(value.upper())
        if timestamp.utcoffset() is not None and value[10:11].upper() == "T":
            return timestamp.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    raise CaseValidationError(f"{field} must be a timestamp with an explicit time zone")


def validate_case_manifest(case: dict[str, Any]) -> dict[str, Any]:
    validator = Draft202012Validator(schema(), format_checker=FormatChecker())
    errors = sorted(validator.iter_errors(case), key=lambda error: list(error.path))
    if errors:
        first = errors[0]
        path = ".".join(str(part) for part in first.path) or "case"
        raise CaseValidationError(f"{path}: {first.message}")

    source_hash = sha256_hex(case["source"]["text"])
    _require(
        case["source"]["source_hash"] == source_hash,
        "source.source_hash does not match source.text",
    )
    _require(
        case["prompt"]["template_hash"] == prompt_bundle_hash(),
        "prompt.template_hash does not match the worker prompt bundle",
    )
    _require(
        case["model"]["model_hash"] == model_identity_hash(case["model"]),
        "model.model_hash does not match the pinned model identity and prices",
    )
    _require(
        case["ontology"]["ontology_hash"] == ontology_hash(),
        "ontology.ontology_hash does not match saas-metrics/v1",
    )
    _require(
        case["workflow"]["workflow_hash"] == workflow_hash(),
        "workflow.workflow_hash does not match extraction-workflow/v3",
    )
    _require(
        case["score_definition"]["score_definition_hash"] == score_definition_hash(),
        "score_definition.score_definition_hash does not match validation-features-v1",
    )
    cost = Decimal(case["budget"]["max_cost_usd"])
    _require(Decimal("0") < cost <= Decimal("2"), "budget.max_cost_usd is outside 0..2")
    as_of = _utc_timestamp(case["as_of"], "as_of")
    published = _utc_timestamp(case["source"]["published_at"], "source.published_at")
    _require(published <= as_of, "source.published_at is after as_of")
    _validate_split_order(case["split"], as_of.date())
    try:
        parse_confidence_pinset(case["calibration"]["pinset"])
    except ConfidenceArtifactError as exc:
        raise CaseValidationError(f"invalid calibration pinset: {exc.code}") from exc
    return case


def _validate_split_order(split: dict[str, Any], cutoff: date) -> None:
    train_end = date.fromisoformat(split["train_end_date"])
    calibration_start = date.fromisoformat(split["calibration_start_date"])
    calibration_end = date.fromisoformat(split["calibration_end_date"])
    evaluation_start = date.fromisoformat(split["evaluation_start_date"])
    _require(train_end < calibration_start, "split train/calibration periods overlap")
    _require(calibration_start <= calibration_end, "split calibration period is inverted")
    _require(calibration_end < evaluation_start, "split calibration/evaluation periods overlap")
    in_split = {
        "train": cutoff <= train_end,
        "calibration": calibration_start <= cutoff <= calibration_end,
        "evaluation": evaluation_start <= cutoff,
    }
    _require(in_split[split["name"]], "as_of is outside the declared time split")


def validate_case_series(cases: list[dict[str, Any]]) -> None:
    """Validate dataset-level issuer and time disjointness declarations."""
    validated = [validate_case_manifest(case) for case in cases]
    _require(len({case["case_id"] for case in validated}) == len(validated), "duplicate case_id")
    issuers_by_split: dict[str, set[str]] = {
        "train": set(),
        "calibration": set(),
        "evaluation": set(),
    }
    sources_by_split: dict[str, set[str]] = {name: set() for name in issuers_by_split}
    for case in validated:
        split = case["split"]
        _require(
            split == {**validated[0]["split"], "name": split["name"]},
            "inconsistent time partition across cases",
        )
        issuers_by_split[split["name"]].add(case["issuer"]["issuer_id"])
        sources_by_split[split["name"]].add(case["source"]["source_hash"])
    for left, right in (
        ("train", "calibration"),
        ("train", "evaluation"),
        ("calibration", "evaluation"),
    ):
        overlap = issuers_by_split[left] & issuers_by_split[right]
        _require(not overlap, f"issuer overlap between {left} and {right}: {sorted(overlap)}")
        _require(
            sources_by_split[left].isdisjoint(sources_by_split[right]),
            f"source overlap between {left} and {right}",
        )


def _synthetic_fitted_isotonic() -> dict[str, object]:
    samples = [("0.25", 0)] * 40 + [("0.25", 1)] * 10
    samples += [("0.75", 0)] * 10 + [("0.75", 1)] * 40
    artifact = fit(samples)
    if artifact["status"] != "fitted":
        raise RuntimeError("synthetic evaluation calibrator is not fitted")
    return artifact


def mock_pinset() -> dict[str, Any]:
    """Deterministic in-memory calibrator pinset for the offline mock lane."""
    from fel_workers.extraction.confidence.artifacts import artifact_content_hash
    from fel_workers.extraction.confidence.features import LOGICAL_FIELDS

    fitted = _synthetic_fitted_isotonic()
    artifacts = {}
    for family in ("kpi", "guidance", "revenue_driver"):
        artifact: dict[str, Any] = {
            "output_family": family,
            "version": "mock-eval-v1",
            "dataset_id": "00000000-0000-4000-8000-0000000000e1",
            "dataset_hash": sha256_hex(f"mock-calibration-dataset|{family}"),
            "algorithm": "isotonic-v1",
            "breakpoints": {field: fitted for field in LOGICAL_FIELDS},
            "sample_count": 100,
            "metrics": {"evaluation": {"status": "offline-mock"}},
        }
        artifact["artifact_hash"] = artifact_content_hash(artifact)
        artifacts[family] = artifact
    return {"schema_version": "confidence-calibration-pinset/v1", "artifacts": artifacts}


def mock_case() -> dict[str, Any]:
    model = {
        "provider": "mock",
        "model": "mock-structured-v1",
        "input_price_per_million": "0",
        "cached_input_price_per_million": "0",
        "output_price_per_million": "0",
    }
    model["model_hash"] = model_identity_hash(model)
    return {
        "schema_version": SCHEMA_VERSION,
        "case_id": "mock-arr-kpi-001",
        "issuer": {"issuer_id": "mock-issuer-001", "issuer_label": "Example SaaS"},
        "split": {
            "name": "evaluation",
            "issuer_disjoint": True,
            "time_disjoint": True,
            "train_end_date": "2026-03-31",
            "calibration_start_date": "2026-04-01",
            "calibration_end_date": "2026-06-30",
            "evaluation_start_date": "2026-07-01",
        },
        "modes": ["kpi"],
        "as_of": "2026-07-01T00:00:00Z",
        "source": {
            "text": MOCK_SOURCE_TEXT,
            "published_at": "2026-06-30T00:00:00Z",
            "form": "10-Q",
            "source_hash": sha256_hex(MOCK_SOURCE_TEXT),
        },
        "prompt": {"template_hash": prompt_bundle_hash()},
        "model": model,
        "ontology": {"version": "saas-metrics/v1", "ontology_hash": ontology_hash()},
        "workflow": {"version": WORKFLOW_VERSION, "workflow_hash": workflow_hash()},
        "score_definition": {
            "version": SCORE_DEFINITION_VERSION,
            "score_definition_hash": score_definition_hash(),
        },
        "budget": {
            "max_calls": 10,
            "max_input_tokens": 100000,
            "max_output_tokens": 20000,
            "max_cost_usd": "2.0",
            "max_wall_seconds": 600,
        },
        "calibration": {"pinset": mock_pinset()},
    }


def _seed_case_source(database_url: str, case: dict[str, Any]) -> dict[str, str]:
    ids = {
        key: str(uuid4())
        for key in (
            "org",
            "user",
            "workspace",
            "entity",
            "policy",
            "document",
            "version",
            "section",
            "span",
            "corpus",
        )
    }
    source = case["source"]
    key = "canonical/" + ids["version"]
    with psycopg.connect(database_url) as conn:
        conn.execute(
            "INSERT INTO organizations(id,name) VALUES (%s,'Confidence eval')", (ids["org"],)
        )
        conn.execute(
            "INSERT INTO memberships(org_id,user_id,role) VALUES (%s,%s,'owner')",
            (ids["org"], ids["user"]),
        )
        conn.execute(
            "INSERT INTO workspaces(id,org_id,name,entity_id,base_currency,fiscal_calendar,as_of) "
            "VALUES (%s,%s,'Confidence eval',%s,'USD','FY',%s)",
            (ids["workspace"], ids["org"], ids["entity"], case["as_of"]),
        )
        conn.execute(
            "INSERT INTO extraction_policies(id,org_id,version,created_by) VALUES (%s,%s,1,%s)",
            (ids["policy"], ids["org"], ids["user"]),
        )
        conn.execute(
            "INSERT INTO documents(id,entity_id,accession,form,source_url,content_hash,storage_key,"
            "published_at,filed_at) VALUES (%s,%s,%s,%s,'https://example.invalid/confidence-eval',"
            "%s,%s,%s,%s)",
            (
                ids["document"],
                ids["entity"],
                ids["document"],
                source["form"],
                source["source_hash"],
                key,
                source["published_at"],
                source["published_at"],
            ),
        )
        conn.execute(
            "INSERT INTO document_versions(id,document_id,parser_version,normalizer_version,"
            "status,canonical_text_key) VALUES (%s,%s,'parser/v1','normalizer/v1','parsed',%s)",
            (ids["version"], ids["document"], key),
        )
        conn.execute(
            "INSERT INTO sections(id,document_version_id,heading,heading_path,ord,start_char,"
            "end_char) VALUES (%s,%s,'Results',ARRAY['Results'],0,0,%s)",
            (ids["section"], ids["version"], len(source["text"])),
        )
        conn.execute(
            "INSERT INTO source_spans(id,document_version_id,section_id,start_char,end_char,"
            "text_hash) VALUES (%s,%s,%s,0,%s,%s)",
            (
                ids["span"],
                ids["version"],
                ids["section"],
                len(source["text"]),
                source["source_hash"],
            ),
        )
        conn.execute(
            "INSERT INTO corpus_versions(id,label,status) "
            "VALUES (%s,'Confidence eval','superseded')",
            (ids["corpus"],),
        )
        conn.execute(
            "INSERT INTO corpus_version_documents(corpus_version_id,document_version_id) "
            "VALUES (%s,%s)",
            (ids["corpus"], ids["version"]),
        )
    return ids


def _create_run(
    conn: psycopg.Connection[Any], ids: dict[str, str], case: dict[str, Any]
) -> dict[str, Any]:
    run_id = str(uuid4())
    input_manifest = {
        "source_span_ids": [ids["span"]],
        "confidence_calibration": case["calibration"]["pinset"],
    }
    input_hash = hash_json(input_manifest)
    budget = case["budget"]
    conn.execute(
        """
        INSERT INTO extraction_runs (
            id, org_id, workspace_id, entity_id, modes, as_of, corpus_version_id,
            ontology_version, workflow_version, provider, model, policy_id,
            input_manifest, input_hash, idempotency_key, created_by, status,
            max_calls, max_input_tokens, max_output_tokens, max_cost_usd,
            max_wall_seconds
        ) VALUES (
            %(id)s,%(org)s,%(workspace)s,%(entity)s,%(modes)s,%(as_of)s,%(corpus)s,
            'saas-metrics/v1',%(workflow)s,%(provider)s,%(model)s,%(policy)s,
            %(input_manifest)s,%(input_hash)s,%(idempotency)s,%(user)s,'queued',
            %(max_calls)s,%(max_input_tokens)s,%(max_output_tokens)s,%(max_cost_usd)s,
            %(max_wall_seconds)s
        )
        """,
        {
            "id": run_id,
            "org": ids["org"],
            "workspace": ids["workspace"],
            "entity": ids["entity"],
            "modes": case["modes"],
            "as_of": case["as_of"],
            "corpus": ids["corpus"],
            "workflow": WORKFLOW_VERSION,
            "provider": case["model"]["provider"],
            "model": case["model"]["model"],
            "policy": ids["policy"],
            "input_manifest": json.dumps(input_manifest, sort_keys=True, separators=(",", ":")),
            "input_hash": input_hash,
            "idempotency": "confidence-eval|" + run_id,
            "user": ids["user"],
            "max_calls": budget["max_calls"],
            "max_input_tokens": budget["max_input_tokens"],
            "max_output_tokens": budget["max_output_tokens"],
            "max_cost_usd": budget["max_cost_usd"],
            "max_wall_seconds": budget["max_wall_seconds"],
        },
    )
    return {
        "run_id": run_id,
        "input_manifest": input_manifest,
        "input_hash": input_hash,
        "payload": {
            "run_id": run_id,
            "org_id": ids["org"],
            "workspace_id": ids["workspace"],
            "entity_id": ids["entity"],
        },
    }


def _jsonschema_validate(schema_value: dict[str, Any], parsed: Any) -> None:
    Draft202012Validator(schema_value, format_checker=FormatChecker()).validate(parsed)
    return None


def _provider_for(case: dict[str, Any], ids: dict[str, str]) -> StructuredLLMProvider:
    model = case["model"]
    if model["provider"] == "mock":
        return ScopedMock(
            {"span": ids["span"], "version": ids["version"], "entity": ids["entity"]},
            {ids["span"]: case["source"]["source_hash"]},
        )
    if model["provider"] == "openai":
        api_key = os.environ.get(EVAL_CREDENTIAL_NAME)
        if not api_key:
            raise RuntimeError(f"{EVAL_CREDENTIAL_NAME} is required for the live evaluation lane")
        return OpenAIStructuredProvider(
            api_key=api_key,
            model=model["model"],
            input_price_per_million=Decimal(model["input_price_per_million"]),
            cached_input_price_per_million=Decimal(model["cached_input_price_per_million"]),
            output_price_per_million=Decimal(model["output_price_per_million"]),
            validate_output=_jsonschema_validate,
        )
    raise CaseValidationError(f"unsupported provider {model['provider']!r}")


def run_case(database_url: str, case: dict[str, Any]) -> dict[str, Any]:
    """Seed one case, execute the durable worker, and return reproducible facts."""
    validate_case_manifest(case)
    if case["model"]["provider"] == "openai" and not os.environ.get(EVAL_CREDENTIAL_NAME):
        raise RuntimeError(f"{EVAL_CREDENTIAL_NAME} is required for the live evaluation lane")
    ids = _seed_case_source(database_url, case)
    with psycopg.connect(database_url) as conn:
        conn.execute("SELECT set_config('app.org_id', %s, false)", (ids["org"],))
        run = _create_run(conn, ids, case)
        payload = {
            **run["payload"],
            "issuer_label": case["issuer"]["issuer_label"],
            "evidence": [
                {
                    "source_span_id": ids["span"],
                    "document_version_id": ids["version"],
                    "text": case["source"]["text"],
                    "text_hash": case["source"]["source_hash"],
                    "published_at": case["source"]["published_at"],
                }
            ],
        }
        queue_name = "confidence-eval-" + run["run_id"]
        job_id = enqueue(
            conn,
            kind="extraction_run",
            queue=queue_name,
            payload=payload,
            idempotency_key="confidence-eval|" + run["run_id"],
            org_id=ids["org"],
        )

    provider = _provider_for(case, ids)
    with tempfile.TemporaryDirectory(prefix="fel-confidence-eval-") as storage_dir:
        with psycopg.connect(database_url, autocommit=True) as conn:
            apply_worker_db_role(conn)
            completed = run_worker(
                conn,
                LocalDirStorageProvider(Path(storage_dir)),
                MockSecClient(),
                queue_name=queue_name,
                reap_interval_iterations=0,
                max_iterations=1,
                structured_llm=provider,
            )
    if completed != 1:
        raise RuntimeError("evaluation extraction job was not claimed and completed exactly once")

    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        run_row = conn.execute(
            "SELECT status,input_manifest,input_hash,calls_used,input_tokens_used,"
            "output_tokens_used,cost_usd::text FROM extraction_runs "
            "WHERE id=%s AND org_id=%s",
            (run["run_id"], ids["org"]),
        ).fetchone()
        job_row = conn.execute(
            "SELECT status,attempts FROM jobs WHERE id=%s AND org_id=%s",
            (job_id, ids["org"]),
        ).fetchone()
        proposals = conn.execute(
            "SELECT id::text,kind,state,record_confidence::text,field_confidences,"
            "review_priority,validation_summary FROM extraction_proposals "
            "WHERE run_id=%s AND org_id=%s ORDER BY id",
            (run["run_id"], ids["org"]),
        ).fetchall()
    if run_row is None or run_row["status"] != "waiting_review":
        raise RuntimeError("durable evaluation run did not reach waiting_review")
    if not proposals:
        raise RuntimeError("durable evaluation run persisted no proposals")
    if any(proposal["state"] != "needs_review" for proposal in proposals):
        raise RuntimeError("evaluation proposal escaped needs_review")
    if job_row != {"status": "succeeded", "attempts": 1}:
        raise RuntimeError("evaluation extraction job did not complete in exactly one claim")

    return {
        "schema_version": "extraction-confidence-eval-result/v1",
        "case_id": case["case_id"],
        "run_id": run["run_id"],
        "job_id": job_id,
        "source_hash": case["source"]["source_hash"],
        "prompt_hash": case["prompt"]["template_hash"],
        "model_hash": case["model"]["model_hash"],
        "ontology_hash": case["ontology"]["ontology_hash"],
        "workflow_hash": case["workflow"]["workflow_hash"],
        "score_definition_hash": case["score_definition"]["score_definition_hash"],
        "budget": case["budget"],
        "usage": {
            "calls_used": run_row["calls_used"],
            "input_tokens_used": run_row["input_tokens_used"],
            "output_tokens_used": run_row["output_tokens_used"],
            "cost_usd": run_row["cost_usd"],
        },
        "proposals": proposals,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("write-mock-case", "run"))
    parser.add_argument("--case", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.command == "write-mock-case":
        if args.out is None:
            parser.error("write-mock-case requires --out")
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(mock_case(), indent=2, sort_keys=True) + "\n")
        return
    if args.case is None or args.out is None:
        parser.error("run requires --case and --out")
    database_url = os.environ.get("TEST_DATABASE_URL")
    if not database_url:
        parser.error("TEST_DATABASE_URL is required for a disposable evaluation database")
    result = run_case(database_url, json.loads(args.case.read_text()))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2, sort_keys=True, default=str) + "\n")


if __name__ == "__main__":
    main()
