import logging

from anyio import ClosedResourceError

from app.main import REGISTERED_TOOL_NAMES, _StandaloneSseCloseFilter, reporting_service_status


def test_status_tool_has_no_sensitive_output() -> None:
    assert reporting_service_status() == {"status": "ok", "service": "mcp-reporting"}


def _log_record(message: str, exc: BaseException | None = None) -> logging.LogRecord:
    record = logging.LogRecord(
        "mcp.server.streamable_http", logging.ERROR, __file__, 1, message, (), None
    )
    if exc is not None:
        record.exc_info = (type(exc), exc, exc.__traceback__)
    return record


def test_standalone_sse_close_filter_drops_only_normal_disconnect() -> None:
    # The backend closes its per-call MCP session after a successful
    # (HTTP 200) tool call; the SDK logs that teardown as an exception
    # traceback. That one record is noise and must be dropped, while
    # real writer errors and unrelated records still log.
    log_filter = _StandaloneSseCloseFilter()
    # Normal session teardown after a successful call: dropped.
    assert not log_filter.filter(_log_record("Error in standalone SSE writer", ClosedResourceError()))
    # A real writer failure, and unrelated records: kept.
    assert log_filter.filter(_log_record("Error in standalone SSE writer", RuntimeError("boom")))
    assert log_filter.filter(_log_record("some other message", ClosedResourceError()))


def test_all_domains_registered_without_mcp_domain() -> None:
    assert "get_sales_summary" in REGISTERED_TOOL_NAMES
    assert "get_account_summary" in REGISTERED_TOOL_NAMES
    assert "get_trial_balance" in REGISTERED_TOOL_NAMES
