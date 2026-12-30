"""Dual-Provider (Gemini + Groq) Four-Level Intelligent LLM Router:
- Centralized 3-LLM-tier routing (low / medium / high) + Level 0 deterministic fast paths
- Separate per-tier primary & fallback (provider, model) assignments across Gemini and Groq
- Capability-preserving cross-provider fallback (HIGH never silently downgrades to LOW)
- Bounded 1-step adaptive escalation (low -> medium, medium -> high) on structured validation failure
- Task-specific generation parameters (temperature, max_output_tokens, timeout, model-safe reasoning)
- Per-(provider, model) & provider-level quota cooldowns, bounded retries, single-flight deduplication,
  on-disk deterministic cache, and sanitized telemetry recording actual provider/model/usage
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import threading
import time
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from typing import Any, Literal, Optional, Type, TypeVar

from pydantic import BaseModel, ValidationError

from src.config import Settings
from src.llm.cache import DiskResponseCache
from src.llm.pricing import estimate_cost_usd
from src.llm.routing import (
    LLMTier,
    TaskProfile,
    get_task_profile,
    next_escalation_tier,
    normalize_tier,
)
from src.schemas.common import LLMCallTelemetry
from src.storage.action_logger import ActionLogger
from src.storage.db import StateStore

log = logging.getLogger("amber.llm")

T = TypeVar("T", bound=BaseModel)
Tier = Literal["low", "medium", "high", "strong", "cheap"]


class ModelUnavailableError(RuntimeError):
    """Raised on startup if a configured provider model is unavailable to the active API key."""


class StructuredOutputEscalationError(RuntimeError):
    """Raised after Pydantic structured validation fails after repair/fallback -> escalate to human."""

    def __init__(self, schema_name: str, error_detail: str, raw_output: str) -> None:
        super().__init__(f"Structured output validation failed for {schema_name} after repair retry: {error_detail}")
        self.schema_name = schema_name
        self.error_detail = error_detail
        self.raw_output = raw_output[:1200]


def _extract_json_block(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        m = re.search(r"```(?:json)?\s*([\s\S]*?)```", stripped)
        if m:
            return m.group(1).strip()
    first_obj = stripped.find("{")
    first_arr = stripped.find("[")
    starts = [i for i in (first_obj, first_arr) if i != -1]
    if not starts:
        return stripped
    start = min(starts)
    end_char = "}" if stripped[start] == "{" else "]"
    end = stripped.rfind(end_char)
    if end > start:
        return stripped[start : end + 1]
    return stripped


def _is_retryable_status(err_str: str) -> bool:
    low = err_str.lower()
    return any(
        tok in low
        for tok in (
            "429",
            "500",
            "502",
            "503",
            "504",
            "resource_exhausted",
            "unavailable",
            "rate limit",
            "quota",
            "timeout",
            "timed out",
            "overloaded",
            "connection reset",
            "temporarily",
            "empty llm response",
            "interrupted",
            "incomplete",
            "not found",
            "404",
            "decommissioned",
            "deprecated",
            "model_not_found",
        )
    )


def _is_model_unavailable_error(err_str: str) -> bool:
    low = err_str.lower()
    return any(
        tok in low
        for tok in ("404", "not found", "model_not_found", "decommissioned", "deprecated", "does not exist")
    )


def _schema_has_freeform_dict(schema_dict: Any) -> bool:
    """Gemini native response_schema rejects open untyped `object` without `properties` (e.g. dict[str, Any])."""
    if isinstance(schema_dict, dict):
        if schema_dict.get("type") == "object" and "properties" not in schema_dict:
            return True
        if schema_dict.get("additionalProperties") is True:
            return True
        return any(_schema_has_freeform_dict(v) for v in schema_dict.values())
    if isinstance(schema_dict, list):
        return any(_schema_has_freeform_dict(v) for v in schema_dict)
    return False


def _supports_groq_reasoning_effort(model_name: str) -> bool:
    """Only OpenAI GPT-OSS models on Groq accept `reasoning_effort`; Llama models reject it."""
    low = (model_name or "").strip().lower()
    return "gpt-oss" in low


def _supports_gemini_thinking_level(model_name: str) -> bool:
    """Gemini 4 and Gemini 3.5+/3.8 Flash models support `thinking_level` (`low`/`medium`/`high`)."""
    low = (model_name or "").strip().lower()
    return low.startswith(("gemini-4-", "gemini-3.8-", "gemini-3.6-", "gemini-3.5-"))


class BaseLLMClient(ABC):
    """Protocol implemented by LLMRouter (and test doubles in pytest)."""

    @abstractmethod
    def call_structured(
        self,
        *,
        schema: Type[T],
        system_prompt: str,
        user_prompt: str,
        tier: Tier,
        job_id: str,
        node_name: str,
        step_id: Optional[str] = None,
        temperature: Optional[float] = None,
        role: Optional[str] = None,
        max_output_tokens: Optional[int] = None,
        timeout_seconds: Optional[float] = None,
        reasoning_effort: Optional[Literal["low", "medium", "high"]] = None,
        allow_escalation: bool = False,
    ) -> T:
        ...

    @abstractmethod
    def call_text(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        tier: Tier,
        job_id: str,
        node_name: str,
        step_id: Optional[str] = None,
        temperature: Optional[float] = None,
        role: Optional[str] = None,
        max_output_tokens: Optional[int] = None,
        timeout_seconds: Optional[float] = None,
        reasoning_effort: Optional[Literal["low", "medium", "high"]] = None,
    ) -> str:
        ...

    def consume_degradation_penalty(self, job_id: str) -> tuple[float, list[str]]:
        """Return (confidence_penalty, reasons) accumulated for job_id if cross-tier degradation occurred."""
        return 0.0, []

    def extract_pdf_page_multimodal(
        self,
        *,
        image_bytes: bytes,
        document: str = "uploaded.pdf",
        page_num: int = 1,
        prompt: Optional[str] = None,
        job_id: str = "pdf-fallback",
    ) -> str:
        """Optional multimodal PDF page extraction for pages where local pdfplumber fails."""
        return ""


class LLMRouter(BaseLLMClient):
    """Dual-provider (Gemini + Groq) intelligent 4-level router with capability-aware fallback & telemetry."""

    def __init__(
        self,
        settings: Settings,
        store: Optional[StateStore] = None,
        action_logger: Optional[ActionLogger] = None,
        cache: Optional[DiskResponseCache] = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.action_logger = action_logger
        self.cache = cache or DiskResponseCache(
            settings.llm_cache_dir, enabled=settings.llm_cache_enabled
        )
        self._semaphore = threading.BoundedSemaphore(settings.llm_max_concurrency)
        self._client_lock = threading.Lock()
        self._google_client: Any = None
        self._lc_clients: dict[tuple[str, str, float], Any] = {}
        self._degradations: dict[str, list[dict[str, Any]]] = {}
        self._state_lock = threading.Lock()
        self._provider_cooldown_until: dict[str, float] = {}
        self._model_cooldown_until: dict[tuple[str, str], float] = {}
        self._validated_models_by_provider: dict[str, list[str]] = {}
        # Single-flight request coalescing prevents duplicate concurrent upstream API calls
        self._inflight_lock = threading.Lock()
        self._inflight: dict[str, dict[str, Any]] = {}
        self.last_call_metadata: dict[str, Any] = {}

    @staticmethod
    def _is_quota_exhausted(err_s: str) -> bool:
        """True for daily/billing quota exhaustion where short retries cannot succeed."""
        low = err_s.lower()
        return any(
            tok in low
            for tok in (
                "tokens per day",
                "(tpd)",
                "requests per day",
                "(rpd)",
                "per day",
                "daily quota",
                "quota exceeded",
                "insufficient_quota",
                "billing",
            )
        )

    def _set_provider_cooldown(self, provider: str, seconds: float = 90.0) -> None:
        with self._state_lock:
            self._provider_cooldown_until[provider] = max(
                self._provider_cooldown_until.get(provider, 0.0),
                time.monotonic() + seconds,
            )

    def _set_model_cooldown(self, provider: str, model: str, seconds: float = 30.0) -> None:
        with self._state_lock:
            key = (provider, model)
            self._model_cooldown_until[key] = max(
                self._model_cooldown_until.get(key, 0.0),
                time.monotonic() + seconds,
            )

    def _is_route_cooled_down(self, provider: str, model: str) -> bool:
        now = time.monotonic()
        with self._state_lock:
            if self._provider_cooldown_until.get(provider, 0.0) > now:
                return True
            if self._model_cooldown_until.get((provider, model), 0.0) > now:
                return True
            return False

    def route_for_tier(self, tier: Tier) -> tuple[tuple[str, str], tuple[str, str]]:
        """Resolve ((primary_provider, primary_model), (fallback_provider, fallback_model)) for a tier."""
        return self.settings.get_tier_routes(tier)

    def model_for_tier(self, tier: Tier) -> str:
        """Return primary model name for the requested tier (backward-compatible helper)."""
        (prim_prov, prim_model), (fb_prov, fb_model) = self.route_for_tier(tier)
        if self.settings.has_provider_key(prim_prov):
            return prim_model
        if self.settings.has_provider_key(fb_prov):
            return fb_model
        return prim_model

    def _build_candidates_for_tier(self, tier: LLMTier) -> list[tuple[str, str]]:
        """Return ordered capability-equivalent (provider, model) candidates for the requested tier.

        STRICT CAPABILITY INVARIANT:
        - `high` ONLY uses high-tier primary + high-tier fallback (NEVER silently degrades to `low`).
        - `medium` ONLY uses medium-tier primary + medium-tier fallback (NEVER silently degrades to `low`).
        - `low` uses low-tier primary + low-tier fallback.
        """
        primary, fallback = self.settings.get_tier_routes(tier)
        raw: list[tuple[str, str]] = []
        for prov, model in (primary, fallback):
            if prov and model and (prov, model) not in raw and self.settings.has_provider_key(prov):
                raw.append((prov, model))
        if not raw:
            # Fallback to configured default provider if keys are injected only in mock/test environments
            raw.append(primary)
            if fallback != primary:
                raw.append(fallback)
        # Prefer non-cooled-down routes first; retain cooled-down routes only if all routes are cooled down
        ready = [r for r in raw if not self._is_route_cooled_down(r[0], r[1])]
        return ready if ready else raw

    def _sanitize_error(self, msg: str) -> str:
        """Ensure API keys NEVER leak into logs, audit records, or exception messages."""
        out = msg
        for k, tag in (
            (self.settings.google_api_key or "", "[REDACTED_GEMINI_KEY]"),
            (self.settings.groq_api_key or "", "[REDACTED_GROQ_KEY]"),
            (self.settings.openai_api_key or "", "[REDACTED_OPENAI_KEY]"),
            (self.settings.anthropic_api_key or "", "[REDACTED_ANTHROPIC_KEY]"),
            (self.settings.openrouter_api_key or "", "[REDACTED_OPENROUTER_KEY]"),
        ):
            if k and len(k) > 6 and k in out:
                out = out.replace(k, tag)
        # Redact any raw Bearer / gsk_ / AQ. / AIza patterns defensively
        out = re.sub(r"\b(gsk_[A-Za-z0-9_-]{8,}|AQ\.[A-Za-z0-9._-]{10,}|AIza[A-Za-z0-9_-]{10,})\b", "[REDACTED_KEY]", out)
        return out

    def _get_google_client(self) -> Any:
        if self._google_client is not None:
            return self._google_client
        with self._client_lock:
            if self._google_client is None:
                from google import genai
                from google.genai import types

                api_key = self.settings.google_api_key
                if not api_key:
                    raise RuntimeError("GEMINI_API_KEY is not set in environment/.env.")
                retry_opts = (
                    types.HttpRetryOptions(attempts=1)
                    if hasattr(types, "HttpRetryOptions")
                    else None
                )
                http_opts = (
                    types.HttpOptions(timeout=30000, retry_options=retry_opts)
                    if retry_opts is not None
                    else types.HttpOptions(timeout=30000)
                )
                use_vertex = os.getenv("GOOGLE_USE_VERTEXAI", "").lower() in ("1", "true", "yes")
                if use_vertex:
                    self._google_client = genai.Client(vertexai=True, api_key=api_key, http_options=http_opts)
                else:
                    self._google_client = genai.Client(api_key=api_key, http_options=http_opts)
            return self._google_client

    def validate_configured_models(self) -> list[str]:
        """Validate configured tier models across active Gemini & Groq providers on startup."""
        all_available: list[str] = []
        configured_by_provider: dict[str, set[str]] = {"google": set(), "groq": set()}
        for t in ("low", "medium", "high"):
            (pp, pm), (fp, fm) = self.settings.get_tier_routes(t)
            if pp in configured_by_provider:
                configured_by_provider[pp].add(pm)
            if fp in configured_by_provider:
                configured_by_provider[fp].add(fm)

        if self.settings.groq_api_key and configured_by_provider["groq"]:
            if "groq" not in self._validated_models_by_provider:
                req = urllib.request.Request(
                    "https://api.groq.com/openai/v1/models",
                    headers={
                        "Authorization": f"Bearer {self.settings.groq_api_key}",
                        "User-Agent": "amber-client/1.0",
                    },
                )
                try:
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        payload = json.loads(resp.read().decode("utf-8"))
                    avail_groq = sorted(
                        {str(m.get("id", "")) for m in (payload.get("data") or []) if m.get("id")}
                    )
                    self._validated_models_by_provider["groq"] = avail_groq
                    missing = sorted(m for m in configured_by_provider["groq"] if m not in avail_groq)
                    if missing:
                        log.warning("Configured Groq model(s) not listed for active key: %s", missing)
                except Exception as exc:
                    log.warning("Startup Groq model check skipped: %s", self._sanitize_error(str(exc)))
            all_available.extend(self._validated_models_by_provider.get("groq", []))

        if self.settings.google_api_key and configured_by_provider["google"]:
            if "google" not in self._validated_models_by_provider:
                try:
                    client = self._get_google_client()
                    raw_models = list(client.models.list())
                    avail_google = sorted(
                        {
                            str(getattr(m, "name", "")).removeprefix("models/")
                            for m in raw_models
                            if getattr(m, "name", None)
                        }
                    )
                    self._validated_models_by_provider["google"] = avail_google
                    missing = sorted(
                        m for m in configured_by_provider["google"] if m.removeprefix("models/") not in avail_google
                    )
                    if missing:
                        log.warning("Configured Gemini model(s) not listed for active key: %s", missing)
                except Exception as exc:
                    log.warning("Startup Gemini model check skipped: %s", self._sanitize_error(str(exc)))
            all_available.extend(self._validated_models_by_provider.get("google", []))

        return all_available

    def _get_langchain_model(self, provider: str, model_name: str, temperature: float) -> Any:
        cache_key = (provider, model_name, temperature)
        with self._client_lock:
            if cache_key in self._lc_clients:
                return self._lc_clients[cache_key]

            if provider == "openai":
                from langchain_openai import ChatOpenAI

                if not self.settings.openai_api_key:
                    raise RuntimeError("OPENAI_API_KEY is not set in environment/.env.")
                client = ChatOpenAI(
                    model=model_name,
                    api_key=self.settings.openai_api_key,
                    base_url=self.settings.llm_base_url or None,
                    temperature=temperature,
                )
            elif provider == "openrouter":
                from langchain_openai import ChatOpenAI

                if not self.settings.openrouter_api_key:
                    raise RuntimeError("OPENROUTER_API_KEY is not set in environment/.env.")
                client = ChatOpenAI(
                    model=model_name,
                    api_key=self.settings.openrouter_api_key,
                    base_url=self.settings.llm_base_url or "https://openrouter.ai/api/v1",
                    temperature=temperature,
                )
            elif provider == "openai_compatible":
                from langchain_openai import ChatOpenAI

                client = ChatOpenAI(
                    model=model_name,
                    api_key=self.settings.openai_api_key or "not-required",
                    base_url=self.settings.llm_base_url,
                    temperature=temperature,
                )
            elif provider == "anthropic":
                from langchain_anthropic import ChatAnthropic

                if not self.settings.anthropic_api_key:
                    raise RuntimeError("ANTHROPIC_API_KEY is not set in environment/.env.")
                client = ChatAnthropic(
                    model=model_name,
                    api_key=self.settings.anthropic_api_key,
                    temperature=temperature,
                )
            else:
                raise ValueError(f"Unsupported provider: {provider}")

            self._lc_clients[cache_key] = client
            return client

    def _call_groq_single(
        self,
        *,
        model_name: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        json_mode: bool,
        max_output_tokens: int,
        timeout_seconds: float,
        reasoning_effort: Optional[Literal["low", "medium", "high"]] = None,
    ) -> tuple[str, int, int, int]:
        api_key = self.settings.groq_api_key
        if not api_key:
            raise RuntimeError("GROQ_API_KEY is not set in environment/.env.")
        base = (self.settings.llm_base_url or "https://api.groq.com/openai/v1").rstrip("/")
        url = f"{base}/chat/completions"
        payload: dict[str, Any] = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "max_tokens": int(max_output_tokens),
        }
        # Only attach reasoning_effort on models that support it (GPT-OSS); Llama models reject it
        if _supports_groq_reasoning_effort(model_name):
            payload["reasoning_effort"] = reasoning_effort or "low"
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "User-Agent": "amber-client/1.0",
            },
        )
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=max(5.0, float(timeout_seconds))) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="ignore")
            raise RuntimeError(f"Groq HTTP {exc.code}: {self._sanitize_error(err_body[:400])}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"Groq network/timeout error: {self._sanitize_error(str(exc)[:300])}") from exc
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        choices = body.get("choices") or []
        choice0 = choices[0] if choices else {}
        finish_reason = str(choice0.get("finish_reason") or "").lower()
        msg = choice0.get("message") or {}
        text = str(msg.get("content") or "")
        if finish_reason == "length" and json_mode and not text.rstrip().endswith("}"):
            raise RuntimeError("Incomplete truncated JSON response returned by Groq (finish_reason=length).")
        usage = body.get("usage") or {}
        p_tok = int(usage.get("prompt_tokens", 0) or 0)
        c_tok = int(usage.get("completion_tokens", 0) or 0)
        return text, p_tok, c_tok, elapsed_ms

    def _call_google_single(
        self,
        *,
        model_name: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        json_mode: bool,
        response_schema: Optional[Type[BaseModel]],
        max_output_tokens: int,
        reasoning_effort: Optional[Literal["low", "medium", "high"]] = None,
    ) -> tuple[str, int, int, int]:
        from google.genai import types

        client = self._get_google_client()
        cfg_kwargs: dict[str, Any] = {
            "system_instruction": system_prompt,
            "temperature": temperature,
            "max_output_tokens": int(max_output_tokens),
        }
        if json_mode:
            cfg_kwargs["response_mime_type"] = "application/json"
            if response_schema is not None and not _schema_has_freeform_dict(
                response_schema.model_json_schema()
            ):
                cfg_kwargs["response_schema"] = response_schema

        # Apply thinking_level ONLY when both model and installed google-genai SDK support it
        if reasoning_effort and _supports_gemini_thinking_level(model_name):
            tc_cls = getattr(types, "ThinkingConfig", None)
            if tc_cls is not None:
                fields = getattr(tc_cls, "model_fields", {}) or {}
                if "thinking_level" in fields and reasoning_effort in ("low", "medium", "high"):
                    try:
                        cfg_kwargs["thinking_config"] = tc_cls(thinking_level=reasoning_effort)
                    except Exception:
                        pass

        t0 = time.perf_counter()
        resp = client.models.generate_content(
            model=model_name,
            contents=user_prompt,
            config=types.GenerateContentConfig(**cfg_kwargs),
        )
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        text = resp.text or ""
        usage = getattr(resp, "usage_metadata", None)
        p_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
        c_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
        return text, p_tok, c_tok, elapsed_ms

    def _single_provider_call(
        self,
        *,
        provider: str,
        model_name: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        json_mode: bool,
        max_output_tokens: int,
        timeout_seconds: float,
        reasoning_effort: Optional[Literal["low", "medium", "high"]] = None,
        response_schema: Optional[Type[BaseModel]] = None,
    ) -> tuple[str, int, int, int]:
        """Perform one semaphore-bounded live API call and return (text, prompt_toks, comp_toks, latency_ms)."""
        with self._semaphore:
            if provider == "groq":
                return self._call_groq_single(
                    model_name=model_name,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    temperature=temperature,
                    json_mode=json_mode,
                    max_output_tokens=max_output_tokens,
                    timeout_seconds=timeout_seconds,
                    reasoning_effort=reasoning_effort,
                )
            if provider == "google":
                return self._call_google_single(
                    model_name=model_name,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    temperature=temperature,
                    json_mode=json_mode,
                    response_schema=response_schema,
                    max_output_tokens=max_output_tokens,
                    reasoning_effort=reasoning_effort,
                )

            t0 = time.perf_counter()
            from langchain_core.messages import HumanMessage, SystemMessage

            model = self._get_langchain_model(provider, model_name, temperature)
            if json_mode and provider in ("openai", "openrouter", "openai_compatible"):
                model = model.bind(response_format={"type": "json_object"})
            resp = model.invoke([SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)])
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            text = resp.content if isinstance(resp.content, str) else json.dumps(resp.content)
            usage_meta = getattr(resp, "usage_metadata", None) or {}
            p_tok = int(usage_meta.get("input_tokens", 0) or 0)
            c_tok = int(usage_meta.get("output_tokens", 0) or 0)
            if p_tok == 0 and c_tok == 0:
                rm = getattr(resp, "response_metadata", {}) or {}
                tu = rm.get("token_usage") or rm.get("usage") or {}
                p_tok = int(tu.get("prompt_tokens", tu.get("input_tokens", 0)) or 0)
                c_tok = int(tu.get("completion_tokens", tu.get("output_tokens", 0)) or 0)
            return text, p_tok, c_tok, elapsed_ms

    def _call_with_backoff(
        self,
        *,
        provider: str,
        model_name: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        json_mode: bool,
        max_output_tokens: int,
        timeout_seconds: float,
        reasoning_effort: Optional[Literal["low", "medium", "high"]] = None,
        response_schema: Optional[Type[BaseModel]] = None,
    ) -> tuple[str, int, int, int]:
        """Bounded exponential backoff on transient 5xx/timeouts; immediate failover on quota/404."""
        max_retries = min(2, int(self.settings.llm_max_retries))
        last_exc: Optional[Exception] = None
        for attempt in range(max_retries + 1):
            try:
                text, p_tok, c_tok, lat_ms = self._single_provider_call(
                    provider=provider,
                    model_name=model_name,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    temperature=temperature,
                    json_mode=json_mode,
                    max_output_tokens=max_output_tokens,
                    timeout_seconds=timeout_seconds,
                    reasoning_effort=reasoning_effort,
                    response_schema=response_schema,
                )
                if not (text or "").strip():
                    raise RuntimeError("Empty LLM response returned by provider.")
                return text, p_tok, c_tok, lat_ms
            except Exception as exc:
                last_exc = exc
                err_s = self._sanitize_error(str(exc))
                if self._is_quota_exhausted(err_s):
                    self._set_provider_cooldown(provider, 90.0)
                    raise
                if _is_model_unavailable_error(err_s):
                    self._set_model_cooldown(provider, model_name, 300.0)
                    raise
                if "429" in err_s or "rate limit" in err_s.lower() or "resource_exhausted" in err_s.lower():
                    self._set_model_cooldown(provider, model_name, 25.0)
                    # Fail over immediately to equivalent backup provider instead of sleeping on 429
                    raise
                if attempt < max_retries and _is_retryable_status(err_s):
                    delay = min(3.0, (0.5 * (2**attempt)) + random.uniform(0.05, 0.2))
                    time.sleep(delay)
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def _log_routing_event(
        self,
        *,
        job_id: str,
        step_id: Optional[str],
        node_name: str,
        action_type: str,
        status: str,
        payload: dict[str, Any],
    ) -> None:
        """Record sanitized routing/fallback/escalation/failure events to ActionLogger & structured logs."""
        log.info("llm_event action=%s node=%s status=%s meta=%s", action_type, node_name, status, payload)
        if self.action_logger is None:
            return
        try:
            sim_day = 1
            if self.store is not None:
                job = self.store.get_job(job_id)
                if job:
                    sim_day = int(job["current_sim_day"])
            self.action_logger.log(
                job_id=job_id,
                step_id=step_id,
                simulated_day=sim_day,
                actor=f"llm:{node_name}",
                action_type=action_type,
                status=status,
                request={"node": node_name, "tier": payload.get("tier"), "role": payload.get("role")},
                response=payload,
            )
        except Exception:
            pass

    def _record_degradation(
        self,
        *,
        job_id: str,
        step_id: Optional[str],
        node_name: str,
        requested_model: str,
        fallback_model: str,
        reason: str,
        tier: str = "high",
        apply_confidence_penalty: bool = False,
    ) -> None:
        """Record provider fallback visibly; only penalize confidence when capability was actually reduced."""
        penalty = self.settings.llm_degraded_confidence_penalty if apply_confidence_penalty else 0.0
        event = {
            "tier": tier,
            "requested_model": requested_model,
            "fallback_model": fallback_model,
            "confidence_penalty": penalty,
            "reason": self._sanitize_error(reason)[:240],
        }
        if apply_confidence_penalty:
            with self._state_lock:
                self._degradations.setdefault(job_id, []).append(event)

        self._log_routing_event(
            job_id=job_id,
            step_id=step_id,
            node_name=node_name,
            action_type="llm_provider_fallback",
            status="EXECUTED",
            payload=event,
        )

    def consume_degradation_penalty(self, job_id: str) -> tuple[float, list[str]]:
        with self._state_lock:
            events = self._degradations.pop(job_id, [])
        if not events:
            return 0.0, []
        total_penalty = min(0.35, sum(float(e["confidence_penalty"]) for e in events))
        reasons = [
            f"Degraded from {e['requested_model']} to {e['fallback_model']} (-{e['confidence_penalty']:.2f} conf): {e['reason']}"
            for e in events
        ]
        return total_penalty, reasons

    def _invoke_with_cache_and_fallback(
        self,
        *,
        tier: LLMTier,
        role: str,
        job_id: str,
        step_id: Optional[str],
        node_name: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        json_mode: bool,
        max_output_tokens: int,
        timeout_seconds: float,
        reasoning_effort: Optional[Literal["low", "medium", "high"]] = None,
        schema: Optional[Type[BaseModel]] = None,
        skip_cache: bool = False,
    ) -> tuple[str, str, str, int, int, int, bool, Optional[str]]:
        """Execute cached, single-flight-deduplicated call with capability-equivalent provider fallback.

        Returns (text, actual_provider, actual_model, prompt_tokens, completion_tokens, latency_ms, cache_hit, degraded_from_model).
        """
        candidates = self._build_candidates_for_tier(tier)
        primary_provider, primary_model = candidates[0]
        schema_name = schema.__name__ if schema else ""
        cache_key = DiskResponseCache.build_key(
            provider=f"{tier}:{primary_provider}",
            model_name=primary_model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            schema_name=schema_name,
            temperature=temperature,
            json_mode=json_mode,
        )

        # 1. Deterministic on-disk cache lookup
        if not skip_cache:
            cached = self.cache.get(cache_key)
            if cached is not None:
                actual_mod = str(cached.get("actual_model") or primary_model)
                actual_prov = str(cached.get("actual_provider") or primary_provider)
                return (
                    cached["text"],
                    actual_prov,
                    actual_mod,
                    int(cached.get("prompt_tokens", 0)),
                    int(cached.get("completion_tokens", 0)),
                    1,
                    True,
                    None,
                )

        # 2. Race-free single-flight deduplication for concurrent identical in-flight calls
        is_leader = False
        slot: Optional[dict[str, Any]] = None
        if not skip_cache:
            with self._inflight_lock:
                existing_slot = self._inflight.get(cache_key)
                if existing_slot is not None:
                    slot = existing_slot
                else:
                    slot = {"event": threading.Event(), "result": None}
                    self._inflight[cache_key] = slot
                    is_leader = True
            if not is_leader and slot is not None:
                slot["event"].wait(timeout=max(10.0, timeout_seconds + 4.0))
                shared = slot.get("result")
                if shared is not None:
                    s_text, s_prov, s_mod, s_pt, s_ct = shared
                    return s_text, s_prov, s_mod, s_pt, s_ct, 1, True, None

        # 3. Ordered capability-equivalent failover chain (Primary -> Equivalent Backup across Gemini <-> Groq)
        last_exc: Optional[Exception] = None
        first_err_str: Optional[str] = None
        try:
            for idx, (cand_prov, cand_model) in enumerate(candidates):
                try:
                    text, p_tok, c_tok, lat_ms = self._call_with_backoff(
                        provider=cand_prov,
                        model_name=cand_model,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        temperature=temperature,
                        json_mode=json_mode,
                        max_output_tokens=max_output_tokens,
                        timeout_seconds=timeout_seconds,
                        reasoning_effort=reasoning_effort,
                        response_schema=schema if cand_prov == "google" else None,
                    )
                    degraded_from: Optional[str] = None
                    if idx > 0:
                        degraded_from = f"{primary_provider}:{primary_model}"
                        self._record_degradation(
                            job_id=job_id,
                            step_id=step_id,
                            node_name=node_name,
                            requested_model=degraded_from,
                            fallback_model=f"{cand_prov}:{cand_model}",
                            reason=first_err_str or "Primary route unavailable",
                            tier=tier,
                            apply_confidence_penalty=False,  # Equivalent capability backup on same tier
                        )
                    if not skip_cache:
                        self.cache.set(
                            cache_key,
                            text=text,
                            actual_provider=cand_prov,
                            actual_model=cand_model,
                            prompt_tokens=p_tok,
                            completion_tokens=c_tok,
                        )
                    if is_leader and slot is not None:
                        slot["result"] = (text, cand_prov, cand_model, p_tok, c_tok)
                    return text, cand_prov, cand_model, p_tok, c_tok, lat_ms, False, degraded_from
                except Exception as exc:
                    last_exc = exc
                    err_s = self._sanitize_error(str(exc))
                    if first_err_str is None:
                        first_err_str = err_s
                    self._log_routing_event(
                        job_id=job_id,
                        step_id=step_id,
                        node_name=node_name,
                        action_type="llm_provider_error",
                        status="FAILED",
                        payload={
                            "tier": tier,
                            "role": role,
                            "provider": cand_prov,
                            "model": cand_model,
                            "error": err_s[:240],
                            "has_next_fallback": idx + 1 < len(candidates),
                        },
                    )
                    # Try backup provider on retryable/unavailable/auth-or-network errors
                    if idx + 1 < len(candidates):
                        continue
                    raise
            assert last_exc is not None
            raise last_exc
        finally:
            if is_leader and slot is not None:
                with self._inflight_lock:
                    self._inflight.pop(cache_key, None)
                slot["event"].set()

    def _record_telemetry(
        self,
        *,
        job_id: str,
        step_id: Optional[str],
        node_name: str,
        provider: str,
        model_name: str,
        tier: LLMTier,
        role: str,
        prompt_tokens: int,
        completion_tokens: int,
        latency_ms: int,
        cache_hit: bool = False,
        degraded_from_model: Optional[str] = None,
    ) -> None:
        self.last_call_metadata = {
            "provider": provider,
            "model_name": model_name,
            "tier": tier,
            "role": role,
            "node_name": node_name,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "latency_ms": latency_ms,
            "cache_hit": cache_hit,
            "fallback_used": bool(degraded_from_model),
        }
        log.debug(
            "llm_usage tier=%s role=%s provider=%s model=%s in=%d out=%d ms=%d cache=%s fb=%s",
            tier,
            role,
            provider,
            model_name,
            prompt_tokens,
            completion_tokens,
            latency_ms,
            cache_hit,
            bool(degraded_from_model),
        )
        if self.store is None:
            return
        cost = 0.0 if cache_hit else estimate_cost_usd(model_name, prompt_tokens, completion_tokens)
        try:
            self.store.record_llm_run(
                LLMCallTelemetry(
                    job_id=job_id,
                    step_id=step_id,
                    node_name=node_name,
                    provider=provider,
                    model_name=model_name,
                    tier=tier,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    latency_ms=latency_ms,
                    cost_usd=cost,
                    cache_hit=cache_hit,
                    degraded_from_model=degraded_from_model,
                )
            )
        except Exception as exc:
            log.debug("Telemetry write skipped: %s", self._sanitize_error(str(exc)))

    def _resolve_params(
        self,
        *,
        tier: Tier,
        role: Optional[str],
        temperature: Optional[float],
        max_output_tokens: Optional[int],
        timeout_seconds: Optional[float],
        reasoning_effort: Optional[Literal["low", "medium", "high"]],
    ) -> tuple[LLMTier, TaskProfile, float, int, float, Optional[Literal["low", "medium", "high"]]]:
        norm_tier = normalize_tier(tier)
        prof = get_task_profile(role, fallback_tier=norm_tier)
        eff_temp = prof.temperature if temperature is None else float(temperature)
        eff_max_tok = prof.max_output_tokens if max_output_tokens is None else int(max_output_tokens)
        eff_timeout = prof.timeout_seconds if timeout_seconds is None else float(timeout_seconds)
        eff_reason = prof.reasoning_effort if reasoning_effort is None else reasoning_effort
        return norm_tier, prof, eff_temp, eff_max_tok, eff_timeout, eff_reason

    def call_structured(
        self,
        *,
        schema: Type[T],
        system_prompt: str,
        user_prompt: str,
        tier: Tier,
        job_id: str,
        node_name: str,
        step_id: Optional[str] = None,
        temperature: Optional[float] = None,
        role: Optional[str] = None,
        max_output_tokens: Optional[int] = None,
        timeout_seconds: Optional[float] = None,
        reasoning_effort: Optional[Literal["low", "medium", "high"]] = None,
        allow_escalation: bool = False,
    ) -> T:
        norm_tier, prof, eff_temp, eff_max_tok, eff_timeout, eff_reason = self._resolve_params(
            tier=tier,
            role=role,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            timeout_seconds=timeout_seconds,
            reasoning_effort=reasoning_effort,
        )
        # Compact JSON schema (removes whitespace bloat vs indent=2)
        schema_json = json.dumps(schema.model_json_schema(), separators=(",", ":"))
        strict_system = (
            f"{system_prompt}\n\n"
            "OUTPUT CONTRACT:\n"
            "Return ONLY one valid JSON object matching JSON_SCHEMA. No markdown fences, no commentary, no invented facts.\n"
            f"JSON_SCHEMA:{schema_json}"
        )

        last_err: Optional[Exception] = None
        last_candidate = ""
        current_prompt = user_prompt
        active_tier: LLMTier = norm_tier
        escalated_once = False

        for attempt in range(2):
            raw_text, actual_prov, actual_model, p_tok, c_tok, lat_ms, cache_hit, degraded_from = (
                self._invoke_with_cache_and_fallback(
                    tier=active_tier,
                    role=prof.role,
                    job_id=job_id,
                    step_id=step_id,
                    node_name=f"{node_name}{'' if attempt == 0 else '_repair'}",
                    system_prompt=strict_system,
                    user_prompt=current_prompt,
                    temperature=eff_temp,
                    json_mode=True,
                    max_output_tokens=eff_max_tok,
                    timeout_seconds=eff_timeout,
                    reasoning_effort=eff_reason,
                    schema=schema,
                    skip_cache=(attempt > 0),
                )
            )
            self._record_telemetry(
                job_id=job_id,
                step_id=step_id,
                node_name=f"{node_name}{'' if attempt == 0 else '_repair'}",
                provider=actual_prov,
                model_name=actual_model,
                tier=active_tier,
                role=prof.role,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                latency_ms=lat_ms,
                cache_hit=cache_hit,
                degraded_from_model=degraded_from,
            )
            last_candidate = _extract_json_block(raw_text)
            try:
                return schema.model_validate_json(last_candidate)
            except (ValidationError, ValueError) as exc:
                last_err = exc
                # Bounded 1-step adaptive escalation on structured output failure when allowed
                if allow_escalation and not escalated_once:
                    nxt = next_escalation_tier(active_tier)
                    if nxt is not None:
                        self._log_routing_event(
                            job_id=job_id,
                            step_id=step_id,
                            node_name=node_name,
                            action_type="llm_adaptive_escalation",
                            status="EXECUTED",
                            payload={
                                "role": prof.role,
                                "from_tier": active_tier,
                                "to_tier": nxt,
                                "reason": f"Structured validation failed for {schema.__name__}",
                            },
                        )
                        active_tier = nxt
                        escalated_once = True
                        eff_max_tok = max(eff_max_tok, 1600 if nxt == "medium" else 2400)
                current_prompt = (
                    f"{user_prompt}\n\n"
                    f"PREVIOUS OUTPUT FAILED VALIDATION:\n{str(exc)[:600]}\n"
                    f"PREVIOUS OUTPUT:\n{last_candidate[:1500]}\n"
                    "Return a corrected valid JSON object matching JSON_SCHEMA."
                )

        raise StructuredOutputEscalationError(
            schema_name=schema.__name__,
            error_detail=str(last_err),
            raw_output=last_candidate,
        )

    def call_text(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        tier: Tier,
        job_id: str,
        node_name: str,
        step_id: Optional[str] = None,
        temperature: Optional[float] = None,
        role: Optional[str] = None,
        max_output_tokens: Optional[int] = None,
        timeout_seconds: Optional[float] = None,
        reasoning_effort: Optional[Literal["low", "medium", "high"]] = None,
    ) -> str:
        norm_tier, prof, eff_temp, eff_max_tok, eff_timeout, eff_reason = self._resolve_params(
            tier=tier,
            role=role,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            timeout_seconds=timeout_seconds,
            reasoning_effort=reasoning_effort,
        )
        text, actual_prov, actual_model, p_tok, c_tok, lat_ms, cache_hit, degraded_from = (
            self._invoke_with_cache_and_fallback(
                tier=norm_tier,
                role=prof.role,
                job_id=job_id,
                step_id=step_id,
                node_name=node_name,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                temperature=eff_temp,
                json_mode=False,
                max_output_tokens=eff_max_tok,
                timeout_seconds=eff_timeout,
                reasoning_effort=eff_reason,
            )
        )
        self._record_telemetry(
            job_id=job_id,
            step_id=step_id,
            node_name=node_name,
            provider=actual_prov,
            model_name=actual_model,
            tier=norm_tier,
            role=prof.role,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            latency_ms=lat_ms,
            cache_hit=cache_hit,
            degraded_from_model=degraded_from,
        )
        return text.strip()

    def extract_media_multimodal(
        self,
        *,
        media_bytes: bytes,
        mime_type: str,
        filename: str,
        prompt: str,
        job_id: str = "media-ingest",
        node_name: str = "media_multimodal",
    ) -> str:
        """Multimodal Gemini analysis for images (site photos / scanned PDFs) and audio recordings."""
        if not self.settings.google_api_key:
            return ""
        from google.genai import types

        # Prefer lightweight multimodal Gemini model for OCR/transcription (gemini-3.5-flash-lite)
        model_name = (
            self.settings.llm_low_fallback_model
            if self.settings.llm_low_fallback_provider == "google"
            else (
                self.settings.llm_medium_primary_model
                if self.settings.llm_medium_primary_provider == "google"
                else self.settings.cheap_model
            )
        )
        client = self._get_google_client()
        with self._semaphore:
            t0 = time.perf_counter()
            resp = client.models.generate_content(
                model=model_name,
                contents=[
                    types.Part.from_bytes(data=media_bytes, mime_type=mime_type),
                    prompt,
                ],
                config=types.GenerateContentConfig(temperature=0.0, max_output_tokens=2048),
            )
            elapsed_ms = int((time.perf_counter() - t0) * 1000)

        text = (resp.text or "").strip()
        usage = getattr(resp, "usage_metadata", None)
        p_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
        c_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
        self._record_telemetry(
            job_id=job_id,
            step_id=None,
            node_name=node_name,
            provider="google",
            model_name=model_name,
            tier="low",
            role="entity_extraction",
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            latency_ms=elapsed_ms,
            cache_hit=False,
        )
        return text

    def extract_pdf_page_multimodal(
        self,
        *,
        image_bytes: bytes,
        document: str = "uploaded.pdf",
        page_num: int = 1,
        prompt: Optional[str] = None,
        job_id: str = "pdf-fallback",
    ) -> str:
        """Multimodal Gemini PDF/page OCR fallback used ONLY on pages where local pdfplumber fails."""
        eff_prompt = prompt or (
            f"Extract ALL visible text, tables, ratings, model numbers, exclusions, and stamps verbatim "
            f"from page {page_num} of construction document '{document}'. "
            "Do NOT invent any illegible or missing values — write '[ILLEGIBLE]' if unreadable."
        )
        return self.extract_media_multimodal(
            media_bytes=image_bytes,
            mime_type="image/png",
            filename=document,
            prompt=eff_prompt,
            job_id=job_id,
            node_name=f"pdf_multimodal_p{page_num}",
        )
