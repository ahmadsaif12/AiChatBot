from app.main import REGISTERED_TOOL_NAMES, reporting_service_status


def test_status_tool_has_no_sensitive_output() -> None:
    assert reporting_service_status() == {"status": "ok", "service": "mcp-reporting"}


def test_all_domains_registered_without_mcp_domain() -> None:
    assert "get_sales_summary" in REGISTERED_TOOL_NAMES
    assert "get_account_summary" in REGISTERED_TOOL_NAMES
    assert "get_trial_balance" in REGISTERED_TOOL_NAMES
