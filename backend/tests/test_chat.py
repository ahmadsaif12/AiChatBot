import asyncio
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.chat import (
    ChatNotConfiguredError,
    ChatProviderError,
    ChatService,
    ProviderConfig,
    _ProviderAttemptError,
    get_chat_service,
)
from app.services.mcp_reports import AccountSummaryResponse, SalesSummaryResponse

NOW = datetime.now(UTC)


class FakeReportClient:
    def __init__(self) -> None:
        self.sales_calls: list[dict[str, Any]] = []
        self.account_calls: list[dict[str, Any]] = []

    async def sales_query(self, **kwargs: Any) -> dict[str, Any]:
        self.sales_calls.append({"query": kwargs})
        return {"total_value": 999.0, "row_count": 2, "search": kwargs.get("search")}

    async def account_query(self, **kwargs: Any) -> dict[str, Any]:
        self.account_calls.append(kwargs)
        return {"total_debit": 500.0, "row_count": 1, "search": kwargs.get("search")}

    async def trial_balance(self, **kwargs: Any) -> dict[str, Any]:
        self.account_calls.append({"trial_balance": kwargs})
        return {
            "row_count": 3,
            "ledger_count": 2,
            "total_debit_balances": 750.0,
            "total_credit_balances": 500.0,
            "entries": [],
        }

    async def general_ledger(self, **kwargs: Any) -> dict[str, Any]:
        self.account_calls.append({"general_ledger": kwargs})
        return {
            "matched_accounts": 1,
            "accounts": [{"ledger": kwargs.get("ledger"), "entries": []}],
            "missing_fields": ["narration"],
            "source_check": {"balanced": True},
        }

    async def account_summary(self, **kwargs: Any) -> AccountSummaryResponse:
        self.account_calls.append({"summary": kwargs})
        return AccountSummaryResponse(
            source="accounting-transactions",
            calculation_version="accounting-v1",
            generated_at=NOW,
            fetched_at=NOW,
            cached=True,
            date_from=kwargs.get("date_from"),
            date_to=kwargs.get("date_to"),
            source_row_count=3,
            row_count=3,
            skipped_rows=0,
            total_debit=100.0,
            total_credit=40.0,
            total_receivables=60.0,
            total_payables=0.0,
            totals_by_type=[],
            totals_by_account_group=[],
            top_debtors=[],
            top_creditors=[],
        )

    async def sales_summary(self, **kwargs: Any) -> SalesSummaryResponse:
        from datetime import date

        self.sales_calls.append(kwargs)
        date_from = kwargs.get("date_from")
        if date_from is None:
            total, period_end = 240.0, date(2025, 7, 31)
        elif date_from.month == 7:
            total, period_end = 140.0, date(2025, 7, 31)
        elif date_from.month == 6:
            total, period_end = 100.0, date(2025, 6, 30)
        else:
            total, period_end = 0.0, None
        return SalesSummaryResponse(
            source="accounting-sales-register",
            calculation_version="accounting-v1",
            generated_at=NOW,
            fetched_at=NOW,
            cached=True,
            date_from=date_from,
            date_to=kwargs.get("date_to"),
            period_start=date_from,
            period_end=period_end,
            source_row_count=3,
            row_count=3,
            skipped_rows=0,
            total_value=total,
            total_qty=7.0,
            monthly=[],
            top_products=[],
            top_groups=[],
        )


def _provider_transport(
    intent_content: str, answer_text: str, capture: list | None = None
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = request.read()
        import json

        body = json.loads(payload)
        if capture is not None:
            capture.append(body)
        system = body["messages"][0]["content"]
        content = intent_content if system.startswith("You extract intent") else answer_text
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


def _chat_service(
    intent: str, answer: str, fake: FakeReportClient, capture: list | None = None
) -> ChatService:
    return ChatService(
        provider_base_url="https://example.com/v1",
        provider_api_key="test-key",
        provider_model="test-model",
        report_client=fake,  # type: ignore[arg-type]
        transport=_provider_transport(intent, answer, capture),
    )


def test_chat_understands_any_language_and_calls_sales_tool() -> None:
    fake = FakeReportClient()
    service = _chat_service(
        '{"tool":"get_sales_summary","date_from":"2025-07-01",'
        '"date_to":"2025-07-31","top_n":5,"focus":"total sales in July 2025"}',
        "July 2025 mein total sales NPR 140 thi.",
        fake,
    )

    _result = asyncio.run(service.answer("bhai July mein kitna sales hua?"))
    answer, tool_used = _result.answer, _result.tool_used

    assert tool_used == "get_sales_summary"
    assert answer == "July 2025 mein total sales NPR 140 thi."
    assert fake.sales_calls[0]["date_from"].isoformat() == "2025-07-01"
    assert fake.sales_calls[0]["date_to"].isoformat() == "2025-07-31"


def test_chat_compare_uses_latest_data_months_and_backend_difference() -> None:
    import json

    fake = FakeReportClient()
    captured: list = []
    service = _chat_service(
        '{"tool":"get_sales_summary","compare":true,"date_from":null,'
        '"date_to":null,"top_n":5,"focus":"compare sales with previous month"}',
        "July 2025 sales NPR 140 thi, June 2025 se NPR 40 zyada.",
        fake,
        capture=captured,
    )

    _result = asyncio.run(service.answer("Compare sales with the previous month"))
    answer, tool_used = _result.answer, _result.tool_used

    assert tool_used == "get_sales_summary"
    assert "40" in answer
    # latest-period probe, then current month, then previous month
    assert len(fake.sales_calls) == 3
    assert fake.sales_calls[0].get("date_from") is None
    assert fake.sales_calls[1]["date_from"].isoformat() == "2025-07-01"
    assert fake.sales_calls[2]["date_from"].isoformat() == "2025-06-01"
    answer_payload = json.loads(captured[-1]["messages"][1]["content"])
    comparison = answer_payload["tool_result"]["comparison"]
    assert comparison["current_total"] == 140.0
    assert comparison["previous_total"] == 100.0
    assert comparison["difference"] == 40.0


def test_chat_specific_product_question_uses_query_tool() -> None:
    fake = FakeReportClient()
    service = _chat_service(
        '{"tool":"query_sales_transactions","date_from":"2025-07-01",'
        '"date_to":"2025-07-31","search":"Plate","top_n":5,'
        '"focus":"total sales of Plate in July 2025"}',
        "Plate ka July 2025 mein total NPR 999 tha.",
        fake,
    )

    _result = asyncio.run(service.answer("Plate ka July mein kitna sale bhayo?"))
    answer, tool_used = _result.answer, _result.tool_used

    assert tool_used == "query_sales_transactions"
    assert "999" in answer
    query_call = fake.sales_calls[0]["query"]
    assert query_call["search"] == "Plate"
    assert query_call["date_from"].isoformat() == "2025-07-01"


def test_chat_compare_falls_back_to_latest_data_months_for_future_dates() -> None:
    fake = FakeReportClient()
    service = _chat_service(
        '{"tool":"get_sales_summary","compare":true,"date_from":"2026-11-01",'
        '"date_to":"2026-11-30","top_n":5,"focus":"compare with previous month"}',
        "July 2025 sales NPR 140 thi, June 2025 se NPR 40 zyada.",
        fake,
    )

    _result = asyncio.run(service.answer("Compare sales with the previous month"))
    _answer, tool_used = _result.answer, _result.tool_used

    assert tool_used == "get_sales_summary"
    assert fake.sales_calls[1]["date_from"].isoformat() == "2025-07-01"
    assert fake.sales_calls[2]["date_from"].isoformat() == "2025-06-01"


def test_chat_summary_with_search_is_upgraded_to_query_tool() -> None:
    fake = FakeReportClient()
    service = _chat_service(
        '{"tool":"get_sales_summary","date_from":"2025-07-01",'
        '"date_to":"2025-07-31","search":"Plate","top_n":5,'
        '"focus":"total sales of Plate in July 2025"}',
        "Plate ka total NPR 999 tha.",
        fake,
    )

    _result = asyncio.run(service.answer("Plate ka July mein kitna sale bhayo?"))
    answer, tool_used = _result.answer, _result.tool_used

    assert tool_used == "query_sales_transactions"
    assert "999" in answer


def test_chat_trial_balance_with_table_presentation() -> None:
    fake = FakeReportClient()
    service = _chat_service(
        '{"tool":"get_trial_balance","date_from":null,"date_to":null,'
        '"presentation":"table","focus":"trial balance"}',
        "Trial balance mil gaya.",
        fake,
    )

    _result = asyncio.run(service.answer("trial balance table me dikhao"))

    assert _result.tool_used == "get_trial_balance"
    assert _result.presentation == "table"
    assert _result.data is not None
    assert _result.data["total_debit_balances"] == 750.0
    assert any("trial_balance" in call for call in fake.account_calls)


def test_chat_named_ledger_falls_back_to_general_ledger() -> None:
    fake = FakeReportClient()
    service = _chat_service(
        '{"tool":"none","date_from":null,"date_to":null,"top_n":5,"focus":"ledger"}',
        "Ledger mil gaya.",
        fake,
    )

    _result = asyncio.run(service.answer("make me a ledger of Gopal Raj Khaniya - Admin Staff"))
    _answer, tool_used = _result.answer, _result.tool_used

    assert tool_used == "get_general_ledger"
    assert fake.account_calls[0]["general_ledger"]["ledger"] == "Gopal Raj Khaniya - Admin Staff"


def test_chat_data_question_falls_back_to_both_summaries() -> None:
    fake = FakeReportClient()
    service = _chat_service(
        '{"tool":"none","date_from":null,"date_to":null,"top_n":5,"focus":"sales and receivables"}',
        "Total sales aur receivables mil gaye.",
        fake,
    )

    _result = asyncio.run(service.answer("total sales aur receivables batao"))
    _answer, tool_used = _result.answer, _result.tool_used

    assert tool_used == "summaries"
    assert fake.sales_calls  # sales summary was consulted
    assert any("summary" in call for call in fake.account_calls)


def test_chat_greeting_uses_no_tool() -> None:
    fake = FakeReportClient()
    service = _chat_service(
        '{"tool":"none","date_from":null,"date_to":null,"top_n":5,"focus":"greeting"}',
        "Namaste! Kya janna chahte hain?",
        fake,
    )

    _result = asyncio.run(service.answer("hello, namaste"))
    answer, tool_used = _result.answer, _result.tool_used

    assert tool_used is None
    assert answer.startswith("Namaste")
    assert fake.sales_calls == []


def test_chat_malformed_intent_falls_back_without_tool() -> None:
    fake = FakeReportClient()
    service = _chat_service("not json at all", "Samajh nahi aaya, dobara puchein.", fake)

    _result = asyncio.run(service.answer("kuch batao"))
    answer, tool_used = _result.answer, _result.tool_used

    assert tool_used is None
    assert answer == "Samajh nahi aaya, dobara puchein."
    assert fake.sales_calls == []


def test_chat_endpoint_returns_answer_and_validation() -> None:
    fake = FakeReportClient()
    service = _chat_service(
        '{"tool":"get_sales_summary","date_from":null,"date_to":null,'
        '"top_n":5,"focus":"total sales"}',
        "Total sales NPR 140 hai.",
        fake,
    )
    app = create_app()
    app.dependency_overrides[get_chat_service] = lambda: service

    with TestClient(app) as client:
        response = client.post("/api/v1/chat", json={"message": "total sales batao"})
        assert response.status_code == 200
        assert response.json()["answer"] == "Total sales NPR 140 hai."
        assert response.json()["tool_used"] == "get_sales_summary"

        empty = client.post("/api/v1/chat", json={"message": "   "})
        assert empty.status_code == 422

        follow_up = client.post(
            "/api/v1/chat",
            json={
                "message": "only cash sales",
                "history": [{"role": "user", "content": "show sales"}],
            },
        )
        assert follow_up.status_code == 200

        invalid_history = client.post(
            "/api/v1/chat",
            json={"message": "hi", "history": [{"role": "system", "content": "x"}]},
        )
        assert invalid_history.status_code == 422

        invalid_source = client.post("/api/v1/chat", json={"message": "hi", "source": "bogus"})
        assert invalid_source.status_code == 422


def test_follow_up_history_is_included_in_intent_prompt() -> None:
    from app.services.chat import ChatTurn

    fake = FakeReportClient()
    captured: list = []
    service = _chat_service(
        '{"tool":"get_sales_summary","date_from":null,"date_to":null,'
        '"top_n":5,"presentation":"pie","focus":"sales as pie chart"}',
        "Here is the pie chart.",
        fake,
        capture=captured,
    )

    asyncio.run(
        service.answer(
            "now show it as a pie chart",
            history=[
                ChatTurn(role="user", content="Show the monthly sales register"),
                ChatTurn(role="assistant", content="Here is the monthly sales register"),
            ],
        )
    )

    intent_system = captured[0]["messages"][0]["content"]
    assert "User: Show the monthly sales register" in intent_system
    assert "Assistant: Here is the monthly sales register" in intent_system


def test_chat_trial_balance_of_named_ledger_routes_to_general_ledger() -> None:
    fake = FakeReportClient()
    service = _chat_service(
        '{"tool":"get_trial_balance","date_from":null,"date_to":null,'
        '"top_n":5,"focus":"trial balance of Ajanta Lights"}',
        "Ajanta Lights ka general ledger.",
        fake,
    )

    _result = asyncio.run(
        service.answer("show trial balance of Ajanta Lights and Electric Center - Biratnagar")
    )

    assert _result.tool_used == "get_general_ledger"
    assert fake.account_calls[0]["general_ledger"]["ledger"] == (
        "Ajanta Lights and Electric Center - Biratnagar"
    )


def test_chat_source_mode_blocks_tools_from_the_other_api() -> None:
    fake = FakeReportClient()
    service = _chat_service(
        '{"tool":"get_sales_summary","date_from":null,"date_to":null,'
        '"top_n":5,"focus":"total sales"}',
        "Sales data is not available in the configured API.",
        fake,
    )

    blocked = asyncio.run(service.answer("show total sales", source="finance"))
    assert blocked.tool_used is None
    assert fake.sales_calls == []

    allowed = asyncio.run(service.answer("show total sales", source="sales"))
    assert allowed.tool_used == "get_sales_summary"
    assert fake.sales_calls


def test_chat_sales_domain_keeps_sales_tools_for_voucher_style_questions() -> None:
    fake = FakeReportClient()
    service = _chat_service(
        '{"tool":"none","date_from":null,"date_to":null,"top_n":5,"focus":"voucher"}',
        "Voucher dekhaudaichu.",
        fake,
    )

    asyncio.run(service.answer("show transactions for KTM/0105/82-83", source="sales"))

    assert fake.sales_calls
    assert fake.account_calls == []


def test_compact_for_llm_trims_large_lists() -> None:
    from app.services.chat import _compact_for_llm

    compact = _compact_for_llm(
        {"products": [{"value": index} for index in range(100)], "total_value": 5.0}
    )

    assert compact["total_value"] == 5.0
    assert len(compact["products"]) == 13  # 12 items + a "… more" marker
    assert str(compact["products"][-1]).startswith("…")


def test_fit_llm_payload_bounds_size_and_keeps_rankings() -> None:
    import json

    from app.services.chat import _fit_llm_payload

    # A full sales summary serializes to many thousands of tokens; sent
    # as-is it overflows a local model's 4k context (Ollama truncates /
    # fails) while a cloud model answers fine. The fitted payload must
    # be bounded for every provider, with totals and rankings intact.
    big = {
        "total_value": 12345.0,
        "row_count": 999,
        "daily": [
            {"date": "2025-08-01", "value": float(i), "narration": "x" * 400} for i in range(30)
        ],
        "products": [
            {"name": f"Product {i}", "value": float(i * 100), "description": "y" * 500}
            for i in range(50)
        ],
        "nepali_monthly_ranking": [
            {"month": f"M{i}", "month_label": f"Month {i} 2082", "value": float(i)}
            for i in range(12)
        ],
    }

    fitted = _fit_llm_payload(big)

    assert len(json.dumps(fitted, ensure_ascii=False)) <= 8000
    assert fitted["total_value"] == 12345.0
    assert len(fitted["nepali_monthly_ranking"]) == 12
    assert len(fitted["daily"]) < len(big["daily"])


def test_chat_top_n_hint_is_forwarded() -> None:
    fake = FakeReportClient()
    service = _chat_service(
        '{"tool":"get_sales_summary","date_from":null,"date_to":null,'
        '"top_n":5,"focus":"top products"}',
        "Top products.",
        fake,
    )

    asyncio.run(service.answer("top 10 products in Shrawan 2025", source="sales"))

    assert fake.sales_calls[0]["top_n"] == 10
    assert fake.sales_calls[0]["nepali_month"] == "Shrawan"
    assert fake.sales_calls[0]["year"] == 2025


def test_nepali_month_hints_detect_aliases_and_typos() -> None:
    from app.services.chat import _nepali_month_hints

    # The exact canonical spelling already worked.
    assert _nepali_month_hints("show me total sales of Shrawan") == (["Shrawan"], None)
    # Common misspelling / transliterations must reach the MCP server,
    # whose Month_Name resolution handles them.
    assert _nepali_month_hints("show me total sales of shrawn") == (["Shrawan"], None)
    assert _nepali_month_hints("sales in Saun") == (["Shrawan"], None)
    assert _nepali_month_hints("sales in shravan 2082") == (["Shrawan"], 2082)
    assert _nepali_month_hints("total sales of Bhadra") == (["Bhadra"], None)
    # Unrelated English words are not months.
    assert _nepali_month_hints("total sales in march") == ([], None)
    assert _nepali_month_hints("show monthly sales") == ([], None)


def test_chat_month_name_in_search_is_period_not_entity() -> None:
    # Reproduces the local Ollama (qwen2.5:7b) intent shape: it files the
    # month under "search" and picks the query tool. Forwarding that
    # search makes the MCP tool return zero rows ("No data available")
    # even though the month has sales; a stronger model leaves search
    # null. The backend must treat the month as a period filter instead.
    fake = FakeReportClient()
    service = _chat_service(
        '{"tool":"query_sales_transactions","date_from":null,'
        '"date_to":"2026-12-08","top_n":5,"search":"Bhadra",'
        '"focus":"total sales of Bhadra"}',
        "Total sales of Bhadra are NPR 240.",
        fake,
    )

    result = asyncio.run(service.answer("total sales of Bhadra", source="sales"))

    assert result.tool_used == "get_sales_summary"
    assert fake.sales_calls and all("query" not in call for call in fake.sales_calls)
    assert fake.sales_calls[0]["nepali_month"] == "Bhadra"
    assert "search" not in fake.sales_calls[0]


def test_chat_shrawn_typo_reaches_mcp_as_shrawan() -> None:
    fake = FakeReportClient()
    service = _chat_service(
        '{"tool":"get_sales_summary","date_from":null,"date_to":null,'
        '"top_n":5,"focus":"total sales of Shrawan"}',
        "Total sales of Shrawan are NPR 240.",
        fake,
    )

    result = asyncio.run(service.answer("show me total sales of shrawn", source="sales"))

    assert result.tool_used == "get_sales_summary"
    assert fake.sales_calls[0]["nepali_month"] == "Shrawan"


def test_chat_explicit_dates_override_model_guess() -> None:
    # A small local model commonly guesses the current year for an
    # explicit past period. Dates written in the question itself are
    # unambiguous, so they win over the model's range on every provider.
    fake = FakeReportClient()
    service = _chat_service(
        '{"tool":"get_sales_summary","date_from":"2026-07-01",'
        '"date_to":"2026-07-31","top_n":5,"focus":"total sales in July 2025"}',
        "July 2025 sales are NPR 140.",
        fake,
    )

    asyncio.run(service.answer("total sales in July 2025", source="sales"))

    assert fake.sales_calls[0]["date_from"].isoformat() == "2025-07-01"
    assert fake.sales_calls[0]["date_to"].isoformat() == "2025-07-31"


def test_chat_steps_use_tight_token_caps() -> None:
    # Intent JSON needs far fewer tokens than the final answer. Tight
    # per-step caps keep a stuck local generation from queueing in
    # Ollama ahead of the next request.
    fake = FakeReportClient()
    capture: list = []
    service = _chat_service(
        '{"tool":"get_sales_summary","date_from":null,"date_to":null,'
        '"top_n":5,"focus":"total sales"}',
        "Total sales are NPR 240.",
        fake,
        capture,
    )

    asyncio.run(service.answer("total sales", source="sales"))

    assert [body["max_tokens"] for body in capture] == [256, 512]


def _read_timeout(extensions: dict) -> float:
    timeout = extensions.get("timeout")
    read = timeout.get("read") if isinstance(timeout, dict) else getattr(timeout, "read", None)
    return float(getattr(read, "read", read))


def test_local_ollama_uses_native_api_with_long_timeout() -> None:
    # Ollama's OpenAI-compatible endpoint ignores `options`, so num_ctx
    # stayed at the 4096 default and the model unloaded between calls;
    # slow CPU prefill+generation then exceeded the cloud timeout and
    # surfaced as "AI chat service unavailable". Local Ollama must go
    # through the native /api/chat endpoint with the long timeout floor.
    import json

    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        seen.append(
            {
                "path": request.url.path,
                "body": body,
                "read_timeout": _read_timeout(request.extensions),
            }
        )
        system = body["messages"][0]["content"]
        content = (
            '{"tool":"none","focus":"greeting"}'
            if system.startswith("You extract intent")
            else "Hello from local Ollama."
        )
        return httpx.Response(
            200,
            json={"message": {"content": content}, "prompt_eval_count": 10, "eval_count": 5},
        )

    service = ChatService(
        providers=[
            ProviderConfig(
                "http://localhost:11434/v1", "ollama", "qwen2.5:7b", name="ollama"
            )
        ],
        report_client=FakeReportClient(),  # type: ignore[arg-type]
        timeout_seconds=5.0,
        transport=httpx.MockTransport(handler),
    )

    result = asyncio.run(service.answer("hi", provider="ollama"))

    assert result.answer == "Hello from local Ollama."
    assert result.provider_used == "ollama"
    assert [call["path"] for call in seen] == ["/api/chat", "/api/chat"]
    assert [call["body"]["options"]["num_predict"] for call in seen] == [256, 512]
    assert all(call["body"]["options"]["num_ctx"] == 8192 for call in seen)
    assert all(call["body"]["keep_alive"] == "30m" for call in seen)
    # 5s service timeout must not cut off slow local generation.
    assert all(call["read_timeout"] >= 180 for call in seen)


def test_provider_timeout_selection() -> None:
    service = _chat_service("{}", "ok", FakeReportClient())
    cloud = service._providers[0]
    assert service._timeout_for(cloud) == service._timeout_seconds

    local = ProviderConfig("http://127.0.0.1:11434/v1", "ollama", "qwen2.5:7b", name="ollama")
    assert service._timeout_for(local) >= 180

    explicit = ProviderConfig(
        "http://localhost:11434/v1", "ollama", "qwen2.5:7b", name="ollama", timeout_seconds=42.0
    )
    assert service._timeout_for(explicit) == 42.0


def test_provider_transport_failure_carries_error_type() -> None:
    # Failures must be diagnosable from logs: a timeout, a refused
    # connection and an HTTP error status are different problems.
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    service = ChatService(
        provider_base_url="https://example.com/v1",
        provider_api_key="test-key",
        provider_model="test-model",
        report_client=FakeReportClient(),  # type: ignore[arg-type]
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(_ProviderAttemptError) as excinfo:
        asyncio.run(
            service._complete_via(
                service._providers[0], [{"role": "user", "content": "hi"}]
            )
        )

    assert excinfo.value.error_type == "ReadTimeout"
    assert excinfo.value.status_code is None


def test_multi_question_messages_are_split() -> None:
    from app.services.chat import _split_questions

    assert _split_questions("Show monthly sales") == ["Show monthly sales"]
    assert _split_questions("What is the total sales? And how many units?") == [
        "What is the total sales?",
        "And how many units?",
    ]
    assert _split_questions("1. Show sales\n2. Show quantity\n3. Show groups") == [
        "Show sales",
        "Show quantity",
        "Show groups",
    ]


def test_history_transcript_is_limited_and_truncated() -> None:
    from app.services.chat import ChatTurn, _history_transcript

    history = [ChatTurn(role="user", content=f"question {index}") for index in range(10)]
    lines = _history_transcript(history).splitlines()

    assert len(lines) == 6
    assert lines[0] == "User: question 4"
    assert "question 0" not in "\n".join(lines)

    long = _history_transcript([ChatTurn(role="assistant", content="x" * 2000)])
    assert long.endswith("…")
    assert len(long) < 700


def _fallback_transport(
    primary_status: int, attempts: list[str], fallback_status: int = 200
) -> httpx.MockTransport:
    import json

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        model = body["model"]
        attempts.append(model)
        if model == "primary-model":
            return httpx.Response(primary_status, json={"error": "primary unavailable"})
        if fallback_status != 200:
            return httpx.Response(fallback_status, json={"error": "fallback unavailable"})
        system = body["messages"][0]["content"]
        if system.startswith("You extract intent"):
            content = '{"tool":"none","focus":"greeting"}'
        else:
            content = "Hello from fallback."
        if request.url.path.endswith("/api/chat"):
            # Native Ollama shape (local fallback provider).
            return httpx.Response(
                200,
                json={
                    "message": {"content": content},
                    "prompt_eval_count": 10,
                    "eval_count": 5,
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    return httpx.MockTransport(handler)


def _fallback_service(primary_status: int, attempts: list[str], fallback_status: int = 200):
    return ChatService(
        providers=[
            ProviderConfig(
                "https://primary.example/v1", "primary-key", "primary-model", name="openrouter"
            ),
            ProviderConfig(
                "http://localhost:11434/v1", "ollama", "fallback-model", name="ollama"
            ),
        ],
        report_client=FakeReportClient(),
        transport=_fallback_transport(primary_status, attempts, fallback_status),
    )


def test_exhausted_primary_switches_to_fallback_and_stays_demoted() -> None:
    attempts: list[str] = []
    service = _fallback_service(402, attempts)

    result = asyncio.run(service.answer("hi"))

    assert result.answer == "Hello from fallback."
    # 402 demotes the primary: intent tries it once, the answer call goes
    # straight to the fallback instead of paying another failed request.
    assert attempts.count("primary-model") == 1
    assert attempts.count("fallback-model") == 2


def test_transient_primary_failure_falls_back_without_demotion() -> None:
    attempts: list[str] = []
    service = _fallback_service(500, attempts)

    result = asyncio.run(service.answer("hi"))

    assert result.answer == "Hello from fallback."
    # 500 is transient: each completion still tries the primary first.
    assert attempts.count("primary-model") == 2
    assert attempts.count("fallback-model") == 2


def test_all_providers_exhausted_raises_provider_error() -> None:
    attempts: list[str] = []
    service = _fallback_service(402, attempts, fallback_status=429)

    with pytest.raises(ChatProviderError):
        asyncio.run(service.answer("hi"))


def test_provider_tab_selects_only_that_provider_and_reports_usage() -> None:
    attempts: list[str] = []
    service = _fallback_service(402, attempts)

    result = asyncio.run(service.answer("hi", provider="ollama"))

    assert result.answer == "Hello from fallback."
    assert result.provider_used == "ollama"
    assert attempts.count("primary-model") == 0
    assert attempts.count("fallback-model") == 2
    # Usage sums both completions (intent + answer): 15 + 15.
    assert result.usage.total_tokens == 30
    assert result.usage.prompt_tokens == 20
    assert result.usage.completion_tokens == 10
    assert result.usage_by_provider["ollama"].total_tokens == 30


def test_provider_tab_does_not_fallback_when_selected_provider_is_exhausted() -> None:
    attempts: list[str] = []
    service = _fallback_service(402, attempts)

    with pytest.raises(ChatProviderError):
        asyncio.run(service.answer("hi", provider="openrouter"))

    assert attempts.count("primary-model") == 1
    assert attempts.count("fallback-model") == 0


def test_unconfigured_provider_tab_raises_not_configured() -> None:
    attempts: list[str] = []
    service = _fallback_service(200, attempts)

    with pytest.raises(ChatNotConfiguredError):
        asyncio.run(service.answer("hi", provider="openai"))


def test_chat_endpoint_provider_tab_returns_provider_and_usage() -> None:
    attempts: list[str] = []
    service = _fallback_service(402, attempts)
    app = create_app()
    app.dependency_overrides[get_chat_service] = lambda: service

    with TestClient(app) as client:
        response = client.post("/api/v1/chat", json={"message": "hi", "provider": "ollama"})
        bogus = client.post("/api/v1/chat", json={"message": "hi", "provider": "bogus"})

    assert response.status_code == 200
    body = response.json()
    assert body["provider_used"] == "ollama"
    assert body["usage"]["total_tokens"] == 30
    assert body["usage_by_provider"]["ollama"]["prompt_tokens"] == 20
    assert bogus.status_code == 422


def test_login_accepts_dummy_dev_credentials() -> None:
    with TestClient(create_app()) as client:
        ok = client.post("/api/v1/auth/login", json={"username": "admin", "password": "admin123"})
        wrong = client.post("/api/v1/auth/login", json={"username": "admin", "password": "wrong"})

    assert ok.status_code == 200
    assert ok.json()["mode"] == "development"
    assert ok.json()["success"] is True
    assert wrong.status_code == 401
