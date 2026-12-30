"use client";

import React, { useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  PackageCheck,
  Send,
  ShieldCheck,
  ShoppingCart,
} from "lucide-react";
import { formatINR, formatIndianDate } from "@/lib/utils";

export interface SourcingCardActionTarget {
  vendor_id: string;
  sku_id: string;
  material_id: string;
  quantity?: number;
  max_budget_inr?: number | null;
  required_delivery_date?: string | null;
}

export function SourcingRecommendationCards({
  sourcingResult,
  onPrepareRfq,
  onPreparePo,
}: {
  sourcingResult: Record<string, any>;
  onPrepareRfq?: (target: SourcingCardActionTarget) => Promise<void> | void;
  onPreparePo?: (target: SourcingCardActionTarget) => Promise<void> | void;
}) {
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [errMsg, setErrMsg] = useState<string | null>(null);

  const options: any[] = Array.isArray(sourcingResult.options) ? sourcingResult.options : [];
  const excluded: any[] = Array.isArray(sourcingResult.excluded_candidates)
    ? sourcingResult.excluded_candidates
    : [];
  const remediations: string[] = Array.isArray(sourcingResult.remediation_suggestions)
    ? sourcingResult.remediation_suggestions
    : [];
  const req = sourcingResult.requirement || {};

  const handleAction = async (
    kind: "rfq" | "po",
    cand: any,
    fn?: (t: SourcingCardActionTarget) => Promise<void> | void
  ) => {
    if (!fn || busyKey) return;
    const key = `${kind}-${cand.sku_id}`;
    setErrMsg(null);
    setBusyKey(key);
    try {
      await fn({
        vendor_id: cand.vendor_id,
        sku_id: cand.sku_id,
        material_id: cand.material_id,
        quantity: req.quantity ?? undefined,
        max_budget_inr: req.max_budget_inr ?? null,
        required_delivery_date: req.required_delivery_date ?? null,
      });
    } catch (err: any) {
      setErrMsg(err?.message || `Could not prepare ${kind.toUpperCase()} for ${cand.vendor_name}.`);
    } finally {
      setBusyKey(null);
    }
  };

  const gridCols =
    options.length >= 3
      ? "grid-cols-1 md:grid-cols-2 xl:grid-cols-3"
      : options.length === 2
      ? "grid-cols-1 md:grid-cols-2"
      : "grid-cols-1";

  return (
    <div data-testid="chat-sourcing-cards" className="space-y-3">
      {errMsg && (
        <div className="rounded-control border border-status-risk/40 bg-status-risk-bg px-3 py-2 text-xs text-status-risk">
          {errMsg}
        </div>
      )}

      {options.length > 0 ? (
        <div className={`grid gap-3 ${gridCols}`}>
          {options.map((opt: any) => {
            const c = opt.candidate || {};
            const specMatch = c.spec_match || {};
            const cost = c.cost || {};
            const deliv = c.delivery || {};
            const unverified: string[] = Array.isArray(specMatch.unverified_specs)
              ? specMatch.unverified_specs
              : [];
            const specLabel =
              specMatch.classification_label ||
              (specMatch.classification === "EXACT_MATCH"
                ? "Exact match"
                : specMatch.classification === "ALTERNATIVE_PRODUCT"
                ? "Compatible alternative"
                : "Compatible match");
            const isConfirmedQuote = cost.price_certainty === "CONFIRMED_QUOTATION";
            const isSupplierConfirmed = deliv.delivery_confidence === "CONFIRMED_COMMITMENT";
            const isCompliant = c.mandatory_passed !== false && unverified.length === 0;
            const withinBudget = cost.within_budget;
            const meetsDeadline = deliv.meets_deadline;

            return (
              <div
                key={c.sku_id}
                data-testid={`vendor-card-${c.sku_id}`}
                className="rounded-card border border-sand bg-paper p-4 flex flex-col justify-between space-y-3 shadow-soft min-w-0"
              >
                <div className="space-y-2.5">
                  <div className="flex flex-wrap items-start justify-between gap-1.5">
                    <span className="rounded bg-navy px-2 py-0.5 text-[10.5px] font-bold text-white leading-snug">
                      {opt.title}
                    </span>
                    <span
                      className={
                        isCompliant
                          ? "rounded-full bg-status-success-bg px-2 py-0.5 text-[10px] font-semibold text-status-success shrink-0"
                          : "rounded-full bg-status-warning-bg px-2 py-0.5 text-[10px] font-semibold text-status-warning-ink shrink-0"
                      }
                    >
                      {isCompliant ? "Compliant" : "Needs Verification"}
                    </span>
                  </div>

                  <div className="min-w-0">
                    <div className="font-heading text-sm font-bold text-navy leading-snug break-words">
                      {c.vendor_name}
                    </div>
                    <div className="text-[11.5px] text-ink-muted break-words">
                      {c.product_name} (<span className="font-mono">{c.sku_id}</span>)
                    </div>
                  </div>

                  <div className="grid grid-cols-2 gap-2 pt-2 text-[11.5px] border-t border-sand/70">
                    <div className="min-w-0">
                      <span className="block text-[10px] uppercase tracking-wider text-ink-muted">
                        Quoted / Pre-Tax
                      </span>
                      <strong className="text-navy font-mono block truncate">
                        {cost.pre_tax_total_inr != null ? formatINR(cost.pre_tax_total_inr) : "—"}
                      </strong>
                      <span
                        className={
                          isConfirmedQuote
                            ? "inline-block mt-0.5 rounded bg-status-success-bg px-1.5 py-px text-[9.5px] font-semibold text-status-success"
                            : "inline-block mt-0.5 rounded bg-beige px-1.5 py-px text-[9.5px] font-medium text-ink-muted"
                        }
                      >
                        {isConfirmedQuote ? "Confirmed Quote" : "Catalog Estimate"}
                      </span>
                    </div>

                    <div className="min-w-0">
                      <span className="block text-[10px] uppercase tracking-wider text-ink-muted">
                        Total Landed Cost
                      </span>
                      <strong className="text-navy font-mono block truncate">
                        {formatINR(cost.total_landed_cost_inr)}
                      </strong>
                      <span
                        className={
                          withinBudget === true
                            ? "block text-[10px] font-medium text-status-success"
                            : withinBudget === false
                            ? "block text-[10px] font-medium text-status-risk"
                            : "block text-[10px] text-ink-muted"
                        }
                      >
                        {withinBudget === true
                          ? cost.remaining_budget_inr != null
                            ? `Within budget (${formatINR(cost.remaining_budget_inr)} left)`
                            : "Within budget"
                          : withinBudget === false
                          ? "Exceeds budget cap"
                          : "Incl. GST & freight"}
                      </span>
                    </div>

                    <div className="min-w-0">
                      <span className="block text-[10px] uppercase tracking-wider text-ink-muted">
                        Estimated Delivery
                      </span>
                      <strong className="text-navy font-mono block">
                        {formatIndianDate(deliv.estimated_delivery_date)}
                      </strong>
                      <span
                        className={
                          meetsDeadline === true
                            ? "block text-[10px] font-medium text-status-success"
                            : meetsDeadline === false
                            ? "block text-[10px] font-medium text-status-risk"
                            : "block text-[10px] text-ink-muted"
                        }
                      >
                        {meetsDeadline === true
                          ? "Meets schedule"
                          : meetsDeadline === false
                          ? "Misses deadline"
                          : isSupplierConfirmed
                          ? "Supplier confirmed"
                          : "Catalog lead time"}
                      </span>
                    </div>

                    <div className="min-w-0">
                      <span className="block text-[10px] uppercase tracking-wider text-ink-muted">
                        Spec &amp; Reliability
                      </span>
                      <strong className="text-navy block truncate" title={specLabel}>
                        {specLabel}
                      </strong>
                      <span className="block text-[10px] text-ink-muted">
                        {c.on_time_delivery_pct != null
                          ? `${c.on_time_delivery_pct}% on-time history`
                          : "History not recorded"}
                      </span>
                    </div>
                  </div>

                  {unverified.length > 0 && (
                    <div className="rounded border border-status-warning/35 bg-status-warning-bg/50 px-2 py-1 text-[10.5px] text-status-warning-ink">
                      Pending verification: {unverified.join(", ")}
                    </div>
                  )}

                  <div className="rounded-control bg-beige/45 px-2.5 py-2 text-[11px] text-ink leading-relaxed">
                    <span className="font-semibold text-navy">Why recommended: </span>
                    {opt.rationale}
                    {!isConfirmedQuote && (
                      <span className="block mt-1 text-[10px] text-ink-muted">
                        Basis: Catalog estimate — request a binding RFQ before final award.
                      </span>
                    )}
                  </div>
                </div>

                <div className="flex gap-2 pt-2.5 border-t border-sand">
                  <button
                    type="button"
                    disabled={busyKey !== null || !onPrepareRfq}
                    onClick={() => void handleAction("rfq", c, onPrepareRfq)}
                    data-testid={`send-rfq-btn-${c.sku_id}`}
                    className="flex-1 inline-flex items-center justify-center gap-1 rounded-control border border-navy bg-white px-2.5 py-1.5 text-[11.5px] font-semibold text-navy hover:bg-beige disabled:opacity-50 cursor-pointer"
                  >
                    <Send className="h-3 w-3" />
                    <span>{busyKey === `rfq-${c.sku_id}` ? "Preparing..." : "Draft RFQ"}</span>
                  </button>
                  <button
                    type="button"
                    disabled={busyKey !== null || !onPreparePo}
                    onClick={() => void handleAction("po", c, onPreparePo)}
                    data-testid={`approve-po-btn-${c.sku_id}`}
                    className="flex-1 inline-flex items-center justify-center gap-1 rounded-control bg-navy px-2.5 py-1.5 text-[11.5px] font-semibold text-white hover:bg-navy-deep disabled:opacity-50 cursor-pointer"
                  >
                    <ShoppingCart className="h-3 w-3" />
                    <span>{busyKey === `po-${c.sku_id}` ? "Checking..." : "PO Preview"}</span>
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      ) : (
        <div className="rounded-card border border-status-risk/40 bg-status-risk-bg p-3.5 text-xs text-status-risk space-y-1">
          <div className="flex items-center gap-1.5 font-bold">
            <AlertTriangle className="h-3.5 w-3.5" />
            <span>No Vendor Satisfies All Mandatory Constraints</span>
          </div>
          {remediations.map((rem, idx) => (
            <div key={idx}>• {rem}</div>
          ))}
        </div>
      )}

      {excluded.length > 0 && (
        <details className="rounded-card border border-sand bg-beige/60 px-3.5 py-2.5 text-[11.5px]">
          <summary className="font-semibold text-navy cursor-pointer">
            Non-Compliant &amp; Excluded Alternatives ({excluded.length} disqualified — not recommended even if lower priced)
          </summary>
          <div className="mt-2 space-y-1.5">
            {excluded.slice(0, 6).map((ex: any) => {
              const failedList: string[] = Array.isArray(ex.failed_constraints)
                ? ex.failed_constraints
                : [];
              const isSpecNonCompliant =
                ex.spec_match?.classification === "INCOMPATIBLE" ||
                failedList.some((f) =>
                  /\b(spec|technical|certif|standard|incompatible|rating|voltage|capacity|mandatory|compliance)\b/i.test(
                    String(f)
                  )
                );
              return (
                <div
                  key={ex.sku_id}
                  className="flex flex-wrap items-center justify-between gap-2 rounded bg-white px-2.5 py-1.5 border border-sand/60"
                >
                  <div className="flex flex-wrap items-center gap-1.5 min-w-0">
                    <span
                      className={
                        isSpecNonCompliant
                          ? "rounded bg-status-risk-bg px-1.5 py-0.5 text-[10px] font-bold uppercase tracking-wider text-status-risk shrink-0"
                          : "rounded bg-status-warning-bg px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-status-warning-ink shrink-0"
                      }
                    >
                      {isSpecNonCompliant ? "Non-Compliant" : "Excluded"}
                    </span>
                    <span className="font-medium text-navy break-words">
                      {ex.vendor_name} (<span className="font-mono text-[10.5px]">{ex.sku_id}</span>) ·{" "}
                      {formatINR(ex.cost?.total_landed_cost_inr)}
                    </span>
                  </div>
                  <span className="text-status-risk text-[11px] break-words">
                    {failedList.join(" · ") || "Failed mandatory project constraints"}
                  </span>
                </div>
              );
            })}
          </div>
        </details>
      )}
    </div>
  );
}

export interface SourcingCardActions {
  onPrepareRfq?: (target: SourcingCardActionTarget) => Promise<void> | void;
  onPreparePo?: (target: SourcingCardActionTarget) => Promise<void> | void;
  onConfirmPo?: (poPreview: Record<string, any>) => Promise<void> | void;
}

export function SourcingChatSection({
  res,
  actions,
}: {
  res: { sourcing_result?: Record<string, any> | null; po_preview?: Record<string, any> | null };
  actions?: SourcingCardActions;
}) {
  if (!res.sourcing_result && !res.po_preview) return null;
  return (
    <div className="space-y-3">
      {res.sourcing_result && (
        <SourcingRecommendationCards
          sourcingResult={res.sourcing_result}
          onPrepareRfq={actions?.onPrepareRfq}
          onPreparePo={actions?.onPreparePo}
        />
      )}
      {res.po_preview && (
        <PurchaseOrderPreviewCard
          poPreview={res.po_preview}
          onConfirmPo={actions?.onConfirmPo}
        />
      )}
    </div>
  );
}

export function PurchaseOrderPreviewCard({
  poPreview,
  onConfirmPo,
}: {
  poPreview: Record<string, any>;
  onConfirmPo?: (poPreview: Record<string, any>) => Promise<void> | void;
}) {
  const [confirming, setConfirming] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const isConfirmed = Boolean(poPreview.po_id);

  const handleConfirm = async () => {
    if (!onConfirmPo || confirming || isConfirmed) return;
    setErr(null);
    setConfirming(true);
    try {
      await onConfirmPo(poPreview);
    } catch (e: any) {
      setErr(e?.message || "Purchase Order approval failed.");
    } finally {
      setConfirming(false);
    }
  };

  return (
    <div
      data-testid="chat-po-preview-card"
      className="rounded-card border border-sand bg-paper p-4 space-y-3 shadow-soft"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-sand pb-2">
        <div className="flex items-center gap-2 text-navy font-heading text-sm font-bold">
          {isConfirmed ? (
            <CheckCircle2 className="h-4 w-4 text-status-ok" />
          ) : (
            <ShieldCheck className="h-4 w-4 text-gold-ink" />
          )}
          <span>
            {isConfirmed
              ? `Purchase Order Issued · ${poPreview.po_id}`
              : "Purchase Order Approval Preview"}
          </span>
        </div>
        <span className="rounded-full bg-navy/10 px-2.5 py-0.5 text-[10.5px] font-semibold text-navy">
          {poPreview.duplicate_suppressed
            ? "Duplicate Prevented"
            : String(poPreview.status || "PENDING_APPROVAL").replace(/_/g, " ")}
        </span>
      </div>

      <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 text-xs">
        <div>
          <span className="block text-[10.5px] text-ink-muted">Vendor</span>
          <strong className="text-navy">{poPreview.vendor_name}</strong>
        </div>
        <div>
          <span className="block text-[10.5px] text-ink-muted">Product / SKU</span>
          <strong className="text-navy font-mono">
            {poPreview.sku_id} ({poPreview.quantity} {poPreview.unit || "unit"})
          </strong>
        </div>
        <div>
          <span className="block text-[10.5px] text-ink-muted">Total Landed Cost</span>
          <strong className="text-navy font-mono">
            {formatINR(poPreview.total_landed_cost_inr)}
          </strong>
        </div>
        <div>
          <span className="block text-[10.5px] text-ink-muted">Promised Arrival</span>
          <strong className="text-navy font-mono">
            {formatIndianDate(poPreview.promised_delivery_date)}
          </strong>
        </div>
      </div>

      {err && <p className="text-[11px] text-status-risk">{err}</p>}

      {!isConfirmed && onConfirmPo && (
        <div className="flex items-center justify-end gap-2 pt-1">
          <button
            type="button"
            disabled={confirming}
            onClick={() => void handleConfirm()}
            data-testid="confirm-issue-po-btn"
            className="inline-flex items-center gap-1.5 rounded-control bg-navy px-3.5 py-2 text-xs font-semibold text-white hover:bg-navy-deep disabled:opacity-50 cursor-pointer"
          >
            <PackageCheck className="h-3.5 w-3.5" />
            <span>{confirming ? "Issuing Purchase Order..." : "Confirm & Issue PO"}</span>
          </button>
        </div>
      )}
    </div>
  );
}
