"""Cryptographic Supabase JWT verification, unified session resolution, RBAC & multi-tenant context binding."""
from __future__ import annotations

import contextvars
import hmac
import logging
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, Optional

import jwt
from jwt import PyJWKClient
from starlette.requests import Request

from src.auth.rbac import ROLE_LABELS, has_permission, normalize_role, normalize_roles, resolve_permissions
from src.auth.tenant import (
    DEMO_ORGANIZATION_ID,
    DEMO_PROJECT_ID,
    DEMO_WORKSPACE_ID,
    DEMO_WORKSPACE_IDS,
    TenantExecutionContext,
    derive_demo_sandbox_id,
)
from src.config import Settings
from src.storage.tenant_store import TenantStore
from src.utils.errors import AuthenticationError, AuthorizationError, sanitize_error_text

log = logging.getLogger("amber.auth")

DEMO_SESSION_COOKIE = "amber_demo_session"
DEFAULT_DEMO_WORKSPACE_ID = DEMO_WORKSPACE_ID
DEMO_EVALUATOR_EMAILS = frozenset({"coordinator@carebridge.com"})
DEMO_EVALUATOR_NAMES = frozenset({"projectmanager"})
ALLOWED_ASYMMETRIC_ALGS = frozenset({"ES256", "ES384", "RS256", "RS384"})
ALLOWED_SYMMETRIC_ALGS = frozenset({"HS256"})

_CURRENT_PRINCIPAL: contextvars.ContextVar[Optional["AuthenticatedPrincipal"]] = contextvars.ContextVar(
    "amber_current_principal",
    default=None,
)


def get_current_principal() -> Optional["AuthenticatedPrincipal"]:
    """Return the cryptographically verified principal bound to the active request context, if any."""
    return _CURRENT_PRINCIPAL.get()


def set_current_principal(
    principal: Optional["AuthenticatedPrincipal"],
) -> contextvars.Token[Optional["AuthenticatedPrincipal"]]:
    return _CURRENT_PRINCIPAL.set(principal)


def reset_current_principal(token: contextvars.Token[Optional["AuthenticatedPrincipal"]]) -> None:
    _CURRENT_PRINCIPAL.reset(token)


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    """Server-verified caller identity + verified organization/workspace memberships & RBAC permissions."""

    user_id: str
    email: str
    full_name: str
    avatar_url: Optional[str]
    auth_provider: Literal["google", "supabase", "demo", "local", "service_token"]
    roles: tuple[str, ...]
    workspace_ids: tuple[str, ...]
    access_status: Literal["active", "onboarding_pending"]
    can_execute_external_actions: bool
    role_title: str = ""
    company: str = ""
    created_at: str = ""
    token_exp: Optional[int] = None
    organization_ids: tuple[str, ...] = ()
    memberships: tuple[dict[str, Any], ...] = ()
    permissions: frozenset[str] = frozenset()
    is_demo_session: bool = False
    demo_sandbox_id: Optional[str] = None
    linked_providers: tuple[str, ...] = ()
    email_verified: bool = False

    def has_workspace_access(self, workspace_id: Optional[str] = None) -> bool:
        if self.access_status != "active" or not self.workspace_ids:
            return False
        if not workspace_id:
            return True
        if "*" in self.workspace_ids:
            return True
        target = workspace_id.strip().upper()
        if self.is_demo_session and target in {w.upper() for w in DEMO_WORKSPACE_IDS}:
            return True
        return any(w.strip().upper() == target for w in self.workspace_ids)

    def has_role(self, *allowed_roles: str) -> bool:
        allowed = {normalize_role(r) for r in allowed_roles if r}
        return any(normalize_role(r) in allowed for r in self.roles)

    def has_permission(self, required: str) -> bool:
        return has_permission(self.permissions, required)

    def find_membership(
        self,
        *,
        organization_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Locate a verified active membership matching requested org/workspace; never returns unauthorized entries."""
        if not self.memberships:
            return None
        req_ws = (workspace_id or "").strip()
        req_org = (organization_id or "").strip()

        if req_ws:
            for m in self.memberships:
                m_ws = str(m.get("workspace_id") or "")
                if m_ws == req_ws or (self.is_demo_session and req_ws in DEMO_WORKSPACE_IDS and m.get("is_demo")):
                    if req_org and str(m.get("organization_id") or "") != req_org:
                        continue
                    return m
            return None

        if req_org:
            for m in self.memberships:
                if str(m.get("organization_id") or "") == req_org:
                    return m
            return None

        return self.memberships[0]

    def resolve_tenant_context(
        self,
        *,
        requested_org_id: Optional[str] = None,
        requested_workspace_id: Optional[str] = None,
        requested_project_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        workflow_id: Optional[str] = None,
    ) -> TenantExecutionContext:
        """Build an immutable TenantExecutionContext validated strictly against verified memberships."""
        if self.access_status != "active" or not self.memberships:
            raise AuthorizationError(
                "Your account is authenticated, but you have not yet joined or created an active workspace.",
                error_code="workspace_access_required",
            )

        membership = self.find_membership(
            organization_id=requested_org_id,
            workspace_id=requested_workspace_id,
        )
        if membership is None:
            raise AuthorizationError(
                "Access denied: requested organization or workspace is not authorized for your account.",
                error_code="cross_tenant_access_denied",
            )

        org_id = str(membership["organization_id"])
        ws_id = str(membership["workspace_id"])
        is_demo = bool(membership.get("is_demo")) or self.is_demo_session
        role = normalize_role(str(membership.get("role") or "viewer"))
        roles = (role,)
        perms = resolve_permissions(roles)

        projects = list(membership.get("projects") or [])
        project_id = ""
        req_proj = (requested_project_id or "").strip()
        if req_proj:
            matched_proj = next(
                (p for p in projects if str(p.get("project_id") or "") == req_proj),
                None,
            )
            if matched_proj is None:
                raise AuthorizationError(
                    f"Access denied: project '{req_proj}' does not belong to your authorized workspace.",
                    error_code="cross_tenant_access_denied",
                )
            project_id = str(matched_proj["project_id"])
        elif projects:
            project_id = str(projects[0]["project_id"])
        elif is_demo:
            project_id = DEMO_PROJECT_ID
        else:
            project_id = f"UNASSIGNED-{ws_id}"

        return TenantExecutionContext(
            authenticated_user_id=self.user_id,
            organization_id=org_id,
            workspace_id=ws_id,
            project_id=project_id,
            verified_roles=roles,
            verified_permissions=perms,
            is_demo_workspace=is_demo,
            demo_sandbox_id=self.demo_sandbox_id if is_demo else None,
            conversation_id=conversation_id,
            workflow_id=workflow_id,
        )

    def to_public_user_dict(self, active_ctx: Optional[TenantExecutionContext] = None) -> dict[str, Any]:
        """Return safe normalized user profile matching frontend AuthUser contract."""
        primary_membership = self.memberships[0] if self.memberships else None
        active_org = active_ctx.organization_id if active_ctx else (primary_membership["organization_id"] if primary_membership else None)
        active_ws = active_ctx.workspace_id if active_ctx else (primary_membership["workspace_id"] if primary_membership else None)
        active_prj = active_ctx.project_id if active_ctx else (
            primary_membership["projects"][0]["project_id"]
            if primary_membership and primary_membership.get("projects")
            else None
        )
        active_roles = list(active_ctx.verified_roles) if active_ctx else list(self.roles)
        active_perms = sorted(active_ctx.verified_permissions) if active_ctx else sorted(self.permissions)
        primary_role = active_roles[0] if active_roles else "viewer"
        return {
            "user_id": self.user_id,
            "full_name": self.full_name,
            "email": self.email,
            "role_title": self.role_title or ROLE_LABELS.get(primary_role, primary_role),
            "company": self.company,
            "created_at": self.created_at,
            "avatar_url": self.avatar_url,
            "auth_provider": self.auth_provider,
            "linked_providers": list(self.linked_providers),
            "has_password_auth": "email" in {p.lower() for p in self.linked_providers} or self.auth_provider in ("demo", "local"),
            "email_verified": self.email_verified,
            "roles": active_roles,
            "permissions": active_perms,
            "organization_ids": list(self.organization_ids),
            "workspace_ids": list(self.workspace_ids),
            "memberships": list(self.memberships),
            "active_organization_id": active_org,
            "active_workspace_id": active_ws,
            "active_project_id": active_prj,
            "is_demo_session": self.is_demo_session,
            "access_status": self.access_status,
            "can_execute_external_actions": self.can_execute_external_actions,
        }


def extract_bearer_token(authorization: Optional[str]) -> str:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return ""


def _looks_like_jwt(token: str) -> bool:
    if not token or token.count(".") != 2:
        return False
    parts = token.split(".")
    return all(len(p) >= 8 for p in parts)


def _parse_iso_utc(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _is_session_expired(created_at: Optional[str], ttl_seconds: int) -> bool:
    dt = _parse_iso_utc(created_at)
    if dt is None:
        return False
    age = (datetime.now(timezone.utc) - dt).total_seconds()
    return age > float(ttl_seconds)


class SupabaseJWTVerifier:
    """Cryptographically verifies Supabase Auth access tokens via JWKS (ES256/RS256) or optional HS256."""

    def __init__(self, cfg: Settings) -> None:
        self._cfg = cfg
        self._lock = threading.RLock()
        self._jwk_client: Optional[PyJWKClient] = None
        self._jwk_url: Optional[str] = None

    @property
    def supabase_url(self) -> Optional[str]:
        return self._cfg.effective_supabase_url

    @property
    def expected_issuer(self) -> Optional[str]:
        base = self.supabase_url
        if not base:
            return None
        return f"{base}/auth/v1"

    def _get_jwk_client(self) -> PyJWKClient:
        base = self.supabase_url
        if not base:
            raise AuthenticationError(
                "Supabase authentication URL is not configured on the backend.",
                error_code="auth_configuration_error",
            )
        jwks_url = f"{base}/auth/v1/.well-known/jwks.json"
        with self._lock:
            if self._jwk_client is None or self._jwk_url != jwks_url:
                self._jwk_client = PyJWKClient(
                    jwks_url,
                    cache_keys=True,
                    lifespan=self._cfg.supabase_jwks_cache_ttl,
                    timeout=5,
                )
                self._jwk_url = jwks_url
            return self._jwk_client

    def verify_access_token(self, token: str) -> dict[str, Any]:
        """Verify JWT signature, alg, iss, aud, exp, and sub. Never trusts unverified claims."""
        if not _looks_like_jwt(token):
            raise AuthenticationError("Invalid authentication token format.", error_code="invalid_token")

        expected_iss = self.expected_issuer
        if not expected_iss:
            raise AuthenticationError(
                "Supabase authentication issuer is not configured on the backend.",
                error_code="auth_configuration_error",
            )
        expected_aud = (self._cfg.supabase_jwt_audience or "authenticated").strip()

        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise AuthenticationError("Invalid authentication token header.", error_code="invalid_token")

        alg = str(header.get("alg") or "").strip()
        if not alg or alg.lower() == "none":
            raise AuthenticationError("Unsupported token signing algorithm.", error_code="invalid_token")

        decode_options = {
            "require": ["sub", "exp", "iss", "aud"],
            "verify_signature": True,
            "verify_exp": True,
            "verify_iss": True,
            "verify_aud": True,
        }

        try:
            if alg in ALLOWED_ASYMMETRIC_ALGS:
                jwk_client = self._get_jwk_client()
                signing_key = jwk_client.get_signing_key_from_jwt(token)
                claims = jwt.decode(
                    token,
                    signing_key.key,
                    algorithms=[alg],
                    audience=expected_aud,
                    issuer=expected_iss,
                    leeway=15,
                    options=decode_options,
                )
            elif alg in ALLOWED_SYMMETRIC_ALGS:
                secret = (self._cfg.supabase_jwt_secret or "").strip()
                if not secret:
                    raise AuthenticationError(
                        "Backend JWT verification requires SUPABASE_JWT_SECRET for HS256 tokens or JWKS asymmetric signing.",
                        error_code="auth_configuration_error",
                    )
                claims = jwt.decode(
                    token,
                    secret,
                    algorithms=[alg],
                    audience=expected_aud,
                    issuer=expected_iss,
                    leeway=15,
                    options=decode_options,
                )
            else:
                raise AuthenticationError("Unsupported authentication token algorithm.", error_code="invalid_token")
        except AuthenticationError:
            raise
        except jwt.ExpiredSignatureError:
            raise AuthenticationError("Your session has expired. Please sign in again.", error_code="token_expired")
        except (
            jwt.InvalidIssuerError,
            jwt.InvalidAudienceError,
            jwt.InvalidSignatureError,
            jwt.DecodeError,
            jwt.InvalidTokenError,
        ):
            raise AuthenticationError("Invalid authentication token.", error_code="invalid_token")
        except jwt.PyJWKClientError as exc:
            log.warning("Supabase JWKS verification failed: %s", sanitize_error_text(exc))
            raise AuthenticationError(
                "Unable to verify authentication signing keys. Please retry shortly.",
                error_code="jwks_unavailable",
            )
        except Exception as exc:
            log.warning("Unexpected JWT verification error: %s", sanitize_error_text(exc))
            raise AuthenticationError("Authentication verification failed.", error_code="invalid_token")

        sub = str(claims.get("sub") or "").strip()
        if not sub:
            raise AuthenticationError("Authentication token is missing user identity.", error_code="invalid_token")
        return dict(claims)


_VERIFIER_LOCK = threading.RLock()
_VERIFIER_CACHE: dict[tuple[Optional[str], bool, str], SupabaseJWTVerifier] = {}


def get_supabase_jwt_verifier(cfg: Settings) -> SupabaseJWTVerifier:
    key = (cfg.effective_supabase_url, bool(cfg.supabase_jwt_secret), cfg.supabase_jwt_audience)
    with _VERIFIER_LOCK:
        v = _VERIFIER_CACHE.get(key)
        if v is None:
            v = SupabaseJWTVerifier(cfg)
            _VERIFIER_CACHE[key] = v
        return v


def _load_profile_row(store: Any, user_id: str) -> dict[str, Any]:
    try:
        conn = store._connect()
    except Exception:
        return {}
    try:
        row = conn.execute(
            "SELECT full_name, email, avatar_url, auth_provider, role_title, company, access_status, created_at "
            "FROM user_profiles WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        return dict(row) if row else {}
    except Exception:
        return {}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def build_principal_from_supabase_claims(
    claims: dict[str, Any],
    store: Any,
    cfg: Optional[Settings] = None,
) -> AuthenticatedPrincipal:
    """Build a verified least-privilege principal from cryptographically validated Supabase JWT claims.

    Explicit Server-Side Demo Workspace Access Policy:
    When `GOOGLE_DEMO_WORKSPACE_ACCESS=true` (default), any cryptographically verified Google/Supabase
    user is granted direct read/analyze access to the Project Alpha demonstration workspace under the
    restricted `google_demo_user` role — preserving their verified individual `user_id` (`sub`), email,
    name, avatar, and isolated per-user conversation history, with zero admin privileges, zero real
    external email dispatch, zero destructive actions, and zero real procurement execution.
    No new database tables or workspace migrations are required.
    """
    user_id = str(claims.get("sub") or "").strip()
    email = str(claims.get("email") or "").strip().lower()
    user_meta = claims.get("user_metadata") if isinstance(claims.get("user_metadata"), dict) else {}
    app_meta = claims.get("app_metadata") if isinstance(claims.get("app_metadata"), dict) else {}

    raw_provider = str(app_meta.get("provider") or "").strip().lower()
    raw_providers = app_meta.get("providers") if isinstance(app_meta.get("providers"), list) else []
    linked_providers = tuple(
        dict.fromkeys(
            [str(p).strip().lower() for p in raw_providers if str(p).strip()]
            + ([raw_provider] if raw_provider else [])
        )
    )
    # Preserve Google origin identity across both Google OAuth and unified Supabase password sign-ins
    auth_provider: Literal["google", "supabase"] = (
        "google" if (raw_provider == "google" or "google" in linked_providers) else "supabase"
    )
    email_verified = bool(
        claims.get("email_verified")
        or user_meta.get("email_verified")
        or claims.get("email_confirmed_at")
        or (raw_provider == "google" and bool(email))
    )

    full_name = str(
        user_meta.get("full_name")
        or user_meta.get("name")
        or (email.split("@")[0] if email else "Amber User")
    ).strip()
    avatar_url = user_meta.get("avatar_url") or user_meta.get("picture")
    avatar_str = str(avatar_url).strip() if isinstance(avatar_url, str) and avatar_url.strip() else None

    allow_demo_workspace = True if cfg is None else bool(cfg.google_demo_workspace_access)
    token_exp = claims.get("exp")
    exp_int = int(token_exp) if isinstance(token_exp, (int, float)) else None

    if allow_demo_workspace:
        role = "google_demo_user"
        perms = resolve_permissions((role,))
        demo_bundle = TenantStore.build_demo_membership_bundle()
        demo_bundle[0]["role"] = role
        demo_bundle[0]["role_label"] = ROLE_LABELS[role]
        demo_bundle[0]["permissions"] = sorted(perms)
        # Deterministic per-user sandbox derived from permanent Supabase UUID `sub` (survives JWT refresh)
        user_sandbox_id = derive_demo_sandbox_id("google-demo-user", user_id)
        return AuthenticatedPrincipal(
            user_id=user_id,
            email=email,
            full_name=full_name,
            avatar_url=avatar_str,
            auth_provider=auth_provider,
            roles=(role,),
            workspace_ids=(DEMO_WORKSPACE_ID, DEMO_PROJECT_ID),
            access_status="active",
            can_execute_external_actions=False,
            role_title=ROLE_LABELS[role],
            company="Project Alpha Demonstration",
            created_at="",
            token_exp=exp_int,
            organization_ids=(DEMO_ORGANIZATION_ID,),
            memberships=tuple(demo_bundle),
            permissions=perms,
            is_demo_session=True,
            demo_sandbox_id=user_sandbox_id,
            linked_providers=linked_providers,
            email_verified=email_verified,
        )

    # Strict fallback when GOOGLE_DEMO_WORKSPACE_ACCESS=false (requires explicit DB workspace membership)
    prof = _load_profile_row(store, user_id)
    if prof.get("full_name"):
        full_name = str(prof["full_name"]).strip()
    if prof.get("avatar_url"):
        avatar_str = str(prof["avatar_url"]).strip()
    memberships = TenantStore(store).list_user_memberships(user_id)
    if memberships:
        roles = normalize_roles([m["role"] for m in memberships])
        perms = resolve_permissions(roles)
        return AuthenticatedPrincipal(
            user_id=user_id,
            email=email,
            full_name=full_name,
            avatar_url=avatar_str,
            auth_provider=auth_provider,
            roles=roles,
            workspace_ids=tuple(dict.fromkeys(str(m["workspace_id"]) for m in memberships)),
            access_status="active",
            can_execute_external_actions=has_permission(perms, "external_email:send"),
            role_title=str(prof.get("role_title") or ""),
            company=str(prof.get("company") or ""),
            created_at=str(prof.get("created_at") or ""),
            token_exp=exp_int,
            organization_ids=tuple(dict.fromkeys(str(m["organization_id"]) for m in memberships)),
            memberships=tuple(memberships),
            permissions=perms,
            is_demo_session=False,
            demo_sandbox_id=None,
            linked_providers=linked_providers,
            email_verified=email_verified,
        )

    return AuthenticatedPrincipal(
        user_id=user_id,
        email=email,
        full_name=full_name,
        avatar_url=avatar_str,
        auth_provider=auth_provider,
        roles=("viewer",),
        workspace_ids=(),
        access_status="onboarding_pending",
        can_execute_external_actions=False,
        role_title="",
        company="",
        created_at="",
        token_exp=exp_int,
        organization_ids=(),
        memberships=(),
        permissions=frozenset(),
        is_demo_session=False,
        demo_sandbox_id=None,
        linked_providers=linked_providers,
        email_verified=email_verified,
    )


def build_principal_from_local_user(
    user: dict[str, Any],
    store: Any,
    cfg: Settings,
    *,
    session_token: str = "",
) -> AuthenticatedPrincipal:
    """Build principal for preserved Demo Evaluator account (isolated sandbox) or locally registered user."""
    user_id = str(user.get("user_id") or "").strip()
    email = str(user.get("email") or "").strip().lower()
    full_name = str(user.get("full_name") or email or "Amber User").strip()
    role_title = str(user.get("role_title") or "").strip()
    company = str(user.get("company") or "").strip()
    created_at = str(user.get("created_at") or "").strip()

    is_demo = email in DEMO_EVALUATOR_EMAILS or full_name.lower() in DEMO_EVALUATOR_NAMES
    if is_demo:
        demo_memberships = tuple(TenantStore.build_demo_membership_bundle())
        demo_perms = resolve_permissions(("demo_evaluator",))
        sandbox_id = derive_demo_sandbox_id(session_token, user_id) if session_token else None
        return AuthenticatedPrincipal(
            user_id=user_id,
            email=email,
            full_name=full_name,
            avatar_url=None,
            auth_provider="demo",
            roles=("demo_evaluator",),
            workspace_ids=(DEMO_WORKSPACE_ID, DEMO_PROJECT_ID),
            access_status="active",
            can_execute_external_actions=bool(cfg.allow_demo_external_actions),
            role_title=role_title or "Demo Evaluator",
            company=company or "Atlas Cloud Infrastructure (Demo)",
            created_at=created_at,
            organization_ids=(DEMO_ORGANIZATION_ID,),
            memberships=demo_memberships,
            permissions=demo_perms,
            is_demo_session=True,
            demo_sandbox_id=sandbox_id,
        )

    # Locally registered accounts also receive restricted demo workspace access when policy is enabled
    if cfg.google_demo_workspace_access:
        role = "google_demo_user"
        perms = resolve_permissions((role,))
        demo_bundle = TenantStore.build_demo_membership_bundle()
        demo_bundle[0]["role"] = role
        demo_bundle[0]["role_label"] = ROLE_LABELS[role]
        demo_bundle[0]["permissions"] = sorted(perms)
        return AuthenticatedPrincipal(
            user_id=user_id,
            email=email,
            full_name=full_name,
            avatar_url=None,
            auth_provider="local",
            roles=(role,),
            workspace_ids=(DEMO_WORKSPACE_ID, DEMO_PROJECT_ID),
            access_status="active",
            can_execute_external_actions=False,
            role_title=role_title or ROLE_LABELS[role],
            company=company or "Project Alpha Demonstration",
            created_at=created_at,
            organization_ids=(DEMO_ORGANIZATION_ID,),
            memberships=tuple(demo_bundle),
            permissions=perms,
            is_demo_session=True,
            demo_sandbox_id=derive_demo_sandbox_id("local-demo-user", user_id),
        )

    memberships = TenantStore(store).list_user_memberships(user_id)
    if memberships:
        roles = normalize_roles([m["role"] for m in memberships])
        perms = resolve_permissions(roles)
        return AuthenticatedPrincipal(
            user_id=user_id,
            email=email,
            full_name=full_name,
            avatar_url=None,
            auth_provider="local",
            roles=roles,
            workspace_ids=tuple(dict.fromkeys(str(m["workspace_id"]) for m in memberships)),
            access_status="active",
            can_execute_external_actions=has_permission(perms, "external_email:send"),
            role_title=role_title or ROLE_LABELS.get(roles[0], roles[0]),
            company=company,
            created_at=created_at,
            organization_ids=tuple(dict.fromkeys(str(m["organization_id"]) for m in memberships)),
            memberships=tuple(memberships),
            permissions=perms,
            is_demo_session=False,
        )

    return AuthenticatedPrincipal(
        user_id=user_id,
        email=email,
        full_name=full_name,
        avatar_url=None,
        auth_provider="local",
        roles=("viewer",),
        workspace_ids=(),
        access_status="onboarding_pending",
        can_execute_external_actions=False,
        role_title=role_title or "Member",
        company=company,
        created_at=created_at,
        organization_ids=(),
        memberships=(),
        permissions=frozenset(),
        is_demo_session=False,
    )


def _lookup_local_session_user(store: Any, token: str, ttl_seconds: int) -> Optional[dict[str, Any]]:
    """Resolve an opaque demo/local session token and enforce server-side TTL expiry."""
    if not token:
        return None
    conn = store._connect()
    try:
        row = conn.execute(
            """
            SELECT u.*, s.created_at AS session_created_at
            FROM user_sessions s
            JOIN users u ON u.user_id = s.user_id
            WHERE s.token = ?
            """,
            (token,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    d = dict(row)
    sess_created = d.pop("session_created_at", None)
    d.pop("password_hash", None)
    if _is_session_expired(sess_created, ttl_seconds):
        try:
            store.delete_user_session(token)
        except Exception:
            pass
        raise AuthenticationError("Your session has expired. Please sign in again.", error_code="session_expired")
    return d


def resolve_principal_from_request(
    request: Request,
    runtime: Any,
    cfg: Settings,
) -> Optional[AuthenticatedPrincipal]:
    """Authenticate an incoming Starlette request from Bearer token or HttpOnly session cookie."""
    cached = getattr(request.state, "principal", None)
    if isinstance(cached, AuthenticatedPrincipal):
        return cached

    store = runtime.orchestrator.store
    bearer = extract_bearer_token(request.headers.get("authorization"))

    if bearer:
        # 1a. Optional dedicated MCP gateway service token (ONLY on /mcp endpoints)
        mcp_token = os.getenv("MCP_AUTH_TOKEN", "").strip()
        if mcp_token and request.url.path.startswith("/mcp"):
            if hmac.compare_digest(bearer.encode("utf-8"), mcp_token.encode("utf-8")):
                demo_memberships = tuple(TenantStore.build_demo_membership_bundle())
                return AuthenticatedPrincipal(
                    user_id="mcp-service-client",
                    email="mcp-gateway@amber.internal",
                    full_name="MCP Service Client",
                    avatar_url=None,
                    auth_provider="service_token",
                    roles=("demo_evaluator",),
                    workspace_ids=(DEMO_WORKSPACE_ID, DEMO_PROJECT_ID),
                    access_status="active",
                    can_execute_external_actions=False,
                    role_title="MCP Gateway Client",
                    organization_ids=(DEMO_ORGANIZATION_ID,),
                    memberships=demo_memberships,
                    permissions=resolve_permissions(("demo_evaluator",)),
                    is_demo_session=True,
                )

        # 1b. Supabase JWT (Google OAuth / Supabase Auth)
        if _looks_like_jwt(bearer):
            verifier = get_supabase_jwt_verifier(cfg)
            claims = verifier.verify_access_token(bearer)
            return build_principal_from_supabase_claims(claims, store, cfg)

        # 1c. Preserved Demo / local opaque session token
        local_user = _lookup_local_session_user(store, bearer, cfg.auth_session_ttl_seconds)
        if not local_user:
            raise AuthenticationError("Invalid or expired session token.", error_code="invalid_token")
        return build_principal_from_local_user(local_user, store, cfg, session_token=bearer)

    # 2. Fallback: HttpOnly demo/local session cookie
    cookie_token = (request.cookies.get(DEMO_SESSION_COOKIE) or "").strip()
    if cookie_token:
        local_user = _lookup_local_session_user(store, cookie_token, cfg.auth_session_ttl_seconds)
        if not local_user:
            raise AuthenticationError("Invalid or expired session cookie.", error_code="invalid_token")
        return build_principal_from_local_user(local_user, store, cfg, session_token=cookie_token)

    return None


def resolve_request_tenant_context(
    request: Request,
    principal: AuthenticatedPrincipal,
) -> TenantExecutionContext:
    """Resolve active tenant context from verified memberships + optional workspace/project selector headers."""
    cached = getattr(request.state, "tenant_context", None)
    if isinstance(cached, TenantExecutionContext):
        return cached
    req_org = request.headers.get("x-amber-org-id") or request.query_params.get("organization_id")
    req_ws = request.headers.get("x-amber-workspace-id") or request.query_params.get("workspace_id")
    req_proj = request.headers.get("x-amber-project-id") or request.query_params.get("project_id")
    return principal.resolve_tenant_context(
        requested_org_id=req_org,
        requested_workspace_id=req_ws,
        requested_project_id=req_proj,
    )


def require_request_principal(
    request: Request,
    runtime: Any,
    cfg: Settings,
    *,
    require_workspace: bool = True,
) -> AuthenticatedPrincipal:
    """Return verified principal for a route handler; raise 401/403 if missing or unauthorized."""
    principal = resolve_principal_from_request(request, runtime, cfg)
    if principal is None:
        raise AuthenticationError("Authentication required.", error_code="authentication_required")
    if require_workspace and not principal.has_workspace_access():
        raise AuthorizationError(
            "Workspace access pending. Create an organization or accept an invitation to continue.",
            error_code="workspace_access_required",
        )
    return principal


def require_verified_user_id(request: Request, runtime: Any, cfg: Settings) -> str:
    """Return strictly server-verified user_id (never trusts X-User-Id or client body user_id)."""
    return require_request_principal(request, runtime, cfg, require_workspace=True).user_id
