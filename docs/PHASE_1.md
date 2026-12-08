# Phase 1 — Foundation

## Delivered

- Separate FastAPI backend, React + TypeScript frontend, and official-Python-SDK MCP service packages.
- Docker Compose topology for PostgreSQL, Redis, Alembic migration job, FastAPI, Celery, MCP service, React frontend, and Nginx gateway.
- Typed backend settings with a safe `.env.example` that contains no real provider, MCP, or accounting credentials.
- Baseline Alembic revision, async SQLAlchemy session infrastructure, and a Celery application scaffold.
- FastAPI liveness endpoint at `/health` and Swagger/OpenAPI at `/docs`.
- Structured logging with recursive redaction of common credential fields and bearer-token values.
- MCP server with a single non-sensitive status tool only; it has no tools for network access, data access, shell execution, or code execution.
- React foundation screen that verifies the backend health endpoint and uses Tailwind, React Query, and accessible status text.
- Backend, MCP, and frontend smoke tests.

## Deliberate exclusions

No authentication, database domain tables, live API calls, provider key, financial calculation, dashboard data, user data, or chat tooling has been implemented. These belong to later phases and require the decisions documented in `OPEN_QUESTIONS.md`.

## Verification

Run from the repository root after copying `.env.example` to `.env`:

```bash
docker compose config
docker compose up --build
```

Then visit `http://localhost:8080/health` and `http://localhost:8080/docs`.

Service-level checks are listed in the root README. The exact results of this environment's test run are added after dependency installation and execution.
