"""Role to permission matrix. Mirrored in docs/security.md; a test keeps them in step."""

from enum import StrEnum


class Role(StrEnum):
    OWNER = "OWNER"
    ADMIN = "ADMIN"
    DEVELOPER = "DEVELOPER"
    VIEWER = "VIEWER"


class Permission(StrEnum):
    VIEW = "view"  # dashboards, request metadata, configuration
    USE_PLAYGROUND = "use_playground"
    MANAGE_KEYS = "manage_keys"
    USE_LAB = "use_lab"
    MANAGE_ALERTS = "manage_alerts"  # acknowledge and resolve
    VIEW_CONTENT = "view_content"  # logged prompts, only when logging is enabled
    MANAGE_CONFIG = "manage_config"  # providers, routing, guardrails, budgets, limits, cache, alert rules
    MANAGE_MEMBERS = "manage_members"
    VIEW_AUDIT = "view_audit"
    MANAGE_TEAM = "manage_team"  # retention, content logging, ownership


_VIEWER = {Permission.VIEW}
_DEVELOPER = _VIEWER | {
    Permission.USE_PLAYGROUND,
    Permission.MANAGE_KEYS,
    Permission.USE_LAB,
    Permission.MANAGE_ALERTS,
}
_ADMIN = _DEVELOPER | {
    Permission.VIEW_CONTENT,
    Permission.MANAGE_CONFIG,
    Permission.MANAGE_MEMBERS,
    Permission.VIEW_AUDIT,
}

MATRIX: dict[Role, frozenset[Permission]] = {
    Role.VIEWER: frozenset(_VIEWER),
    Role.DEVELOPER: frozenset(_DEVELOPER),
    Role.ADMIN: frozenset(_ADMIN),
    Role.OWNER: frozenset(Permission),
}

_RANK = {Role.VIEWER: 0, Role.DEVELOPER: 1, Role.ADMIN: 2, Role.OWNER: 3}


def allowed(role: Role, permission: Permission) -> bool:
    return permission in MATRIX[role]


def can_assign(actor: Role, target_current: Role | None, target_new: Role | None) -> bool:
    """Admins manage roles below their own; only owners touch owners or create admins."""
    if actor is Role.OWNER:
        return True
    if actor is not Role.ADMIN:
        return False
    return all(r is None or _RANK[r] < _RANK[Role.ADMIN] for r in (target_current, target_new))
