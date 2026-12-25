"""Build the public reader with its own bounded pool and no tenant dependencies."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from time import monotonic

import psycopg
from psycopg_pool import ConnectionPool
from starlette.applications import Starlette

from fel_mcp.adapter import Adapter
from fel_mcp.admission import Admission
from fel_mcp.transport import create_app, run_stdio
from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.cursors import CursorCodec
from fel_retrieval.verification_report import DeterministicReportBuilder


def _now() -> datetime:
    return datetime.now(UTC)


class CanonicalFiles:
    """Only immutable canonical objects under the configured local storage root."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve(strict=True)

    def read(self, key: str, limit: int) -> bytes:
        path = (self.root / key).resolve()
        if not path.is_relative_to(self.root) or not path.is_file():
            raise LookupError("No such object")
        with path.open("rb") as source:
            return source.read(limit)


class Backend:
    def __init__(self) -> None:
        # #395 owns the concrete reader. Fail startup if its wheel is missing,
        # without loading any MCP dependencies in the default tenant API.
        self.service = import_module("fel_retrieval.evidence.service").EvidenceService
        cohort = json.loads(Path(os.environ["FEL_MCP_COHORT_FILE"]).read_text(encoding="utf8"))
        self.companies = {row["entity_id"]: i.Company(**row) for row in cohort}
        if not cohort or len(self.companies) != len(cohort):
            raise ValueError("The served cohort must contain unique company IDs.")
        self.store = CanonicalFiles(Path(os.environ["FEL_STORAGE_DIR"]))
        self.cursors = CursorCodec(bytes.fromhex(os.environ["FEL_MCP_CURSOR_KEY"]), _now)
        self.pool: ConnectionPool[psycopg.Connection[tuple[object, ...]]] = ConnectionPool(
            os.environ["FEL_MCP_DATABASE_URL"],
            min_size=0,
            max_size=16,
            open=False,
            kwargs={
                "autocommit": True,
                "options": "-c default_transaction_read_only=on -c statement_timeout=2000",
            },
        )

    @contextmanager
    def session(
        self, deadline: float
    ) -> Iterator[tuple[i.EvidenceReadService, i.VerificationReportBuilder]]:
        with self.pool.connection(timeout=max(0.0, deadline - monotonic())) as conn:
            if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                raise RuntimeError("Public evidence requires an idle connection")
            service = self.service(
                conn, self.companies, self.store, self.cursors, deadline=deadline
            )
            yield service, DeterministicReportBuilder(service)


def _admission() -> Admission:
    # A deployment must supply its approved budget. There is no unlimited mode.
    return Admission(rpm=int(os.environ["FEL_MCP_RPM"]))


def http_app() -> Starlette:
    backend = Backend()
    app = create_app(
        Adapter(backend.session, clock=_now),
        admission=_admission(),
        allowed_hosts=os.environ["FEL_MCP_HOSTS"].split(","),
        allowed_origins=(
            os.environ.get("FEL_MCP_ORIGINS", "").split(",")
            if os.environ.get("FEL_MCP_ORIGINS")
            else []
        ),
    )
    lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def public_lifespan(application: Starlette) -> AsyncIterator[None]:
        with backend.pool:
            async with lifespan(application):
                yield

    app.router.lifespan_context = public_lifespan
    return app


async def stdio() -> None:
    backend = Backend()
    with backend.pool:
        await run_stdio(Adapter(backend.session, clock=_now), admission=_admission())
