"""Model imports for SQLModel metadata discovery.

Alembic autogenerate uses SQLModel.metadata. Importing this module registers all
table models by importing their modules, so keep new models listed here.
"""

# COPIER:PROFILE-DEMO-BEGIN
from fastapi_template.models.activity_log import ActivityLog, ActivityLogArchive
from fastapi_template.models.document import Document
from fastapi_template.models.gateway_policy import GatewayDeny, GatewayRemoteIntent, GatewayService, GatewaySubject
from fastapi_template.models.membership import Membership
from fastapi_template.models.organization import Organization
from fastapi_template.models.user import ProviderIdentity, User

__all__ = [
    "ActivityLog",
    "ActivityLogArchive",
    "Document",
    "GatewayDeny",
    "GatewayRemoteIntent",
    "GatewayService",
    "GatewaySubject",
    "Membership",
    "Organization",
    "ProviderIdentity",
    "User",
]
# COPIER:PROFILE-DEMO-END
