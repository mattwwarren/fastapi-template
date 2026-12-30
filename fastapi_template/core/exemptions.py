"""Shared, layer-specific policy for middleware route exemptions."""

import re
from typing import Literal
from uuid import UUID

_Layer = Literal["auth", "tenant"]
_BOTH_LAYERS: frozenset[_Layer] = frozenset(("auth", "tenant"))
_TENANT_ONLY: frozenset[_Layer] = frozenset(("tenant",))

_EXEMPTION_RULES: tuple[tuple[re.Pattern[str], frozenset[_Layer]], ...] = (
    (re.compile(r"/health/?"), _BOTH_LAYERS),
    (re.compile(r"/healthz/?"), _BOTH_LAYERS),
    (re.compile(r"/ping/?"), _BOTH_LAYERS),
    (re.compile(r"/docs/?"), _BOTH_LAYERS),
    (re.compile(r"/docs/oauth2-redirect/?"), _BOTH_LAYERS),
    (re.compile(r"/openapi\.json/?"), _BOTH_LAYERS),
    (re.compile(r"/metrics(?:/.*)?"), _BOTH_LAYERS),
    (re.compile(r"/redoc/?"), _TENANT_ONLY),
    # COPIER:PROFILE-ORY-BEGIN
    # Oathkeeper carries no bearer token here: the route requires X-Gateway-Policy
    # itself. Exactly this path, so no other /_admin route opens with it.
    (re.compile(r"/_admin/internal/check-service"), _BOTH_LAYERS),
    # Kratos carries its own registration secret. Exempt only the callback path.
    (re.compile(r"/_admin/webhooks/kratos/registration"), _BOTH_LAYERS),
    # COPIER:PROFILE-ORY-END
)

_ORGANIZATION_LIST_PATH = re.compile(r"/organizations/?")
_ORGANIZATION_TARGET_PATH = re.compile(r"/organizations/([^/]+)")
_ORGANIZATION_ACTION_PATH = re.compile(r"/organizations/([^/]+)/(disable|enable)")
_SELF_DISABLE_PATH = re.compile(r"/users/me/disable")


def is_exempt_path(path: str, *, layer: _Layer) -> bool:
    """Return whether a complete URL path is exempt for one middleware layer.

    Route rules are case-sensitive and matched against the full path. This
    keeps similarly prefixed routes protected while allowing the metrics mount
    subtree. ``/redoc`` remains tenant-exempt and auth-protected.
    """
    return any(pattern.fullmatch(path) and layer in layers for pattern, layers in _EXEMPTION_RULES)


def disabled_organization_policy(method: str, path: str) -> tuple[Literal["deny", "owner", "membership"], UUID | None]:
    """Return request-local membership policy for exact organization recovery routes."""
    normalized_method = method.upper()
    if normalized_method == "GET":
        if _ORGANIZATION_LIST_PATH.fullmatch(path):
            return "owner", None
        target_id = _matched_organization_id(_ORGANIZATION_TARGET_PATH, path)
        if target_id is not None:
            return "owner", target_id
    elif normalized_method == "POST":
        if _SELF_DISABLE_PATH.fullmatch(path):
            return "membership", None
        target_id = _matched_organization_id(_ORGANIZATION_ACTION_PATH, path)
        if target_id is not None:
            return "owner", target_id
    return "deny", None


def _matched_organization_id(pattern: re.Pattern[str], path: str) -> UUID | None:
    match = pattern.fullmatch(path)
    if match is None:
        return None
    try:
        return UUID(match.group(1))
    except ValueError:
        return None


def tenant_selection_optional(method: str, path: str) -> bool:
    """Whether this authenticated route accepts no tenant selection."""
    normalized_method = method.upper()
    return (normalized_method == "GET" and _ORGANIZATION_LIST_PATH.fullmatch(path) is not None) or (
        normalized_method == "POST" and _SELF_DISABLE_PATH.fullmatch(path) is not None
    )
