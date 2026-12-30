"""Environment-driven configuration for Amber Computer."""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # Provider-agnostic LLM configuration (Dual-provider Gemini + Groq intelligent tiered routing)
    llm_provider: Literal["openai", "anthropic", "google", "groq", "openrouter", "openai_compatible"] = Field(
        default="google", alias="LLM_PROVIDER"
    )
    strong_model: str = Field(
        default="gemini-4-hydrogen",
        validation_alias=AliasChoices("LLM_STRONG_MODEL", "STRONG_MODEL"),
    )
    cheap_model: str = Field(
        default="gemini-3.5-flash-lite",
        validation_alias=AliasChoices("LLM_CHEAP_MODEL", "CHEAP_MODEL"),
    )
    fallback_model: str = Field(
        default="openai/gpt-oss-120b",
        validation_alias=AliasChoices("LLM_FALLBACK_MODEL", "FALLBACK_MODEL"),
    )

    # Four-Level Tiered Model Routing (Level 1 Low, Level 2 Medium, Level 3 High; Level 0 = Deterministic zero-LLM)
    llm_low_primary_provider: Literal["openai", "anthropic", "google", "groq", "openrouter", "openai_compatible"] = Field(
        default="groq", alias="LLM_LOW_PRIMARY_PROVIDER"
    )
    llm_low_primary_model: str = Field(
        default="llama-3.1-8b-instant", alias="LLM_LOW_PRIMARY_MODEL"
    )
    llm_low_fallback_provider: Literal["openai", "anthropic", "google", "groq", "openrouter", "openai_compatible"] = Field(
        default="google", alias="LLM_LOW_FALLBACK_PROVIDER"
    )
    llm_low_fallback_model: str = Field(
        default="gemini-3.5-flash-lite", alias="LLM_LOW_FALLBACK_MODEL"
    )

    llm_medium_primary_provider: Literal["openai", "anthropic", "google", "groq", "openrouter", "openai_compatible"] = Field(
        default="google", alias="LLM_MEDIUM_PRIMARY_PROVIDER"
    )
    llm_medium_primary_model: str = Field(
        default="gemini-3.8-flash", alias="LLM_MEDIUM_PRIMARY_MODEL"
    )
    llm_medium_fallback_provider: Literal["openai", "anthropic", "google", "groq", "openrouter", "openai_compatible"] = Field(
        default="groq", alias="LLM_MEDIUM_FALLBACK_PROVIDER"
    )
    llm_medium_fallback_model: str = Field(
        default="llama-3.3-70b-versatile", alias="LLM_MEDIUM_FALLBACK_MODEL"
    )

    llm_high_primary_provider: Literal["openai", "anthropic", "google", "groq", "openrouter", "openai_compatible"] = Field(
        default="google", alias="LLM_HIGH_PRIMARY_PROVIDER"
    )
    llm_high_primary_model: str = Field(
        default="gemini-4-hydrogen", alias="LLM_HIGH_PRIMARY_MODEL"
    )
    llm_high_fallback_provider: Literal["openai", "anthropic", "google", "groq", "openrouter", "openai_compatible"] = Field(
        default="groq", alias="LLM_HIGH_FALLBACK_PROVIDER"
    )
    llm_high_fallback_model: str = Field(
        default="openai/gpt-oss-120b", alias="LLM_HIGH_FALLBACK_MODEL"
    )

    @field_validator(
        "llm_provider",
        "llm_low_primary_provider",
        "llm_low_fallback_provider",
        "llm_medium_primary_provider",
        "llm_medium_fallback_provider",
        "llm_high_primary_provider",
        "llm_high_fallback_provider",
        mode="before",
    )
    @classmethod
    def _normalize_provider_alias(cls, v: Any) -> Any:
        if isinstance(v, str):
            low = v.strip().lower()
            if low == "gemini":
                return "google"
            return low
        return v

    # API Keys (NEVER logged or committed; keep both Gemini and Groq keys supported)
    google_api_key: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    )
    groq_api_key: Optional[str] = Field(default=None, alias="GROQ_API_KEY")
    openai_api_key: Optional[str] = Field(default=None, alias="OPENAI_API_KEY")
    anthropic_api_key: Optional[str] = Field(default=None, alias="ANTHROPIC_API_KEY")
    openrouter_api_key: Optional[str] = Field(default=None, alias="OPENROUTER_API_KEY")
    llm_base_url: Optional[str] = Field(default=None, alias="LLM_BASE_URL")

    # Rate limits, startup validation, caching & fallback governance (#5C)
    llm_validate_models_on_startup: bool = Field(default=True, alias="LLM_VALIDATE_MODELS_ON_STARTUP")
    llm_cache_enabled: bool = Field(default=True, alias="LLM_CACHE_ENABLED")
    llm_cache_dir: Path = Field(default=Path("./data/llm_cache"), alias="LLM_CACHE_DIR")
    llm_max_concurrency: int = Field(default=3, ge=1, le=32, alias="LLM_MAX_CONCURRENCY")
    llm_max_retries: int = Field(default=3, ge=0, le=8, alias="LLM_MAX_RETRIES")
    llm_degraded_confidence_penalty: float = Field(
        default=0.15, ge=0.0, le=0.5, alias="LLM_DEGRADED_CONFIDENCE_PENALTY"
    )

    # Governance & confidence thresholds
    confidence_threshold: float = Field(default=0.75, ge=0.0, le=1.0, alias="CONFIDENCE_THRESHOLD")
    max_step_retries: int = Field(default=2, ge=0, le=5, alias="MAX_STEP_RETRIES")
    max_chat_messages: int = Field(default=6, ge=2, le=30, alias="MAX_CHAT_MESSAGES")

    # Currency & LLM cost display conversion (INR everywhere; configurable USD->INR rate)
    currency: Literal["INR"] = "INR"
    usd_inr_rate: float = Field(default=84.0, gt=0.0, alias="USD_INR_RATE")

    # Storage & workspace paths (Supabase PostgreSQL 17 ONLY — no local SQLite)
    data_dir: Path = Field(default=Path("./data"), alias="DATA_DIR")
    database_url: Optional[str] = Field(default=None, alias="DATABASE_URL")
    pg_schema: Optional[str] = Field(default=None, alias="PG_SCHEMA")
    pg_connect_timeout: int = Field(default=8, ge=2, le=60, alias="PG_CONNECT_TIMEOUT")
    pg_pool_timeout: float = Field(default=10.0, ge=2.0, le=60.0, alias="PG_POOL_TIMEOUT")
    pg_pool_max_size: Optional[int] = Field(default=None, ge=1, le=32, alias="PG_POOL_MAX_SIZE")
    state_db_path: Path = Field(default=Path("./data/postgres.remote"), alias="STATE_DB_PATH")
    checkpoint_db_path: Path = Field(default=Path("./data/postgres_checkpoints.remote"), alias="CHECKPOINT_DB_PATH")
    action_log_jsonl_path: Path = Field(default=Path("./logs/actions.jsonl"), alias="ACTION_LOG_JSONL_PATH")
    manifests_dir: Path = Field(default=Path("./manifests"), alias="MANIFESTS_DIR")

    @field_validator("database_url", mode="before")
    @classmethod
    def _clean_database_url(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        s = str(v).strip().strip('"').strip("'").strip()
        return s or None

    # Unified Single FastMCP Server transport (port 8100 hosts orchestrator + all 6 specialist agents)
    mcp_transport: Literal["stdio", "http"] = Field(default="stdio", alias="MCP_TRANSPORT")
    amber_mcp_url: str = Field(
        default="http://localhost:8100/mcp", alias="AMBER_MCP_URL"
    )
    spec_compliance_mcp_url: str = Field(
        default="http://localhost:8100/mcp", alias="SPEC_COMPLIANCE_MCP_URL"
    )
    schedule_risk_mcp_url: str = Field(
        default="http://localhost:8100/mcp", alias="SCHEDULE_RISK_MCP_URL"
    )
    bid_leveling_mcp_url: str = Field(
        default="http://localhost:8100/mcp", alias="BID_LEVELING_MCP_URL"
    )
    vendor_comms_mcp_url: str = Field(
        default="http://localhost:8100/mcp", alias="VENDOR_COMMS_MCP_URL"
    )

    # Simulated clock start date (Day 1)
    project_start_date: str = Field(default="2026-08-10", alias="PROJECT_START_DATE")

    # Optional real SMTP email dispatch for procurement (STRICTLY OFF by default — simulated outbox used)
    enable_real_email_send: bool = Field(default=False, alias="ENABLE_REAL_EMAIL_SEND")
    smtp_host: Optional[str] = Field(default=None, alias="SMTP_HOST")
    smtp_port: int = Field(default=587, alias="SMTP_PORT")
    smtp_user: Optional[str] = Field(default=None, alias="SMTP_USER")
    smtp_password: Optional[str] = Field(default=None, alias="SMTP_PASSWORD")
    smtp_from_email: str = Field(default="procurement@ambercomputer.in", alias="SMTP_FROM_EMAIL")

    # Transactional authentication welcome email (isolated from procurement/vendor mail; OFF unless explicitly enabled)
    app_public_url: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("APP_PUBLIC_URL", "NEXT_PUBLIC_APP_URL"),
    )
    welcome_email_enabled: bool = Field(default=False, alias="WELCOME_EMAIL_ENABLED")
    auth_smtp_host: Optional[str] = Field(default=None, alias="AUTH_SMTP_HOST")
    auth_smtp_port: int = Field(default=587, alias="AUTH_SMTP_PORT")
    auth_smtp_user: Optional[str] = Field(default=None, alias="AUTH_SMTP_USER")
    auth_smtp_password: Optional[str] = Field(default=None, alias="AUTH_SMTP_PASSWORD")
    auth_from_email: str = Field(
        default="Amber Computer <no-reply@ambercomputer.in>",
        validation_alias=AliasChoices("AUTH_FROM_EMAIL", "WELCOME_EMAIL_FROM"),
    )
    auth_support_email: str = Field(default="support@ambercomputer.in", alias="AUTH_SUPPORT_EMAIL")
    welcome_email_new_account_max_age_seconds: int = Field(
        default=86400, ge=60, le=604800, alias="WELCOME_EMAIL_NEW_ACCOUNT_MAX_AGE_SECONDS"
    )

    # API settings & CORS (comma-separated origins, or * for dev/open access)
    api_host: str = Field(default="0.0.0.0", alias="API_HOST")
    api_port: int = Field(default=8100, alias="API_PORT")
    cors_origins: str = Field(default="*", alias="CORS_ORIGINS")

    # Supabase Authentication & Session Governance (Google OAuth + preserved Demo Login)
    supabase_url: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("SUPABASE_URL", "NEXT_PUBLIC_SUPABASE_URL"),
    )
    supabase_jwt_secret: Optional[str] = Field(default=None, alias="SUPABASE_JWT_SECRET")
    supabase_jwt_audience: str = Field(default="authenticated", alias="SUPABASE_JWT_AUDIENCE")
    supabase_jwks_cache_ttl: int = Field(default=600, ge=30, le=86400, alias="SUPABASE_JWKS_CACHE_TTL")
    auth_session_ttl_seconds: int = Field(default=604800, ge=300, le=2592000, alias="AUTH_SESSION_TTL_SECONDS")
    auth_cookie_secure: Optional[bool] = Field(default=None, alias="AUTH_COOKIE_SECURE")
    allow_demo_external_actions: bool = Field(default=False, alias="ALLOW_DEMO_EXTERNAL_ACTIONS")
    google_demo_workspace_access: bool = Field(default=True, alias="GOOGLE_DEMO_WORKSPACE_ACCESS")

    @property
    def effective_supabase_url(self) -> Optional[str]:
        """Resolve Supabase project URL from SUPABASE_URL or derive safely from Supabase DATABASE_URL."""
        if self.supabase_url and self.supabase_url.strip():
            return self.supabase_url.strip().rstrip("/")
        dsn = (self.database_url or "").strip()
        if not dsn:
            return None
        import re

        # Session/Transaction Pooler format: postgresql://postgres.<project_ref>:...@...pooler.supabase.com
        m_pooler = re.search(r"://postgres\.([a-z0-9]{12,32}):", dsn, re.IGNORECASE)
        if m_pooler:
            return f"https://{m_pooler.group(1)}.supabase.co"
        # Direct host format: @db.<project_ref>.supabase.co
        m_direct = re.search(r"@db\.([a-z0-9]{12,32})\.supabase\.co", dsn, re.IGNORECASE)
        if m_direct:
            return f"https://{m_direct.group(1)}.supabase.co"
        return None

    def has_provider_key(self, provider: str) -> bool:
        p = (provider or "").strip().lower()
        if p in ("google", "gemini"):
            return bool(self.google_api_key and self.google_api_key.strip())
        if p == "groq":
            return bool(self.groq_api_key and self.groq_api_key.strip())
        if p == "openai":
            return bool(self.openai_api_key and self.openai_api_key.strip())
        if p == "anthropic":
            return bool(self.anthropic_api_key and self.anthropic_api_key.strip())
        if p == "openrouter":
            return bool(self.openrouter_api_key and self.openrouter_api_key.strip())
        if p == "openai_compatible":
            return bool(self.llm_base_url)
        return False

    def get_tier_routes(self, tier: str) -> tuple[tuple[str, str], tuple[str, str]]:
        """Return ((primary_provider, primary_model), (fallback_provider, fallback_model)) for a tier."""
        norm = (tier or "low").strip().lower()
        if norm in ("high", "strong"):
            return (
                (self.llm_high_primary_provider, self.llm_high_primary_model),
                (self.llm_high_fallback_provider, self.llm_high_fallback_model),
            )
        if norm == "medium":
            return (
                (self.llm_medium_primary_provider, self.llm_medium_primary_model),
                (self.llm_medium_fallback_provider, self.llm_medium_fallback_model),
            )
        return (
            (self.llm_low_primary_provider, self.llm_low_primary_model),
            (self.llm_low_fallback_provider, self.llm_low_fallback_model),
        )

    @property
    def effective_cookie_secure(self) -> bool:
        if self.auth_cookie_secure is not None:
            return bool(self.auth_cookie_secure)
        return bool(os.getenv("VERCEL")) or os.getenv("NODE_ENV", "").strip().lower() == "production"

    def resolve_paths(self, root: Optional[Path] = None) -> "Settings":
        base = root or Path(os.getcwd())
        on_vercel = bool(os.getenv("VERCEL"))
        for attr in (
            "data_dir",
            "state_db_path",
            "checkpoint_db_path",
            "action_log_jsonl_path",
            "manifests_dir",
            "llm_cache_dir",
        ):
            val = getattr(self, attr)
            if on_vercel and attr in ("action_log_jsonl_path", "llm_cache_dir") and not val.is_absolute():
                sub = "logs/actions.jsonl" if attr == "action_log_jsonl_path" else "llm_cache"
                setattr(self, attr, Path("/tmp/amber") / sub)
            elif not val.is_absolute():
                setattr(self, attr, (base / val).resolve())
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings().resolve_paths()
