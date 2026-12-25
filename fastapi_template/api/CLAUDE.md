# API Layer

HTTP endpoints handle routing and serialization.
<!-- COPIER:PROFILE-DEMO-BEGIN -->
Services flush; transaction owners commit.
<!-- COPIER:PROFILE-DEMO-END -->

## Router Registration

```python
# In routes.py:
router.include_router(health.router)
```

<!-- COPIER:PROFILE-DEMO-BEGIN -->
Register document, organization and membership routers here as well. Their
domain modules ship with demo profiles.
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
The user router is available with the integration profiles:

```python
router.include_router(users.router)
```
<!-- COPIER:PROFILE-INTEGRATION-END -->

## Dependency Injection

The health router uses the shared database session dependency:

```python
async def health(session: SessionDep) -> dict[str, str]:
    return {"status": "ok"}
```

- `SessionDep` - async database session (from `db/session.py`)

<!-- COPIER:PROFILE-DEMO-BEGIN -->
- `TenantDep` - tenant/organization context for demo routes
- `ParamsDep` - pagination parameters for list routes

Use `TenantDep` on demo routes that read tenant-scoped resources.
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
- `CurrentUserFromHeaders` - required auth, reads verified gateway headers

```python
async def read_current_user(current_user: CurrentUserFromHeaders) -> CurrentUser:
    return current_user
```

The user list endpoint combines authentication with pagination:

```python
@router.get("", response_model=Page[UserRead])
async def list_users_endpoint(
    session: SessionDep,
    params: ParamsDep,
    current_user: CurrentUserFromHeaders,
) -> Page[UserRead]:
```
<!-- COPIER:PROFILE-INTEGRATION-END -->

<!-- COPIER:PROFILE-DEMO-BEGIN -->
## Transaction Ownership

Services only `flush()`. Undecorated endpoints commit explicitly. An endpoint
using `log_activity_decorator` leaves commit to the wrapper, which stages the
activity and commits the request session after the handler returns.

```python
@router.patch("/{document_id}")
@log_activity_decorator(ActivityAction.UPDATE, "document")
async def update_document_endpoint(document_id: UUID, payload: DocumentUpdate, session: SessionDep) -> Document:
    document = await get_document(session, document_id)
    updated = await update_document(session, document, payload)  # flushes changes
    return updated  # wrapper commits update and activity together

# An undecorated endpoint commits its own transaction.
document = await create_document(session, payload)
await session.commit()
return document
```
<!-- COPIER:PROFILE-DEMO-END -->

## Response Models and Status Codes

On create routes, specify a response model and successful status explicitly.
For delete routes with no response body, return HTTP 204.

## Error Handling

IntegrityError for unique constraint violations should be handled around the
service call that flushes the constraint:

```python
try:
    await create_record(session, payload)
except IntegrityError as e:
    error_str = str(e).lower()
    if "unique" in error_str:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The value conflicts with an existing record",
        ) from None
    raise
```

<!-- COPIER:PROFILE-DEMO-BEGIN -->
## Activity Logging

With a decorated endpoint, an exception from the handler skips activity staging
and commit. A staging or commit error propagates; `get_session` rolls back the
request transaction. Direct `log_activity(..., session=session)` only stages a
row, so its caller calls `log_activity` before committing. Without a session,
logging commits in its own transaction and suppresses failures.

```python
@router.post("/", ...)
@log_activity_decorator(ActivityAction.CREATE, "document")
async def create_document(...):
```

For delete endpoints, specify the ID parameter:
```python
@log_activity_decorator(ActivityAction.DELETE, "document", resource_id_param_name="document_id")
```
<!-- COPIER:PROFILE-DEMO-END -->

<!-- COPIER:PROFILE-DEMO-BEGIN -->
## Pagination

```python
page = await apaginate(session, select(Document).order_by(col(Document.created_at).desc()), params)
return create_page(page.items, total=page.total, params=params)
```
<!-- COPIER:PROFILE-DEMO-END -->

<!-- COPIER:PROFILE-DEMO-BEGIN -->
## Relationship Expansion

Query relationships separately after the main operation to avoid eager loading
complexity. Batch related-resource queries before attaching the results to
response models.

For lists, use batch query functions (see services/CLAUDE.md) to prevent N+1.
<!-- COPIER:PROFILE-DEMO-END -->

## Background Tasks

Use FastAPI `BackgroundTasks` when work should run after a successful response.
This keeps follow-up work behind the decorated endpoint's commit:

```python
background_tasks.add_task(send_notification, resource_id)
```
