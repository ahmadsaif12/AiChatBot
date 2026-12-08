# Open Questions and Decisions Needed

These decisions affect security, finance accuracy, data retention, or external
integration behavior. They must be confirmed before the relevant phase starts.

## Required before Phase 1

1. **Database and Redis provisioning:** Should local development use the
   Docker Compose PostgreSQL and Redis services, and is Docker available on
   the intended developer/deployment machines?
2. **Secret handling:** Credentials were included in the provided pasted
   configuration. Please rotate those secrets and provide new values only via
   a secure environment/secrets manager when needed. They will not be added to
   source control or `.env.example`.
3. **Frontend build choice:** This plan uses React + TypeScript with Vite,
   matching the latest request for React. Confirm this rather than Next.js,
   which appears in the pasted project brief.

## Required before Phase 2–3

4. **Identity:** Is email/password sufficient for MVP, or is SSO required?
   What email service should send verification and password-reset messages?
5. **Initial roles:** Confirm the MVP roles and permissions for Super Admin,
   Company Admin, Manager, and User. Can one user belong to more than one
   company?
6. **Tenant selection:** Should a user select a company after login, or should
   tenant be resolved only from a domain/subdomain for MVP?
7. **Plans and billing:** What are the starting plans, quota values, reset
   point (calendar month vs. subscription anniversary), overage rule, and
   payment/approval flow?

## Required before Phase 4

8. **AI providers/models:** Which two models must be enabled for MVP? Which
   provider accounts/base URLs are approved? May users choose models, or only
   Company Admins?
9. **AI retention:** May provider requests be retained by providers? What data
   redaction policy applies to financial/customer information sent for
   summaries after backend calculation?

## Required before Phase 5

10. **Account Transaction API contract:** Provide authorization approval and
    a safe non-production company/database identifier if available. We must
    confirm response shape, field semantics, authentication, pagination,
    filters, cancellation/return indicators, rate limits, timeout expectations,
    and whether the endpoint is HTTPS-only before building a mapping.
11. **Accounting rules:** What exact definitions should distinguish sales,
    purchases, expenses, cash sales, credit sales, receivables, payables,
    refunds, and outstanding balances? Who signs off on the accounting
    calculations?
12. **Data freshness:** What is the required refresh cadence and permitted
    cache lifetime per source? Are full-source downloads allowed, and what is
    the maximum expected payload size?
13. **Integration policy:** Is the initial approved-host allowlist limited to
    the supplied Global Tech Solution hosts? Which API auth methods and custom
    headers are permitted for tenant-managed integrations?

## Required before Phase 6

14. **MCP transports:** Which MCP transports are allowed in MVP (for example,
    Streamable HTTP and/or SSE)? Is local stdio explicitly prohibited in
    production?
15. **MCP trust model:** Can Company Admins connect any server on the approved
    URL allowlist, or does Super Admin approval come first? Which authentication
    methods can be stored?
16. **Tool policy:** Which tool categories are allowed initially, and which
    require explicit per-user consent or elevated permissions?

## Required before Phases 7–12

17. **Chat and audit retention:** How long should chats, tool logs, source
    snapshots, audit logs, exports, and deleted-user records be retained?
18. **Exports:** Which reports require Excel, PDF, CSV, or all formats? Are
    there columns that must never be exported for certain roles?
19. **Voice:** Is browser speech-to-text acceptable for MVP, or is a server
    transcription provider required? Is Nepali support in scope now or later?
20. **Domains:** Which plans may use custom domains, and who operates DNS/SSL
    verification? Are subdomains enough for the MVP?
21. **Deployment:** Target cloud/VPS, backup location/retention, monitoring
    platform, recovery objective (RPO/RTO), and required compliance standards.

## Decisions already reflected in the plan

- FastAPI is the backend framework.
- The frontend is proposed as React + TypeScript (Vite) pending confirmation.
- PostgreSQL, Redis, Celery, Pandas/NumPy, the official Python MCP SDK, and
  Docker + Nginx are the proposed stack.
- The initial financial integration is the configurable per-company Account
  Transaction API; its concrete data mapping is deliberately deferred until a
  verified response is available.
