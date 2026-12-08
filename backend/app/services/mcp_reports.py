"""Client for the MCP reporting middleware server.

Chain: ``Browser -> this backend -> MCP server -> accounting APIs``. The
backend never fetches accounting APIs itself; it validates the request,
calls the MCP reporting tools over streamable HTTP on the internal network,
and validates the returned JSON into the response models below. All figures
are calculated inside the MCP server from the company accounting data.
"""

import json
import time
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Any

import structlog
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from pydantic import BaseModel, ValidationError

from app.core.config import get_settings

log = structlog.get_logger(__name__)

CALCULATION_VERSION = "accounting-v1"


class ReportingNotConfiguredError(RuntimeError):
    """Raised when the MCP middleware reports no accounting API is configured."""


class ReportingUnavailableError(RuntimeError):
    """Raised when the MCP middleware is unreachable or returns invalid data."""


class MonthlySalesTotal(BaseModel):
    month: str
    value: float
    qty: float
    rows: int


class SalesBreakdownEntry(BaseModel):
    code: str
    description: str
    value: float
    qty: float
    share_percent: float = 0.0


class DailySalesTotal(BaseModel):
    date: str
    value: float
    qty: float
    rows: int


class SalesSummaryResponse(BaseModel):
    source: str
    calculation_version: str
    generated_at: datetime
    fetched_at: datetime
    cached: bool
    date_from: date | None
    date_to: date | None
    period_start: date | None
    period_end: date | None
    source_row_count: int
    row_count: int
    skipped_rows: int
    total_value: float
    total_qty: float
    monthly: list[MonthlySalesTotal]
    top_products: list[SalesBreakdownEntry]
    top_groups: list[SalesBreakdownEntry]
    daily: list[DailySalesTotal] = []
    distinct_days: int = 0
    average_daily_value: float = 0.0
    highest_day: DailySalesTotal | None = None
    lowest_day: DailySalesTotal | None = None
    product_count: int = 0
    group_count: int = 0
    products: list[SalesBreakdownEntry] = []
    groups: list[SalesBreakdownEntry] = []
    nepali_month: str | None = None
    nepali_month_to: str | None = None
    nepali_year: int | None = None
    effective_date_from: date | None = None
    effective_date_to: date | None = None
    not_found: bool = False
    nepali_monthly: list[dict[str, Any]] = []
    nepali_monthly_ranking: list[dict[str, Any]] = []
    months_available: int = 0
    average_daily_qty: float = 0.0
    highest_nepali_month: dict[str, Any] | None = None
    lowest_nepali_month: dict[str, Any] | None = None
    nepali_yearly_totals: list[dict[str, Any]] = []
    first_15_days: dict[str, Any] | None = None
    remaining_days: dict[str, Any] | None = None
    unknown_nepali_day_rows: int = 0
    top_days: list[DailySalesTotal] = []
    consistency: dict[str, Any] | None = None
    bottom_days: list[DailySalesTotal] = []


class TypeTotal(BaseModel):
    type: str
    debit: float
    credit: float
    net_debit_minus_credit: float
    rows: int


class AccountGroupTotal(BaseModel):
    account_group: str
    debit: float
    credit: float
    net_debit_minus_credit: float
    rows: int


class LedgerBalance(BaseModel):
    code: str
    ledger: str
    debit: float
    credit: float
    balance: float


class AccountSummaryResponse(BaseModel):
    source: str
    calculation_version: str
    generated_at: datetime
    fetched_at: datetime
    cached: bool
    date_from: date | None
    date_to: date | None
    source_row_count: int
    row_count: int
    skipped_rows: int
    total_debit: float
    total_credit: float
    totals_by_type: list[TypeTotal]
    totals_by_account_group: list[AccountGroupTotal]
    total_receivables: float
    total_payables: float
    top_debtors: list[LedgerBalance]
    top_creditors: list[LedgerBalance]


class MCPReportClient:
    """.....Calls MCP reporting tools and validates their JSON results."""

    def __init__(self, server_url: str, *, timeout_seconds: float = 30.0) -> None:
        self._server_url = server_url
        self._timeout_seconds = timeout_seconds

    async def _call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            async with streamablehttp_client(
                self._server_url,
                timeout=timedelta(seconds=self._timeout_seconds + 30),
            ) as (read_stream, write_stream, _get_session_id):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    result = await session.call_tool(name, arguments)
        except Exception as exc:
            log.warning("mcp_report_call_failed", tool=name, error_type=type(exc).__name__)
            raise ReportingUnavailableError("reporting service unavailable") from exc

        payload: Any = getattr(result, "structuredContent", None)
        if not isinstance(payload, dict) or not payload:
            text = result.content[0].text if result.content else ""
            try:
                payload = json.loads(text)
            except (json.JSONDecodeError, IndexError, AttributeError) as exc:
                raise ReportingUnavailableError("reporting service returned invalid data") from exc
        if not isinstance(payload, dict):
            raise ReportingUnavailableError("reporting service returned invalid data")
        log.info(
            "mcp_tool_call",
            tool=name,
            elapsed_ms=round((time.perf_counter() - started) * 1000, 1),
            cached=payload.get("cached"),
            error_code=payload.get("error_code"),
            row_count=payload.get("row_count"),
        )
        return payload

    @staticmethod
    def _check_error(payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("error_code") == "not_configured":
            raise ReportingNotConfiguredError(str(payload.get("error", "not configured")))
        if payload.get("error"):
            raise ReportingUnavailableError(str(payload["error"]))
        return payload

    async def _summary(
        self,
        tool_name: str,
        date_from: date | None,
        date_to: date | None,
        top_n: int,
        **extra: Any,
    ) -> dict[str, Any]:
        payload = await self._call_tool(
            tool_name,
            {
                "date_from": date_from.isoformat() if date_from else None,
                "date_to": date_to.isoformat() if date_to else None,
                "top_n": top_n,
                **extra,
            },
        )
        return self._check_error(payload)

    async def sales_query(
        self,
        *,
        date_from: date | None = None,
        date_to: date | None = None,
        search: str | None = None,
        top_n: int = 5,
        limit: int = 20,
        nepali_month: str | None = None,
        nepali_month_to: str | None = None,
        year: int | None = None,
        min_daily_value: float | None = None,
        max_daily_value: float | None = None,
    ) -> dict[str, Any]:
        payload = await self._call_tool(
            "query_sales_transactions",
            {
                "date_from": date_from.isoformat() if date_from else None,
                "date_to": date_to.isoformat() if date_to else None,
                "search": search,
                "top_n": top_n,
                "limit": limit,
                "nepali_month": nepali_month,
                "nepali_month_to": nepali_month_to,
                "year": year,
                "min_daily_value": min_daily_value,
                "max_daily_value": max_daily_value,
            },
        )
        return self._check_error(payload)

    async def account_query(
        self,
        *,
        date_from: date | None = None,
        date_to: date | None = None,
        search: str | None = None,
        account_group: str | None = None,
        account_type: str | None = None,
        source: str | None = None,
        top_n: int = 5,
        limit: int = 20,
    ) -> dict[str, Any]:
        payload = await self._call_tool(
            "query_account_transactions",
            {
                "date_from": date_from.isoformat() if date_from else None,
                "date_to": date_to.isoformat() if date_to else None,
                "search": search,
                "account_group": account_group,
                "account_type": account_type,
                "source": source,
                "top_n": top_n,
                "limit": limit,
            },
        )
        return self._check_error(payload)

    async def sales_summary(
        self,
        *,
        date_from: date | None = None,
        date_to: date | None = None,
        top_n: int = 5,
        nepali_month: str | None = None,
        nepali_month_to: str | None = None,
        year: int | None = None,
    ) -> SalesSummaryResponse:
        payload = await self._summary(
            "get_sales_summary",
            date_from,
            date_to,
            top_n,
            nepali_month=nepali_month,
            nepali_month_to=nepali_month_to,
            year=year,
        )
        try:
            return SalesSummaryResponse.model_validate(payload)
        except ValidationError as exc:
            raise ReportingUnavailableError("reporting service returned invalid data") from exc

    async def account_summary(
        self, *, date_from: date | None = None, date_to: date | None = None, top_n: int = 5
    ) -> AccountSummaryResponse:
        payload = await self._summary("get_account_summary", date_from, date_to, top_n)
        try:
            return AccountSummaryResponse.model_validate(payload)
        except ValidationError as exc:
            raise ReportingUnavailableError("reporting service returned invalid data") from exc

    async def trial_balance(
        self,
        *,
        date_from: date | None = None,
        date_to: date | None = None,
        account_group: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        payload = await self._call_tool(
            "get_trial_balance",
            {
                "date_from": date_from.isoformat() if date_from else None,
                "date_to": date_to.isoformat() if date_to else None,
                "account_group": account_group,
                "limit": limit,
            },
        )
        return self._check_error(payload)

    async def general_ledger(
        self,
        *,
        ledger: str,
        date_from: date | None = None,
        date_to: date | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        payload = await self._call_tool(
            "get_general_ledger",
            {
                "ledger": ledger,
                "date_from": date_from.isoformat() if date_from else None,
                "date_to": date_to.isoformat() if date_to else None,
                "limit": limit,
            },
        )
        return self._check_error(payload)

    async def get_connection(self) -> dict[str, Any]:
        payload = await self._call_tool("get_accounting_connection", {})
        if payload.get("error"):
            raise ReportingUnavailableError(str(payload["error"]))
        return payload

    async def test_connection(self, domain: str, database: str, api: str) -> dict[str, Any]:
        return await self._call_tool(
            "test_accounting_connection",
            {"domain": domain, "database": database, "api": api},
        )

    async def configure_connection(self, domain: str, database: str) -> dict[str, Any]:
        return await self._call_tool(
            "configure_accounting_connection", {"domain": domain, "database": database}
        )


class RoutingReportClient:
    """Routes each tool family to its own domain MCP server.

    The finance server owns ledger/account tools and the sales server owns
    sales-register tools, so a call can only reach the server that provides
    that data.
    """

    def __init__(self, finance: MCPReportClient, sales: MCPReportClient) -> None:
        self._finance = finance
        self._sales = sales

    async def sales_query(self, **kwargs: Any) -> dict[str, Any]:
        return await self._sales.sales_query(**kwargs)

    async def sales_summary(self, **kwargs: Any) -> SalesSummaryResponse:
        return await self._sales.sales_summary(**kwargs)

    async def account_query(self, **kwargs: Any) -> dict[str, Any]:
        return await self._finance.account_query(**kwargs)

    async def account_summary(self, **kwargs: Any) -> AccountSummaryResponse:
        return await self._finance.account_summary(**kwargs)

    async def trial_balance(self, **kwargs: Any) -> dict[str, Any]:
        return await self._finance.trial_balance(**kwargs)

    async def general_ledger(self, **kwargs: Any) -> dict[str, Any]:
        return await self._finance.general_ledger(**kwargs)


@lru_cache
def get_domain_client(domain: str) -> MCPReportClient:
    """Return the MCP client for one domain (finance, sales, ...)."""
    settings = get_settings()
    return MCPReportClient(
        settings.mcp_url_for(domain), timeout_seconds=settings.accounting_timeout_seconds
    )


def get_finance_client() -> MCPReportClient:
    return get_domain_client("finance")


def get_sales_client() -> MCPReportClient:
    return get_domain_client("sales")


@lru_cache
def get_report_client() -> RoutingReportClient:
    """Return the process-wide routing client used by the chat service."""
    return RoutingReportClient(get_finance_client(), get_sales_client())
