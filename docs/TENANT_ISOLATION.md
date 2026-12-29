# Tenant Isolation Implementation Guide

This document describes the tenant isolation patterns implemented in the fastapi-template project for multi-tenant SaaS applications.

## Overview

Tenant isolation ensures that users can only access data belonging to their organization. This is achieved through:

1. **Middleware-level enforcement** - TenantIsolationMiddleware validates tenant context on every request
2. **Dependency injection** - TenantDep makes tenant context available to endpoints
3. **Service-layer filtering** - Query helpers automatically scope queries to organization_id
4. **Database-level constraints** - Foreign keys and indexes enforce data boundaries

<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
This project has one shared workspace and no sign-in. With
`PUBLIC_SINGLE_TENANT=true` and `ENFORCE_TENANT_ISOLATION=false`, every
request that is not exempt runs as one reserved `MEMBER` of that workspace.

<!-- COPIER:PROFILE-STANDALONE-END -->
## Architecture

### Defense in Depth

The implementation provides multiple layers of protection:

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
```
Request → AuthMiddleware → TenantIsolationMiddleware → Endpoint (TenantDep) → Service Layer → Database
   ↓              ↓                    ↓                      ↓                    ↓             ↓
Extract JWT   Validate user   Extract org_id from:     Require tenant    Filter queries   FK constraints
              from token      - JWT claims             context present   by org_id        prevent orphans
                             - Path params
                             - Query params
                             (all supplied
                              must agree)

                             Verify user ∈ org
```

<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
```
Request → TenantIsolationMiddleware → Endpoint (TenantDep) → Service Layer → Database
                    ↓                        ↓                    ↓             ↓
              Attach the shared        Require tenant       Filter queries   FK constraints
              actor and workspace      context present      by org_id        prevent orphans
```

<!-- COPIER:PROFILE-STANDALONE-END -->
## Components

### 1. TenantContext Model (`fastapi_template/core/tenants.py`)

```python
class TenantContext(BaseModel):
    organization_id: UUID  # Current tenant identifier
    user_id: UUID          # Current user (for audit)
```

**Properties:**
- `is_isolated` - Returns True if tenant has valid organization_id and user_id

### 2. TenantIsolationMiddleware

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
**Responsibilities:**
- Extract organization_id from request (JWT claims, path params, query params)
- Validate user has membership in the organization
- Store tenant context in `request.state.tenant`
- Return 403 if user doesn't belong to organization

**Organization selectors:**
- JWT claims (`organization_id` or `org_id` field)
- Path parameters (e.g., `/orgs/{org_id}/resources`)
- Query parameters (`org_id=xxx`)

Every supplied selector is validated, and no source takes priority over another.
All of them must name the same organization, otherwise the request gets 403
`Conflicting organization selectors`. A repeated `org_id` query parameter gets
400. So does a value that is not a UUID, including an empty `?org_id=`, even on
the routes that accept no selection.

A selection that names a disabled organization gets 403, except on the recovery
routes: `GET /organizations`, `GET /organizations/{organization_id}`, the
organization disable and enable routes, and `POST /users/me/disable`. The first
four admit only an owner, and a route that names an organization admits a
disabled selection only when it is that same organization. A token whose claim
names a disabled organization is therefore refused everywhere else.

<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
**Responsibilities:**
- Verify the reserved shared actor and workspace on every request that is not exempt
- Store tenant context in `request.state.tenant`
- Return 503 if the shared identity is not initialized, or 403 if it is no longer valid

<!-- COPIER:PROFILE-STANDALONE-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
**Route exemptions:** The canonical, layer-specific rules live in
`fastapi_template/core/exemptions.py`. Both middleware layers call
`is_exempt_path(request.url.path, layer=...)`; rules match the complete,
case-sensitive path and allow at most one trailing slash for a single route.
The metrics mount uses a slash-delimited subtree rule. Add a new exemption as
one narrow compiled pattern in that registry, assign it to `auth`, `tenant`,
or both layers, and cover the decision in each affected middleware test.

`/redoc` is exempt from tenant isolation only. When authentication is enabled,
AuthMiddleware still requires a valid token for ReDoc. The metrics endpoint
bypasses application middleware, so restrict its scrape path at the network
edge.

<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
**Route exemptions:** The canonical rules live in
`fastapi_template/core/exemptions.py`. The middleware calls
`is_exempt_path(request.url.path, layer="tenant")`; rules match the complete,
case-sensitive path and allow at most one trailing slash for a single route.
The metrics mount uses a slash-delimited subtree rule. Add a new exemption as
one narrow compiled pattern in that registry and cover the decision in the
middleware tests.

`/redoc` is exempt from tenant isolation. The metrics endpoint bypasses
application middleware, so restrict its scrape path at the network edge.

<!-- COPIER:PROFILE-STANDALONE-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### Optional Oathkeeper identity for personalization

Use `OptionalUserFromHeaders` for a public endpoint that personalizes its
response when verified Oathkeeper headers are present:

```python
from fastapi_template.core.auth import OptionalUserFromHeaders

@router.get("/public-summary")
async def public_summary(current_user: OptionalUserFromHeaders) -> dict[str, str]:
    if current_user is None:
        return {"greeting": "Hello, visitor"}
    return {"greeting": f"Hello, {current_user.email}"}
```

The dependency returns `None` only when `X-User-ID`, `X-Email`, and
`X-Selected-Org` are all absent. Any supplied value goes through the existing
header parser and resolver: incomplete or malformed credentials and failed
membership checks remain errors. Optional identity supplies no tenant context;
continue to require `TenantDep` for tenant data.

Both header dependencies return 401 for supplied identity headers unless
`TRUST_GATEWAY_IDENTITY_HEADERS=true` (default `false`). Set it only when the
backend is reachable through a trusted gateway alone, and that gateway removes
client-supplied identity headers and injects only values verified by
Oathkeeper. The setting cannot verify network topology.

Both header identity and verified bearer credentials resolve to the application
user before authorization. Kratos uses `app_user.kratos_identity_id`; direct
providers use an exact `(issuer, subject)` mapping. `CurrentUser.id` and
membership checks always use application `User.id`. Keep external `subject`
and `issuer` as separate fields. Missing mappings return 401; missing
membership returns 403. Never infer an identity link from an email match or
from a subject that happens to equal a UUID.

### Tenant routes behind the gateway

With `TRUST_GATEWAY_IDENTITY_HEADERS=true`, every tenant route authorizes the
caller itself, whether or not `AuthMiddleware` and `TenantIsolationMiddleware`
are registered:

- A tenant route requires `X-Selected-Org` (400 without it) and membership of
  that organization (403 otherwise). When middleware already set a tenant, the
  header must name the same organization.
- A route that names an organization answers 404 unless it is the selected one,
  so a role held in one organization never applies to another.
- `GET /organizations` may run before a selection. It returns the caller's
  organizations with empty `users` lists, and expands members only for the
  selected organization.
- `GET /memberships` limits rows and totals to the selected organization.
- Only an owner of the selected organization may create an `OWNER` membership
  in it. This rule applies with or without gateway trust.

Refusals are logged with a reason code. The log never carries a token or cookie.

A browser sends the Kratos session cookie and a native client sends its opaque
session token as a bearer. Oathkeeper checks either one with Kratos, applies the
private service policy and forwards its own signed JWT. The application never
receives the session token.

<!-- COPIER:PROFILE-INTEGRATION-END -->
## Organization and account access controls

Organizations and application users have an `enabled` flag. Both flags default
to true. Organization create and update payloads cannot change the flag, and
the user flag is private. Disabling either identity keeps its row, memberships,
roles, documents, storage objects, and linked provider identities. Requests
from a disabled user return 401. A disabled organization denies ordinary
resource reads and writes to every member; it does not delete or rewrite data.

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
An enabled owner can disable the selected organization with
`POST /organizations/{organization_id}/disable`. The caller must have OWNER in
that exact selected organization. Repeating the current state is harmless.

Disable and enable return 204, or one of these errors:

- 401: the caller is not authenticated, or their account is disabled.
- 400: a trusted-gateway request has no `X-Selected-Org` selection, or the
  `org_id` query parameter is repeated or invalid.
- 403: the caller is not a member of the selected organization or is not an
  OWNER of it, the supplied selectors conflict, or a direct request selects no
  organization.
- 404: the caller is an authorized owner of the selected organization, but the
  path names a different one.

The owner can find a disabled organization in `GET /organizations`, then select
the listed ID and call `GET /organizations/{organization_id}` to read its
metadata and `enabled` state. Disabled organization responses always have an
empty `users` list. A disabled organization selection makes the full discovery
response metadata-only, including enabled organizations the caller also
belongs to. Without a validated selection, organization discovery is
metadata-only in every authentication mode. Member expansion runs only after
validation of an enabled selection.

Disabled organizations appear only to enabled users who retain an OWNER
membership. They do not appear to ADMIN or MEMBER users. This discovery
exception does not grant resource access: membership lists, member expansions,
documents, and ordinary organization operations continue to require enabled
organizations. An owner can restore access with
`POST /organizations/{organization_id}/enable` using the ID returned by
discovery and selecting that same organization. Existing roles and memberships
remain in place.

An enabled user can disable their own application account with
`POST /users/me/disable`; no organization selection is required. The request
returns 409 if that user is the only enabled owner of any enabled organization.
The user must assign another enabled owner or disable that organization first.
Retained OWNER rows on disabled organizations do not count as enabled owners.
The existing destructive-change rule still protects the last OWNER row even
when its organization is disabled. If the last owner disables their own
account after disabling the organization, only a future platform administrator
can restore it.

HTTP access is checked for every request. Socket connections check the enabled
user and selected organization at admission, then use fresh database sessions
for renewal every 20 seconds. A socket is evicted when access is revoked or a
successful check is more than 45 seconds stale; eviction is bounded to 60
seconds. Direct connections without an organization room still watch the user
flag. Ory gateway sockets retain their additional service-policy, revision, and
identity checks.
<!-- COPIER:PROFILE-INTEGRATION-END -->

<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
The shared standalone profile has no sign-in or self-disable route, and its
organization disable and enable routes refuse the shared actor. Its reserved actor and organization must stay enabled; startup and request
revalidation fail closed if either record is disabled.
<!-- COPIER:PROFILE-STANDALONE-END -->

### Deployment and recovery

Apply the migration adding both flags before rollout. Drain old readers before
permitting disable operations, because older code does not enforce either
flag. Do not deploy an older reader after access has been disabled.

The generated downgrade drops both flags and restores access. Therefore
recovery is forward-only once disable has been used: do not downgrade the
access-flag revision. Restore service with a forward migration or code fix that
preserves the stored access state.

Direct-provider examples and Ory gateway examples apply only to the external
and Ory integration profiles. Minimal omits organization and user APIs.

### 3. TenantDep (Dependency)

```python
from fastapi_template.core.tenants import TenantDep

@router.get("/documents")
async def list_documents(tenant: TenantDep) -> list[DocumentRead]:
    # tenant.organization_id is guaranteed valid
    # User has been verified as member of this organization
    ...
```

Raises 401 if tenant context is not available.

### 4. Query Helpers

#### add_tenant_filter()

Automatically adds WHERE clause to filter by organization_id:

```python
from fastapi_template.core.tenants import add_tenant_filter

stmt = select(Document)
stmt = add_tenant_filter(stmt, tenant, Document.organization_id)
# Adds: WHERE document.organization_id = tenant.organization_id
```

#### validate_tenant_ownership()

Validates that a resource belongs to the current tenant (for create operations):

```python
from fastapi_template.core.tenants import validate_tenant_ownership

@router.post("/documents")
async def create_document(
    session: SessionDep,
    tenant: TenantDep,
    payload: DocumentCreate,
) -> DocumentRead:
    # Prevent user from creating documents in other orgs
    await validate_tenant_ownership(session, tenant, payload.organization_id)
    ...
```

## Updated Models

### Document Model

```python
class DocumentBase(SQLModel):
    filename: str
    content_type: str
    file_size: int
    organization_id: UUID  # NEW: Tenant isolation field

class Document(TimestampedTable, DocumentBase, table=True):
    storage_path: str
    storage_url: str

    __table_args__ = (
        sa.Index("ix_document_organization_id", "organization_id"),
    )
```

**Migration Required:**
```sql
ALTER TABLE document
ADD COLUMN organization_id UUID NOT NULL
REFERENCES organization(id) ON DELETE CASCADE;

CREATE INDEX ix_document_organization_id ON document(organization_id);
```

## Updated Services

### Organization Service

Functions now accept optional `user_id` parameter for tenant isolation:

```python
# Without user_id (admin use cases)
org = await get_organization(session, org_id)

# With user_id (tenant-isolated)
org = await get_organization(session, org_id, user_id=current_user.id)
# Returns None if user is not a member
```

**Functions updated:**
- `get_organization(session, organization_id, user_id=None)`
- `list_organizations(session, offset=0, limit=100, user_id=None)`

## Updated Endpoints

### Document Endpoints

All document endpoints now enforce tenant isolation:

```python
@router.post("")
async def upload_document(
    session: SessionDep,
    tenant: TenantDep,  # NEW: Requires tenant context
    file: UploadFile = File(...),
) -> DocumentRead:
    document = Document(
        filename=file.filename,
        content_type=file.content_type,
        file_size=file_size,
        file_data=file_data,
        organization_id=tenant.organization_id,  # NEW: Scoped to tenant
    )
    ...

@router.get("/{document_id}")
async def download_document(
    document_id: UUID,
    session: SessionDep,
    tenant: TenantDep,  # NEW: Requires tenant context
) -> StreamingResponse:
    stmt = select(Document).where(Document.id == document_id)
    stmt = add_tenant_filter(stmt, tenant, Document.organization_id)  # NEW
    ...
```

## Configuration

### Environment Variables

```bash
# COPIER:PROFILE-INTEGRATION-BEGIN
# Enable/disable tenant isolation (default: true)
ENFORCE_TENANT_ISOLATION=true

# JWT claims must include organization_id
# Your auth provider should populate this field in the token
# COPIER:PROFILE-INTEGRATION-END
# COPIER:PROFILE-STANDALONE-BEGIN
# One shared workspace without sign-in
PUBLIC_SINGLE_TENANT=true
ENFORCE_TENANT_ISOLATION=false
# COPIER:PROFILE-STANDALONE-END
```

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### Main Application Setup

Both middleware ship commented out. Uncomment the imports at the top of
`fastapi_template/main.py` and the calls inside `create_app()`:

```python
# Top of fastapi_template/main.py
from fastapi_template.core.auth import AuthMiddleware
from fastapi_template.core import tenants as tenant_isolation

# Inside create_app()
# Add in this order because Starlette executes middleware in reverse add order:
# TenantIsolationMiddleware executes second, after AuthMiddleware.
# 1. Add TenantIsolationMiddleware first
application.add_middleware(tenant_isolation.TenantIsolationMiddleware, configuration=configuration)

# 2. Add AuthMiddleware second; it executes first and populates user context
application.add_middleware(AuthMiddleware, configuration=configuration)

# LoggingMiddleware is already added below these calls and must stay last.
```

**CRITICAL:** Add TenantIsolationMiddleware BEFORE AuthMiddleware. It executes after AuthMiddleware because Starlette runs middleware in reverse add order.

<!-- COPIER:PROFILE-INTEGRATION-END -->
## Usage Patterns

### Example 1: List Endpoint with Tenant Filtering

```python
from fastapi_template.core.tenants import TenantDep, add_tenant_filter

@router.get("/documents")
async def list_documents(
    session: SessionDep,
    tenant: TenantDep,
) -> list[DocumentRead]:
    stmt = select(Document)
    stmt = add_tenant_filter(stmt, tenant, Document.organization_id)
    result = await session.execute(stmt)
    return list(result.scalars().all())
```

### Example 2: Create Endpoint with Tenant Scoping

```python
from fastapi_template.core.tenants import TenantDep

@router.post("/documents")
async def create_document(
    session: SessionDep,
    tenant: TenantDep,
    payload: DocumentCreate,
) -> DocumentRead:
    # Automatically scope to tenant's organization
    document = Document(
        **payload.model_dump(),
        organization_id=tenant.organization_id,
    )
    session.add(document)
    await session.commit()
    return DocumentRead.model_validate(document)
```

### Example 3: Update/Delete with Tenant Verification

```python
from fastapi_template.core.tenants import TenantDep, add_tenant_filter

@router.delete("/documents/{document_id}")
async def delete_document(
    document_id: UUID,
    session: SessionDep,
    tenant: TenantDep,
) -> None:
    # Query is automatically scoped to tenant
    stmt = select(Document).where(Document.id == document_id)
    stmt = add_tenant_filter(stmt, tenant, Document.organization_id)

    result = await session.execute(stmt)
    document = result.scalar_one_or_none()

    if not document:
        raise HTTPException(404, "Document not found")

    await session.delete(document)
    await session.commit()
```

## Security Guarantees

### What This Implementation Prevents

1. **Cross-tenant data access** - User A cannot access Organization B's data
2. **Organization spoofing** - User cannot specify different org_id in requests
3. **Membership bypass** - User must be verified member of organization
4. **Accidental data leaks** - Service layer queries automatically filtered

### What You Still Need to Implement

1. **Resource ownership** - Fine-grained permissions (user owns specific documents)
2. **Admin bypass** - Global admin endpoints that transcend tenant boundaries
3. **Audit logging** - Track who accessed what (use activity_logging module)

## Role-Based Access Control (RBAC)

In addition to tenant isolation, this template implements role-based permissions within organizations.

### Three-Tier Role Model

The template provides three hierarchical roles:

| Role | Permissions | Use Case |
|------|-------------|----------|
| **OWNER** | Full control: delete org, change roles, manage members/settings | Organization creator, primary stakeholder |
| **ADMIN** | Manage members and update settings (cannot delete org or change roles) | Team leads, department managers |
| **MEMBER** | Use organization resources (read-only on org settings) | Regular users, contributors |

**Role Hierarchy:** OWNER > ADMIN > MEMBER

An OWNER can perform all ADMIN operations, and an ADMIN can perform all MEMBER operations.

### Implementation

#### 1. MembershipRole Enum

```python
from fastapi_template.models.membership import MembershipRole

class MembershipRole(str, enum.Enum):
    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"
```

#### 2. Membership Model

Each membership now includes a `role` field:

```python
class Membership(TimestampedTable, MembershipBase, table=True):
    user_id: UUID
    organization_id: UUID
    role: MembershipRole = Field(default=MembershipRole.MEMBER)
```

**Default behavior:** New members default to MEMBER role. First member of an organization should be assigned OWNER.

#### 3. Permission Dependencies

```python
from fastapi_template.core.permissions import RequireAdmin, RequireOwner

# Require ADMIN role (or higher)
@router.patch("/organizations/{organization_id}")
async def update_org(
    organization_id: UUID,
    payload: OrganizationUpdate,
    session: SessionDep,
    role_check: RequireAdmin,  # Enforces ADMIN or OWNER
) -> OrganizationRead:
    ...

# Require OWNER role
@router.delete("/organizations/{organization_id}")
async def delete_org(
    organization_id: UUID,
    session: SessionDep,
    role_check: RequireOwner,  # Enforces OWNER only
) -> None:
    ...
```

### Protected Operations

#### Organization Management

| Endpoint | Required Role | Description |
|----------|---------------|-------------|
| `DELETE /organizations/{id}` | OWNER | Delete organization and all data |
| `PATCH /organizations/{id}` | ADMIN | Update organization settings |
| `GET /organizations/{id}` | MEMBER | View organization details |

#### Membership Management

| Endpoint | Required Role | Description |
|----------|---------------|-------------|
| `POST /memberships` | ADMIN | Add new members |
| `DELETE /memberships/{id}` | ADMIN | Remove members |
| `PATCH /memberships/{id}` | OWNER | Change member roles |
| `GET /memberships` | MEMBER | List organization members |

Privileged writes use the selected organization's role and must target that
same organization: organization PATCH and DELETE, membership POST, and
membership PATCH and DELETE. An ADMIN or OWNER selected in A cannot write to B
based on a role held in B; explicitly select B first. A mismatched path target
returns 404. A mismatched membership POST returns 403 without gateway identity
trust and 404 with gateway identity trust enabled. The existing
OWNER-grant rule still requires OWNER in the selected organization. Creating an
organization adds the creator as its OWNER but does not change the current
selection, so select the new ID before managing it. Organization detail reads
keep their visibility rule: outside gateway mode, a caller can still GET any
other organization where they are a member. Organization list and membership
list visibility also remain unchanged.

### Role Change Rules

1. **Only OWNER can change roles** - Prevents privilege escalation
2. **Users cannot change their own role** - Enforced at the application level
3. **Hierarchy enforced** - OWNER has all ADMIN permissions, ADMIN has all MEMBER permissions
4. **First member is OWNER** - Migration automatically sets earliest member to OWNER

### Role Transition Constraints

**Self-Role Changes**: Users cannot change their own role, regardless of their current role. This prevents:
- Accidental self-demotion
- Privilege escalation attempts
- Sole owners demoting themselves; this is also covered by last-owner protection below

**Last Owner Protection**: The API refuses a membership deletion or role change that would leave a surviving organization with no OWNER. It also refuses one that would leave an enabled organization with no enabled OWNER: an OWNER row held by a disabled user does not count there. An authorized request receives HTTP 409 with `Cannot remove the last owner of an organization. Assign another owner first.` Existing role and tenant authorization checks still run first, so unauthorized requests keep their existing HTTP 403 response.

Transfer ownership before removing or demoting an OWNER. The service locks affected organization rows in ascending ID order and checks the current owner set after taking those locks. Concurrent membership changes and user deletions therefore serialize, and a losing request cannot remove the remaining owner.

There is no platform-admin exception yet. Until platform-admin access exists, nobody can remove an organization's last OWNER through the API. Deleting the organization itself remains unchanged: an OWNER can delete the organization and its data.

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
`DELETE /users/{id}` checks every organization where the user has a membership, regardless of the selected organization. If the user is the sole OWNER anywhere, the whole user deletion returns the same HTTP 409 and leaves the user and memberships intact. After another OWNER is assigned in every affected organization, self-deletion succeeds and removes only that user's memberships. Deletion applies both rules, so a co-owner whose account is disabled does not release the last enabled OWNER of an enabled organization.
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
In standalone's shared workspace, the reserved actor remains a MEMBER. Its membership DELETE and PATCH requests return HTTP 403 under the existing role checks.
<!-- COPIER:PROFILE-STANDALONE-END -->

### Usage Example

```python
from fastapi_template.core.permissions import RequireAdmin, RequireOwner
from fastapi_template.core.tenants import TenantDep

@router.post("/memberships")
async def add_member(
    payload: MembershipCreate,
    session: SessionDep,
    tenant: TenantDep,
    role_check: RequireAdmin,  # User must be ADMIN or OWNER
) -> MembershipRead:
    # Tenant isolation ensures user is in this organization
    # Role check ensures user has ADMIN+ permissions
    membership = await create_membership(session, payload)
    return MembershipRead.model_validate(membership)
```

### Security Guarantees

**RBAC provides:**
1. **Destructive operations require OWNER** - Prevents accidental data loss
2. **Administrative actions require ADMIN** - Separates management from usage
3. **Explicit permission checks** - No implicit permissions
4. **Role hierarchy** - Higher roles inherit lower role permissions

**What's NOT included (out of scope):**
1. **Custom roles** - Only three fixed roles (OWNER, ADMIN, MEMBER)
2. **Resource-level permissions** - Roles are organization-wide, not per-resource
3. **Permission delegation** - Users cannot delegate their permissions
4. **Time-limited roles** - Roles are permanent until changed by OWNER

## Testing Tenant Isolation

### Unit Tests

```python
async def test_document_isolation(session: AsyncSession):
    # Create two orgs
    org1 = Organization(name="Org 1")
    org2 = Organization(name="Org 2")
    session.add_all([org1, org2])
    await session.commit()

    # Create document in org1
    doc = Document(
        filename="test.pdf",
        content_type="application/pdf",
        file_size=1024,
        organization_id=org1.id,
        storage_path="/path",
        storage_url="http://example.com",
    )
    session.add(doc)
    await session.commit()

    # Verify org2 tenant cannot access doc
    tenant_org2 = TenantContext(organization_id=org2.id, user_id=uuid4())
    stmt = select(Document).where(Document.id == doc.id)
    stmt = add_tenant_filter(stmt, tenant_org2, Document.organization_id)

    result = await session.execute(stmt)
    assert result.scalar_one_or_none() is None  # Should not be accessible
```

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### Integration Tests

```python
async def test_middleware_prevents_cross_tenant_access(client: AsyncClient):
    # Create user in org1
    user_org1_token = create_jwt(user_id=user1.id, organization_id=org1.id)

    # Try to access org2's document
    response = await client.get(
        f"/documents/{org2_document_id}",
        headers={"Authorization": f"Bearer {user_org1_token}"},
    )

    # Should return 404 (not 403, to avoid leaking existence)
    assert response.status_code == 404
```

<!-- COPIER:PROFILE-INTEGRATION-END -->
## Migration Guide

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### Identity mapping cutover

1. Apply both provider-identity migrations before deploying code that requires
   the new table. The second migration installs the `updated_at` trigger.
2. Verify Kratos registration links. Provision missing links from authoritative
   account records while preserving every existing application `User.id`.
3. Insert direct-provider `(issuer, subject, user_id)` pairs through a trusted
   administrative transaction. Reconcile duplicate subjects and conflicting
   assignments first. Do not infer links from email or UUID equality.
4. Verify each linked user's organization memberships, unmapped rejection,
   HTTP self-ownership, direct-token issuer checks, Socket.IO saved session
   fields, room admission, and reconnect behavior.
5. Roll back application code first and retain provider identity rows. The
   rollback build must preserve the deployed identity and membership checks.
   If it cannot, disable affected HTTP and socket access, disconnect sockets,
   and verify authorization before restoring traffic.
6. Before deploying, check direct-provider tokens. An `org_id` or
   `organization_id` claim must be absent or hold an application Organization
   UUID, and both must agree when both are present. Any other value now fails
   authentication: HTTP 401, or a refused Socket.IO connection. Auth0
   Organizations issues `org_id` values such as `org_...`, which are rejected;
   stop sending that claim or map it to the application Organization UUID in
   the provider.

Downgrading the provider identity table removes its rows and loses direct
provider mappings. Do not downgrade while any deployed version relies on those
links.

<!-- COPIER:PROFILE-INTEGRATION-END -->

### Existing Projects

1. **Add organization_id to all tenant-scoped tables**
   ```sql
   ALTER TABLE your_table
   ADD COLUMN organization_id UUID NOT NULL
   REFERENCES organization(id) ON DELETE CASCADE;

   CREATE INDEX ix_your_table_organization_id ON your_table(organization_id);
   ```

2. **Update models** to include organization_id field

3. **Add TenantDep to all endpoints** that access tenant-scoped data

4. **Update service layer** to use `add_tenant_filter()`
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->

5. **Enable middleware** in main.py
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->

5. **Keep shared mode on** with `PUBLIC_SINGLE_TENANT=true`
<!-- COPIER:PROFILE-STANDALONE-END -->

6. **Test thoroughly** with multiple tenants

### New Projects

Follow the patterns shown in:
- `fastapi_template/models/document.py` - Model with organization_id
- `fastapi_template/api/documents.py` - Endpoints using TenantDep
- `fastapi_template/services/organization_service.py` - Services with user_id filtering

## Troubleshooting

### "Tenant context required but not available"

**Cause:** Endpoint requires TenantDep but middleware hasn't set tenant context.

**Solutions:**
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
1. Ensure TenantIsolationMiddleware is enabled in main.py
2. Verify JWT token includes `organization_id` or `org_id` claim
3. Check user is member of the organization (query Membership table)
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
1. Check `PUBLIC_SINGLE_TENANT=true` and `ENFORCE_TENANT_ISOLATION=false`
2. Check the endpoint path is not listed in the tenant exemptions
<!-- COPIER:PROFILE-STANDALONE-END -->

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### "User does not have access to this organization"

**Cause:** User attempting to access organization they're not a member of.

**Solutions:**
1. Verify Membership record exists for user and organization
2. Check JWT token has correct organization_id claim
3. Ensure organization_id in request matches user's memberships

<!-- COPIER:PROFILE-INTEGRATION-END -->
### Query returns empty results despite data existing

**Cause:** Tenant filter is excluding data (working as intended).

**Solutions:**
1. Verify organization_id on records matches tenant.organization_id
2. Check if records were created with correct organization_id
3. For debugging, temporarily remove tenant filter to confirm data exists

## Performance Considerations

### Database Indexes

Ensure all tenant-scoped tables have indexes on organization_id:

```sql
CREATE INDEX ix_table_name_organization_id ON table_name(organization_id);
```

### Query Patterns

**Good (uses index):**
```python
# Filter by organization_id first
stmt = select(Document).where(Document.organization_id == tenant.organization_id)
stmt = stmt.where(Document.filename.like("%test%"))
```

**Bad (slow):**
```python
# Filter by other fields first, then organization_id
stmt = select(Document).where(Document.filename.like("%test%"))
stmt = stmt.where(Document.organization_id == tenant.organization_id)
```

### Caching

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
Membership results are cached for one request or Socket.IO connection only, so
a revoked membership is refused on the next request or reconnect. `user_id` is
the application `User.id`:
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
Membership results are cached for one request only, so a revoked membership is
refused on the next request. `user_id` is the application `User.id`:
<!-- COPIER:PROFILE-STANDALONE-END -->

```python
resolver = IdentityResolver()
role = await resolver.membership_role(session, user_id, org_id)
```

## References

- [OWASP: Insecure Direct Object References (IDOR)](https://owasp.org/www-project-web-security-testing-guide/latest/4-Web_Application_Security_Testing/05-Authorization_Testing/04-Testing_for_Insecure_Direct_Object_References)
- [Multi-Tenancy Architecture Patterns](https://docs.microsoft.com/en-us/azure/architecture/guide/multitenant/overview)
- [FastAPI Security Best Practices](https://fastapi.tiangolo.com/tutorial/security/)

## License

This is free and unencumbered software released into the public domain.

For more information, please refer to <http://unlicense.org/>
