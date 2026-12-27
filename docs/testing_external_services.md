# Testing External Services
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->

Guide for testing code that integrates with external services (auth providers, cloud storage, payment processors, etc.) without requiring live credentials or active infrastructure.
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->

Guide for testing code that integrates with external services (cloud storage, payment processors, etc.) without requiring live credentials or active infrastructure.
<!-- COPIER:PROFILE-STANDALONE-END -->

## Table of Contents

1. [Philosophy](#philosophy)
2. [Mock Fixtures](#mock-fixtures)
3. [Integration Patterns](#integration-patterns)
4. [Error Scenarios](#error-scenarios)
5. [Best Practices](#best-practices)
6. [Examples](#examples)

## Philosophy

### Goals

- **Isolation**: Tests don't require live external services
- **Reproducibility**: Tests produce consistent results regardless of external state
- **Speed**: No network latency; tests run in milliseconds
- **Safety**: Can run in CI/CD without credentials
- **Completeness**: Test both success and failure paths

### When to Mock vs. Integration Test

**Always use mocks:**
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
- Authentication provider calls
<!-- COPIER:PROFILE-INTEGRATION-END -->
- Storage provider operations (upload/download)
- Payment processing
- SMS/email sending

**Can use real services (with caution):**
- Development environment only
- Behind feature flags
- On explicit CI/CD pipeline (separate from unit tests)

## Mock Fixtures

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### Auth Provider Mocks

Each auth provider mock patches the external service and tracks calls:

#### Ory
```python
@pytest.mark.asyncio
async def test_ory_authentication(mock_ory_provider, client):
    """Test with mocked Ory provider."""
    token = mock_ory_provider["test_token"]
    headers = {"Authorization": f"Bearer {token}"}

    response = await client.get("/users", headers=headers)
    assert response.status_code == 200
```

#### Auth0
```python
@pytest.mark.asyncio
async def test_auth0_token_validation(mock_auth0_provider, client):
    """Test Auth0 token validation without Auth0 API."""
    token = mock_auth0_provider["test_token"]
    headers = {"Authorization": f"Bearer {token}"}

    response = await client.get("/profile", headers=headers)
    assert response.status_code == 200
```

#### Keycloak
```python
@pytest.mark.asyncio
async def test_keycloak_login(mock_keycloak_provider, client):
    """Test Keycloak integration without Keycloak server."""
    realm = mock_keycloak_provider["test_realm"]
    token = mock_keycloak_provider["test_token"]

    response = await client.post(
        f"/auth/realms/{realm}/protocol/openid-connect/token",
        json={"username": "test", "password": "test"}
    )
    # Would typically return token in response
```

#### Cognito
```python
@pytest.mark.asyncio
async def test_cognito_user_pool(mock_cognito_provider, client):
    """Test AWS Cognito without AWS credentials."""
    user_pool_id = mock_cognito_provider["test_user_pool_id"]
    token = mock_cognito_provider["test_token"]

    headers = {"Authorization": f"Bearer {token}"}
    response = await client.get("/user-profile", headers=headers)
    assert response.status_code == 200
```

<!-- COPIER:PROFILE-INTEGRATION-END -->
### Storage Provider Mocks

Storage mocks track uploads/downloads and allow simulating errors.

The documents API receives its storage service through the `get_storage_service`
dependency, and the route holds that function from the moment it is imported.
Patching `fastapi_template.core.storage.get_storage_service` therefore never
reaches the route. Install the double with `app.dependency_overrides` instead.

No shipped conftest provides this fixture. Define it once in
`fastapi_template/tests/conftest.py`, or in the test module that uses it. The
upload examples in this guide request it by name:

```python
from unittest.mock import AsyncMock

import pytest

from fastapi_template.core.storage import get_storage_service

@pytest.fixture
def recording_storage(app):
    """Route the documents API to a storage double that records every call."""
    storage = AsyncMock()
    storage.upload.return_value = "s3://test-bucket/document"
    original_override = app.dependency_overrides.get(get_storage_service)
    app.dependency_overrides[get_storage_service] = lambda: storage
    yield storage
    if original_override:
        app.dependency_overrides[get_storage_service] = original_override
    else:
        app.dependency_overrides.pop(get_storage_service, None)
```

The route never selects a provider SDK once the override is installed, so the
same double stands in for S3, Azure and GCS.

#### S3 Storage
```python
@pytest.mark.asyncio
async def test_document_upload_s3(recording_storage, client):
    """Test document upload to S3."""
    response = await client.post(
        "/documents",
        files={"file": ("test.pdf", b"PDF content", "application/pdf")}
    )
    assert response.status_code == 201

    # Verify the double received the upload
    recording_storage.upload.assert_awaited_once()
    assert recording_storage.upload.await_args.kwargs["content_type"] == "application/pdf"

@pytest.mark.asyncio
async def test_document_upload_s3_failure(client, app):
    """Test S3 upload failure handling."""
    # Make the storage dependency raise the error the endpoint handles.
    from unittest.mock import AsyncMock
    from fastapi_template.core.storage import StorageError, get_storage_service

    mock_storage = AsyncMock()
    mock_storage.upload.side_effect = StorageError("Access Denied")
    original_override = app.dependency_overrides.get(get_storage_service)
    app.dependency_overrides[get_storage_service] = lambda: mock_storage

    try:
        response = await client.post(
            "/documents",
            files={"file": ("test.pdf", b"PDF content", "application/pdf")}
        )
    finally:
        if original_override:
            app.dependency_overrides[get_storage_service] = original_override
        else:
            app.dependency_overrides.pop(get_storage_service, None)
    # Endpoint should handle S3 errors gracefully
    assert response.status_code == 503
```

#### Azure Storage
```python
@pytest.mark.asyncio
async def test_blob_upload_azure(recording_storage, client):
    """Test file upload to Azure Blob Storage."""
    response = await client.post(
        "/documents",
        files={"file": ("test.txt", b"content")}
    )
    assert response.status_code == 201
    recording_storage.upload.assert_awaited_once()

@pytest.mark.asyncio
async def test_blob_download_azure(client, app):
    """Test file download from Azure."""
    from unittest.mock import AsyncMock, patch
    from fastapi_template.core.storage import StorageProvider, get_storage_service

    # Test settings use local storage, which streams the file with a 200.
    # Configure a cloud provider to exercise the redirect.
    download_url = "https://account.blob.core.windows.net/container/test.txt?sig=test"
    mock_storage = AsyncMock()
    mock_storage.upload.return_value = download_url
    mock_storage.get_download_url.return_value = download_url
    original_override = app.dependency_overrides.get(get_storage_service)
    app.dependency_overrides[get_storage_service] = lambda: mock_storage

    try:
        with patch("fastapi_template.api.documents.settings.storage_provider", StorageProvider.AZURE):
            upload_response = await client.post("/documents", files={"file": ("test.txt", b"content")})
            assert upload_response.status_code == 201
            doc_id = upload_response.json()["id"]

            # Cloud storage downloads redirect to a provider URL; app does not stream them.
            response = await client.get(f"/documents/{doc_id}", follow_redirects=False)
    finally:
        if original_override:
            app.dependency_overrides[get_storage_service] = original_override
        else:
            app.dependency_overrides.pop(get_storage_service, None)

    assert response.status_code == 302
    assert response.headers["location"] == download_url
```

#### GCS Storage
```python
@pytest.mark.asyncio
async def test_gcs_upload(recording_storage, client):
    """Test upload to Google Cloud Storage."""
    response = await client.post(
        "/documents",
        files={"file": ("doc.pdf", b"content", "application/pdf")}
    )
    assert response.status_code == 201
    assert recording_storage.upload.await_args.kwargs["file_data"] == b"content"
```

## Integration Patterns

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### Composition: Multiple Mocks

The auth provider fixtures live in
`fastapi_template/tests/mocks/auth_providers.py` and no conftest registers them.
Import the ones a test module uses, as
`fastapi_template/tests/unit/test_auth_unit.py` does. `recording_storage` is the
fixture defined under [Storage Provider Mocks](#storage-provider-mocks).

```python
from fastapi_template.tests.mocks.auth_providers import mock_auth0_provider

@pytest.mark.asyncio
async def test_upload_with_auth_and_storage(
    mock_auth0_provider,
    recording_storage,
    client
):
    """Test endpoint using multiple mocked services."""
    # Use auth mock
    token = mock_auth0_provider["test_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # Upload a document, which reaches the storage double
    response = await client.post(
        "/documents",
        headers=headers,
        files={"file": ("avatar.jpg", b"JPEG data", "image/jpeg")}
    )

    assert response.status_code == 201
    # Verify the storage double was used
    recording_storage.upload.assert_awaited_once()
```

### Dependency Injection

```python
# In the test file, or in fastapi_template/tests/conftest.py
from fastapi_template.tests.mocks.auth_providers import mock_ory_provider

@pytest.fixture
def mock_services(mock_ory_provider, recording_storage):
    """Composite fixture providing all mocked services."""
    return {
        "auth": mock_ory_provider,
        "storage": recording_storage,
    }

# In test file
@pytest.mark.asyncio
async def test_with_composite_mock(mock_services, client):
    """Use composite mock for cleaner tests."""
    token = mock_services["auth"]["test_token"]
    headers = {"Authorization": f"Bearer {token}"}

    response = await client.post(
        "/documents",
        headers=headers,
        files={"file": ("doc.pdf", b"content")}
    )
    assert response.status_code == 201
    mock_services["storage"].upload.assert_awaited_once()
```

<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
### Uploads in Shared Mode

Requests need no token, so a test asks only for the `recording_storage` fixture
defined under [Storage Provider Mocks](#storage-provider-mocks):

```python
@pytest.mark.asyncio
async def test_document_upload(recording_storage, client):
    response = await client.post(
        "/documents",
        files={"file": ("doc.pdf", b"content")}
    )
    assert response.status_code == 201
    recording_storage.upload.assert_awaited_once()
```

<!-- COPIER:PROFILE-STANDALONE-END -->
## Error Scenarios

### Simulating Service Failures

```python
@pytest.mark.asyncio
async def test_storage_unavailable(client, app):
    """Test graceful handling of storage service outage."""
    from unittest.mock import AsyncMock
    from fastapi_template.core.storage import StorageError, get_storage_service

    mock_storage = AsyncMock()
    mock_storage.upload.side_effect = StorageError("Service Unavailable")
    original_override = app.dependency_overrides.get(get_storage_service)
    app.dependency_overrides[get_storage_service] = lambda: mock_storage

    try:
        response = await client.post(
            "/documents",
            files={"file": ("test.pdf", b"content")}
        )
    finally:
        if original_override:
            app.dependency_overrides[get_storage_service] = original_override
        else:
            app.dependency_overrides.pop(get_storage_service, None)

    # Verify endpoint returns appropriate error
    assert response.status_code == 503
    assert 'storage' in response.json()['detail'].lower()

# COPIER:PROFILE-INTEGRATION-BEGIN
@pytest.mark.asyncio
async def test_auth_token_invalid(mock_ory_provider, client):
    """Test with invalid authentication token."""
    headers = {"Authorization": "Bearer invalid_token"}

    response = await client.get("/users", headers=headers)
    assert response.status_code == 401
    assert 'unauthorized' in response.json()['detail'].lower()

@pytest.mark.asyncio
async def test_auth_token_expired(mock_ory_provider, client):
    """Test with expired token."""
    # Mock would return expired token
    expired_token = "expired_" + mock_ory_provider["test_token"]
    headers = {"Authorization": f"Bearer {expired_token}"}

    response = await client.get("/users", headers=headers)
    assert response.status_code == 401
# COPIER:PROFILE-INTEGRATION-END
```

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### Permission Denied

```python
@pytest.mark.asyncio
async def test_cross_tenant_storage_access(client, org_a_with_user_a, org_b_with_user_b):
    """Test that users cannot access other organizations' files."""

    def acting_as(seed):
        organization, user = seed
        return {
            "X-User-ID": str(user.id),
            "X-Selected-Org": str(organization.id),
            # The test client builds its tenant context from these two.
            "X-Test-User-ID": str(user.id),
            "X-Test-Org-ID": str(organization.id),
        }

    # Use the UUID returned when User B uploads the document.
    upload_response = await client.post(
        "/documents",
        headers=acting_as(org_b_with_user_b),
        files={"file": ("private.pdf", b"content", "application/pdf")},
    )
    assert upload_response.status_code == 201
    document_id = upload_response.json()["id"]

    # Try to download User B's file as User A
    response = await client.get(f"/documents/{document_id}", headers=acting_as(org_a_with_user_a))

    # Another organization's document is reported as missing, not forbidden
    assert response.status_code == 404
    assert response.json()["detail"] == "Document not found"
```

<!-- COPIER:PROFILE-INTEGRATION-END -->
## Best Practices

### 1. Always Mock in Tests

```python
# GOOD: Test is isolated and fast
@pytest.mark.asyncio
async def test_upload(recording_storage, client):
    response = await client.post("/documents", files={...})
    assert response.status_code == 201

# BAD: Test requires live S3 access
@pytest.mark.asyncio
async def test_upload_real_s3(client):
    response = await client.post("/documents", files={...})  # Will fail without real S3
```

### 2. Test Error Paths

```python
@pytest.mark.asyncio
async def test_upload_and_error_scenarios(recording_storage, client, app):
    """Test both success and failure paths."""
    # Success path
    response = await client.post("/documents", files={...})
    assert response.status_code == 201
    recording_storage.upload.assert_awaited_once()

    # Failure path: make the storage dependency raise StorageError.
    from unittest.mock import AsyncMock
    from fastapi_template.core.storage import StorageError, get_storage_service

    mock_storage = AsyncMock()
    mock_storage.upload.side_effect = StorageError("Service Unavailable")
    original_override = app.dependency_overrides.get(get_storage_service)
    app.dependency_overrides[get_storage_service] = lambda: mock_storage
    try:
        response = await client.post("/documents", files={...})
    finally:
        if original_override:
            app.dependency_overrides[get_storage_service] = original_override
        else:
            app.dependency_overrides.pop(get_storage_service, None)
    assert response.status_code == 503
```

### 3. Verify Mock Interactions

```python
@pytest.mark.asyncio
async def test_document_delete_calls_storage(recording_storage, client):
    """Verify that delete endpoint calls storage service."""
    # Upload a document first
    upload_response = await client.post("/documents", files={"file": ("test.pdf", b"content")})
    doc_id = upload_response.json()["id"]

    # Delete it
    response = await client.delete(f"/documents/{doc_id}")
    assert response.status_code == 204

    # Verify storage service was called for that document
    recording_storage.delete.assert_awaited_once()
    assert str(recording_storage.delete.await_args.kwargs["document_id"]) == doc_id
```

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### 4. Use Fixtures for Reusability

```python
# Create a composite fixture for tests needing multiple mocks.
# mock_ory_provider is imported from fastapi_template.tests.mocks.auth_providers;
# recording_storage installs the storage dependency override.
@pytest.fixture
def authenticated_s3_client(mock_ory_provider, recording_storage, client):
    """Provide client with both auth and storage mocked."""
    def _client_with_auth(method, path, **kwargs):
        token = mock_ory_provider["test_token"]
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {token}"
        kwargs["headers"] = headers
        return getattr(client, method)(path, **kwargs)

    return _client_with_auth

# Use in tests
@pytest.mark.asyncio
async def test_authenticated_upload(authenticated_s3_client, recording_storage):
    response = await authenticated_s3_client("post", "/documents", files={...})
    assert response.status_code == 201
    recording_storage.upload.assert_awaited_once()
```

<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
### 4. Use Fixtures for Reusability

```python
@pytest.fixture
def failing_s3_storage(app):
    """Install a storage mock whose upload raises the endpoint's StorageError."""
    from unittest.mock import AsyncMock
    from fastapi_template.core.storage import StorageError, get_storage_service

    storage = AsyncMock()
    storage.upload.side_effect = StorageError("Access Denied")
    original_override = app.dependency_overrides.get(get_storage_service)
    app.dependency_overrides[get_storage_service] = lambda: storage
    yield storage
    if original_override:
        app.dependency_overrides[get_storage_service] = original_override
    else:
        app.dependency_overrides.pop(get_storage_service, None)

@pytest.mark.asyncio
async def test_upload_reports_storage_failure(failing_s3_storage, client):
    response = await client.post("/documents", files={"file": ("doc.pdf", b"content")})
    assert response.status_code == 503
    failing_s3_storage.upload.assert_awaited_once()
```

<!-- COPIER:PROFILE-STANDALONE-END -->
### 5. Document Mock Limitations

```python
def test_document_with_mock_limitation():
    """
    NOTE: This mock doesn't test:
    - Actual S3 rate limiting
    - Network timeouts
    - Multipart uploads for large files
    - Bucket region failover

    For those scenarios, use integration tests with real S3.
    """
    pass
```

## Examples

### Complete Test File

```python
# tests/test_documents_with_mocks.py

from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient

from fastapi_template.core.storage import get_storage_service

# No conftest registers this fixture, so the file defines it. Move it to
# fastapi_template/tests/conftest.py to share it between test files.
@pytest.fixture
def recording_storage(app):
    """Route the documents API to a storage double that records every call."""
    storage = AsyncMock()
    storage.upload.return_value = "s3://test-bucket/document"
    original_override = app.dependency_overrides.get(get_storage_service)
    app.dependency_overrides[get_storage_service] = lambda: storage
    yield storage
    if original_override:
        app.dependency_overrides[get_storage_service] = original_override
    else:
        app.dependency_overrides.pop(get_storage_service, None)

@pytest.mark.asyncio
async def test_upload_document(recording_storage, client):
    """Test successful document upload."""
    response = await client.post(
        "/documents",
        files={"file": ("document.pdf", b"%PDF-1.4...", "application/pdf")}
    )

    assert response.status_code == 201
    recording_storage.upload.assert_awaited_once()
    data = response.json()
    assert data['filename'] == 'document.pdf'

@pytest.mark.asyncio
async def test_download_document(client, app):
    """Test document download from a cloud provider."""
    from unittest.mock import AsyncMock, patch
    from fastapi_template.core.storage import StorageProvider, get_storage_service

    download_url = "https://bucket.s3.amazonaws.com/test.pdf?signature=test"
    mock_storage = AsyncMock()
    mock_storage.upload.return_value = download_url
    mock_storage.get_download_url.return_value = download_url
    original_override = app.dependency_overrides.get(get_storage_service)
    app.dependency_overrides[get_storage_service] = lambda: mock_storage

    try:
        with patch("fastapi_template.api.documents.settings.storage_provider", StorageProvider.AWS_S3):
            # Upload first
            upload_response = await client.post(
                "/documents",
                files={"file": ("test.pdf", b"content")}
            )
            assert upload_response.status_code == 201
            doc_id = upload_response.json()['id']

            # Download
            response = await client.get(f"/documents/{doc_id}", follow_redirects=False)
    finally:
        if original_override:
            app.dependency_overrides[get_storage_service] = original_override
        else:
            app.dependency_overrides.pop(get_storage_service, None)

    assert response.status_code == 302
    assert response.headers["location"] == download_url

@pytest.mark.asyncio
async def test_storage_failure_handling(client, app):
    """Test graceful handling of storage errors."""
    from unittest.mock import AsyncMock
    from fastapi_template.core.storage import StorageError, get_storage_service

    mock_storage = AsyncMock()
    mock_storage.upload.side_effect = StorageError("Service Unavailable")
    original_override = app.dependency_overrides.get(get_storage_service)
    app.dependency_overrides[get_storage_service] = lambda: mock_storage

    try:
        response = await client.post(
            "/documents",
            files={"file": ("test.pdf", b"content")}
        )
    finally:
        if original_override:
            app.dependency_overrides[get_storage_service] = original_override
        else:
            app.dependency_overrides.pop(get_storage_service, None)

    assert response.status_code == 503
    assert 'service' in response.json()['detail'].lower()

@pytest.mark.asyncio
async def test_delete_nonexistent_document(client):
    """Test deleting document that doesn't exist."""
    response = await client.delete("/documents/00000000-0000-0000-0000-000000000000")
    assert response.status_code == 404

@pytest.mark.asyncio
async def test_concurrent_uploads(recording_storage, client):
    """Test multiple concurrent uploads."""
    import asyncio

    async def upload():
        return await client.post(
        "/documents",
            files={"file": ("test.pdf", b"content")}
        )

    results = await asyncio.gather(upload(), upload(), upload())

    assert all(r.status_code == 201 for r in results)
    assert recording_storage.upload.await_count == 3
```

## See Also

- [Activity Logging](activity_logging.md) - Testing activity logs from external operations
- [Test Helpers](../fastapi_template/tests/helpers/validation.py) - Reusable assertions for API responses
- [Settings Fixtures](../fastapi_template/tests/fixtures/settings.py) - Testing with different configurations
