# AI Chatbot MCP Platform

A secure, multi-company platform for answering business-data questions with validated reports, dashboards, and approved MCP tools.

> Status: Phase 1 foundation complete. Authentication, tenant records, AI providers, external data integrations, financial calculations, and chat are deliberately not implemented yet.

## Services

| Service | Purpose | Local address |
| --- | --- | --- |
| Nginx gateway | Single browser entry point and reverse proxy | `http://localhost:8080` |
| React frontend | Foundation UI for chat/admin workspace | `http://localhost:8080` |
| FastAPI backend | Security boundary and documented application API | `http://localhost:8080/docs` |
| PostgreSQL | Persistent application data | Internal only |
| Redis | Cache, task broker, and short-lived state | Internal only |
| Celery worker | Background task runner | Internal only |
| MCP reporting server | Internal approved-tool service scaffold | Internal only |

## Local setup

1. Copy the safe template and choose local-only placeholder values:

   ```bash
   cp .env.example .env
   ```

2. Start the full stack:

   ```bash
   docker compose up --build
   ```

3. Open the frontend at `http://localhost:8080`, the health endpoint at `http://localhost:8080/health`, and Swagger at `http://localhost:8080/docs`.

4. Stop services with `docker compose down`. Add `--volumes` only when you intentionally want to remove local PostgreSQL and Redis development data.

### Docker (`:8080`) vs Vite dev (`:5173`) — pick one mode

- **Docker mode:** open `http://localhost:8080`. Nginx proxies `/` to the
  frontend and `/health` / `/api/` to the backend. The backend port is
  deliberately not published to the host, so `http://localhost:8000` does not
  answer in this mode — that is expected, not a failure.
- **Local dev mode:** run `make dev-backend` and `make dev-frontend` in
  separate terminals, then open `http://localhost:5173`. Vite proxies
  `/health` and `/api` to `http://127.0.0.1:8000` (override with
  `VITE_BACKEND_URL`). Run `make install-backend` once before the first
  `make dev-backend`.
- Do not mix the modes: the `:5173` frontend shows **Backend: Unavailable**
  while only the Docker stack is running, and the `:8080` frontend needs the
  Docker stack (`make up-build`).

## Make commands

The root `Makefile` provides the same setup, verification, and Docker commands
from one place. Run `make help` to list every target. The usual workflow is:

```bash
make env          # creates .env only when it is missing
make install       # installs all service development dependencies
make check         # runs linters, tests, and the frontend production build
make up-build      # builds images and starts the full Docker stack (detached)
```

The stack runs in the background, so `make up`/`make up-build` return
immediately. Use `make logs` to follow output and `make ps` to check status.

Use `make down` to stop the containers while preserving PostgreSQL and Redis
data. `make down-v` (alias: `make down-volumes`) also removes that data permanently.

## Run checks without Docker

The backend and MCP service each have their own virtualenv
(`backend/.venv`, `mcp-server/.venv`); `make install-backend` /
`make install-mcp` create it if missing and install into it. Never pip-install
into the system Python — Debian/Ubuntu blocks that (PEP 668,
"externally-managed-environment"). The frontend uses npm.

```bash
make install-backend   # creates backend/.venv and installs dev deps into it
make test-backend lint-backend

make install-mcp       # creates mcp-server/.venv and installs dev deps into it
make test-mcp lint-mcp

cd frontend
npm install
npm run test
npm run lint
npm run build
```

## Security baseline

- No real credentials belong in this repository. `.env.example` contains only placeholders.
- The backend starts with redacted structured logging and a production guard against the placeholder application secret.
- The MCP service has no database, network, shell, or arbitrary-code tool.
- External APIs and AI provider access are not wired in yet. They will be introduced only after the relevant open questions and authorization are confirmed.

## Report-result caching

The backend includes a Redis-backed cache for validated report results. A
future report handler must authorize the request first, then use the cache with
the company, report type, and normalized filters. Repeating the same request
for the same company reuses the result for five minutes by default, avoiding an
unnecessary database or accounting-API request. Set
APP_REPORT_CACHE_TTL_SECONDS to adjust this local timeout. Cache keys are
hashed and never contain raw company or filter values.

## Documentation

- [Implementation plan](docs/IMPLEMENTATION_PLAN.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Open questions](docs/OPEN_QUESTIONS.md)
- [Phase 1 notes](docs/PHASE_1.md)
- [Accounting reporting, MCP middleware, and settings](docs/ACCOUNTING_REPORTING.md)
