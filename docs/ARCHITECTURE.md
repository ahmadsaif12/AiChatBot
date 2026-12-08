# Architecture

## Trust boundaries

```text
Browser ──HTTPS──> Nginx ──> React frontend
                       └──> FastAPI backend ──> PostgreSQL / Redis / Celery
                                                  └──> approved MCP servers
                                                  └──> approved data APIs
                                                  └──> configured AI providers
```

Only FastAPI crosses from the browser into application or external systems. It will authenticate the user, resolve the tenant, enforce role/permission policy, validate input, and record audit events before later phases can perform a sensitive operation.

## Service responsibilities

### React frontend

Renders UI and holds no credential, tenant-authorization, or calculation logic. It calls only the FastAPI public API through Nginx.

### FastAPI backend

Owns authentication, authorization, tenant isolation, integrations, provider gateway, report orchestration, response validation, and export authorization. It is the only component permitted to retrieve encrypted credentials.

### Internal MCP reporting service

Provides narrowly scoped reporting tools over the official Python MCP SDK. In the foundation phase, it exposes only an availability tool. Future tools will receive a backend-issued, tenant-bound execution context and will not execute arbitrary requests.

### Data and workers

PostgreSQL will store application-owned configuration and audit records. Redis will supply cache and task-broker functionality. Celery will handle work that should not occupy an HTTP request, such as exports and source refreshes.

## Financial-result path (target design)

1. A user submits a question to FastAPI.
2. FastAPI verifies identity, tenant, quota, and permissions.
3. The AI gateway receives approved tool descriptions—not direct data access.
4. FastAPI validates the requested tool and tool input before execution.
5. The integration layer retrieves authorized source data.
6. The Pandas calculation layer produces traceable values, tables, and chart specifications.
7. The AI may turn those validated results into plain-language explanation; it must not supply financial numbers independently.
8. FastAPI returns a fixed structured response for React to render.

## Phase 1 implementation status

The process boundary, configuration, baseline migration, logging policy, containers, health check, React scaffold, and MCP scaffold exist. No users, tenant data, external connections, or financial reports exist yet.
