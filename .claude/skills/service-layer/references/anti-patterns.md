# Layering Anti-Patterns

Use the paired call sites to keep the warning grounded in a working pattern. Profile-specific examples are marked so generated projects do not point to omitted modules.

## Sessions and persistence

- **DO** inject the request session as `SessionDep`; `fastapi_template/api/health.py:health` shows the shared route pattern for a DB probe.
- **DON'T** construct or manage a session in a route or put a multi-step persistence workflow there. `fastapi_template/db/session.py:get_session` owns the session lifecycle; pass its injected `SessionDep` to reusable service work.

<!-- COPIER:PROFILE-DEMO-BEGIN -->
- **DO** pass the injected session to `fastapi_template/services/organization_service.py:get_organization` from `fastapi_template/api/organizations.py:get_org`.
- **DON'T** replace that call with route-owned persistence or a second session.

## Validation and shared endpoint work

- **DO** use `fastapi_template/models/organization.py:OrganizationCreate.validate_name` for trimming and checking a name's local shape.
- **DON'T** query the database from that validator to check uniqueness. Put database-dependent decisions in service work, such as `fastapi_template/services/organization_service.py:create_organization`.
- **DO** reuse `fastapi_template/services/organization_service.py:get_organization` from both `fastapi_template/api/organizations.py:get_org` and `update_org`.
- **DON'T** call one route handler from another. Reuse the service function so HTTP parsing and response handling stay at the route boundary.
<!-- COPIER:PROFILE-DEMO-END -->
