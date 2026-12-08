from datetime import date

from app.accounting import (
    build_account_query,
    build_account_summary,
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


def test_trial_balance_groups_by_ledger_with_sides() -> None:
    rows, _ = parse_account_transactions(ACCOUNT_PAYLOAD)
    result = build_trial_balance(rows)

    assert result["ledger_count"] == 2
    assert result["total_debit_balances"] == 750.0
    assert result["total_credit_balances"] == 500.0
    by_ledger = {entry["ledger"]: entry for entry in result["entries"]}
    assert by_ledger["Customer One"]["balance_side"] == "debit"
    assert by_ledger["Supplier One"]["balance_side"] == "credit"
    assert by_ledger["Supplier One"]["net_debit_minus_credit"] == -500.0
