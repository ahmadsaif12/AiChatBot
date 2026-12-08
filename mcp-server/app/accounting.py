"""Accounting API integration and validated reporting calculations.

This MCP server is the middleware between report consumers (the backend and
approved MCP clients) and the company accounting APIs. It is the only
component that talks to those upstreams: it fetches them server-side, maps
fields onto normalized rows with ``Decimal`` amounts, caches the parsed
dataset briefly in-process, and produces deterministic summaries for its
tools. Financial values are never taken from a model, a frontend constant,
or raw unvalidated payloads: every figure is computed here from parsed rows.

Verified upstream contract (2026-12-07): both endpoints return an envelope
``{"MESSAGE": str, "STATUS_CODE": 200, "data": [...]}``. The sales register
carries product-wise rows dated ``DD/MM/YYYY``; account transactions carry
ledger rows dated ISO ``YYYY-MM-DDTHH:MM:SS`` (opening rows may have no date).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import structlog
from pydantic import BaseModel

log = structlog.get_logger(__name__)

CALCULATION_VERSION = "accounting-v1"
_CENT = Decimal("0.01")

_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$")
_DATABASE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


@lru_cache
def _root_env_values() -> dict[str, str]:
    """Best-effort KEY=VALUE pairs from the repository-root .env (local dev).

    In Docker the same values arrive as real environment variables and take
    precedence; this fallback only matters for ``make dev-mcp`` on the host.
    """
    root_env = Path(__file__).resolve().parents[2] / ".env"
    values: dict[str, str] = {}
    try:
        lines = root_env.read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _env_first(*names: str) -> str | None:
    """First non-empty value from the process env, then the root .env file."""
    file_values = _root_env_values()
    for name in names:
        value = os.getenv(name) or file_values.get(name)
        if value:
            return value
    return None


def _env_float(*names: str, default: float) -> float:
    raw = _env_first(*names)
    try:
        return float(raw) if raw is not None else default
    except ValueError:
        return default


def _env_int(*names: str, default: int) -> int:
    raw = _env_first(*names)
    try:
        return int(raw) if raw is not None else default
    except ValueError:
        return default


def normalize_domain(raw: str) -> str:
    """Reduce user input (domain, subdomain, or pasted URL) to a bare domain."""
    value = raw.strip().lower()
    value = re.sub(r"^https?://", "", value)
    value = value.split("/")[0].split(":")[0].split("?")[0]
    value = value.removeprefix("powerbiapi.")
    value = value.removeprefix("www.")
    if not _DOMAIN_RE.match(value):
        raise ValueError("invalid domain name")
    return value


def validate_database(raw: str) -> str:
    value = raw.strip()
    if not _DATABASE_RE.match(value):
        raise ValueError("invalid database name")
    return value


def build_accounting_urls(domain: str, database: str) -> tuple[str, str]:
    """Build the (sales-register, account-transaction) URLs for a company."""
    host = f"powerbiapi.{domain}"
    sales_url = (
        f"https://{host}/api/MasterList/DatewiseMonthlySalesRegister?dbname={database}&Glcode="
    )
    transaction_url = f"https://{host}/api/MasterList/AccountTransaction?dbname={database}"
    return sales_url, transaction_url


class AccountingNotConfiguredError(RuntimeError):
    """Raised when the accounting API URL for a report is not configured."""


class AccountingUpstreamError(RuntimeError):
    """Raised when the accounting API is unreachable or returns invalid data."""


@dataclass(frozen=True, slots=True)
class SalesRegisterRow:
    """One normalized product-wise sales-register row."""

    date: date
    nepali_miti: str
    nepali_month: str
    product_code: str
    product_description: str
    group_code: str
    group_description: str
    qty: Decimal
    value: Decimal


@dataclass(frozen=True, slots=True)
class AccountTransactionRow:
    """One normalized ledger transaction row."""

    date: date | None
    nepali_miti: str
    nepali_month: str
    voucher_number: str
    source: str
    category: str
    account_group: str
    type: str
    code: str
    ledger: str
    debit: Decimal
    credit: Decimal


def _decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _text(row: dict[str, Any], key: str) -> str:
    value = row.get(key)
    return str(value).strip() if value is not None else ""


def _parse_sales_date(value: Any) -> date | None:
    try:
        return datetime.strptime(str(value).strip(), "%d/%m/%Y").date()
    except (TypeError, ValueError):
        return None


def _parse_account_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    text = str(value).strip()
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        return None


def _money(value: Decimal) -> float:
    return float(value.quantize(_CENT, rounding=ROUND_HALF_UP))


def _extract_data_list(payload: Any) -> list[Any]:
    if not isinstance(payload, dict):
        raise AccountingUpstreamError("accounting API returned an invalid response")
    if payload.get("STATUS_CODE") not in (None, 200):
        raise AccountingUpstreamError("accounting API returned an error response")
    data = payload.get("data")
    if not isinstance(data, list):
        raise AccountingUpstreamError("accounting API returned an invalid response")
    return data


def parse_sales_register(payload: Any) -> tuple[list[SalesRegisterRow], int]:
    """Map the sales-register envelope onto normalized rows.

    Rows with an unparseable date or amount are skipped and counted; the
    caller surfaces the count so data quality problems stay visible.
    """
    rows: list[SalesRegisterRow] = []
    skipped = 0
    for raw in _extract_data_list(payload):
        if not isinstance(raw, dict):
            skipped += 1
            continue
        parsed_date = _parse_sales_date(raw.get("Date"))
        qty = _decimal(raw.get("Qty"))
        value = _decimal(raw.get("Value"))
        if parsed_date is None or qty is None or value is None:
            skipped += 1
            continue
        rows.append(
            SalesRegisterRow(
                date=parsed_date,
                nepali_miti=_text(raw, "Vmiti"),
                nepali_month=_text(raw, "Month_Name"),
                product_code=_text(raw, "Pshortname"),
                product_description=_text(raw, "Pdesc"),
                group_code=_text(raw, "Grpshortname"),
                group_description=_text(raw, "Grpdesc"),
                qty=qty,
                value=value,
            )
        )
    return rows, skipped


def parse_account_transactions(payload: Any) -> tuple[list[AccountTransactionRow], int]:
    """Map the account-transaction envelope onto normalized rows.

    Note the upstream field really is spelled ``Catagory``. Undated rows
    (e.g. opening balances) are kept with ``date=None``; they count toward
    all-time totals and are excluded only when a date filter is applied.
    """
    rows: list[AccountTransactionRow] = []
    skipped = 0
    for raw in _extract_data_list(payload):
        if not isinstance(raw, dict):
            skipped += 1
            continue
        debit = _decimal(raw.get("Debit Amount"))
        credit = _decimal(raw.get("Credit Amount"))
        if debit is None or credit is None:
            skipped += 1
            continue
        rows.append(
            AccountTransactionRow(
                date=_parse_account_date(raw.get("Date")),
                nepali_miti=_text(raw, "Nepali Miti"),
                nepali_month=_text(raw, "Nepali Month"),
                voucher_number=_text(raw, "Voucher Number"),
                source=_text(raw, "Source"),
                category=_text(raw, "Catagory"),
                account_group=_text(raw, "Account Group"),
                type=_text(raw, "Type"),
                code=_text(raw, "Code"),
                ledger=_text(raw, "Ledger"),
                debit=debit,
                credit=credit,
            )
        )
    return rows, skipped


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


def _in_range(day: date | None, date_from: date | None, date_to: date | None) -> bool:
    if date_from is None and date_to is None:
        return True
    if day is None:
        return False
    if date_from is not None and day < date_from:
        return False
    return date_to is None or day <= date_to


def build_sales_summary(
    rows: list[SalesRegisterRow],
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    top_n: int = 5,
) -> dict[str, Any]:
    """Compute sales totals, monthly series, and product/group breakdowns."""
    filtered = [r for r in rows if _in_range(r.date, date_from, date_to)]

    monthly: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"value": Decimal(0), "qty": Decimal(0), "rows": 0}
    )
    products: dict[tuple[str, str], dict[str, Decimal]] = defaultdict(
        lambda: {"value": Decimal(0), "qty": Decimal(0)}
    )
    groups: dict[tuple[str, str], dict[str, Decimal]] = defaultdict(
        lambda: {"value": Decimal(0), "qty": Decimal(0)}
    )
    total_value = Decimal(0)
    total_qty = Decimal(0)
    for row in filtered:
        total_value += row.value
        total_qty += row.qty
        month = monthly[row.date.strftime("%Y-%m")]
        month["value"] += row.value
        month["qty"] += row.qty
        month["rows"] += 1
        product = products[(row.product_code, row.product_description)]
        product["value"] += row.value
        product["qty"] += row.qty
        group = groups[(row.group_code, row.group_description)]
        group["value"] += row.value
        group["qty"] += row.qty

    def breakdown(
        aggregated: dict[tuple[str, str], dict[str, Decimal]],
    ) -> list[SalesBreakdownEntry]:
        ordered = sorted(aggregated.items(), key=lambda item: item[1]["value"], reverse=True)
        return [
            SalesBreakdownEntry(
                code=code,
                description=description,
                value=_money(values["value"]),
                qty=_money(values["qty"]),
            )
            for (code, description), values in ordered[:top_n]
        ]

    return {
        "period_start": min((r.date for r in filtered), default=None),
        "period_end": max((r.date for r in filtered), default=None),
        "row_count": len(filtered),
        "total_value": _money(total_value),
        "total_qty": _money(total_qty),
        "monthly": [
            MonthlySalesTotal(
                month=month,
                value=_money(values["value"]),
                qty=_money(values["qty"]),
                rows=values["rows"],
            )
            for month, values in sorted(monthly.items())
        ],
        "top_products": breakdown(products),
        "top_groups": breakdown(groups),
    }


def _ledger_balances(
    rows: list[AccountTransactionRow], account_group: str
) -> dict[tuple[str, str], dict[str, Decimal]]:
    balances: dict[tuple[str, str], dict[str, Decimal]] = defaultdict(
        lambda: {"debit": Decimal(0), "credit": Decimal(0)}
    )
    for row in rows:
        if row.account_group != account_group:
            continue
        entry = balances[(row.code, row.ledger)]
        entry["debit"] += row.debit
        entry["credit"] += row.credit
    return balances


def build_account_summary(
    rows: list[AccountTransactionRow],
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    top_n: int = 5,
) -> dict[str, Any]:
    """Compute debit/credit totals and debtor/creditor ledger balances.

    Receivables are ledgers in the ``SUNDRY DEBTORS`` group whose net debit
    (debit minus credit) is positive; payables mirror this for
    ``SUNDRY CREDITORS`` with net credit. Classification uses the source
    ``Account Group``/``Type`` values as-is — no accounting rule is invented.
    """
    filtered = [r for r in rows if _in_range(r.date, date_from, date_to)]

    by_type: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"debit": Decimal(0), "credit": Decimal(0), "rows": 0}
    )
    by_group: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"debit": Decimal(0), "credit": Decimal(0), "rows": 0}
    )
    total_debit = Decimal(0)
    total_credit = Decimal(0)
    for row in filtered:
        total_debit += row.debit
        total_credit += row.credit
        for aggregate, key in ((by_type, row.type), (by_group, row.account_group)):
            entry = aggregate[key]
            entry["debit"] += row.debit
            entry["credit"] += row.credit
            entry["rows"] += 1

    debtor_totals = _ledger_balances(filtered, "SUNDRY DEBTORS")
    creditor_totals = _ledger_balances(filtered, "SUNDRY CREDITORS")

    def balances(
        totals: dict[tuple[str, str], dict[str, Decimal]], *, debtor_side: bool
    ) -> list[tuple[Decimal, LedgerBalance]]:
        result: list[tuple[Decimal, LedgerBalance]] = []
        for (code, ledger), values in totals.items():
            if debtor_side:
                balance = values["debit"] - values["credit"]
            else:
                balance = values["credit"] - values["debit"]
            if balance <= 0:
                continue
            result.append(
                (
                    balance,
                    LedgerBalance(
                        code=code,
                        ledger=ledger,
                        debit=_money(values["debit"]),
                        credit=_money(values["credit"]),
                        balance=_money(balance),
                    ),
                )
            )
        return sorted(result, key=lambda item: item[0], reverse=True)

    debtor_balances = balances(debtor_totals, debtor_side=True)
    creditor_balances = balances(creditor_totals, debtor_side=False)

    return {
        "row_count": len(filtered),
        "total_debit": _money(total_debit),
        "total_credit": _money(total_credit),
        "totals_by_type": [
            TypeTotal(
                type=name,
                debit=_money(values["debit"]),
                credit=_money(values["credit"]),
                net_debit_minus_credit=_money(values["debit"] - values["credit"]),
                rows=values["rows"],
            )
            for name, values in sorted(by_type.items())
        ],
        "totals_by_account_group": [
            AccountGroupTotal(
                account_group=name,
                debit=_money(values["debit"]),
                credit=_money(values["credit"]),
                net_debit_minus_credit=_money(values["debit"] - values["credit"]),
                rows=values["rows"],
            )
            for name, values in sorted(by_group.items())
        ],
        "total_receivables": _money(sum((b for b, _ in debtor_balances), Decimal(0))),
        "total_payables": _money(sum((b for b, _ in creditor_balances), Decimal(0))),
        "top_debtors": [entry for _, entry in debtor_balances[:top_n]],
        "top_creditors": [entry for _, entry in creditor_balances[:top_n]],
    }


def _row_to_dict(row: Any) -> dict[str, Any]:
    converted: dict[str, Any] = {}
    for key, value in asdict(row).items():
        if isinstance(value, Decimal):
            converted[key] = _money(value)
        elif isinstance(value, date):
            converted[key] = value.isoformat()
        else:
            converted[key] = value
    return converted


def build_sales_query(
    rows: list[SalesRegisterRow],
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    search: str | None = None,
    top_n: int = 5,
    limit: int = 20,
) -> dict[str, Any]:
    """Filter sales rows by date/text and aggregate the matches."""
    term = search.strip().lower() if search else ""
    filtered = [
        row
        for row in rows
        if _in_range(row.date, date_from, date_to)
        and (
            not term
            or term
            in f"{row.product_code} {row.product_description} "
            f"{row.group_code} {row.group_description}".lower()
        )
    ]
    summary = build_sales_summary(filtered, top_n=top_n)
    ordered = sorted(filtered, key=lambda row: row.date, reverse=True)
    return {
        "search": search,
        "row_count": summary["row_count"],
        "total_value": summary["total_value"],
        "total_qty": summary["total_qty"],
        "period_start": summary["period_start"].isoformat() if summary["period_start"] else None,
        "period_end": summary["period_end"].isoformat() if summary["period_end"] else None,
        "monthly": [entry.model_dump(mode="json") for entry in summary["monthly"]],
        "top_products": [entry.model_dump(mode="json") for entry in summary["top_products"]],
        "top_groups": [entry.model_dump(mode="json") for entry in summary["top_groups"]],
        "sample_rows": [_row_to_dict(row) for row in ordered[:limit]],
    }


def build_account_query(
    rows: list[AccountTransactionRow],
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
    """Filter account rows by date/group/type/source/text and aggregate."""
    term = search.strip().lower() if search else ""

    def matches(row: AccountTransactionRow) -> bool:
        if not _in_range(row.date, date_from, date_to):
            return False
        if account_group and row.account_group.upper() != account_group.upper():
            return False
        if account_type and row.type.upper() != account_type.upper():
            return False
        if source and row.source.upper() != source.upper():
            return False
        return not term or term in f"{row.code} {row.ledger}".lower()

    filtered = [row for row in rows if matches(row)]
    summary = build_account_summary(filtered, top_n=top_n)

    ledger_volume: dict[tuple[str, str], dict[str, Decimal]] = defaultdict(
        lambda: {"debit": Decimal(0), "credit": Decimal(0)}
    )
    for row in filtered:
        entry = ledger_volume[(row.code, row.ledger)]
        entry["debit"] += row.debit
        entry["credit"] += row.credit
    top_ledgers = [
        {
            "code": code,
            "ledger": ledger,
            "debit": _money(values["debit"]),
            "credit": _money(values["credit"]),
            "net_debit_minus_credit": _money(values["debit"] - values["credit"]),
            "volume": _money(values["debit"] + values["credit"]),
        }
        for (code, ledger), values in sorted(
            ledger_volume.items(),
            key=lambda item: item[1]["debit"] + item[1]["credit"],
            reverse=True,
        )[:top_n]
    ]

    ordered = sorted(
        filtered, key=lambda row: (row.date is not None, row.date or date.min), reverse=True
    )
    return {
        "search": search,
        "account_group": account_group,
        "account_type": account_type,
        "source": source,
        "row_count": summary["row_count"],
        "total_debit": summary["total_debit"],
        "total_credit": summary["total_credit"],
        "net_debit_minus_credit": _money(
            Decimal(str(summary["total_debit"])) - Decimal(str(summary["total_credit"]))
        ),
        "total_receivables": summary["total_receivables"],
        "total_payables": summary["total_payables"],
        "top_ledgers": top_ledgers,
        "sample_rows": [_row_to_dict(row) for row in ordered[:limit]],
    }


def build_trial_balance(
    rows: list[AccountTransactionRow],
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    account_group: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Per-ledger debit/credit totals forming a trial balance."""
    filtered = [
        row
        for row in rows
        if _in_range(row.date, date_from, date_to)
        and (not account_group or row.account_group.upper() == account_group.upper())
    ]
    ledgers: dict[tuple[str, str, str, str], dict[str, Decimal]] = defaultdict(
        lambda: {"debit": Decimal(0), "credit": Decimal(0)}
    )
    for row in filtered:
        entry = ledgers[(row.code, row.ledger, row.account_group, row.type)]
        entry["debit"] += row.debit
        entry["credit"] += row.credit

    entries: list[dict[str, Any]] = []
    total_debit_balances = Decimal(0)
    total_credit_balances = Decimal(0)
    for (code, ledger, group, row_type), values in sorted(ledgers.items(), key=lambda i: i[0][1]):
        net = values["debit"] - values["credit"]
        if net > 0:
            total_debit_balances += net
            side = "debit"
        elif net < 0:
            total_credit_balances += -net
            side = "credit"
        else:
            side = "nil"
        entries.append(
            {
                "code": code,
                "ledger": ledger,
                "account_group": group,
                "type": row_type,
                "debit": _money(values["debit"]),
                "credit": _money(values["credit"]),
                "net_debit_minus_credit": _money(net),
                "balance_side": side,
            }
        )

    return {
        "row_count": len(filtered),
        "ledger_count": len(entries),
        "total_debit_balances": _money(total_debit_balances),
        "total_credit_balances": _money(total_credit_balances),
        "entries": entries[:limit],
        "entries_truncated": len(entries) > limit,
    }


@dataclass
class _CachedDataset:
    rows: list[Any]
    skipped: int
    fetched_at: datetime
    expires_at: float


class AccountingService:
    """Fetches, parses, caches, and summarizes the accounting datasets.

    A single instance is shared process-wide (see ``get_accounting_service``)
    so the in-process dataset cache survives across requests. The cache
    lifetime reuses ``report_cache_ttl_seconds``.
    """

    def __init__(
        self,
        *,
        sales_register_url: str | None,
        transaction_url: str | None,
        timeout_seconds: float = 30.0,
        cache_ttl_seconds: int = 300,
        max_response_bytes: int = 64 * 1024 * 1024,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._sales_register_url = sales_register_url
        self._transaction_url = transaction_url
        self._timeout_seconds = timeout_seconds
        self._cache_ttl_seconds = cache_ttl_seconds
        self._max_response_bytes = max_response_bytes
        self._transport = transport
        self._sales_cache: _CachedDataset | None = None
        self._transaction_cache: _CachedDataset | None = None
        self._sales_refreshing = False
        self._transaction_refreshing = False
        self._lock = asyncio.Lock()

    @property
    def sales_register_url(self) -> str | None:
        return self._sales_register_url

    @property
    def transaction_url(self) -> str | None:
        return self._transaction_url

    def configure(
        self, *, sales_register_url: str | None = None, transaction_url: str | None = None
    ) -> None:
        """Point the service at a new company connection and drop cached data.

        Only the URLs given are changed, so a sales-only or finance-only MCP
        process can never pick up the other API.
        """
        if sales_register_url is not None:
            self._sales_register_url = sales_register_url
            self._sales_cache = None
        if transaction_url is not None:
            self._transaction_url = transaction_url
            self._transaction_cache = None

    def connection_info(self) -> dict[str, Any]:
        """Describe the configured connection without exposing full URLs."""

        def parse(url: str | None) -> tuple[str | None, str | None]:
            if not url:
                return None, None
            parsed = urlparse(url)
            host = parsed.hostname or ""
            domain = host.removeprefix("powerbiapi.")
            databases = parse_qs(parsed.query).get("dbname", [])
            return domain or None, databases[0] if databases else None

        domain, database = parse(self._transaction_url)
        sales_domain, sales_database = parse(self._sales_register_url)
        return {
            "configured": bool(self._transaction_url and self._sales_register_url),
            "domain": domain or sales_domain,
            "database": database or sales_database,
            "sales_register_configured": bool(self._sales_register_url),
            "transaction_configured": bool(self._transaction_url),
        }

    @classmethod
    def from_env(cls) -> AccountingService:
        # A domain-scoped MCP process reads only its own API URL, even when
        # the shared .env file contains both.
        domain = os.getenv("MCP_DOMAIN", "").strip().lower()

        def serves(name: str) -> bool:
            return domain in ("", "all", name)

        return cls(
            sales_register_url=_env_first(
                "APP_ACCOUNTING_SALES_REGISTER_URL", "ACCOUNTING_SALES_REGISTER_URL"
            )
            if serves("sales")
            else None,
            transaction_url=_env_first(
                "APP_ACCOUNTING_TRANSACTION_URL", "ACCOUNTING_TRANSACTION_URL"
            )
            if serves("finance")
            else None,
            timeout_seconds=_env_float(
                "APP_ACCOUNTING_TIMEOUT_SECONDS", "REPORTING_TIMEOUT_SECONDS", default=30.0
            ),
            cache_ttl_seconds=_env_int(
                "APP_REPORT_CACHE_TTL_SECONDS", "REPORTING_CACHE_TTL_SECONDS", default=1800
            ),
            max_response_bytes=_env_int(
                "APP_ACCOUNTING_MAX_RESPONSE_BYTES", default=64 * 1024 * 1024
            ),
        )

    async def _fetch_json(self, url: str) -> Any:
        try:
            async with (
                httpx.AsyncClient(
                    timeout=self._timeout_seconds,
                    transport=self._transport,
                    follow_redirects=False,
                ) as client,
                client.stream("GET", url) as response,
            ):
                if response.status_code != 200:
                    raise AccountingUpstreamError(
                        f"accounting API returned HTTP {response.status_code}"
                    )
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > self._max_response_bytes:
                        raise AccountingUpstreamError(
                            "accounting API response exceeds the size limit"
                        )
        except httpx.HTTPError as exc:
            raise AccountingUpstreamError("accounting API request failed") from exc
        try:
            return json.loads(bytes(body))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise AccountingUpstreamError("accounting API returned invalid JSON") from exc

    async def _refresh_sales(self) -> None:
        url = self._sales_register_url
        try:
            if not url:
                return
            payload = await self._fetch_json(url)
            rows, skipped = parse_sales_register(payload)
            if self._sales_register_url == url:
                self._sales_cache = _CachedDataset(
                    rows=rows,
                    skipped=skipped,
                    fetched_at=datetime.now(UTC),
                    expires_at=time.monotonic() + self._cache_ttl_seconds,
                )
                log.info("sales_register_refreshed", rows=len(rows), skipped=skipped)
        except AccountingUpstreamError:
            log.warning("sales_register_refresh_failed")
        finally:
            self._sales_refreshing = False

    async def _refresh_transactions(self) -> None:
        url = self._transaction_url
        try:
            if not url:
                return
            payload = await self._fetch_json(url)
            rows, skipped = parse_account_transactions(payload)
            if self._transaction_url == url:
                self._transaction_cache = _CachedDataset(
                    rows=rows,
                    skipped=skipped,
                    fetched_at=datetime.now(UTC),
                    expires_at=time.monotonic() + self._cache_ttl_seconds,
                )
                log.info("account_transactions_refreshed", rows=len(rows), skipped=skipped)
        except AccountingUpstreamError:
            log.warning("account_transactions_refresh_failed")
        finally:
            self._transaction_refreshing = False

    async def _sales_dataset(self) -> tuple[_CachedDataset, bool]:
        cache = self._sales_cache
        if cache is not None:
            if time.monotonic() >= cache.expires_at and not self._sales_refreshing:
                # Stale-while-revalidate: serve current data now (the upstream
                # can take many seconds) and refresh in the background.
                self._sales_refreshing = True
                asyncio.create_task(self._refresh_sales())
            return cache, True
        if not self._sales_register_url:
            raise AccountingNotConfiguredError("sales register API is not configured")
        async with self._lock:
            if self._sales_cache is not None:
                return self._sales_cache, True
            payload = await self._fetch_json(self._sales_register_url)
            rows, skipped = parse_sales_register(payload)
            dataset = _CachedDataset(
                rows=rows,
                skipped=skipped,
                fetched_at=datetime.now(UTC),
                expires_at=time.monotonic() + self._cache_ttl_seconds,
            )
            self._sales_cache = dataset
            log.info("sales_register_fetched", rows=len(rows), skipped=skipped)
            return dataset, False

    async def _transaction_dataset(self) -> tuple[_CachedDataset, bool]:
        cache = self._transaction_cache
        if cache is not None:
            if time.monotonic() >= cache.expires_at and not self._transaction_refreshing:
                self._transaction_refreshing = True
                asyncio.create_task(self._refresh_transactions())
            return cache, True
        if not self._transaction_url:
            raise AccountingNotConfiguredError("account transaction API is not configured")
        async with self._lock:
            if self._transaction_cache is not None:
                return self._transaction_cache, True
            payload = await self._fetch_json(self._transaction_url)
            rows, skipped = parse_account_transactions(payload)
            dataset = _CachedDataset(
                rows=rows,
                skipped=skipped,
                fetched_at=datetime.now(UTC),
                expires_at=time.monotonic() + self._cache_ttl_seconds,
            )
            self._transaction_cache = dataset
            log.info("account_transactions_fetched", rows=len(rows), skipped=skipped)
            return dataset, False

    async def test_connection(self, url: str, *, kind: str) -> dict[str, Any]:
        """Fetch one API once and describe it (count, columns, range, samples)."""
        payload = await self._fetch_json(url)
        raw_rows = _extract_data_list(payload)
        if kind == "sales-register":
            rows, _skipped = parse_sales_register(payload)
            dates = [row.date for row in rows]
        else:
            rows, _skipped = parse_account_transactions(payload)
            dates = [row.date for row in rows if row.date is not None]

        def sample_value(value: Any) -> Any:
            if isinstance(value, Decimal):
                return _money(value)
            if isinstance(value, date):
                return value.isoformat()
            return value

        sample_rows = [
            {key: sample_value(value) for key, value in asdict(row).items()} for row in rows[:3]
        ]
        columns = list(raw_rows[0].keys()) if raw_rows and isinstance(raw_rows[0], dict) else []
        return {
            "status_code": 200,
            "record_count": len(raw_rows),
            "columns": columns,
            "date_min": min(dates).isoformat() if dates else None,
            "date_max": max(dates).isoformat() if dates else None,
            "sample_rows": sample_rows,
        }

    async def sales_summary(
        self,
        *,
        date_from: date | None = None,
        date_to: date | None = None,
        top_n: int = 5,
    ) -> SalesSummaryResponse:
        dataset, cached = await self._sales_dataset()
        summary = build_sales_summary(
            dataset.rows, date_from=date_from, date_to=date_to, top_n=top_n
        )
        return SalesSummaryResponse(
            source="accounting-sales-register",
            calculation_version=CALCULATION_VERSION,
            generated_at=datetime.now(UTC),
            fetched_at=dataset.fetched_at,
            cached=cached,
            date_from=date_from,
            date_to=date_to,
            source_row_count=len(dataset.rows),
            skipped_rows=dataset.skipped,
            **summary,
        )

    async def account_summary(
        self,
        *,
        date_from: date | None = None,
        date_to: date | None = None,
        top_n: int = 5,
    ) -> AccountSummaryResponse:
        dataset, cached = await self._transaction_dataset()
        summary = build_account_summary(
            dataset.rows, date_from=date_from, date_to=date_to, top_n=top_n
        )
        return AccountSummaryResponse(
            source="accounting-transactions",
            calculation_version=CALCULATION_VERSION,
            generated_at=datetime.now(UTC),
            fetched_at=dataset.fetched_at,
            cached=cached,
            date_from=date_from,
            date_to=date_to,
            source_row_count=len(dataset.rows),
            skipped_rows=dataset.skipped,
            **summary,
        )

    async def trial_balance(
        self,
        *,
        date_from: date | None = None,
        date_to: date | None = None,
        account_group: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        dataset, _cached = await self._transaction_dataset()
        result = build_trial_balance(
            dataset.rows,
            date_from=date_from,
            date_to=date_to,
            account_group=account_group,
            limit=limit,
        )
        result["source_row_count"] = len(dataset.rows)
        result["skipped_rows"] = dataset.skipped
        return result

    async def sales_query(
        self,
        *,
        date_from: date | None = None,
        date_to: date | None = None,
        search: str | None = None,
        top_n: int = 5,
        limit: int = 20,
    ) -> dict[str, Any]:
        dataset, _cached = await self._sales_dataset()
        result = build_sales_query(
            dataset.rows,
            date_from=date_from,
            date_to=date_to,
            search=search,
            top_n=top_n,
            limit=limit,
        )
        result["source_row_count"] = len(dataset.rows)
        result["skipped_rows"] = dataset.skipped
        return result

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
        dataset, _cached = await self._transaction_dataset()
        result = build_account_query(
            dataset.rows,
            date_from=date_from,
            date_to=date_to,
            search=search,
            account_group=account_group,
            account_type=account_type,
            source=source,
            top_n=top_n,
            limit=limit,
        )
        result["source_row_count"] = len(dataset.rows)
        result["skipped_rows"] = dataset.skipped
        return result


@lru_cache
def get_accounting_service() -> AccountingService:
    """Return the process-wide accounting service (shared dataset cache)."""
    return AccountingService.from_env()
