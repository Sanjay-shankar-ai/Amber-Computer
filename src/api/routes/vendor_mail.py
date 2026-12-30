"""Unified REST endpoints for Vendor Mail, Multi-Vendor RFQ Barriers, Quotations & Payment Approvals."""
from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field
from starlette.requests import Request

from src.api.starlette_router import APIRouter, HTTPException, Query
from src.auth.security import require_request_principal
from src.auth.tenant import get_current_tenant_context, is_demo_project_alpha_context
from src.config import Settings
from src.storage.security_audit import record_security_audit
from src.storage.tenant_store import TenantStore
from src.tools.vendor_mail import (
    check_overdue_rfq_vendors,
    fetch_vendor_mailbox,
    ingest_vendor_quotation_reply,
    issue_po_and_payment_approval_email,
    send_rfq_batch,
)


class SendRfqRequest(BaseModel):
    job_id: str = Field(default="CHAT-ALPHA-MAIN")
    session_id: str = Field(default="CHAT-ALPHA-MAIN")
    package_or_item: str = Field(..., min_length=2)
    vendor_ids: list[str] = Field(..., min_length=1)
    budget_limit_inr: Optional[int] = None
    deadline_date: Optional[str] = None
    due_sim_day: Optional[int] = None


class VendorReplyRequest(BaseModel):
    vendor_id: str
    subject: str
    body: str
    quoted_amount_inr: Optional[int] = None
    delivery_days: Optional[int] = None
    proposed_delivery_date: Optional[str] = None
    specs_summary: str = ""
    spec_compliant: Optional[bool] = True
    rfq_batch_id: Optional[str] = None
    job_id: Optional[str] = None
    sim_day: Optional[int] = None


class ApprovePaymentRequest(BaseModel):
    job_id: str = Field(default="CHAT-ALPHA-MAIN")
    vendor_id: str
    amount_inr: int
    package_or_item: str
    po_number: Optional[str] = None
    rfq_batch_id: Optional[str] = None
    approval_id: Optional[str] = None
    approved_by: str = "Project Manager"
    note: str = ""


def build_vendor_mail_router(runtime: Any, cfg: Settings) -> APIRouter:
    router = APIRouter(prefix="/api/vendor-mail", tags=["vendor-mail"])

    @router.get("/mailbox")
    def get_mailbox(
        vendor_id: Optional[str] = Query(default=None),
        folder: Optional[str] = Query(default=None),
        job_id: Optional[str] = Query(default=None),
    ) -> dict[str, Any]:
        ctx = get_current_tenant_context()
        if ctx is not None and not is_demo_project_alpha_context(ctx):
            # Strict multi-tenant isolation: non-demo organizations never see Project Alpha vendor emails
            gmail_status = TenantStore(runtime.orchestrator.store).get_workspace_gmail_status(
                organization_id=ctx.organization_id,
                workspace_id=ctx.workspace_id,
            )
            return {
                "workspace_id": ctx.workspace_id,
                "project_id": ctx.project_id,
                "is_empty_workspace": True,
                "gmail_connection": gmail_status,
                "vendors": [],
                "emails": [],
                "quotations": [],
                "barriers": [],
                "payment_approvals": [],
                "pending_approvals": [],
                "unread_inbox_count": 0,
            }
        return fetch_vendor_mailbox(
            runtime.orchestrator.store,
            cfg.data_dir,
            vendor_id=vendor_id,
            folder=folder,
            job_id=job_id,
        )

    @router.post("/rfq")
    def dispatch_rfq_batch(req: SendRfqRequest, request: Request) -> dict[str, Any]:
        principal = require_request_principal(request, runtime, cfg, require_workspace=True)
        ctx = get_current_tenant_context()
        if ctx is not None and not is_demo_project_alpha_context(ctx):
            raise HTTPException(
                status_code=400,
                detail="Your organization workspace has no registered vendors yet. Add vendors before sending an RFQ batch.",
            )
        eff_sid = ctx.session_namespace if ctx is not None else req.session_id
        try:
            with runtime._lock:
                job = runtime.orchestrator.store.get_job(eff_sid) or runtime.orchestrator.store.create_job(
                    job_id=eff_sid,
                    objective=f"Procure {req.package_or_item}",
                    as_of_date=cfg.project_start_date,
                    sim_day=1,
                )
                res = send_rfq_batch(
                    runtime.orchestrator.store,
                    cfg.data_dir,
                    job_id=eff_sid,
                    session_id=eff_sid,
                    package_or_item=req.package_or_item,
                    vendor_ids=req.vendor_ids,
                    budget_limit_inr=req.budget_limit_inr,
                    deadline_date=req.deadline_date,
                    due_sim_day=req.due_sim_day,
                    sim_day=int(job["current_sim_day"]),
                    as_of_date=str(job["as_of_date"]),
                )
                record_security_audit(
                    runtime.orchestrator.store,
                    action="procurement.rfq_send",
                    outcome="SUCCESS",
                    actor_user_id=principal.user_id,
                    actor_email=principal.email,
                    actor_roles=(ctx.verified_roles if ctx else principal.roles),
                    organization_id=(ctx.organization_id if ctx else None),
                    workspace_id=(ctx.workspace_id if ctx else None),
                    project_id=(ctx.project_id if ctx else None),
                    resource_type="rfq_batch",
                    resource_id=str(res.get("rfq_batch_id") or ""),
                    metadata={"package": req.package_or_item, "vendor_count": len(req.vendor_ids)},
                )
                return res
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/reply")
    def submit_vendor_reply(req: VendorReplyRequest) -> dict[str, Any]:
        try:
            with runtime._lock:
                res = ingest_vendor_quotation_reply(
                    runtime.orchestrator.store,
                    cfg.data_dir,
                    vendor_id=req.vendor_id,
                    subject=req.subject,
                    body=req.body,
                    quoted_amount_inr=req.quoted_amount_inr,
                    delivery_days=req.delivery_days,
                    proposed_delivery_date=req.proposed_delivery_date,
                    specs_summary=req.specs_summary,
                    spec_compliant=req.spec_compliant,
                    rfq_batch_id=req.rfq_batch_id,
                    job_id=req.job_id,
                    sim_day=req.sim_day,
                )
                # Wake LangGraph job if an active orchestrated job exists
                eff_job = (res.get("quotation") or {}).get("job_id")
                if eff_job and eff_job != "CHAT-ALPHA-MAIN":
                    try:
                        job_row = runtime.orchestrator.store.get_job(eff_job)
                        if job_row and int(job_row.get("plan_version") or 0) > 0:
                            runtime.orchestrator.resume_job(eff_job)
                    except Exception:
                        pass
                return res
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/approve-payment")
    def approve_po_and_send_payment(req: ApprovePaymentRequest, request: Request) -> dict[str, Any]:
        principal = require_request_principal(request, runtime, cfg, require_workspace=True)
        ctx = get_current_tenant_context()
        if ctx is not None and not is_demo_project_alpha_context(ctx):
            raise HTTPException(
                status_code=400,
                detail="No pending purchase order found in this organization workspace.",
            )
        verified_approver = f"{principal.full_name} ({principal.email})" if principal.email else principal.full_name
        eff_job = ctx.session_namespace if ctx is not None else req.job_id
        try:
            with runtime._lock:
                job = runtime.orchestrator.store.get_job(eff_job)
                sim_day = int(job["current_sim_day"]) if job else 1
                as_of = str(job["as_of_date"]) if job else cfg.project_start_date
                res = issue_po_and_payment_approval_email(
                    runtime.orchestrator.store,
                    cfg.data_dir,
                    job_id=eff_job,
                    vendor_id=req.vendor_id,
                    amount_inr=req.amount_inr,
                    package_or_item=req.package_or_item,
                    po_number=req.po_number,
                    rfq_batch_id=req.rfq_batch_id,
                    approval_id=req.approval_id,
                    approved_by=verified_approver,
                    note=req.note,
                    sim_day=sim_day,
                    as_of_date=as_of,
                )
                record_security_audit(
                    runtime.orchestrator.store,
                    action="procurement.payment_approve",
                    outcome="SUCCESS",
                    actor_user_id=principal.user_id,
                    actor_email=principal.email,
                    actor_roles=(ctx.verified_roles if ctx else principal.roles),
                    organization_id=(ctx.organization_id if ctx else None),
                    workspace_id=(ctx.workspace_id if ctx else None),
                    project_id=(ctx.project_id if ctx else None),
                    resource_type="payment_approval",
                    resource_id=str(res.get("payment_id") or req.po_number or ""),
                    metadata={"vendor_id": req.vendor_id, "amount_inr": req.amount_inr},
                )
                return res
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/check-overdue")
    def trigger_overdue_rfq_check(
        job_id: str = Query(default="CHAT-ALPHA-MAIN"),
        rfq_batch_id: Optional[str] = Query(default=None),
        force: bool = Query(default=True),
    ) -> dict[str, Any]:
        with runtime._lock:
            return check_overdue_rfq_vendors(
                runtime.orchestrator.store,
                cfg.data_dir,
                job_id=job_id,
                rfq_batch_id=rfq_batch_id,
                force_flag_pending=force,
            )

    return router
