"""Guard ADR-0037's separation between offline work, live acceptance and release."""

from graphlib import TopologicalSorter
from pathlib import Path

import yaml

HANDOFF = Path(__file__).resolve().parents[3] / "docs/handoff"
LEDGER = yaml.safe_load((HANDOFF / "workstreams.yaml").read_text())
PACKAGES = {p["id"]: LEDGER["defaults"] | p for p in LEDGER["packages"]}


def prerequisites(target: str) -> set[str]:
    dependencies: dict[str, set[str]] = {}
    graph = {key: p.get("depends_on", []) for key, p in PACKAGES.items()}
    for name in TopologicalSorter(graph).static_order():
        direct = graph[name]
        dependencies[name] = set(direct).union(*(dependencies[parent] for parent in direct))
    return dependencies[target]


def test_offline_work_can_start_without_provider_or_load_acceptance() -> None:
    offline = PACKAGES["M3-CONFIDENCE-OFFLINE"]
    assert offline["credentials"] == "mock-only"
    assert offline["status"] in {"ready", "active", "review", "merged"}
    assert offline["branch"] == "agent/m3-confidence-gate"
    assert "M3-REVIEW" in prerequisites(offline["id"])
    assert PACKAGES["M3-REVIEW"]["status"] == "merged"
    assert all(PACKAGES[p]["status"] == "merged" for p in offline["depends_on"])
    assert "apps/api/app/extraction/runs.py" in PACKAGES["M3-CONFIDENCE-PINS"]["allowed_paths"]


def test_fact_import_waits_for_live_acceptance_but_not_full_cutover() -> None:
    gate = "M3-CONFIDENCE-GATE"
    assert PACKAGES[gate]["credentials"] == "hosted-required"
    assert "FEL_EVAL_OPENAI_API_KEY" in (HANDOFF / "CREDENTIALS.md").read_text()
    assert {"M3-CONFIDENCE-OFFLINE", "M3-CONFIDENCE-PINS", "M3-CONFIDENCE-CONTRACT"} <= (
        prerequisites(gate)
    )
    assert not {"RELEASE-LIVE-CUTOVER", "M3-REVIEW-LOAD-ACCEPTANCE"} & prerequisites(gate)
    assert gate in prerequisites("M4-FACT-SCENARIOS")


def test_release_still_requires_live_cutover_load_and_user_flow() -> None:
    assert {
        "RELEASE-LIVE-CUTOVER",
        "M3-REVIEW-LOAD-ACCEPTANCE",
        "M4-MODEL-UI",
        "M5-BACKTEST",
    } <= prerequisites("M5-AUDIT-RELEASE")
