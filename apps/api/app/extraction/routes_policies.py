"""Owner-only extraction policy transport (ADR-0038 contract slice)."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from app.auth import TenantContext
from app.dependencies import get_tenant_context
from app.errors import api_error
from app.extraction import policies
from app.extraction.policies import ExtractionPolicyCreate
from app.extraction.routes_runs import command_body

router = APIRouter(prefix="/v1/extraction-policies", tags=["extraction"])
Tenant = Annotated[TenantContext, Depends(get_tenant_context)]


@router.post("", status_code=201)
async def create_policy(
    request: Request,
    ctx: Tenant,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
) -> JSONResponse:
    try:
        body = ExtractionPolicyCreate.model_validate(
            await command_body(request, "extraction-policies")
        )
    except ValidationError:
        raise api_error(422, "VALIDATION_ERROR", "Request failed validation.") from None
    result = await run_in_threadpool(
        policies.create,
        ctx,
        body,
        idempotency_key,
        getattr(request.state, "request_id", "unknown"),
    )
    return JSONResponse(result.body, status_code=result.status, headers=result.headers)


@router.get("/current")
def get_current_policy(response: Response, ctx: Tenant) -> dict[str, Any]:
    body = policies.current(ctx)
    response.headers["Cache-Control"] = "no-store"
    return body
