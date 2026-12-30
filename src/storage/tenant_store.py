"""Application-layer multi-tenant DAO for Organizations, Workspaces, Projects, Memberships, Invitations & Gmail Config.

Defense-in-depth: Every query explicitly includes verified tenant predicates (`organization_id`,
`workspace_id`) rather than relying solely on PostgreSQL Row-Level Security.
Does NOT run DDL against the shared production database; returns a structured 503 error if
migrations 001–003 have not yet been applied to the target database.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from src.auth.rbac import ASSIGNABLE_INVITE_ROLES, ROLE_LABELS, normalize_role, resolve_permissions
from src.auth.tenant import DEMO_ORGANIZATION_ID, DEMO_PROJECT_ID, DEMO_WORKSPACE_ID
from src.schemas.common import utc_now_iso
from src.storage.db import StateStore
from src.utils.errors import AuthorizationError, DatabaseConfigError

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slugify(name: str) -> str:
    base = _SLUG_RE.sub("-", (name or "").strip().lower()).strip("-")[:36] or "org"
    return f"{base}-{secrets.token_hex(3)}"


def _hash_invite_token(raw_token: str) -> str:
    return hashlib.sha256((raw_token or "").strip().encode("utf-8")).hexdigest()


def _table_exists(conn: Any, table_name: str) -> bool:
    try:
        row = conn.execute("SELECT to_regclass(?) AS reg", (f"public.{table_name}",)).fetchone()
        return bool(row and row.get("reg"))
    except Exception:
        return False


class TenantStore:
    """Authoritative multi-tenant PostgreSQL DAO with explicit tenant predicates."""

    def __init__(self, store: StateStore) -> None:
        self.store = store

    def v2_schema_ready(self) -> bool:
        """Check non-destructively whether migrations 001 & 002 tables exist in the connected DB."""
        try:
            conn = self.store._connect()
        except Exception:
            return False
        try:
            return all(
                _table_exists(conn, tbl)
                for tbl in (
                    "user_profiles",
                    "organizations",
                    "workspaces",
                    "projects",
                    "workspace_memberships",
                    "organization_invitations",
                )
            )
        finally:
            conn.close()

    def _require_v2_schema(self) -> None:
        if not self.v2_schema_ready():
            raise DatabaseConfigError(
                "Multi-tenant workspace tables have not been applied to this database yet. "
                "Apply local migrations 001–003 to a dedicated V2 database before creating organizations or invitations.",
                status_code=503,
                error_code="v2_schema_migration_required",
                retryable=False,
            )

    @staticmethod
    def build_demo_membership_bundle() -> list[dict[str, Any]]:
        """Return isolated Demo Evaluator organization/workspace/project metadata."""
        perms = sorted(resolve_permissions(("demo_evaluator",)))
        return [
            {
                "organization_id": DEMO_ORGANIZATION_ID,
                "organization_name": "Atlas Cloud Infrastructure (Demo)",
                "industry": "Data Center & Mission Critical Construction",
                "workspace_id": DEMO_WORKSPACE_ID,
                "workspace_name": "Project Alpha Demo Workspace",
                "role": "demo_evaluator",
                "role_label": ROLE_LABELS["demo_evaluator"],
                "permissions": perms,
                "is_demo": True,
                "settings": {"currency": "INR", "timezone": "Asia/Kolkata", "external_email_enabled": False},
                "projects": [
                    {
                        "project_id": DEMO_PROJECT_ID,
                        "code": "ALPHA-DC-24MW",
                        "name": "Project Alpha — 24MW Tier III Data Center",
                        "location": "Bengaluru, India",
                        "currency": "INR",
                        "allocated_budget_inr": 2187312000,
                        "status": "active",
                        "is_demo": True,
                    }
                ],
            }
        ]

    def list_user_memberships(self, user_id: str) -> list[dict[str, Any]]:
        """Return all active organization/workspace memberships + scoped projects for a verified user."""
        if not user_id:
            return []
        try:
            conn = self.store._connect()
        except Exception:
            return []
        try:
            if not _table_exists(conn, "workspace_memberships"):
                return []
            has_orgs = _table_exists(conn, "organizations")
            has_projects = _table_exists(conn, "projects")

            if has_orgs:
                rows = conn.execute(
                    """
                    SELECT
                        wm.workspace_id,
                        wm.role,
                        wm.status AS membership_status,
                        COALESCE(wm.organization_id, w.organization_id, w.workspace_id) AS organization_id,
                        COALESCE(o.name, w.organization_name, w.name) AS organization_name,
                        COALESCE(o.industry, 'Commercial Construction') AS industry,
                        COALESCE(o.is_demo, w.is_demo, FALSE) AS is_demo,
                        COALESCE(o.settings_json, '{}'::jsonb) AS settings_json,
                        w.name AS workspace_name
                    FROM workspace_memberships wm
                    JOIN workspaces w ON w.workspace_id = wm.workspace_id
                    LEFT JOIN organizations o ON o.organization_id = COALESCE(wm.organization_id, w.organization_id)
                    WHERE wm.user_id = ? AND wm.status = 'active' AND w.status = 'active'
                    ORDER BY COALESCE(o.created_at, w.created_at) ASC
                    """,
                    (user_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT
                        wm.workspace_id,
                        wm.role,
                        wm.status AS membership_status,
                        w.workspace_id AS organization_id,
                        COALESCE(w.organization_name, w.name) AS organization_name,
                        'Commercial Construction' AS industry,
                        FALSE AS is_demo,
                        '{}' AS settings_json,
                        w.name AS workspace_name
                    FROM workspace_memberships wm
                    JOIN workspaces w ON w.workspace_id = wm.workspace_id
                    WHERE wm.user_id = ? AND wm.status = 'active' AND w.status = 'active'
                    """,
                    (user_id,),
                ).fetchall()

            results: list[dict[str, Any]] = []
            for r in rows:
                role = normalize_role(str(r.get("role") or "viewer"))
                ws_id = str(r["workspace_id"])
                org_id = str(r["organization_id"])
                raw_settings = r.get("settings_json")
                settings_obj = (
                    json.loads(raw_settings) if isinstance(raw_settings, str) else (dict(raw_settings) if isinstance(raw_settings, dict) else {})
                )
                projects: list[dict[str, Any]] = []
                if has_projects:
                    p_rows = conn.execute(
                        """
                        SELECT project_id, code, name, location, currency, allocated_budget_inr,
                               start_date, target_completion_date, status, is_demo, created_at
                        FROM projects
                        WHERE organization_id = ? AND workspace_id = ? AND status != 'archived'
                        ORDER BY created_at ASC
                        """,
                        (org_id, ws_id),
                    ).fetchall()
                    for pr in p_rows:
                        pd = dict(pr)
                        pd["start_date"] = str(pd["start_date"]) if pd.get("start_date") else None
                        pd["target_completion_date"] = (
                            str(pd["target_completion_date"]) if pd.get("target_completion_date") else None
                        )
                        pd["created_at"] = str(pd["created_at"]) if pd.get("created_at") else None
                        projects.append(pd)
                results.append(
                    {
                        "organization_id": org_id,
                        "organization_name": str(r.get("organization_name") or ws_id),
                        "industry": str(r.get("industry") or "Commercial Construction"),
                        "workspace_id": ws_id,
                        "workspace_name": str(r.get("workspace_name") or ws_id),
                        "role": role,
                        "role_label": ROLE_LABELS.get(role, role),
                        "permissions": sorted(resolve_permissions((role,))),
                        "is_demo": bool(r.get("is_demo")),
                        "settings": settings_obj,
                        "projects": projects,
                    }
                )
            return results
        except Exception:
            return []
        finally:
            conn.close()

    def ensure_user_profile(
        self,
        *,
        user_id: str,
        email: str,
        full_name: str,
        avatar_url: Optional[str],
        auth_provider: str,
    ) -> None:
        self._require_v2_schema()
        now = utc_now_iso()
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO user_profiles (
                    user_id, email, full_name, avatar_url, auth_provider, access_status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'onboarding_pending', ?, ?)
                ON CONFLICT (user_id) DO UPDATE SET
                    email = EXCLUDED.email,
                    full_name = EXCLUDED.full_name,
                    avatar_url = COALESCE(EXCLUDED.avatar_url, user_profiles.avatar_url),
                    updated_at = EXCLUDED.updated_at
                """,
                (user_id, email.strip().lower(), full_name.strip(), avatar_url, auth_provider, now, now),
            )

    def create_organization_with_first_project(
        self,
        *,
        owner_user_id: str,
        owner_email: str,
        owner_full_name: str,
        owner_avatar_url: Optional[str],
        auth_provider: str,
        organization_name: str,
        industry: str,
        first_project_name: str,
        first_project_code: Optional[str] = None,
        first_project_location: str = "",
        first_project_budget_inr: int = 0,
        currency: str = "INR",
        timezone_name: str = "Asia/Kolkata",
    ) -> dict[str, Any]:
        """Create an independent organization + EMPTY workspace + first project (never inherits Project Alpha)."""
        self._require_v2_schema()
        clean_org_name = organization_name.strip()
        clean_proj_name = first_project_name.strip()
        if len(clean_org_name) < 2:
            raise ValueError("Organization name must be at least 2 characters.")
        if len(clean_proj_name) < 2:
            raise ValueError("First project name must be at least 2 characters.")

        org_id = f"ORG-{secrets.token_hex(5).upper()}"
        ws_id = f"WS-{secrets.token_hex(5).upper()}"
        proj_id = f"PRJ-{secrets.token_hex(5).upper()}"
        proj_code = (first_project_code or "").strip().upper() or f"PRJ-{secrets.token_hex(3).upper()}"
        slug = _slugify(clean_org_name)
        now = utc_now_iso()
        settings_payload = {
            "currency": currency or "INR",
            "timezone": timezone_name or "Asia/Kolkata",
            "external_email_enabled": False,
        }

        self.ensure_user_profile(
            user_id=owner_user_id,
            email=owner_email,
            full_name=owner_full_name,
            avatar_url=owner_avatar_url,
            auth_provider=auth_provider,
        )

        with self.store.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO organizations (
                    organization_id, slug, name, industry, owner_user_id, settings_json, is_demo, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, FALSE, 'active', ?, ?)
                """,
                (org_id, slug, clean_org_name, industry.strip() or "Commercial Construction", owner_user_id, json.dumps(settings_payload), now, now),
            )
            conn.execute(
                """
                INSERT INTO workspaces (
                    workspace_id, organization_id, name, organization_name, is_demo, settings_json, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, FALSE, ?, 'active', ?, ?)
                """,
                (ws_id, org_id, f"{clean_org_name} Workspace", clean_org_name, json.dumps(settings_payload), now, now),
            )
            conn.execute(
                """
                INSERT INTO projects (
                    project_id, organization_id, workspace_id, code, name, location, currency,
                    allocated_budget_inr, status, is_demo, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', FALSE, ?, ?, ?)
                """,
                (
                    proj_id,
                    org_id,
                    ws_id,
                    proj_code,
                    clean_proj_name,
                    first_project_location.strip(),
                    currency or "INR",
                    max(0, int(first_project_budget_inr or 0)),
                    owner_user_id,
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO workspace_memberships (
                    organization_id, workspace_id, user_id, role, status, granted_by, accepted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'organization_owner', 'active', ?, ?, ?, ?)
                """,
                (org_id, ws_id, owner_user_id, owner_user_id, now, now, now),
            )
            conn.execute(
                "UPDATE user_profiles SET access_status = 'active', updated_at = ? WHERE user_id = ?",
                (now, owner_user_id),
            )

        return {
            "organization_id": org_id,
            "slug": slug,
            "name": clean_org_name,
            "industry": industry.strip() or "Commercial Construction",
            "workspace_id": ws_id,
            "project": {
                "project_id": proj_id,
                "code": proj_code,
                "name": clean_proj_name,
                "location": first_project_location.strip(),
                "currency": currency or "INR",
                "allocated_budget_inr": max(0, int(first_project_budget_inr or 0)),
                "status": "active",
                "is_demo": False,
            },
            "role": "organization_owner",
            "is_demo": False,
        }

    def update_organization_settings(
        self,
        *,
        organization_id: str,
        name: Optional[str] = None,
        industry: Optional[str] = None,
        settings_patch: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        self._require_v2_schema()
        now = utc_now_iso()
        with self.store.transaction() as conn:
            row = conn.execute(
                "SELECT organization_id, name, industry, settings_json, is_demo FROM organizations WHERE organization_id = ?",
                (organization_id,),
            ).fetchone()
            if not row:
                raise KeyError(f"Organization '{organization_id}' not found.")
            if row.get("is_demo"):
                raise AuthorizationError("Demo organization settings cannot be modified.", error_code="demo_readonly")
            cur_settings = row.get("settings_json")
            merged_settings = json.loads(cur_settings) if isinstance(cur_settings, str) else dict(cur_settings or {})
            if settings_patch:
                for k, v in settings_patch.items():
                    if str(k).lower() in ("currency", "timezone", "approval_threshold_inr", "require_dual_approval"):
                        merged_settings[k] = v
            new_name = name.strip() if name and name.strip() else str(row["name"])
            new_ind = industry.strip() if industry and industry.strip() else str(row["industry"])
            conn.execute(
                "UPDATE organizations SET name = ?, industry = ?, settings_json = ?, updated_at = ? WHERE organization_id = ?",
                (new_name, new_ind, json.dumps(merged_settings), now, organization_id),
            )
            conn.execute(
                "UPDATE workspaces SET organization_name = ?, updated_at = ? WHERE organization_id = ?",
                (new_name, now, organization_id),
            )
        return {
            "organization_id": organization_id,
            "name": new_name,
            "industry": new_ind,
            "settings": merged_settings,
            "updated_at": now,
        }

    def list_projects(self, *, organization_id: str, workspace_id: str) -> list[dict[str, Any]]:
        if organization_id == DEMO_ORGANIZATION_ID and workspace_id == DEMO_WORKSPACE_ID:
            return self.build_demo_membership_bundle()[0]["projects"]
        self._require_v2_schema()
        conn = self.store._connect()
        try:
            rows = conn.execute(
                """
                SELECT project_id, organization_id, workspace_id, code, name, location, currency,
                       allocated_budget_inr, start_date, target_completion_date, status, is_demo, created_at
                FROM projects
                WHERE organization_id = ? AND workspace_id = ? AND status != 'archived'
                ORDER BY created_at ASC
                """,
                (organization_id, workspace_id),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                for df in ("start_date", "target_completion_date", "created_at"):
                    if d.get(df) is not None:
                        d[df] = str(d[df])
                out.append(d)
            return out
        finally:
            conn.close()

    def create_project(
        self,
        *,
        organization_id: str,
        workspace_id: str,
        created_by: str,
        name: str,
        code: Optional[str] = None,
        location: str = "",
        allocated_budget_inr: int = 0,
        currency: str = "INR",
    ) -> dict[str, Any]:
        self._require_v2_schema()
        if organization_id == DEMO_ORGANIZATION_ID:
            raise AuthorizationError("Cannot create new projects inside the isolated demo organization.", error_code="demo_readonly")
        clean_name = name.strip()
        if len(clean_name) < 2:
            raise ValueError("Project name must be at least 2 characters.")
        proj_id = f"PRJ-{secrets.token_hex(5).upper()}"
        proj_code = (code or "").strip().upper() or f"PRJ-{secrets.token_hex(3).upper()}"
        now = utc_now_iso()
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects (
                    project_id, organization_id, workspace_id, code, name, location, currency,
                    allocated_budget_inr, status, is_demo, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', FALSE, ?, ?, ?)
                """,
                (proj_id, organization_id, workspace_id, proj_code, clean_name, location.strip(), currency or "INR", max(0, int(allocated_budget_inr or 0)), created_by, now, now),
            )
        return {
            "project_id": proj_id,
            "organization_id": organization_id,
            "workspace_id": workspace_id,
            "code": proj_code,
            "name": clean_name,
            "location": location.strip(),
            "currency": currency or "INR",
            "allocated_budget_inr": max(0, int(allocated_budget_inr or 0)),
            "status": "active",
            "is_demo": False,
            "created_at": now,
        }

    def list_members(self, *, organization_id: str, workspace_id: str) -> list[dict[str, Any]]:
        if organization_id == DEMO_ORGANIZATION_ID and workspace_id == DEMO_WORKSPACE_ID:
            return [
                {
                    "user_id": "DEMO-SYSTEM-OWNER",
                    "full_name": "ProjectManager",
                    "email": "coordinator@carebridge.com",
                    "avatar_url": None,
                    "role": "demo_evaluator",
                    "role_label": ROLE_LABELS["demo_evaluator"],
                    "status": "active",
                    "is_demo": True,
                }
            ]
        self._require_v2_schema()
        conn = self.store._connect()
        try:
            rows = conn.execute(
                """
                SELECT wm.user_id, wm.role, wm.status, wm.created_at, wm.accepted_at,
                       up.full_name, up.email, up.avatar_url, up.auth_provider
                FROM workspace_memberships wm
                JOIN user_profiles up ON up.user_id = wm.user_id
                WHERE wm.organization_id = ? AND wm.workspace_id = ? AND wm.status != 'revoked'
                ORDER BY wm.created_at ASC
                """,
                (organization_id, workspace_id),
            ).fetchall()
            out = []
            for r in rows:
                role = normalize_role(str(r.get("role") or "viewer"))
                out.append(
                    {
                        "user_id": str(r["user_id"]),
                        "full_name": str(r.get("full_name") or ""),
                        "email": str(r.get("email") or ""),
                        "avatar_url": r.get("avatar_url"),
                        "auth_provider": str(r.get("auth_provider") or "google"),
                        "role": role,
                        "role_label": ROLE_LABELS.get(role, role),
                        "status": str(r.get("status") or "active"),
                        "created_at": str(r["created_at"]) if r.get("created_at") else None,
                    }
                )
            return out
        finally:
            conn.close()

    def update_member_role(
        self,
        *,
        organization_id: str,
        workspace_id: str,
        target_user_id: str,
        new_role: str,
    ) -> dict[str, Any]:
        self._require_v2_schema()
        clean_role = normalize_role(new_role)
        if clean_role == "demo_evaluator":
            raise ValueError("Cannot assign demo_evaluator role inside a real organization.")
        now = utc_now_iso()
        with self.store.transaction(immediate=True) as conn:
            cur = conn.execute(
                "SELECT role FROM workspace_memberships WHERE organization_id = ? AND workspace_id = ? AND user_id = ? AND status = 'active'",
                (organization_id, workspace_id, target_user_id),
            ).fetchone()
            if not cur:
                raise KeyError("Workspace member not found.")
            if normalize_role(str(cur["role"])) == "organization_owner" and clean_role != "organization_owner":
                owners = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM workspace_memberships WHERE organization_id = ? AND workspace_id = ? AND role IN ('organization_owner', 'admin') AND status = 'active'",
                    (organization_id, workspace_id),
                ).fetchone()
                if int((owners or {}).get("cnt") or 0) <= 1:
                    raise ValueError("Cannot demote the sole Organization Owner. Assign another owner first.")
            conn.execute(
                "UPDATE workspace_memberships SET role = ?, updated_at = ? WHERE organization_id = ? AND workspace_id = ? AND user_id = ?",
                (clean_role, now, organization_id, workspace_id, target_user_id),
            )
        return {
            "organization_id": organization_id,
            "workspace_id": workspace_id,
            "user_id": target_user_id,
            "role": clean_role,
            "role_label": ROLE_LABELS.get(clean_role, clean_role),
            "updated_at": now,
        }

    def remove_member(
        self,
        *,
        organization_id: str,
        workspace_id: str,
        target_user_id: str,
    ) -> bool:
        self._require_v2_schema()
        now = utc_now_iso()
        with self.store.transaction(immediate=True) as conn:
            cur = conn.execute(
                "SELECT role FROM workspace_memberships WHERE organization_id = ? AND workspace_id = ? AND user_id = ? AND status = 'active'",
                (organization_id, workspace_id, target_user_id),
            ).fetchone()
            if not cur:
                return False
            if normalize_role(str(cur["role"])) == "organization_owner":
                owners = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM workspace_memberships WHERE organization_id = ? AND workspace_id = ? AND role IN ('organization_owner', 'admin') AND status = 'active'",
                    (organization_id, workspace_id),
                ).fetchone()
                if int((owners or {}).get("cnt") or 0) <= 1:
                    raise ValueError("Cannot remove the sole Organization Owner.")
            conn.execute(
                "UPDATE workspace_memberships SET status = 'revoked', updated_at = ? WHERE organization_id = ? AND workspace_id = ? AND user_id = ?",
                (now, organization_id, workspace_id, target_user_id),
            )
            return True

    def list_invitations(self, *, organization_id: str, workspace_id: str) -> list[dict[str, Any]]:
        if organization_id == DEMO_ORGANIZATION_ID:
            return []
        self._require_v2_schema()
        conn = self.store._connect()
        try:
            rows = conn.execute(
                """
                SELECT invitation_id, organization_id, workspace_id, invited_email, assigned_role,
                       status, invited_by, expires_at, created_at
                FROM organization_invitations
                WHERE organization_id = ? AND workspace_id = ?
                ORDER BY created_at DESC
                LIMIT 100
                """,
                (organization_id, workspace_id),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["role_label"] = ROLE_LABELS.get(str(d.get("assigned_role") or ""), str(d.get("assigned_role") or ""))
                d["expires_at"] = str(d["expires_at"]) if d.get("expires_at") else None
                d["created_at"] = str(d["created_at"]) if d.get("created_at") else None
                out.append(d)
            return out
        finally:
            conn.close()

    def create_invitation(
        self,
        *,
        organization_id: str,
        workspace_id: str,
        invited_by: str,
        invited_email: str,
        assigned_role: str,
        expires_in_days: int = 7,
    ) -> dict[str, Any]:
        self._require_v2_schema()
        if organization_id == DEMO_ORGANIZATION_ID:
            raise AuthorizationError("Invitations cannot be created for the isolated demo workspace.", error_code="demo_readonly")
        norm_email = invited_email.strip().lower()
        if "@" not in norm_email or "." not in norm_email.split("@")[-1]:
            raise ValueError("Please provide a valid invitee email address.")
        role = normalize_role(assigned_role)
        if role not in ASSIGNABLE_INVITE_ROLES:
            raise ValueError(f"Invitation role must be one of: {', '.join(ASSIGNABLE_INVITE_ROLES)}.")

        inv_id = f"INV-{secrets.token_hex(5).upper()}"
        raw_token = f"AMB-{secrets.token_urlsafe(18)}"
        token_hash = _hash_invite_token(raw_token)
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        exp_iso = (now_dt + timedelta(days=max(1, min(int(expires_in_days), 30)))).isoformat()

        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO organization_invitations (
                    invitation_id, organization_id, workspace_id, invited_email, assigned_role,
                    token_hash, status, invited_by, expires_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                """,
                (inv_id, organization_id, workspace_id, norm_email, role, token_hash, invited_by, exp_iso, now_iso),
            )
        # Return raw_token ONCE to the creator so they can share it; only SHA-256 hash is stored in DB.
        return {
            "invitation_id": inv_id,
            "organization_id": organization_id,
            "workspace_id": workspace_id,
            "invited_email": norm_email,
            "assigned_role": role,
            "role_label": ROLE_LABELS.get(role, role),
            "invite_code": raw_token,
            "status": "pending",
            "expires_at": exp_iso,
            "created_at": now_iso,
        }

    def revoke_invitation(self, *, organization_id: str, workspace_id: str, invitation_id: str) -> bool:
        self._require_v2_schema()
        with self.store.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE organization_invitations
                SET status = 'revoked'
                WHERE organization_id = ? AND workspace_id = ? AND invitation_id = ? AND status = 'pending'
                """,
                (organization_id, workspace_id, invitation_id),
            )
            return cur.rowcount > 0

    def accept_invitation(
        self,
        *,
        raw_token: str,
        user_id: str,
        user_email: str,
        full_name: str,
        avatar_url: Optional[str],
        auth_provider: str,
    ) -> dict[str, Any]:
        """Verify single-use invitation token + email match and assign the admin-approved role."""
        self._require_v2_schema()
        token_hash = _hash_invite_token(raw_token)
        norm_email = user_email.strip().lower()
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()

        self.ensure_user_profile(
            user_id=user_id,
            email=norm_email,
            full_name=full_name,
            avatar_url=avatar_url,
            auth_provider=auth_provider,
        )

        with self.store.transaction(immediate=True) as conn:
            inv = conn.execute(
                """
                SELECT invitation_id, organization_id, workspace_id, invited_email,
                       assigned_role, status, expires_at
                FROM organization_invitations
                WHERE token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
            if not inv:
                raise ValueError("Invalid invitation code.")
            if str(inv["status"]) != "pending":
                raise ValueError(f"This invitation is no longer active (status: {inv['status']}).")
            if str(inv["invited_email"]).strip().lower() != norm_email:
                raise AuthorizationError(
                    "This invitation was issued for a different email address.",
                    error_code="invitation_email_mismatch",
                )
            exp_raw = inv.get("expires_at")
            if exp_raw is not None:
                exp_dt = exp_raw if isinstance(exp_raw, datetime) else datetime.fromisoformat(str(exp_raw).replace("Z", "+00:00"))
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                if now_dt > exp_dt:
                    conn.execute(
                        "UPDATE organization_invitations SET status = 'expired' WHERE invitation_id = ?",
                        (inv["invitation_id"],),
                    )
                    raise ValueError("This invitation has expired. Ask your Organization Owner for a new invitation.")

            org_id = str(inv["organization_id"])
            ws_id = str(inv["workspace_id"])
            role = normalize_role(str(inv["assigned_role"]))

            conn.execute(
                """
                INSERT INTO workspace_memberships (
                    organization_id, workspace_id, user_id, role, status, granted_by, accepted_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?)
                ON CONFLICT (workspace_id, user_id) DO UPDATE SET
                    role = EXCLUDED.role,
                    status = 'active',
                    accepted_at = EXCLUDED.accepted_at,
                    updated_at = EXCLUDED.updated_at
                """,
                (org_id, ws_id, user_id, role, f"invite:{inv['invitation_id']}", now_iso, now_iso, now_iso),
            )
            conn.execute(
                """
                UPDATE organization_invitations
                SET status = 'accepted', accepted_by = ?, accepted_at = ?
                WHERE invitation_id = ?
                """,
                (user_id, now_iso, inv["invitation_id"]),
            )
            conn.execute(
                "UPDATE user_profiles SET access_status = 'active', updated_at = ? WHERE user_id = ?",
                (now_iso, user_id),
            )
            org = conn.execute("SELECT name FROM organizations WHERE organization_id = ?", (org_id,)).fetchone()

        return {
            "invitation_id": str(inv["invitation_id"]),
            "organization_id": org_id,
            "organization_name": str((org or {}).get("name") or org_id),
            "workspace_id": ws_id,
            "role": role,
            "role_label": ROLE_LABELS.get(role, role),
            "accepted_at": now_iso,
        }

    def get_workspace_gmail_status(self, *, organization_id: str, workspace_id: str) -> dict[str, Any]:
        """Return workspace-scoped Gmail connection metadata ONLY (never tokens or secrets)."""
        if organization_id == DEMO_ORGANIZATION_ID:
            return {
                "connected": False,
                "mode": "simulated_demo_outbox",
                "mailbox_email": None,
                "provider": "none",
                "external_dispatch_allowed": False,
                "note": "Demo Evaluator workspaces use an isolated simulated outbox; real external emails are disabled.",
            }
        try:
            conn = self.store._connect()
        except Exception:
            return {"connected": False, "mode": "disconnected", "mailbox_email": None, "external_dispatch_allowed": False}
        try:
            if not _table_exists(conn, "workspace_gmail_connections"):
                return {
                    "connected": False,
                    "mode": "not_configured",
                    "mailbox_email": None,
                    "external_dispatch_allowed": False,
                    "note": "Explicit workspace Gmail authorization is required separately from Google login.",
                }
            row = conn.execute(
                """
                SELECT connection_id, mailbox_email, provider, status, connected_at
                FROM workspace_gmail_connections
                WHERE organization_id = ? AND workspace_id = ? AND status = 'connected'
                ORDER BY connected_at DESC
                LIMIT 1
                """,
                (organization_id, workspace_id),
            ).fetchone()
            if not row:
                return {
                    "connected": False,
                    "mode": "disconnected",
                    "mailbox_email": None,
                    "provider": "gmail_oauth",
                    "external_dispatch_allowed": False,
                    "note": "No Gmail mailbox connected for this workspace. Google login does not grant mailbox access.",
                }
            return {
                "connected": True,
                "connection_id": str(row["connection_id"]),
                "mode": str(row.get("provider") or "gmail_oauth"),
                "mailbox_email": str(row["mailbox_email"]),
                "connected_at": str(row["connected_at"]) if row.get("connected_at") else None,
                "external_dispatch_allowed": True,
            }
        finally:
            conn.close()
