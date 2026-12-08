"""Validated accounting report endpoints.

Figures come only from the MCP reporting middleware's tools (which compute
them from the configured accounting APIs). Configuration problems surface
as 503, middleware/upstream problems as 502; upstream details are never
echoed to clients.
"""

from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import ValidationError

from app.core.config import get_settings
from app.services.mcp_reports import (
    AccountSummaryResponse,
    MCPReportClient,
    ReportingNotConfiguredError,
    ReportingUnavailableError,
    SalesSummaryResponse,
    get_finance_client,
    get_sales_client,
)
from app.services.report_cache import create_report_cache

settings = get_settings()
router = APIRouter(prefix=f"{settings.api_v1_prefix}/reports", tags=["reports"])

DateFrom = Annotated[date | None, Query()]
DateTo = Annotated[date | None, Query()]
TopN = Annotated[int, Query(ge=1, le=20)]
FinanceClient = Annotated[MCPReportClient, Depends(get_finance_client)]
SalesClient = Annotated[MCPReportClient, Depends(get_sales_client)]


def _validate_range(date_from: date | None, date_to: date | None) -> None:
    if date_from is not None and date_to is not None and date_to < date_from:
        raise HTTPException(status_code=422, detail="date_to must be on or after date_from")


def _filters(date_from: date | None, date_to: date | None, top_n: int) -> dict[str, Any]:
    return {
        "date_from": date_from.isoformat() if date_from else None,
        "date_to": date_to.isoformat() if date_to else None,
        "top_n": top_n,
    }


@router.get(
    "/sales-summary",
    response_model=SalesSummaryResponse,
    summary="Sales register summary via MCP tool (totals, monthly, top products/groups)",
)
async def sales_summary(
    date_from: DateFrom = None,
    date_to: DateTo = None,
    top_n: TopN = 5,
    client: SalesClient = None,  # type: ignore[assignment]
) -> SalesSummaryResponse:
    _validate_range(date_from, date_to)
    assert client is not None
    cache = create_report_cache()

    async def load() -> dict[str, Any]:
        result = await client.sales_summary(date_from=date_from, date_to=date_to, top_n=top_n)
        return result.model_dump(mode="json")

    try:
        payload, _cached = await cache.get_or_load(
            company_id=settings.mcp_url_for("sales"),
            report_name="sales-summary",
            filters=_filters(date_from, date_to, top_n),
            loader=load,
            domain="sales",
        )
        return SalesSummaryResponse.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(
            status_code=502, detail="Reporting service returned invalid data"
        ) from exc
    except ReportingNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail="Accounting API is not configured") from exc
    except ReportingUnavailableError as exc:
        raise HTTPException(status_code=502, detail="Reporting service unavailable") from exc


@router.get(
    "/account-summary",
    response_model=AccountSummaryResponse,
    summary="Account summary via MCP tool (by type/group, receivables, payables)",
)
async def account_summary(
    date_from: DateFrom = None,
    date_to: DateTo = None,
    top_n: TopN = 5,
    client: FinanceClient = None,  # type: ignore[assignment]
) -> AccountSummaryResponse:
    _validate_range(date_from, date_to)
    assert client is not None
    cache = create_report_cache()

    async def load() -> dict[str, Any]:
        result = await client.account_summary(date_from=date_from, date_to=date_to, top_n=top_n)
        return result.model_dump(mode="json")

    try:
        payload, _cached = await cache.get_or_load(
            company_id=settings.mcp_url_for("finance"),
            report_name="account-summary",
            filters=_filters(date_from, date_to, top_n),
            loader=load,
            domain="finance",
        )
        return AccountSummaryResponse.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(
            status_code=502, detail="Reporting service returned invalid data"
        ) from exc
    except ReportingNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail="Accounting API is not configured") from exc
    except ReportingUnavailableError as exc:
        raise HTTPException(status_code=502, detail="Reporting service unavailable") from exc
