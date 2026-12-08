"""Report/settings endpoints with a fake MCP middleware client.

The real accounting fetch/parse/calculate logic lives in the MCP server
(mcp-server/tests). Here we only verify the backend's validation and its
error mapping from MCP client outcomes to HTTP status codes.
"""

from datetime import UTC, datetime
from typing import Any

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.mcp_reports import (
    AccountSummaryResponse,
    ReportingNotConfiguredError,
    ReportingUnavailableError,
    SalesSummaryResponse,
    get_finance_client,
    get_sales_client,
)

NOW = datetime.now(UTC)


def _sales() -> SalesSummaryResponse:
    return SalesSummaryResponse(
        source="accounting-sales-register",
        calculation_version="accounting-v1",
        generated_at=NOW,
        fetched_at=NOW,
        cached=False,
        date_from=None,
        date_to=None,
        period_start=None,
        period_end=None,
        source_row_count=3,
        row_count=3,
        skipped_rows=1,
        total_value=1139.0,
        total_qty=8.0,
        monthly=[],
        top_products=[],
        top_groups=[],
    )


class FakeReportClient:
    def __init__(self, *, account_error: Exception | None = None) -> None:
        self._account_error = account_error
        self._connection = {
            "configured": False,
            "domain": None,
            "database": None,
            "sales_register_configured": False,
            "transaction_configured": False,
        }

    async def sales_summary(self, **kwargs: Any) -> SalesSummaryResponse:
        return _sales()

    async def account_summary(self, **kwargs: Any) -> AccountSummaryResponse:
        if self._account_error is not None:
            raise self._account_error
        raise AssertionError("not used in this test")

    async def get_connection(self) -> dict[str, Any]:
        return dict(self._connection)

    async def test_connection(self, domain: str, database: str, api: str) -> dict[str, Any]:
        if "!" in domain or " " in domain:
            return {"error": "invalid domain name", "error_code": "validation"}
        return {
            "success": True,
            "status_code": 200,
            "record_count": 4,
            "columns": ["Date", "Qty"],
            "date_min": "2025-07-17",
            "date_max": "2025-07-17",
            "sample_rows": [],
        }

    async def configure_connection(self, domain: str, database: str) -> dict[str, Any]:
        if "!" in domain or " " in domain:
            return {"error": "invalid domain name", "error_code": "validation"}
        self._connection = {
            "configured": True,
            "domain": domain.removeprefix("powerbiapi."),
            "database": database,
            "sales_register_configured": True,
            "transaction_configured": True,
        }
        return dict(self._connection)


class UnavailableReportClient(FakeReportClient):
    async def get_connection(self) -> dict[str, Any]:
        raise ReportingUnavailableError("down")


def _client(fake: FakeReportClient) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_finance_client] = lambda: fake
    app.dependency_overrides[get_sales_client] = lambda: fake
    return TestClient(app)


def test_sales_summary_endpoint_returns_mcp_result() -> None:
    with _client(FakeReportClient()) as client:
        response = client.get("/api/v1/reports/sales-summary")

    assert response.status_code == 200
    assert response.json()["total_value"] == 1139.0


def test_sales_summary_endpoint_validation() -> None:
    with _client(FakeReportClient()) as client:
        assert client.get("/api/v1/reports/sales-summary", params={"top_n": 99}).status_code == 422
        reversed_range = client.get(
            "/api/v1/reports/sales-summary",
            params={"date_from": "2025-08-01", "date_to": "2025-07-01"},
        )
        assert reversed_range.status_code == 422


def test_account_summary_maps_not_configured_to_503() -> None:
    fake = FakeReportClient(account_error=ReportingNotConfiguredError("not configured"))
    with _client(fake) as client:
        response = client.get("/api/v1/reports/account-summary")

    assert response.status_code == 503


def test_account_summary_maps_unavailable_to_502() -> None:
    fake = FakeReportClient(account_error=ReportingUnavailableError("down"))
    with _client(fake) as client:
        response = client.get("/api/v1/reports/account-summary")

    assert response.status_code == 502


def test_settings_flow_through_mcp_client() -> None:
    with _client(FakeReportClient()) as client:
        current = client.get("/api/v1/settings/accounting")
        assert current.status_code == 200
        assert current.json()["configured"] is False
        # Provider keys are never returned, only presence/model/base.
        assert current.json()["providers"]["openrouter_key_set"] in (True, False)

        tested = client.post(
            "/api/v1/settings/accounting/test",
            json={"domain": "example.com.np", "database": "DB001", "api": "sales-register"},
        )
        assert tested.status_code == 200
        assert tested.json()["success"] is True
        assert tested.json()["record_count"] == 4

        saved = client.post(
            "/api/v1/settings/accounting",
            json={"domain": "powerbiapi.example.com.np", "database": "DB001"},
        )
        assert saved.status_code == 200
        assert saved.json()["configured"] is True
        assert saved.json()["domain"] == "example.com.np"

        invalid = client.post(
            "/api/v1/settings/accounting",
            json={"domain": "not a domain!", "database": "DB001"},
        )
        assert invalid.status_code == 422


def test_settings_returns_503_when_mcp_unavailable() -> None:
    with _client(UnavailableReportClient()) as client:
        response = client.get("/api/v1/settings/accounting")

    assert response.status_code == 503
