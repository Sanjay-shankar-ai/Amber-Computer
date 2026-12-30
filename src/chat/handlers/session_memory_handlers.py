"""Session job bootstrapping, user-isolated conversation persistence, confirmation send,
conversational replies, and active briefing reminder handlers."""
from __future__ import annotations

import re
import time
import uuid
from typing import Any, Optional

from src.auth.tenant import get_current_tenant_context
from src.chat.answer_enhancer import enhance_answer_with_llm
from src.chat.budget_monitor import format_budget_reminder_summary
from src.chat.followups import generate_follow_up_suggestions
from src.chat.memory_manager import persist_turn_memory
from src.project.service import confidence_word
from src.schemas.chat import (
    BatchApprovalRequest,
    ChatQueryRequest,
    ChatQueryResponse,
    SingleApprovalDecision,
)
from src.schemas.common import ConfidenceAssessment, SourceCitation
from src.storage.pg_workspace import ws_read_json
from src.tools.ground_truth import GroundTruthVerifier
from src.tools.vendor_mail import build_briefing_reminders
from src.utils.formatting import format_indian_date, format_inr


_DECISION_RECALL_RE = re.compile(
    r"(?:"
    r"\bwhy\s+did\s+(?:we|you)\s+(?:select|choose|pick|recommend)\b|"
    r"\bexplain\s+why\s+.{0,45}\s+was\s+(?:selected|chosen|recommended)\b|"
    r"\bwhat\s+was\s+(?:our|the|your)\s+(?:previous|prior|earlier|original|last)\s+(?:recommendation|decision|choice|selection)\b|"
    r"\breview\s+(?:the\s+|our\s+)?(?:previous|prior|last)\s+(?:decision|recommendation)\b|"
    r"\bwhat\s+alternatives?\s+did\s+(?:we|you)\s+(?:reject|exclude|rule\s+out)\b|"
    r"\bwhat\s+alternatives?\s+were\s+(?:rejected|excluded)\b|"
    r"\bwhy\s+were\s+(?:the\s+)?(?:other\s+)?(?:vendors?|suppliers?|alternatives?|options?)\s+(?:rejected|excluded)\b|"
    r"\bhas\s+(?:the\s+|our\s+)?(?:original|previous|prior)\s+recommendation\s+changed\b|"
    r"\bwhat\s+(?:was|were)\s+(?:our\s+)?(?:original\s+objective|outstanding\s+actions?|approval\s+status)\b"
    r")",
    re.IGNORECASE,
)

# Queries requiring fresh evidence retrieval, quotation reassessment, recalculation, or new decisions
# must NEVER terminate at historical decision recall — they must proceed to live analysis enriched by memory.
_REQUIRES_FRESH_INVESTIGATION_RE = re.compile(
    r"\b(?:"
    r"based\s+on\s+(?:the\s+)?(?:latest|new|updated|revised|uploaded|current)|"
    r"(?:new|latest|updated|revised|uploaded)\s+(?:quotation|quote|bid|offer|price|email|reply|document|schedule)|"
    r"should\s+we\s+(?:still\s+)?(?:retain|keep|switch|change|award|select|replace|proceed)|"
    r"still\s+(?:retain|keep|recommend|valid|feasible)|"
    r"re[- ]?evaluat|re[- ]?assess|recalculat|replan|compare\s+.{0,35}\b(?:new|latest|updated|uploaded)\b|"
    r"impact\s+on\s+(?:schedule|budget|cost|completion|critical\s+path)|"
    r"without\s+increasing|recover\s+(?:the\s+)?schedule|"
    r"(?:draft|send|issue|create|prepare|approve)\s+(?:an?\s+)?(?:rfq|email|po|purchase\s+order|report)"
    r")\b",
    re.IGNORECASE,
)


class SessionMemoryHandlersMixin:
    def _ensure_session_job(self, session_id: str) -> dict[str, Any]:
        cached = self._job_cache.get(session_id)
        if cached and (time.monotonic() - cached[0]) < 15.0:
            return cached[1]
        job = self.store.get_job(session_id)
        if not job:
            as_of = "2026-08-10"
            proj = ws_read_json(self.data_dir, "project.json", {}) or {}
            as_of = str(proj.get("baseline_as_of_date") or as_of)
            job = self.store.create_job(
                job_id=session_id,
                objective="Query-driven Project Alpha procurement workspace",
                as_of_date=as_of,
                confidence_threshold=self.confidence_threshold,
                sim_day=1,
            )
        self._job_cache[session_id] = (time.monotonic(), job)
        return job

    def _load_vendor_contacts(self, session_id: Optional[str] = None) -> dict[str, dict[str, Any]]:
        raw = ws_read_json(self.data_dir, "vendors.json", []) or []
        by_id = {v["vendor_id"]: dict(v) for v in raw}
        if session_id:
            for mc in self.store.list_vendor_contacts_memory(session_id):
                vid = mc.get("vendor_id")
                if vid and vid in by_id:
                    if not by_id[vid].get("email") and mc.get("email"):
                        by_id[vid]["email"] = mc["email"]
                    if not by_id[vid].get("phone") and mc.get("phone"):
                        by_id[vid]["phone"] = mc["phone"]
                    if not by_id[vid].get("contact_name") and mc.get("contact_person"):
                        by_id[vid]["contact_name"] = mc["contact_person"]
        return by_id

    def _load_materials_raw(self) -> dict[str, dict[str, Any]]:
        raw = ws_read_json(self.data_dir, "materials_bom.json", []) or []
        return {m["material_id"]: m for m in raw}

    def _auto_title(self, query: str) -> str:
        clean = " ".join(query.strip().split())
        if len(clean) <= 44:
            return clean
        return clean[:41].rstrip(" .,?!") + "..."

    def _verify_response_provenance(self, resp: ChatQueryResponse) -> ChatQueryResponse:
        if not resp.citations:
            return resp
        if not hasattr(self, "_gt_verifier"):
            self._gt_verifier = GroundTruthVerifier(self.data_dir)
        verified_cites, failures = self._gt_verifier.verify_citations(resp.citations)
        resp.citations = verified_cites
        if failures:
            resp.needs_human_review = True
            resp.confidence.requires_human_handoff = True
            resp.confidence.score = min(float(resp.confidence.score), 0.72)
            resp.confidence_label = confidence_word(resp.confidence.score)
            note = f"Citation verification flagged {len(failures)} unverified reference(s) for review."
            if resp.confidence.rationale:
                if note not in resp.confidence.rationale:
                    resp.confidence.rationale = f"{resp.confidence.rationale} {note}"
            else:
                resp.confidence.rationale = note
        return resp

    def _persist_turn(
        self,
        req: ChatQueryRequest,
        resp: ChatQueryResponse,
        *,
        resolved_ctx: Optional[Any] = None,
    ) -> ChatQueryResponse:
        from src.chat.stream_context import emit_stream_event

        emit_stream_event(
            "partial",
            {
                "answer_text": resp.answer_text,
                "risk_assessment": getattr(resp, "risk_assessment", None),
                "vendor_ranking": getattr(resp, "vendor_ranking", None),
                "cost_summary": getattr(resp, "cost_summary", None),
                "sourcing_result": getattr(resp, "sourcing_result", None),
            },
        )
        resp = self._verify_response_provenance(resp)
        if not resp.follow_up_suggestions:
            tenant_ctx = get_current_tenant_context()
            perms = tenant_ctx.verified_permissions if tenant_ctx is not None else None
            mem_obj = resolved_ctx.memory if resolved_ctx is not None else None
            resp.follow_up_suggestions = generate_follow_up_suggestions(
                resp,
                memory=mem_obj,
                permissions=perms,
            )
        if not req.conversation_id:
            return resp
        cid = req.conversation_id
        uid = (req.user_id or "guest").strip() or "guest"
        conv = self.store.get_conversation(cid, user_id=uid)
        if not conv:
            other = self.store.get_conversation(cid)
            if other is not None:
                raise PermissionError(f"Conversation '{cid}' belongs to a different user.")
            conv = self.store.create_conversation(
                cid,
                session_id=resp.session_id,
                title=self._auto_title(req.query),
                user_id=uid,
            )
        elif conv.get("title") in ("New conversation", "New chat", ""):
            self.store.rename_conversation(cid, self._auto_title(req.query), user_id=uid)
        resp.conversation_id = cid
        self.store.append_messages_batch(
            cid,
            [
                (f"MSG-U-{uuid.uuid4().hex[:8].upper()}", "user", req.query, None),
                (f"MSG-A-{uuid.uuid4().hex[:8].upper()}", "assistant", resp.answer_text, resp.model_dump()),
            ],
        )
        if resolved_ctx is not None:
            last_meta = getattr(self.llm, "last_call_metadata", None) if self.llm is not None else None
            llm_settings = getattr(self.llm, "settings", None) if self.llm is not None else None
            prov_name = (
                (last_meta.get("provider") if isinstance(last_meta, dict) else None)
                or getattr(llm_settings, "llm_high_primary_provider", None)
                or getattr(llm_settings, "llm_provider", None)
            )
            mod_name = (
                (last_meta.get("model_name") if isinstance(last_meta, dict) else None)
                or getattr(llm_settings, "llm_high_primary_model", None)
                or getattr(llm_settings, "strong_model", None)
            )
            alt_meta = [
                {
                    "vendor_id": str(v.get("vendor_id") or ""),
                    "vendor_name": str(v.get("vendor_name") or ""),
                    "estimated_landed_cost_inr": v.get("estimated_landed_cost_inr"),
                    "mandatory_passed": v.get("mandatory_passed"),
                }
                for v in (resp.vendors_table or [])[:5]
                if isinstance(v, dict)
            ] or None
            persist_turn_memory(
                self.store,
                memory=resolved_ctx.memory,
                resolved=resolved_ctx,
                query=req.query,
                resp=resp,
                alternatives=alt_meta,
                recommendation=(
                    resp.answer_text[:500]
                    if resp.intent in ("vendor_decision", "delay_analysis", "cost_budget")
                    and not (resp.scope_note or "").startswith("Grounded in verified decision memory")
                    else None
                ),
                provider_name=prov_name,
                model_name=mod_name,
            )
        return resp

    def _is_decision_recall_query(self, query: str, resolved_ctx: Optional[Any]) -> bool:
        """Detect pure historical decision-recall questions without intercepting fresh investigations."""
        if resolved_ctx is None or not getattr(resolved_ctx, "memory", None):
            return False
        q = (query or "").strip()
        if not q or _REQUIRES_FRESH_INVESTIGATION_RE.search(q):
            return False
        mem = resolved_ctx.memory
        has_decision_state = bool(
            mem.decision_history
            or mem.recommended_offers
            or mem.rejected_alternatives
            or mem.last_recommendation
            or mem.selected_offer
        )
        if not has_decision_state:
            return False
        return bool(_DECISION_RECALL_RE.search(q))

    def _handle_decision_recall_followup(
        self,
        *,
        query_id: str,
        session_id: str,
        req: ChatQueryRequest,
        resolved_ctx: Any,
        q_log_id: Optional[int],
    ) -> ChatQueryResponse:
        """Recall verified conversation-scoped decision memory without mixing users or fabricating execution."""
        mem = resolved_ctx.memory
        history = list(mem.decision_history or [])
        latest = history[-1] if history else {}
        previous = history[-2] if len(history) >= 2 else None

        # Check live approval/execution records strictly for approval IDs belonging to THIS conversation
        live_approvals: list[dict[str, Any]] = []
        for ap_id in (mem.pending_approval_ids or [])[:6]:
            try:
                ap = self.store.get_approval(ap_id)
                if ap is not None and ap.job_id == session_id:
                    pa = ap.proposed_action or {}
                    live_approvals.append(
                        {
                            "approval_id": ap.approval_id,
                            "status": ap.status,
                            "vendor_name": pa.get("vendor_name"),
                            "material_id": pa.get("material_id"),
                        }
                    )
            except Exception:
                pass

        # Check uploaded documents in this session if user asks to compare a new quotation
        latest_doc_quotes: list[dict[str, Any]] = []
        if re.search(r"\b(new|latest|uploaded)\s+(?:quotation|quote|offer|bid)\b", req.query or "", re.IGNORECASE):
            try:
                mem_list = self.doc_memory.list_memory(session_id)
                for vc in (mem_list.vendor_contacts or [])[:5]:
                    if vc.quoted_price_inr is not None or vc.lead_time_days is not None:
                        latest_doc_quotes.append(
                            {
                                "vendor_name": vc.vendor_name,
                                "offered_product": vc.offered_product,
                                "quoted_price_inr": vc.quoted_price_inr,
                                "lead_time_days": vc.lead_time_days,
                                "source_doc_name": vc.source_doc_name,
                            }
                        )
            except Exception:
                pass

        # Build concise grounded deterministic answer
        lines: list[str] = ["### Decision Memory & Recommendation Review"]
        if mem.original_objective:
            lines.append(f"- **Original Objective:** {mem.original_objective}")

        rec_option = latest.get("recommended_option")
        if not rec_option and mem.selected_offer:
            rec_option = f"{mem.selected_offer.get('vendor_name') or ''} ({mem.selected_offer.get('vendor_id') or ''})".strip()
        elif not rec_option and mem.recommended_offers:
            o0 = mem.recommended_offers[0]
            rec_option = f"{o0.get('vendor_name') or ''} ({o0.get('vendor_id') or ''})".strip()

        if rec_option:
            lines.append(f"- **Current Recommended Option:** **{rec_option}**")
        elif mem.last_recommendation:
            lines.append(f"- **Previous Recommendation Summary:** {mem.last_recommendation}")

        sel_reasons = latest.get("selection_reasons") or []
        if sel_reasons:
            lines.append("- **Why Selected:** " + "; ".join(str(r) for r in sel_reasons))

        # Constraints
        c_bits: list[str] = []
        if mem.budget_limit_inr is not None:
            c_bits.append(f"Budget cap {format_inr(mem.budget_limit_inr)}")
        if mem.delivery_deadline:
            c_bits.append(f"Delivery target {format_indian_date(mem.delivery_deadline)}")
        if c_bits:
            lines.append(f"- **Active Constraints:** {' · '.join(c_bits)}")

        # Compare earlier vs current recommendation if multiple decisions recorded
        if previous is not None:
            prev_opt = previous.get("recommended_option") or "Unassigned"
            changed = bool(rec_option and prev_opt and rec_option.lower() != prev_opt.lower())
            lines.append(
                f"- **Recommendation Change Check:** {'**Changed**' if changed else '**Unchanged**'} — "
                f"earlier recommendation was **{prev_opt}**; latest is **{rec_option or prev_opt}**."
            )
        elif rec_option:
            lines.append("- **Recommendation Change Check:** Unchanged — only one formal recommendation has been recorded in this conversation.")

        # Alternatives considered
        alts = latest.get("alternatives_considered") or mem.recommended_offers or []
        if alts:
            lines.append("\n**Alternatives Considered:**")
            for a in alts[:4]:
                if not isinstance(a, dict):
                    continue
                price_v = a.get("total_landed_cost_inr") or a.get("pre_tax_total_inr")
                price_txt = format_inr(price_v) if price_v else "Cost not quoted"
                deliv_v = a.get("estimated_delivery_date")
                deliv_txt = format_indian_date(deliv_v) if deliv_v else "Delivery TBD"
                lbl = f" ({a['title']})" if a.get("title") else ""
                lines.append(f"- **{a.get('vendor_name') or a.get('vendor_id')}**{lbl}: {price_txt} · Delivery {deliv_txt}")

        # Rejected / excluded alternatives
        rejected = latest.get("rejected_alternatives") or mem.rejected_alternatives or []
        if rejected:
            lines.append("\n**Rejected / Excluded Alternatives & Reasons:**")
            for r in rejected[:6]:
                if not isinstance(r, dict):
                    continue
                r_reasons = "; ".join(str(x) for x in (r.get("rejection_reasons") or ["Did not meet mandatory constraints"]))
                r_status = r.get("status") or "EXCLUDED"
                r_cost = f" ({format_inr(r['total_landed_cost_inr'])})" if r.get("total_landed_cost_inr") else ""
                lines.append(f"- **{r.get('vendor_name') or r.get('vendor_id')}**{r_cost} [{r_status}]: {r_reasons}")
        else:
            lines.append("\n- **Rejected Alternatives:** None explicitly excluded in this conversation so far.")

        # New uploaded quotation comparison when requested
        if latest_doc_quotes:
            lines.append("\n**Latest Uploaded Quotations in Workspace Memory:**")
            for dq in latest_doc_quotes[:4]:
                q_price = format_inr(dq["quoted_price_inr"]) if dq.get("quoted_price_inr") else "Price not extracted"
                q_lead = f"{dq['lead_time_days']}d lead time" if dq.get("lead_time_days") else "Lead time not specified"
                lines.append(
                    f"- **{dq['vendor_name']}** ({dq.get('offered_product') or 'Quoted item'}) — {q_price}, {q_lead} *(Source: {dq['source_doc_name']})*"
                )

        # Approval & Execution truthfulness (never claim unexecuted action was executed)
        executed = bool(latest.get("executed")) or any(a.get("status") in ("APPROVED", "SENT") for a in live_approvals)
        approval_st = latest.get("approval_status") or ("PENDING_APPROVAL" if live_approvals else "RECOMMENDED_NOT_EXECUTED")
        lines.append("\n**Approval & Execution Status:**")
        if executed:
            lines.append(f"- **Execution Record:** Verified executed ({latest.get('verified_outcome') or 'Approved action recorded'}).")
        else:
            lines.append(
                f"- **Execution Record:** **Not yet executed** (Status: `{approval_st}`). "
                "No supplier email or purchase order has been dispatched from this decision without explicit human confirmation."
            )
        outstanding = list(latest.get("outstanding_actions") or [])
        if live_approvals:
            for a in live_approvals:
                if a.get("status") == "PENDING":
                    outstanding.append(f"Approval `{a['approval_id']}` for {a.get('vendor_name') or 'supplier'} is still pending review")
        if outstanding:
            lines.append("- **Outstanding Actions:** " + "; ".join(dict.fromkeys(outstanding)))

        ev_refs = latest.get("supporting_evidence") or []
        if ev_refs:
            lines.append(f"- **Supporting Evidence:** {', '.join(ev_refs[:5])}")

        deterministic_ans = "\n".join(lines)

        # LEVEL 0 — Deterministic zero-LLM decision memory recall (prevents unnecessary LLM calls & preserves exact facts)
        final_ans = deterministic_ans

        cits: list[SourceCitation] = []
        for raw_c in (mem.last_citations or [])[:6]:
            if isinstance(raw_c, dict):
                try:
                    cits.append(SourceCitation.model_validate(raw_c))
                except Exception:
                    pass

        return ChatQueryResponse(
            currency="INR",
            query_id=query_id,
            session_id=session_id,
            conversation_id=req.conversation_id,
            intent=mem.last_intent if mem.last_intent in ("product_sourcing", "vendor_decision", "delay_analysis", "cost_budget") else "vendor_decision",
            intent_confidence=0.95,
            scope_note="Grounded in verified decision memory for this user conversation (no cross-user memory accessed).",
            answer_text=final_ans,
            pending_count=self.get_pending(session_id).count,
            citations=cits,
            confidence=ConfidenceAssessment(
                score=0.93,
                rationale="Retrieved recorded decision rationale, rejected alternatives, constraints, and verified approval/execution status from conversation memory.",
                missing_data=[],
                requires_human_handoff=False,
            ),
            confidence_label=confidence_word(0.93),
            needs_human_review=False,
            log_id=q_log_id,
        )

    def _handle_send_pending_confirmation(
        self,
        *,
        query_id: str,
        session_id: str,
        req: ChatQueryRequest,
        resolved_ctx: Any,
        q_log_id: Optional[int],
    ) -> ChatQueryResponse:
        """Execute an idempotent, user-scoped send of the email draft staged in THIS conversation."""
        conv_ap_ids = list(resolved_ctx.memory.pending_approval_ids or [])
        if not conv_ap_ids:
            for msg in reversed(resolved_ctx.recent_messages or []):
                payload = msg.get("payload") or {}
                if isinstance(payload, dict):
                    for d in payload.get("email_drafts") or []:
                        if isinstance(d, dict) and d.get("approval_id"):
                            conv_ap_ids.append(str(d["approval_id"]))
                    if conv_ap_ids:
                        break

        if not conv_ap_ids:
            return ChatQueryResponse(
                currency="INR",
                query_id=query_id,
                session_id=session_id,
                conversation_id=req.conversation_id,
                intent="vendor_followup_email",
                intent_confidence=0.95,
                answer_text=(
                    "There is no email draft staged in this conversation yet. "
                    "Tell me which delayed vendor or material you'd like to follow up on, and I'll draft it for your review before sending."
                ),
                pending_count=self.get_pending(session_id).count,
                citations=[],
                confidence=ConfidenceAssessment(
                    score=0.95,
                    rationale="No pending email draft was associated with this user conversation; prevented accidental unapproved outreach.",
                    missing_data=[],
                    requires_human_handoff=False,
                ),
                confidence_label="High confidence",
                log_id=q_log_id,
            )

        target_vid = (resolved_ctx.resolved_vendor_id or "").upper()
        chosen_id = conv_ap_ids[0]
        if target_vid:
            for ap_id in conv_ap_ids:
                ap = self.store.get_approval(ap_id)
                pa = (ap.proposed_action or {}) if ap else {}
                if str(pa.get("vendor_id") or "").upper() == target_vid:
                    chosen_id = ap_id
                    break

        ap_obj = self.store.get_approval(chosen_id)
        if not ap_obj or ap_obj.job_id != session_id:
            return ChatQueryResponse(
                currency="INR",
                query_id=query_id,
                session_id=session_id,
                conversation_id=req.conversation_id,
                intent="vendor_followup_email",
                intent_confidence=0.90,
                answer_text="The referenced approval draft could not be verified for this workspace session.",
                pending_count=self.get_pending(session_id).count,
                citations=[],
                confidence=ConfidenceAssessment(
                    score=0.80,
                    rationale="Approval ownership check failed; blocked dispatch.",
                    missing_data=["Verified approval record in session."],
                    requires_human_handoff=True,
                ),
                confidence_label="Medium confidence",
                needs_human_review=True,
                log_id=q_log_id,
            )

        batch_res = self.decide_approvals(
            BatchApprovalRequest(
                session_id=session_id,
                conversation_id=req.conversation_id,
                user_id=req.user_id,
                decisions=[
                    SingleApprovalDecision(
                        approval_id=chosen_id,
                        decision="send",
                        note="Approved in conversation follow-up ('Send it.')",
                    )
                ],
            )
        )
        item = batch_res.results[0]
        if item.status == "SENT":
            ans = (
                f"**Sent** follow-up email to **{item.vendor_name}** ({item.vendor_id})"
                + (f" at `{item.to_email}`" if item.to_email else "")
                + f".\n\n- {item.confirmation_text}"
            )
        elif item.status == "SKIPPED_DUPLICATE":
            ans = (
                f"This email to **{item.vendor_name}** ({item.vendor_id}) was **already sent** earlier "
                f"— duplicate send prevented.\n\n- {item.confirmation_text}"
            )
        else:
            ans = f"Could not send automatically (**{item.status}**): {item.confirmation_text}"
        return ChatQueryResponse(
            currency="INR",
            query_id=query_id,
            session_id=session_id,
            conversation_id=req.conversation_id,
            intent="vendor_followup_email",
            intent_confidence=0.98,
            scope_note="Executed conversation-scoped idempotent email dispatch via approval gate.",
            answer_text=ans,
            pending_count=self.get_pending(session_id).count,
            citations=[],
            confidence=ConfidenceAssessment(
                score=0.98 if item.status in ("SENT", "SKIPPED_DUPLICATE") else 0.72,
                rationale=item.confirmation_text,
                missing_data=[],
                requires_human_handoff=(item.status == "NEEDS_HUMAN_REVIEW"),
            ),
            confidence_label=confidence_word(0.98 if item.status in ("SENT", "SKIPPED_DUPLICATE") else 0.72),
            needs_human_review=(item.status == "NEEDS_HUMAN_REVIEW"),
            log_id=q_log_id,
        )

    def _handle_conversational(
        self,
        *,
        query_id: str,
        session_id: str,
        req: ChatQueryRequest,
        cls_confidence: float,
        q_log_id: Optional[int],
    ) -> ChatQueryResponse:
        """Handle greetings, check-ins, thanks, and capability questions naturally without triggering project dumps."""
        import re as _re

        q = (req.query or "").strip()
        low = q.lower()
        history_snippet = ""
        if req.conversation_id:
            try:
                msgs = self.store.list_messages(req.conversation_id) or []
                recent = msgs[-4:]
                if recent:
                    history_snippet = "\nRecent conversation context:\n" + "\n".join(
                        f"- {m.get('role', 'user')}: {str(m.get('content') or '')[:180]}"
                        for m in recent
                    )
            except Exception:
                history_snippet = ""

        answer_text: Optional[str] = None
        if req.use_llm and self.llm is not None:
            try:
                conv_kwargs: dict[str, Any] = {
                    "system_prompt": (
                        "You are Amber Computer, a helpful, calm, natural construction project assistant for Project Alpha (24MW Tier III Data Center). "
                        "First carefully analyze what the user just wrote and reply appropriately and concisely in plain English.\n"
                        "STRICT RULES:\n"
                        "- If the user simply greets you ('hello', 'hi', 'hey', 'good morning') or checks in ('how are you'), greet them warmly and ask what they'd like help with on Project Alpha — DO NOT dump budgets, completion percentages, delays, or material tables.\n"
                        "- If they ask who you are or what you can do, briefly introduce Amber and list 3–4 concrete ways you can help (floor & material tracking, delay analysis, vendor quotes/RFQs/follow-ups, budget overview, uploaded docs, or PDF/DOCX reports).\n"
                        "- If they say thanks, ok, or goodbye, respond naturally in one short friendly sentence.\n"
                        "- Keep the reply concise (1–3 short sentences) with zero internal jargon or fake data."
                    ),
                    "user_prompt": f"USER MESSAGE:\n{q}{history_snippet}\n\nWrite the best conversational reply.",
                    "tier": "low",
                    "job_id": session_id,
                    "node_name": "chat_conversational",
                    "temperature": 0.35,
                }
                if hasattr(self.llm, "route_for_tier"):
                    conv_kwargs["role"] = "conversational"
                    conv_kwargs["max_output_tokens"] = 220
                answer_text = self.llm.call_text(**conv_kwargs).strip()
            except Exception:
                answer_text = None

        if not answer_text:
            if _re.search(r"\b(bye|goodbye|see you)\b", low):
                answer_text = "Take care! Whenever you're ready, I'll be here to help with Project Alpha."
            elif _re.search(r"\b(thanks|thank you|thx|ty|got it|sounds good|ok|okay|cool|great|awesome|nice)\b", low):
                answer_text = (
                    "You're welcome! Let me know anytime you want me to check floors, materials, "
                    "delays, vendor quotes, or budgets for Project Alpha."
                )
            elif _re.search(r"\b(who are you|what are you|what can you do|how can you help|introduce)\b", low):
                answer_text = (
                    "I'm Amber, your construction assistant for Project Alpha (24MW Tier III Data Center). "
                    "I can check floor and material status, investigate delivery delays, compare vendor quotes and draft RFQ/follow-up emails, "
                    "review project budget and POs, search your uploaded documents, or generate PDF/DOCX reports — just tell me what you'd like to work on."
                )
            else:
                answer_text = (
                    "Hello! I'm Amber, your Project Alpha assistant. How can I help today — would you like to check "
                    "floors and materials, review delivery delays, compare vendor quotes, or look at the project budget?"
                )

        return ChatQueryResponse(
            currency="INR",
            query_id=query_id,
            session_id=session_id,
            conversation_id=req.conversation_id,
            intent="conversational",
            intent_confidence=cls_confidence,
            scope_note=None,
            answer_text=answer_text,
            pending_count=self.get_pending(session_id).count,
            citations=[],
            steps_taken=[],
            execution_trail=[],
            confidence=ConfidenceAssessment(
                score=0.98,
                rationale="Direct conversational reply tailored to the user's prompt.",
                missing_data=[],
                requires_human_handoff=False,
            ),
            confidence_label="High confidence",
            log_id=q_log_id,
        )

    def _handle_fetch_reminders(
        self,
        *,
        query_id: str,
        session_id: str,
        sim_day: int,
        req: ChatQueryRequest,
    ) -> Optional[ChatQueryResponse]:
        """Fetch active RFQ status reminders, pending vendor approvals/replies, and budget alerts into chat."""
        briefing = build_briefing_reminders(self.store, self.data_dir, session_id)
        pending_res = self.get_pending(session_id)
        all_alerts = self.store.list_vendor_budget_alerts(session_id)

        q_log_id = self.logger.log(
            job_id=session_id,
            simulated_day=sim_day,
            actor="reminder_fetcher",
            action_type="fetch_reminders",
            status="EXECUTED",
            request={"query_id": query_id, "query": req.query},
            response={
                "briefing_count": len(briefing["reminders"]),
                "pending_count": pending_res.count,
                "alerts_count": len(all_alerts),
            },
        )

        sections: list[str] = []
        if briefing["reminders"]:
            sections.append(
                "**Status Reminders (While You Were Away):**\n"
                + "\n".join(f"- {rem}" for rem in briefing["reminders"])
            )
        if pending_res.items:
            sections.append(
                f"**Waiting for You ({pending_res.count} Pending Item(s)):**\n"
                + "\n".join(f"- **{it.title}**: {it.summary}" for it in pending_res.items[:10])
            )
        if all_alerts and not any("raised pricing" in r for r in briefing["reminders"]):
            sections.append(
                f"**Vendor Budget Alerts ({len(all_alerts)}):**\n"
                + "\n".join(
                    f"- {format_budget_reminder_summary(a)} ({a['status'].replace('_', ' ').title()})"
                    for a in all_alerts
                )
            )

        if sections:
            ans = (
                "Here are your current **Amber Reminders & Waiting Items** for Project Alpha:\n\n"
                + "\n\n".join(sections)
            )
        else:
            ans = (
                "Everything is up to date — there are no active status reminders, "
                "pending vendor approvals, or open RFQ barriers waiting for you right now."
            )

        drafts = [it.draft for it in pending_res.items if it.draft is not None][:6]
        cits: list[SourceCitation] = []
        for it in pending_res.items:
            for c in it.citations or []:
                cits.append(c)

        return ChatQueryResponse(
            currency="INR",
            query_id=query_id,
            session_id=session_id,
            conversation_id=req.conversation_id,
            intent="general_project_question",
            intent_confidence=0.96,
            scope_note="Live reminders, active RFQs, pending approvals & vendor budget alerts from Supabase PostgreSQL.",
            answer_text=ans,
            email_drafts=drafts,
            pending_count=pending_res.count,
            citations=cits[:12],
            confidence=ConfidenceAssessment(
                score=0.96,
                rationale="Fetched live active reminders, RFQ barriers, and pending items directly from the database.",
                missing_data=[],
                requires_human_handoff=bool(pending_res.count),
            ),
            confidence_label="High confidence",
            needs_human_review=bool(pending_res.count),
            log_id=q_log_id,
        )
