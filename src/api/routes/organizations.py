"""Multi-tenant Organization, Workspace, Project, Member, Invitation & Security Audit API routes."""
from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field
from starlette.requests import Request

from src.api.starlette_router import APIRouter, HTTPException, Query
from src.auth.rbac import ASSIGNABLE_INVITE_ROLES, ROLE_LABELS, require_permission
from src.auth.security import require_request_principal, resolve_request_tenant_context
from src.config import Settings
from src.storage.security_audit import list_security_audit_logs, record_security_audit
from src.storage.tenant_store import TenantStore
from src.utils.errors import AuthorizationError


class CreateOrganizationRequest(BaseModel):
    organization_name: str = Field(..., min_length=2, max_length=120)
    industry: str = Field(default="Commercial Construction", max_length=120)
    first_project_name: str = Field(..., min_length=2, max_length=140)
    first_project_code: Optional[str] = Field(default=None, max_length=32)
    first_project_location: str = Field(default="", max_length=120)
    first_project_budget_inr: int = Field(default=0, ge=0)
    currency: str = Field(default="INR", max_length=8)
    timezone_name: str = Field(default="Asia/Kolkata", max_length=64)


class UpdateOrganizationSettingsRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    industry: Optional[str] = Field(default=None, max_length=120)
    settings: Optional[dict[str, Any]] = None


class CreateProjectRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=140)
    code: Optional[str] = Field(default=None, max_length=32)
    location: str = Field(default="", max_length=120)
    allocated_budget_inr: int = Field(default=0, ge=0)
    currency: str = Field(default="INR", max_length=8)


class CreateInvitationRequest(BaseModel):
    invited_email: str = Field(..., min_length=5, max_length=180)
    assigned_role: str = Field(..., min_length=3, max_length=40)
    expires_in_days: int = Field(default=7, ge=1, le=30)


class AcceptInvitationRequest(BaseModel):
    invite_code: str = Field(..., min_length=6, max_length=200)


class UpdateMemberRoleRequest(BaseModel):
    role: str = Field(..., min_length=3, max_length=40)


def _client_ip(request: Request) -> Optional[str]:
    xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return xff or (request.client.host if request.client else None)


def build_organizations_router(runtime: Any, cfg: Settings) -> APIRouter:
    router = APIRouter(tags=["organizations-workspaces"])

    def _tenant_store() -> TenantStore:
        return TenantStore(runtime.orchestrator.store)

    def _require_org_membership(
        request: Request,
        org_id: str,
        *,
        required_perm: Optional[str] = None,
        action_label: str = "",
    ) -> tuple[Any, dict[str, Any]]:
        principal = require_request_principal(request, runtime, cfg, require_workspace=True)
        membership = principal.find_membership(organization_id=org_id)
        if not membership:
            record_security_audit(
                runtime.orchestrator.store,
                action="authz.denied",
                outcome="DENIED",
                actor_user_id=principal.user_id,
                actor_email=principal.email,
                actor_roles=principal.roles,
                organization_id=org_id,
                resource_type="organization",
                resource_id=org_id,
                reason="User does not belong to target organization.",
                ip_address=_client_ip(request),
            )
            raise AuthorizationError(
                "Access denied: you are not a member of this organization.",
                error_code="cross_tenant_access_denied",
            )
        if required_perm:
            try:
                require_permission(
                    membership.get("permissions") or (),
                    required_perm,
                    action_label=action_label or org_id,
                )
            except AuthorizationError as exc:
                record_security_audit(
                    runtime.orchestrator.store,
                    action="authz.denied",
                    outcome="DENIED",
                    actor_user_id=principal.user_id,
                    actor_email=principal.email,
                    actor_roles=(membership.get("role") or "viewer",),
                    organization_id=org_id,
                    workspace_id=str(membership.get("workspace_id") or ""),
                    resource_type="permission",
                    resource_id=required_perm,
                    reason=exc.safe_message,
                    ip_address=_client_ip(request),
                )
                raise
        return principal, membership

    @router.get("/api/workspaces/context")
    def get_workspace_context(request: Request) -> dict[str, Any]:
        """Return verified organizations, workspaces, projects, roles, permissions, and Gmail isolation status."""
        principal = require_request_principal(request, runtime, cfg, require_workspace=False)
        tstore = _tenant_store()
        active_ctx = None
        gmail_status: dict[str, Any] = {
            "connected": False,
            "mode": "unassigned",
            "mailbox_email": None,
            "external_dispatch_allowed": False,
        }
        if principal.has_workspace_access():
            try:
                active_ctx = resolve_request_tenant_context(request, principal)
            except AuthorizationError:
                active_ctx = principal.resolve_tenant_context()
            gmail_status = tstore.get_workspace_gmail_status(
                organization_id=active_ctx.organization_id,
                workspace_id=active_ctx.workspace_id,
            )
            record_security_audit(
                runtime.orchestrator.store,
                action="workspace.access",
                outcome="SUCCESS",
                actor_user_id=principal.user_id,
                actor_email=principal.email,
                actor_roles=active_ctx.verified_roles,
                organization_id=active_ctx.organization_id,
                workspace_id=active_ctx.workspace_id,
                project_id=active_ctx.project_id,
                resource_type="workspace",
                resource_id=active_ctx.workspace_id,
                ip_address=_client_ip(request),
            )
        return {
            "user": principal.to_public_user_dict(active_ctx),
            "v2_schema_ready": tstore.v2_schema_ready(),
            "role_labels": ROLE_LABELS,
            "assignable_invite_roles": list(ASSIGNABLE_INVITE_ROLES),
            "gmail_connection": gmail_status,
        }

    @router.get("/api/organizations")
    def list_my_organizations(request: Request) -> dict[str, Any]:
        principal = require_request_principal(request, runtime, cfg, require_workspace=False)
        return {
            "count": len(principal.memberships),
            "organizations": list(principal.memberships),
            "v2_schema_ready": _tenant_store().v2_schema_ready(),
        }

    @router.post("/api/organizations")
    def create_organization(req: CreateOrganizationRequest, request: Request) -> dict[str, Any]:
        """Create an independent construction organization + empty workspace + first project."""
        principal = require_request_principal(request, runtime, cfg, require_workspace=False)
        if principal.is_demo_session:
            raise AuthorizationError(
                "Sign in with a Google account to create your own independent organization workspace.",
                error_code="demo_cannot_create_org",
            )
        try:
            with runtime._lock:
                created = _tenant_store().create_organization_with_first_project(
                    owner_user_id=principal.user_id,
                    owner_email=principal.email,
                    owner_full_name=principal.full_name,
                    owner_avatar_url=principal.avatar_url,
                    auth_provider=principal.auth_provider,
                    organization_name=req.organization_name,
                    industry=req.industry,
                    first_project_name=req.first_project_name,
                    first_project_code=req.first_project_code,
                    first_project_location=req.first_project_location,
                    first_project_budget_inr=req.first_project_budget_inr,
                    currency=req.currency,
                    timezone_name=req.timezone_name,
                )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        record_security_audit(
            runtime.orchestrator.store,
            action="organization.create",
            outcome="SUCCESS",
            actor_user_id=principal.user_id,
            actor_email=principal.email,
            actor_roles=("organization_owner",),
            organization_id=created["organization_id"],
            workspace_id=created["workspace_id"],
            project_id=created["project"]["project_id"],
            resource_type="organization",
            resource_id=created["organization_id"],
            metadata={
                "organization_name": created["name"],
                "industry": created["industry"],
                "first_project_id": created["project"]["project_id"],
            },
            ip_address=_client_ip(request),
        )
        return created

    @router.patch("/api/organizations/{org_id}/settings")
    def update_organization_settings(
        org_id: str,
        req: UpdateOrganizationSettingsRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal, membership = _require_org_membership(
            request,
            org_id,
            required_perm="org:settings_update",
            action_label="updating organization settings",
        )
        try:
            updated = _tenant_store().update_organization_settings(
                organization_id=org_id,
                name=req.name,
                industry=req.industry,
                settings_patch=req.settings,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        record_security_audit(
            runtime.orchestrator.store,
            action="organization.settings_update",
            outcome="SUCCESS",
            actor_user_id=principal.user_id,
            actor_email=principal.email,
            actor_roles=(membership["role"],),
            organization_id=org_id,
            workspace_id=membership["workspace_id"],
            resource_type="organization",
            resource_id=org_id,
            ip_address=_client_ip(request),
        )
        return updated

    @router.get("/api/organizations/{org_id}/projects")
    def list_organization_projects(org_id: str, request: Request) -> dict[str, Any]:
        _, membership = _require_org_membership(request, org_id, required_perm="project:read")
        projects = _tenant_store().list_projects(
            organization_id=org_id,
            workspace_id=membership["workspace_id"],
        )
        return {"count": len(projects), "projects": projects}

    @router.post("/api/organizations/{org_id}/projects")
    def create_organization_project(
        org_id: str,
        req: CreateProjectRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal, membership = _require_org_membership(
            request,
            org_id,
            required_perm="project:create",
            action_label="creating a construction project",
        )
        try:
            created = _tenant_store().create_project(
                organization_id=org_id,
                workspace_id=membership["workspace_id"],
                created_by=principal.user_id,
                name=req.name,
                code=req.code,
                location=req.location,
                allocated_budget_inr=req.allocated_budget_inr,
                currency=req.currency,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        record_security_audit(
            runtime.orchestrator.store,
            action="project.create",
            outcome="SUCCESS",
            actor_user_id=principal.user_id,
            actor_email=principal.email,
            actor_roles=(membership["role"],),
            organization_id=org_id,
            workspace_id=membership["workspace_id"],
            project_id=created["project_id"],
            resource_type="project",
            resource_id=created["project_id"],
            metadata={"name": created["name"], "code": created["code"]},
            ip_address=_client_ip(request),
        )
        return created

    @router.get("/api/organizations/{org_id}/members")
    def list_organization_members(org_id: str, request: Request) -> dict[str, Any]:
        _, membership = _require_org_membership(request, org_id, required_perm="member:read")
        members = _tenant_store().list_members(
            organization_id=org_id,
            workspace_id=membership["workspace_id"],
        )
        return {"count": len(members), "members": members}

    @router.patch("/api/organizations/{org_id}/members/{member_user_id}")
    def update_member_role(
        org_id: str,
        member_user_id: str,
        req: UpdateMemberRoleRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal, membership = _require_org_membership(
            request,
            org_id,
            required_perm="member:role_assign",
            action_label="reassigning member roles",
        )
        try:
            updated = _tenant_store().update_member_role(
                organization_id=org_id,
                workspace_id=membership["workspace_id"],
                target_user_id=member_user_id,
                new_role=req.role,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        record_security_audit(
            runtime.orchestrator.store,
            action="member.role_update",
            outcome="SUCCESS",
            actor_user_id=principal.user_id,
            actor_email=principal.email,
            actor_roles=(membership["role"],),
            organization_id=org_id,
            workspace_id=membership["workspace_id"],
            resource_type="member",
            resource_id=member_user_id,
            metadata={"new_role": updated["role"]},
            ip_address=_client_ip(request),
        )
        return updated

    @router.delete("/api/organizations/{org_id}/members/{member_user_id}")
    def remove_member(
        org_id: str,
        member_user_id: str,
        request: Request,
    ) -> dict[str, Any]:
        principal, membership = _require_org_membership(
            request,
            org_id,
            required_perm="member:manage",
            action_label="removing workspace members",
        )
        try:
            removed = _tenant_store().remove_member(
                organization_id=org_id,
                workspace_id=membership["workspace_id"],
                target_user_id=member_user_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not removed:
            raise HTTPException(status_code=404, detail="Member not found.")
        record_security_audit(
            runtime.orchestrator.store,
            action="member.remove",
            outcome="SUCCESS",
            actor_user_id=principal.user_id,
            actor_email=principal.email,
            actor_roles=(membership["role"],),
            organization_id=org_id,
            workspace_id=membership["workspace_id"],
            resource_type="member",
            resource_id=member_user_id,
            ip_address=_client_ip(request),
        )
        return {"removed": True, "user_id": member_user_id}

    @router.get("/api/organizations/{org_id}/invitations")
    def list_invitations(org_id: str, request: Request) -> dict[str, Any]:
        _, membership = _require_org_membership(request, org_id, required_perm="member:invite")
        invs = _tenant_store().list_invitations(
            organization_id=org_id,
            workspace_id=membership["workspace_id"],
        )
        return {"count": len(invs), "invitations": invs}

    @router.post("/api/organizations/{org_id}/invitations")
    def create_invitation(
        org_id: str,
        req: CreateInvitationRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal, membership = _require_org_membership(
            request,
            org_id,
            required_perm="member:invite",
            action_label="inviting members",
        )
        try:
            created = _tenant_store().create_invitation(
                organization_id=org_id,
                workspace_id=membership["workspace_id"],
                invited_by=principal.user_id,
                invited_email=req.invited_email,
                assigned_role=req.assigned_role,
                expires_in_days=req.expires_in_days,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        record_security_audit(
            runtime.orchestrator.store,
            action="invitation.create",
            outcome="SUCCESS",
            actor_user_id=principal.user_id,
            actor_email=principal.email,
            actor_roles=(membership["role"],),
            organization_id=org_id,
            workspace_id=membership["workspace_id"],
            resource_type="invitation",
            resource_id=created["invitation_id"],
            metadata={
                "invited_email": created["invited_email"],
                "assigned_role": created["assigned_role"],
            },
            ip_address=_client_ip(request),
        )
        return created

    @router.delete("/api/organizations/{org_id}/invitations/{invitation_id}")
    def revoke_invitation(
        org_id: str,
        invitation_id: str,
        request: Request,
    ) -> dict[str, Any]:
        principal, membership = _require_org_membership(
            request,
            org_id,
            required_perm="member:invite",
            action_label="revoking invitations",
        )
        ok = _tenant_store().revoke_invitation(
            organization_id=org_id,
            workspace_id=membership["workspace_id"],
            invitation_id=invitation_id,
        )
        if not ok:
            raise HTTPException(status_code=404, detail="Pending invitation not found.")
        record_security_audit(
            runtime.orchestrator.store,
            action="invitation.revoke",
            outcome="SUCCESS",
            actor_user_id=principal.user_id,
            actor_email=principal.email,
            actor_roles=(membership["role"],),
            organization_id=org_id,
            workspace_id=membership["workspace_id"],
            resource_type="invitation",
            resource_id=invitation_id,
            ip_address=_client_ip(request),
        )
        return {"revoked": True, "invitation_id": invitation_id}

    @router.post("/api/invitations/accept")
    def accept_invitation(req: AcceptInvitationRequest, request: Request) -> dict[str, Any]:
        """Accept an authorized single-use organization invitation (email + token verified server-side)."""
        principal = require_request_principal(request, runtime, cfg, require_workspace=False)
        if principal.is_demo_session:
            raise AuthorizationError(
                "Sign in with your Google account to accept an organization invitation.",
                error_code="demo_cannot_accept_invite",
            )
        try:
            accepted = _tenant_store().accept_invitation(
                raw_token=req.invite_code,
                user_id=principal.user_id,
                user_email=principal.email,
                full_name=principal.full_name,
                avatar_url=principal.avatar_url,
                auth_provider=principal.auth_provider,
            )
        except ValueError as exc:
            record_security_audit(
                runtime.orchestrator.store,
                action="invitation.accept",
                outcome="DENIED",
                actor_user_id=principal.user_id,
                actor_email=principal.email,
                resource_type="invitation",
                reason=str(exc),
                ip_address=_client_ip(request),
            )
            raise HTTPException(status_code=400, detail=str(exc))

        record_security_audit(
            runtime.orchestrator.store,
            action="invitation.accept",
            outcome="SUCCESS",
            actor_user_id=principal.user_id,
            actor_email=principal.email,
            actor_roles=(accepted["role"],),
            organization_id=accepted["organization_id"],
            workspace_id=accepted["workspace_id"],
            resource_type="invitation",
            resource_id=accepted["invitation_id"],
            metadata={"assigned_role": accepted["role"]},
            ip_address=_client_ip(request),
        )
        return accepted

    @router.get("/api/organizations/{org_id}/audit-logs")
    def get_organization_audit_logs(
        org_id: str,
        request: Request,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        _, membership = _require_org_membership(
            request,
            org_id,
            required_perm="audit:read",
            action_label="reading security audit logs",
        )
        entries = list_security_audit_logs(
            runtime.orchestrator.store,
            organization_id=org_id,
            workspace_id=membership["workspace_id"],
            limit=limit,
        )
        return {"count": len(entries), "entries": entries}

    return router
