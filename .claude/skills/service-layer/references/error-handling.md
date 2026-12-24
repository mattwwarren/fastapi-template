# Error Handling Across Layers

Services return domain results or raise domain errors. Keep FastAPI out of domain services. HTTP-facing code translates expected domain outcomes at the HTTP boundary; unexpected exceptions propagate so `get_session` can roll back and re-raise.

<!-- COPIER:PROFILE-DEMO-BEGIN -->
`fastapi_template/services/organization_service.py:get_organization` returns `None` when lookup finds no row. `fastapi_template/api/organizations.py:get_org` turns that absence into HTTP 404. Keep the lookup reusable and the status decision at the HTTP boundary.
<!-- COPIER:PROFILE-DEMO-END -->

<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
`fastapi_template/services/single_tenant.py:verify_single_tenant_identity` raises `SingleTenantInvariantError` when the shared identity is invalid. `fastapi_template/core/tenants.py:revalidate_shared_tenant` catches that domain error and translates it to HTTP 403.
<!-- COPIER:PROFILE-STANDALONE-END -->

Request payload validation follows its own HTTP boundary: `fastapi_template/main.py:validation_exception_handler` returns 422 for `RequestValidationError`. Keep schema validators focused on local value checks and let FastAPI's validation path report them.
