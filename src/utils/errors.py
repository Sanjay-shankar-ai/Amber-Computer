"""Typed backend exceptions, credential redaction, and structured API error classification."""
from __future__ import annotations

import logging
import re
from typing import Any

log = logging.getLogger("amber.errors")

_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(postgres(?:ql)?://[^:\s/]+:)([^@\s]+)(@)", re.IGNORECASE), r"\1***\3"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE), r"\1***"),
    (re.compile(r"\b(eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,})\b"), "***"),
    (re.compile(r"\b(sb_(?:secret|publishable)_[A-Za-z0-9_\-]{12,})\b"), "***"),
    (re.compile(r"\b(AIzaSy[A-Za-z0-9_\-]{12,})\b"), "***"),
    (re.compile(r"\b(gsk_[A-Za-z0-9]{12,})\b"), "***"),
    (re.compile(r"\b(sk-[A-Za-z0-9_\-]{16,})\b"), "***"),
    (re.compile(r"(password\s*=\s*)([^\s;,'\"]+)", re.IGNORECASE), r"\1***"),
]


def sanitize_error_text(text: Any) -> str:
    """Redact DSN passwords, bearer tokens, and provider API keys from any error text."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    cleaned = raw
    for pat, repl in _SECRET_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    return cleaned


class AmberBackendError(RuntimeError):
    """Base structured backend error safe to serialize into JSON error responses."""

    status_code: int = 500
    error_code: str = "internal_error"
    retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str | None = None,
        retryable: bool | None = None,
    ) -> None:
        safe_msg = sanitize_error_text(message)
        super().__init__(safe_msg)
        if status_code is not None:
            self.status_code = int(status_code)
        if error_code is not None:
            self.error_code = error_code
        if retryable is not None:
            self.retryable = bool(retryable)
        self.safe_message = safe_msg


class DatabaseConfigError(AmberBackendError):
    status_code = 500
    error_code = "database_configuration_error"
    retryable = False


class DatabaseTimeoutError(AmberBackendError):
    status_code = 504
    error_code = "database_timeout"
    retryable = True


class DatabaseUnavailableError(AmberBackendError):
    status_code = 503
    error_code = "database_unavailable"
    retryable = True


class MCPUnavailableError(AmberBackendError):
    status_code = 503
    error_code = "mcp_unavailable"
    retryable = True


class LLMProviderError(AmberBackendError):
    status_code = 503
    error_code = "llm_provider_unavailable"
    retryable = True


class AuthenticationError(AmberBackendError):
    status_code = 401
    error_code = "authentication_required"
    retryable = False


class AuthorizationError(AmberBackendError):
    status_code = 403
    error_code = "forbidden"
    retryable = False


def _error_payload(code: str, message: str, *, retryable: bool) -> dict[str, Any]:
    safe_msg = sanitize_error_text(message)
    return {
        "detail": safe_msg,
        "error": {
            "code": code,
            "message": safe_msg,
            "retryable": retryable,
        },
    }


def classify_backend_exception(exc: BaseException) -> tuple[int, dict[str, Any]]:
    """Map database, MCP, LLM, configuration, and unexpected errors into safe structured responses."""
    if isinstance(exc, AmberBackendError):
        return exc.status_code, _error_payload(
            exc.error_code,
            exc.safe_message,
            retryable=exc.retryable,
        )

    exc_type = type(exc).__name__
    exc_mod = getattr(type(exc), "__module__", "") or ""
    raw_lower = sanitize_error_text(exc).lower()

    # 1. PostgreSQL / Psycopg pool & connection errors
    if exc_type == "PoolTimeout" or "pooltimeout" in raw_lower or "couldn't get a connection" in raw_lower:
        return 504, _error_payload(
            "database_timeout",
            "Database connection pool timed out while connecting to Supabase PostgreSQL. Please verify database availability and retry.",
            retryable=True,
        )

    if exc_mod.startswith("psycopg") or any(
        tok in raw_lower
        for tok in (
            "failed to resolve host",
            "getaddrinfo failed",
            "enotfound",
            "tenant/user",
            "connection refused",
            "the connection is closed",
            "consuming input failed",
            "ssl connection has been closed",
            "server closed the connection unexpectedly",
            "too many connections",
            "remaining connection slots",
            "password authentication failed",
        )
    ):
        if "password authentication failed" in raw_lower:
            return 503, _error_payload(
                "database_authentication_error",
                "Database authentication failed. Verify the configured DATABASE_URL credentials.",
                retryable=False,
            )
        if "failed to resolve host" in raw_lower or "getaddrinfo" in raw_lower or "enotfound" in raw_lower or "tenant/user" in raw_lower:
            return 503, _error_payload(
                "database_unavailable",
                "Unable to reach the configured Supabase PostgreSQL database. Verify the project is active and DATABASE_URL uses the IPv4 Session/Transaction Pooler host.",
                retryable=True,
            )
        return 503, _error_payload(
            "database_unavailable",
            "The PostgreSQL database is temporarily unreachable. Please try again shortly.",
            retryable=True,
        )

    # 2. Environment / configuration errors
    if "database_url" in raw_lower and ("required" in raw_lower or "invalid" in raw_lower or "missing" in raw_lower):
        return 500, _error_payload(
            "database_configuration_error",
            "Database configuration is missing or invalid. Check DATABASE_URL in your environment settings.",
            retryable=False,
        )

    if exc_type == "ModelUnavailableError" or (
        "api_key" in raw_lower and ("missing" in raw_lower or "not set" in raw_lower or "invalid" in raw_lower)
    ):
        return 503, _error_payload(
            "llm_configuration_error",
            "Language model provider configuration is unavailable. Verify your LLM provider and API key settings.",
            retryable=False,
        )

    # 3. LLM provider failures
    if exc_type == "StructuredOutputEscalationError" or any(
        tok in raw_lower
        for tok in (
            "resource_exhausted",
            "rate limit",
            "429",
            "groq",
            "gemini",
            "generativelanguage.googleapis.com",
            "api.groq.com",
            "model overloaded",
        )
    ):
        return 503, _error_payload(
            "llm_provider_unavailable",
            "The AI model provider is temporarily unavailable or rate-limited. Please retry in a moment.",
            retryable=True,
        )

    # 4. MCP specialist connectivity errors
    if "mcp" in raw_lower and any(tok in raw_lower for tok in ("connect", "timeout", "unavailable", "refused", "closed")):
        return 503, _error_payload(
            "mcp_unavailable",
            "A specialist MCP service is temporarily unavailable. Please retry shortly.",
            retryable=True,
        )

    # 5. Unexpected backend errors — never leak raw stack traces or credentials
    log.exception("Unhandled backend exception (%s): %s", exc_type, sanitize_error_text(exc))
    return 500, _error_payload(
        "internal_error",
        "An unexpected backend error occurred while processing your request. Please retry or check server logs.",
        retryable=False,
    )
