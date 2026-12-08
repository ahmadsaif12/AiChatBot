# Accounting Reporting — API, MCP Middleware, and Settings

Status: implemented and verified against the live company APIs on 2026-12-07.
This supersedes the Phase 1 exclusion of live API calls for these two
read-only reporting sources. AI chat orchestration is implemented (below);
full authentication/tenancy (Phase 2), voice, and exports are still pending.

## Runtime chain

```text
Browser ──> FastAPI backend (REST, validation, provider keys)
              └─> MCP server (middleware, streamable HTTP on :8001)
                    └─> company accounting APIs (powerbiapi, HTTPS GET)
```

- Only the MCP server talks to the accounting APIs. It fetches, normalizes,
  caches briefly in-process (TTL reuses `APP_REPORT_CACHE_TTL_SECONDS`),
  calculates with `Decimal`, and returns validated JSON via its tools.
- The backend never fetches accounting APIs itself. Its report/settings
  endpoints call MCP tools (`APP_MCP_SERVER_URL`, default
  `http://127.0.0.1:8001/mcp` on the host, `http://mcp-server:8001/mcp` in
  Docker) and map tool outcomes to HTTP 503 (not configured) / 502
  (middleware or upstream unavailable). Upstream URLs are never logged or
  returned; tool errors carry a stable `error_code`
  (`validation` | `not_configured` | `upstream`).

## MCP tools (`mcp-server/app/main.py`)

| Tool | Purpose |
| --- | --- |
| `reporting_service_status` | Liveness, no environment details |
| `get_sales_summary(date_from?, date_to?, top_n?)` | Sales totals, monthly series, top products/groups |
| `get_account_summary(date_from?, date_to?, top_n?)` | Totals by type/group, receivables, payables, top debtor/creditor ledgers |
| `query_sales_transactions(date_from?, date_to?, search?, top_n?, limit?)` | Filtered sales rows (specific product/group/date) with aggregates + samples |
| `query_account_transactions(...search/group/type/source...)` | Filtered ledger rows (specific party/ledger/group) with aggregates + samples |
| `get_trial_balance(date_from?, date_to?, account_group?, limit?)` | Per-ledger debit/credit/net balances with debit/credit totals |
| `test_accounting_connection(domain, database, api)` | Build + fetch one endpoint once; count, columns, date range, samples |
| `configure_accounting_connection(domain, database)` | Re-point this MCP process (cache cleared) |
| `get_accounting_connection` | Configured/domain/database status, no secrets |

## Backend REST surface

- `GET /api/v1/reports/sales-summary?date_from&date_to&top_n`
- `GET /api/v1/reports/account-summary?date_from&date_to&top_n`
- `GET /api/v1/settings/accounting` — connection status + AI provider status
  (key presence/model/base URL only, never key values)
- `POST /api/v1/settings/accounting/test` — `{domain, database, api}`
- `POST /api/v1/settings/accounting` — `{domain, database}` (applies to the
  running MCP process; persist across restarts with the env vars below)

The React **Settings** view follows the supplied reference prototype
(Domain Name → API preset → Database Name → Test Connection → Save &
Continue), adapted to this architecture: domain/database are the only
browser-visible values; URLs are built server-side with the fixed
`powerbiapi` subdomain and paths; API/provider keys stay in the server
`.env` (root, gitignored) or a secret manager — never in `VITE_*` variables,
code, or `.env.example` (names only there).

Environment (read by the MCP server):

```text
APP_ACCOUNTING_SALES_REGISTER_URL   # full URL incl. dbname, untracked .env only
APP_ACCOUNTING_TRANSACTION_URL
APP_ACCOUNTING_TIMEOUT_SECONDS      # default 30
APP_MCP_SERVER_URL                  # backend -> MCP, Docker sets it in compose
OPENROUTER_API_KEY / OPENAI_API_KEY # AI providers, backend only, rotate if shared
```

## Verified upstream contracts (live probe, 2026-12-07)

Both endpoints return `{"MESSAGE": str, "STATUS_CODE": 200, "data": [...]}`.

- **Datewise Monthly Sales Register** (`.../DatewiseMonthlySalesRegister?dbname=…&Glcode=`):
  ≈19.9k product rows. Fields: `Month_Name`, `Date` (`DD/MM/YYYY`, AD),
  `Vmiti` (BS date string), `Pshortname`, `Pdesc`, `Grpshortname`, `Grpdesc`,
  `Qty`, `Value`. **There is no customer field** — customer balances come
  from account-transaction ledgers, not from this register.
- **Account Transaction** (`.../AccountTransaction?dbname=…`):
  ≈60.3k ledger rows. Fields: `Voucher Number`, `Date` (ISO datetime, may be
  null for opening rows), `Nepali Miti`, `Nepali Month`, `Source`,
  `Catagory` (upstream spelling), `Account Group`, `Type`, `Code`, `Ledger`,
  `Debit Amount`, `Credit Amount`.

Calculation definitions (descriptive, from source fields as-is; accountant
sign-off still pending per `OPEN_QUESTIONS.md` Q11): monthly sales group by
AD `YYYY-MM`; receivables = sum of positive `SUNDRY DEBTORS` ledger balances
(debit − credit per `Code`+`Ledger`); payables mirror this for
`SUNDRY CREDITORS` (credit − debit). Rows with unparseable amounts/dates are
skipped and counted in `skipped_rows`.

## Chat (implemented) — answering principle

The user may ask **anything, in any language (English, Nepali, Hinglish, …),
in any phrasing**. `POST /api/v1/chat` implements exactly that:

1. The provider model extracts a structured intent (tool, date range,
   `top_n`, and the focus of the question) — the user never needs field names.
2. The backend executes that one MCP tool and feeds only its result back.
3. The model answers **only what was asked, in the user's language, briefly**,
   with numbers verbatim from the tool result — and says no data is available
   when the period has none, instead of guessing.

The intent also carries a presentation (`text|table|bar|line|pie`) extracted
from phrasing like "table me dikhao" or "pie chart me"; the chat response
includes the tool data so the frontend renders the matching chart/table.
Named parties/products always route to the query tools, comparisons are
computed in backend code (never by the model), and stale datasets are
served instantly while refreshing in the background.

Provider selection: OpenRouter when `OPENROUTER_API_KEY` is set, otherwise
the OpenAI-compatible local endpoint (Ollama `qwen2.5:7b`). Verified live
with Ollama: a Hinglish July-2025 sales question returned the exact tool
total and nothing else. Chat history is kept in the browser sidebar
(localStorage), per the reference prototype.

Local Ollama details: providers on the Ollama port (11434) use the native
`/api/chat` endpoint — the OpenAI-compatible endpoint ignores `options`,
so `num_ctx` stayed at 4096 (truncating the large answer prompts) and the
model unloaded between questions. The native call sets `num_ctx: 8192`,
per-step `num_predict` caps (intent 256, answer 512), and
`keep_alive: 30m`, and local calls are serialized (Ollama serves one
generation at a time) with a timeout floor of 180s. CPU generation of
`qwen2.5:7b` is slow (~10 tok/s, several cores at full load), so local
answers can still take a minute or more and heat the CPU; use OpenRouter
for interactive work and start Ollama only when needed
(`systemctl start ollama` / `systemctl stop ollama`). Provider failures
log `error_type` and `elapsed_ms` so timeouts are distinguishable from
connection errors in the backend log.

Entry flow (reference parity): **Login → Select Company → Chat/reports
workspace**, with API Settings reachable from the sidebar (Back on the login
screen also returns there). Login verifies against myoms when
`APP_MYOMS_LOGIN_URL` is set (server-side form forward, password never
stored); until that contract is confirmed live, local development uses the
dummy `admin` / `admin123` login (`APP_DEV_LOGIN_*` env overrides).

Not yet implemented: confirmed myoms login contract, multi-user
authentication/tenancy (Phase 2), voice input, and exports. Those remain
separate phases per `IMPLEMENTATION_PLAN.md`.

## Domain MCP servers and the report cache

The single middleware process is now one codebase deployed per domain:
`mcp-finance`, `mcp-sales`, `mcp-purchase`, `mcp-inventory`, `mcp-tax`
(`MCP_DOMAIN` env; ports 8001 internal). Each process registers only its own
tools:

| Server | Upstream API | Tools |
| --- | --- | --- |
| mcp-finance | AccountTransaction | account summary/query, trial balance |
| mcp-sales | DatewiseMonthlySalesRegister | sales summary/query |
| mcp-purchase / mcp-inventory / mcp-tax | none yet | status/connection tools only |

`AccountingService.from_env()` reads only the active domain's API URL, even
when the shared `.env` contains both, so a sales process can never contact the
account-transaction API (or the reverse). The backend addresses each server
separately (`APP_MCP_<DOMAIN>_URL`, falling back to `APP_MCP_SERVER_URL` for
single-process local development) and the chat passes the selected module as
`source`; the backend then allows only that domain's tools and clamps anything
else to "not available in the configured API".

Validated report results (sales/account summary endpoints) are cached in
Redis with a TTL (`APP_REPORT_CACHE_TTL_SECONDS`), a digest-only key scoped by
company, MCP domain, report name and normalized filters. The cache is
invalidated when the accounting connection is re-saved, and Settings exposes
hit/miss monitoring, a runtime TTL override and a manual clear
(`/api/v1/settings/cache`). Redis failures degrade to a cache miss; reporting
stays available.
