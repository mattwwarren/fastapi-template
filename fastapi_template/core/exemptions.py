"""Shared, layer-specific policy for middleware route exemptions."""

import re
from typing import Literal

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
    # COPIER:PROFILE-ORY-END
)


def is_exempt_path(path: str, *, layer: _Layer) -> bool:
    """Return whether a complete URL path is exempt for one middleware layer.

    Route rules are case-sensitive and matched against the full path. This
    keeps similarly prefixed routes protected while allowing the metrics mount
    subtree. ``/redoc`` remains tenant-exempt and auth-protected.
    """
    return any(pattern.fullmatch(path) and layer in layers for pattern, layers in _EXEMPTION_RULES)
