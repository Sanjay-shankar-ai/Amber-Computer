"""Dual-provider (Gemini + Groq) 4-level intelligent LLM routing, caching, backoff & telemetry."""
from src.llm.cache import DiskResponseCache
from src.llm.client import (
    BaseLLMClient,
    LLMRouter,
    ModelUnavailableError,
    StructuredOutputEscalationError,
    Tier,
)
from src.llm.pricing import MODEL_PRICING_PER_1M, estimate_cost_usd
from src.llm.routing import (
    LLMTier,
    ModelTier,
    RoutingDecision,
    TASK_PROFILES,
    TaskProfile,
    compact_payload_for_prompt,
    get_task_profile,
    next_escalation_tier,
    normalize_tier,
    select_chat_synthesis_decision,
    select_document_extraction_decision,
    select_planning_decision,
    select_synthesis_decision,
)

__all__ = [
    "BaseLLMClient",
    "DiskResponseCache",
    "LLMRouter",
    "LLMTier",
    "MODEL_PRICING_PER_1M",
    "ModelTier",
    "ModelUnavailableError",
    "RoutingDecision",
    "StructuredOutputEscalationError",
    "TASK_PROFILES",
    "TaskProfile",
    "Tier",
    "compact_payload_for_prompt",
    "estimate_cost_usd",
    "get_task_profile",
    "next_escalation_tier",
    "normalize_tier",
    "select_chat_synthesis_decision",
    "select_document_extraction_decision",
    "select_planning_decision",
    "select_synthesis_decision",
]
