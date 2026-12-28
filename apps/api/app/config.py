"""Environment-driven settings; authentication deployment proof is request-scoped."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from decimal import Decimal


def _positive_float_env(name: str, default: float) -> float:
    value = float(os.environ.get(name, str(default)))
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return value


def _positive_int_env(name: str, default: int) -> int:
    value = int(os.environ.get(name, str(default)))
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


@dataclass(frozen=True)
class Settings:
    """Runtime configuration; values come from the environment only."""

    mcp_enabled: bool = field(default_factory=lambda: os.environ.get("FEL_MCP_ENABLED") == "1")
    deployment_mode: str = field(
        default_factory=lambda: os.environ.get("FEL_DEPLOYMENT_MODE", "public")
    )
    reader_smoke_target: str = field(
        default_factory=lambda: os.environ.get("FEL_READER_SMOKE_TARGET", "")
    )
    synthetic_http_target: str = field(
        default_factory=lambda: os.environ.get("FEL_SYNTHETIC_HTTP_TARGET", "")
    )
    allow_mock_llm: str = field(default_factory=lambda: os.environ.get("FEL_ALLOW_MOCK_LLM", ""))
    postgres_hostaddr: str | None = field(default_factory=lambda: os.environ.get("PGHOSTADDR"))
    postgres_service: str | None = field(default_factory=lambda: os.environ.get("PGSERVICE"))
    database_url: str | None = field(default_factory=lambda: os.environ.get("FEL_DATABASE_URL"))
    storage_dir: str | None = field(default_factory=lambda: os.environ.get("FEL_STORAGE_DIR"))
    auth_mode: str = field(default_factory=lambda: os.environ.get("FEL_AUTH_MODE", "mock"))
    auth_issuer: str = field(default_factory=lambda: os.environ.get("FEL_AUTH_ISSUER", ""))
    auth_audience: str = field(
        default_factory=lambda: os.environ.get("FEL_AUTH_AUDIENCE", "authenticated")
    )
    # Spec section 18.2 default hard limits.
    user_daily_cost_limit_usd: Decimal = field(
        default_factory=lambda: Decimal(os.environ.get("FEL_USER_DAILY_LIMIT_USD", "25"))
    )
    org_monthly_cost_limit_usd: Decimal = field(
        default_factory=lambda: Decimal(os.environ.get("FEL_ORG_MONTHLY_LIMIT_USD", "1000"))
    )
    # Soft limits warn; hard limits stop billable work (never silent downgrade).
    user_daily_soft_limit_usd: Decimal = field(
        default_factory=lambda: Decimal(os.environ.get("FEL_USER_DAILY_SOFT_USD", "10"))
    )
    org_monthly_soft_limit_usd: Decimal = field(
        default_factory=lambda: Decimal(os.environ.get("FEL_ORG_MONTHLY_SOFT_USD", "500"))
    )
    # Spec section 18.2: "a standard research query has a USD 0.25 hard cost
    # ceiling". Charged against the ceilings *before* the pipeline runs, so a
    # caller at the limit is stopped rather than discovering it after billing.
    research_query_cost_usd: Decimal = field(
        default_factory=lambda: Decimal(os.environ.get("FEL_RESEARCH_QUERY_COST_USD", "0.25"))
    )
    # Placeholder token pricing used to convert reported provider usage into a
    # metered cost. The pinned providers are deterministic mocks today; a live
    # provider factory (packages/providers) will carry real per-model rates.
    cost_per_1k_input_usd: Decimal = field(
        default_factory=lambda: Decimal(os.environ.get("FEL_COST_PER_1K_INPUT_USD", "0.005"))
    )
    cost_per_1k_output_usd: Decimal = field(
        default_factory=lambda: Decimal(os.environ.get("FEL_COST_PER_1K_OUTPUT_USD", "0.015"))
    )
    # In-process rate limiting (#191). 0 qps disables the limiter entirely.
    rate_limit_qps: float = field(
        default_factory=lambda: float(os.environ.get("FEL_RATE_LIMIT_QPS", "5"))
    )
    rate_limit_burst: float = field(
        default_factory=lambda: float(os.environ.get("FEL_RATE_LIMIT_BURST", "20"))
    )
    # Connection pool sizing and bounds (#191, #496). The defaults keep an
    # unreachable database from holding a request for the psycopg-pool default
    # of 30 seconds while leaving short busy-pool waits unaffected.
    db_pool_min: int = field(default_factory=lambda: int(os.environ.get("FEL_DB_POOL_MIN", "1")))
    db_pool_max: int = field(default_factory=lambda: int(os.environ.get("FEL_DB_POOL_MAX", "10")))
    db_pool_timeout: float = field(
        default_factory=lambda: _positive_float_env("FEL_DB_POOL_TIMEOUT", 2.0)
    )
    db_connect_timeout: int = field(
        default_factory=lambda: _positive_int_env("FEL_DB_CONNECT_TIMEOUT", 2)
    )
    db_statement_timeout_ms: int = field(
        default_factory=lambda: _positive_int_env("FEL_DB_STATEMENT_TIMEOUT_MS", 3000)
    )


def settings() -> Settings:
    return Settings()
