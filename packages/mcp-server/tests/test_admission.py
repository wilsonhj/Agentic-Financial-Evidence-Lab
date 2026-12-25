"""Process and peer budgets stay in force until synchronous work has really ended."""

from __future__ import annotations

import threading
from time import monotonic

import pytest

from fel_mcp import admission
from fel_mcp.admission import Admission
from fel_retrieval.evidence.interfaces import EvidenceReadError

pytestmark = pytest.mark.anyio


async def test_tokens_refill_and_rejected_peer_does_not_spend_global_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 0.0
    monkeypatch.setattr(admission, "monotonic", lambda: now)
    gate = Admission(rpm=2, per_ip_rpm=1)
    assert await gate.run("a", lambda end: end) == 10
    with pytest.raises(EvidenceReadError) as error:
        await gate.run("a", lambda _: pytest.fail("peer bucket empty"))
    assert error.value.code == "rate_limited"
    assert error.value.retry_after_seconds == 60
    await gate.run("b", lambda _: None)
    with pytest.raises(EvidenceReadError) as error:
        await gate.run("c", lambda _: pytest.fail("global bucket empty"))
    assert error.value.retry_after_seconds == 30
    now = 30.0
    await gate.run("c", lambda _: None)
    now = 60.0
    await gate.run("a", lambda _: None)


async def test_timed_out_work_keeps_its_peer_and_replica_slots() -> None:
    gate = Admission(rpm=60, max_in_flight=2, per_ip=1, timeout=0.1)
    release = threading.Event()

    def blocked(deadline: float) -> None:
        assert deadline > monotonic()
        release.wait(3)

    try:
        for ip in ("a", "b"):
            with pytest.raises(EvidenceReadError) as error:
                await gate.run(ip, blocked)
            assert error.value.code == "deadline_exceeded"
            with pytest.raises(EvidenceReadError) as error:
                await gate.run(ip, lambda _: pytest.fail("peer is busy"))
            assert error.value.code == "overloaded"
        with pytest.raises(EvidenceReadError) as error:
            await gate.run("c", lambda _: pytest.fail("replica is busy"))
        assert error.value.code == "overloaded"
        assert error.value.retry_after_seconds
    finally:
        release.set()


async def test_deadline_covers_input_and_late_output(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 11.0
    monkeypatch.setattr(admission, "monotonic", lambda: now)
    gate = Admission(rpm=60, per_ip=1)
    with pytest.raises(EvidenceReadError) as error:
        await gate.run("a", lambda _: pytest.fail("body already expired"), started_at=0)
    assert error.value.code == "deadline_exceeded"

    def slow(deadline: float) -> None:
        nonlocal now
        assert deadline == 12
        now = 13.0

    with pytest.raises(EvidenceReadError) as error:
        await gate.run("a", slow, started_at=2)
    assert error.value.code == "deadline_exceeded"
    await gate.run("a", lambda _: None)


async def test_cannot_disable_the_budget_or_raise_contract_limits() -> None:
    with pytest.raises(ValueError):
        Admission(rpm=0)
    with pytest.raises(ValueError):
        Admission(rpm=1, per_ip_rpm=0)
    with pytest.raises(ValueError):
        Admission(rpm=1, timeout=11)
    with pytest.raises(ValueError):
        Admission(rpm=1, per_ip=5)
    with pytest.raises(ValueError):
        Admission(rpm=1, max_in_flight=17)
