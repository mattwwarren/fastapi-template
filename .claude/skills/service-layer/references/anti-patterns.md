# Layering Anti-Patterns

Use the paired call sites to keep the warning grounded in a working pattern. Profile-specific examples are marked so generated projects do not point to omitted modules.

## Sessions and persistence

- **DO** inject the request session as `SessionDep`; `fastapi_template/api/health.py:health` shows the shared route pattern for a DB probe.
- **DON'T** construct or manage a session in a route or put a multi-step persistence workflow there. `fastapi_template/db/session.py:get_session` owns the session lifecycle; pass its injected `SessionDep` to reusable service work.

<!-- COPIER:PROFILE-DEMO-BEGIN -->
- **DO** pass the injected session to `fastapi_template/services/organization_service.py:get_organization` from `fastapi_template/api/organizations.py:get_org`.
- **DON'T** replace the `fastapi_template/services/organization_service.py:get_organization` call with route-owned persistence or a second session.
<!-- COPIER:PROFILE-DEMO-END -->

## Validation

- **DO** declare local field checks on the schema, as `fastapi_template/db/session.py:PoolConfig` does with its bounds on `size`.
- **DON'T** query the database from a validator. A check such as the `size` bound on `fastapi_template/db/session.py:PoolConfig` needs only the value itself; database-dependent decisions belong in service work.

<!-- COPIER:PROFILE-DEMO-BEGIN -->
- **DO** use `fastapi_template/models/organization.py:OrganizationCreate.validate_name` for trimming and checking a name's local shape.
- **DON'T** query the database from that validator to check uniqueness. Such a check would belong in a service function like `fastapi_template/services/organization_service.py:create_organization`; no uniqueness check exists there today.
<!-- COPIER:PROFILE-DEMO-END -->

## Shared endpoint work

- **DO** keep each handler's response handling its own, as `fastapi_template/api/health.py:health` and `fastapi_template/api/health.py:liveness` do.
- **DON'T** call one route handler, such as `fastapi_template/api/health.py:health`, from another. Move shared work into a service function so HTTP parsing and response handling stay at the route boundary.

<!-- COPIER:PROFILE-DEMO-BEGIN -->
- **DO** reuse `fastapi_template/services/organization_service.py:get_organization` from both `fastapi_template/api/organizations.py:get_org` and `fastapi_template/api/organizations.py:update_org`.
- **DON'T** have `fastapi_template/api/organizations.py:update_org` call `get_org`; both call the service function.
<!-- COPIER:PROFILE-DEMO-END -->
