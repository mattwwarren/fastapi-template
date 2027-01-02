# Activity Logging Guide

Comprehensive guide for implementing and using activity logging in the FastAPI application.

## Overview

Activity logging stores an audit trail of important operations and emits
structured events with request context. The database row captures:

- **What**: Action and resource type
- **Resource**: Optional resource ID
- **When**: Timestamp of the activity
- **Details**: Optional operation metadata

`request_id`, `user_id`, and `org_id` are structured log context, not activity
table columns. Each can be `None` when it is unavailable during logging.

## Architecture

### Components

1. **ActivityLog Model**: Database table storing audit events
2. **ActivityAction Enum**: Predefined action types
3. **log_activity() Function**: Core logging mechanism
4. **log_activity_decorator()**: Decorator for automatic logging on endpoints
5. **Activity Logging Middleware**: Automatic context propagation

### Data Flow

```
Request arrives
↓
TenantIsolationMiddleware extracts tenant context
↓
LoggingMiddleware sets request_id before the endpoint runs
↓
Endpoint handler executes
↓
Decorator stages activity and commits the request session after handler success
↓
ActivityLog and the primary change are committed together
```

## Usage Patterns

### Pattern 1: Automatic Logging with Decorator

```python
from fastapi_template.core.activity_logging import ActivityAction, log_activity_decorator

@router.post("", response_model=UserRead, status_code=201)
@log_activity_decorator(ActivityAction.CREATE, "user")
async def create_user_endpoint(
    payload: UserCreate,
    session: SessionDep,
) -> User:
    """Create user with automatic activity logging."""
    user = User(**payload.model_dump())
    session.add(user)
    await session.flush()  # Get generated ID and surface constraints early.
    # After this handler returns, the decorator stages activity and commits:
    # - action: CREATE
    # - resource_type: "user"
    # - resource_id: user.id (from response)
    # - request_id, user_id and org_id from logging context, if available
    return user

@router.delete("/{user_id}", status_code=204)
@log_activity_decorator(
    ActivityAction.DELETE, "user",
    resource_id_param_name="user_id"  # For 204 responses with no body
)
async def delete_user_endpoint(
    user_id: UUID,
    session: SessionDep,
) -> None:
    """Delete user with activity logging."""
    user = await get_user(session, user_id)
    await session.delete(user)
    # The decorator commits deletion and activity, using the path ID.
```

If a handler raises, the decorator skips activity staging and commit. If
activity staging or the wrapper commit fails, the error propagates and
`get_session` rolls back the request transaction. A successful
`activity_logged` event with `transaction_mode="transactional"` means the row
was staged; it does not mean commit succeeded. `activity_logging_failed` records
a staging failure before it is re-raised. With no supplied session, logging
commits in its own transaction and suppresses failures.

### Pattern 2: Manual Logging in Business Logic

```python
from fastapi_template.core.activity_logging import log_activity, ActivityAction

async def archive_document(
    session: AsyncSession,
    document_id: UUID,
    tenant: TenantContext,
) -> None:
    """Archive document with activity logging."""
    document = await get_document(session, document_id)
    document.archived_at = datetime.now(UTC)
    session.add(document)

    # Stage audit activity before the caller's one commit.
    await log_activity(
        action=ActivityAction.UPDATE,
        resource_type="document",
        resource_id=document_id,
        details={"action": "archive"},
        session=session,  # Uses same transaction
    )
    await session.commit()
```

### Pattern 3: Fire-and-Forget Logging for Background Tasks

```python
from fastapi_template.core.activity_logging import log_activity, ActivityAction

async def send_email_notification(user_id: UUID, email: str) -> None:
    """Background task - log independently from request."""
    try:
        # Send email logic...
        pass
    finally:
        # Log after email sent (success or failure)
        await log_activity(
            action=ActivityAction.CREATE,
            resource_type="notification",
            details={
                "type": "email",
                "recipient": email,
                "success": True,
            },
            # No session provided - logs in separate transaction
        )
```

## Request Context Inheritance

The activity logger reads context from `get_logging_context()` when it emits
activity events. Values can be absent, so user and organization identity remain
nullable; the resource ID is not used to fill in an actor.

### Extracted Fields

| Field | Source | Purpose |
|-------|--------|---------|
| `request_id` | x-request-id header or generated | Request correlation/tracing |
| `user_id` | Request context when available | Actor context |
| `org_id` | Request context when available | Organization context |

### Accessing in Endpoints

Context is automatically available via dependency injection:

```python
from fastapi_template.core.logging import get_logging_context

@router.post("/documents")
async def create_document(
    file: UploadFile,
    session: SessionDep,
    tenant: TenantDep,
) -> DocumentRead:
    """Access request context in endpoint."""
    # Get full context
    context = get_logging_context()
    print(context)
    # {"request_id": "req-abc123def456", "user_id": None, "org_id": None}

    # ... create document ...

    # Context appears on the structured activity event; the row is staged.
    await log_activity(
        action=ActivityAction.CREATE,
        resource_type="document",
        resource_id=document.id,
        session=session,
    )
    # A caller using log_activity directly must commit this session afterward.
```

## Activity Log Schema

### Database Fields

```sql
CREATE TABLE activity_log (
    id UUID PRIMARY KEY,
    action VARCHAR(20) NOT NULL,           -- create, read, update, delete, login, logout
    resource_type VARCHAR(100) NOT NULL,   -- "user", "document", "organization"
    resource_id UUID,                      -- ID of affected resource
    details JSONB NOT NULL DEFAULT '{}',   -- Additional metadata
    created_at TIMESTAMP NOT NULL,         -- When action occurred
    updated_at TIMESTAMP NOT NULL          -- Last modified (soft deletes)
);
```

### JSON Details Field

The `details` field stores operation-specific metadata:

```python
# Document upload
details = {
    "filename": "report.pdf",
    "size_bytes": 1024000,
    "content_type": "application/pdf",
    "tags": ["report", "financial"],
}

# User update
details = {
    "fields_changed": ["name", "email"],
    "old_email": "old@example.com",
    "new_email": "new@example.com",
}

# Batch operation
details = {
    "batch_id": "batch-123",
    "count": 50,
    "duration_seconds": 2.5,
}

# Error scenario
details = {
    "error_type": "ValidationError",
    "error_message": "Invalid email format",
    "attempted_value": "invalid-email",
}
```

## Query Examples

Customer examples resolve tenant-authorized `(resource_type, resource_id)` pairs
from the resource tables, then apply the positive ordinary resource-type
allowlist and those pairs before counting, paging, or converting rows. Keeping
the pair together prevents a matching UUID on a different resource type from
becoming visible. The activity table has no tenant or actor columns.

### Audit Trail for User

```python
from sqlalchemy import literal, tuple_
from fastapi_template.models.membership import Membership

# Resolve users through tenant-scoped memberships before reading activity.
authorized_user_resources = select(literal("user"), col(Membership.user_id)).where(
    col(Membership.organization_id) == tenant.organization_id
)
stmt = select(ActivityLog).where(
    col(ActivityLog.resource_type).in_(("user", "organization", "membership", "document")),
    tuple_(col(ActivityLog.resource_type), col(ActivityLog.resource_id)).in_(authorized_user_resources),
    col(ActivityLog.resource_type) == "user",
    col(ActivityLog.resource_id) == target_user_id,
).order_by(col(ActivityLog.created_at).desc()).limit(100)
results = await session.execute(stmt)
actions = results.scalars().all()
```

### Changes to Resource

```python
from sqlalchemy import literal, tuple_
from fastapi_template.models.document import Document

# Resolve each document with its type in the authenticated tenant.
authorized_document_resources = select(literal("document"), col(Document.id)).where(
    col(Document.organization_id) == tenant.organization_id
)
stmt = select(ActivityLog).where(
    col(ActivityLog.resource_type).in_(("user", "organization", "membership", "document")),
    tuple_(col(ActivityLog.resource_type), col(ActivityLog.resource_id)).in_(authorized_document_resources),
    col(ActivityLog.resource_type) == "document",
    col(ActivityLog.resource_id) == document_id,
).order_by(col(ActivityLog.created_at)).limit(100)
results = await session.execute(stmt)
changes = results.scalars().all()
```

### Recent Activity for Organization

```python
from sqlalchemy import literal, tuple_
from fastapi_template.models.organization import Organization

# The organization ID and its resource type come from the tenant lookup.
authorized_organization_resources = select(literal("organization"), col(Organization.id)).where(
    col(Organization.id) == tenant.organization_id
)
stmt = select(ActivityLog).where(
    col(ActivityLog.resource_type).in_(("user", "organization", "membership", "document")),
    tuple_(col(ActivityLog.resource_type), col(ActivityLog.resource_id)).in_(authorized_organization_resources),
).order_by(
    col(ActivityLog.created_at).desc()
).limit(100)
results = await session.execute(stmt)
recent = results.scalars().all()
```

### Activity Report

```python
from sqlalchemy import func, tuple_

# Count actions by type
stmt = select(
    ActivityLog.action,
    func.count().label("count")
).where(
    col(ActivityLog.resource_type).in_(("user", "organization", "membership", "document")),
    tuple_(col(ActivityLog.resource_type), col(ActivityLog.resource_id)).in_(authorized_resources),
).group_by(
    ActivityLog.action
)
results = await session.execute(stmt)
summary = results.all()
# [("CREATE", 150), ("UPDATE", 42), ("DELETE", 5)]
```

## Best Practices

### 1. Log Business Operations, Not Technical Details

```python
# GOOD: Business operation
await log_activity(
    action=ActivityAction.UPDATE,
    resource_type="document",
    resource_id=doc_id,
    details={"status": "archived"},
)

# BAD: Too much technical detail
await log_activity(
    action=ActivityAction.UPDATE,
    resource_type="document",
    details={
        "sql_query": "UPDATE documents SET archived_at=...",
        "connection_pool_size": 10,
    },
)
```

### 2. Never Log Sensitive Data

```python
# GOOD: Metadata only
details = {
    "email_changed": True,
    "domain_verified": True,
}

# BAD: Sensitive information
details = {
    "old_password": "SecurePass123!",
    "new_password": "NewPass456!",
    "credit_card": "4532-1488-0343-6467",
}
```

### 3. Use Consistent Resource Types

```python
# Define resource types as constants
RESOURCE_TYPES = {
    "user": "user",
    "organization": "organization",
    "document": "document",
    "membership": "membership",
    "api_key": "api_key",
}

# Use consistently
await log_activity(
    action=ActivityAction.CREATE,
    resource_type=RESOURCE_TYPES["user"],
)
```

### 4. Include Context for Important Operations

```python
# GOOD: Rich context for important operation
await log_activity(
    action=ActivityAction.DELETE,
    resource_type="api_key",
    resource_id=key_id,
    details={
        "key_name": "production-key",
        "age_days": 365,
        "last_used": "2024-01-05T10:30:00Z",
        "reason": "key rotation",
    },
)
```

## Accessing Activity Logs

### In Endpoints

```python
@router.get("/audit-log/{resource_id}")
async def get_resource_audit_log(
    resource_id: UUID,
    session: SessionDep,
    tenant: TenantDep,
) -> list[ActivityLogRead]:
    """Get audit trail for a resource."""
    from sqlalchemy import literal, tuple_
    from fastapi_template.models.document import Document

    # Keep resource type attached to each ID from the tenant-scoped lookup.
    authorized_resources = select(literal("document"), col(Document.id)).where(
        col(Document.id) == resource_id,
        col(Document.organization_id) == tenant.organization_id,
    )
    stmt = (
        select(ActivityLog)
        .where(
            col(ActivityLog.resource_type).in_(("user", "organization", "membership", "document")),
            tuple_(col(ActivityLog.resource_type), col(ActivityLog.resource_id)).in_(authorized_resources),
        )
        .order_by(col(ActivityLog.created_at).desc())
        .limit(100)
    )

    result = await session.execute(stmt)
    return [ActivityLogRead.model_validate(log) for log in result.scalars().all()]
```

### In Reports

```python
# Resource pairs stay in SQL. `org_id` comes from the authenticated tenant
# context; do not build a Python collection of every resource ID.
from sqlalchemy import literal, select, tuple_, union_all
from fastapi_template.models.document import Document
from fastapi_template.models.membership import Membership
from fastapi_template.models.organization import Organization

def tenant_authorized_activity_resources(org_id: UUID):
    resource_pairs = union_all(
        select(literal("document").label("resource_type"), col(Document.id).label("resource_id")).where(
            col(Document.organization_id) == org_id
        ),
        select(literal("user").label("resource_type"), col(Membership.user_id).label("resource_id")).where(
            col(Membership.organization_id) == org_id
        ),
        select(literal("membership").label("resource_type"), col(Membership.id).label("resource_id")).where(
            col(Membership.organization_id) == org_id
        ),
        select(literal("organization").label("resource_type"), col(Organization.id).label("resource_id")).where(
            col(Organization.id) == org_id
        ),
    ).subquery()
    return select(resource_pairs.c.resource_type, resource_pairs.c.resource_id)

async def resource_activity_report(session: AsyncSession, org_id: UUID, days: int = 30):
    """Generate an ordinary activity report for tenant-authorized resource pairs."""
    since = datetime.now(UTC) - timedelta(days=days)
    authorized_resources = tenant_authorized_activity_resources(org_id)

    stmt = (
        select(ActivityLog)
        .where(
            col(ActivityLog.resource_type).in_(("user", "organization", "membership", "document")),
            tuple_(col(ActivityLog.resource_type), col(ActivityLog.resource_id)).in_(authorized_resources),
            col(ActivityLog.created_at) >= since,
        )
        .order_by(col(ActivityLog.created_at))
        .limit(500)
    )

    results = await session.execute(stmt)
    return results.scalars().all()
```

## Compliance & Retention

### GDPR Compliance

- Activity logs contain user identifiers (PII)
- Implement data retention policies
- Support right-to-be-forgotten (anonymization, not deletion)

```python
from sqlalchemy import literal, select, union_all
from fastapi_template.models.document import Document
from fastapi_template.models.membership import Membership
from fastapi_template.models.organization import Organization
from fastapi_template.services.privileged_audit import customer_activity_predicate

async def anonymize_user_activity(
    session: AsyncSession,
    org_id: UUID,
    user_id: UUID,
) -> None:
    """Remove PII only from ordinary events attributed to this tenant's user."""
    # Membership gives a tenant read access to shared user history. It does not
    # make that global history tenant-owned, so anonymize only organization,
    # membership, and document resources in this tenant's scope.
    resource_pairs = union_all(
        select(literal("document").label("resource_type"), col(Document.id).label("resource_id")).where(
            col(Document.organization_id) == org_id
        ),
        select(literal("membership").label("resource_type"), col(Membership.id).label("resource_id")).where(
            col(Membership.organization_id) == org_id
        ),
        select(literal("organization").label("resource_type"), col(Organization.id).label("resource_id")).where(
            col(Organization.id) == org_id
        ),
    ).subquery()
    owned_resources = select(resource_pairs.c.resource_type, resource_pairs.c.resource_id)
    stmt = select(ActivityLog).where(
        customer_activity_predicate(owned_resources),
        col(ActivityLog.details)["actor_user_id"].as_string() == str(user_id),
    )
    result = await session.execute(stmt)
    logs = result.scalars().all()

    for log in logs:
        log.details = {
            key: value for key, value in log.details.items() if key not in {"email", "name", "actor_user_id"}
        }
        session.add(log)

    await session.flush()
```

### Retention Policy

```python
# Archive logs older than 1 year
async def archive_old_activity_logs(session: AsyncSession) -> None:
    """Archive activity logs older than retention period."""
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
    from fastapi_template.services.privileged_audit import ordinary_activity_maintenance_predicate
<!-- COPIER:PROFILE-INTEGRATION-END -->

    retention_days = 365
    cutoff = datetime.now(UTC) - timedelta(days=retention_days)

    stmt = delete(ActivityLog).where(
        col(ActivityLog.created_at) < cutoff,
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
        ordinary_activity_maintenance_predicate(),
<!-- COPIER:PROFILE-INTEGRATION-END -->
    )
    await session.execute(stmt)
    await session.commit()
```

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
## Privileged mutation history

In integration profiles, ordinary age-based maintenance must include the
reserved-resource exclusion on every live and archive scan, copy, retry, and
delete. `ordinary_activity_maintenance_predicate()` supplies that condition:

```python
from fastapi_template.services.privileged_audit import ordinary_activity_maintenance_predicate

stmt = delete(ActivityLog).where(
    col(ActivityLog.created_at) < cutoff,
    ordinary_activity_maintenance_predicate(),
)
```

Protected writes use `record_privileged_mutation()` inside the caller's active
transaction. Await its flush before leaving that transaction. The insert ignores
`activity_logging_enabled`; an insert error must roll back the business change.
The writer maps the internal target UUID to `ActivityLog.resource_id` and stores
only its closed actor, operation, related IDs, request ID, reason, and changed
role or enabled values. It never stores request headers, free text, search terms,
credentials, or payloads.

The mutation contract is closed:

- `operator_bootstrap`: a named executor creates an `operator` target with
  `CREATE`; `role_after` is `platform_admin` or `platform_superadmin`, with no
  previous role or related IDs.
- `operator_recovery`: a named executor updates an `operator` target with
  distinct fixed platform `role_before` and `role_after` values.
- `operator_role_change`: an operator updates an `operator` target with
  distinct fixed platform `role_before` and `role_after` values.
- `user_suspension` and `user_restoration`: an operator or named executor
  updates a `user` target; `user_id` must equal the target and the only delta is
  `enabled_before`/`enabled_after` (`true`/`false` for suspension, reversed for
  restoration).
- `organization_suspension` and `organization_restoration`: an operator or
  named executor updates an `organization` target; `organization_id` must equal
  the target and the only delta is the corresponding enabled transition.
- `membership_ownership_repair`: an operator updates a `membership` target;
  matching `membership_id`, `user_id`, and `organization_id` are required, and
  distinct before/after values must be existing membership roles (`owner`,
  `admin`, or `member`).

Bootstrap maps to `CREATE`; every other operation maps to `UPDATE`. Each event
also requires one actor identity, a non-nil request ID, and its matching closed
reason code. Unrelated IDs and deltas are rejected.

Private history reads select only `resource_type == "privileged_mutation"`,
order by timestamp and ID, and cap each page (for example, at 100 rows). Customer
queries use tenant-scoped resource IDs plus the positive ordinary resource-type
allowlist before counting, pagination, export, or `ActivityLogRead` conversion.
Apply the same predicates to live and archived relations.

The separate security emitter writes fixed messages and a bounded set of
application extras. Every event has `security_event_kind`, `security_source`,
and `outcome`; the kind appears in both the fixed message and
`security_event_kind`. `security_event_kind`, `security_source`, and `outcome`
are the enum values from `kind`, `source`, and `outcome`. Optional
`operation`, `target_kind`, and `reason_code` are the same-named enum arguments
and appear only when the event contract provides them:

- `privileged_inspected`: `operation` is `operator_lookup` or `history_read`;
  `target_kind` is `operator` only when a lookup identified that target. No
  reason is recorded. Outcome is `found` or `not_found`.
- `privileged_searched`: `operation` is `operator_search`; target and reason
  are omitted. Outcome is `found` or `not_found`.
- `privileged_refused`: include operation and target kind only when known.
  `authorization_denied` maps to `denied`; `target_not_found` maps to
  `not_found`. When both operation and target are known, they must match the
  mutation map below.
- `privileged_authentication_failed`: omit operation, target, and reason
  because identification has not succeeded. Outcome is `failed`.
- `privileged_emergency_action`: include the closed mutation operation,
  identified target kind, `emergency_action` reason, and `succeeded` or
  `failed` outcome. The operation and target must match the mutation map.

For both refusal and emergency records, `operator_bootstrap`,
`operator_recovery`, and `operator_role_change` map to `operator`; the two
`user_*` operations map to `user`; the two `organization_*` operations map to
`organization`; and `membership_ownership_repair` maps to `membership`.

Callers pass closed enum values. The emitter revalidates model instances before
reading enum values, so copied or constructed inputs cannot bypass the contract.
Inspections and searches are INFO; refusals, authentication failures, and
emergency actions are WARNING. The event is independent of the ordinary
activity setting and database transaction. A successful emergency mutation also
stages its history row in the caller transaction, then emits success only after
commit. Emit failure after rollback.

Deployment owners budget storage for both history rows and security log volume,
monitor growth and ingestion lag, and provision capacity before ordinary
retention can remove these protected records. They own forwarding stdout and
job stderr into restricted durable storage, monitoring collection, and setting
longer retention for these events. This release adds no scheduled expiry,
immutable archive, or compliance certification.
Stop writers and preserve existing privileged rows when disabling the feature or
rolling back application code; do not delete protected rows with ordinary age
retention.

See [deployment grants and verification](DEPLOYMENT.md#privileged-audit-writer).

<!-- COPIER:PROFILE-INTEGRATION-END -->

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
## Monitoring & Alerts

### Suspicious Activity Detection

```python
from sqlalchemy import literal, tuple_
from fastapi_template.models.document import Document

# Alert on multiple failed auth attempts
async def check_suspicious_activity(
    organization_id: UUID,
    session: AsyncSession,
) -> None:
    """Detect suspicious patterns in activity logs."""
    # Find failed auth attempts in last hour
    since = datetime.now(UTC) - timedelta(hours=1)
    authorized_resources = select(literal("document"), col(Document.id)).where(
        col(Document.organization_id) == organization_id
    )

    stmt = select(func.count()).select_from(ActivityLog).where(
        col(ActivityLog.resource_type) == "document",
        tuple_(col(ActivityLog.resource_type), col(ActivityLog.resource_id)).in_(authorized_resources),
        col(ActivityLog.action) == ActivityAction.READ,
        col(ActivityLog.created_at) >= since,
        ActivityLog.details["error"].astext == "Unauthorized",
    )

    result = await session.execute(stmt)
    count = result.scalar()

    if count > 10:
        # Alert: possible brute force attack
        await send_security_alert(
            f"Suspicious activity in org {organization_id}: {count} failed auth attempts"
        )
```

<!-- COPIER:PROFILE-INTEGRATION-END -->
## See Also

- [Testing External Services](testing_external_services.md) - Testing activity logging with mocks
