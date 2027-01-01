"""Model imports for SQLModel metadata discovery.

Alembic autogenerate uses SQLModel.metadata. Importing this module registers all
table models by importing their modules, so keep new models listed here.
"""
{% if profile != 'minimal' %}
from {{ project_slug }}.models.activity_log import ActivityLog, ActivityLogArchive
from {{ project_slug }}.models.document import Document
from {{ project_slug }}.models.gateway_policy import GatewayDeny, GatewayRemoteIntent, GatewayService, GatewaySubject
from {{ project_slug }}.models.membership import Membership
from {{ project_slug }}.models.organization import Organization
from {{ project_slug }}.models.user import ProviderIdentity, User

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
{% endif %}