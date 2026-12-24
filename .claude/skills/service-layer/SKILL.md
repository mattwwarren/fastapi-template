---
name: service-layer
description: "Use when creating a new endpoint, refactoring a route, or reviewing where business logic belongs."
---

# Service Layer

Keep request handling, reusable business work, and persisted data in separate layers. Follow the existing async SQLModel patterns.

## Boundaries

- `api/` owns HTTP input and output: routing, status codes, serialization, pagination, and request transaction ownership.
- `services/` owns reusable async business logic and data access. Pass `AsyncSession` explicitly as the first argument. Flush changes; do not commit.
- `models/` defines SQLModel tables and Create/Read/Update schemas. Validators handle deterministic field checks, not database queries.
- Keep dependencies flowing from routes to services to models and the database. Services must not import route handlers or translate domain failures into HTTP responses.

## Example

- **DO** inject the request session as `SessionDep`; `fastapi_template/api/health.py:health` and `fastapi_template/db/session.py:get_session` show the route and dependency sides.
- **DON'T** put reusable business or persistence workflows in a route. `fastapi_template/db/session.py:get_session` owns the session lifecycle; pass its `SessionDep` to reusable work.

<!-- COPIER:PROFILE-DEMO-BEGIN -->
`fastapi_template/api/organizations.py:get_org` passes its session and tenant user ID to `fastapi_template/services/organization_service.py:get_organization`, then handles the HTTP response. The lookup stays in the service, not the route.
<!-- COPIER:PROFILE-DEMO-END -->

## Guides

- Open [dependency injection](references/dependency-injection.md) when wiring request or background sessions, preserving tenant context, or deciding who commits.
- Open [error handling](references/error-handling.md) when placing a domain failure or translating one to an HTTP response.
- Open [anti-patterns](references/anti-patterns.md) when deciding whether validation, persistence, or shared endpoint work belongs in a route, schema, or service.
