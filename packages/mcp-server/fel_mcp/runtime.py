"""Build the public reader with its own bounded pool and no tenant dependencies.

Operator settings. Startup fails if a required one is missing or invalid.

- ``FEL_MCP_DATABASE_URL``: a login that can only read public evidence, separate from
  the tenant API's: ``CREATE ROLE <name> LOGIN PASSWORD '...' IN ROLE fel_public_read``.
  Startup connects with it, and fails if it can do more or cannot connect.
- ``FEL_STORAGE_DIR``: the root of the canonical text objects.
- ``FEL_MCP_COHORT_FILE``: a JSON list of the served companies, each with ``entity_id``,
  ``cik`` (10 digits), ``ticker`` (or null) and ``name``. The ID must be the one
  ingestion derives from the CIK.
- ``FEL_MCP_CURSOR_KEY``: at least 32 random bytes in hex, the same on every replica.
- ``FEL_MCP_RPM``: calls per minute for the whole replica.
- ``FEL_MCP_PER_IP_RPM`` (HTTP): calls per minute for one client address, below
  ``FEL_MCP_RPM`` so that no single address can use up the replica's budget.
- ``FEL_MCP_HOSTS`` (HTTP): accepted ``Host`` values, separated by commas.
- ``FEL_MCP_ORIGINS`` (HTTP, optional): accepted browser ``Origin`` values.

Client addresses come from the connection. Behind a proxy, set uvicorn's
``FORWARDED_ALLOW_IPS`` to that proxy, or all clients share one address's budget.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import ConnectionPool
from starlette.applications import Starlette

from fel_mcp.adapter import Adapter
from fel_mcp.admission import Admission
from fel_mcp.login import check_login
from fel_mcp.transport import create_app, run_stdio
from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.cursors import CursorCodec
from fel_retrieval.verification_report import DeterministicReportBuilder

_POOL_WAIT_SECONDS = 2.0
_STARTUP_WAIT_SECONDS = 10.0
# How ingestion derives an entity ID (fel_workers.ingestion.company_facts). A test keeps
# the two equal; this server does not import the workers.
_INGESTION = uuid5(NAMESPACE_URL, "https://financial-evidence-lab.dev/ingestion")


def _now() -> datetime:
    return datetime.now(UTC)


class CanonicalFiles:
    """Only immutable canonical objects under the configured local storage root."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve(strict=True)

    def read(self, key: str, limit: int) -> bytes:
        path = (self.root / key).resolve()
        if not path.is_relative_to(self.root) or not path.is_file():
            if not self.root.is_dir():
                raise OSError("The evidence storage root is unavailable")
            raise LookupError("No such object")
        with path.open("rb") as source:
            return source.read(limit)


def _companies(rows: list[dict[str, Any]]) -> dict[str, i.Company]:
    """Check each row now. A bad one would otherwise only hide or break its company."""
    companies: dict[str, i.Company] = {}
    ciks = set()
    for number, row in enumerate(rows, start=1):
        try:
            company = i.Company(**row)
            valid = (
                re.fullmatch(r"[0-9]{10}", company.cik)
                # A mismatch would serve one issuer's filings under another's name.
                and company.entity_id == str(uuid5(_INGESTION, f"entity|{company.cik}"))
                and isinstance(company.name, str)
                and company.name.strip()
                and (company.ticker is None or isinstance(company.ticker, str))
            )
        except (TypeError, ValueError, AttributeError):
            valid = False
        if not valid or company.entity_id in companies or company.cik in ciks:
            raise ValueError(f"FEL_MCP_COHORT_FILE: cohort row {number} is invalid or repeated.")
        companies[company.entity_id] = company
        ciks.add(company.cik)
    if not companies:
        raise ValueError("The served cohort must not be empty.")
    return companies


def _names(variable: str) -> list[str]:
    return [name.strip() for name in os.environ.get(variable, "").split(",") if name.strip()]


class Backend:
    def __init__(self) -> None:
        # #395 owns the concrete reader. Fail startup if its wheel is missing,
        # without loading any MCP dependencies in the default tenant API.
        self.service = import_module("fel_retrieval.evidence.service").EvidenceService
        cohort = json.loads(Path(os.environ["FEL_MCP_COHORT_FILE"]).read_text(encoding="utf8"))
        self.companies = _companies(cohort)
        # An empty value would mean the working directory, which is "/" in the image.
        storage = os.environ["FEL_STORAGE_DIR"]
        if not storage or not Path(storage).is_dir():
            raise ValueError("FEL_STORAGE_DIR must name a directory.")
        self.store = CanonicalFiles(Path(storage))
        self.cursors = CursorCodec(bytes.fromhex(os.environ["FEL_MCP_CURSOR_KEY"]), _now)
        url = os.environ["FEL_MCP_DATABASE_URL"]
        _check_database_url(url)
        self.pool: ConnectionPool[psycopg.Connection[tuple[object, ...]]] = ConnectionPool(
            url,
            min_size=0,
            max_size=16,
            open=False,
            check=ConnectionPool.check_connection,  # replace connections a restart broke
            kwargs={
                "autocommit": True,
                "options": "-c default_transaction_read_only=on -c statement_timeout=2000",
            },
        )

    @contextmanager
    def running(self) -> Iterator[None]:
        """Keep the pool open, once its login has proved to be only a public reader."""
        with self.pool:
            with self.pool.connection(timeout=_STARTUP_WAIT_SECONDS) as conn:
                check_login(conn)
            yield

    @contextmanager
    def session(
        self, deadline: float
    ) -> Iterator[tuple[i.EvidenceReadService, i.VerificationReportBuilder]]:
        # Report an unreachable database as unavailable, not as an expired deadline.
        wait = min(_POOL_WAIT_SECONDS, max(0.0, deadline - monotonic()))
        with self.pool.connection(timeout=wait) as conn:
            if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                raise RuntimeError("Public evidence requires an idle connection")
            service = self.service(
                conn, self.companies, self.store, self.cursors, deadline=deadline
            )
            yield service, DeterministicReportBuilder(service)


def _check_database_url(url: str) -> None:
    """The pool logs connection errors as they are, and those quote the host and port.

    An unescaped "/" or "@" in a password moves part of it there.
    """
    try:
        parts = conninfo_to_dict(url)
    except psycopg.ProgrammingError:
        parts = {}
    names = f"{parts.get('host')}{parts.get('dbname')}"
    if not parts or "@" in names or not re.fullmatch(r"[0-9,]*", str(parts.get("port", ""))):
        raise ValueError("FEL_MCP_DATABASE_URL is not a valid connection string.")


def _http_admission() -> Admission:
    # A deployment must supply its approved budgets. There is no unlimited mode.
    rpm, per_ip = int(os.environ["FEL_MCP_RPM"]), int(os.environ["FEL_MCP_PER_IP_RPM"])
    if per_ip >= rpm:
        raise ValueError("FEL_MCP_PER_IP_RPM must be below FEL_MCP_RPM.")
    return Admission(rpm=rpm, per_ip_rpm=per_ip)


def http_app() -> Starlette:
    hosts = _names("FEL_MCP_HOSTS")
    if not hosts:
        raise ValueError("FEL_MCP_HOSTS must name at least one host.")
    # Uvicorn reads this too. Each worker would have its own copy of every limit.
    if int(os.environ.get("WEB_CONCURRENCY") or 1) != 1:
        raise ValueError("MCP needs WEB_CONCURRENCY=1: its limits are per process.")
    backend = Backend()
    app = create_app(
        Adapter(backend.session),
        admission=_http_admission(),
        allowed_hosts=hosts,
        allowed_origins=_names("FEL_MCP_ORIGINS"),
    )
    lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def public_lifespan(application: Starlette) -> AsyncIterator[None]:
        with backend.running():
            async with lifespan(application):
                yield

    app.router.lifespan_context = public_lifespan
    return app


async def stdio() -> None:
    backend = Backend()
    admission = Admission(rpm=int(os.environ["FEL_MCP_RPM"]))
    with backend.running():
        await run_stdio(Adapter(backend.session), admission=admission)
