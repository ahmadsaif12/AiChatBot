"""AI chat orchestration over the MCP reporting tools.

The user may ask anything, in any language and any phrasing. Flow:

1. The provider model extracts a structured intent (which reporting tool,
   which date range, how many rows, and exactly what was asked).
2. The backend executes that one tool through the MCP middleware — the
   model never sees raw accounting APIs and never invents numbers.
3. The model answers from the tool result only: same language as the user,
   only what was asked, briefly, and it says so when the data has no answer.

Provider selection: configured providers are tried in order — OpenRouter
when its key is set, then the OpenAI-compatible endpoint (Ollama local by
default). A provider that fails with 401/402/403/429 (key expired, credits
finished, quota/rate-limited) is demoted for a cooldown and traffic switches
to the next provider; transient errors fall back for that request only.
Keys stay server-side.
"""

import asyncio
import json
import re
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import structlog

from app.core.config import Settings, get_settings
from app.services.chat_cache import ChatResponseCache, cache_tenant_id, get_chat_cache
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
    "get_general_ledger",
    "none",
}
_PRESENTATIONS = {"text", "table", "bar", "line", "area", "pie"}
# When a data source is configured, the chat may only use its tools.
_SOURCE_TOOLS: dict[str, set[str]] = {
    "sales": {"get_sales_summary", "query_sales_transactions", "none"},
    "finance": {
        "get_account_summary",
        "query_account_transactions",
        "get_trial_balance",
        "get_general_ledger",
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


@dataclass
class ChatUsage:
    """Token consumption of one or more provider completions."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float | None = None

    def add(self, other: "ChatUsage") -> "ChatUsage":
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.total_tokens += other.total_tokens
        if other.cost_usd is not None:
            self.cost_usd = (self.cost_usd or 0.0) + other.cost_usd
        return self


def _usage_from_response(data: Any) -> ChatUsage:
    """Extract usage from an OpenAI-compatible completion response."""
    if not isinstance(data, dict) or not isinstance(data.get("usage"), dict):
        return ChatUsage()
    raw: dict[str, Any] = data["usage"]

    def _int(*keys: str) -> int:
        for key in keys:
            try:
                return int(raw[key])
            except (KeyError, TypeError, ValueError):
                continue
        return 0

    prompt = _int("prompt_tokens", "input_tokens")
    completion = _int("completion_tokens", "output_tokens")
    total = _int("total_tokens") or prompt + completion
    cost = raw.get("cost", raw.get("cost_usd"))
    return ChatUsage(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
        cost_usd=float(cost) if isinstance(cost, (int, float)) else None,
    )


@dataclass(frozen=True)
class _CompletionResult:
    content: str
    provider_name: str | None
    usage: ChatUsage


@dataclass(frozen=True)
class ChatAnswer:
    answer: str
    tool_used: str | None
    data: dict[str, Any] | None = None
    presentation: str = "text"
    provider_used: str | None = None
    usage: ChatUsage = field(default_factory=ChatUsage)
    usage_by_provider: dict[str, ChatUsage] = field(default_factory=dict)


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
    min_daily_value: float | None = None
    max_daily_value: float | None = None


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
    r"ledger\s+(?:of|for)\s+(.+)$",
    r"trial\s+balance\s+of\s+(.+)$",
    r"khata\s+(?:of|:)?\s*(.+)$",
    r"(?:general\s+)?ledger\s*[:\-]\s*(.+)$",
    r"statement\s+(?:of|for)\s+(.+)$",
    r"ledger\s+([A-Z].+)$",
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


_VOUCHER_TOKEN = re.compile(r"\b[A-Za-z]{2,6}/\d{1,6}/[A-Za-z0-9-]+\b")
_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}
_DATE_DAY = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(" + "|".join(_MONTHS) + r")\s+(\d{4})\b",
    flags=re.IGNORECASE,
)
_DATE_MONTH = re.compile(
    r"\b(" + "|".join(_MONTHS) + r")\s+(\d{4})\b", flags=re.IGNORECASE
)
# Voucher Source vocabulary of the accounting API (not voucher-number prefixes).
_SOURCE_PHRASES = (
    ("journal voucher", "Journal Voucher"),
    ("journal", "Journal Voucher"),
    ("cash bank", "Cash Bank"),
    ("cash/bank", "Cash Bank"),
    ("purchase invoice", "Purchase Invoice"),
    ("sales bill", "Sales Bill"),
    ("credit note", "Credit Note"),
    ("debit note", "Debit Note"),
)

_NEPALI_MONTH_NAMES = (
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


# Common English transliterations of the Nepali month names, including
# frequent misspellings ("shrawn"). Mirrors the MCP server's alias map;
# the server canonicalizes again, so this layer only needs to *detect*
# the month in free text — a small local model cannot be trusted to put
# it in the right intent field (see the search guard in ``answer``).
_NEPALI_MONTH_ALIASES = {
    "baisakh": "Baisakh", "baishakh": "Baisakh", "baisak": "Baisakh", "baishak": "Baisakh",
    "jestha": "Jestha", "jetha": "Jestha", "jesth": "Jestha",
    "ashadh": "Ashadh", "asadh": "Ashadh", "ashad": "Ashadh", "asar": "Ashadh",
    "shrawan": "Shrawan", "shravan": "Shrawan", "shrawn": "Shrawan",
    "sawan": "Shrawan", "saun": "Shrawan",
    "bhadra": "Bhadra", "bhadau": "Bhadra", "bhada": "Bhadra",
    "ashwin": "Ashwin", "aswin": "Ashwin", "asoj": "Ashwin",
    "kartik": "Kartik", "kattik": "Kartik",
    "mangsir": "Mangsir", "mansir": "Mangsir", "marga": "Mangsir",
    "poush": "Poush", "pous": "Poush", "pus": "Poush",
    "magh": "Magh",
    "falgun": "Falgun", "fagun": "Falgun", "phalgun": "Falgun",
    "chaitra": "Chaitra", "chait": "Chaitra",
}


def _canonical_nepali_month(word: str) -> str | None:
    """Canonical Nepali month for one token, or None (alias / typo stem)."""
    key = re.sub(r"[^a-z]", "", word.lower())
    if not key:
        return None
    if key in _NEPALI_MONTH_ALIASES:
        return _NEPALI_MONTH_ALIASES[key]
    if len(key) < 4:
        return None
    stem = key[:4]
    matches = {month for alias, month in _NEPALI_MONTH_ALIASES.items() if alias[:4] == stem}
    return matches.pop() if len(matches) == 1 else None


def _nepali_month_hints(question: str) -> tuple[list[str], int | None]:
    """Nepali month names in question order plus an explicit year.

    Month_Name filtering is resolved against the real dataset in the MCP
    server; this only forwards what the user wrote — including common
    transliterations and misspellings ("shrawn", "saun", "shravan").
    """
    lowered = question.lower()
    found: dict[str, int] = {}
    for month in _NEPALI_MONTH_NAMES:
        position = lowered.find(month.lower())
        if position >= 0:
            found[month] = position
    for match in re.finditer(r"[a-z]+", lowered):
        month = _canonical_nepali_month(match.group(0))
        if month is not None:
            found[month] = min(found.get(month, match.start()), match.start())
    months = [month for month, _ in sorted(found.items(), key=lambda item: item[1])]
    year_match = re.search(r"\b(20\d{2})\b", question)
    return months, int(year_match.group(1)) if year_match else None


def _extract_date_range(question: str) -> tuple[date, date] | None:
    """Best-effort deterministic date range from explicit dates in the text."""
    days = [
        date(int(year), _MONTHS[month.lower()], int(day))
        for day, month, year in _DATE_DAY.findall(question)
    ]
    if days:
        return min(days), max(days)
    months = [(_MONTHS[name.lower()], int(year)) for name, year in _DATE_MONTH.findall(question)]
    if months:
        month, year = months[0]
        start = date(year, month, 1)
        end = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
        return start, end
    return None


def _question_hints(question: str) -> dict[str, Any]:
    """Deterministic identifiers in a question, independent of the LLM.

    These are vocabulary/format hints, not answers: they make sure a ledger,
    voucher number, voucher source, account group or type named by the user
    reaches the right MCP filter even when the small model misses it.
    """
    lowered = question.lower()
    voucher = _VOUCHER_TOKEN.search(question)
    search = voucher.group(0) if voucher else None
    if search is None and ("value added tax" in lowered or re.search(r"\bvat\b", lowered)):
        search = "VALUE ADDED TAX"

    def amount(pattern: str) -> float | None:
        match = re.search(pattern + r"\s*(?:npr|rs\.?)?\s*([\d,]+(?:\.\d+)?)", lowered)
        if not match:
            return None
        try:
            return float(match.group(1).replace(",", ""))
        except ValueError:
            return None

    top_match = re.search(r"\btop\s+(\d{1,2})\b", lowered)
    return {
        "search": search,
        "source": next((value for phrase, value in _SOURCE_PHRASES if phrase in lowered), None),
        "account_group": "CURRENT LIABILITIES" if "current liabilit" in lowered else None,
        "account_type": "Liabilities"
        if "liabilit" in lowered and "current liabilit" not in lowered
        else None,
        "top_n": min(max(int(top_match.group(1)), 1), 20) if top_match else None,
        "min_daily_value": amount(r"(?:above|over|more than|beshi|bhanda beshi)"),
        "max_daily_value": amount(r"(?:below|under|less than|kam|bhanda kam)"),
        "wants_rows": bool(
            re.search(r"\b(dashboard|table|transactions?|records?|details?|list)\b", lowered)
        ),
    }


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


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)


_LLM_LIST_LIMIT = 12
# Serialized tool-result budget for the answer prompt. Full sales
# summaries serialize to 6-12k tokens, which a local Ollama model
# (4k context) truncates or fails on while a cloud model answers fine;
# the system prompt already takes ~1.1k of the local window.
_LLM_PAYLOAD_MAX_CHARS = 8000
_LLM_PRIORITY_LIST_KEYS = frozenset({"nepali_monthly", "nepali_monthly_ranking"})


def _compact_for_llm(value: Any, depth: int = 0, list_limit: int = _LLM_LIST_LIMIT) -> Any:
    """Trim huge tool results before they are sent to the model.

    The complete result is still returned to the frontend; the model only
    needs summary fields and a few rows to explain them, and the local model
    has a small context window. Ranking lists keep their full length.
    """
    if depth > 4:
        return "…"
    if isinstance(value, dict):
        return {
            key: _compact_for_llm(
                item,
                depth + 1,
                _LLM_LIST_LIMIT if key in _LLM_PRIORITY_LIST_KEYS else list_limit,
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        trimmed = [_compact_for_llm(item, depth + 1, list_limit) for item in value[:list_limit]]
        if len(value) > list_limit:
            trimmed.append(f"… {len(value) - list_limit} more")
        return trimmed
    if isinstance(value, str) and len(value) > 300:
        return value[:300].rstrip() + "…"
    return value


def _fit_llm_payload(value: Any) -> Any:
    """Bound a tool result so the answer prompt fits a local 4k context.

    The full result is still returned to the frontend; this only bounds
    what the model sees. Other lists shrink first, then the bulkiest
    auxiliary lists are dropped; totals and rankings are preserved.
    """
    compact = _compact_for_llm(value)
    if not isinstance(compact, dict):
        return compact
    if len(json.dumps(compact, ensure_ascii=False)) <= _LLM_PAYLOAD_MAX_CHARS:
        return compact
    compact = _compact_for_llm(compact, list_limit=4)
    while len(json.dumps(compact, ensure_ascii=False)) > _LLM_PAYLOAD_MAX_CHARS:
        droppable = [
            (len(json.dumps(item, ensure_ascii=False)), key)
            for key, item in compact.items()
            if isinstance(item, list) and key not in _LLM_PRIORITY_LIST_KEYS
        ]
        if not droppable:
            break
        del compact[max(droppable)[1]]
    return compact


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def _split_questions(message: str) -> list[str]:
    """Split a message that clearly contains several questions.

    Conservative: only splits on separate lines or on two or more question
    marks, never inside one sentence.
    """
    lines = [line.strip() for line in message.splitlines() if line.strip()]
    candidates = []
    for line in lines:
        cleaned = re.sub(r"^(?:[-*•]|\d+[.)])\s*", "", line).strip()
        if len(cleaned) >= 8:
            candidates.append(cleaned)
    if len(candidates) >= 2:
        return candidates[:5]
    if message.count("?") >= 2:
        parts = [f"{part.strip()}?" for part in re.split(r"\?\s*", message) if part.strip()]
        parts = [part for part in parts if len(part) >= 8]
        if len(parts) >= 2:
            return parts[:5]
    return [message]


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

    def optional_float(key: str) -> float | None:
        value = raw.get(key)
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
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
        min_daily_value=optional_float("min_daily_value"),
        max_daily_value=optional_float("max_daily_value"),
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
  balances. Use it only when no specific party/ledger is named and the user
  explicitly asks for a trial balance.
- "get_general_ledger": a General Ledger statement for one account/party
  (opening balance, transactions with running balance, closing balance).
  Use it for "general ledger", "ledger statement", "khata", "statement of
  account" of a named party. Put the exact account name in "search".
Presentation: "table" if the user asks for a table/list/talika; "pie" for
pie/donut; "line" for line/trend graph; "area" for area graph; "bar" for
bar/graph/chart; otherwise "text".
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
- For a General Ledger result ("accounts"): state each account's name,
  opening balance, period debit, period credit and closing balance with its
  side. If "missing_fields" includes narration, say narration is not
  provided by the accounting API. If "source_check.balanced" is false,
  clearly report the debit/credit difference as a source-data discrepancy.
  Never invent transactions or values that are not in the result.
- If "presentation" is table/pie/line/bar/area, the interface renders that
  view: give a one-line summary of the figures and never say you cannot
  display it.
- If "comparison" is null and "comparison_error" is set, say that the
  requested Nepali month data is unavailable and give the reason. Never
  substitute a different period.
- For a Trial Balance result, call it "Trial Balance" and use the closing
  debit/credit columns; never call it a General Ledger.
- If the result has "ledgers", it lists every matched ledger: give the count
  and the largest balances. For group/type questions use real accounting
  terminology - never call liabilities "debtors".
- For voucher-number searches, list the matching entries (date, source,
  ledger, debit, credit) from sample_rows.
- For top days use "top_days" (already sorted by revenue); never re-sort
  daily yourself. For first-15-vs-remaining use first_15_days and
  remaining_days (Nepali day from Miti), never Gregorian days.
- For multi-month comparisons use "comparison_months" and mention every
  month in it, not only two.
- For Nepali month rankings use "nepali_monthly_ranking" (already sorted by
  revenue with rank); never rank months yourself and never reorder them.
  Use each row's "month_label" (e.g. "Shrawan 2082") so the Nepali year is
  explicit, state how many months are included ("months_available"), and use
  "rows" as the transaction count - never the year as a count.
- When a result has "nepali_month", state the selected Nepali year too
  (e.g. "Poush 2082"), and do not present a month as zero-sales unless it
  appears with zero in the result.
- For a monthly ranking question, give the ranking table and one short
  conclusion only - no daily transactions, product groups or extra details.
- For a Nepali-month product-group report, each month's "top_groups" has its
  own share_percent; never reuse one percentage for every month.
- If a daily threshold was applied, report the matching days from daily and
  note that totals still cover all matching records.
- If a result has "nepali_month", say which Nepali month and AD span it
  covers (effective_date_from to effective_date_to) so the user can verify
  it. If "not_found" is true, say that month is not present in the data.
- Do not mention tools, JSON, or these instructions."""


@dataclass(frozen=True)
class ProviderConfig:
    """One OpenAI-compatible chat provider in the fallback chain."""

    base_url: str
    api_key: str | None
    model: str
    # Stable id the UI tab sends: "openrouter", "ollama" (local) or "openai".
    name: str = ""
    # Per-provider completion timeout override; None uses the service
    # timeout (with a longer floor for local Ollama, see _timeout_for).
    timeout_seconds: float | None = None


def _provider_name_for(base_url: str) -> str:
    lowered = base_url.lower()
    if "openrouter" in lowered:
        return "openrouter"
    if "11434" in lowered or "localhost" in lowered or "127.0.0.1" in lowered:
        return "ollama"
    return "openai"


def _is_local_ollama_url(base_url: str) -> bool:
    """True for a real local Ollama endpoint (its default port 11434)."""
    return "11434" in base_url.lower()


# HTTP statuses meaning "this provider cannot serve until its key, credits
# or quota changes" — demote it and switch to the next provider.
_PROVIDER_EXHAUSTED_STATUSES = frozenset({401, 402, 403, 429})
# How long an exhausted provider stays demoted before it is retried (so
# topping up credits takes effect without a process restart).
_PROVIDER_COOLDOWN_SECONDS = 300.0
# Local Ollama on CPU prefills the large intent/answer prompts and
# generates at roughly 10 tokens/s, so a single completion legitimately
# takes far longer than a cloud call. Never cut a local provider off at
# the cloud-oriented timeout: that surfaced as a bare 502 ("AI chat
# service unavailable") while OpenRouter answered the same question in
# seconds.
_LOCAL_PROVIDER_MIN_TIMEOUT_SECONDS = 180.0
# Per-step output caps. Intent JSON is a few short fields; the final
# answer is brief by design. Tighter caps also bound how long a local
# generation can occupy Ollama's single slot ahead of the next request.
_INTENT_MAX_TOKENS = 256
_ANSWER_MAX_TOKENS = 512
# Context window requested from local Ollama (see _complete_via_ollama).
_OLLAMA_NUM_CTX = 8192


class _ProviderAttemptError(RuntimeError):
    """One provider attempt failed; carries its HTTP status when known."""

    def __init__(
        self, message: str, *, status_code: int | None = None, error_type: str | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        # httpx exception class name (e.g. "ReadTimeout") when the failure
        # was transport-level rather than an HTTP status, so logs can tell
        # timeouts, refused connections and protocol errors apart.
        self.error_type = error_type


class ChatService:
    """Two-step chat: intent extraction, MCP tool call, grounded answer."""

    def __init__(
        self,
        *,
        provider_base_url: str | None = None,
        provider_api_key: str | None = None,
        provider_model: str | None = None,
        report_client: MCPReportClient,
        timeout_seconds: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
        response_cache: ChatResponseCache | None = None,
        providers: Sequence[ProviderConfig] | None = None,
    ) -> None:
        if providers is None:
            providers = (
                [
                    ProviderConfig(
                        base_url=provider_base_url.rstrip("/"),
                        api_key=provider_api_key,
                        model=provider_model,
                        name=_provider_name_for(provider_base_url),
                    )
                ]
                if provider_base_url and provider_model
                else []
            )
        self._providers = [
            ProviderConfig(
                base_url=provider.base_url.rstrip("/"),
                api_key=provider.api_key,
                model=provider.model,
                name=provider.name or _provider_name_for(provider.base_url),
            )
            for provider in providers
        ]
        # Primary-provider views kept for backward compatibility.
        primary = self._providers[0] if self._providers else None
        self._base_url = primary.base_url if primary else None
        self._api_key = primary.api_key if primary else provider_api_key
        self._model = primary.model if primary else provider_model
        # Monotonic deadline per provider index; 0 = not demoted.
        self._exhausted_until: list[float] = [0.0] * len(self._providers)
        # Serializes calls to the local Ollama endpoint, which serves one
        # generation at a time: without this, concurrent chats pile up in
        # Ollama's queue and the queued ones time out mid-generation.
        # Created lazily per running loop (see _local_lock).
        self._local_lock: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None
        self._report_client = report_client
        self._timeout_seconds = timeout_seconds
        self._transport = transport
        self._response_cache = response_cache

    @classmethod
    def from_settings(cls, settings: Settings, report_client: MCPReportClient) -> "ChatService":
        # Ordered fallback chain: OpenRouter first, then the OpenAI-compatible
        # provider (real OpenAI or local Ollama). If the primary's credits run
        # out (402), key expires (401/403) or it rate-limits (429), chat
        # switches to the next provider automatically.
        providers: list[ProviderConfig] = []
        if settings.openrouter_api_key and settings.openrouter_api_key.get_secret_value():
            providers.append(
                ProviderConfig(
                    base_url=str(settings.openrouter_base_url or "https://openrouter.ai/api/v1"),
                    api_key=settings.openrouter_api_key.get_secret_value(),
                    model=settings.openrouter_model or "openai/gpt-4o-mini",
                    name="openrouter",
                )
            )
        if settings.openai_base_url or settings.openai_model or settings.openai_api_key:
            key = (
                settings.openai_api_key.get_secret_value()
                if settings.openai_api_key and settings.openai_api_key.get_secret_value()
                else "ollama"
            )
            fallback_base_url = str(
                settings.openai_base_url or "http://localhost:11434/v1"
            )
            fallback = ProviderConfig(
                base_url=fallback_base_url,
                api_key=key,
                model=settings.openai_model or "qwen2.5:7b",
                name=_provider_name_for(fallback_base_url),
            )
            if fallback not in providers:
                providers.append(fallback)
        return cls(
            providers=providers,
            report_client=report_client,
            timeout_seconds=settings.ai_timeout_seconds,
            response_cache=get_chat_cache(),
        )

    def _provider_indexes(self, provider: str | None) -> list[int]:
        """Ordered provider indexes for one completion.

        ``None``/``"auto"`` (the UI tab's default): the whole chain in
        order, skipping demoted providers. A specific name (the UI tab the
        user picked): only that provider — manual means manual.
        """
        if provider and provider != "auto":
            matched = [
                index
                for index, candidate in enumerate(self._providers)
                if candidate.name == provider
            ]
            if not matched:
                raise ChatNotConfiguredError(
                    f"AI provider '{provider}' is not configured"
                )
            return matched[:1]
        now = time.monotonic()
        available = [
            index for index, deadline in enumerate(self._exhausted_until) if deadline <= now
        ]
        # Every provider demoted: retry anyway rather than fail fast.
        return available or list(range(len(self._providers)))

    def _timeout_for(self, provider: ProviderConfig) -> float:
        """Effective completion timeout for one provider.

        An explicit per-provider value wins. Local Ollama gets at least
        ``_LOCAL_PROVIDER_MIN_TIMEOUT_SECONDS`` because CPU prefill of the
        intent/answer prompts plus generation at ~10 tok/s routinely
        exceeds the cloud-oriented service timeout.
        """
        if provider.timeout_seconds is not None:
            return provider.timeout_seconds
        if _is_local_ollama_url(provider.base_url) or provider.name == "ollama":
            return max(self._timeout_seconds, _LOCAL_PROVIDER_MIN_TIMEOUT_SECONDS)
        return self._timeout_seconds

    def _get_local_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._local_lock is None or self._local_lock[0] is not loop:
            self._local_lock = (loop, asyncio.Lock())
        return self._local_lock[1]

    async def _complete(
        self, messages: list[dict[str, str]], provider: str | None = None, max_tokens: int = 1000
    ) -> str:
        result = await self._complete_detailed(messages, provider, max_tokens=max_tokens)
        return result.content

    async def _complete_detailed(
        self,
        messages: list[dict[str, str]],
        provider: str | None = None,
        *,
        max_tokens: int = 1000,
    ) -> _CompletionResult:
        """Try providers until one answers; return content, provider and usage.

        Exhausted providers (401/402/403/429) are demoted for
        ``_PROVIDER_COOLDOWN_SECONDS`` so later calls go straight to the
        fallback instead of paying a failed request first; other failures
        fall back for this request only.
        """
        if not self._providers:
            raise ChatNotConfiguredError("no AI provider is configured")
        indexes = self._provider_indexes(provider)
        last_error: _ProviderAttemptError | None = None
        for index in indexes:
            current = self._providers[index]
            attempt_started = time.perf_counter()
            try:
                return await self._complete_via(current, messages, max_tokens=max_tokens)
            except _ProviderAttemptError as exc:
                last_error = exc
                if exc.status_code in _PROVIDER_EXHAUSTED_STATUSES:
                    self._exhausted_until[index] = time.monotonic() + _PROVIDER_COOLDOWN_SECONDS
                    log.warning(
                        "chat_provider_exhausted",
                        provider=current.base_url,
                        provider_name=current.name,
                        model=current.model,
                        status=exc.status_code,
                        error_type=exc.error_type,
                        elapsed_ms=_elapsed_ms(attempt_started),
                        cooldown_seconds=_PROVIDER_COOLDOWN_SECONDS,
                        has_fallback=len(indexes) > 1,
                    )
                else:
                    log.warning(
                        "chat_provider_failed",
                        provider=current.base_url,
                        provider_name=current.name,
                        model=current.model,
                        status=exc.status_code,
                        error_type=exc.error_type,
                        elapsed_ms=_elapsed_ms(attempt_started),
                    )
        raise ChatProviderError("AI provider request failed") from last_error

    async def _complete_via(
        self, provider: ProviderConfig, messages: list[dict[str, str]], max_tokens: int = 1000
    ) -> _CompletionResult:
        if _is_local_ollama_url(provider.base_url):
            # Native Ollama API, serialized: the OpenAI-compatible endpoint
            # ignores `options` (num_ctx stayed at Ollama's 4096 default,
            # truncating the large answer prompts) and provides no
            # keep_alive, so the model unloaded between questions and cold
            # prefill made later calls exceed the timeout. One local
            # generation at a time also stops concurrent chats from
            # queueing inside Ollama and timing out mid-generation.
            async with self._get_local_lock():
                return await self._complete_via_ollama(provider, messages, max_tokens)
        return await self._complete_via_openai(provider, messages, max_tokens)

    async def _complete_via_ollama(
        self, provider: ProviderConfig, messages: list[dict[str, str]], max_tokens: int
    ) -> _CompletionResult:
        headers = {"Content-Type": "application/json"}
        if provider.api_key:
            headers["Authorization"] = f"Bearer {provider.api_key}"
        # Configured base URL is the OpenAI one (…/v1); native API is rooted.
        root = provider.base_url[:-3] if provider.base_url.endswith("/v1") else provider.base_url
        payload: dict[str, Any] = {
            "model": provider.model,
            "messages": messages,
            "stream": False,
            # Keep the model loaded between questions instead of paying a
            # multi-second cold load (and full prompt prefill) every time.
            "keep_alive": "30m",
            "options": {
                "temperature": 0,
                "num_ctx": _OLLAMA_NUM_CTX,
                "num_predict": max_tokens,
            },
        }
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_for(provider), transport=self._transport
            ) as client:
                response = await client.post(
                    f"{root}/api/chat", headers=headers, json=payload
                )
        except httpx.HTTPError as exc:
            raise _ProviderAttemptError(
                "AI provider request failed", error_type=type(exc).__name__
            ) from exc
        if response.status_code != 200:
            log.warning(
                "chat_provider_http_error",
                status=response.status_code,
                provider=provider.base_url,
                model=provider.model,
            )
            raise _ProviderAttemptError(
                "AI provider returned an error", status_code=response.status_code
            )
        try:
            payload_data = response.json()
            content = payload_data["message"]["content"]
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise _ProviderAttemptError(
                "AI provider returned invalid data", error_type="InvalidResponse"
            ) from exc
        if not isinstance(content, str) or not content.strip():
            raise _ProviderAttemptError(
                "AI provider returned empty content", error_type="EmptyContent"
            )
        usage = ChatUsage(
            prompt_tokens=int(payload_data.get("prompt_eval_count") or 0),
            completion_tokens=int(payload_data.get("eval_count") or 0),
        )
        usage.total_tokens = usage.prompt_tokens + usage.completion_tokens
        return _CompletionResult(
            content=content,
            provider_name=provider.name or None,
            usage=usage,
        )

    async def _complete_via_openai(
        self, provider: ProviderConfig, messages: list[dict[str, str]], max_tokens: int = 1000
    ) -> _CompletionResult:
        headers = {"Content-Type": "application/json"}
        if provider.api_key:
            headers["Authorization"] = f"Bearer {provider.api_key}"
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_for(provider), transport=self._transport
            ) as client:
                payload: dict[str, Any] = {
                    "model": provider.model,
                    "messages": messages,
                    "temperature": 0,
                    # Cap the reservation: without max_tokens OpenRouter
                    # budgets for the model's worst-case output and rejects
                    # free-tier/low-credit keys with HTTP 402 even for a
                    # one-word reply. Answers here are brief by design.
                    # Callers pass a tighter cap per step (intent JSON
                    # needs far less than the final answer), which also
                    # bounds how long a stuck local generation can queue
                    # in Ollama ahead of the next request.
                    "max_tokens": max_tokens,
                }
                response = await client.post(
                    f"{provider.base_url}/chat/completions",
                    headers=headers,
                    json=payload,
                )
        except httpx.HTTPError as exc:
            raise _ProviderAttemptError(
                "AI provider request failed", error_type=type(exc).__name__
            ) from exc
        if response.status_code != 200:
            log.warning(
                "chat_provider_http_error",
                status=response.status_code,
                provider=provider.base_url,
                model=provider.model,
            )
            raise _ProviderAttemptError(
                "AI provider returned an error", status_code=response.status_code
            )
        try:
            payload_data = response.json()
            content = payload_data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise _ProviderAttemptError(
                "AI provider returned invalid data", error_type="InvalidResponse"
            ) from exc
        if not isinstance(content, str) or not content.strip():
            raise _ProviderAttemptError(
                "AI provider returned empty content", error_type="EmptyContent"
            )
        return _CompletionResult(
            content=content,
            provider_name=provider.name or None,
            usage=_usage_from_response(payload_data),
        )

    async def _sales_comparison(
        self,
        intent: ChatIntent,
        *,
        nepali_months: Sequence[str] = (),
        nepali_year: int | None = None,
    ) -> dict[str, Any]:
        """Fetch two sales periods and compute the difference in backend code.

        Two named Nepali months are compared independently by Month_Name, in
        chronological order. Otherwise explicit periods are honored only when
        they overlap the latest data available; if not (e.g. "last month"
        when the source lags), the comparison falls back to the latest two
        months present in the data.
        """
        client = self._report_client
        if len(nepali_months) >= 2:
            ordered = sorted(nepali_months, key=_NEPALI_MONTH_NAMES.index)
            summaries = await asyncio.gather(
                *[
                    client.sales_summary(nepali_month=name, year=nepali_year, top_n=intent.top_n)
                    for name in ordered
                ]
            )
            months: list[dict[str, Any]] = []
            previous_value: float | None = None
            for name, summary in zip(ordered, summaries, strict=True):
                percent = None
                if previous_value:
                    percent = round(
                        (summary.total_value - previous_value) / previous_value * 100, 2
                    )
                months.append(
                    {
                        "month": name,
                        "nepali_year": summary.nepali_year,
                        "date_from": summary.effective_date_from.isoformat()
                        if summary.effective_date_from
                        else None,
                        "date_to": summary.effective_date_to.isoformat()
                        if summary.effective_date_to
                        else None,
                        "total_value": summary.total_value,
                        "total_qty": summary.total_qty,
                        "row_count": summary.row_count,
                        "percent_change": percent,
                    }
                )
                previous_value = summary.total_value

            def period(entry: dict[str, Any]) -> dict[str, Any]:
                return {
                    "label": entry["month"],
                    "row_count": entry["row_count"],
                    "date_from": entry["date_from"],
                    "date_to": entry["date_to"],
                    "summary": entry,
                }

            missing = [entry["month"] for entry in months if entry["row_count"] == 0]
            result: dict[str, Any] = {
                "comparison_months": months,
                "comparison": None,
                "current_period": period(months[-1]),
                "previous_period": period(months[0]),
            }
            if len(missing) == len(months):
                result["comparison_error"] = "No sales data for the requested Nepali months" + (
                    f" in {nepali_year}" if nepali_year else ""
                )
            elif missing:
                result["comparison_error"] = f"No sales data for {', '.join(missing)}"
            else:
                first, last = months[0], months[-1]
                difference = round(last["total_value"] - first["total_value"], 2)
                result["comparison"] = {
                    "current_total": last["total_value"],
                    "previous_total": first["total_value"],
                    "difference": difference,
                    "percent_change": round(difference / first["total_value"] * 100, 2)
                    if first["total_value"]
                    else None,
                }
            return result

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
        provider: str | None = None,
    ) -> ChatAnswer:
        parts = _split_questions(question)
        if len(parts) > 1:
            # Several questions in one message: answer each with the normal
            # grounded pipeline and combine the results.
            answers = []
            providers_used: list[str | None] = []
            combined_usage = ChatUsage()
            combined_by_provider: dict[str, ChatUsage] = {}
            for part in parts:
                result = await self.answer(
                    part, as_of_date=as_of_date, history=history, source=source, provider=provider
                )
                answers.append(f"**{part}**\n{result.answer}")
                providers_used.append(result.provider_used)
                combined_usage.add(result.usage)
                for name, item in result.usage_by_provider.items():
                    combined_by_provider.setdefault(name, ChatUsage()).add(item)
            combined_provider = (
                providers_used[0]
                if providers_used and len(set(providers_used)) == 1
                else None
            )
            return ChatAnswer(
                answer="\n\n".join(answers),
                tool_used=None,
                provider_used=combined_provider,
                usage=combined_usage,
                usage_by_provider=combined_by_provider,
            )

        started = time.perf_counter()
        filters = {
            "as_of_date": as_of_date.isoformat() if as_of_date else None,
            "history": _history_transcript(history) if history else None,
            "provider": provider,
        }
        tenant_id = cache_tenant_id()
        if self._response_cache is not None:
            cached = await self._response_cache.get(
                tenant_id=tenant_id, domain=source, question=question, filters=filters
            )
            if cached is not None and isinstance(cached.get("answer"), str):
                log.info(
                    "chat_cache_hit",
                    elapsed_ms=_elapsed_ms(started),
                    domain=source or "all",
                )
                data = cached.get("data")
                tool_used = cached.get("tool_used")
                cached_provider = cached.get("provider_used")
                return ChatAnswer(
                    answer=cached["answer"],
                    tool_used=tool_used if isinstance(tool_used, str) else None,
                    data=data if isinstance(data, dict) else None,
                    presentation=str(cached.get("presentation") or "text"),
                    provider_used=cached_provider if isinstance(cached_provider, str) else None,
                )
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
        intent_result = await self._complete_detailed(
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
            ],
            provider,
            max_tokens=_INTENT_MAX_TOKENS,
        )
        intent = parse_intent(intent_result.content)
        if not intent.compare and (date_range := _extract_date_range(question)):
            # Explicit dates in the text ("1 August 2025", "July 2025") are
            # unambiguous: prefer them over whatever range a small local
            # model guessed (Ollama commonly guesses the current year),
            # so every provider answers for the same period. Relative
            # phrases ("last month") yield no explicit range and keep
            # the model's dates; comparisons keep their two periods.
            intent = replace(intent, date_from=date_range[0], date_to=date_range[1])
        nepali_months, nepali_year = _nepali_month_hints(question)
        hints = _question_hints(question)
        dashboard_mode = bool(
            re.search(
                r"\b(dashboard|complete|full report|executive|management report|"
                r"detailed report|drill)\b",
                question.lower(),
            )
        )
        has_filters = (
            any(hints[key] for key in ("search", "source", "account_group", "account_type"))
            or hints["min_daily_value"] is not None
            or hints["max_daily_value"] is not None
        )
        needs_rows = (
            source == "sales"
            and hints["wants_rows"]
            and (has_filters or bool(nepali_months) or dashboard_mode)
        )
        if has_filters or hints["top_n"] or needs_rows:
            is_sales = source == "sales"
            tool = intent.tool
            if has_filters or needs_rows:
                if is_sales and hints["wants_rows"]:
                    tool = "query_sales_transactions"
                elif intent.tool in {"query_account_transactions", "query_sales_transactions"}:
                    tool = intent.tool
                else:
                    tool = (
                        "query_sales_transactions" if is_sales else "query_account_transactions"
                    )
            intent = replace(
                intent,
                tool=tool,
                search=intent.search or hints["search"],
                account_group=intent.account_group or hints["account_group"],
                account_type=intent.account_type or hints["account_type"],
                source=intent.source or hints["source"],
                top_n=hints["top_n"] or intent.top_n,
                min_daily_value=(
                    intent.min_daily_value
                    if intent.min_daily_value is not None
                    else hints["min_daily_value"]
                ),
                max_daily_value=(
                    intent.max_daily_value
                    if intent.max_daily_value is not None
                    else hints["max_daily_value"]
                ),
            )
        if nepali_months and intent.tool == "none":
            # A Nepali month question is a sales question: never answer empty.
            intent = replace(intent, tool="get_sales_summary")
        if nepali_months and intent.search:
            # A small local model often files the month itself under
            # "search" (Ollama/qwen2.5:7b returns search="Bhadra" with the
            # query tool). The month is a *period* filter, not a
            # product/ledger name, so forwarding it as entity search makes
            # the MCP tool return zero rows even when the month has data
            # (a stronger cloud model leaves search null and works).
            # Drop it and use the summary tool the period filter belongs to.
            if _canonical_nepali_month(intent.search) is not None:
                intent = replace(
                    intent,
                    search=None,
                    tool=(
                        "get_sales_summary"
                        if intent.tool == "query_sales_transactions"
                        and not hints["wants_rows"]
                        else intent.tool
                    ),
                )
        if intent.search and not intent.compare:
            # A named product/party needs the query tools, even if the model
            # picked a summary: summaries cannot answer entity questions.
            upgraded = {
                "get_sales_summary": "query_sales_transactions",
                "get_account_summary": "query_account_transactions",
                "get_trial_balance": "get_general_ledger",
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
        if (
            intent.tool == "query_account_transactions"
            and intent.search
            and re.search(r"\b(ledger|khata|statement)\b", question, flags=re.IGNORECASE)
        ):
            # A ledger/statement question needs opening, running and closing
            # balances, not just a sample of rows.
            intent = ChatIntent(
                tool="get_general_ledger",
                date_from=intent.date_from,
                date_to=intent.date_to,
                top_n=intent.top_n,
                focus=intent.focus,
                search=intent.search,
                presentation=intent.presentation,
            )
        if intent.tool in ("none", "get_trial_balance"):
            entity = _extract_entity(question)
            if entity:
                intent = ChatIntent(
                    tool="get_general_ledger",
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
                    tool_data = await self._sales_comparison(
                        intent, nepali_months=nepali_months, nepali_year=nepali_year
                    )
                elif intent.tool == "get_sales_summary":
                    result = await self._report_client.sales_summary(
                        date_from=None if nepali_months else intent.date_from,
                        date_to=None if nepali_months else intent.date_to,
                        top_n=intent.top_n,
                        nepali_month=nepali_months[0] if nepali_months else None,
                        nepali_month_to=nepali_months[1] if len(nepali_months) > 1 else None,
                        year=nepali_year,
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
                        date_from=None if nepali_months else intent.date_from,
                        date_to=None if nepali_months else intent.date_to,
                        search=intent.search,
                        top_n=intent.top_n,
                        limit=20,
                        nepali_month=nepali_months[0] if nepali_months else None,
                        nepali_month_to=nepali_months[1] if len(nepali_months) > 1 else None,
                        year=nepali_year,
                        min_daily_value=intent.min_daily_value,
                        max_daily_value=intent.max_daily_value,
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
                elif intent.tool == "get_general_ledger":
                    tool_data = await self._report_client.general_ledger(
                        ledger=intent.search or _extract_entity(question) or "",
                        date_from=intent.date_from,
                        date_to=intent.date_to,
                        limit=200,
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
                        date_from=intent.date_from,
                        date_to=intent.date_to,
                        top_n=10,
                        nepali_month=nepali_months[0] if nepali_months else None,
                        year=nepali_year,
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
                            date_from=intent.date_from,
                            date_to=intent.date_to,
                            top_n=10,
                            nepali_month=nepali_months[0] if nepali_months else None,
                            year=nepali_year,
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

        if isinstance(tool_data, dict):
            # The renderer uses this to show a complete dashboard only when
            # one was requested.
            tool_data["response_mode"] = "dashboard" if dashboard_mode else "focused"
        llm_payload = tool_data
        if isinstance(tool_data, dict) and tool_data.get("nepali_monthly"):
            # Never let the model mix Gregorian YYYY-MM months into a Nepali
            # month report (it caused phantom months like "Magh").
            llm_payload = {key: value for key, value in tool_data.items() if key != "monthly"}
        log.info(
            "chat_report",
            domain=source or "all",
            tool=tool_used,
            date_from=intent.date_from.isoformat() if intent.date_from else None,
            date_to=intent.date_to.isoformat() if intent.date_to else None,
            search=intent.search,
            source_filter=intent.source,
            account_group=intent.account_group,
            account_type=intent.account_type,
            row_count=(tool_data or {}).get("row_count"),
            tool_error=tool_error,
            elapsed_ms=_elapsed_ms(started),
            question=question if get_settings().environment == "development" else None,
        )
        answer_result = await self._complete_detailed(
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
                            "tool_result": _fit_llm_payload(llm_payload),
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            provider,
            max_tokens=_ANSWER_MAX_TOKENS,
        )
        # Token usage: intent extraction + final answer, per provider.
        usage = ChatUsage()
        usage_by_provider: dict[str, ChatUsage] = {}
        for completion in (intent_result, answer_result):
            usage.add(completion.usage)
            if completion.provider_name:
                bucket = usage_by_provider.setdefault(
                    completion.provider_name, ChatUsage()
                )
                bucket.add(completion.usage)
        result = ChatAnswer(
            answer=answer_result.content.strip(),
            tool_used=tool_used,
            data=tool_data,
            presentation=intent.presentation,
            provider_used=answer_result.provider_name,
            usage=usage,
            usage_by_provider=usage_by_provider,
        )
        if self._response_cache is not None:
            await self._response_cache.set(
                tenant_id=tenant_id,
                domain=source,
                question=question,
                filters=filters,
                response={
                    "answer": result.answer,
                    "tool_used": result.tool_used,
                    "data": result.data,
                    "presentation": result.presentation,
                    "provider_used": result.provider_used,
                    "usage": asdict(result.usage),
                    "usage_by_provider": {
                        name: asdict(item) for name, item in result.usage_by_provider.items()
                    },
                },
            )
        log.info("chat_cache_miss", elapsed_ms=_elapsed_ms(started), domain=source or "all")
        return result


@lru_cache
def get_chat_service() -> ChatService:
    """Return the process-wide chat service."""
    return ChatService.from_settings(get_settings(), get_report_client())
