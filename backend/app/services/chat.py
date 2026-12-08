"""AI chat orchestration over the MCP reporting tools.

The user may ask anything, in any language and any phrasing. Flow:

1. The provider model extracts a structured intent (which reporting tool,
   which date range, how many rows, and exactly what was asked).
2. The backend executes that one tool through the MCP middleware — the
   model never sees raw accounting APIs and never invents numbers.
3. The model answers from the tool result only: same language as the user,
   only what was asked, briefly, and it says so when the data has no answer.

Provider selection: OpenRouter when its key is set, otherwise the
OpenAI-compatible local endpoint (Ollama). Keys stay server-side.
"""

import asyncio
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import structlog

from app.core.config import Settings, get_settings
from app.services.mcp_reports import (
    MCPReportClient,
    ReportingNotConfiguredError,
    ReportingUnavailableError,
    get_report_client,
)

log = structlog.get_logger(__name__)

_KATHMANDU = ZoneInfo("Asia/Kathmandu")
_TOOLS = {
    "get_sales_summary",
    "get_account_summary",
    "query_sales_transactions",
    "query_account_transactions",
    "get_trial_balance",
    "none",
}
_PRESENTATIONS = {"text", "table", "bar", "line", "pie"}
# When a data source is configured, the chat may only use its tools.
_SOURCE_TOOLS: dict[str, set[str]] = {
    "sales": {"get_sales_summary", "query_sales_transactions", "none"},
    "finance": {
        "get_account_summary",
        "query_account_transactions",
        "get_trial_balance",
        "none",
    },
    # No upstream API or domain tools exist yet for these.
    "purchase": {"none"},
    "inventory": {"none"},
    "tax": {"none"},
}


class ChatNotConfiguredError(RuntimeError):
    """Raised when no AI provider is configured."""


class ChatProviderError(RuntimeError):
    """Raised when the AI provider is unreachable or returns invalid data."""


@dataclass(frozen=True)
class ChatAnswer:
    answer: str
    tool_used: str | None
    data: dict[str, Any] | None = None
    presentation: str = "text"


@dataclass(frozen=True)
class ChatIntent:
    tool: str = "none"
    date_from: date | None = None
    date_to: date | None = None
    top_n: int = 5
    focus: str = ""
    compare: bool = False
    prev_date_from: date | None = None
    prev_date_to: date | None = None
    search: str | None = None
    account_group: str | None = None
    account_type: str | None = None
    source: str | None = None
    presentation: str = "text"


@dataclass(frozen=True)
class ChatTurn:
    """One earlier message, used to resolve follow-up questions."""

    role: str
    content: str


_DATA_QUESTION_TERMS = (
    "sales",
    "ledger",
    "khata",
    "account",
    "balance",
    "receivable",
    "payable",
    "outstanding",
    "debtor",
    "creditor",
    "customer",
    "supplier",
    "product",
    "purchase",
    "cash",
    "bank",
    "expense",
    "income",
    "transaction",
    "payment",
    "receipt",
    "bikri",
    "udhaar",
    "bakya",
    "hisab",
    "amount",
)
_ENTITY_PATTERNS = (
    r"ledger\s+of\s+(.+)$",
    r"trial\s+balance\s+of\s+(.+)$",
    r"khata\s+(?:of|:)?\s*(.+)$",
    r"^(.+?)\s+ka\s+(?:ledger|khata)\b",
    r"^(.+?)\s+ko\s+(?:ledger|khata)\b",
)

_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
_HINGLISH_MARKERS = {
    "kati", "kasto", "bhayo", "bhae", "chha", "huncha", "hunchha", "garna",
    "gareko", "garne", "dekha", "dikhao", "batao", "bata", "kura", "pani",
    "malai", "hamro", "hami", "tapai", "timro", "mero", "ramro", "pichle",
    "mahina", "bikri", "udhaar", "khata", "hisab", "kitna", "kaisa", "kaise",
    "mein", "nahi", "karo", "kya", "mujhe", "tum", "hum", "yeh", "woh",
    "aur", "abhi", "jankari", "chahiye", "sabai", "thik", "hai",
}


def _reply_language_hint(question: str) -> str:
    """Best-effort label of the language the answer should mirror."""
    if _DEVANAGARI.search(question):
        return "Nepali (Devanagari script)"
    words = set(re.findall(r"[a-zA-Z]+", question.lower()))
    if words & _HINGLISH_MARKERS:
        return "Hinglish (Roman script, mixed English and Hindi/Nepali)"
    return "English"


def _extract_entity(question: str) -> str | None:
    """Best-effort named-entity extraction for ledger/khata questions."""
    lowered = question.strip()
    for pattern in _ENTITY_PATTERNS:
        match = re.search(pattern, lowered, flags=re.IGNORECASE)
        if match:
            entity = match.group(1).strip().strip(" ?.!")
            entity = re.sub(
                r"^(make me a|show me|give me|batao|please)\s+",
                "",
                entity,
                flags=re.IGNORECASE,
            ).strip(" ?.!")
            return entity[:100] or None
    return None


def _is_data_question(question: str) -> bool:
    lowered = question.lower()
    return any(term in lowered for term in _DATA_QUESTION_TERMS)


_HISTORY_TURNS = 6
_HISTORY_MESSAGE_CHARS = 600


def _history_transcript(history: Sequence[ChatTurn]) -> str:
    """Render recent turns for the intent prompt, bounded in size."""
    turns = [turn for turn in history if turn.content.strip()][-_HISTORY_TURNS:]
    if not turns:
        return "(none)"
    lines: list[str] = []
    for turn in turns:
        speaker = "User" if turn.role == "user" else "Assistant"
        text = " ".join(turn.content.split())
        if len(text) > _HISTORY_MESSAGE_CHARS:
            text = text[:_HISTORY_MESSAGE_CHARS].rstrip() + "…"
        lines.append(f"{speaker}: {text}")
    return "\n".join(lines)


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def parse_intent(text: str) -> ChatIntent:
    """Parse the model's intent reply; any failure degrades to ``none``."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return ChatIntent()
    try:
        raw = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return ChatIntent()
    if not isinstance(raw, dict):
        return ChatIntent()
    tool = raw.get("tool")
    if tool not in _TOOLS:
        tool = "none"
    try:
        top_n = int(raw.get("top_n") or 5)
    except (TypeError, ValueError):
        top_n = 5
    focus = raw.get("focus")

    def optional_text(key: str) -> str | None:
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:100]
        return None

    presentation = raw.get("presentation")
    return ChatIntent(
        tool=str(tool),
        presentation=presentation if presentation in _PRESENTATIONS else "text",
        date_from=_parse_date(raw.get("date_from")),
        date_to=_parse_date(raw.get("date_to")),
        top_n=min(max(top_n, 1), 20),
        focus=str(focus)[:200] if isinstance(focus, str) else "",
        compare=raw.get("compare") is True,
        prev_date_from=_parse_date(raw.get("prev_date_from")),
        prev_date_to=_parse_date(raw.get("prev_date_to")),
        search=optional_text("search"),
        account_group=optional_text("account_group"),
        account_type=optional_text("account_type"),
        source=optional_text("source"),
    )


_INTENT_PROMPT = """You extract intent from a user's accounting question.
The user may write in any language (English, Nepali, Hinglish, etc.) and in
any style — informal, spoken, or mixed. Understand the intent, not keywords.

Recent conversation (oldest first; "(none)" for the first message):
{history}

If the new question is a follow-up, carry over the previous turn's details:
- "show it as a table/pie/line/bar" keeps the previous tool and filters and
  changes only "presentation".
- "only cash sales", "same for last month", "and receivables?" keep the
  previous tool, "search", "account_group", "source" and "top_n" and change
  only what the new question asks (for example the date range).
- A question with a new topic stands alone: do not reuse previous details.

{source_rule}

Return ONLY a JSON object, no other text:
{{"tool": "...", "date_from": "YYYY-MM-DD" or null,
"date_to": "YYYY-MM-DD" or null, "top_n": 5, "compare": false,
"prev_date_from": "YYYY-MM-DD" or null, "prev_date_to": "YYYY-MM-DD" or null,
"search": "product/ledger text or null", "account_group": null,
"account_type": null, "source": null, "presentation": "text",
"focus": "brief English phrase of exactly what the user wants to know"}}
Set "compare": true when the user compares two periods (e.g. "compare sales
with the previous month"). Then date_from/date_to is the recent period and
prev_date_from/prev_date_to is the earlier period if the user named it,
otherwise nulls.

Tools:
- "get_sales_summary": sales totals, monthly sales, top products,
  sales-by-product/group, sales register questions.
- "get_account_summary": receivables, payables, outstanding balances,
  debit/credit totals, account-group or ledger questions.
- "query_sales_transactions": a specific product, product group, or date
  detail. Put the product/group words in "search".
- "query_account_transactions": a specific party/ledger, account group,
  voucher source, or transaction detail. Put the party/ledger words in
  "search", the group in "account_group", kind in "account_type"
  (Assets/Liabilities/Income/Expenditure), voucher kind in "source".
- "get_trial_balance": a company-wide trial balance or ledger-wise closing
  balances. Use it only when no specific party/ledger is named.
Presentation: "table" if the user asks for a table/list/talika; "pie" for
pie/donut; "line" for line/trend graph; "bar" for bar/graph/chart;
otherwise "text".
- "none": greetings or anything not needing company data.
Prefer the query tools whenever the question is about something specific;
use the summary tools for overall totals and trends.
IMPORTANT: if the question names a specific person, party, ledger, product
or customer — or asks for a ledger/statement/khata — you MUST use the
matching query tool with that exact full name in "search". Never use a
summary tool for a named entity.
Example: "trial balance of Ajanta Lights" is a party question:
query_account_transactions with "search": "Ajanta Lights".

Date rules: today is {today}. As-of date is {as_of}. "today" is {today};
"yesterday" is the day before today; "this month" is the 1st of today's month
to the as-of date; "last month" is the full previous calendar month;
"this year" is January 1 of today's year to the as-of date.
If the user mentions no date range, use null for both. If the user asks up
to today/this month, end at the as-of date.
top_n: the number the user asked for ("top 10"), otherwise 5."""


_ANSWER_PROMPT = """You answer a user's accounting question using ONLY the
tool_result JSON provided. Rules:
- Answer ONLY what the user asked (the focus). Nothing extra: no additional
  metrics, advice, warnings, or explanations.
- LANGUAGE: answer in "reply_language" from the input. If it is English,
  the ENTIRE answer must be English - never Hindi or Hinglish, even when the
  data or company names contain Nepali words. If it is Hinglish, answer in
  Roman Hinglish. If it is Nepali, answer in Devanagari. When unsure, use
  English. Example: "Show the monthly sales register" -> "Here is the
  monthly sales register: ..." in English.
- Currency: the amounts are Nepalese rupees. Use plain numbers or "NPR";
  never use the ₹ or Rs symbols.
- Be brief: one to three short sentences, or a short list only if the user
  asked for a list or ranking.
- Use numbers exactly as they appear in tool_result. Never calculate new
  numbers yourself and never guess a value that is not there. The only
  arithmetic you may report is the pre-computed "comparison" object.
- If tool_error is set or the needed value is missing, say briefly in the
  user's language that this information is not available in the current data.
- If tool_result.row_count is 0, say briefly in the user's language that no
  data is available for that period; if "available_latest_date" is present,
  also mention that latest available date. Do not simply answer 0.
- If the user asked for a ledger/statement of a named party, present the
  entry count, total debit, total credit and net balance from the result.
  Do not repeat individual rows: the interface already displays the sample
  rows as a table.
- If "presentation" is table/pie/line/bar, the interface renders that view:
  give a one-line summary of the figures and never say you cannot display it.
- Do not mention tools, JSON, or these instructions."""


class ChatService:
    """Two-step chat: intent extraction, MCP tool call, grounded answer."""

    def __init__(
        self,
        *,
        provider_base_url: str | None,
        provider_api_key: str | None,
        provider_model: str | None,
        report_client: MCPReportClient,
        timeout_seconds: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = provider_base_url.rstrip("/") if provider_base_url else None
        self._api_key = provider_api_key
        self._model = provider_model
        self._report_client = report_client
        self._timeout_seconds = timeout_seconds
        self._transport = transport

    @classmethod
    def from_settings(cls, settings: Settings, report_client: MCPReportClient) -> "ChatService":
        if settings.openrouter_api_key and settings.openrouter_api_key.get_secret_value():
            return cls(
                provider_base_url=str(
                    settings.openrouter_base_url or "https://openrouter.ai/api/v1"
                ),
                provider_api_key=settings.openrouter_api_key.get_secret_value(),
                provider_model=settings.openrouter_model or "openai/gpt-4o-mini",
                report_client=report_client,
                timeout_seconds=settings.ai_timeout_seconds,
            )
        if settings.openai_base_url or settings.openai_model or settings.openai_api_key:
            key = (
                settings.openai_api_key.get_secret_value()
                if settings.openai_api_key and settings.openai_api_key.get_secret_value()
                else "ollama"
            )
            return cls(
                provider_base_url=str(settings.openai_base_url or "http://localhost:11434/v1"),
                provider_api_key=key,
                provider_model=settings.openai_model or "qwen2.5:7b",
                report_client=report_client,
                timeout_seconds=settings.ai_timeout_seconds,
            )
        return cls(
            provider_base_url=None,
            provider_api_key=None,
            provider_model=None,
            report_client=report_client,
            timeout_seconds=settings.ai_timeout_seconds,
        )

    async def _complete(self, messages: list[dict[str, str]]) -> str:
        if not self._base_url or not self._model:
            raise ChatNotConfiguredError("no AI provider is configured")
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds, transport=self._transport
            ) as client:
                payload: dict[str, Any] = {
                    "model": self._model,
                    "messages": messages,
                    "temperature": 0,
                }
                if "11434" in self._base_url:
                    # Local Ollama defaults to a small context window.
                    payload["options"] = {"num_ctx": 8192}
                response = await client.post(
                    f"{self._base_url}/chat/completions",
                    headers=headers,
                    json=payload,
                )
        except httpx.HTTPError as exc:
            raise ChatProviderError("AI provider request failed") from exc
        if response.status_code != 200:
            log.warning("chat_provider_http_error", status=response.status_code)
            raise ChatProviderError("AI provider returned an error")
        try:
            content = response.json()["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ChatProviderError("AI provider returned invalid data") from exc
        if not isinstance(content, str) or not content.strip():
            raise ChatProviderError("AI provider returned empty content")
        return content

    async def _sales_comparison(self, intent: ChatIntent) -> dict[str, Any]:
        """Fetch two sales periods and compute the difference in backend code.

        Explicit periods are honored only when they overlap the latest data
        available; otherwise (e.g. "last month" when the source lags) the
        comparison falls back to the latest two months present in the data.
        """
        client = self._report_client
        latest = await client.sales_summary(top_n=1)
        latest_end = latest.period_end
        explicit = intent.date_from and intent.date_to
        if explicit and latest_end is not None and intent.date_from <= latest_end:
            cur_from, cur_to = intent.date_from, intent.date_to
            if intent.prev_date_from and intent.prev_date_to:
                prev_from, prev_to = intent.prev_date_from, intent.prev_date_to
            else:
                span = (cur_to - cur_from).days
                prev_to = cur_from - timedelta(days=1)
                prev_from = prev_to - timedelta(days=span)
        elif latest_end is not None:
            cur_to = latest_end
            cur_from = cur_to.replace(day=1)
            prev_to = cur_from - timedelta(days=1)
            prev_from = prev_to.replace(day=1)
        else:
            return {"row_count": 0, "comparison": None}

        current, previous = await asyncio.gather(
            client.sales_summary(date_from=cur_from, date_to=cur_to, top_n=intent.top_n),
            client.sales_summary(date_from=prev_from, date_to=prev_to, top_n=intent.top_n),
        )
        difference = Decimal(str(current.total_value)) - Decimal(str(previous.total_value))
        if previous.total_value:
            percent_change = float(
                (difference / Decimal(str(previous.total_value)) * 100).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
            )
        else:
            percent_change = None
        return {
            "current_period": {
                "date_from": cur_from.isoformat(),
                "date_to": cur_to.isoformat(),
                "summary": current.model_dump(mode="json"),
            },
            "previous_period": {
                "date_from": prev_from.isoformat(),
                "date_to": prev_to.isoformat(),
                "summary": previous.model_dump(mode="json"),
            },
            "comparison": {
                "current_total": current.total_value,
                "previous_total": previous.total_value,
                "difference": float(difference.quantize(Decimal("0.01"))),
                "percent_change": percent_change,
            },
        }

    async def answer(
        self,
        question: str,
        *,
        as_of_date: date | None = None,
        history: Sequence[ChatTurn] = (),
        source: str | None = None,
    ) -> ChatAnswer:
        today = datetime.now(_KATHMANDU).date()
        effective_to = as_of_date or today
        allowed_tools = _SOURCE_TOOLS.get(source or "")
        if allowed_tools is not None:
            source_rule = (
                f"Active data source: {source}. You may ONLY use these tools: "
                + ", ".join(sorted(allowed_tools - {"none"}))
                + '. If the question asks for data from another source, return "tool": "none".'
            )
        else:
            source_rule = "Active data source: all reporting tools are available."
        intent_text = await self._complete(
            [
                {
                    "role": "system",
                    "content": _INTENT_PROMPT.format(
                        today=today.isoformat(),
                        as_of=effective_to.isoformat(),
                        history=_history_transcript(history),
                        source_rule=source_rule,
                    ),
                },
                {"role": "user", "content": question},
            ]
        )
        intent = parse_intent(intent_text)
        if intent.search and not intent.compare:
            # A named product/party needs the query tools, even if the model
            # picked a summary: summaries cannot answer entity questions.
            upgraded = {
                "get_sales_summary": "query_sales_transactions",
                "get_account_summary": "query_account_transactions",
                "get_trial_balance": "query_account_transactions",
            }.get(intent.tool)
            if upgraded:
                intent = ChatIntent(
                    tool=upgraded,
                    date_from=intent.date_from,
                    date_to=intent.date_to,
                    top_n=intent.top_n,
                    focus=intent.focus,
                    search=intent.search,
                    account_group=intent.account_group,
                    account_type=intent.account_type,
                    source=intent.source,
                    presentation=intent.presentation,
                )
        if intent.tool in ("none", "get_trial_balance"):
            entity = _extract_entity(question)
            if entity:
                intent = ChatIntent(
                    tool="query_account_transactions",
                    date_from=intent.date_from,
                    date_to=intent.date_to,
                    top_n=intent.top_n,
                    focus=intent.focus or question,
                    search=entity,
                    presentation=intent.presentation,
                )

        restricted = allowed_tools is not None and intent.tool not in allowed_tools
        if restricted:
            intent = ChatIntent(tool="none", focus=intent.focus, presentation=intent.presentation)

        tool_used: str | None = None
        tool_data: dict[str, Any] | None = None
        tool_error: str | None = (
            "requested data is not available in the configured API" if restricted else None
        )
        if intent.tool != "none":
            try:
                if intent.tool == "get_sales_summary" and intent.compare:
                    tool_data = await self._sales_comparison(intent)
                elif intent.tool == "get_sales_summary":
                    result = await self._report_client.sales_summary(
                        date_from=intent.date_from, date_to=intent.date_to, top_n=intent.top_n
                    )
                    tool_data = result.model_dump(mode="json")
                    if result.row_count == 0:
                        try:
                            latest = await self._report_client.sales_summary()
                            if latest.period_end is not None:
                                tool_data["available_latest_date"] = latest.period_end.isoformat()
                        except ReportingUnavailableError:
                            pass
                elif intent.tool == "query_sales_transactions":
                    tool_data = await self._report_client.sales_query(
                        date_from=intent.date_from,
                        date_to=intent.date_to,
                        search=intent.search,
                        top_n=intent.top_n,
                        limit=20,
                    )
                elif intent.tool == "query_account_transactions":
                    tool_data = await self._report_client.account_query(
                        date_from=intent.date_from,
                        date_to=intent.date_to,
                        search=intent.search,
                        account_group=intent.account_group,
                        account_type=intent.account_type,
                        source=intent.source,
                        top_n=intent.top_n,
                        limit=20,
                    )
                elif intent.tool == "get_trial_balance":
                    tool_data = await self._report_client.trial_balance(
                        date_from=intent.date_from,
                        date_to=intent.date_to,
                        account_group=intent.account_group,
                        limit=100,
                    )
                else:
                    result = await self._report_client.account_summary(
                        date_from=intent.date_from, date_to=intent.date_to, top_n=intent.top_n
                    )
                    tool_data = result.model_dump(mode="json")
                tool_used = intent.tool
            except ReportingNotConfiguredError:
                tool_error = "accounting API is not configured"
            except ReportingUnavailableError:
                tool_error = "reporting service unavailable"

        elif _is_data_question(question) and not restricted:
            # Intent said "none" but the question is clearly about company
            # data: fall back to the active source's summary (or both when no
            # source is configured) instead of answering empty.
            try:
                if source == "sales":
                    sales = await self._report_client.sales_summary(
                        date_from=intent.date_from, date_to=intent.date_to, top_n=10
                    )
                    tool_data = {"sales_summary": sales.model_dump(mode="json")}
                    tool_used = "get_sales_summary"
                elif source == "finance":
                    account = await self._report_client.account_summary(
                        date_from=intent.date_from, date_to=intent.date_to, top_n=10
                    )
                    tool_data = {"account_summary": account.model_dump(mode="json")}
                    tool_used = "get_account_summary"
                else:
                    sales, account = await asyncio.gather(
                        self._report_client.sales_summary(
                            date_from=intent.date_from, date_to=intent.date_to, top_n=10
                        ),
                        self._report_client.account_summary(
                            date_from=intent.date_from, date_to=intent.date_to, top_n=10
                        ),
                    )
                    tool_data = {
                        "sales_summary": sales.model_dump(mode="json"),
                        "account_summary": account.model_dump(mode="json"),
                    }
                    tool_used = "summaries"
            except ReportingNotConfiguredError:
                tool_error = "accounting API is not configured"
            except ReportingUnavailableError:
                tool_error = "reporting service unavailable"

        answer_text = await self._complete(
            [
                {"role": "system", "content": _ANSWER_PROMPT},
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "question": question,
                            "reply_language": _reply_language_hint(question),
                            "focus": intent.focus or question,
                            "presentation": intent.presentation,
                            "tool_used": tool_used,
                            "tool_error": tool_error,
                            "tool_result": tool_data,
                        },
                        ensure_ascii=False,
                    ),
                },
            ]
        )
        return ChatAnswer(
            answer=answer_text.strip(),
            tool_used=tool_used,
            data=tool_data,
            presentation=intent.presentation,
        )


@lru_cache
def get_chat_service() -> ChatService:
    """Return the process-wide chat service."""
    return ChatService.from_settings(get_settings(), get_report_client())
