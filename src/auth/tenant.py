"""Immutable multi-tenant execution context propagated across API, LangGraph, Specialists, MCP, and Storage."""
from __future__ import annotations

import contextvars
import hashlib
import re
from dataclasses import dataclass
from typing import Any, Optional

from src.auth.rbac import has_permission, require_permission
from src.utils.errors import AuthorizationError

DEMO_ORGANIZATION_ID = "ORG-DEMO-ALPHA"
DEMO_WORKSPACE_ID = "WS-DEMO-ALPHA"
LEGACY_DEMO_WORKSPACE_ID = "PRJ-ALPHA-DC"
DEMO_PROJECT_ID = "PRJ-ALPHA-DC"
DEMO_WORKSPACE_IDS = frozenset({DEMO_WORKSPACE_ID, LEGACY_DEMO_WORKSPACE_ID})

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _clean_segment(val: str, fallback: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", (val or "").strip())[:48]
    return cleaned or fallback


@dataclass(frozen=True)
class TenantExecutionContext:
    """Verified, immutable tenant execution context.

    IMPORTANT: Must ONLY be constructed from cryptographically verified authentication and
    database-backed workspace membership — NEVER from LLM outputs or unvalidated frontend fields.
    """

    authenticated_user_id: str
    organization_id: str
    workspace_id: str
    project_id: str
    verified_roles: tuple[str, ...]
    verified_permissions: frozenset[str]
    is_demo_workspace: bool = False
    demo_sandbox_id: Optional[str] = None
    conversation_id: Optional[str] = None
    workflow_id: Optional[str] = None

    def with_execution_ids(
        self,
        *,
        conversation_id: Optional[str] = None,
        workflow_id: Optional[str] = None,
    ) -> "TenantExecutionContext":
        return TenantExecutionContext(
            authenticated_user_id=self.authenticated_user_id,
            organization_id=self.organization_id,
            workspace_id=self.workspace_id,
            project_id=self.project_id,
            verified_roles=self.verified_roles,
            verified_permissions=self.verified_permissions,
            is_demo_workspace=self.is_demo_workspace,
            demo_sandbox_id=self.demo_sandbox_id,
            conversation_id=conversation_id if conversation_id is not None else self.conversation_id,
            workflow_id=workflow_id if workflow_id is not None else self.workflow_id,
        )

    @property
    def session_namespace(self) -> str:
        """Deterministic session key isolating mutable state per workspace/project (and per demo evaluator session)."""
        if self.is_demo_workspace:
            if self.demo_sandbox_id:
                return f"DEMO-ALPHA-{_clean_segment(self.demo_sandbox_id, 'SESSION')}"
            return "CHAT-ALPHA-MAIN"
        ws = _clean_segment(self.workspace_id, "WS")
        prj = _clean_segment(self.project_id, "PRJ")
        return f"WS-{ws}-PRJ-{prj}"

    def checkpoint_thread_id(self, job_id: str) -> str:
        """Namespace LangGraph PostgresSaver thread_id by org/workspace/project (and demo sandbox)."""
        jid = _clean_segment(job_id, "JOB")
        if self.is_demo_workspace:
            if self.demo_sandbox_id:
                return f"demo:{_clean_segment(self.demo_sandbox_id, 's')}:job:{jid}"
            return job_id
        org = _clean_segment(self.organization_id, "org")
        ws = _clean_segment(self.workspace_id, "ws")
        prj = _clean_segment(self.project_id, "prj")
        return f"org:{org}:ws:{ws}:prj:{prj}:job:{jid}"

    def cache_namespace(self) -> str:
        """Tenant-isolated cache namespace for LLM cache, Project View cache, and memory lookups."""
        if self.is_demo_workspace and self.demo_sandbox_id:
            return f"{self.organization_id}::{self.workspace_id}::{self.project_id}::demo:{self.demo_sandbox_id}"
        return f"{self.organization_id}::{self.workspace_id}::{self.project_id}"

    def has_permission(self, perm: str) -> bool:
        return has_permission(self.verified_permissions, perm)

    def require_permission(self, perm: str, *, action_label: str = "") -> None:
        require_permission(self.verified_permissions, perm, action_label=action_label)

    def to_agent_state_dict(self) -> dict[str, Any]:
        """Serialize verified tenant fields into LangGraph AgentState."""
        return {
            "authenticated_user_id": self.authenticated_user_id,
            "organization_id": self.organization_id,
            "workspace_id": self.workspace_id,
            "project_id": self.project_id,
            "verified_roles": list(self.verified_roles),
            "verified_permissions": sorted(self.verified_permissions),
            "conversation_id": self.conversation_id,
            "workflow_id": self.workflow_id,
            "is_demo_workspace": self.is_demo_workspace,
        }


_CURRENT_TENANT_CTX: contextvars.ContextVar[Optional[TenantExecutionContext]] = contextvars.ContextVar(
    "amber_current_tenant_context",
    default=None,
)


def get_current_tenant_context() -> Optional[TenantExecutionContext]:
    return _CURRENT_TENANT_CTX.get()


def set_current_tenant_context(
    ctx: Optional[TenantExecutionContext],
) -> contextvars.Token[Optional[TenantExecutionContext]]:
    return _CURRENT_TENANT_CTX.set(ctx)


def reset_current_tenant_context(token: contextvars.Token[Optional[TenantExecutionContext]]) -> None:
    _CURRENT_TENANT_CTX.reset(token)


def derive_demo_sandbox_id(session_token: str, user_id: str) -> str:
    """Derive a non-reversible per-session sandbox ID so concurrent demo evaluators do not collide."""
    material = f"amber-demo-sandbox|{user_id}|{session_token}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()[:10].upper()


def is_demo_project_alpha_context(ctx: Optional[TenantExecutionContext]) -> bool:
    """Return True ONLY when the verified execution context belongs to the isolated Project Alpha demo workspace."""
    if ctx is None:
        # Internal CLI / local script without HTTP context retains legacy demo dataset compatibility
        return True
    return bool(ctx.is_demo_workspace and ctx.workspace_id in DEMO_WORKSPACE_IDS)


def assert_tenant_scope(
    ctx: Optional[TenantExecutionContext],
    *,
    organization_id: Optional[str] = None,
    workspace_id: Optional[str] = None,
    project_id: Optional[str] = None,
    resource_label: str = "resource",
) -> None:
    """Fail-closed check blocking cross-tenant IDOR access via guessed identifiers."""
    if ctx is None:
        return
    if organization_id and organization_id.strip() != ctx.organization_id:
        raise AuthorizationError(
            f"Access denied: {resource_label} belongs to a different organization.",
            error_code="cross_tenant_access_denied",
        )
    if workspace_id:
        clean_ws = workspace_id.strip()
        same_demo = ctx.is_demo_workspace and clean_ws in DEMO_WORKSPACE_IDS
        if not same_demo and clean_ws != ctx.workspace_id:
            raise AuthorizationError(
                f"Access denied: {resource_label} belongs to a different workspace.",
                error_code="cross_tenant_access_denied",
            )
    if project_id:
        clean_prj = project_id.strip()
        if ctx.is_demo_workspace and clean_prj == DEMO_PROJECT_ID:
            return
        if clean_prj != ctx.project_id:
            raise AuthorizationError(
                f"Access denied: project '{clean_prj}' is outside your active authorized workspace.",
                error_code="cross_tenant_access_denied",
            )


def revalidate_workflow_authorization(
    job_row: dict[str, Any],
    ctx: Optional[TenantExecutionContext],
    *,
    required_permission: Optional[str] = None,
) -> None:
    """Revalidate tenant ownership and permissions whenever a persistent workflow resumes or resolves approvals."""
    if ctx is None:
        return
    job_ws = str(job_row.get("workspace_id") or "").strip()
    job_org = str(job_row.get("organization_id") or "").strip()
    job_prj = str(job_row.get("project_id") or "").strip()

    if job_ws:
        assert_tenant_scope(
            ctx,
            organization_id=job_org or None,
            workspace_id=job_ws,
            project_id=job_prj or None,
            resource_label=f"workflow '{job_row.get('job_id', '')}'",
        )
    elif not ctx.is_demo_workspace:
        # Legacy pre-migration jobs (NULL workspace_id) belong exclusively to Demo Project Alpha
        raise AuthorizationError(
            "Access denied: legacy demonstration workflow cannot be accessed from a non-demo organization workspace.",
            error_code="cross_tenant_access_denied",
        )

    if required_permission:
        ctx.require_permission(required_permission, action_label=f"workflow '{job_row.get('job_id', '')}'")
