"""Regression checks for .github/workflows/db-migrate.yml (no credentials)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
WORKFLOW = REPO / ".github" / "workflows" / "db-migrate.yml"


def _workflow_text() -> str:
    assert WORKFLOW.is_file(), f"missing workflow file: {WORKFLOW}"
    return WORKFLOW.read_text(encoding="utf-8")


def _migrate_job_block(text: str) -> str:
    match = re.search(
        r"^  migrate:\n(.*?)(?=^  \w|\Z)",
        text,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert match, "migrate job not found in db-migrate workflow"
    return match.group(1)


def test_migrate_job_runs_only_on_main() -> None:
    """workflow_dispatch uses the selected ref; the job must refuse non-main before checkout."""
    job = _migrate_job_block(_workflow_text())
    assert re.search(
        r"^\s+if:\s+github\.ref\s*==\s*['\"]refs/heads/main['\"]\s*$",
        job,
        flags=re.MULTILINE,
    ), "migrate job must set if: github.ref == 'refs/heads/main'"


def test_check_and_dry_run_are_not_the_only_modes_gated_to_main() -> None:
    """Apply-only ref guards leave check/dry-run runnable from arbitrary refs."""
    text = _workflow_text()
    job = _migrate_job_block(text)
    assert re.search(
        r"^\s+if:\s+github\.ref\s*==\s*['\"]refs/heads/main['\"]\s*$",
        job,
        flags=re.MULTILINE,
    ), "job-level main ref guard required so check and dry-run cannot run off main"
    apply_only = re.search(
        r"^\s+- name:.*\n\s+if:\s+inputs\.mode\s*==\s*['\"]apply['\"]",
        job,
        flags=re.MULTILINE,
    )
    if apply_only:
        pytest.fail(
            "apply-only ref guard without a job-level main guard does not protect check/dry-run"
        )


def test_fel_database_url_not_on_job_or_setup_steps() -> None:
    """Database URL must not leak into checkout or setup-python via job-level env."""
    job = _migrate_job_block(_workflow_text())
    job_env = re.search(r"^\s+env:\n(.*?)(?=^\s+steps:)", job, flags=re.MULTILINE | re.DOTALL)
    if job_env and "FEL_DATABASE_URL" in job_env.group(1):
        pytest.fail("FEL_DATABASE_URL must not be set on the migrate job env block")
    steps = job.split("steps:", 1)[1]
    for step_name in ("checkout", "setup-python"):
        step = re.search(
            rf"- uses: actions/{step_name}@.*?(?=\n      - |\Z)",
            steps,
            flags=re.DOTALL,
        )
        assert step, f"missing {step_name} step"
        if "FEL_DATABASE_URL" in step.group(0):
            pytest.fail(f"FEL_DATABASE_URL must not appear on actions/{step_name} step")
    pip_install = re.search(
        r"- run: pip install.*?(?=\n      - name:|\Z)",
        steps,
        flags=re.DOTALL,
    )
    assert pip_install, "missing pip install step"
    if "FEL_DATABASE_URL" in pip_install.group(0):
        pytest.fail("FEL_DATABASE_URL must not appear on pip install step")


def test_actions_are_pinned_to_commit_shas() -> None:
    """Every GitHub Action in db-migrate must be pinned to a full 40-char commit SHA."""
    pattern = r"^\s*-?\s*uses:\s*(\S+)"
    uses_refs = [m.group(1) for m in re.finditer(pattern, _workflow_text(), flags=re.MULTILINE)]
    assert uses_refs, "expected at least one action uses: directive"
    for ref in uses_refs:
        is_pinned = re.fullmatch(r"[^@\s]+@[0-9a-f]{40}", ref) is not None
        assert is_pinned, f"action must be pinned to a 40-char commit SHA: {ref}"


def test_checkout_disables_persisted_credentials() -> None:
    """actions/checkout must set persist-credentials: false so tokens do not remain on disk."""
    steps = _migrate_job_block(_workflow_text()).split("steps:", 1)[1]
    checkout = re.search(
        r"- uses: actions/checkout@.*?(?=\n      - |\Z)",
        steps,
        flags=re.DOTALL,
    )
    assert checkout, "missing actions/checkout step"
    assert re.search(
        r"^\s+persist-credentials:\s*false\s*$",
        checkout.group(0),
        flags=re.MULTILINE,
    ), "actions/checkout must set persist-credentials: false"
