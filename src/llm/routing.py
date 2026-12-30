"""Four-Level Intelligent Model Routing, Task Profiles, Adaptive Escalation & Payload Compaction.

Levels:
  - LEVEL 0 ("deterministic"): Zero LLM — direct DB retrieval, arithmetic, dates, spec checks,
    recorded decision recall, reminders, audit logs, floor updates, deterministic specialist engines.
  - LEVEL 1 ("low"): Lightweight fast model (primary Groq llama-3.1-8b-instant, fallback Gemini
    gemini-3.5-flash-lite) for greetings, intent classification, entity/field extraction, short
    summaries, document metadata, and simple formatting.
  - LEVEL 2 ("medium"): Balanced specialist model (primary Gemini gemini-3.8-flash, fallback Groq
    llama-3.3-70b-versatile) for single-domain analysis, procurement/vendor comparison, document
    interpretation, report narratives, and focused plans.
  - LEVEL 3 ("high"): Advanced reasoning model (primary Gemini gemini-4-hydrogen, fallback Groq
    openai/gpt-oss-120b) for multi-domain investigations, complex dynamic planning, cross-specialist
    conflict resolution, multi-constraint trade-off analysis, dynamic replanning, and complex synthesis.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal, Optional

ModelTier = Literal["deterministic", "low", "medium", "high"]
LLMTier = Literal["low", "medium", "high"]
LegacyOrModelTier = Literal["deterministic", "low", "medium", "high", "strong", "cheap"]


def normalize_tier(tier: str) -> LLMTier:
    """Normalize both new 3-level tiers and legacy strong/cheap aliases cleanly."""
    t = (tier or "low").strip().lower()
    if t in ("high", "strong"):
        return "high"
    if t == "medium":
        return "medium"
    return "low"


def next_escalation_tier(tier: str) -> Optional[LLMTier]:
    """Return the single next higher tier for bounded adaptive escalation, or None if already high."""
    norm = normalize_tier(tier)
    if norm == "low":
        return "medium"
    if norm == "medium":
        return "high"
    return None


@dataclass(frozen=True)
class TaskProfile:
    """Task-specific generation settings applied safely per execution role and model capability."""

    role: str
    tier: LLMTier
    temperature: float
    max_output_tokens: int
    timeout_seconds: float
    reasoning_effort: Optional[Literal["low", "medium", "high"]] = None
    requires_structured: bool = True


TASK_PROFILES: dict[str, TaskProfile] = {
    # LEVEL 1 — Lightweight
    "intent_classification": TaskProfile(
        role="intent_classification",
        tier="low",
        temperature=0.0,
        max_output_tokens=256,
        timeout_seconds=12.0,
        reasoning_effort=None,
        requires_structured=True,
    ),
    "conversational": TaskProfile(
        role="conversational",
        tier="low",
        temperature=0.35,
        max_output_tokens=240,
        timeout_seconds=12.0,
        reasoning_effort=None,
        requires_structured=False,
    ),
    "short_summary": TaskProfile(
        role="short_summary",
        tier="low",
        temperature=0.15,
        max_output_tokens=320,
        timeout_seconds=14.0,
        reasoning_effort=None,
        requires_structured=False,
    ),
    "entity_extraction": TaskProfile(
        role="entity_extraction",
        tier="low",
        temperature=0.0,
        max_output_tokens=600,
        timeout_seconds=14.0,
        reasoning_effort=None,
        requires_structured=True,
    ),
    "document_metadata": TaskProfile(
        role="document_metadata",
        tier="low",
        temperature=0.0,
        max_output_tokens=720,
        timeout_seconds=16.0,
        reasoning_effort=None,
        requires_structured=True,
    ),
    "chat_synthesis_low": TaskProfile(
        role="chat_synthesis_low",
        tier="low",
        temperature=0.15,
        max_output_tokens=640,
        timeout_seconds=14.0,
        reasoning_effort=None,
        requires_structured=True,
    ),
    # LEVEL 2 — Balanced
    "document_interpretation": TaskProfile(
        role="document_interpretation",
        tier="medium",
        temperature=0.05,
        max_output_tokens=1400,
        timeout_seconds=24.0,
        reasoning_effort="low",
        requires_structured=True,
    ),
    "specialist_analysis": TaskProfile(
        role="specialist_analysis",
        tier="medium",
        temperature=0.1,
        max_output_tokens=1400,
        timeout_seconds=22.0,
        reasoning_effort="low",
        requires_structured=True,
    ),
    "procurement_analysis": TaskProfile(
        role="procurement_analysis",
        tier="medium",
        temperature=0.1,
        max_output_tokens=1600,
        timeout_seconds=24.0,
        reasoning_effort="medium",
        requires_structured=True,
    ),
    "report_narrative": TaskProfile(
        role="report_narrative",
        tier="medium",
        temperature=0.1,
        max_output_tokens=1200,
        timeout_seconds=22.0,
        reasoning_effort="low",
        requires_structured=True,
    ),
    "balanced_planning": TaskProfile(
        role="balanced_planning",
        tier="medium",
        temperature=0.1,
        max_output_tokens=1600,
        timeout_seconds=22.0,
        reasoning_effort="low",
        requires_structured=True,
    ),
    "executive_brief": TaskProfile(
        role="executive_brief",
        tier="medium",
        temperature=0.15,
        max_output_tokens=900,
        timeout_seconds=20.0,
        reasoning_effort="low",
        requires_structured=True,
    ),
    "chat_synthesis_medium": TaskProfile(
        role="chat_synthesis_medium",
        tier="medium",
        temperature=0.15,
        max_output_tokens=1400,
        timeout_seconds=22.0,
        reasoning_effort="low",
        requires_structured=True,
    ),
    # LEVEL 3 — Advanced Reasoning
    "dynamic_planning": TaskProfile(
        role="dynamic_planning",
        tier="high",
        temperature=0.1,
        max_output_tokens=2400,
        timeout_seconds=30.0,
        reasoning_effort="medium",
        requires_structured=True,
    ),
    "replanning": TaskProfile(
        role="replanning",
        tier="high",
        temperature=0.1,
        max_output_tokens=2400,
        timeout_seconds=30.0,
        reasoning_effort="medium",
        requires_structured=True,
    ),
    "multi_agent_synthesis": TaskProfile(
        role="multi_agent_synthesis",
        tier="high",
        temperature=0.1,
        max_output_tokens=2600,
        timeout_seconds=32.0,
        reasoning_effort="medium",
        requires_structured=True,
    ),
    "conflict_resolution": TaskProfile(
        role="conflict_resolution",
        tier="high",
        temperature=0.05,
        max_output_tokens=2600,
        timeout_seconds=32.0,
        reasoning_effort="high",
        requires_structured=True,
    ),
    "chat_synthesis_high": TaskProfile(
        role="chat_synthesis_high",
        tier="high",
        temperature=0.15,
        max_output_tokens=2200,
        timeout_seconds=30.0,
        reasoning_effort="medium",
        requires_structured=True,
    ),
}


def get_task_profile(role: Optional[str], fallback_tier: str = "low") -> TaskProfile:
    if role and role in TASK_PROFILES:
        return TASK_PROFILES[role]
    norm = normalize_tier(fallback_tier)
    if norm == "high":
        return TASK_PROFILES["multi_agent_synthesis"]
    if norm == "medium":
        return TASK_PROFILES["specialist_analysis"]
    return TASK_PROFILES["chat_synthesis_low"]


@dataclass(frozen=True)
class RoutingDecision:
    level: Literal[0, 1, 2, 3]
    tier: ModelTier
    role: str
    rationale: str
    profile: Optional[TaskProfile] = None


# Domain signals reused cleanly without an extra LLM classification call
_COMPLEXITY_DOMAIN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("schedule", re.compile(r"\b(schedule|delay|delayed|critical[- ]?path|float|finish\s+on\s+time|timeline|recover)\b", re.IGNORECASE)),
    ("financial", re.compile(r"\b(budget|cost|overrun|headroom|uncommitted|spend|capex|financial|savings|exposure|without\s+increasing)\b", re.IGNORECASE)),
    ("procurement", re.compile(r"\b(vendor|supplier|quotation|quote|bid|rfq|purchase\s+order|retain|replace|switch|expedit|sourcing|alternative)\b", re.IGNORECASE)),
    ("compliance", re.compile(r"\b(approval|submittal|pe\s+stamp|compliance|spec(?:ification)?|certification|seismic|non[- ]?compliant)\b", re.IGNORECASE)),
    ("risk", re.compile(r"\b(risk|risks|mitigat|trade[- ]?off|bottleneck|contradiction|conflict|cascade)\b", re.IGNORECASE)),
)

_HIGH_REASONING_RE = re.compile(
    r"\b(without\s+increasing|budget[- ]?neutral|trade[- ]?offs?|recover\s+(?:the\s+)?(?:project\s+)?schedule|"
    r"recovery\s+(?:strategy|plan|options?)|should\s+we\s+(?:still\s+)?(?:retain|keep|switch|replace|expedite|award|proceed)|"
    r"what\s+if|suppose|conflicting|contradict|re[- ]?evaluat|re[- ]?assess|mitigation\s+strateg|root\s+cause.{0,30}(?:and|impact))\b",
    re.IGNORECASE,
)

_ANALYTICAL_OR_COMPARATIVE_RE = re.compile(
    r"\b(why|compare|comparison|recommend|recommendation|best\s+(?:vendor|option|supplier|balanced)|"
    r"alternative|alternatives|cheaper|faster|mitigat|strategy|explain|analyze|analyse|evaluate|impact|"
    r"should\s+we|how\s+(?:can|could|should|do)\s+we|and\s+also|trade[- ]?off|risk|risks)\b",
    re.IGNORECASE,
)

_DIRECT_LOOKUP_INTENTS = {
    "materials_status",
    "floor_product_question",
    "vendor_info",
    "cost_budget",
    "general_project_question",
}


def count_domain_signals(text: str) -> int:
    low = (text or "").strip()
    if not low:
        return 0
    return sum(1 for _, pat in _COMPLEXITY_DOMAIN_PATTERNS if pat.search(low))


def select_chat_synthesis_decision(
    *,
    query: str,
    intent: str,
    verified_data: dict[str, Any],
    fallback_answer: str,
    conversation_context: Optional[str] = None,
    has_conflicts: bool = False,
    multi_domain: bool = False,
) -> RoutingDecision:
    """Select Level 0 (Deterministic) vs Level 1/2/3 LLM tier based on actual objective complexity."""
    q = (query or "").strip()
    low = q.lower()
    domains = count_domain_signals(q)
    has_high_signal = bool(_HIGH_REASONING_RE.search(q))
    has_analytical = bool(_ANALYTICAL_OR_COMPARATIVE_RE.search(q))
    has_compound_join = bool(re.search(r"\b(and\s+also|as\s+well\s+as|plus|along\s+with)\b", low))
    has_multi_candidates = False
    for k in ("candidates", "matching_products", "vendors", "delayed_deliveries", "mitigation_options"):
        val = verified_data.get(k)
        if isinstance(val, list) and len(val) >= 2:
            has_multi_candidates = True
            break
    if isinstance(verified_data.get("vendor_comparison"), dict):
        if len(verified_data["vendor_comparison"].get("candidates") or []) >= 2:
            has_multi_candidates = True
    if isinstance(verified_data.get("sourcing_result"), dict) or isinstance(verified_data.get("project_risk_assessment"), dict):
        has_multi_candidates = True

    # LEVEL 0 — Deterministic zero-LLM bypass for direct factual lookups where verified answer is already complete
    if (
        fallback_answer.strip()
        and intent in _DIRECT_LOOKUP_INTENTS
        and not has_conflicts
        and not multi_domain
        and not has_high_signal
        and not has_analytical
        and not has_compound_join
        and domains <= 1
    ):
        return RoutingDecision(
            level=0,
            tier="deterministic",
            role="deterministic_lookup",
            rationale=f"Direct single-domain factual lookup ({intent}) fully satisfied by verified deterministic records.",
            profile=None,
        )

    # LEVEL 3 — Advanced reasoning for conflicts, multi-domain trade-offs, or multi-constraint decisions
    if (
        has_conflicts
        or (multi_domain and (has_high_signal or domains >= 2))
        or (domains >= 3)
        or (has_high_signal and (domains >= 2 or has_multi_candidates or bool(conversation_context)))
        or (verified_data.get("project_risk_assessment") is not None and (has_high_signal or domains >= 2))
    ):
        role = "conflict_resolution" if has_conflicts else "chat_synthesis_high"
        return RoutingDecision(
            level=3,
            tier="high",
            role=role,
            rationale=(
                f"Complex multi-domain/trade-off decision synthesis (domains={domains}, "
                f"conflicts={has_conflicts}, multi_domain={multi_domain})."
            ),
            profile=TASK_PROFILES[role],
        )

    # LEVEL 2 — Balanced model for single-specialist analysis, procurement comparisons, delay/doc interpretation
    if (
        intent in ("vendor_decision", "delay_analysis", "product_sourcing", "document_memory_question", "vendor_followup_email")
        or has_multi_candidates
        or domains >= 2
        or has_compound_join
        or (has_analytical and intent in ("cost_budget", "general_project_question"))
    ):
        role = "procurement_analysis" if intent in ("vendor_decision", "product_sourcing") else "chat_synthesis_medium"
        return RoutingDecision(
            level=2,
            tier="medium",
            role=role,
            rationale=f"Single-domain analytical or procurement synthesis ({intent}, domains={domains}).",
            profile=TASK_PROFILES[role],
        )

    # LEVEL 1 — Lightweight model for concise formatting, simple contextual follow-ups, short explanations
    return RoutingDecision(
        level=1,
        tier="low",
        role="chat_synthesis_low",
        rationale=f"Concise formatting or simple explanation ({intent}, domains={domains}).",
        profile=TASK_PROFILES["chat_synthesis_low"],
    )


def select_planning_decision(
    *,
    objective: str,
    constraints: dict[str, Any],
    replan_reason: Optional[str] = None,
    prior_step_count: int = 0,
) -> RoutingDecision:
    """Dynamically select Level 3 (high) vs Level 2 (medium) for LangGraph task decomposition."""
    domains = count_domain_signals(objective)
    req_objs = list(constraints.get("required_objectives") or [])
    has_constraints = any(
        constraints.get(k) is not None
        for k in ("budget_limit_inr", "deadline_date", "delay_gt_days", "max_delivery_days")
    )
    has_high_signal = bool(_HIGH_REASONING_RE.search(objective))

    if replan_reason:
        return RoutingDecision(
            level=3,
            tier="high",
            role="replanning",
            rationale=f"Dynamic replanning triggered ({replan_reason[:80]}).",
            profile=TASK_PROFILES["replanning"],
        )

    if len(req_objs) >= 2 or domains >= 2 or has_high_signal or (has_constraints and prior_step_count > 0):
        return RoutingDecision(
            level=3,
            tier="high",
            role="dynamic_planning",
            rationale=f"Multi-domain/constrained planning (domains={domains}, required_objectives={len(req_objs)}).",
            profile=TASK_PROFILES["dynamic_planning"],
        )

    return RoutingDecision(
        level=2,
        tier="medium",
        role="balanced_planning",
        rationale=f"Focused single-domain task decomposition (domains={domains}).",
        profile=TASK_PROFILES["balanced_planning"],
    )


def select_synthesis_decision(
    *,
    objective: str,
    prior_facts: list[dict[str, Any]],
    conflicts: list[dict[str, Any]],
    required_objectives: list[str],
) -> RoutingDecision:
    """Select Level 3 (high) vs Level 2 (medium) for LangGraph multi-agent synthesis node."""
    specialist_actors = {
        str(pf.get("actor") or "")
        for pf in prior_facts
        if pf.get("step_kind") == "specialist"
    }
    domains = count_domain_signals(objective)
    has_high_signal = bool(_HIGH_REASONING_RE.search(objective))

    if conflicts:
        return RoutingDecision(
            level=3,
            tier="high",
            role="conflict_resolution",
            rationale=f"Cross-specialist contradiction resolution ({len(conflicts)} conflict(s)).",
            profile=TASK_PROFILES["conflict_resolution"],
        )

    if len(specialist_actors) >= 2 or len(required_objectives) >= 2 or domains >= 2 or has_high_signal:
        return RoutingDecision(
            level=3,
            tier="high",
            role="multi_agent_synthesis",
            rationale=(
                f"Multi-agent cross-domain synthesis (specialists={len(specialist_actors)}, "
                f"objectives={len(required_objectives)}, domains={domains})."
            ),
            profile=TASK_PROFILES["multi_agent_synthesis"],
        )

    return RoutingDecision(
        level=2,
        tier="medium",
        role="specialist_analysis",
        rationale=f"Single-domain synthesis ({len(prior_facts)} verified step output(s)).",
        profile=TASK_PROFILES["specialist_analysis"],
    )


def select_document_extraction_decision(
    *,
    filename: str,
    file_type: str,
    page_count: int,
    raw_text: str,
) -> RoutingDecision:
    """Use Level 1 for short metadata/contact sheets and Level 2 for rich multi-page specs/contracts/quotes."""
    low = f"{filename} {raw_text[:1500]}".lower()
    is_complex_doc = (
        page_count >= 2
        or len(raw_text) > 2500
        or any(k in low for k in ("specification", "contract", "exclusion", "clause", "boq", "quotation", "commercial", "seismic", "warranty", "terms"))
    )
    if is_complex_doc:
        return RoutingDecision(
            level=2,
            tier="medium",
            role="document_interpretation",
            rationale=f"Multi-page or technical/commercial document ({file_type}, {page_count}p, {len(raw_text)} chars).",
            profile=TASK_PROFILES["document_interpretation"],
        )
    return RoutingDecision(
        level=1,
        tier="low",
        role="document_metadata",
        rationale=f"Short note/contact sheet extraction ({file_type}, {len(raw_text)} chars).",
        profile=TASK_PROFILES["document_metadata"],
    )


# =============================================================================
# Token Consumption Optimization (Section 9)
# =============================================================================
_PRESERVE_KEYS = {
    "material_id", "vendor_id", "sku_id", "po_number", "approval_id", "delay_id", "submittal_id",
    "floor_id", "package_id", "report_id", "budget_limit_inr", "total_budget_inr", "total_landed_cost_inr",
    "quoted_price_inr", "estimated_landed_cost_inr", "variance_inr", "financial_exposure_inr",
    "required_delivery_date", "target_delivery_date", "estimated_delivery_date", "days_late",
    "mandatory_passed", "failed_constraints", "compliance_status", "root_cause_status",
    "status", "severity", "verdict", "confidence",
}


def _prune_value(val: Any, *, depth: int = 0) -> Any:
    if depth > 6:
        return str(val)[:200] if val is not None else None
    if val is None or val == "" or val == [] or val == {}:
        return None
    if isinstance(val, str):
        compact = " ".join(val.split())
        return compact[:420] + ("..." if len(compact) > 420 else "")
    if isinstance(val, list):
        out_list: list[Any] = []
        seen_sigs: set[str] = set()
        for item in val[:16]:
            pruned = _prune_value(item, depth=depth + 1)
            if pruned is None:
                continue
            sig = json.dumps(pruned, sort_keys=True, separators=(",", ":"), default=str)
            if sig in seen_sigs:
                continue
            seen_sigs.add(sig)
            out_list.append(pruned)
        return out_list or None
    if isinstance(val, dict):
        out_dict: dict[str, Any] = {}
        for k, v in val.items():
            # Drop large raw/redundant blobs while preserving all domain evidence & constraints
            if k in ("raw_text", "pages", "svg", "html", "report_json", "execution_trail"):
                continue
            if k in _PRESERVE_KEYS and v is not None:
                out_dict[k] = v
                continue
            pruned = _prune_value(v, depth=depth + 1)
            if pruned is not None:
                out_dict[k] = pruned
        return out_dict or None
    return val


def compact_payload_for_prompt(data: Any, *, max_chars: int = 6500) -> str:
    """Serialize structured evidence compactly without truncating core constraints or duplicating records."""
    pruned = _prune_value(data)
    text = json.dumps(pruned if pruned is not None else data, separators=(",", ":"), ensure_ascii=False, default=str)
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 24] + "...[truncated_evidence]"
