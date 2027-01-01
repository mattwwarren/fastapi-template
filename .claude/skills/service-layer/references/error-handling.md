# Error Handling Across Layers

Services return domain results or raise domain errors. Keep FastAPI out of domain services. HTTP-facing code translates expected domain outcomes at the HTTP boundary; unexpected exceptions propagate so `get_session` can roll back and re-raise.
{% if profile != 'minimal' %}
`{{ project_slug }}/services/organization_service.py:get_organization` returns `None` when lookup finds no row. `{{ project_slug }}/api/organizations.py:get_org` turns that absence into HTTP 404. Keep the lookup reusable and the status decision at the HTTP boundary.
{% endif %}{% if profile == 'standalone' %}
`{{ project_slug }}/services/single_tenant.py:verify_single_tenant_identity` raises `SingleTenantInvariantError` when the shared identity is invalid. `{{ project_slug }}/core/tenants.py:revalidate_shared_tenant` catches that domain error and translates it to HTTP 403.
{% endif %}
Request payload validation follows its own HTTP boundary: `{{ project_slug }}/main.py:validation_exception_handler` returns 422 for `RequestValidationError`. Keep schema validators focused on local value checks and let FastAPI's validation path report them.
