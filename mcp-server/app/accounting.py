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
from collections.abc import Mapping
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


def _normalize_text(value: str) -> str:
    """Case-insensitive, whitespace-collapsed form for name/code matching."""
    return " ".join(value.lower().split())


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


def _in_range(day: date | None, date_from: date | None, date_to: date | None) -> bool:
    if date_from is None and date_to is None:
        return True
    if day is None:
        return False
    if date_from is not None and day < date_from:
        return False
    return date_to is None or day <= date_to


NEPALI_MONTH_ORDER = (
    "Baisakh",
    "Jestha",
    "Ashadh",
    "Shrawan",
    "Bhadra",
    "Ashwin",
    "Kartik",
    "Mangsir",
    "Poush",
    "Magh",
    "Falgun",
    "Chaitra",
)

# Common English transliterations, including the API's own spellings.
_NEPALI_MONTH_ALIASES = {
    "baisakh": "Baisakh",
    "baishakh": "Baisakh",
    "baisak": "Baisakh",
    "baishak": "Baisakh",
    "jestha": "Jestha",
    "jetha": "Jestha",
    "jesth": "Jestha",
    "ashadh": "Ashadh",
    "asadh": "Ashadh",
    "ashad": "Ashadh",
    "asar": "Ashadh",
    "shrawan": "Shrawan",
    "shravan": "Shrawan",
    "sawan": "Shrawan",
    "saun": "Shrawan",
    "bhadra": "Bhadra",
    "bhadau": "Bhadra",
    "bhada": "Bhadra",
    "ashwin": "Ashwin",
    "aswin": "Ashwin",
    "asoj": "Ashwin",
    "kartik": "Kartik",
    "kattik": "Kartik",
    "mangsir": "Mangsir",
    "mansir": "Mangsir",
    "marga": "Mangsir",
    "poush": "Poush",
    "pous": "Poush",
    "pus": "Poush",
    "magh": "Magh",
    "falgun": "Falgun",
    "fagun": "Falgun",
    "phalgun": "Falgun",
    "chaitra": "Chaitra",
    "chait": "Chaitra",
}


def canonical_nepali_month(name: str) -> str | None:
    """Map a user-supplied Nepali month name to its canonical spelling."""
    key = _normalize_text(name)
    if not key:
        return None
    if key in _NEPALI_MONTH_ALIASES:
        return _NEPALI_MONTH_ALIASES[key]
    return next((month for month in NEPALI_MONTH_ORDER if month.lower() == key), None)


def _month_key(name: str) -> str:
    canonical = canonical_nepali_month(name)
    return canonical.lower() if canonical else _normalize_text(name)


def _same_month(left: str, right: str) -> bool:
    """Spelling-tolerant Nepali month equality (e.g. Baisakh/Baishakh)."""
    left_key = _month_key(left)
    right_key = _month_key(right)
    if not left_key or not right_key:
        return False
    if left_key == right_key:
        return True
    # Unknown transliteration: accept a shared 4-letter stem.
    return (
        len(left_key) >= 4
        and len(right_key) >= 4
        and left_key[:4] == right_key[:4]
    )


def _nepali_year(miti: str) -> int | None:
    match = re.search(r"/(\d{4})\s*$", miti or "")
    return int(match.group(1)) if match else None


def _nepali_day(miti: str) -> int | None:
    match = re.match(r"^\s*(\d{1,2})/", miti or "")
    return int(match.group(1)) if match else None


def resolve_nepali_month(
    rows: list[SalesRegisterRow], month_name: str, year: int | None
) -> dict[str, Any] | None:
    """Resolve one ``Month_Name`` occurrence to its actual AD date span.

    ``Month_Name`` from the API is authoritative. The dataset contains the
    same Nepali month in several years, so ``year`` selects the occurrence:
    a value >= 2000 present as a Vmiti year is treated as a Nepali year,
    anything else as a Gregorian year matched by date overlap. The span
    comes from the real ``Date`` values - never from a calendar guess such
    as "Shrawan = July".
    """
    matching_names = {
        row.nepali_month.strip()
        for row in rows
        if row.nepali_month.strip() and _same_month(month_name, row.nepali_month)
    }
    if not matching_names:
        return None
    by_year: dict[int | None, list[date]] = defaultdict(list)
    for row in rows:
        if row.nepali_month.strip() in matching_names and row.date:
            by_year[_nepali_year(row.nepali_miti)].append(row.date)
    if not by_year:
        return None

    if year is not None and year >= 2000 and year in by_year:
        selected = year
    elif year is not None:

        def overlap(item: tuple[int | None, list[date]]) -> int:
            _, dates = item
            start = max(min(dates), date(year, 1, 1))
            end = min(max(dates), date(year, 12, 31))
            return max((end - start).days + 1, 0)

        def score(item: tuple[int | None, list[date]]) -> tuple[bool, int]:
            # Prefer the occurrence that starts in the requested year, then
            # the one with the largest overlap (a month may span two years).
            return (min(item[1]).year == year, overlap(item))

        best = max(by_year.items(), key=score)
        if overlap(best) == 0:
            return None
        selected = best[0]
    else:
        selected = max(by_year, key=lambda key: max(by_year[key]))

    dates = by_year[selected]
    return {
        "month_name": min(matching_names),
        "month_names": sorted(matching_names),
        "canonical_month": canonical_nepali_month(month_name),
        "nepali_year": selected,
        "date_from": min(dates),
        "date_to": max(dates),
    }


def filter_sales_rows(
    rows: list[SalesRegisterRow],
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    nepali_month: str | None = None,
    nepali_month_to: str | None = None,
    year: int | None = None,
) -> tuple[list[SalesRegisterRow], dict[str, Any]]:
    """Apply the Gregorian range plus the authoritative Nepali Month_Name.

    Returns the filtered rows and the resolved filter metadata (the real AD
    span, Nepali year and month names) so every response can prove which
    period it used. A month that is not present in the dataset yields no
    rows with ``not_found`` set - never a guessed period.
    """
    meta: dict[str, Any] = {
        "nepali_month": nepali_month,
        "nepali_month_to": nepali_month_to,
        "nepali_year": None,
        "effective_date_from": date_from.isoformat() if date_from else None,
        "effective_date_to": date_to.isoformat() if date_to else None,
        "not_found": False,
    }
    if nepali_month is None and year is not None:
        # Year-only Nepali ranking: keep every month occurrence whose real
        # span overlaps the requested year (Nepali year if a Vmiti year).
        occurrences: dict[tuple[str, int | None], list[date]] = defaultdict(list)
        for row in rows:
            if row.date and row.nepali_month:
                occurrences[(row.nepali_month, _nepali_year(row.nepali_miti))].append(row.date)
        kept = {
            key
            for key, dates in occurrences.items()
            if (year >= 2000 and year == key[1]) or min(dates).year <= year <= max(dates).year
        }
        meta["nepali_year"] = year if year >= 2000 else sorted({key[1] for key in kept})
        selected_rows = [
            row
            for row in rows
            if (row.nepali_month, _nepali_year(row.nepali_miti)) in kept
        ]
        dates = [row.date for row in selected_rows if row.date]
        if dates:
            meta["effective_date_from"] = min(dates).isoformat()
            meta["effective_date_to"] = max(dates).isoformat()
        return selected_rows, meta

    if not nepali_month:
        filtered = [row for row in rows if _in_range(row.date, date_from, date_to)]
        if filtered:
            meta["effective_date_from"] = min(r.date for r in filtered).isoformat()
            meta["effective_date_to"] = max(r.date for r in filtered).isoformat()
        return filtered, meta

    names = [nepali_month] + ([nepali_month_to] if nepali_month_to else [])
    resolved = []
    for name in names:
        entry = resolve_nepali_month(rows, name, year)
        if entry is None:
            meta["not_found"] = True
            return [], meta
        resolved.append(entry)

    start = min(entry["date_from"] for entry in resolved)
    end = max(entry["date_to"] for entry in resolved)
    if date_from is not None:
        start = max(start, date_from)
    if date_to is not None:
        end = min(end, date_to)
    meta["nepali_year"] = resolved[0]["nepali_year"]
    meta["effective_date_from"] = start.isoformat()
    meta["effective_date_to"] = end.isoformat()

    single = nepali_month_to is None
    allowed = (
        {name.lower() for entry in resolved for name in entry["month_names"]}
        if single
        else None
    )
    filtered = [
        row
        for row in rows
        if _in_range(row.date, start, end)
        and (allowed is None or row.nepali_month.strip().lower() in allowed)
    ]
    return filtered, meta


def build_sales_summary(
    rows: list[SalesRegisterRow],
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    top_n: int = 5,
    nepali_month: str | None = None,
    nepali_month_to: str | None = None,
    year: int | None = None,
    share_denominator: Decimal | None = None,
    share_denominator_by_month: Mapping[tuple[str, int | None], Decimal] | None = None,
) -> dict[str, Any]:
    """Compute sales totals and breakdowns from the complete filtered set.

    Totals aggregate every matching record before any display limit is
    applied. Daily figures group by the real transaction date, and average
    daily sales divides by distinct sales days - not by record count.
    ``share_denominator`` overrides the percentage-contribution base (e.g.
    company revenue for the period when a product filter narrowed the rows).
    """
    filtered, meta = filter_sales_rows(
        rows,
        date_from=date_from,
        date_to=date_to,
        nepali_month=nepali_month,
        nepali_month_to=nepali_month_to,
        year=year,
    )

    monthly: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"value": Decimal(0), "qty": Decimal(0), "rows": 0}
    )
    nepali_monthly: dict[tuple[str, int | None], dict[str, Any]] = defaultdict(
        lambda: {"value": Decimal(0), "qty": Decimal(0), "rows": 0, "date_min": None, "date_max": None}
    )
    daily: dict[date, dict[str, Any]] = defaultdict(
        lambda: {"value": Decimal(0), "qty": Decimal(0), "rows": 0, "nepali_miti": ""}
    )
    products: dict[tuple[str, str], dict[str, Decimal]] = defaultdict(
        lambda: {"value": Decimal(0), "qty": Decimal(0)}
    )
    groups: dict[tuple[str, str], dict[str, Decimal]] = defaultdict(
        lambda: {"value": Decimal(0), "qty": Decimal(0)}
    )
    group_monthly: dict[tuple[str, str, str, int | None], Decimal] = defaultdict(Decimal)
    total_value = Decimal(0)
    total_qty = Decimal(0)
    for row in filtered:
        total_value += row.value
        total_qty += row.qty
        month = monthly[row.date.strftime("%Y-%m")]
        month["value"] += row.value
        month["qty"] += row.qty
        month["rows"] += 1
        nepali = nepali_monthly[(row.nepali_month, _nepali_year(row.nepali_miti))]
        nepali["value"] += row.value
        nepali["qty"] += row.qty
        nepali["rows"] += 1
        nepali["date_min"] = (
            row.date if nepali["date_min"] is None else min(nepali["date_min"], row.date)
        )
        nepali["date_max"] = (
            row.date if nepali["date_max"] is None else max(nepali["date_max"], row.date)
        )
        day = daily[row.date]
        day["value"] += row.value
        day["qty"] += row.qty
        day["rows"] += 1
        if not day["nepali_miti"]:
            day["nepali_miti"] = row.nepali_miti
        product = products[(row.product_code, row.product_description)]
        product["value"] += row.value
        product["qty"] += row.qty
        group = groups[(row.group_code, row.group_description)]
        group["value"] += row.value
        group["qty"] += row.qty
        group_monthly[
            (row.group_code, row.group_description, row.nepali_month, _nepali_year(row.nepali_miti))
        ] += row.value

    daily_entries = [
        {
            "date": day.isoformat(),
            "nepali_date": values["nepali_miti"],
            "nepali_day": _nepali_day(values["nepali_miti"]),
            "value": _money(values["value"]),
            "qty": _money(values["qty"]),
            "rows": values["rows"],
        }
        for day, values in sorted(daily.items())
    ]
    distinct_days = len(daily_entries)
    average_daily = _money(total_value / distinct_days) if distinct_days else 0.0
    average_daily_qty = _money(total_qty / distinct_days) if distinct_days else 0.0
    highest_day = max(daily_entries, key=lambda entry: entry["value"]) if daily_entries else None
    lowest_day = min(daily_entries, key=lambda entry: entry["value"]) if daily_entries else None

    # Nepali month aggregation (Month_Name + Nepali year, never Gregorian).
    top_group_keys = [
        key
        for key, _ in sorted(groups.items(), key=lambda item: item[1]["value"], reverse=True)[
            :top_n
        ]
    ]
    nepali_month_entries: list[dict[str, Any]] = []
    for (name, entry_year), values in sorted(
        nepali_monthly.items(), key=lambda item: item[1]["date_min"] or date.min
    ):
        month_total = values["value"]
        month_share_base = (
            (share_denominator_by_month or {}).get((name, entry_year)) or month_total
        )
        group_rows = []
        for key in top_group_keys:
            group_value = group_monthly.get((key[0], key[1], name, entry_year), Decimal(0))
            group_rows.append(
                {
                    "code": key[0],
                    "description": key[1],
                    "value": _money(group_value),
                    # Denominator is the company total of THIS Nepali month.
                    "share_percent": float(
                        (group_value / month_share_base * 100).quantize(
                            _CENT, rounding=ROUND_HALF_UP
                        )
                    )
                    if month_share_base
                    else 0.0,
                }
            )
        nepali_month_entries.append(
            {
                "month_name": name,
                "nepali_year": entry_year,
                "value": _money(values["value"]),
                "qty": _money(values["qty"]),
                "rows": values["rows"],
                "share_percent": float(
                    (values["value"] / total_value * 100).quantize(
                        _CENT, rounding=ROUND_HALF_UP
                    )
                )
                if total_value
                else 0.0,
                "date_from": values["date_min"].isoformat() if values["date_min"] else None,
                "date_to": values["date_max"].isoformat() if values["date_max"] else None,
                "top_groups": group_rows,
            }
        )
    highest_nepali_month = (
        max(nepali_month_entries, key=lambda entry: entry["value"])
        if nepali_month_entries
        else None
    )
    lowest_nepali_month = (
        min(nepali_month_entries, key=lambda entry: entry["value"])
        if nepali_month_entries
        else None
    )
    nepali_monthly_ranking = [
        {
            **entry,
            "rank": index + 1,
            # Explicit label so no response ever repeats the year as a count.
            "month_label": f"{entry['month_name']} {entry['nepali_year']}".strip(),
        }
        for index, entry in enumerate(
            sorted(nepali_month_entries, key=lambda entry: entry["value"], reverse=True)
        )
    ]
    # Ranking is done here, on the complete daily series - never by the model.
    top_days = sorted(daily_entries, key=lambda entry: entry["value"], reverse=True)[:5]
    bottom_days = sorted(daily_entries, key=lambda entry: entry["value"])[:5]
    nepali_yearly: dict[int | None, dict[str, Any]] = defaultdict(
        lambda: {"value": Decimal(0), "qty": Decimal(0), "rows": 0}
    )
    for (_, nepali_year_key), values in nepali_monthly.items():
        totals = nepali_yearly[nepali_year_key]
        totals["value"] += values["value"]
        totals["qty"] += values["qty"]
        totals["rows"] += values["rows"]
    nepali_yearly_totals = [
        {
            "nepali_year": yearly_key,
            "value": _money(values["value"]),
            "qty": _money(values["qty"]),
            "rows": values["rows"],
        }
        for yearly_key, values in sorted(nepali_yearly.items(), key=lambda item: item[0] or 0)
    ]

    # First 15 Nepali days vs the rest, using the Nepali day from Vmiti.
    first_15 = {"value": Decimal(0), "qty": Decimal(0), "rows": 0}
    remaining = {"value": Decimal(0), "qty": Decimal(0), "rows": 0}
    unknown_nepali_day = 0
    for row in filtered:
        day_no = _nepali_day(row.nepali_miti)
        if day_no is None:
            unknown_nepali_day += 1
            continue
        bucket = first_15 if day_no <= 15 else remaining
        bucket["value"] += row.value
        bucket["qty"] += row.qty
        bucket["rows"] += 1

    share_base = share_denominator if share_denominator is not None else total_value

    def all_breakdown(
        aggregated: dict[tuple[str, str], dict[str, Decimal]],
    ) -> list[dict[str, Any]]:
        ordered = sorted(aggregated.items(), key=lambda item: item[1]["value"], reverse=True)
        return [
            {
                "code": code,
                "description": description,
                "value": _money(values["value"]),
                "qty": _money(values["qty"]),
                "share_percent": float(
                    (values["value"] / share_base * 100).quantize(
                        _CENT, rounding=ROUND_HALF_UP
                    )
                )
                if share_base
                else 0.0,
            }
            for (code, description), values in ordered
        ]

    product_entries = all_breakdown(products)
    group_entries = all_breakdown(groups)
    consistency_totals = {
        "products_total": _money(sum((v["value"] for v in products.values()), Decimal(0))),
        "groups_total": _money(sum((v["value"] for v in groups.values()), Decimal(0))),
        "daily_total": _money(sum((v["value"] for v in daily.values()), Decimal(0))),
        "nepali_monthly_total": _money(
            sum((v["value"] for v in nepali_monthly.values()), Decimal(0))
        ),
        "total_value": _money(total_value),
    }
    consistency_totals["all_match"] = all(
        abs(consistency_totals[key] - consistency_totals["total_value"]) < 0.01
        for key in ("products_total", "groups_total", "daily_total", "nepali_monthly_total")
    )

    return {
        "period_start": min((r.date for r in filtered), default=None),
        "period_end": max((r.date for r in filtered), default=None),
        "row_count": len(filtered),
        "distinct_days": distinct_days,
        "total_value": _money(total_value),
        "total_qty": _money(total_qty),
        "average_daily_value": average_daily,
        "average_daily_qty": average_daily_qty,
        "highest_day": highest_day,
        "lowest_day": lowest_day,
        "top_days": top_days,
        "bottom_days": bottom_days,
        "highest_nepali_month": highest_nepali_month,
        "lowest_nepali_month": lowest_nepali_month,
        "nepali_yearly_totals": nepali_yearly_totals,
        "first_15_days": {
            "label": "Nepali day 1-15",
            "value": _money(first_15["value"]),
            "qty": _money(first_15["qty"]),
            "rows": first_15["rows"],
        },
        "remaining_days": {
            "label": "Nepali day 16+",
            "value": _money(remaining["value"]),
            "qty": _money(remaining["qty"]),
            "rows": remaining["rows"],
        },
        "unknown_nepali_day_rows": unknown_nepali_day,
        "daily": daily_entries,
        "monthly": [
            MonthlySalesTotal(
                month=month,
                value=_money(values["value"]),
                qty=_money(values["qty"]),
                rows=values["rows"],
            )
            for month, values in sorted(monthly.items())
        ],
        "product_count": len(product_entries),
        "group_count": len(group_entries),
        "products": product_entries[:1000],
        "groups": group_entries[:1000],
        "top_products": [SalesBreakdownEntry(**entry) for entry in product_entries[:top_n]],
        "top_groups": [SalesBreakdownEntry(**entry) for entry in group_entries[:top_n]],
        "nepali_monthly": nepali_month_entries,
        "nepali_monthly_ranking": nepali_monthly_ranking,
        "months_available": len(nepali_month_entries),
        "consistency": consistency_totals,
        **meta,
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
    nepali_month: str | None = None,
    nepali_month_to: str | None = None,
    year: int | None = None,
    min_daily_value: float | None = None,
    max_daily_value: float | None = None,
) -> dict[str, Any]:
    """Filter sales rows by period/text and aggregate the complete matches."""
    filtered, _meta = filter_sales_rows(
        rows,
        date_from=date_from,
        date_to=date_to,
        nepali_month=nepali_month,
        nepali_month_to=nepali_month_to,
        year=year,
    )
    # Percentage contribution always uses the company total for the period,
    # even when the product/group text search narrows the rows below.
    company_total = sum((row.value for row in filtered), Decimal(0))
    company_by_month: dict[tuple[str, int | None], Decimal] = defaultdict(Decimal)
    for row in filtered:
        company_by_month[(row.nepali_month, _nepali_year(row.nepali_miti))] += row.value
    term = _normalize_text(search or "")
    if term:
        filtered = [
            row
            for row in filtered
            if term
            in _normalize_text(
                f"{row.product_code} {row.product_description} "
                f"{row.group_code} {row.group_description}"
            )
        ]
    summary = build_sales_summary(
        filtered,
        top_n=top_n,
        share_denominator=company_total,
        share_denominator_by_month=company_by_month,
    )
    daily_entries = summary["daily"]
    if min_daily_value is not None:
        # Threshold applies to the aggregated daily revenue, never to the
        # individual records that make up a day.
        daily_entries = [entry for entry in daily_entries if entry["value"] >= min_daily_value]
    if max_daily_value is not None:
        daily_entries = [entry for entry in daily_entries if entry["value"] <= max_daily_value]
    ordered = sorted(filtered, key=lambda row: row.date, reverse=True)
    samples = ordered[:limit]
    return {
        "search": search,
        "company_total_value": _money(company_total),
        "row_count": summary["row_count"],
        "distinct_days": summary["distinct_days"],
        "total_value": summary["total_value"],
        "total_qty": summary["total_qty"],
        "average_daily_value": summary["average_daily_value"],
        "highest_day": summary["highest_day"],
        "lowest_day": summary["lowest_day"],
        "daily": daily_entries,
        "nepali_monthly": summary["nepali_monthly"],
        "top_days": summary["top_days"],
        "bottom_days": summary["bottom_days"],
        "highest_nepali_month": summary["highest_nepali_month"],
        "lowest_nepali_month": summary["lowest_nepali_month"],
        "first_15_days": summary["first_15_days"],
        "remaining_days": summary["remaining_days"],
        "average_daily_qty": summary["average_daily_qty"],
        "consistency": summary["consistency"],
        "period_start": summary["period_start"],
        "period_end": summary["period_end"],
        "monthly": [entry.model_dump(mode="json") for entry in summary["monthly"]],
        "product_count": summary["product_count"],
        "group_count": summary["group_count"],
        "products": summary["products"],
        "groups": summary["groups"],
        "top_products": [entry.model_dump(mode="json") for entry in summary["top_products"]],
        "top_groups": [entry.model_dump(mode="json") for entry in summary["top_groups"]],
        "sample_rows": [_row_to_dict(row) for row in samples],
        "sample_rows_returned": len(samples),
        "samples_truncated": len(ordered) > limit,
        "nepali_month": summary["nepali_month"],
        "nepali_month_to": summary["nepali_month_to"],
        "nepali_year": summary["nepali_year"],
        "effective_date_from": summary["effective_date_from"],
        "effective_date_to": summary["effective_date_to"],
        "not_found": summary["not_found"],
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
    """Filter account rows by date/group/type/source/text and aggregate.

    Text search covers the exact API fields code, ledger, voucher number,
    source, account group and type. Date filters are inclusive, no source is
    excluded, and every total is calculated from the complete filtered set -
    never from the displayed sample rows.
    """
    term = _normalize_text(search or "")
    group_term = _normalize_text(account_group or "")
    type_term = _normalize_text(account_type or "")
    source_term = _normalize_text(source or "")

    def matches(row: AccountTransactionRow) -> bool:
        if not _in_range(row.date, date_from, date_to):
            return False
        if group_term and _normalize_text(row.account_group) != group_term:
            return False
        if type_term and _normalize_text(row.type) != type_term:
            return False
        if source_term and source_term not in _normalize_text(row.source):
            return False
        if term:
            haystack = _normalize_text(
                f"{row.code} {row.ledger} {row.voucher_number} {row.source} "
                f"{row.account_group} {row.type}"
            )
            if term not in haystack:
                return False
        return True

    filtered = [row for row in rows if matches(row)]
    summary = build_account_summary(filtered, top_n=top_n)

    ledger_volume: dict[tuple[str, str], dict[str, Any]] = defaultdict(
        lambda: {
            "debit": Decimal(0),
            "credit": Decimal(0),
            "rows": 0,
            "vouchers": set(),
            "date_min": None,
            "date_max": None,
        }
    )
    for row in filtered:
        entry = ledger_volume[(row.code, row.ledger)]
        entry["debit"] += row.debit
        entry["credit"] += row.credit
        entry["rows"] += 1
        if row.voucher_number:
            entry["vouchers"].add(row.voucher_number)
        if row.date is not None:
            entry["date_min"] = row.date if entry["date_min"] is None else min(entry["date_min"], row.date)
            entry["date_max"] = row.date if entry["date_max"] is None else max(entry["date_max"], row.date)

    ledger_entries = [
        {
            "code": code,
            "ledger": ledger,
            "debit": _money(values["debit"]),
            "credit": _money(values["credit"]),
            "net_debit_minus_credit": _money(values["debit"] - values["credit"]),
            "balance_side": _balance_side(values["debit"] - values["credit"]),
            "rows": values["rows"],
            "voucher_count": len(values["vouchers"]),
            "vouchers": sorted(values["vouchers"])[:20],
            "date_min": values["date_min"].isoformat() if values["date_min"] else None,
            "date_max": values["date_max"].isoformat() if values["date_max"] else None,
        }
        for (code, ledger), values in sorted(
            ledger_volume.items(),
            key=lambda item: item[1]["debit"] + item[1]["credit"],
            reverse=True,
        )
    ]

    ordered = sorted(
        filtered, key=lambda row: (row.date is not None, row.date or date.min), reverse=True
    )
    samples = ordered[:limit]
    dates = [row.date for row in filtered if row.date is not None]
    return {
        "search": search,
        "account_group": account_group,
        "account_type": account_type,
        "source": source,
        "row_count": summary["row_count"],
        "ledger_count": len(ledger_entries),
        "total_debit": summary["total_debit"],
        "total_credit": summary["total_credit"],
        "net_debit_minus_credit": _money(
            Decimal(str(summary["total_debit"])) - Decimal(str(summary["total_credit"]))
        ),
        "total_receivables": summary["total_receivables"],
        "total_payables": summary["total_payables"],
        "period_start": min(dates).isoformat() if dates else None,
        "period_end": max(dates).isoformat() if dates else None,
        "ledgers": ledger_entries[:1000],
        "ledgers_truncated": len(ledger_entries) > 1000,
        "top_ledgers": ledger_entries[:top_n],
        "sample_rows": [_row_to_dict(row) for row in samples],
        "sample_rows_returned": len(samples),
        "samples_truncated": len(ordered) > limit,
    }


def build_trial_balance(
    rows: list[AccountTransactionRow],
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    account_group: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """One summarized row per account: opening, period and closing balances.

    Opening uses every transaction before ``date_from`` (undated opening rows
    included). Period movements are gross debit/credit inside the range.
    Closing = opening + period movements, shown on its debit/credit side.
    """
    group_term = _normalize_text(account_group or "")

    def key(row: AccountTransactionRow) -> tuple[str, str, str, str]:
        return (row.code, row.ledger, row.account_group, row.type)

    opening: dict[tuple[str, str, str, str], dict[str, Decimal]] = defaultdict(
        lambda: {"debit": Decimal(0), "credit": Decimal(0)}
    )
    period: dict[tuple[str, str, str, str], dict[str, Decimal]] = defaultdict(
        lambda: {"debit": Decimal(0), "credit": Decimal(0)}
    )
    period_row_count = 0
    opening_row_count = 0
    for row in rows:
        if group_term and _normalize_text(row.account_group) != group_term:
            continue
        if date_from is not None and (row.date is None or row.date < date_from):
            bucket = opening[key(row)]
            opening_row_count += 1
        elif _in_range(row.date, date_from, date_to):
            bucket = period[key(row)]
            period_row_count += 1
        else:
            continue
        bucket["debit"] += row.debit
        bucket["credit"] += row.credit

    entries: list[dict[str, Any]] = []
    totals = {
        "opening_debit": Decimal(0),
        "opening_credit": Decimal(0),
        "period_debit": Decimal(0),
        "period_credit": Decimal(0),
        "closing_debit": Decimal(0),
        "closing_credit": Decimal(0),
    }
    for ledger_key in sorted(set(opening) | set(period), key=lambda item: item[1]):
        code, ledger, group, row_type = ledger_key
        opening_net = opening[ledger_key]["debit"] - opening[ledger_key]["credit"]
        period_debit = period[ledger_key]["debit"]
        period_credit = period[ledger_key]["credit"]
        closing_net = opening_net + period_debit - period_credit
        opening_debit = max(opening_net, Decimal(0))
        opening_credit = max(-opening_net, Decimal(0))
        closing_debit = max(closing_net, Decimal(0))
        closing_credit = max(-closing_net, Decimal(0))
        totals["opening_debit"] += opening_debit
        totals["opening_credit"] += opening_credit
        totals["period_debit"] += period_debit
        totals["period_credit"] += period_credit
        totals["closing_debit"] += closing_debit
        totals["closing_credit"] += closing_credit
        entries.append(
            {
                "code": code,
                "ledger": ledger,
                "account_group": group,
                "type": row_type,
                "opening_debit": _money(opening_debit),
                "opening_credit": _money(opening_credit),
                "period_debit": _money(period_debit),
                "period_credit": _money(period_credit),
                "closing_debit": _money(closing_debit),
                "closing_credit": _money(closing_credit),
                "balance_side": _balance_side(closing_net),
                # Legacy keys kept for older clients.
                "debit": _money(period_debit),
                "credit": _money(period_credit),
                "net_debit_minus_credit": _money(closing_net),
            }
        )

    return {
        "row_count": period_row_count,
        "opening_row_count": opening_row_count,
        "ledger_count": len(entries),
        "totals": {name: _money(value) for name, value in totals.items()},
        "total_debit_balances": _money(totals["closing_debit"]),
        "total_credit_balances": _money(totals["closing_credit"]),
        "entries": entries[:limit],
        "entries_truncated": len(entries) > limit,
    }


def _balance_side(value: Decimal) -> str:
    if value > 0:
        return "debit"
    if value < 0:
        return "credit"
    return "nil"


def build_general_ledger(
    rows: list[AccountTransactionRow],
    *,
    ledger: str,
    date_from: date | None = None,
    date_to: date | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Per-account ledger statement with opening, running, closing balances.

    Opening balance uses every transaction dated before ``date_from`` (plus
    undated opening rows); the period contains transactions inside the range;
    closing is opening + period debit - period credit. Balances are net
    debit-positive, so a creditor's credit balance is negative with side
    "credit" - the account's own nature is reported, never flipped.

    An empty ``ledger`` produces the all-accounts summary (no running rows).
    """
    term = _normalize_text(ledger)

    # Match on the exact Ledger field (normalized) or the ledger Code; never
    # on Source (Opening/Sales Bill/Cash Bank/... all participate) and never
    # on account group.
    matching = (
        [
            row
            for row in rows
            if term in _normalize_text(row.ledger) or term == _normalize_text(row.code)
        ]
        if term
        else rows
    )
    grouped: dict[tuple[str, str], list[AccountTransactionRow]] = defaultdict(list)
    for row in matching:
        grouped[(row.code, row.ledger)].append(row)

    accounts: list[dict[str, Any]] = []
    for (code, name), account_rows in sorted(grouped.items(), key=lambda item: item[0][1]):
        opening = Decimal(0)
        undated_rows = 0
        for row in account_rows:
            if date_from is not None and (row.date is None or row.date < date_from):
                opening += row.debit - row.credit
                if row.date is None:
                    undated_rows += 1
        if date_from is None and date_to is None:
            period = list(account_rows)
        else:
            period = [
                row
                for row in account_rows
                if row.date is not None and _in_range(row.date, date_from, date_to)
            ]
        period.sort(key=lambda row: (row.date or date.min, row.voucher_number, row.source))

        running = opening
        period_debit = Decimal(0)
        period_credit = Decimal(0)
        entries: list[dict[str, Any]] = []
        for row in period:
            period_debit += row.debit
            period_credit += row.credit
            running += row.debit - row.credit
            if not term:
                # All-accounts mode is a summary; running rows would be huge.
                continue
            entries.append(
                {
                    "date": row.date.isoformat() if row.date else None,
                    "voucher_number": row.voucher_number,
                    "source": row.source,
                    "narration": None,  # not provided by the accounting API
                    "debit": _money(row.debit),
                    "credit": _money(row.credit),
                    "running_balance": _money(running),
                }
            )

        closing = running
        accounts.append(
            {
                "code": code,
                "ledger": name,
                "account_group": account_rows[0].account_group,
                "type": account_rows[0].type,
                "opening_balance": _money(opening),
                "opening_side": _balance_side(opening),
                "period_debit": _money(period_debit),
                "period_credit": _money(period_credit),
                "net_change": _money(period_debit - period_credit),
                "closing_balance": _money(closing),
                "closing_side": _balance_side(closing),
                "row_count": len(period),
                "entry_count": len(entries),
                "entries": entries[:limit],
                "entries_truncated": len(entries) > limit,
                "entries_omitted": not term,
                "undated_rows": undated_rows,
            }
        )

    total_debit = sum((row.debit for row in rows), Decimal(0))
    total_credit = sum((row.credit for row in rows), Decimal(0))
    return {
        "search": ledger,
        "mode": "account" if term else "all-accounts",
        "date_from": date_from.isoformat() if date_from else None,
        "date_to": date_to.isoformat() if date_to else None,
        "matched_accounts": len(accounts),
        "accounts": accounts[:1000],
        "accounts_truncated": len(accounts) > 1000,
        "missing_fields": ["narration"],
        "source_check": {
            "total_debit": _money(total_debit),
            "total_credit": _money(total_credit),
            "difference": _money(total_debit - total_credit),
            "balanced": total_debit == total_credit,
        },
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
        nepali_month: str | None = None,
        nepali_month_to: str | None = None,
        year: int | None = None,
    ) -> SalesSummaryResponse:
        dataset, cached = await self._sales_dataset()
        summary = build_sales_summary(
            dataset.rows,
            date_from=date_from,
            date_to=date_to,
            top_n=top_n,
            nepali_month=nepali_month,
            nepali_month_to=nepali_month_to,
            year=year,
        )
        log.info(
            "sales_report",
            operation="summary",
            requested_nepali_month=nepali_month,
            requested_nepali_month_to=nepali_month_to,
            requested_year=year,
            applied_date_from=summary["effective_date_from"],
            applied_date_to=summary["effective_date_to"],
            matched_rows=summary["row_count"],
            distinct_days=summary["distinct_days"],
            total_value=summary["total_value"],
            total_qty=summary["total_qty"],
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

    async def general_ledger(
        self,
        *,
        ledger: str,
        date_from: date | None = None,
        date_to: date | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        dataset, _cached = await self._transaction_dataset()
        result = build_general_ledger(
            dataset.rows,
            ledger=ledger,
            date_from=date_from,
            date_to=date_to,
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
        nepali_month: str | None = None,
        nepali_month_to: str | None = None,
        year: int | None = None,
        min_daily_value: float | None = None,
        max_daily_value: float | None = None,
    ) -> dict[str, Any]:
        dataset, _cached = await self._sales_dataset()
        result = build_sales_query(
            dataset.rows,
            date_from=date_from,
            date_to=date_to,
            search=search,
            top_n=top_n,
            limit=limit,
            nepali_month=nepali_month,
            nepali_month_to=nepali_month_to,
            year=year,
            min_daily_value=min_daily_value,
            max_daily_value=max_daily_value,
        )
        log.info(
            "sales_report",
            operation="query",
            requested_nepali_month=nepali_month,
            requested_nepali_month_to=nepali_month_to,
            requested_year=year,
            search=search,
            applied_date_from=result["effective_date_from"],
            applied_date_to=result["effective_date_to"],
            matched_rows=result["row_count"],
            distinct_days=result["distinct_days"],
            total_value=result["total_value"],
            total_qty=result["total_qty"],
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
