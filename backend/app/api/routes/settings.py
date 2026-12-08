"""Accounting connection settings, proxied to the MCP middleware.

Adapted from the supplied reference prototype's Settings screen: the user
enters a domain and database name, the MCP middleware builds the fixed
powerbiapi HTTPS endpoints, tests them, and keeps all credentials
server-side. Provider (AI) status comes from this backend's own env; keys
are never returned. Until authentication (Phase 2) lands this surface is
for local development; saving applies to the MCP process — set the same
``APP_ACCOUNTING_*_URL`` env vars there to persist across restarts.
"""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.services.chat_cache import get_chat_cache
from app.services.mcp_reports import (
    MCPReportClient,
    ReportingUnavailableError,
    get_finance_client,
    get_sales_client,
)
from app.services.report_cache import create_report_cache

settings = get_settings()
router = APIRouter(prefix=f"{settings.api_v1_prefix}/settings", tags=["settings"])

FinanceClient = Annotated[MCPReportClient, Depends(get_finance_client)]
SalesClient = Annotated[MCPReportClient, Depends(get_sales_client)]


class ProviderStatus(BaseModel):
    openrouter_key_set: bool
    openrouter_model: str | None
    openrouter_base_url: str | None
    openai_key_set: bool
    openai_model: str | None
    openai_base_url: str | None


class AccountingSettingsResponse(BaseModel):
    configured: bool
    domain: str | None
    database: str | None
    sales_register_configured: bool
    transaction_configured: bool
    providers: ProviderStatus


class AccountingSettingsRequest(BaseModel):
    domain: str = Field(min_length=1, max_length=253)
    database: str = Field(min_length=1, max_length=64)


class TestConnectionRequest(AccountingSettingsRequest):
    api: Literal["account-transaction", "sales-register"]


class CacheTtlRequest(BaseModel):
    ttl_seconds: int = Field(ge=1, le=86400)


class TestConnectionResponse(BaseModel):
    success: bool
    error: str | None = None
    status_code: int = 0
    record_count: int = 0
    columns: list[str] = []
    date_min: str | None = None
    date_max: str | None = None
    sample_rows: list[dict[str, Any]] = []


def _providers() -> ProviderStatus:
    return ProviderStatus(
        openrouter_key_set=bool(
            settings.openrouter_api_key and settings.openrouter_api_key.get_secret_value()
        ),
        openrouter_model=settings.openrouter_model,
        openrouter_base_url=str(settings.openrouter_base_url)
        if settings.openrouter_base_url
        else None,
        openai_key_set=bool(settings.openai_api_key and settings.openai_api_key.get_secret_value()),
        openai_model=settings.openai_model,
        openai_base_url=str(settings.openai_base_url) if settings.openai_base_url else None,
    )


def _settings_response(connection: dict[str, Any]) -> AccountingSettingsResponse:
    return AccountingSettingsResponse(
        configured=bool(connection.get("configured")),
        domain=connection.get("domain"),
        database=connection.get("database"),
        sales_register_configured=bool(connection.get("sales_register_configured")),
        transaction_configured=bool(connection.get("transaction_configured")),
        providers=_providers(),
    )


async def _connection_info(finance: MCPReportClient, sales: MCPReportClient) -> dict[str, Any]:
    """Merge connection info from the finance and sales MCP servers."""
    merged: dict[str, Any] = {
        "domain": None,
        "database": None,
        "sales_register_configured": False,
        "transaction_configured": False,
    }
    last_error: ReportingUnavailableError | None = None
    for client in (finance, sales):
        try:
            info = await client.get_connection()
        except ReportingUnavailableError as exc:
            last_error = exc
            continue
        merged["domain"] = merged["domain"] or info.get("domain")
        merged["database"] = merged["database"] or info.get("database")
        merged["sales_register_configured"] = merged["sales_register_configured"] or bool(
            info.get("sales_register_configured")
        )
        merged["transaction_configured"] = merged["transaction_configured"] or bool(
            info.get("transaction_configured")
        )
    if last_error and not (merged["sales_register_configured"] or merged["transaction_configured"]):
        raise last_error
    merged["configured"] = bool(
        merged["sales_register_configured"] and merged["transaction_configured"]
    )
    return merged


@router.get(
    "/accounting",
    response_model=AccountingSettingsResponse,
    summary="Accounting connection (via MCP) and provider status (no secrets)",
)
async def get_accounting_settings(
    finance: FinanceClient = None,  # type: ignore[assignment]
    sales: SalesClient = None,  # type: ignore[assignment]
) -> AccountingSettingsResponse:
    assert finance is not None and sales is not None
    try:
        connection = await _connection_info(finance, sales)
    except ReportingUnavailableError as exc:
        raise HTTPException(status_code=503, detail="Reporting service unavailable") from exc
    return _settings_response(connection)


@router.post(
    "/accounting/test",
    response_model=TestConnectionResponse,
    summary="Test one accounting API endpoint for a domain/database pair (via MCP)",
)
async def test_accounting_connection(
    payload: TestConnectionRequest,
    finance: FinanceClient = None,  # type: ignore[assignment]
    sales: SalesClient = None,  # type: ignore[assignment]
) -> TestConnectionResponse:
    assert finance is not None and sales is not None
    client = sales if payload.api == "sales-register" else finance
    try:
        result = await client.test_connection(payload.domain, payload.database, payload.api)
    except ReportingUnavailableError:
        return TestConnectionResponse(
            success=False,
            error="Could not reach the reporting service. Is the MCP server running?",
        )
    if result.get("error"):
        if result.get("error_code") == "validation":
            raise HTTPException(status_code=422, detail=str(result["error"]))
        return TestConnectionResponse(success=False, error=str(result["error"]))
    return TestConnectionResponse(**{**result, "success": True})


@router.post(
    "/accounting",
    response_model=AccountingSettingsResponse,
    summary="Apply a domain/database pair in the MCP middleware (this process)",
)
async def save_accounting_settings(
    payload: AccountingSettingsRequest,
    finance: FinanceClient = None,  # type: ignore[assignment]
    sales: SalesClient = None,  # type: ignore[assignment]
) -> AccountingSettingsResponse:
    assert finance is not None and sales is not None
    for client in (finance, sales):
        try:
            result = await client.configure_connection(payload.domain, payload.database)
        except ReportingUnavailableError as exc:
            raise HTTPException(status_code=503, detail="Reporting service unavailable") from exc
        if result.get("error"):
            if result.get("error_code") == "validation":
                raise HTTPException(status_code=422, detail=str(result["error"]))
            raise HTTPException(status_code=502, detail="Reporting service unavailable")
    # Cached figures belong to the previous company/connection.
    await create_report_cache().invalidate_all()
    await get_chat_cache().invalidate_all()
    return _settings_response(await _connection_info(finance, sales))


@router.get("/cache", summary="Report cache monitoring snapshot")
async def get_cache_stats() -> dict[str, Any]:
    return await create_report_cache().stats()


@router.post("/cache/clear", summary="Invalidate every cached report result")
async def clear_cache() -> dict[str, int]:
    return {"deleted": await create_report_cache().invalidate_all()}


@router.put("/cache/ttl", summary="Set the runtime report cache TTL")
async def set_cache_ttl(payload: CacheTtlRequest) -> dict[str, int]:
    ttl = await create_report_cache().set_ttl_override(payload.ttl_seconds)
    return {"ttl_seconds": ttl}
