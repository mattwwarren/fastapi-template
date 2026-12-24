# Dependency Injection and Sessions

## Request sessions

`fastapi_template/db/session.py:SessionDep` is `Annotated[AsyncSession, Depends(get_session)]`. Inject it into a route parameter, as `fastapi_template/api/health.py:health` does. `get_session` uses the current app's session maker, yields one request-scoped session, then closes it when the dependency finishes. It does not commit on success. If request work raises, it rolls back and re-raises.

Pass that same session explicitly as the first argument to service functions.
When a request also has tenant or authorization context, pass the needed context explicitly as well.

<!-- COPIER:PROFILE-DEMO-BEGIN -->
In the demo profile, `fastapi_template/services/organization_service.py:get_organization` accepts `AsyncSession` first, and `fastapi_template/api/organizations.py:get_org` passes its injected session and `tenant.user_id` so the query can enforce membership.
<!-- COPIER:PROFILE-DEMO-END -->

## Transaction ownership

Services flush so generated values and constraint failures surface, but do not commit. For an undecorated write, request code commits once after the service succeeds. `db/session.py:get_session` never commits automatically.

<!-- COPIER:PROFILE-DEMO-BEGIN -->
For an endpoint decorated with `log_activity_decorator`, the handler stages its changes and returns. `fastapi_template/core/activity_logging.py:log_activity_decorator` then stages activity and commits the shared request session once. If the handler or wrapper fails, the error propagates and the dependency rolls the transaction back.
<!-- COPIER:PROFILE-DEMO-END -->

## Background work

Background work has no request connection. Open a separate session from the module-level `fastapi_template.db.session.async_session_maker` with its async context manager; do not retain or reuse a request's `SessionDep` after the request ends.

The background task owns its transaction. Services only flush, and `get_session` is not involved, so closing the session without a commit discards the write. Call `await session.commit()` after the service succeeds, or open the session with `async_session_maker.begin()`, which commits on success and rolls back if the block raises.
