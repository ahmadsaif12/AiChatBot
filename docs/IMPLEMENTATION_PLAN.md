# Implementation Plan

## Product scope

This project is a secure, multi-tenant business-data chatbot platform. Its
first business integration is the **AI Accountant & Business Reporting
Assistant**. Users will ask natural-language questions and receive validated
text, KPI cards, tables, and charts. The AI can request only enabled tools; it
cannot query a database, browse the internet, or execute arbitrary code.

The system has three independently deployable application services:

- `frontend`: React + TypeScript user and admin interface.
- `backend`: FastAPI REST/streaming API, security boundary, reporting engine,
  and orchestration layer.
- `mcp-server`: an internal, tenant-aware MCP tool service that exposes only
  approved reporting tools. It never exposes raw credentials to an AI model.

Supporting services are PostgreSQL, Redis, Celery workers, Nginx, and an
object-storage-compatible export file store.

## Architecture decisions

| Area | Decision |
| --- | --- |
| Frontend | React + TypeScript, Vite, Tailwind CSS, Recharts, TanStack Query |
| Backend | FastAPI, SQLAlchemy 2, Alembic, Pydantic Settings, Pandas/NumPy |
| Authentication | Short-lived JWT access tokens, rotating/revocable refresh tokens, Argon2 password hashes |
| Tenant safety | Tenant resolution plus backend membership, role, and permission checks on every protected request and every tool execution |
| Secrets | Envelope-encrypted credentials at rest; redacted structured logs; secrets absent from browser responses, prompts, and exceptions |
| AI | Provider adapter/gateway with OpenAI, Anthropic, Gemini, and OpenRouter adapters; selected and fallback models configured per tenant |
| MCP | Official Python MCP SDK; supported transport/auth methods are allowlisted; discovered tools require explicit enablement and permissions |
| Analytics | A controlled Pandas calculation layer produces all monetary values; models only summarize validated result objects |
| Async work | Celery + Redis for long report preparation, exports, refreshes, and scheduled future work |
| HTTP safety | URL parsing, HTTPS-by-default, host allowlist, DNS/IP checks, redirect blocking, timeouts, bounded response size, and retry limits |

## Repository layout

```text
ai-chatbot-mcp-platform/
├── backend/                 # FastAPI API, Alembic, workers, tests
├── frontend/                # React + TypeScript application
├── mcp-server/              # Internal MCP reporting-tool service and tests
├── docs/                    # Requirements, architecture, phase notes
├── docker/                  # Nginx and container configuration
├── docker-compose.yml
├── .env.example             # Placeholder names only; never real credentials
└── README.md
```

## Delivery phases

### Phase 1 — Foundation

Create the package layout, FastAPI application factory, React application,
MCP service skeleton, typed environment configuration, PostgreSQL/Redis/Celery
configuration, Alembic baseline migration, structured/redacted logging, Docker
files, Compose stack, health checks, and developer documentation. Add smoke
tests for health/config behavior and ensure FastAPI Swagger is served at
`/docs`.

**Exit criterion:** a clean checkout can start the local stack with placeholder
configuration, the API health check passes, and the test suite passes.

### Phase 2 — Identity, roles, and tenant isolation

Implement companies, users, memberships, roles, granular permissions, account
status, password hashing, JWT access/refresh tokens, refresh-token revocation,
logout, and audit events. Every repository and endpoint will receive a trusted
tenant context rather than a user-supplied tenant ID.

**Tests:** cross-tenant access denial, inactive-user denial, role/permission
denial, refresh rotation, and audit-log secret redaction.

### Phase 3 — Admin and subscriptions foundation

Implement Super Admin and Company Admin management APIs for companies, users,
roles, plans, subscriptions, workspace settings, and usage-limit configuration.
Provide a small React admin shell for these flows.

**Tests:** admin scope boundaries, plan changes, and company-admin isolation.

### Phase 4 — AI gateway

Create a provider-neutral gateway, encrypted provider configuration, model
catalog, connection tests, tenant model allowlists, default/fallback selection,
normalized streaming events, and safe provider-error mapping. Provider keys
remain server-side.

**Tests:** adapter contract tests, fallback selection, disallowed model denial,
and no-secret logging tests.

### Phase 5 — API integrations

Implement integration templates and tenant-specific connections: encrypted
credentials, configuration validation, SSRF defenses, connection tests, retry
policy, cache metadata, and source audit entries. Verify the live Account
Transaction API response before implementing its field mapping. Make each
company's database identifier a protected per-company setting, never a
frontend constant.

**Tests:** URL allowlist/private-IP blocks, authentication redaction,
connection failure behavior, and fixture-based response mapping.

### Phase 6 — Dynamic MCP registry

Implement MCP server registration, transport/auth validation, connect/test,
tool discovery, schema persistence, explicit enable/disable state, and
tool-level role/user permissions. The backend invokes tools only after
tenant, permission, JSON-schema, and policy validation. Build the internal
reporting MCP server with narrowly scoped read/report tools.

**Tests:** discovery persistence, disabled-tool denial, unauthorized tool
denial, schema validation, tenant-bound execution, and failed-server behavior.

### Phase 7 — Chat orchestration

Add conversations, messages, history, retry/stop controls, streaming server
events, request quotas, tool-call validation, source references, and a fixed
structured response contract. The model receives only approved tool
descriptions and validated/summarized results.

**Tests:** conversation ownership, injection-resistant tool boundaries,
streaming contract, invalid-tool arguments, and tool audit trails.

### Phase 8 — Accounting analytics and report presentation

Build canonical transaction normalization and a validated Pandas reporting
layer for date filters, sales, purchases, receivables, payables, account
summaries, comparisons, customer rankings, tables, KPI cards, and approved
chart specifications. Record report period, filters, source, calculation
version, and traceability metadata in every result.

**Tests:** deterministic financial fixtures, date/currency precision,
deduplication, missing-data handling, filters, and chart/table parity.

### Phase 9 — Usage and billing controls

Implement an append-only usage ledger, model/token/cost recording, company and
user allowances, configurable reset periods, warnings, hard-limit enforcement,
manual allocations, and plan-aware feature limits.

**Tests:** concurrent quota checks, reset boundaries, immutable ledger
behavior, and authorization around allocations.

### Phase 10 — Full React application

Build the responsive chat workspace, prompt-template sidebar, dashboard and
report views, filter panel, saved dashboards/reports/prompts, source details,
usage views, and the administration areas for users, integrations, models, and
MCP servers. Use accessible keyboard and loading/error states.

**Tests:** component and end-to-end journeys for chat, filter changes, admin
permissions, and safe rendering of unknown output types.

### Phase 11 — Exports, voice, and domains

Add permission-checked CSV/Excel/PDF export jobs with expiring downloads,
export history, optional browser speech-to-text with explicit confirmation,
and tenant domain/subdomain resolution. Voice responses remain future work
unless separately approved.

**Tests:** export ownership, sensitive-column permissions, expiry, domain
resolution, and voice-input fallback.

### Phase 12 — Production readiness

Run security, dependency, integration, load, and recovery tests; add metrics,
tracing, monitoring, backup/restore runbooks, deployment procedures, and a
release checklist. Resolve every accepted high-severity finding before release.

**Exit criterion:** all acceptance tests, including tenant isolation,
permission enforcement, MCP safety, report traceability, and authorized export
access, pass in the production-like environment.

## Cross-cutting implementation rules

1. Financial figures are produced only by the backend calculation layer from
   source data; an AI response never supplies a numeric value on its own.
2. No raw SQL, shell command, Python execution, arbitrary URLs, or unapproved
   MCP tool call can be reached through chat.
3. Every protected resource and background task carries verified tenant and
   user context. IDs from the frontend never establish authorization.
4. All phase changes include automated tests, a `docs/PHASE_N.md` note, and
   user confirmation before the next phase begins.
5. Real credentials from the supplied configuration are treated as compromised
   if they were shared in an attachment. They will not be copied into this
   repository, logs, or documentation; rotate them with the provider.

## Immediate next step

After approval, begin **Phase 1 only**. No live API mapping or business-rule
assumption will be made until the unresolved decisions in `OPEN_QUESTIONS.md`
are answered or explicitly deferred.
