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
@router.patch("/{organization_id}", response_model=OrganizationRead)
@log_activity_decorator(ActivityAction.UPDATE, "organization")
async def update_org(
    organization_id: UUID,
    payload: OrganizationUpdate,
    session: SessionDep,
    tenant: tenant_core.TenantDep,
    role_check: RequireAdmin,
) -> OrganizationRead:
    organization = await get_organization(session, organization_id, user_id=tenant.user_id)
    if not organization:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organization not found")
    updated = await update_organization(session, organization, payload)  # flushes changes
    return OrganizationRead.model_validate(updated)  # wrapper commits update and activity together

# Code without the decorator commits its own transaction.
organization = await create_organization(session, payload)
await session.commit()
```
<!-- COPIER:PROFILE-DEMO-END -->

## Response Models and Status Codes

On create routes, specify a response model and successful status explicitly.
For delete routes with no response body, return HTTP 204.

<!-- COPIER:PROFILE-DEMO-BEGIN -->
## Error Handling

IntegrityError for unique constraint violations should be handled around the
service call that flushes the constraint:

```python
try:
    membership = await create_membership(session, payload)
except IntegrityError as e:
    if "uq_membership_user_org" in str(e):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="User is already a member of this organization",
        ) from None
    raise
```
<!-- COPIER:PROFILE-DEMO-END -->

<!-- COPIER:PROFILE-DEMO-BEGIN -->
## Activity Logging

With a decorated endpoint, an exception from the handler skips activity staging
and commit. A staging or commit error propagates; `get_session` rolls back the
request transaction. Direct `log_activity(..., session=session)` only stages a
row, so its caller calls `log_activity` before committing. Without a session,
logging commits in its own transaction and suppresses failures.

```python
@router.post("", response_model=DocumentRead, status_code=status.HTTP_201_CREATED)
@log_activity_decorator(ActivityAction.CREATE, "document")
async def upload_document(
    session: SessionDep,
    tenant: tenant_core.TenantDep,
    storage_service: StorageServiceDep,
    file: UploadFile = File(...),
) -> DocumentRead:
    ...
```

For delete endpoints, specify the ID parameter:
```python
@log_activity_decorator(ActivityAction.DELETE, "document", resource_id_param_name="document_id")
```
<!-- COPIER:PROFILE-DEMO-END -->

<!-- COPIER:PROFILE-DEMO-BEGIN -->
## Pagination

```python
statement = (
    select(Document)
    .where(col(Document.organization_id) == tenant.organization_id)
    .order_by(col(Document.created_at).desc())
)
page = await apaginate(session, statement, params)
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
<!-- COPIER:PROFILE-DEMO-BEGIN -->
This keeps follow-up work behind the decorated endpoint's commit.
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->

The user create endpoint queues its welcome email this way:

```python
background_tasks.add_task(send_welcome_email_task, user.id, user.email)
```
<!-- COPIER:PROFILE-INTEGRATION-END -->
