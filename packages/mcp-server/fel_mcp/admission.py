"""One process-wide budget for guarded tool calls and resource reads (§7.4)."""

from __future__ import annotations

import logging
import math
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from typing import TypeVar

import anyio

from fel_retrieval.evidence.interfaces import EvidenceReadError

_LOG = logging.getLogger(__name__)
_T = TypeVar("_T")
# Threads beyond the in-flight ceiling, so an excess call still gets a quick refusal.
_SPARE_THREADS = 8


@dataclass
class _Bucket:
    rpm: int
    tokens: float
    updated: float

    def refilled(self, now: float) -> _Bucket:
        tokens = min(self.rpm, self.tokens + (now - self.updated) * self.rpm / 60)
        return _Bucket(self.rpm, tokens, now)

    def wait_seconds(self) -> int:
        return max(0, math.ceil((1 - self.tokens) * 60 / self.rpm))


def _expired() -> EvidenceReadError:
    return EvidenceReadError(
        "deadline_exceeded",
        "The request exceeded its time limit.",
        retryable=True,
        recovery="Narrow filters or reduce top_k, then retry.",
        retry_after_seconds=1,
    )


class Admission:
    """Share one instance across all sessions of a server replica."""

    def __init__(
        self,
        *,
        rpm: int,
        per_ip_rpm: int | None = None,
        max_in_flight: int = 16,
        per_ip: int = 4,
        timeout: float = 10,
    ) -> None:
        if rpm <= 0 or (per_ip_rpm is not None and per_ip_rpm <= 0):
            raise ValueError("Request budgets must be positive.")
        if not (0 < max_in_flight <= 16 and 0 < per_ip <= 4 and 0 < timeout <= 10):
            raise ValueError("Admission limits must be positive and within the §7.4 ceilings.")
        self._max = max_in_flight
        self._per_ip = per_ip
        self._timeout = timeout
        self._lock = Lock()
        self._active: Counter[str] = Counter()
        self._global = _Bucket(rpm, rpm, monotonic())
        self._peer_rpm = per_ip_rpm or rpm
        self._peers: dict[str, _Bucket] = {}
        self._sweep = self._global.updated
        # Own threads: a stalled read must not use up those of the host API's own routes.
        self._threads = anyio.CapacityLimiter(max_in_flight + _SPARE_THREADS)

    def _acquire(self, ip: str) -> None:
        with self._lock:
            if self._active[ip] >= self._per_ip or self._active.total() >= self._max:
                raise EvidenceReadError(
                    "overloaded",
                    "Too many evidence reads are in progress.",
                    retryable=True,
                    recovery="Wait for outstanding reads to finish, then retry.",
                    retry_after_seconds=1,
                )
            now = monotonic()
            # A bucket unused for a minute is full. Retain only recently admitted peers.
            if now - self._sweep >= 60:
                self._peers = {k: b for k, b in self._peers.items() if now - b.updated < 60}
                self._sweep = now
            self._global = self._global.refilled(now)
            peer = self._peers.get(ip, _Bucket(self._peer_rpm, self._peer_rpm, now)).refilled(now)
            wait = max(self._global.wait_seconds(), peer.wait_seconds())
            if wait:
                raise EvidenceReadError(
                    "rate_limited",
                    "The evidence request budget is exhausted.",
                    retryable=True,
                    recovery="Wait the indicated number of seconds, then retry.",
                    retry_after_seconds=wait,
                )
            self._global.tokens -= 1
            peer.tokens -= 1
            self._peers[ip] = peer
            self._active[ip] += 1

    async def run(
        self, ip: str, work: Callable[[float], _T], *, started_at: float | None = None
    ) -> _T:
        deadline = (monotonic() if started_at is None else started_at) + self._timeout

        def execute() -> _T:
            # The worker owns its slot even if the caller times out or disconnects.
            self._acquire(ip)
            try:
                if monotonic() >= deadline:
                    raise _expired()
                return work(deadline)
            except EvidenceReadError:
                raise
            except Exception as error:
                # Log here, so a failure after the caller gave up is still seen. Log the
                # type only: a driver message may hold SQL, request values or credentials.
                state = getattr(error, "sqlstate", None)
                _LOG.error("mcp read failed: %s (sqlstate %s)", type(error).__name__, state)
                raise
            finally:
                with self._lock:
                    self._active[ip] -= 1
                    if not self._active[ip]:
                        del self._active[ip]

        try:
            with anyio.fail_after(deadline - monotonic()):
                result = await anyio.to_thread.run_sync(
                    execute, abandon_on_cancel=True, limiter=self._threads
                )
            if monotonic() >= deadline:
                raise _expired()
            return result
        except TimeoutError:
            raise _expired() from None
        except EvidenceReadError:
            raise
        except Exception:
            # Driver/storage exceptions may include SQL, request values or credentials.
            raise EvidenceReadError(
                "unavailable",
                "Evidence is temporarily unavailable.",
                retryable=True,
                recovery="Wait the indicated number of seconds, then retry.",
                retry_after_seconds=30,
            ) from None
