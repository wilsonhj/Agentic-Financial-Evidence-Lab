"""Owner-only immutable extraction policy versions (ADR-0038 contract slice).

Policies order human review only. This module deliberately has no approval,
auto-acceptance, or budget-administration operation.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any
from uuid import uuid4

from psycopg import sql
from pydantic import Field, StrictStr, field_validator

from app.auth import TenantContext
from app.db import tenant_connection
from app.errors import api_error
from app.extraction import receipts
from app.extraction.models import ClosedModel
from app.observability import record_audit_event

POLICY_ENDPOINT = "POST /v1/extraction-policies"

# Exact decimal text, at most the numeric(4,3) scale PostgreSQL stores. Strings
# keep binary floats, exponent notation, and implicit rounding out of the contract.
PolicyThreshold = Annotated[
    StrictStr, Field(pattern=r"^(0(?:\.[0-9]{1,3})?|1(?:\.0{1,3})?)$")
]


class ExtractionPolicyCreate(ClosedModel):
    """Only review thresholds are client-settable; budgets copy forward."""

    record_threshold: PolicyThreshold | None = None
    field_threshold: PolicyThreshold | None = None

    @field_validator("record_threshold", "field_threshold", mode="before")
    @classmethod
    def explicit_null_is_not_omission(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("Omit the threshold instead of sending null.")
        return value


def row_to_body(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "org_id": str(row["org_id"]),
        "version": row["version"],
        "record_threshold": str(row["record_threshold"]),
        "field_threshold": str(row["field_threshold"]),
        "max_calls": row["max_calls"],
        "max_input_tokens": row["max_input_tokens"],
        "max_output_tokens": row["max_output_tokens"],
        "max_cost_usd": str(row["max_cost_usd"]),
        "max_wall_seconds": row["max_wall_seconds"],
        "supersedes_id": str(row["supersedes_id"]) if row["supersedes_id"] else None,
        "created_by": str(row["created_by"]),
        "created_at": row["created_at"].isoformat(),
    }


def require_owner(ctx: TenantContext) -> None:
    if ctx.role != "owner":
        raise api_error(403, "FORBIDDEN", "Only an owner may administer extraction policies.")


def current(ctx: TenantContext) -> dict[str, Any]:
    require_owner(ctx)
    with tenant_connection(ctx, snapshot_read=True) as conn:
        row = conn.execute(
            "SELECT * FROM extraction_policies WHERE org_id=%s ORDER BY version DESC LIMIT 1",
            (ctx.org_id,),
        ).fetchone()
    if row is None:
        raise api_error(404, "NOT_FOUND", "No extraction policy exists for this organization.")
    return row_to_body(row)


def create(
    ctx: TenantContext,
    body: ExtractionPolicyCreate,
    key: str,
    request_id: str,
) -> receipts.Receipt:
    require_owner(ctx)
    command = body.model_dump(mode="json", exclude_unset=True)
    request = {
        "actor": ctx.user_id,
        "action": "extraction_policy.create",
        "body": command,
    }
    with tenant_connection(ctx) as conn:
        # Serialize the version chain for one organization. The organizations row
        # is lockable by fel_app; extraction_policies itself is intentionally not.
        org = conn.execute(
            "SELECT id FROM organizations WHERE id=%s FOR UPDATE", (ctx.org_id,)
        ).fetchone()
        if org is None:
            raise api_error(
                403, "NOT_A_MEMBER", "Caller is not a member of the claimed organization."
            )
        replay = receipts.begin(conn, ctx.org_id, POLICY_ENDPOINT, key, request)
        if replay:
            return replay

        current_row = conn.execute(
            "SELECT * FROM extraction_policies WHERE org_id=%s ORDER BY version DESC LIMIT 1",
            (ctx.org_id,),
        ).fetchone()
        policy_id = uuid4()
        columns = ["id", "org_id", "version", "created_by", "supersedes_id"]
        values: list[Any] = [
            policy_id,
            ctx.org_id,
            1 if current_row is None else current_row["version"] + 1,
            ctx.user_id,
            None if current_row is None else current_row["id"],
        ]

        record = (
            Decimal(body.record_threshold)
            if body.record_threshold is not None
            else current_row["record_threshold"]
            if current_row is not None
            else None
        )
        field = (
            Decimal(body.field_threshold)
            if body.field_threshold is not None
            else current_row["field_threshold"]
            if current_row is not None
            else None
        )
        # On the first row an omitted threshold uses the schema default rather
        # than duplicating that constant here; on revisions it copies forward.
        if record is not None:
            columns.append("record_threshold")
            values.append(record)
        if field is not None:
            columns.append("field_threshold")
            values.append(field)

        if current_row is not None:
            for column in (
                "max_calls",
                "max_input_tokens",
                "max_output_tokens",
                "max_cost_usd",
                "max_wall_seconds",
            ):
                columns.append(column)
                values.append(current_row[column])

        statement = sql.SQL("INSERT INTO extraction_policies ({}) VALUES ({}) RETURNING *").format(
            sql.SQL(", ").join(sql.Identifier(column) for column in columns),
            sql.SQL(", ").join(sql.Placeholder() for _ in columns),
        )
        row = conn.execute(statement, values).fetchone()
        if row is None:
            raise api_error(500, "INTERNAL", "Insert returned no row.")
        payload = row_to_body(row)
        record_audit_event(
            conn,
            ctx,
            request_id,
            "extraction_policy.created",
            "extraction_policy",
            str(policy_id),
            {
                "version": payload["version"],
                "record_threshold": payload["record_threshold"],
                "field_threshold": payload["field_threshold"],
                "supersedes_id": payload["supersedes_id"],
            },
        )
        return receipts.save(
            conn,
            ctx.org_id,
            POLICY_ENDPOINT,
            key,
            request,
            201,
            payload,
            {},
        )
