"""Authenticated REST routes for Daily Project Progress Report Generation & PDF Downloads."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel
from starlette.requests import Request

from src.api.starlette_router import APIRouter, Header, HTTPException, Query, Response
from src.auth.security import require_request_principal, resolve_principal_from_request
from src.auth.tenant import assert_tenant_scope, get_current_tenant_context, is_demo_project_alpha_context
from src.config import Settings
from src.reports.daily_service import authorize_report_access, generate_daily_project_report
from src.storage.daily_report_store import DailyReportStore


class DailyReportGenerateRequest(BaseModel):
    project_id: str = "PRJ-ALPHA-DC"
    query: str = "Generate yesterday's progress report"
    explicit_date: Optional[str] = None
    timezone_name: str = "Asia/Kolkata"
    use_llm: bool = True


def build_daily_reports_router(runtime: Any, cfg: Settings) -> APIRouter:
    router = APIRouter(tags=["daily-reports"])

    @router.post("/api/reports/daily/generate")
    def generate_daily_report_endpoint(
        req: DailyReportGenerateRequest,
        request: Request,
        x_vendor_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        if x_vendor_id and x_vendor_id.strip():
            raise HTTPException(status_code=403, detail="Vendors cannot access confidential client daily project reports.")
        principal = require_request_principal(request, runtime, cfg, require_workspace=True)
        ctx = get_current_tenant_context()
        assert_tenant_scope(ctx, project_id=req.project_id, resource_label=f"daily report for project '{req.project_id}'")
        if ctx is not None and not is_demo_project_alpha_context(ctx):
            raise HTTPException(
                status_code=400,
                detail="No daily progress logs have been recorded for this organization project yet.",
            )
        uid = principal.user_id
        try:
            with runtime._lock:
                res = generate_daily_project_report(
                    runtime.orchestrator.store,
                    cfg.data_dir,
                    project_id=req.project_id,
                    user_id=uid,
                    timezone_name=req.timezone_name,
                    query=req.query,
                    explicit_date=req.explicit_date,
                    llm_client=getattr(runtime.orchestrator, "llm", None),
                    use_llm=req.use_llm,
                )
            return {
                "report_id": res["report_id"],
                "filename": res["filename"],
                "file_size_bytes": res["file_size_bytes"],
                "page_count": res["page_count"],
                "download_url": res["download_url"],
                "signed_download_url": res["signed_download_url"],
                "meta": res["meta"],
                "overall_status": res["data"]["overall_status"],
                "chat_summary": res["data"]["chat_summary"],
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @router.get("/api/reports/daily")
    def list_daily_reports_endpoint(
        request: Request,
        project_id: Optional[str] = Query(default=None),
        x_vendor_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        if x_vendor_id and x_vendor_id.strip():
            raise HTTPException(status_code=403, detail="Unauthorized: vendor role cannot list client project reports.")
        principal = require_request_principal(request, runtime, cfg, require_workspace=True)
        ctx = get_current_tenant_context()
        if project_id:
            assert_tenant_scope(ctx, project_id=project_id, resource_label=f"daily reports for '{project_id}'")
        uid = principal.user_id
        d_store = DailyReportStore(runtime.orchestrator.store, cfg.data_dir)
        if ctx is not None and not is_demo_project_alpha_context(ctx):
            eff_proj = project_id or ctx.project_id
            all_r = d_store.list_generated_reports(project_id=eff_proj)
            visible = [r for r in all_r if r.get("generated_by") == uid]
            return {"count": len(visible), "reports": visible}
        all_r = d_store.list_generated_reports(project_id=project_id)
        if principal.has_role("demo_evaluator", "admin"):
            visible = [r for r in all_r if r.get("generated_by") in ("guest", uid)]
        else:
            visible = [r for r in all_r if r.get("generated_by") == uid]
        return {"count": len(visible), "reports": visible}

    @router.get("/api/reports/daily/{report_id}")
    def get_daily_report_meta(
        report_id: str,
        request: Request,
        x_vendor_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        principal = require_request_principal(request, runtime, cfg, require_workspace=True)
        d_store = DailyReportStore(runtime.orchestrator.store, cfg.data_dir)
        meta = d_store.get_generated_report(report_id)
        if not meta:
            raise HTTPException(status_code=404, detail=f"Daily report '{report_id}' not found.")
        owner = str(meta.get("generated_by") or "")
        if owner == "guest" and not principal.has_role("demo_evaluator", "admin"):
            raise HTTPException(status_code=403, detail="Forbidden: report belongs to another workspace account.")
        try:
            authorize_report_access(meta, user_id=principal.user_id, vendor_header=x_vendor_id)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        return meta

    @router.get("/api/reports/daily/{report_id}/download")
    def download_daily_report_pdf(
        report_id: str,
        request: Request,
        download: bool = Query(default=True),
        exp: Optional[int] = Query(default=None),
        sig: Optional[str] = Query(default=None),
        uid: Optional[str] = Query(default=None),
        x_vendor_id: Optional[str] = Header(default=None),
    ) -> Response:
        d_store = DailyReportStore(runtime.orchestrator.store, cfg.data_dir)
        meta = d_store.get_generated_report(report_id)
        if not meta:
            raise HTTPException(status_code=404, detail=f"Daily report '{report_id}' not found.")

        principal = resolve_principal_from_request(request, runtime, cfg)
        if principal is not None:
            if not principal.has_workspace_access():
                raise HTTPException(status_code=403, detail="Workspace access pending.")
            owner = str(meta.get("generated_by") or "")
            if owner == "guest" and not principal.has_role("demo_evaluator", "admin"):
                raise HTTPException(status_code=403, detail="Forbidden: report belongs to another workspace account.")
            try:
                authorize_report_access(
                    meta,
                    user_id=principal.user_id,
                    vendor_header=x_vendor_id,
                    exp=exp,
                    sig=sig,
                    uid_param=uid,
                )
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc))
        else:
            if exp is None or sig is None or not uid:
                raise HTTPException(status_code=401, detail="Authentication or signed download link required.")
            try:
                authorize_report_access(
                    meta,
                    user_id=None,
                    vendor_header=x_vendor_id,
                    exp=exp,
                    sig=sig,
                    uid_param=uid,
                )
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc))

        p = Path(meta["storage_location"])
        pdf_bytes: Optional[bytes] = None
        if p.exists():
            pdf_bytes = p.read_bytes()
        else:
            import tempfile

            tmp_alt = Path(tempfile.gettempdir()) / "amber" / "daily_reports" / p.name
            if tmp_alt.exists():
                pdf_bytes = tmp_alt.read_bytes()
            else:
                from src.reports.daily_analytics import build_daily_project_report_data
                from src.reports.daily_pdf_renderer import render_daily_project_pdf
                from src.storage.ecosystem_store import EcosystemStore

                eco_store = EcosystemStore(runtime.orchestrator.store, cfg.data_dir)
                rebuilt_data = build_daily_project_report_data(
                    d_store,
                    eco_store,
                    project_id=str(meta.get("project_id") or "PRJ-ALPHA-DC"),
                    timezone_name=str(meta.get("timezone_name") or "Asia/Kolkata"),
                    explicit_date=str(meta.get("reporting_date") or ""),
                    use_llm=False,
                )
                rendered = render_daily_project_pdf(rebuilt_data, output_path=tmp_alt)
                pdf_bytes = rendered["pdf_bytes"]
        disp = "attachment" if download else "inline"
        headers = {
            "Content-Disposition": f'{disp}; filename="{meta["filename"]}"',
            "X-Amber-Report-Id": report_id,
        }
        return Response(content=pdf_bytes, media_type="application/pdf", headers=headers)

    return router
