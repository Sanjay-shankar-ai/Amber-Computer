"""Pure-ASGI authentication, multi-tenant workspace isolation, RBAC enforcement & audit middleware."""
from __future__ import annotations

import re
from typing import Any, Optional

import anyio
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from src.auth.rbac import require_permission
from src.auth.security import (
    DEMO_SESSION_COOKIE,
    reset_current_principal,
    resolve_principal_from_request,
    resolve_request_tenant_context,
    set_current_principal,
)
from src.auth.tenant import (
    TenantExecutionContext,
    reset_current_tenant_context,
    set_current_tenant_context,
)
from src.config import Settings
from src.storage.daily_report_store import verify_report_token
from src.storage.security_audit import record_security_audit
from src.utils.errors import AuthenticationError, AuthorizationError, classify_backend_exception

_PUBLIC_EXACT_PATHS = frozenset(
    {
        "/",
        "/health",
        "/api/health",
        "/api/auth/login",
        "/api/auth/register",
        "/api/auth/logout",
    }
)

_PUBLIC_PREFIXES = ("/static/",)

# Endpoints accessible to authenticated users BEFORE they belong to an active workspace (onboarding flow)
_ONBOARDING_ALLOWED_EXACT = frozenset(
    {
        "/api/auth/me",
        "/api/auth/welcome-email",
        "/api/workspaces/context",
        "/api/organizations",
        "/api/invitations/accept",
    }
)

_SIGNED_DAILY_DOWNLOAD_RE = re.compile(r"^/api/reports/daily/([^/]+)/download$")

# Centralized backend RBAC policy for mutating & sensitive API endpoints (method, path_regex, required_permission)
_ROUTE_PERMISSION_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("POST", re.compile(r"^/api/workspace/reset$"), "workspace:reset"),
    ("POST", re.compile(r"^/api/chat/documents/upload$"), "document:upload"),
    ("DELETE", re.compile(r"^/api/chat/documents/[^/]+$"), "document:delete"),
    ("POST", re.compile(r"^/(?:api/)?chat/approvals/decide$"), "workflow:approve"),
    ("POST", re.compile(r"^/api/chat/sourcing/prepare-rfq$"), "rfq:prepare"),
    ("POST", re.compile(r"^/api/chat/sourcing/prepare-po$"), "po:prepare"),
    ("POST", re.compile(r"^/api/chat/sourcing/confirm-po$"), "po:approve"),
    ("POST", re.compile(r"^/api/sourcing/evaluate$"), "sourcing:evaluate"),
    ("POST", re.compile(r"^/api/sourcing/rfq$"), "rfq:prepare"),
    ("POST", re.compile(r"^/api/sourcing/purchase-order$"), "po:approve"),
    ("POST", re.compile(r"^/api/vendor-mail/rfq$"), "rfq:send"),
    ("POST", re.compile(r"^/api/vendor-mail/approve-payment$"), "payment:approve"),
    ("POST", re.compile(r"^/api/vendor-portal/catalog$"), "vendor:manage"),
    ("PATCH", re.compile(r"^/api/vendor-portal/catalog$"), "vendor:manage"),
    ("POST", re.compile(r"^/api/vendor-portal/quotes$"), "vendor:manage"),
    ("POST", re.compile(r"^/api/vendor-portal/orders/[^/]+/action$"), "vendor:manage"),
    ("POST", re.compile(r"^/api/jobs$"), "workflow:start"),
    ("POST", re.compile(r"^/api/jobs/[^/]+/approvals/[^/]+$"), "workflow:approve"),
    ("POST", re.compile(r"^/api/jobs/[^/]+/(?:advance-day|simulate-restart|resume|events)$"), "workflow:start"),
    ("POST", re.compile(r"^/api/reports/daily/generate$"), "report:generate"),
)


def _is_public_path(path: str) -> bool:
    if path in _PUBLIC_EXACT_PATHS:
        return True
    return any(path.startswith(prefix) for prefix in _PUBLIC_PREFIXES)


def _required_permission_for_route(method: str, path: str) -> Optional[str]:
    m = method.upper()
    for rule_method, pat, perm in _ROUTE_PERMISSION_RULES:
        if rule_method == m and pat.match(path):
            return perm
    return None


def _has_valid_signed_daily_download(request: Request) -> bool:
    if request.method != "GET":
        return False
    m = _SIGNED_DAILY_DOWNLOAD_RE.match(request.url.path)
    if not m:
        return False
    report_id = m.group(1)
    exp_s = request.query_params.get("exp")
    sig = request.query_params.get("sig")
    uid = request.query_params.get("uid")
    if not (exp_s and sig and uid):
        return False
    try:
        return verify_report_token(report_id, uid.strip(), int(exp_s), sig.strip())
    except Exception:
        return False


def _client_ip(request: Request) -> Optional[str]:
    xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if xff:
        return xff
    if request.client:
        return request.client.host
    return None


def _json_error(exc: Exception, *, clear_demo_cookie: bool = False) -> JSONResponse:
    status_code, payload = classify_backend_exception(exc)
    res = JSONResponse(payload, status_code=status_code)
    if clear_demo_cookie:
        res.delete_cookie(DEMO_SESSION_COOKIE, path="/")
    return res


class AmberAuthMiddleware:
    """Pure-ASGI middleware enforcing authentication, multi-tenant workspace binding, and RBAC."""

    def __init__(self, app: ASGIApp, *, runtime: Any, cfg: Settings) -> None:
        self.app = app
        self._runtime = runtime
        self._cfg = cfg

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method") or "GET").upper()
        if method == "OPTIONS":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "/")
        if _is_public_path(path):
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        has_auth_header = bool(request.headers.get("authorization"))
        has_demo_cookie = bool(request.cookies.get(DEMO_SESSION_COOKIE))
        ip = _client_ip(request)

        # Allow cryptographically HMAC-signed daily PDF download URLs when no session header/cookie is supplied
        if not has_auth_header and not has_demo_cookie and _has_valid_signed_daily_download(request):
            scope.setdefault("state", {})["principal"] = None
            scope["state"]["tenant_context"] = None
            await self.app(scope, receive, send)
            return

        try:
            principal = await anyio.to_thread.run_sync(
                resolve_principal_from_request,
                request,
                self._runtime,
                self._cfg,
            )
        except AuthenticationError as exc:
            resp = _json_error(exc, clear_demo_cookie=(has_demo_cookie and not has_auth_header))
            await resp(scope, receive, send)
            return
        except Exception as exc:
            resp = _json_error(exc)
            await resp(scope, receive, send)
            return

        if principal is None:
            resp = _json_error(
                AuthenticationError(
                    "Authentication required. Please sign in to continue.",
                    error_code="authentication_required",
                )
            )
            await resp(scope, receive, send)
            return

        scope.setdefault("state", {})["principal"] = principal
        tenant_ctx: Optional[TenantExecutionContext] = None
        store = self._runtime.orchestrator.store

        # Onboarding-allowed endpoints permit onboarding_pending users (still resolve active tenant if present)
        if path in _ONBOARDING_ALLOWED_EXACT:
            if principal.has_workspace_access():
                try:
                    tenant_ctx = resolve_request_tenant_context(request, principal)
                except AuthorizationError:
                    # Fall back cleanly to first verified membership on /api/auth/me or /api/workspaces/context
                    tenant_ctx = principal.resolve_tenant_context()
            scope["state"]["tenant_context"] = tenant_ctx
            p_tok = set_current_principal(principal)
            t_tok = set_current_tenant_context(tenant_ctx)
            try:
                await self.app(scope, receive, send)
            finally:
                reset_current_tenant_context(t_tok)
                reset_current_principal(p_tok)
            return

        # All other routes require verified active workspace membership & valid tenant scope
        try:
            tenant_ctx = resolve_request_tenant_context(request, principal)
        except AuthorizationError as exc:
            await anyio.to_thread.run_sync(
                lambda: record_security_audit(
                    store,
                    action="authz.denied",
                    outcome="DENIED",
                    actor_user_id=principal.user_id,
                    actor_email=principal.email,
                    actor_roles=principal.roles,
                    organization_id=request.headers.get("x-amber-org-id"),
                    workspace_id=request.headers.get("x-amber-workspace-id"),
                    project_id=request.headers.get("x-amber-project-id"),
                    resource_type="route",
                    resource_id=f"{method} {path}",
                    reason=exc.safe_message,
                    ip_address=ip,
                )
            )
            resp = _json_error(exc)
            await resp(scope, receive, send)
            return

        # Centralized route-level RBAC permission check
        req_perm = _required_permission_for_route(method, path)
        if req_perm:
            try:
                require_permission(
                    tenant_ctx.verified_permissions,
                    req_perm,
                    action_label=f"{method} {path}",
                )
            except AuthorizationError as exc:
                await anyio.to_thread.run_sync(
                    lambda: record_security_audit(
                        store,
                        action="authz.denied",
                        outcome="DENIED",
                        actor_user_id=principal.user_id,
                        actor_email=principal.email,
                        actor_roles=tenant_ctx.verified_roles,
                        organization_id=tenant_ctx.organization_id,
                        workspace_id=tenant_ctx.workspace_id,
                        project_id=tenant_ctx.project_id,
                        resource_type="permission",
                        resource_id=req_perm,
                        reason=exc.safe_message,
                        metadata={"method": method, "path": path},
                        ip_address=ip,
                    )
                )
                resp = _json_error(exc)
                await resp(scope, receive, send)
                return

        scope["state"]["tenant_context"] = tenant_ctx
        p_tok = set_current_principal(principal)
        t_tok = set_current_tenant_context(tenant_ctx)
        try:
            await self.app(scope, receive, send)
        finally:
            reset_current_tenant_context(t_tok)
            reset_current_principal(p_tok)
