# API Layer

HTTP endpoints. Handles routing, serialization, and auth. Services flush; transaction owners commit.

## Router Registration

```python
# In domain router file:
router = APIRouter(prefix="/users", tags=["users"])

# In routes.py:
router.include_router(users.router)
```

## Dependency Injection

Standard dependencies available in endpoint signatures:

```python
@router.get("/", response_model=Page[UserRead])
async def list_users(
    session: SessionDep,                    # AsyncSession
    current_user: CurrentUserFromHeaders,   # Required auth
    tenant: TenantDep,                      # Tenant context
    params: ParamsDep,                      # Pagination params
) -> Page[UserRead]:
```

- `SessionDep` - async database session (from `db/session.py`)
- `CurrentUserFromHeaders` - required auth, reads Oathkeeper headers
- `TenantDep` - tenant/organization context
- `ParamsDep` - pagination parameters

## Transaction Ownership

Services only `flush()`. Undecorated endpoints commit explicitly. An endpoint
using `log_activity_decorator` leaves commit to the wrapper, which stages the
activity and commits the request session after the handler returns.

```python
@router.patch("/{user_id}")
@log_activity_decorator(ActivityAction.UPDATE, "user")
async def update_user_endpoint(user_id: UUID, payload: UserUpdate, session: SessionDep) -> User:
    user = await get_user(session, user_id)
    updated = await update_user(session, user, payload)  # flushes changes
    return updated  # wrapper commits update and activity together

# An undecorated endpoint commits its own transaction.
user = await create_user(session, payload)
await session.commit()
return user
```

## Response Models and Status Codes

Always specify both:

```python
@router.post("/", response_model=UserRead, status_code=status.HTTP_201_CREATED)
@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
```

## Error Handling

IntegrityError for unique constraint violations should be handled around the
service call that flushes the constraint:

```python
try:
    await create_user(session, payload)
except IntegrityError as e:
    error_str = str(e).lower()
    if "uq_app_user_email" in error_str or "unique" in error_str:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email already exists",
        ) from None
    raise
```

## Activity Logging

With a decorated endpoint, an exception from the handler skips activity staging
and commit. A staging or commit error propagates; `get_session` rolls back the
request transaction. Direct `log_activity(..., session=session)` only stages a
row, so its caller calls `log_activity` before committing. Without a session,
logging commits in its own transaction and suppresses failures.

```python
@router.post("/", ...)
@log_activity_decorator(ActivityAction.CREATE, "user")
async def create_user(...):
```

For delete endpoints, specify the ID parameter:
```python
@log_activity_decorator(ActivityAction.DELETE, "user", resource_id_param_name="user_id")
```

## Pagination

```python
page = await apaginate(session, select(User).order_by(col(User.created_at).desc()), params)
return create_page(page.items, total=page.total, params=params)
```

## Relationship Expansion

Query relationships separately after main operation to avoid eager loading complexity:

```python
user = await get_user(session, user_id)
user_orgs = await get_orgs_for_user(session, user.id)
response = UserRead.model_validate(user)
response.organizations = user_orgs
```

For lists, use batch query functions (see services/CLAUDE.md) to prevent N+1.

## Background Tasks

Use FastAPI `BackgroundTasks` when work should run after a successful response.
This keeps work such as a welcome email behind the decorated endpoint's commit:

```python
background_tasks.add_task(send_notification, user.id)
```
