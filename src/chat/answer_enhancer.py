"""Grounded LLM answer enhancer with 4-level intelligent routing, bounded escalation & guardrails.

Routes each chat synthesis turn dynamically across:
  - LEVEL 0 (Deterministic): Zero LLM when a direct factual lookup is already complete in `fallback_answer`.
  - LEVEL 1 (Low): Lightweight model + lean prompt for simple explanations & concise formatting.
  - LEVEL 2 (Medium): Balanced model for single-domain analysis, procurement comparisons & document interpretation.
  - LEVEL 3 (High): Advanced reasoning model for multi-domain trade-offs, conflicts & complex decisions.

Validates every LLM output against strict currency, jargon, entity-ID, and ungrounded-token checks;
if a lower tier fails guardrails on a non-trivial query, performs at most ONE adaptive tier escalation
reusing the same verified evidence before falling back cleanly to the deterministic answer.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

from src.llm.client import BaseLLMClient
from src.llm.prompt_templates import (
    CHAT_ANSWER_SYSTEM_PROMPT,
    CHAT_SIMPLE_SYSTEM_PROMPT,
    render_chat_answer_user_prompt,
)
from src.llm.routing import (
    next_escalation_tier,
    select_chat_synthesis_decision,
)
from src.reports.validator import find_ungrounded_tokens
from src.schemas.chat import GroundedChatAnswer

log = logging.getLogger("amber.answer_enhancer")

_FORBIDDEN_USD_RE = re.compile(r"\$\s*\d|\bUSD\b", re.IGNORECASE)
_FORBIDDEN_JARGON_RE = re.compile(
    r"\b(idempotency|orchestrator|PostgresSaver|WAITING_HUMAN|YET_TO_BUY|SUBMITTAL_PENDING|IN_TRANSIT)\b"
    r"|(?:\bS\d+\s*(?::|·|-|—)\s*(?:read_|query_|synthesize))",
    re.IGNORECASE,
)
_ENTITY_ID_RE = re.compile(r"\b(?:MAT|VND|FLR|DLY|SUB|ACT|EML|PO)-\d{3,4}(?:-\d{3})?\b|\bFLR-ROOF\b", re.IGNORECASE)


def _passes_guardrails(
    answer: GroundedChatAnswer,
    verified_data: dict[str, Any],
    fallback_answer: str = "",
    fallback_details: Optional[str] = None,
    conversation_context: Optional[str] = None,
) -> bool:
    combined = f"{answer.answer_text}\n{answer.details_text or ''}"
    # 1. Strict INR-only compliance (ZERO '$' or 'USD')
    if _FORBIDDEN_USD_RE.search(combined):
        return False
    # 2. Plain-language rule (no internal software jargon or raw enum codes)
    if _FORBIDDEN_JARGON_RE.search(combined):
        return False
    # 3. Never allow invented entity IDs absent from the verified payload or active conversation context
    allowed_payload = {
        "verified_data": verified_data,
        "fallback_answer": fallback_answer,
        "fallback_details": fallback_details or "",
        "conversation_context": conversation_context or "",
    }
    blob_upper = json.dumps(allowed_payload, default=str).upper()
    for found_id in _ENTITY_ID_RE.findall(combined):
        if found_id.upper() not in blob_upper:
            return False
    # 4. Reject ungrounded INR amounts, percentages, numbers, or dates
    if find_ungrounded_tokens(combined, allowed_data=allowed_payload):
        return False
    return True


def enhance_answer_with_llm(
    *,
    query: str,
    intent: str,
    verified_data: dict[str, Any],
    fallback_answer: str,
    fallback_details: Optional[str] = None,
    product_filter: Optional[str] = None,
    conversation_context: Optional[str] = None,
    llm_client: Optional[BaseLLMClient] = None,
    use_llm: bool = True,
    job_id: str = "CHAT-ALPHA-MAIN",
    has_conflicts: bool = False,
    multi_domain: bool = False,
) -> tuple[str, Optional[str]]:
    """Synthesize a crisp, natural, data-grounded answer using 4-level intelligent routing."""
    if not use_llm or llm_client is None:
        return fallback_answer, fallback_details

    decision = select_chat_synthesis_decision(
        query=query,
        intent=intent,
        verified_data=verified_data,
        fallback_answer=fallback_answer,
        conversation_context=conversation_context,
        has_conflicts=has_conflicts,
        multi_domain=multi_domain,
    )

    # LEVEL 0 — Deterministic zero-LLM bypass for direct factual lookups
    if decision.level == 0 or decision.tier == "deterministic":
        log.debug("answer_enhancer level=0 deterministic bypass intent=%s reason=%s", intent, decision.rationale)
        return fallback_answer, fallback_details

    max_data_chars = 3500 if decision.tier == "low" else (6000 if decision.tier == "medium" else 8000)
    user_prompt = render_chat_answer_user_prompt(
        query=query,
        intent=intent,
        verified_data=verified_data,
        product_filter=product_filter,
        conversation_context=conversation_context,
        max_data_chars=max_data_chars,
    )

    active_tier = decision.tier
    active_role = decision.role
    escalated = False

    for _attempt in range(2):
        sys_prompt = CHAT_SIMPLE_SYSTEM_PROMPT if active_tier == "low" else CHAT_ANSWER_SYSTEM_PROMPT
        try:
            call_kwargs: dict[str, Any] = {
                "schema": GroundedChatAnswer,
                "system_prompt": sys_prompt,
                "user_prompt": user_prompt,
                "tier": active_tier,
                "job_id": job_id,
                "node_name": f"chat_answer_{active_tier}",
                "temperature": 0.15,
            }
            # Pass extended routing kwargs when calling LLMRouter (keeps custom minimal test doubles compatible)
            if hasattr(llm_client, "route_for_tier"):
                call_kwargs["role"] = active_role
                call_kwargs["allow_escalation"] = False
            res = llm_client.call_structured(**call_kwargs)
            if _passes_guardrails(res, verified_data, fallback_answer, fallback_details, conversation_context):
                clean_answer = _normalize_bullets(res.answer_text.strip())
                raw_details = (res.details_text or "").strip()
                clean_details = _normalize_bullets(raw_details) if raw_details else fallback_details
                return (clean_answer or fallback_answer), clean_details

            # Bounded 1-step adaptive escalation on guardrail failure (low->medium or medium->high)
            nxt = next_escalation_tier(active_tier) if not escalated else None
            if nxt is not None and (multi_domain or has_conflicts or decision.level >= 2):
                log.info(
                    "answer_enhancer escalating from=%s to=%s reason=guardrail_check_failed intent=%s",
                    active_tier,
                    nxt,
                    intent,
                )
                active_tier = nxt
                active_role = "chat_synthesis_high" if nxt == "high" else "chat_synthesis_medium"
                escalated = True
                continue
            return fallback_answer, fallback_details
        except Exception:
            return fallback_answer, fallback_details

    return fallback_answer, fallback_details


def _normalize_bullets(text: str) -> str:
    """Ensure inline '- ' bullet lists emitted by an LLM render on crisp separate lines."""
    if not text:
        return text
    return re.sub(r"(?<=[:.)])\s+-\s+(?=[A-Z0-9₹])", "\n- ", text)
