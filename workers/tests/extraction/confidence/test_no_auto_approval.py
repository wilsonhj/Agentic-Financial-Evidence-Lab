"""No-auto-approval proofs across confidence, replay, policy-shaped input and review commands."""

from __future__ import annotations

import copy
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from workers.tests.extraction.conftest import sample_payload
from workers.tests.extraction.test_confidence_and_priority import (  # type: ignore
    _PINNED,
    _RUN_ID,
    _kpi,
)

from app.extraction import models
from fel_ontology import load_saas_metrics
from fel_providers.mocks import MockStructuredLLMProvider
from fel_workers.extraction.checkpoint import MemoryCheckpointStore
from fel_workers.extraction.events import MemoryEventStore
from fel_workers.extraction.handler import (
    _evidence_from_payload,
    handle_extraction_run,
    request_from_payload,
)
from fel_workers.extraction.persist_memory import MemoryPersistStore
from fel_workers.extraction.persist_types import _ensure_needs_review
from fel_workers.extraction.types import WorkflowState
from fel_workers.extraction.validate import validate_proposals
from fel_workers.extraction.workflow import WorkflowDeps, run_extraction_workflow

from .confidence_fixtures import pinset

_BOUNDARY_CONFIDENCES = ("0.849", "0.850", "0.799", "0.800")


class _ProcessDeath(BaseException):
    pass


class _CrashAfterValidate:
    def __init__(self, inner: MemoryCheckpointStore) -> None:
        self.inner = inner
        self.armed = True

    def commit_succeeded(self, **kwargs: Any) -> Any:
        record = self.inner.commit_succeeded(**kwargs)
        if self.armed and record.step_name == "validate":
            raise _ProcessDeath("simulated death after validate checkpoint")
        return record

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


class _Events:
    def append(self, **_kwargs: Any) -> None:
        return None


def _scored_draft() -> Any:
    result = validate_proposals(
        run_id=_RUN_ID,
        payloads=[_kpi()],
        evidence_by_span=_PINNED,
        confidence_pinset=pinset("kpi"),
    )
    return result.proposals[0]


@pytest.mark.parametrize("confidence", _BOUNDARY_CONFIDENCES)
def test_worker_persistence_keeps_boundary_confidences_in_needs_review(confidence: str) -> None:
    draft = _scored_draft()
    draft.record_confidence = Decimal(confidence)
    store = MemoryPersistStore()
    persisted, _groups = store.persist_outputs_atomic(
        run_id=_RUN_ID,
        org_id="11111111-1111-4111-8111-111111111111",
        workspace_id="11111111-1111-4111-8111-111111111111",
        proposals=[draft],
        conflicts=[],
        events=_Events(),
    )
    assert persisted[0].record_confidence == Decimal(confidence)
    assert persisted[0].state == "needs_review"


@pytest.mark.parametrize("confidence", _BOUNDARY_CONFIDENCES)
def test_worker_persistence_rejects_an_approved_escape_even_at_boundaries(confidence: str) -> None:
    escaped = SimpleNamespace(state="approved", record_confidence=Decimal(confidence))
    with pytest.raises(ValueError, match="no auto-approve"):
        _ensure_needs_review(escaped)


@pytest.mark.parametrize("confidence", _BOUNDARY_CONFIDENCES)
def test_replaying_the_same_scoring_inputs_never_changes_state(confidence: str) -> None:
    first = _scored_draft()
    second = _scored_draft()
    first.record_confidence = second.record_confidence = Decimal(confidence)
    assert first.field_confidences == second.field_confidences
    assert first.validation_summary["confidence"] == second.validation_summary["confidence"]
    assert first.state == second.state == "needs_review"


def test_worker_replay_is_deterministic_for_confidence_and_stays_in_review() -> None:
    payload = sample_payload(modes=["kpi"])
    payload["input_manifest"]["confidence_calibration"] = pinset("kpi")
    first = handle_extraction_run(None, MockStructuredLLMProvider(), copy.deepcopy(payload))
    second = handle_extraction_run(None, MockStructuredLLMProvider(), copy.deepcopy(payload))
    assert len(first.validated) == len(second.validated) == 1
    for before, after in zip(first.validated, second.validated, strict=True):
        assert before.record_confidence == after.record_confidence
        assert before.field_confidences == after.field_confidences
        assert before.validation_summary["confidence"] == after.validation_summary["confidence"]
        assert before.state == after.state == "needs_review"
    assert first.status == second.status == "waiting_review"


def test_validate_checkpoint_distinguishes_absent_and_explicit_null_calibration() -> None:
    payload = sample_payload(modes=["kpi"])
    unscored = handle_extraction_run(None, MockStructuredLLMProvider(), copy.deepcopy(payload))
    payload["input_manifest"]["confidence_calibration"] = None
    invalid = handle_extraction_run(None, MockStructuredLLMProvider(), payload)
    assert unscored.validated[0].record_confidence is None
    assert invalid.validated[0].record_confidence == Decimal("0.000")
    assert unscored.stages["validate"].input_hash != invalid.stages["validate"].input_hash


def test_validate_checkpoint_binds_utc_instant_not_session_timezone() -> None:
    from fel_workers.extraction import workflow
    from fel_workers.extraction.hashing import stage_input_hash

    payload = sample_payload(modes=["kpi"])
    payload["input_manifest"]["confidence_calibration"] = pinset("kpi")
    request = request_from_payload(payload)

    def key(cutoff: str) -> str:
        state = WorkflowState(request=replace(request, as_of=datetime.fromisoformat(cutoff)))
        return stage_input_hash(
            run_id=request.run_id,
            workflow_version=request.workflow_version,
            step_name="validate",
            payload=workflow._stage_input_payload(state, "validate"),
        )

    utc = key("2026-07-01T00:00:00Z")
    assert key("2026-06-30T20:00:00-04:00") == utc
    assert key("2026-07-01T00:00:00") == utc
    assert key("2026-07-01T00:00:01Z") != utc


def test_validate_checkpoint_binds_effective_ontology_not_only_its_declared_version() -> None:
    payload = sample_payload(modes=["kpi"])
    payload["input_manifest"]["confidence_calibration"] = pinset("kpi")
    request = request_from_payload(payload)
    ontology = load_saas_metrics()
    hashes = []
    for current in (ontology, replace(ontology, metrics=()), copy.deepcopy(ontology)):
        state = run_extraction_workflow(
            WorkflowState(request=request, evidence=_evidence_from_payload(payload)),
            WorkflowDeps(structured_llm=MockStructuredLLMProvider(), ontology=current),
        )
        hashes.append(state.stages["validate"].input_hash)
    assert hashes[0] != hashes[1]
    assert hashes[0] == hashes[2]


@pytest.mark.parametrize("custom_ontology", [False, True])
def test_crash_resume_after_validate_rebuilds_identical_confidences(custom_ontology: bool) -> None:
    payload = sample_payload(modes=["kpi"])
    payload["input_manifest"]["confidence_calibration"] = pinset("kpi")
    request = request_from_payload(payload)
    evidence = _evidence_from_payload(payload)

    ontology = replace(load_saas_metrics(), metrics=()) if custom_ontology else None
    clean = run_extraction_workflow(
        WorkflowState(request=request, evidence=list(evidence)),
        WorkflowDeps(structured_llm=MockStructuredLLMProvider(), ontology=ontology),
    )

    checkpoints = MemoryCheckpointStore()
    crashing = _CrashAfterValidate(checkpoints)
    events = MemoryEventStore()
    persist = MemoryPersistStore()
    deps = WorkflowDeps(
        structured_llm=MockStructuredLLMProvider(),
        ontology=ontology,
        checkpoint=crashing,  # type: ignore[arg-type]
        events=events,
        persist=persist,
        evidence_loader=lambda _r: list(evidence),
    )
    with pytest.raises(_ProcessDeath):
        run_extraction_workflow(WorkflowState(request=request, evidence=list(evidence)), deps)

    crashing.armed = False
    resumed = run_extraction_workflow(
        WorkflowState(request=request, evidence=list(evidence)),
        WorkflowDeps(
            structured_llm=MockStructuredLLMProvider(),
            ontology=ontology,
            checkpoint=crashing,  # type: ignore[arg-type]
            events=events,
            persist=persist,
            evidence_loader=lambda _r: list(evidence),
        ),
    )
    assert len(clean.validated) == len(resumed.validated) == 1
    before, after = clean.validated[0], resumed.validated[0]
    assert before.record_confidence == Decimal("0.200" if custom_ontology else "0.800")
    assert before.record_confidence == after.record_confidence
    assert before.validation_summary["blockers"] == after.validation_summary["blockers"]
    assert before.field_confidences == after.field_confidences
    assert before.validation_summary["confidence"] == after.validation_summary["confidence"]
    assert after.state == "needs_review"


def test_policy_manipulation_fields_in_manifest_are_inert_for_approval() -> None:
    draft = _scored_draft()
    draft.record_confidence = Decimal("1.000")
    payload = sample_payload(modes=["kpi"])
    payload["input_manifest"].update(
        {
            "confidence_calibration": pinset("kpi"),
            "record_threshold": "0.000",
            "field_threshold": "0.000",
            "auto_approve": True,
            "approval_mode": "automatic",
        }
    )
    state = handle_extraction_run(None, MockStructuredLLMProvider(), payload)
    assert state.status == "waiting_review"
    assert all(proposal.state == "needs_review" for proposal in state.validated)
    assert draft.state == "needs_review"


@pytest.mark.parametrize("confidence", _BOUNDARY_CONFIDENCES)
def test_api_shaped_bulk_commands_have_no_confidence_or_auto_approve_lane(confidence: str) -> None:
    ident = "11111111-1111-4111-8111-111111111111"
    base = {
        "extraction_ids": [ident],
        "expected_versions": {ident: 1},
        "reason": "reviewed by a human",
    }
    with pytest.raises(ValidationError):
        models.REVIEW_ADAPTER.validate_python({**base, "action": "auto_approve"})
    with pytest.raises(ValidationError):
        models.REVIEW_ADAPTER.validate_python(
            {**base, "action": "accept", "record_confidence": confidence}
        )
    with pytest.raises(ValidationError):
        models.REVIEW_ADAPTER.validate_python(
            {**base, "action": "accept", "field_confidences": {"identity_scope": confidence}}
        )


def test_api_review_implementation_never_reads_confidence_for_approval() -> None:
    source = (Path(__file__).resolve().parents[4] / "apps/api/app/extraction/review.py").read_text()
    forbidden = ("record_confidence", "field_confidences", "confidence_threshold", "auto_approve")
    assert all(term not in source for term in forbidden)
    assert 'body["action"] != "reject"' in source
    assert "ctx.user_id" in source
