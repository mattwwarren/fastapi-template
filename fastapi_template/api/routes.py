"""API router composition for the service."""

from fastapi import APIRouter

from fastapi_template.api import (
    # COPIER:PROFILE-DEMO-BEGIN
    documents,
    # COPIER:PROFILE-DEMO-END
    health,
    # COPIER:PROFILE-DEMO-BEGIN
    memberships,
    organizations,
    # COPIER:PROFILE-DEMO-END
    ping,
    # COPIER:PROFILE-INTEGRATION-BEGIN
    realtime_schemas,
    users,
    # COPIER:PROFILE-INTEGRATION-END
)

router = APIRouter()
router.include_router(health.router)
router.include_router(ping.router)
# COPIER:PROFILE-DEMO-BEGIN
router.include_router(organizations.router)
# COPIER:PROFILE-DEMO-END
# COPIER:PROFILE-INTEGRATION-BEGIN
router.include_router(users.router)
# COPIER:PROFILE-INTEGRATION-END
# COPIER:PROFILE-DEMO-BEGIN
router.include_router(memberships.router)
router.include_router(documents.router)
# COPIER:PROFILE-DEMO-END
# COPIER:PROFILE-INTEGRATION-BEGIN
router.include_router(realtime_schemas.router)
# COPIER:PROFILE-INTEGRATION-END
