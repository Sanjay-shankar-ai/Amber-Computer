"""Deterministic, permission-aware follow-up suggestion generator for Amber Computer.

Computes 3 to 5 contextually relevant next questions directly from the completed
ChatQueryResponse, ConversationMemoryState, and verified user permissions without
issuing an extra LLM request or auto-executing any external side effects.
"""
from __future__ import annotations

from typing import AbstractSet, Any, Optional

from src.schemas.chat import ChatQueryResponse, ConversationMemoryState


def _short_label(name: Optional[str], fallback: str = "") -> str:
    txt = str(name or "").strip()
    if not txt:
        return fallback
    return txt[:48].rstrip(" ,;:-")


def generate_follow_up_suggestions(
    resp: ChatQueryResponse,
    memory: Optional[ConversationMemoryState] = None,
    permissions: Optional[AbstractSet[str]] = None,
) -> list[str]:
    """Return 3-5 tailored follow-up suggestions grounded in current response and user permissions."""
    if resp.needs_clarification:
        return []

    if resp.intent == "out_of_scope":
        return [
            "Analyze Project Alpha's most critical schedule delays",
            "Check budget utilization and remaining funds",
            "Generate today's executive project report",
        ]

    if resp.intent == "conversational":
        return []

    perms = frozenset(permissions or ())
    can_prepare_rfq = not perms or "rfq:prepare" in perms
    can_generate_report = not perms or "report:generate" in perms or "report:read" in perms

    suggestions: list[str] = []

    def add(prompt: str) -> None:
        clean = " ".join((prompt or "").split()).strip()
        if not clean:
            return
        if clean.lower() not in {s.lower() for s in suggestions}:
            suggestions.append(clean)

    # Extract active context entities from current response first, then conversation memory
    top_mat_label = ""
    top_vendor_label = ""
    sr = resp.sourcing_result if isinstance(resp.sourcing_result, dict) else None
    ra = resp.risk_assessment if isinstance(resp.risk_assessment, dict) else None
    bc = resp.bid_comparison

    if sr and sr.get("options"):
        c0 = (sr["options"][0] or {}).get("candidate") or {}
        top_vendor_label = _short_label(c0.get("vendor_name"))
        top_mat_label = _short_label(c0.get("product_name") or (sr.get("requirement") or {}).get("product_name"))
    elif bc is not None:
        top_vendor_label = _short_label(bc.recommended_vendor_name)
        top_mat_label = _short_label(bc.package_id)
    elif resp.materials_table:
        m0 = resp.materials_table[0]
        top_mat_label = _short_label(m0.material_name or m0.material_id)
        top_vendor_label = _short_label(m0.vendor_name)
    elif ra and ra.get("prioritized_risks"):
        r0 = ra["prioritized_risks"][0] or {}
        top_mat_label = _short_label(r0.get("title") or r0.get("entity_id"))
    elif memory is not None:
        if memory.recommended_offers:
            o0 = memory.recommended_offers[0] or {}
            top_vendor_label = _short_label(o0.get("vendor_name"))
            top_mat_label = _short_label(o0.get("product_name") or o0.get("material_id"))
        elif memory.active_material_ids:
            top_mat_label = _short_label(memory.active_material_ids[0])
        if not top_vendor_label and memory.active_vendor_names:
            top_vendor_label = _short_label(memory.active_vendor_names[0])

    has_rejected = bool(
        (sr and (sr.get("excluded_candidates") or sr.get("unverified_candidates")))
        or (bc is not None and any((b.spec_flags or b.within_budget is False) for b in (bc.bids or [])))
        or (memory is not None and memory.rejected_alternatives)
    )
    has_prior_decisions = bool(memory is not None and len(memory.decision_history or []) >= 1)
    has_pending_drafts = bool(resp.email_drafts) or bool(memory is not None and memory.pending_approval_ids)

    # 1. Sourcing & Vendor Decision workflows
    if resp.intent in ("product_sourcing", "vendor_decision") or sr or bc is not None:
        if top_vendor_label:
            add(f"Explain why {top_vendor_label} was recommended over the other options")
        if has_rejected:
            add("What alternatives were rejected and why?")
        if can_prepare_rfq and not has_pending_drafts:
            if top_vendor_label:
                add(f"Draft an RFQ email for {top_vendor_label}")
            else:
                add("Draft an RFQ for the recommended supplier")
        add("Evaluate schedule and budget trade-offs across the feasible options")
        if can_generate_report:
            add("Generate a bid comparison management report")

    # 2. Delay Analysis & Risk Assessment workflows
    elif resp.intent == "delay_analysis" or ra is not None:
        if top_mat_label:
            add(f"Compare alternative suppliers for {top_mat_label}")
            add(f"Explain the root cause and critical-path impact of {top_mat_label}")
        else:
            add("Compare alternative suppliers for the most delayed material")
            add("Explain the root cause behind the top schedule delays")
        add("Calculate financial exposure from these schedule delays")
        if can_prepare_rfq and not has_pending_drafts:
            add("Draft follow-up emails for the delayed suppliers")
        if can_generate_report:
            add("Generate an executive management report")

    # 3. Materials & Floor Progress workflows
    elif resp.intent in ("materials_status", "floor_product_question"):
        add("Which pending materials are driving critical-path schedule risk?")
        if top_mat_label:
            add(f"Compare alternative suppliers for {top_mat_label}")
        add("Check budget committed versus remaining allocation")
        if can_generate_report:
            add("Generate today's executive project report")

    # 4. Cost & Budget workflows
    elif resp.intent == "cost_budget":
        add("Which delayed packages carry the highest financial exposure?")
        add("Compare lower-cost compliant vendor alternatives")
        if has_prior_decisions:
            add("Review our previous procurement recommendation against the budget")
        if can_generate_report:
            add("Generate a management report with budget breakdown")

    # 5. Vendor Info & Vendor Follow-Up Email workflows
    elif resp.intent in ("vendor_info", "vendor_followup_email"):
        if top_vendor_label:
            add(f"Compare {top_vendor_label} with alternative compliant suppliers")
            add(f"Show schedule impact of {top_vendor_label}'s pending deliveries")
        else:
            add("Compare vendor reliability and on-time delivery performance")
        if has_prior_decisions:
            add("What was our previous recommendation and approval status?")
        if can_generate_report:
            add("Generate an executive project report")

    # 6. Document Intelligence Memory workflows
    elif resp.intent == "document_memory_question":
        add("Compare the uploaded quotation with our previous vendor recommendation")
        add("Check whether any uploaded specs or prices conflict with the project budget")
        add("List all vendor contacts extracted from uploaded documents")
        if can_prepare_rfq:
            add("Draft an RFQ or clarification email based on the uploaded document")

    # 7. Generated Report workflows
    elif resp.intent == "generate_report" or resp.report_card is not None:
        add("Explain the root causes behind the critical risks in this report")
        add("Compare alternative suppliers for the delayed items flagged in the report")
        add("Show pending approvals and supplier follow-ups requiring review")
        if has_prior_decisions:
            add("Review our previous vendor recommendation")

    # 8. Reminders & Waiting Workflows
    elif resp.intent == "reminders":
        add("Evaluate schedule impact of the pending supplier items")
        if has_prior_decisions:
            add("Review our previous recommendation and outstanding actions")
        add("Compare alternative suppliers for delayed materials")
        if can_generate_report:
            add("Generate an executive management report")

    # 9. General Project Intelligence fallback
    else:
        add("Identify the most critical risks affecting project completion")
        add("Calculate current budget utilization and financial exposure")
        add("Compare alternative suppliers for delayed critical-path items")
        if has_prior_decisions:
            add("Review our previous decision and remaining actions")
        if can_generate_report:
            add("Generate a management report")

    # Include structured_card chips if relevant and room remains
    if resp.structured_card and resp.structured_card.follow_up_chips:
        for chip in resp.structured_card.follow_up_chips:
            if len(suggestions) >= 5:
                break
            add(chip)

    # Ensure strictly 3 to 5 concise suggestions when substantive
    if len(suggestions) < 3:
        for fallback in (
            "Evaluate schedule impact across critical-path items",
            "Calculate financial exposure and budget status",
            "Generate a management report",
        ):
            if len(suggestions) >= 3:
                break
            add(fallback)

    return suggestions[:5]
