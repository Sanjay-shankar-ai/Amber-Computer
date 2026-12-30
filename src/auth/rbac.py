"""Centralized Role-Based Access Control (RBAC) matrix and permission enforcement for Amber Computer V2."""
from __future__ import annotations

from typing import Iterable, Literal

from src.utils.errors import AuthorizationError

RoleName = Literal[
    "organization_owner",
    "project_manager",
    "procurement_manager",
    "site_engineer",
    "viewer",
    "demo_evaluator",
    "google_demo_user",
]

CANONICAL_ROLES: tuple[str, ...] = (
    "organization_owner",
    "project_manager",
    "procurement_manager",
    "site_engineer",
    "viewer",
    "demo_evaluator",
    "google_demo_user",
)

ASSIGNABLE_INVITE_ROLES: tuple[str, ...] = (
    "project_manager",
    "procurement_manager",
    "site_engineer",
    "viewer",
)

# Backward-compatible mapping for pre-V2 role names (never escalates privileges)
_ROLE_ALIASES: dict[str, str] = {
    "organization_owner": "organization_owner",
    "owner": "organization_owner",
    "admin": "organization_owner",
    "project_manager": "project_manager",
    "procurement_manager": "procurement_manager",
    "procurement_lead": "procurement_manager",
    "site_engineer": "site_engineer",
    "viewer": "viewer",
    "member": "viewer",
    "demo_evaluator": "demo_evaluator",
    "google_demo_user": "google_demo_user",
    "mcp_service": "demo_evaluator",
}

ROLE_LABELS: dict[str, str] = {
    "organization_owner": "Organization Owner",
    "project_manager": "Project Manager",
    "procurement_manager": "Procurement Manager",
    "site_engineer": "Site Engineer",
    "viewer": "Viewer",
    "demo_evaluator": "Demo Evaluator",
    "google_demo_user": "Demo Workspace User",
}

# Granular permission catalog enforced strictly on the backend
ALL_PERMISSIONS: frozenset[str] = frozenset(
    {
        # Organization & membership governance
        "org:manage",
        "org:settings_update",
        "member:read",
        "member:invite",
        "member:manage",
        "member:role_assign",
        "project:create",
        "project:manage",
        "audit:read",
        # Project intelligence & site operations
        "project:read",
        "progress:update",
        "document:upload",
        "document:delete",
        "risk:assess",
        "risk:report",
        # Procurement, vendor & approval workflows
        "vendor:read",
        "vendor:manage",
        "sourcing:evaluate",
        "rfq:prepare",
        "rfq:send",
        "po:prepare",
        "po:approve",
        "payment:approve",
        # Conversations, orchestration & reporting
        "chat:query",
        "workflow:start",
        "workflow:approve",
        "report:read",
        "report:generate",
        # External communications & destructive operations
        "external_email:send",
        "gmail:connect",
        "workspace:reset",
    }
)

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "organization_owner": frozenset(
        {
            "org:manage",
            "org:settings_update",
            "member:read",
            "member:invite",
            "member:manage",
            "member:role_assign",
            "project:create",
            "project:manage",
            "audit:read",
            "project:read",
            "progress:update",
            "document:upload",
            "document:delete",
            "risk:assess",
            "risk:report",
            "vendor:read",
            "vendor:manage",
            "sourcing:evaluate",
            "rfq:prepare",
            "rfq:send",
            "po:prepare",
            "po:approve",
            "payment:approve",
            "chat:query",
            "workflow:start",
            "workflow:approve",
            "report:read",
            "report:generate",
            "external_email:send",
            "gmail:connect",
            "workspace:reset",
        }
    ),
    "project_manager": frozenset(
        {
            "member:read",
            "project:create",
            "project:manage",
            "audit:read",
            "project:read",
            "progress:update",
            "document:upload",
            "document:delete",
            "risk:assess",
            "risk:report",
            "vendor:read",
            "sourcing:evaluate",
            "rfq:prepare",
            "rfq:send",
            "po:prepare",
            "po:approve",
            "payment:approve",
            "chat:query",
            "workflow:start",
            "workflow:approve",
            "report:read",
            "report:generate",
            "external_email:send",
        }
    ),
    "procurement_manager": frozenset(
        {
            "member:read",
            "project:read",
            "document:upload",
            "risk:assess",
            "vendor:read",
            "vendor:manage",
            "sourcing:evaluate",
            "rfq:prepare",
            "rfq:send",
            "po:prepare",
            "chat:query",
            "workflow:start",
            "report:read",
            "report:generate",
            "external_email:send",
        }
    ),
    "site_engineer": frozenset(
        {
            "member:read",
            "project:read",
            "progress:update",
            "document:upload",
            "risk:report",
            "vendor:read",
            "sourcing:evaluate",
            "chat:query",
            "report:read",
            "report:generate",
        }
    ),
    "viewer": frozenset(
        {
            "member:read",
            "project:read",
            "vendor:read",
            "chat:query",
            "report:read",
        }
    ),
    # Isolated demo evaluator (preserved ProjectManager demo account): simulated workflows only
    "demo_evaluator": frozenset(
        {
            "member:read",
            "project:read",
            "progress:update",
            "document:upload",
            "document:delete",
            "risk:assess",
            "risk:report",
            "vendor:read",
            "sourcing:evaluate",
            "rfq:prepare",
            "rfq:send",
            "po:prepare",
            "po:approve",
            "payment:approve",
            "chat:query",
            "workflow:start",
            "workflow:approve",
            "report:read",
            "report:generate",
        }
    ),
    # Explicit server-side demo workspace policy for authenticated Google users:
    # Full Project Alpha intelligence + isolated conversation history; NO admin permissions,
    # NO real external email dispatch, NO destructive operations, and NO real PO/payment execution.
    "google_demo_user": frozenset(
        {
            "project:read",
            "progress:update",
            "document:upload",
            "document:delete",
            "risk:assess",
            "risk:report",
            "vendor:read",
            "sourcing:evaluate",
            "rfq:prepare",
            "po:prepare",
            "chat:query",
            "workflow:start",
            "workflow:approve",
            "report:read",
            "report:generate",
        }
    ),
}


def normalize_role(raw_role: str) -> str:
    clean = (raw_role or "").strip().lower()
    return _ROLE_ALIASES.get(clean, "viewer")


def normalize_roles(raw_roles: Iterable[str]) -> tuple[str, ...]:
    seen: list[str] = []
    for r in raw_roles:
        nr = normalize_role(str(r))
        if nr not in seen:
            seen.append(nr)
    return tuple(seen) if seen else ("viewer",)


def resolve_permissions(roles: Iterable[str]) -> frozenset[str]:
    perms: set[str] = set()
    for r in normalize_roles(roles):
        perms.update(ROLE_PERMISSIONS.get(r, frozenset()))
    return frozenset(perms)


def has_permission(permissions: Iterable[str], required: str) -> bool:
    return required in set(permissions)


def require_permission(
    permissions: Iterable[str],
    required: str,
    *,
    action_label: str = "",
) -> None:
    if not has_permission(permissions, required):
        suffix = f" for {action_label}" if action_label else ""
        raise AuthorizationError(
            f"Permission '{required}' is required{suffix}. Your workspace role does not permit this action.",
            error_code="permission_denied",
        )
