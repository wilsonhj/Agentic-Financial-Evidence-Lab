"""Process and peer budgets stay in force until synchronous work has really ended."""

from __future__ import annotations

import logging
import threading
from time import monotonic

import anyio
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


async def test_unexpected_failures_are_logged_by_type_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class DriverError(Exception):
        sqlstate = "57P01"

    def fail(_: float) -> None:
        raise DriverError("password=private")

    with caplog.at_level(logging.ERROR), pytest.raises(EvidenceReadError) as error:
        await Admission(rpm=1).run("a", fail)
    assert error.value.code == "unavailable"
    assert "DriverError" in caplog.text and "57P01" in caplog.text
    assert "private" not in caplog.text


async def test_blocked_reads_leave_the_shared_thread_pool_free() -> None:
    gate = Admission(rpm=100, max_in_flight=16)
    release = threading.Event()
    shared = anyio.to_thread.current_default_thread_limiter()
    try:
        async with anyio.create_task_group() as group:
            for n in range(16):
                group.start_soon(gate.run, str(n // 4), lambda _: release.wait(5))
            with anyio.fail_after(4):
                while sum(gate._active.values()) < 16:
                    await anyio.sleep(0.01)
            assert shared.borrowed_tokens == 0
            with pytest.raises(EvidenceReadError) as error:
                await gate.run("other", lambda _: pytest.fail("replica is busy"))
            assert error.value.code == "overloaded"
            release.set()
    finally:
        release.set()


async def test_idle_peers_are_forgotten(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 0.0
    monkeypatch.setattr(admission, "monotonic", lambda: now)
    gate = Admission(rpm=100, per_ip_rpm=1)
    for n in range(20):
        await gate.run(str(n), lambda _: None)
    now = 61.0
    await gate.run("new", lambda _: None)
    assert set(gate._peers) == {"new"}
