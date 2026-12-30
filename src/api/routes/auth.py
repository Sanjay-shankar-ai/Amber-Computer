"""Unified user authentication routes (Supabase Google OAuth JWT + preserved Demo/local sessions)."""
from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from src.api.starlette_router import APIRouter, HTTPException
from src.auth.security import (
    DEMO_SESSION_COOKIE,
    build_principal_from_local_user,
    extract_bearer_token,
    require_request_principal,
)
from src.auth.welcome_email import schedule_welcome_email_if_eligible
from src.config import Settings, get_settings


class RegisterUserRequest(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=120)
    email: str = Field(..., min_length=5, max_length=180)
    password: str = Field(..., min_length=6, max_length=200)
    role_title: str = Field(default="", max_length=100)
    company: str = Field(default="", max_length=120)
    remember_me: bool = Field(default=True)


class LoginUserRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=180)
    password: str = Field(..., min_length=1, max_length=200)
    remember_me: bool = Field(default=True)


class WelcomeEmailRequest(BaseModel):
    account_created_at: Optional[str] = Field(default=None, max_length=64)
    app_origin: Optional[str] = Field(default=None, max_length=256)


def _set_demo_session_cookie(
    response: JSONResponse,
    token: str,
    cfg: Settings,
    *,
    remember_me: bool = True,
) -> JSONResponse:
    cookie_kwargs: dict[str, Any] = {
        "key": DEMO_SESSION_COOKIE,
        "value": token,
        "httponly": True,
        "samesite": "lax",
        "secure": cfg.effective_cookie_secure,
        "path": "/",
    }
    if remember_me:
        cookie_kwargs["max_age"] = cfg.auth_session_ttl_seconds
    response.set_cookie(**cookie_kwargs)
    return response


def build_auth_router(runtime: Any, cfg: Optional[Settings] = None) -> APIRouter:
    """Create /api/auth/* router supporting Supabase Google JWTs and preserved Demo/local sessions."""
    settings = cfg or getattr(runtime, "settings", None) or get_settings()
    router = APIRouter()

    @router.post("/api/auth/register")
    def register_user(req: RegisterUserRequest) -> JSONResponse:
        if "@" not in req.email or "." not in req.email.split("@")[-1]:
            raise HTTPException(status_code=400, detail="Please enter a valid email address.")
        try:
            user = runtime.orchestrator.store.create_user(
                full_name=req.full_name,
                email=req.email,
                password=req.password,
                role_title=req.role_title,
                company=req.company,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        token = runtime.orchestrator.store.create_user_session(user["user_id"])
        # Newly self-registered users default safely to viewer / onboarding_pending (no auto Project Alpha access)
        principal = build_principal_from_local_user(user, runtime.orchestrator.store, settings, session_token=token)
        resp = JSONResponse({"token": token, "user": principal.to_public_user_dict()})
        return _set_demo_session_cookie(resp, token, settings, remember_me=req.remember_me)

    @router.post("/api/auth/login")
    def login_user(req: LoginUserRequest) -> JSONResponse:
        user = runtime.orchestrator.store.authenticate_user(email=req.email, password=req.password)
        if not user and req.email.strip().lower() in ("projectmanager", "coordinator@carebridge.com"):
            runtime.orchestrator.store.ensure_demo_user()
            user = runtime.orchestrator.store.authenticate_user(email=req.email, password=req.password)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid username/email or password.")
        token = runtime.orchestrator.store.create_user_session(user["user_id"])
        principal = build_principal_from_local_user(user, runtime.orchestrator.store, settings, session_token=token)
        resp = JSONResponse({"token": token, "user": principal.to_public_user_dict()})
        return _set_demo_session_cookie(resp, token, settings, remember_me=req.remember_me)

    @router.get("/api/auth/me")
    def current_user(request: Request) -> dict[str, Any]:
        principal = require_request_principal(request, runtime, settings, require_workspace=False)
        active_ctx = getattr(request.state, "tenant_context", None)
        return {"user": principal.to_public_user_dict(active_ctx)}

    @router.post("/api/auth/welcome-email")
    def trigger_welcome_email(request: Request, req: WelcomeEmailRequest) -> JSONResponse:
        """Bounded synchronous first-time welcome email delivery bound to verified Supabase JWT identity.

        Completes SMTP delivery and durable PostgreSQL outcome persistence before returning so
        serverless functions do not terminate delivery prematurely; email failures never fail login.
        """
        principal = require_request_principal(request, runtime, settings, require_workspace=False)
        try:
            result = schedule_welcome_email_if_eligible(
                store=runtime.orchestrator.store,
                cfg=settings,
                principal=principal,
                account_created_at=req.account_created_at,
                app_origin_hint=req.app_origin,
            )
        except Exception:
            result = {"status": "failed", "reason": "welcome_email_error"}
        return JSONResponse(result, status_code=200)

    @router.post("/api/auth/logout")
    def logout_user(request: Request) -> JSONResponse:
        bearer = extract_bearer_token(request.headers.get("authorization"))
        cookie_tok = (request.cookies.get(DEMO_SESSION_COOKIE) or "").strip()
        logged_out = False
        for tok in {t for t in (bearer, cookie_tok) if t and t.count(".") != 2}:
            try:
                if runtime.orchestrator.store.delete_user_session(tok):
                    logged_out = True
            except Exception:
                pass
        resp = JSONResponse({"logged_out": logged_out})
        resp.delete_cookie(DEMO_SESSION_COOKIE, path="/")
        return resp

    return router
