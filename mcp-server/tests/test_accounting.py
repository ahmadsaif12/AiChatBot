from datetime import date

from app.accounting import (
    build_account_query,
    build_account_summary,
    build_general_ledger,
    build_sales_query,
    build_sales_summary,
    build_trial_balance,
    parse_account_transactions,
    parse_sales_register,
)

SALES_PAYLOAD = {
    "STATUS_CODE": 200,
    "data": [
        {
            "Month_Name": "Shrawan",
            "Date": "17/07/2025",
            "Vmiti": "01/04/2082",
            "Pshortname": "P001",
            "Pdesc": "Plate",
            "Grpshortname": "G001",
            "Grpdesc": "Tableware",
            "Qty": 5.0,
            "Value": 100.0,
        },
        {
            "Month_Name": "Bhadra",
            "Date": "05/08/2025",
            "Vmiti": "20/04/2082",
            "Pshortname": "P002",
            "Pdesc": "Cup",
            "Grpshortname": "G002",
            "Grpdesc": "Drinkware",
            "Qty": 1.0,
            "Value": 999.0,
        },
        {"Date": "not-a-date", "Qty": 1.0, "Value": 10.0},
    ],
}

ACCOUNT_PAYLOAD = {
    "STATUS_CODE": 200,
    "data": [
        {
            "Voucher Number": "V1",
            "Date": "2025-07-16T00:00:00",
            "Nepali Miti": "32/03/2082",
            "Nepali Month": "Ashadh",
            "Source": "Sales Bill",
            "Catagory": "Customer",
            "Account Group": "SUNDRY DEBTORS",
            "Type": "Assets",
            "Code": "C001",
            "Ledger": "Customer One",
            "Debit Amount": 1000.0,
            "Credit Amount": 250.0,
        },
        {
            "Voucher Number": "V2",
            "Date": "2025-07-20T00:00:00",
            "Nepali Miti": "04/04/2082",
            "Nepali Month": "Shrawan",
            "Source": "Cash Bank",
            "Catagory": "Customer/Vendor",
            "Account Group": "SUNDRY CREDITORS",
            "Type": "Liabilities",
            "Code": "S001",
            "Ledger": "Supplier One",
            "Debit Amount": 100.0,
            "Credit Amount": 600.0,
        },
    ],
}


def test_parse_sales_register_maps_fields_and_skips_invalid_rows() -> None:
    rows, skipped = parse_sales_register(SALES_PAYLOAD)

    assert skipped == 1
    assert len(rows) == 2
    assert rows[0].date == date(2025, 7, 17)
    assert rows[0].product_code == "P001"


def test_sales_summary_aggregates_monthly_and_top_entries() -> None:
    rows, _ = parse_sales_register(SALES_PAYLOAD)
    summary = build_sales_summary(rows, top_n=1)

    assert summary["total_value"] == 1099.0
    assert summary["monthly"][0].value == 100.0
    assert summary["top_products"][0].code == "P002"
    assert summary["period_start"] == date(2025, 7, 17)


def test_account_summary_computes_receivables_and_payables() -> None:
    rows, skipped = parse_account_transactions(ACCOUNT_PAYLOAD)
    summary = build_account_summary(rows)

    assert skipped == 0
    assert summary["total_receivables"] == 750.0
    assert summary["total_payables"] == 500.0
    assert summary["top_debtors"][0].ledger == "Customer One"


def test_sales_query_filters_by_product_text() -> None:
    rows, _ = parse_sales_register(SALES_PAYLOAD)
    result = build_sales_query(rows, search="plate")

    assert result["row_count"] == 1
    assert result["total_value"] == 100.0
    assert result["sample_rows"][0]["product_description"] == "Plate"
    assert result["sample_rows"][0]["date"] == "2025-07-17"


def test_sales_summary_nepali_month_uses_month_name_not_calendar() -> None:
    rows, _ = parse_sales_register(SALES_PAYLOAD)

    shrawan = build_sales_summary(rows, nepali_month="Shrawan", year=2025)
    assert shrawan["total_value"] == 100.0
    assert shrawan["total_qty"] == 5.0
    assert shrawan["row_count"] == 1
    assert shrawan["effective_date_from"] == "2025-07-17"
    assert shrawan["nepali_year"] == 2082

    bhadra = build_sales_summary(rows, nepali_month="Bhadra", year=2025)
    assert bhadra["total_value"] == 999.0

    # "Shrawan" is NOT "July": only the Month_Name row is included.
    july = build_sales_summary(rows, date_from=date(2025, 7, 1), date_to=date(2025, 7, 31))
    assert july["total_value"] == 100.0


def test_sales_summary_daily_metrics_use_distinct_sales_days() -> None:
    rows, _ = parse_sales_register(SALES_PAYLOAD)
    summary = build_sales_summary(rows)

    assert summary["distinct_days"] == 2
    assert summary["total_value"] == 1099.0
    assert summary["average_daily_value"] == 549.5
    assert summary["highest_day"]["date"] == "2025-08-05"
    assert summary["lowest_day"]["date"] == "2025-07-17"
    assert [entry["date"] for entry in summary["daily"]] == ["2025-07-17", "2025-08-05"]
    assert summary["product_count"] == 2
    assert summary["group_count"] == 2


def test_sales_unknown_nepali_month_returns_no_rows_not_a_guess() -> None:
    rows, _ = parse_sales_register(SALES_PAYLOAD)

    summary = build_sales_summary(rows, nepali_month="Poush", year=2025)

    assert summary["row_count"] == 0
    assert summary["not_found"] is True
    assert summary["daily"] == []


def test_nepali_month_resolution_is_dynamic_for_all_months() -> None:
    from app.accounting import (
        NEPALI_MONTH_ORDER,
        canonical_nepali_month,
        filter_sales_rows,
        resolve_nepali_month,
    )

    rows, _ = parse_sales_register(SALES_PAYLOAD)

    for month in NEPALI_MONTH_ORDER:
        assert canonical_nepali_month(month.lower()) == month
        assert canonical_nepali_month(f"  {month.upper()}  ") == month
    assert canonical_nepali_month("baishakh") == "Baisakh"
    assert canonical_nepali_month("not-a-month") is None

    shrawan = resolve_nepali_month(rows, "shrawan", 2025)
    assert shrawan is not None
    assert shrawan["month_name"] == "Shrawan"
    assert shrawan["date_from"] == date(2025, 7, 17)

    bhadra = resolve_nepali_month(rows, "  BHADRA ", 2025)
    assert bhadra is not None
    assert bhadra["date_from"] == date(2025, 8, 5)

    assert resolve_nepali_month(rows, "Poush", 2025) is None

    filtered, meta = filter_sales_rows(rows, nepali_month="Shrawan", year=2025)
    assert len(filtered) == 1
    assert meta["effective_date_from"] == "2025-07-17"
    assert meta["nepali_year"] == 2082


def test_sales_summary_nepali_aggregations_and_nepali_day_split() -> None:
    rows, _ = parse_sales_register(SALES_PAYLOAD)
    summary = build_sales_summary(rows)

    assert summary["average_daily_qty"] == 3.0  # (5 + 1) / 2 distinct days
    assert summary["highest_nepali_month"]["month_name"] == "Bhadra"
    assert summary["highest_nepali_month"]["value"] == 999.0
    assert summary["lowest_nepali_month"]["month_name"] == "Shrawan"
    assert summary["nepali_yearly_totals"][0]["nepali_year"] == 2082
    # Split uses the Nepali day from Vmiti (01 and 20), not Gregorian days.
    assert summary["first_15_days"]["rows"] == 1
    assert summary["first_15_days"]["value"] == 100.0
    assert summary["remaining_days"]["rows"] == 1
    assert summary["remaining_days"]["value"] == 999.0


def test_sales_query_min_daily_value_filters_aggregated_days_only() -> None:
    rows, _ = parse_sales_register(SALES_PAYLOAD)

    result = build_sales_query(rows, min_daily_value=500)

    assert [entry["date"] for entry in result["daily"]] == ["2025-08-05"]
    # Totals still come from the complete matching set, not the display list.
    assert result["row_count"] == 2
    assert result["total_value"] == 1099.0


def test_sales_summary_top_days_are_sorted_by_revenue() -> None:
    rows, _ = parse_sales_register(SALES_PAYLOAD)
    summary = build_sales_summary(rows)

    assert [entry["value"] for entry in summary["top_days"]] == [999.0, 100.0]
    assert [entry["value"] for entry in summary["daily"]] == [100.0, 999.0]


def test_sales_summary_per_month_group_shares_use_each_month_total() -> None:
    rows, _ = parse_sales_register(SALES_PAYLOAD)
    summary = build_sales_summary(rows, top_n=2)

    assert len(summary["nepali_monthly"]) == 2
    for entry in summary["nepali_monthly"]:
        for group in entry["top_groups"]:
            expected = round(group["value"] / entry["value"] * 100, 2) if entry["value"] else 0.0
            assert abs(group["share_percent"] - expected) < 0.01


def test_sales_summary_component_totals_match_one_dataset() -> None:
    rows, _ = parse_sales_register(SALES_PAYLOAD)
    summary = build_sales_summary(rows)

    consistency = summary["consistency"]
    assert consistency["all_match"] is True
    assert consistency["daily_total"] == summary["total_value"]
    assert consistency["nepali_monthly_total"] == summary["total_value"]
    assert consistency["products_total"] == summary["total_value"]


def test_sales_query_max_daily_value_filters_aggregated_days_only() -> None:
    rows, _ = parse_sales_register(SALES_PAYLOAD)

    result = build_sales_query(rows, max_daily_value=500)

    assert [entry["date"] for entry in result["daily"]] == ["2025-07-17"]
    assert result["row_count"] == 2
    assert result["total_value"] == 1099.0


def test_poush_does_not_combine_nepali_years() -> None:
    from decimal import Decimal

    from app.accounting import SalesRegisterRow, filter_sales_rows, resolve_nepali_month

    def row(day, miti, value):
        return SalesRegisterRow(
            date=day,
            nepali_miti=miti,
            nepali_month="Poush",
            product_code="P",
            product_description="X",
            group_code="G",
            group_description="G",
            qty=Decimal(1),
            value=Decimal(value),
        )

    rows = [
        row(date(2025, 12, 20), "05/09/2082", "100"),
        row(date(2026, 1, 5), "21/09/2082", "50"),
        row(date(2026, 12, 20), "05/09/2083", "999"),
    ]

    p2082 = resolve_nepali_month(rows, "Poush", 2082)
    assert p2082 is not None
    assert (p2082["date_from"], p2082["date_to"]) == (date(2025, 12, 20), date(2026, 1, 5))
    p2083 = resolve_nepali_month(rows, "Poush", 2083)
    assert p2083 is not None
    assert p2083["date_from"] == date(2026, 12, 20)

    year_2025, _ = filter_sales_rows(rows, nepali_month="Poush", year=2025)
    assert len(year_2025) == 2
    assert sum(r.value for r in year_2025) == Decimal(150)

    year_2026, _ = filter_sales_rows(rows, nepali_month="Poush", year=2026)
    assert len(year_2026) == 1  # December 2026 outweighs the January sliver


def test_stale_dataset_is_served_while_refreshing_in_background() -> None:
    import asyncio

    import httpx

    from app.accounting import AccountingService

    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(200, json=SALES_PAYLOAD)

    service = AccountingService(
        sales_register_url="https://example.com/sales",
        transaction_url=None,
        transport=httpx.MockTransport(handler),
    )

    async def scenario() -> None:
        first = await service.sales_summary()
        assert first.total_value == 1099.0
        assert calls["count"] == 1
        assert service._sales_cache is not None
        service._sales_cache.expires_at = 0  # force expiry
        second = await service.sales_summary()
        assert second.cached is True
        assert calls["count"] == 1  # served stale, refresh is background
        await asyncio.sleep(0.1)
        assert calls["count"] == 2  # background refresh fetched again

    asyncio.run(scenario())


def test_account_query_filters_by_ledger_text_and_group() -> None:
    rows, _ = parse_account_transactions(ACCOUNT_PAYLOAD)
    result = build_account_query(rows, search="supplier", account_group="SUNDRY CREDITORS")

    assert result["row_count"] == 1
    assert result["total_credit"] == 600.0
    assert result["net_debit_minus_credit"] == -500.0
    assert result["top_ledgers"][0]["ledger"] == "Supplier One"
    assert result["sample_rows"][0]["ledger"] == "Supplier One"


def test_general_ledger_matches_normalized_name_and_code_across_sources() -> None:
    rows, _ = parse_account_transactions(ACCOUNT_PAYLOAD)

    by_name = build_general_ledger(rows, ledger="  CUSTOMER   one ")
    assert by_name["matched_accounts"] == 1
    account = by_name["accounts"][0]
    assert account["ledger"] == "Customer One"
    assert account["entry_count"] == 1
    assert account["closing_balance"] == 750.0
    assert account["closing_side"] == "debit"

    by_code = build_general_ledger(rows, ledger="s001")
    assert by_code["matched_accounts"] == 1
    assert by_code["accounts"][0]["ledger"] == "Supplier One"
    assert by_code["accounts"][0]["closing_side"] == "credit"
    assert by_code["accounts"][0]["closing_balance"] == -500.0


def test_general_ledger_uses_transactions_before_start_for_opening() -> None:
    rows, _ = parse_account_transactions(ACCOUNT_PAYLOAD)

    after_start = build_general_ledger(rows, ledger="Customer One", date_from=date(2025, 7, 17))
    account = after_start["accounts"][0]
    assert account["opening_balance"] == 750.0
    assert account["entry_count"] == 0
    assert account["period_debit"] == 0.0
    assert account["closing_balance"] == 750.0

    single_day = build_general_ledger(
        rows, ledger="Customer One", date_from=date(2025, 7, 16), date_to=date(2025, 7, 16)
    )
    assert single_day["accounts"][0]["opening_balance"] == 0.0
    assert single_day["accounts"][0]["entry_count"] == 1
    assert single_day["accounts"][0]["entries"][0]["running_balance"] == 750.0


def test_general_ledger_reports_no_match_and_source_discrepancy() -> None:
    rows, _ = parse_account_transactions(ACCOUNT_PAYLOAD)

    result = build_general_ledger(rows, ledger="Nobody Exists")

    assert result["matched_accounts"] == 0
    assert result["accounts"] == []
    assert result["missing_fields"] == ["narration"]
    assert result["source_check"]["balanced"] is False
    assert result["source_check"]["difference"] == 250.0
    rows, _ = parse_account_transactions(ACCOUNT_PAYLOAD)
    result = build_trial_balance(rows)

    assert result["ledger_count"] == 2
    assert result["total_debit_balances"] == 750.0
    assert result["total_credit_balances"] == 500.0
    by_ledger = {entry["ledger"]: entry for entry in result["entries"]}
    assert by_ledger["Customer One"]["balance_side"] == "debit"
    assert by_ledger["Supplier One"]["balance_side"] == "credit"
    assert by_ledger["Supplier One"]["net_debit_minus_credit"] == -500.0
