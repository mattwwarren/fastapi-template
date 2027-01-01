"""API router composition for the service."""

from fastapi import APIRouter

from {{ project_slug }}.api import (
{% if profile != 'minimal' %}    documents,
{% endif %}    health,
{% if profile != 'minimal' %}    memberships,
    organizations,
{% endif %}    ping,
{% if profile in ['external', 'ory'] %}    realtime_schemas,
    users,
{% endif %})

router = APIRouter()
router.include_router(health.router)
router.include_router(ping.router)
{% if profile != 'minimal' %}router.include_router(organizations.router)
{% endif %}{% if profile in ['external', 'ory'] %}router.include_router(users.router)
{% endif %}{% if profile != 'minimal' %}router.include_router(memberships.router)
router.include_router(documents.router)
{% endif %}{% if profile in ['external', 'ory'] %}router.include_router(realtime_schemas.router)
{% endif %}