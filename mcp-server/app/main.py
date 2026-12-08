"""Internal MCP reporting middleware server.

Chain: ``Browser -> FastAPI backend -> this MCP server -> accounting APIs``.
The backend (and, later, the AI gateway) calls these tools; this service is
the only component that fetches the configured company accounting APIs,
normalizes their rows, caches the parsed dataset, and computes validated
report figures. It holds no database, browser credential, AI provider key,
shell, or code-execution capability.
"""

import logging
import os
from datetime import datetime
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from app.accounting import (
    AccountingNotConfiguredError,
    AccountingService,
    AccountingUpstreamError,
    build_accounting_urls,
    get_accounting_service,
    normalize_domain,
    validate_database,
)
from app.nepali_calendar import NepaliDateError, ad_to_bs, bs_to_ad

DOMAIN = os.getenv("MCP_DOMAIN", "").strip().lower()


class _StandaloneSseCloseFilter(logging.Filter):
    """Drop the MCP SDK's traceback for a normally-closed session.

    The backend opens a short-lived streamable-HTTP session per tool
    call and closes it right after the result arrives. Closing tears
    down the server's standalone SSE stream, and the SDK logs that as
    ``Error in standalone SSE writer`` with a ClosedResourceError
    traceback. The tool call itself already succeeded (HTTP 200), so
    this specific record is pure noise; anything else still logs.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if not record.getMessage().startswith("Error in standalone SSE writer"):
            return True
        exc = record.exc_info[1] if record.exc_info else None
        return exc is not None and type(exc).__name__ != "ClosedResourceError"


logging.getLogger("mcp.server.streamable_http").addFilter(_StandaloneSseCloseFilter())

mcp = FastMCP(
    f"AI Chatbot Reporting Tools ({DOMAIN or 'all'})",
    instructions=(
        "This is an internal reporting tool service. Do not infer financial values; "
        "use only explicitly enabled, validated report tools."
    ),
    host=os.getenv("MCP_HOST", "0.0.0.0"),
    port=int(os.getenv("MCP_PORT", "8001")),
)


def _enabled(domain_name: str) -> bool:
    """Whether this process serves a domain (no MCP_DOMAIN means all)."""
    return DOMAIN in ("", "all", domain_name)


_DOMAIN_APIS = {"finance": "account-transaction", "sales": "sales-register"}


def _error(message: str, error_code: str) -> dict[str, Any]:
    return {"error": message, "error_code": error_code}


def _validate_params(
    date_from: str | None, date_to: str | None, top_n: int
) -> dict[str, Any] | None:
    if not 1 <= top_n <= 20:
        return _error("top_n must be between 1 and 20", "validation")
    parsed: dict[str, datetime] = {}
    for name, value in (("date_from", date_from), ("date_to", date_to)):
        if value is None:
            continue
        try:
            parsed[name] = datetime.strptime(value, "%Y-%m-%d")
        except ValueError:
            return _error(f"{name} must be a YYYY-MM-DD date", "validation")
    if "date_from" in parsed and "date_to" in parsed and parsed["date_to"] < parsed["date_from"]:
        return _error("date_to must be on or after date_from", "validation")
    return None


async def _run_summary(
    summary_method: str,
    date_from: str | None,
    date_to: str | None,
    top_n: int,
    *,
    nepali_month: str | None = None,
    nepali_month_to: str | None = None,
    year: int | None = None,
) -> dict[str, Any]:
    if error := _validate_params(date_from, date_to, top_n):
        return error
    service: AccountingService = get_accounting_service()
    try:
        if summary_method == "sales":
            result = await service.sales_summary(
                date_from=datetime.strptime(date_from, "%Y-%m-%d").date() if date_from else None,
                date_to=datetime.strptime(date_to, "%Y-%m-%d").date() if date_to else None,
                top_n=top_n,
                nepali_month=nepali_month,
                nepali_month_to=nepali_month_to,
                year=year,
            )
        else:
            result = await service.account_summary(
                date_from=datetime.strptime(date_from, "%Y-%m-%d").date() if date_from else None,
                date_to=datetime.strptime(date_to, "%Y-%m-%d").date() if date_to else None,
                top_n=top_n,
            )
    except AccountingNotConfiguredError:
        return _error("accounting API is not configured", "not_configured")
    except AccountingUpstreamError:
        return _error("accounting API unavailable or returned invalid data", "upstream")
    return result.model_dump(mode="json")



def reporting_service_status() -> dict[str, str]:
    """Return MCP service availability without exposing environment details."""
    return {"status": "ok", "service": "mcp-reporting"}



async def get_sales_summary(
    date_from: str | None = None,
    date_to: str | None = None,
    top_n: int = 5,
    nepali_month: str | None = None,
    nepali_month_to: str | None = None,
    year: int | None = None,
) -> dict[str, Any]:
    """Get validated sales-register totals for a period.

    Returns total value/qty, distinct sales days, average daily sales,
    highest/lowest sales day, a daily series, a monthly series, and the full
    product/group breakdowns from the company sales register. Dates are
    ``YYYY-MM-DD``. For a Nepali month pass its Month_Name (e.g. "Shrawan")
    plus ``year``: the API's Month_Name is authoritative and the real AD span
    is resolved from the data - "Shrawan" is NOT "July". Use
    ``nepali_month_to`` for a range (e.g. Shrawan to Poush).
    """
    return await _run_summary(
        "sales",
        date_from,
        date_to,
        top_n,
        nepali_month=nepali_month,
        nepali_month_to=nepali_month_to,
        year=year,
    )



async def get_account_summary(
    date_from: str | None = None,
    date_to: str | None = None,
    top_n: int = 5,
) -> dict[str, Any]:
    """Get validated account totals, receivables, and payables for a date range.

    Returns debit/credit totals by type and account group plus top debtor and
    creditor ledger balances as calculated from the company account
    transactions. Dates are ``YYYY-MM-DD``; omit them for all data.
    """
    return await _run_summary("account", date_from, date_to, top_n)


def _tool_dates(
    date_from: str | None, date_to: str | None
) -> tuple[datetime.date | None, datetime.date | None]:
    return (
        datetime.strptime(date_from, "%Y-%m-%d").date() if date_from else None,
        datetime.strptime(date_to, "%Y-%m-%d").date() if date_to else None,
    )



async def query_sales_transactions(
    date_from: str | None = None,
    date_to: str | None = None,
    search: str | None = None,
    top_n: int = 5,
    limit: int = 20,
    nepali_month: str | None = None,
    nepali_month_to: str | None = None,
    year: int | None = None,
    min_daily_value: float | None = None,
    max_daily_value: float | None = None,
) -> dict[str, Any]:
    """Query sales-register rows by period and product/group text search.

    Aggregates the complete matching set (totals, daily, monthly, full
    product/group lists) and returns up to ``limit`` most recent sample rows.
    Pass ``nepali_month`` (Month_Name, e.g. "Shrawan") with ``year`` for
    Nepali months; ``nepali_month_to`` for a month range. ``min_daily_value``
    drops aggregated days whose revenue is below the threshold. Use for
    specific-product, specific-month or daily questions the summary cannot
    answer.
    """
    if error := _validate_params(date_from, date_to, top_n):
        return error
    if not 1 <= limit <= 100:
        return _error("limit must be between 1 and 100", "validation")
    service: AccountingService = get_accounting_service()
    start, end = _tool_dates(date_from, date_to)
    try:
        return await service.sales_query(
            date_from=start,
            date_to=end,
            search=search,
            top_n=top_n,
            limit=limit,
            nepali_month=nepali_month,
            nepali_month_to=nepali_month_to,
            year=year,
            min_daily_value=min_daily_value,
            max_daily_value=max_daily_value,
        )
    except AccountingNotConfiguredError:
        return _error("accounting API is not configured", "not_configured")
    except AccountingUpstreamError:
        return _error("accounting API unavailable or returned invalid data", "upstream")



async def query_account_transactions(
    date_from: str | None = None,
    date_to: str | None = None,
    search: str | None = None,
    account_group: str | None = None,
    account_type: str | None = None,
    source: str | None = None,
    top_n: int = 5,
    limit: int = 20,
) -> dict[str, Any]:
    """Query account-transaction rows by date, ledger text, group, type, or source.

    Aggregates the matching rows (totals, top ledgers by volume) and returns
    up to ``limit`` most recent matching sample rows. Use for questions about
    a specific party, ledger, group, or voucher type.
    """
    if error := _validate_params(date_from, date_to, top_n):
        return error
    if not 1 <= limit <= 100:
        return _error("limit must be between 1 and 100", "validation")
    service: AccountingService = get_accounting_service()
    start, end = _tool_dates(date_from, date_to)
    try:
        return await service.account_query(
            date_from=start,
            date_to=end,
            search=search,
            account_group=account_group,
            account_type=account_type,
            source=source,
            top_n=top_n,
            limit=limit,
        )
    except AccountingNotConfiguredError:
        return _error("accounting API is not configured", "not_configured")
    except AccountingUpstreamError:
        return _error("accounting API unavailable or returned invalid data", "upstream")



async def get_trial_balance(
    date_from: str | None = None,
    date_to: str | None = None,
    account_group: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Get a per-ledger trial balance for a date range or account group.

    Returns every ledger's total debit, total credit, net balance and side
    (debit/credit), plus aggregate debit/credit balance totals. Use when the
    user asks for a trial balance or ledger-wise closing balances.
    """
    if error := _validate_params(date_from, date_to, 5):
        return error
    if not 1 <= limit <= 1000:
        return _error("limit must be between 1 and 1000", "validation")
    service: AccountingService = get_accounting_service()
    start, end = _tool_dates(date_from, date_to)
    try:
        return await service.trial_balance(
            date_from=start, date_to=end, account_group=account_group, limit=limit
        )
    except AccountingNotConfiguredError:
        return _error("accounting API is not configured", "not_configured")
    except AccountingUpstreamError:
        return _error("accounting API unavailable or returned invalid data", "upstream")



async def test_accounting_connection(
    domain: str,
    database: str,
    api: Literal["account-transaction", "sales-register"],
) -> dict[str, Any]:
    """Test one accounting API endpoint for a domain/database pair.

    Builds the fixed powerbiapi HTTPS URL server-side, fetches it once, and
    returns record count, column names, date range, and up to three sample
    rows. Errors are reported without exposing the full URL.
    """
    try:
        clean_domain = normalize_domain(domain)
        clean_database = validate_database(database)
    except ValueError as exc:
        return _error(str(exc), "validation")
    if DOMAIN in _DOMAIN_APIS and api != _DOMAIN_APIS[DOMAIN]:
        return _error(f"{api} is not available on the {DOMAIN} server", "validation")
    sales_url, transaction_url = build_accounting_urls(clean_domain, clean_database)
    url = sales_url if api == "sales-register" else transaction_url
    service: AccountingService = get_accounting_service()
    try:
        result = await service.test_connection(url, kind=api)
    except AccountingUpstreamError:
        return _error(
            "could not connect to the accounting API. Check the domain and database name.",
            "upstream",
        )
    return {"success": True, **result}



def configure_accounting_connection(domain: str, database: str) -> dict[str, Any]:
    """Point this middleware at a company domain/database (this process only).

    Updates both accounting API URLs and clears cached datasets. To persist
    across restarts, set ``APP_ACCOUNTING_*_URL`` env vars instead.
    """
    try:
        clean_domain = normalize_domain(domain)
        clean_database = validate_database(database)
    except ValueError as exc:
        return _error(str(exc), "validation")
    sales_url, transaction_url = build_accounting_urls(clean_domain, clean_database)
    service: AccountingService = get_accounting_service()
    service.configure(
        sales_register_url=sales_url if _enabled("sales") else None,
        transaction_url=transaction_url if _enabled("finance") else None,
    )
    return service.connection_info()



def get_accounting_connection() -> dict[str, Any]:
    """Return the configured accounting connection status (no secrets)."""
    service: AccountingService = get_accounting_service()
    return service.connection_info()


def convert_nepali_date(
    value: str, direction: Literal["bs_to_ad", "ad_to_bs"] = "bs_to_ad"
) -> dict[str, Any]:
    """Convert a date between Bikram Sambat (BS) and Gregorian (AD).

    ``value`` is YYYY-MM-DD. For display and validation only: report
    filtering uses the accounting API's own Nepali Month_Name/Vmiti fields.
    """
    try:
        if direction == "bs_to_ad":
            return {
                "direction": direction,
                "bs": value.strip(),
                "ad": bs_to_ad(value).isoformat(),
            }
        from datetime import date as _date

        ad = _date.fromisoformat(value.strip())
        return {"direction": direction, "ad": ad.isoformat(), "bs": ad_to_bs(ad)}
    except (NepaliDateError, ValueError) as exc:
        return _error(str(exc), "validation")


async def get_general_ledger(
    ledger: str = "",
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Get a General Ledger statement.

    For a named account: opening balance, every transaction in the period
    (date, voucher, source, debit, credit, running balance), closing balance
    and the balance side. Omit ``ledger`` for the all-accounts summary
    (opening/period/closing per account, no running rows). Narration is not
    provided by the accounting API and is reported as a missing field. Use
    this for "general ledger", "ledger statement" or "khata"; never answer
    those with the trial balance.
    """
    if error := _validate_params(date_from, date_to, 5):
        return error
    if not 1 <= limit <= 1000:
        return _error("limit must be between 1 and 1000", "validation")
    service: AccountingService = get_accounting_service()
    start, end = _tool_dates(date_from, date_to)
    try:
        return await service.general_ledger(
            ledger=ledger, date_from=start, date_to=end, limit=limit
        )
    except AccountingNotConfiguredError:
        return _error("accounting API is not configured", "not_configured")
    except AccountingUpstreamError:
        return _error("accounting API unavailable or returned invalid data", "upstream")


_FINANCE_TOOLS = (
    get_account_summary,
    query_account_transactions,
    get_trial_balance,
    get_general_ledger,
)
_SALES_TOOLS = (get_sales_summary, query_sales_transactions)


def register_tools() -> list[str]:
    """Register this process's domain tools and return their names.

    Management/status tools are always present. Finance tools come from the
    account-transaction API and sales tools from the sales-register API;
    purchase, inventory and tax have no upstream API yet, so their servers
    expose only the status/connection tools until real APIs exist.
    """
    registered: list[str] = []

    def register(tool: Any) -> None:
        mcp.tool()(tool)
        registered.append(tool.__name__)

    register(reporting_service_status)
    register(test_accounting_connection)
    register(configure_accounting_connection)
    register(get_accounting_connection)
    register(convert_nepali_date)
    for tool_domain, tools in (("finance", _FINANCE_TOOLS), ("sales", _SALES_TOOLS)):
        if _enabled(tool_domain):
            for tool in tools:
                register(tool)
    return registered


REGISTERED_TOOL_NAMES = register_tools()

if __name__ == "__main__":
    mcp.run(transport="streamable-http")
