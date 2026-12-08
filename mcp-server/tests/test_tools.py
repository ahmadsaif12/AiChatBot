import asyncio
from datetime import date

import httpx
import pytest

import app.main as main_module
from app.accounting import AccountingService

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
        }
    ],
}


def _service(monkeypatch: pytest.MonkeyPatch, handler) -> AccountingService:
    service = AccountingService(
        sales_register_url="https://example.com/sales",
        transaction_url="https://example.com/transactions",
        transport=httpx.MockTransport(handler),
    )
    monkeypatch.setattr(main_module, "get_accounting_service", lambda: service)
    return service


def test_get_sales_summary_tool_returns_backend_calculated_totals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=SALES_PAYLOAD)

    _service(monkeypatch, handler)
    result = asyncio.run(main_module.get_sales_summary(top_n=3))

    assert result["total_value"] == 100.0
    assert result["source"] == "accounting-sales-register"
    assert result["period_start"] == date(2025, 7, 17).isoformat()


def test_get_sales_summary_reports_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    service = AccountingService(sales_register_url=None, transaction_url=None)
    monkeypatch.setattr(main_module, "get_accounting_service", lambda: service)

    result = asyncio.run(main_module.get_sales_summary())

    assert result == {
        "error": "accounting API is not configured",
        "error_code": "not_configured",
    }


def test_get_account_summary_maps_upstream_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "down"})

    _service(monkeypatch, handler)
    result = asyncio.run(main_module.get_account_summary(top_n=3))

    assert result["error_code"] == "upstream"


def test_tools_validate_arguments_before_any_fetch() -> None:
    assert asyncio.run(main_module.get_sales_summary(top_n=0))["error_code"] == "validation"
    assert (
        asyncio.run(main_module.get_account_summary(date_from="2025-13-01"))["error_code"]
        == "validation"
    )
    assert (
        asyncio.run(main_module.get_account_summary(date_from="2025-08-01", date_to="2025-07-01"))[
            "error_code"
        ]
        == "validation"
    )


def test_test_and_configure_connection_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=SALES_PAYLOAD)

    service = _service(monkeypatch, handler)

    tested = asyncio.run(
        main_module.test_accounting_connection(
            domain="powerbiapi.example.com.np", database="DB001", api="sales-register"
        )
    )
    assert tested["success"] is True
    assert tested["record_count"] == 1
    assert "Pdesc" in tested["columns"]

    configured = main_module.configure_accounting_connection("example.com.np", "DB001")
    assert configured["configured"] is True
    assert configured["domain"] == "example.com.np"
    assert configured["database"] == "DB001"
    assert service.sales_register_url is not None
    assert "DatewiseMonthlySalesRegister" in service.sales_register_url

    invalid = asyncio.run(
        main_module.test_accounting_connection(
            domain="not a domain!", database="DB001", api="sales-register"
        )
    )
    assert invalid["error_code"] == "validation"


def test_query_sales_transactions_tool_filters_by_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=SALES_PAYLOAD)

    _service(monkeypatch, handler)
    result = asyncio.run(main_module.query_sales_transactions(search="plate", top_n=3))

    assert result["total_value"] == 100.0
    assert result["sample_rows"][0]["product_description"] == "Plate"
    assert result["source_row_count"] == 1
