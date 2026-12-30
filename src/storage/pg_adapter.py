"""PostgreSQL (Supabase) compatibility adapter & schema for StateStore."""
from __future__ import annotations

import logging
import os
import re
import threading
import time
import weakref
from contextlib import contextmanager
from typing import Any, Iterator, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout

from src.utils.errors import (
    DatabaseConfigError,
    DatabaseTimeoutError,
    DatabaseUnavailableError,
    sanitize_error_text,
)

log = logging.getLogger("amber.db")


def is_postgres_dsn(target: Any) -> bool:
    if not target:
        return False
    s = str(target).strip().lower()
    return s.startswith("postgresql://") or s.startswith("postgres://")


def normalize_postgres_dsn(dsn: str) -> str:
    """Validate PostgreSQL DSN and enforce sslmode=require for Supabase hosts when omitted."""
    cleaned = (dsn or "").strip().strip('"').strip("'").strip()
    if not is_postgres_dsn(cleaned):
        raise DatabaseConfigError(
            "DATABASE_URL must be a valid PostgreSQL URI (postgresql://...)."
        )
    parts = urlsplit(cleaned)
    host = (parts.hostname or "").strip()
    if not host:
        raise DatabaseConfigError("DATABASE_URL is missing a valid database hostname.")

    host_low = host.lower()
    is_supabase = host_low.endswith(".supabase.co") or host_low.endswith(".pooler.supabase.com")
    is_vercel = bool(os.getenv("VERCEL") or os.getenv("VERCEL_ENV"))

    if is_vercel and host_low.startswith("db.") and host_low.endswith(".supabase.co"):
        log.warning(
            "DATABASE_URL uses Supabase direct host '%s' on Vercel serverless. "
            "Supabase direct hosts are IPv6-only; switch to the IPv4 Session/Transaction Pooler URI "
            "(aws-<n>-<region>.pooler.supabase.com:5432 or :6543 with user 'postgres.<project-ref>') to prevent DNS/PoolTimeout failures.",
            host,
        )

    query_items = dict(parse_qsl(parts.query, keep_blank_values=True))
    if is_supabase and "sslmode" not in query_items:
        query_items["sslmode"] = "require"
        new_query = urlencode(query_items)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, ""))
    return cleaned


def _translate_pg_error(exc: BaseException, masked_dsn: str) -> Exception:
    """Convert raw psycopg / pool exceptions into typed, credential-safe backend errors."""
    if isinstance(exc, (DatabaseConfigError, DatabaseTimeoutError, DatabaseUnavailableError)):
        return exc
    if isinstance(exc, PoolTimeout):
        log.error("PostgreSQL pool timeout for %s: %s", masked_dsn, sanitize_error_text(exc))
        return DatabaseTimeoutError(
            "Timed out waiting for a PostgreSQL connection. Verify Supabase database availability and pooler configuration."
        )
    if isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError)):
        safe = sanitize_error_text(exc)
        low = safe.lower()
        log.error("PostgreSQL operational error for %s: %s", masked_dsn, safe)
        if "password authentication failed" in low:
            return DatabaseUnavailableError(
                "Database authentication failed. Check the DATABASE_URL username and password.",
                error_code="database_authentication_error",
                retryable=False,
            )
        if any(tok in low for tok in ("failed to resolve host", "getaddrinfo", "enotfound", "tenant/user")):
            return DatabaseUnavailableError(
                "Cannot resolve or locate the configured Supabase PostgreSQL host. "
                "Verify the Supabase project is active (not paused) and uses an IPv4 Pooler URI on serverless deployments."
            )
        return DatabaseUnavailableError(
            "Unable to communicate with Supabase PostgreSQL. Please retry shortly."
        )
    return exc


def mask_postgres_dsn(dsn: str) -> str:
    """Return connection URL with password redacted for logs, UI, and reports."""
    try:
        parts = urlsplit(dsn.strip())
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
        user = parts.username or "postgres"
        netloc = f"{user}:***@{host}{port}" if parts.password is not None else f"{user}@{host}{port}"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))
    except Exception:
        return "postgresql://***"


POSTGRES_SCHEMA_SQL = """
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS jobs (
    job_id               TEXT PRIMARY KEY,
    thread_id            TEXT NOT NULL UNIQUE,
    objective            TEXT NOT NULL,
    status               TEXT NOT NULL,
    current_sim_day      INTEGER NOT NULL DEFAULT 1,
    as_of_date           TEXT NOT NULL,
    confidence_threshold DOUBLE PRECISION NOT NULL DEFAULT 0.75,
    plan_version         INTEGER NOT NULL DEFAULT 0,
    final_report_json    TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plan_headers (
    job_id               TEXT NOT NULL,
    plan_version         INTEGER NOT NULL,
    goal_summary         TEXT NOT NULL,
    replan_reason        TEXT,
    created_at           TEXT NOT NULL,
    PRIMARY KEY (job_id, plan_version),
    FOREIGN KEY (job_id) REFERENCES jobs(job_id)
);

CREATE TABLE IF NOT EXISTS task_steps (
    job_id               TEXT NOT NULL,
    step_id              TEXT NOT NULL,
    plan_version         INTEGER NOT NULL,
    title                TEXT NOT NULL,
    description          TEXT NOT NULL,
    step_kind            TEXT NOT NULL,
    target_name          TEXT NOT NULL,
    tool_name            TEXT,
    depends_on_json      TEXT NOT NULL,
    inputs_json          TEXT NOT NULL,
    status               TEXT NOT NULL,
    idempotency_key      TEXT,
    retry_count          INTEGER NOT NULL DEFAULT 0,
    max_retries          INTEGER NOT NULL DEFAULT 2,
    assigned_specialist  TEXT,
    verification_json    TEXT,
    output_json          TEXT,
    output_summary       TEXT,
    confidence           DOUBLE PRECISION,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    PRIMARY KEY (job_id, step_id, plan_version),
    FOREIGN KEY (job_id) REFERENCES jobs(job_id)
);

CREATE TABLE IF NOT EXISTS action_log (
    log_id               BIGSERIAL PRIMARY KEY,
    job_id               TEXT NOT NULL,
    step_id              TEXT,
    simulated_day        INTEGER NOT NULL,
    actor                TEXT NOT NULL,
    action_type          TEXT NOT NULL,
    idempotency_key      TEXT,
    status               TEXT NOT NULL,
    request_json         TEXT NOT NULL,
    response_json        TEXT,
    approval_id          TEXT,
    latency_ms           INTEGER DEFAULT 0,
    cost_usd             DOUBLE PRECISION DEFAULT 0.0,
    created_at           TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES jobs(job_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_action_log_executed_idem
    ON action_log(idempotency_key)
    WHERE idempotency_key IS NOT NULL AND status = 'EXECUTED';

CREATE INDEX IF NOT EXISTS idx_action_log_job ON action_log(job_id, log_id);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id           TEXT PRIMARY KEY,
    job_id                TEXT NOT NULL,
    step_id               TEXT NOT NULL,
    reason                TEXT NOT NULL,
    idempotency_key       TEXT,
    summary               TEXT NOT NULL,
    proposed_action_json  TEXT NOT NULL,
    sources_json          TEXT NOT NULL,
    confidence            DOUBLE PRECISION NOT NULL,
    status                TEXT NOT NULL,
    human_note            TEXT,
    override_payload_json TEXT,
    created_at            TEXT NOT NULL,
    decided_at            TEXT,
    FOREIGN KEY (job_id) REFERENCES jobs(job_id)
);

CREATE TABLE IF NOT EXISTS citations (
    citation_id          BIGSERIAL PRIMARY KEY,
    job_id               TEXT NOT NULL,
    step_id              TEXT NOT NULL,
    entity_id            TEXT,
    source_type          TEXT NOT NULL,
    document             TEXT NOT NULL,
    locator              TEXT NOT NULL,
    excerpt              TEXT NOT NULL,
    verified             INTEGER NOT NULL DEFAULT 0,
    created_at           TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES jobs(job_id)
);

CREATE TABLE IF NOT EXISTS disagreements (
    conflict_id          TEXT PRIMARY KEY,
    job_id               TEXT NOT NULL,
    entity_id            TEXT NOT NULL,
    specialist_a         TEXT NOT NULL,
    claim_a              TEXT NOT NULL,
    sources_a_json       TEXT NOT NULL,
    specialist_b         TEXT NOT NULL,
    claim_b              TEXT NOT NULL,
    sources_b_json       TEXT NOT NULL,
    status               TEXT NOT NULL,
    resolution_rationale TEXT,
    approval_id          TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES jobs(job_id)
);

CREATE TABLE IF NOT EXISTS processed_events (
    event_id             TEXT PRIMARY KEY,
    job_id               TEXT NOT NULL,
    simulated_day        INTEGER NOT NULL,
    event_type           TEXT NOT NULL,
    description          TEXT NOT NULL,
    payload_json         TEXT NOT NULL,
    status               TEXT NOT NULL,
    replan_triggered     INTEGER NOT NULL DEFAULT 0,
    processed_at         TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES jobs(job_id)
);

CREATE TABLE IF NOT EXISTS llm_runs (
    run_id               BIGSERIAL PRIMARY KEY,
    job_id               TEXT NOT NULL,
    step_id              TEXT,
    node_name            TEXT NOT NULL,
    provider             TEXT NOT NULL,
    model_name           TEXT NOT NULL,
    tier                 TEXT NOT NULL,
    prompt_tokens        INTEGER NOT NULL,
    completion_tokens    INTEGER NOT NULL,
    latency_ms           INTEGER NOT NULL,
    cost_usd             DOUBLE PRECISION NOT NULL,
    cache_hit            INTEGER NOT NULL DEFAULT 0,
    degraded_from_model  TEXT,
    created_at           TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES jobs(job_id)
);

CREATE TABLE IF NOT EXISTS vendor_notes (
    vendor_id            TEXT PRIMARY KEY,
    vendor_name          TEXT NOT NULL,
    avg_reply_days       DOUBLE PRECISION,
    reliability_score    DOUBLE PRECISION,
    notes_json           TEXT NOT NULL,
    last_updated_day     INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    conversation_id      TEXT PRIMARY KEY,
    session_id           TEXT NOT NULL,
    user_id              TEXT DEFAULT 'guest',
    title                TEXT NOT NULL,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    deleted              INTEGER NOT NULL DEFAULT 0
);

ALTER TABLE conversations ADD COLUMN IF NOT EXISTS user_id TEXT DEFAULT 'guest';

CREATE INDEX IF NOT EXISTS idx_conversations_updated
    ON conversations(deleted, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_conversations_user
    ON conversations(user_id, session_id, deleted, updated_at DESC);

CREATE TABLE IF NOT EXISTS conversation_memory (
    conversation_id      TEXT PRIMARY KEY,
    user_id              TEXT NOT NULL DEFAULT 'guest',
    session_id           TEXT NOT NULL DEFAULT 'CHAT-ALPHA-MAIN',
    state_json           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    FOREIGN KEY (conversation_id) REFERENCES conversations(conversation_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_conv_memory_user
    ON conversation_memory(user_id, conversation_id);

CREATE TABLE IF NOT EXISTS messages (
    message_id           TEXT PRIMARY KEY,
    conversation_id      TEXT NOT NULL,
    role                 TEXT NOT NULL,
    content              TEXT NOT NULL,
    payload_json         TEXT,
    created_at           TEXT NOT NULL,
    FOREIGN KEY (conversation_id) REFERENCES conversations(conversation_id)
);

CREATE INDEX IF NOT EXISTS idx_messages_conv
    ON messages(conversation_id, created_at ASC);

CREATE TABLE IF NOT EXISTS waiting_vendor_replies (
    wait_id                 TEXT PRIMARY KEY,
    job_id                  TEXT NOT NULL,
    approval_id             TEXT NOT NULL,
    material_id             TEXT NOT NULL,
    material_name           TEXT NOT NULL,
    vendor_id               TEXT NOT NULL,
    vendor_name             TEXT NOT NULL,
    to_email                TEXT NOT NULL,
    po_number               TEXT NOT NULL,
    idempotency_key         TEXT NOT NULL UNIQUE,
    sent_sim_day            INTEGER NOT NULL,
    sent_date               TEXT NOT NULL,
    reply_by_date           TEXT NOT NULL,
    status                  TEXT NOT NULL,
    dependent_step_ids_json TEXT NOT NULL,
    reply_outcome           TEXT,
    vendor_reply_json       TEXT,
    updated_range_json      TEXT,
    replan_summary          TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES jobs(job_id)
);

CREATE INDEX IF NOT EXISTS idx_waiting_replies_job
    ON waiting_vendor_replies(job_id, status);

CREATE TABLE IF NOT EXISTS uploaded_documents (
    doc_id                TEXT PRIMARY KEY,
    session_id            TEXT NOT NULL,
    filename              TEXT NOT NULL,
    file_type             TEXT NOT NULL,
    file_size_bytes       BIGINT NOT NULL,
    page_count            INTEGER NOT NULL DEFAULT 1,
    summary               TEXT NOT NULL,
    raw_text              TEXT NOT NULL,
    structured_facts_json TEXT NOT NULL,
    vendor_contacts_json  TEXT NOT NULL,
    created_at            TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_uploaded_docs_session
    ON uploaded_documents(session_id, created_at DESC);

CREATE TABLE IF NOT EXISTS vendor_contacts_memory (
    contact_id           TEXT PRIMARY KEY,
    session_id           TEXT NOT NULL,
    vendor_name          TEXT NOT NULL,
    vendor_id            TEXT,
    contact_person       TEXT,
    email                TEXT,
    phone                TEXT,
    role_or_trade        TEXT,
    offered_product      TEXT,
    quoted_price_inr     BIGINT,
    lead_time_days       INTEGER,
    notes                TEXT,
    source_doc_id        TEXT,
    source_doc_name      TEXT NOT NULL,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_vendor_contacts_session
    ON vendor_contacts_memory(session_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS vendor_budget_alerts (
    alert_id           TEXT PRIMARY KEY,
    session_id         TEXT NOT NULL,
    vendor_name        TEXT NOT NULL,
    vendor_id          TEXT,
    product_or_scope   TEXT NOT NULL,
    sent_budget_inr    BIGINT,
    revised_budget_inr BIGINT,
    increase_inr       BIGINT,
    increase_pct       DOUBLE PRECISION,
    reason             TEXT,
    source_channel     TEXT NOT NULL DEFAULT 'upload',
    source_ref         TEXT,
    status             TEXT NOT NULL DEFAULT 'PENDING_REMINDER',
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_budget_alerts_session
    ON vendor_budget_alerts(session_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS users (
    user_id        TEXT PRIMARY KEY,
    full_name      TEXT NOT NULL,
    email          TEXT NOT NULL UNIQUE,
    role_title     TEXT NOT NULL DEFAULT '',
    company        TEXT NOT NULL DEFAULT '',
    password_hash  TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_sessions (
    token          TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS floor_progress_updates (
    session_id          TEXT NOT NULL,
    floor_id            TEXT NOT NULL,
    pct_complete        DOUBLE PRECISION NOT NULL,
    status              TEXT NOT NULL,
    plain_status        TEXT NOT NULL,
    work_done_json      TEXT NOT NULL DEFAULT '[]',
    work_remaining_json TEXT NOT NULL DEFAULT '[]',
    note                TEXT,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (session_id, floor_id)
);

CREATE INDEX IF NOT EXISTS idx_floor_progress_session
    ON floor_progress_updates(session_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS vendor_quotations (
    quote_id               TEXT PRIMARY KEY,
    job_id                 TEXT NOT NULL,
    rfq_batch_id           TEXT NOT NULL,
    package_or_item        TEXT NOT NULL,
    vendor_id              TEXT NOT NULL,
    vendor_name            TEXT NOT NULL,
    quoted_amount_inr      BIGINT NOT NULL DEFAULT 0,
    delivery_days          INTEGER,
    proposed_delivery_date TEXT,
    specs_summary          TEXT,
    spec_compliant         INTEGER DEFAULT 1,
    revision_no            INTEGER NOT NULL DEFAULT 1,
    price_change_pct       DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    email_id               TEXT,
    received_sim_day       INTEGER NOT NULL DEFAULT 1,
    status                 TEXT NOT NULL,
    raw_payload_json       TEXT NOT NULL DEFAULT '{}',
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_vendor_quotations_batch
    ON vendor_quotations(rfq_batch_id, vendor_id, revision_no DESC);

CREATE INDEX IF NOT EXISTS idx_vendor_quotations_job
    ON vendor_quotations(job_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS rfq_barriers (
    rfq_batch_id              TEXT PRIMARY KEY,
    job_id                    TEXT NOT NULL,
    session_id                TEXT NOT NULL,
    package_or_item           TEXT NOT NULL,
    expected_vendor_ids_json  TEXT NOT NULL,
    received_vendor_ids_json  TEXT NOT NULL DEFAULT '[]',
    budget_limit_inr          BIGINT,
    deadline_date             TEXT,
    due_sim_day               INTEGER,
    status                    TEXT NOT NULL,
    created_at                TEXT NOT NULL,
    updated_at                TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rfq_barriers_job
    ON rfq_barriers(job_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS payment_approvals (
    payment_id       TEXT PRIMARY KEY,
    job_id           TEXT NOT NULL,
    po_number        TEXT NOT NULL,
    vendor_id        TEXT NOT NULL,
    vendor_name      TEXT NOT NULL,
    amount_inr       BIGINT NOT NULL DEFAULT 0,
    approval_id      TEXT,
    reply_email_id   TEXT,
    status           TEXT NOT NULL,
    approved_by      TEXT,
    approved_at      TEXT,
    created_at       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_payment_approvals_job
    ON payment_approvals(job_id, status, created_at DESC);

CREATE TABLE IF NOT EXISTS knowledge_chunks (
    chunk_id      TEXT PRIMARY KEY,
    source_table  TEXT NOT NULL,
    source_doc_id TEXT NOT NULL,
    title         TEXT NOT NULL DEFAULT '',
    chunk_text    TEXT NOT NULL,
    embedding     vector(768),
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_doc
    ON knowledge_chunks(source_table, source_doc_id);

CREATE TABLE IF NOT EXISTS eco_organizations (
    org_id          TEXT PRIMARY KEY,
    org_name        TEXT NOT NULL,
    industry        TEXT NOT NULL,
    headquarters    TEXT NOT NULL,
    currency        TEXT NOT NULL DEFAULT 'INR',
    synthetic_tag   TEXT NOT NULL DEFAULT 'SYNTHETIC_DEMO'
);

CREATE TABLE IF NOT EXISTS eco_departments (
    dept_id              TEXT PRIMARY KEY,
    org_id               TEXT NOT NULL REFERENCES eco_organizations(org_id),
    dept_name            TEXT NOT NULL,
    manager_name         TEXT NOT NULL,
    allocated_budget_inr BIGINT NOT NULL,
    committed_budget_inr BIGINT NOT NULL DEFAULT 0,
    spent_budget_inr     BIGINT NOT NULL DEFAULT 0,
    synthetic_tag        TEXT NOT NULL DEFAULT 'SYNTHETIC_DEMO'
);

CREATE TABLE IF NOT EXISTS eco_warehouses (
    warehouse_id             TEXT PRIMARY KEY,
    org_id                   TEXT NOT NULL REFERENCES eco_organizations(org_id),
    name                     TEXT NOT NULL,
    city                     TEXT NOT NULL,
    region                   TEXT NOT NULL,
    capacity_utilization_pct DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    manager_name             TEXT NOT NULL,
    synthetic_tag            TEXT NOT NULL DEFAULT 'SYNTHETIC_DEMO'
);

CREATE TABLE IF NOT EXISTS eco_vendors (
    vendor_id                        TEXT PRIMARY KEY,
    company_name                     TEXT NOT NULL,
    supplier_category                TEXT NOT NULL,
    city                             TEXT NOT NULL,
    country                          TEXT NOT NULL DEFAULT 'India',
    contact_name                     TEXT NOT NULL,
    email                            TEXT NOT NULL,
    phone                            TEXT NOT NULL,
    approved_status                  TEXT NOT NULL DEFAULT 'APPROVED',
    certifications_json              TEXT NOT NULL DEFAULT '[]',
    manufacturing_capabilities_json  TEXT NOT NULL DEFAULT '[]',
    service_regions_json             TEXT NOT NULL DEFAULT '[]',
    payment_terms                    TEXT NOT NULL,
    contract_ref                     TEXT NOT NULL,
    risk_classification              TEXT NOT NULL,
    response_time_hours              INTEGER NOT NULL DEFAULT 12,
    after_sales_score                DOUBLE PRECISION NOT NULL DEFAULT 85.0,
    on_time_delivery_pct             DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    avg_delay_days                   DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    quality_acceptance_pct           DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    rejection_rate_pct               DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    order_fulfillment_pct            DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    historical_order_count           INTEGER NOT NULL DEFAULT 0,
    complaints_count                 INTEGER NOT NULL DEFAULT 0,
    synthetic_tag                    TEXT NOT NULL DEFAULT 'SYNTHETIC_DEMO'
);

CREATE TABLE IF NOT EXISTS eco_materials (
    material_id                  TEXT PRIMARY KEY,
    material_name                TEXT NOT NULL,
    category                     TEXT NOT NULL,
    sub_category                 TEXT NOT NULL,
    unit                         TEXT NOT NULL,
    specifications_json          TEXT NOT NULL DEFAULT '{}',
    material_grade               TEXT NOT NULL DEFAULT '',
    dimensions                   TEXT NOT NULL DEFAULT '',
    standards_json               TEXT NOT NULL DEFAULT '[]',
    certifications_required_json TEXT NOT NULL DEFAULT '[]',
    required_quantity            INTEGER NOT NULL DEFAULT 0,
    required_delivery_date       TEXT NOT NULL,
    current_inventory            INTEGER NOT NULL DEFAULT 0,
    safety_stock                 INTEGER NOT NULL DEFAULT 0,
    reorder_level                INTEGER NOT NULL DEFAULT 0,
    warehouse_id                 TEXT NOT NULL REFERENCES eco_warehouses(warehouse_id),
    dept_id                      TEXT NOT NULL REFERENCES eco_departments(dept_id),
    criticality                  TEXT NOT NULL DEFAULT 'HIGH',
    approved_substitutes_json    TEXT NOT NULL DEFAULT '[]',
    benchmark_unit_price_inr     BIGINT NOT NULL DEFAULT 0,
    synthetic_tag                TEXT NOT NULL DEFAULT 'SYNTHETIC_DEMO'
);

CREATE TABLE IF NOT EXISTS eco_vendor_catalog (
    sku_id                   TEXT PRIMARY KEY,
    vendor_id                TEXT NOT NULL REFERENCES eco_vendors(vendor_id),
    material_id              TEXT NOT NULL REFERENCES eco_materials(material_id),
    vendor_sku               TEXT NOT NULL,
    product_name             TEXT NOT NULL,
    category                 TEXT NOT NULL,
    manufacturer             TEXT NOT NULL,
    model_number             TEXT NOT NULL,
    specifications_json      TEXT NOT NULL DEFAULT '{}',
    material_grade           TEXT NOT NULL DEFAULT '',
    dimensions               TEXT NOT NULL DEFAULT '',
    certifications_json      TEXT NOT NULL DEFAULT '[]',
    quality_standards_json   TEXT NOT NULL DEFAULT '[]',
    available_stock          INTEGER NOT NULL DEFAULT 0,
    reserved_stock           INTEGER NOT NULL DEFAULT 0,
    moq                      INTEGER NOT NULL DEFAULT 1,
    max_supply_capacity      INTEGER NOT NULL DEFAULT 100,
    unit_price_inr           BIGINT NOT NULL,
    discount_tiers_json      TEXT NOT NULL DEFAULT '[]',
    tax_rate_pct             DOUBLE PRECISION NOT NULL DEFAULT 18.0,
    transportation_charge_inr BIGINT NOT NULL DEFAULT 0,
    installation_charge_inr  BIGINT NOT NULL DEFAULT 0,
    lead_time_days           INTEGER NOT NULL DEFAULT 14,
    expedited_available      INTEGER NOT NULL DEFAULT 0,
    expedited_lead_time_days INTEGER,
    expedited_surcharge_inr  BIGINT NOT NULL DEFAULT 0,
    estimated_delivery_date  TEXT NOT NULL,
    warranty_months          INTEGER NOT NULL DEFAULT 12,
    return_policy            TEXT NOT NULL DEFAULT '15-day replacement for verified defects',
    payment_terms            TEXT NOT NULL DEFAULT 'Net 30',
    quotation_valid_until    TEXT NOT NULL,
    partial_delivery_allowed INTEGER NOT NULL DEFAULT 1,
    delivery_confidence      TEXT NOT NULL DEFAULT 'ESTIMATED_SCHEDULE',
    updated_at               TEXT NOT NULL,
    synthetic_tag            TEXT NOT NULL DEFAULT 'SYNTHETIC_DEMO'
);

CREATE INDEX IF NOT EXISTS idx_eco_catalog_mat_ven
    ON eco_vendor_catalog(material_id, vendor_id);

CREATE TABLE IF NOT EXISTS eco_purchase_requisitions (
    pr_id             TEXT PRIMARY KEY,
    dept_id           TEXT NOT NULL REFERENCES eco_departments(dept_id),
    material_id       TEXT NOT NULL REFERENCES eco_materials(material_id),
    warehouse_id      TEXT NOT NULL REFERENCES eco_warehouses(warehouse_id),
    requested_by      TEXT NOT NULL,
    quantity          INTEGER NOT NULL,
    unit              TEXT NOT NULL,
    budget_limit_inr  BIGINT NOT NULL,
    required_date     TEXT NOT NULL,
    priority          TEXT NOT NULL,
    status            TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    synthetic_tag     TEXT NOT NULL DEFAULT 'SYNTHETIC_DEMO'
);

CREATE TABLE IF NOT EXISTS eco_rfqs (
    rfq_id                 TEXT PRIMARY KEY,
    pr_id                  TEXT REFERENCES eco_purchase_requisitions(pr_id),
    material_id            TEXT NOT NULL REFERENCES eco_materials(material_id),
    requested_by_user_id   TEXT NOT NULL DEFAULT 'guest',
    quantity               INTEGER NOT NULL,
    budget_limit_inr       BIGINT,
    deadline_date          TEXT,
    invited_vendor_ids_json TEXT NOT NULL DEFAULT '[]',
    requirements_json      TEXT NOT NULL DEFAULT '{}',
    status                 TEXT NOT NULL,
    created_at             TEXT NOT NULL,
    synthetic_tag          TEXT NOT NULL DEFAULT 'SYNTHETIC_DEMO'
);

CREATE TABLE IF NOT EXISTS eco_quotations (
    quote_id                  TEXT PRIMARY KEY,
    rfq_id                    TEXT NOT NULL REFERENCES eco_rfqs(rfq_id),
    vendor_id                 TEXT NOT NULL REFERENCES eco_vendors(vendor_id),
    material_id               TEXT NOT NULL REFERENCES eco_materials(material_id),
    sku_id                    TEXT NOT NULL REFERENCES eco_vendor_catalog(sku_id),
    unit_price_inr            BIGINT NOT NULL,
    quantity                  INTEGER NOT NULL,
    discount_pct              DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    tax_rate_pct              DOUBLE PRECISION NOT NULL DEFAULT 18.0,
    transportation_charge_inr BIGINT NOT NULL DEFAULT 0,
    installation_charge_inr   BIGINT NOT NULL DEFAULT 0,
    total_landed_cost_inr     BIGINT NOT NULL,
    lead_time_days            INTEGER NOT NULL,
    promised_delivery_date    TEXT NOT NULL,
    valid_until               TEXT NOT NULL,
    warranty_months           INTEGER NOT NULL DEFAULT 12,
    is_alternative            INTEGER NOT NULL DEFAULT 0,
    status                    TEXT NOT NULL,
    notes                     TEXT NOT NULL DEFAULT '',
    created_at                TEXT NOT NULL,
    synthetic_tag             TEXT NOT NULL DEFAULT 'SYNTHETIC_DEMO'
);

CREATE TABLE IF NOT EXISTS eco_purchase_orders (
    po_id                  TEXT PRIMARY KEY,
    pr_id                  TEXT REFERENCES eco_purchase_requisitions(pr_id),
    rfq_id                 TEXT REFERENCES eco_rfqs(rfq_id),
    quote_id               TEXT REFERENCES eco_quotations(quote_id),
    dept_id                TEXT NOT NULL REFERENCES eco_departments(dept_id),
    vendor_id              TEXT NOT NULL REFERENCES eco_vendors(vendor_id),
    warehouse_id           TEXT NOT NULL REFERENCES eco_warehouses(warehouse_id),
    created_by_user_id     TEXT NOT NULL DEFAULT 'system',
    order_date             TEXT NOT NULL,
    promised_delivery_date TEXT NOT NULL,
    revised_delivery_date  TEXT,
    actual_delivery_date   TEXT,
    status                 TEXT NOT NULL,
    vendor_acceptance      TEXT NOT NULL DEFAULT 'ACCEPTED',
    subtotal_inr           BIGINT NOT NULL,
    tax_inr                BIGINT NOT NULL,
    freight_inr            BIGINT NOT NULL,
    total_amount_inr       BIGINT NOT NULL,
    payment_terms          TEXT NOT NULL,
    idempotency_key        TEXT UNIQUE,
    synthetic_tag          TEXT NOT NULL DEFAULT 'SYNTHETIC_DEMO'
);

CREATE INDEX IF NOT EXISTS idx_eco_po_vendor
    ON eco_purchase_orders(vendor_id, status);

CREATE TABLE IF NOT EXISTS eco_po_lines (
    line_id         TEXT PRIMARY KEY,
    po_id           TEXT NOT NULL REFERENCES eco_purchase_orders(po_id) ON DELETE CASCADE,
    material_id     TEXT NOT NULL REFERENCES eco_materials(material_id),
    sku_id          TEXT REFERENCES eco_vendor_catalog(sku_id),
    ordered_qty     INTEGER NOT NULL,
    dispatched_qty  INTEGER NOT NULL DEFAULT 0,
    received_qty    INTEGER NOT NULL DEFAULT 0,
    accepted_qty    INTEGER NOT NULL DEFAULT 0,
    rejected_qty    INTEGER NOT NULL DEFAULT 0,
    unit_price_inr  BIGINT NOT NULL,
    line_total_inr  BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS eco_shipments (
    shipment_id            TEXT PRIMARY KEY,
    po_id                  TEXT NOT NULL REFERENCES eco_purchase_orders(po_id),
    vendor_id              TEXT NOT NULL REFERENCES eco_vendors(vendor_id),
    warehouse_id           TEXT NOT NULL REFERENCES eco_warehouses(warehouse_id),
    tracking_number        TEXT NOT NULL,
    carrier                TEXT NOT NULL,
    dispatch_date          TEXT NOT NULL,
    estimated_arrival_date TEXT NOT NULL,
    actual_arrival_date    TEXT,
    dispatched_qty         INTEGER NOT NULL,
    status                 TEXT NOT NULL,
    is_partial             INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS eco_inspections (
    inspection_id  TEXT PRIMARY KEY,
    po_id          TEXT NOT NULL REFERENCES eco_purchase_orders(po_id),
    shipment_id    TEXT NOT NULL REFERENCES eco_shipments(shipment_id),
    material_id    TEXT NOT NULL REFERENCES eco_materials(material_id),
    vendor_id      TEXT NOT NULL REFERENCES eco_vendors(vendor_id),
    inspector_name TEXT NOT NULL,
    inspected_qty  INTEGER NOT NULL,
    passed_qty     INTEGER NOT NULL,
    failed_qty     INTEGER NOT NULL,
    result         TEXT NOT NULL,
    defect_notes   TEXT NOT NULL DEFAULT '',
    inspected_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eco_invoices (
    invoice_id       TEXT PRIMARY KEY,
    po_id            TEXT NOT NULL REFERENCES eco_purchase_orders(po_id),
    vendor_id        TEXT NOT NULL REFERENCES eco_vendors(vendor_id),
    invoice_date     TEXT NOT NULL,
    due_date         TEXT NOT NULL,
    subtotal_inr     BIGINT NOT NULL,
    tax_inr          BIGINT NOT NULL,
    freight_inr      BIGINT NOT NULL,
    total_amount_inr BIGINT NOT NULL,
    paid_amount_inr  BIGINT NOT NULL DEFAULT 0,
    payment_status   TEXT NOT NULL,
    discrepancy_flag INTEGER NOT NULL DEFAULT 0,
    discrepancy_note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS eco_payments (
    payment_id     TEXT PRIMARY KEY,
    invoice_id     TEXT NOT NULL REFERENCES eco_invoices(invoice_id),
    po_id          TEXT NOT NULL REFERENCES eco_purchase_orders(po_id),
    vendor_id      TEXT NOT NULL REFERENCES eco_vendors(vendor_id),
    amount_inr     BIGINT NOT NULL,
    payment_date   TEXT NOT NULL,
    payment_method TEXT NOT NULL,
    status         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eco_delay_events (
    delay_id               TEXT PRIMARY KEY,
    po_id                  TEXT NOT NULL REFERENCES eco_purchase_orders(po_id),
    material_id            TEXT NOT NULL REFERENCES eco_materials(material_id),
    vendor_id              TEXT NOT NULL REFERENCES eco_vendors(vendor_id),
    original_promised_date TEXT NOT NULL,
    revised_delivery_date  TEXT NOT NULL,
    delay_days             INTEGER NOT NULL,
    affected_quantity      INTEGER NOT NULL,
    root_cause_category    TEXT NOT NULL,
    root_cause_detail      TEXT NOT NULL,
    cause_certainty        TEXT NOT NULL,
    business_impact        TEXT NOT NULL,
    corrective_action      TEXT NOT NULL,
    resolution_status      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eco_communications (
    comm_id      TEXT PRIMARY KEY,
    vendor_id    TEXT NOT NULL REFERENCES eco_vendors(vendor_id),
    po_id        TEXT REFERENCES eco_purchase_orders(po_id),
    rfq_id       TEXT REFERENCES eco_rfqs(rfq_id),
    material_id  TEXT REFERENCES eco_materials(material_id),
    direction    TEXT NOT NULL,
    message_type TEXT NOT NULL,
    subject      TEXT NOT NULL,
    body         TEXT NOT NULL,
    thread_id    TEXT NOT NULL,
    sent_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eco_sourcing_requests (
    req_id                  TEXT PRIMARY KEY,
    conversation_id         TEXT,
    user_id                 TEXT NOT NULL DEFAULT 'guest',
    raw_query               TEXT NOT NULL,
    requirements_json       TEXT NOT NULL,
    status                  TEXT NOT NULL,
    recommended_vendor_id   TEXT,
    recommended_sku_id      TEXT,
    evaluation_summary_json TEXT NOT NULL DEFAULT '{}',
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_eco_sourcing_user
    ON eco_sourcing_requests(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS pm_projects (
    project_id              TEXT PRIMARY KEY,
    org_id                  TEXT NOT NULL,
    project_name            TEXT NOT NULL,
    project_manager         TEXT NOT NULL,
    start_date              TEXT NOT NULL,
    planned_completion_date TEXT NOT NULL,
    status                  TEXT NOT NULL,
    timezone                TEXT NOT NULL DEFAULT 'Asia/Kolkata',
    allocated_budget_inr    BIGINT NOT NULL DEFAULT 0,
    spent_budget_inr        BIGINT NOT NULL DEFAULT 0,
    methodology_note        TEXT NOT NULL DEFAULT '',
    synthetic_tag           TEXT NOT NULL DEFAULT 'SYNTHETIC_DEMO'
);

CREATE TABLE IF NOT EXISTS pm_milestones (
    milestone_id  TEXT PRIMARY KEY,
    project_id    TEXT NOT NULL REFERENCES pm_projects(project_id),
    title         TEXT NOT NULL,
    owner_team    TEXT NOT NULL,
    planned_date  TEXT NOT NULL,
    actual_date   TEXT,
    status        TEXT NOT NULL,
    weight_pct    DOUBLE PRECISION NOT NULL DEFAULT 10.0,
    synthetic_tag TEXT NOT NULL DEFAULT 'SYNTHETIC_DEMO'
);

CREATE TABLE IF NOT EXISTS pm_tasks (
    task_id           TEXT PRIMARY KEY,
    project_id        TEXT NOT NULL REFERENCES pm_projects(project_id),
    department        TEXT NOT NULL,
    responsible_team  TEXT NOT NULL,
    task_name         TEXT NOT NULL,
    weight            DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    planned_total_qty DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    unit              TEXT NOT NULL DEFAULT 'unit',
    baseline_start    TEXT NOT NULL,
    baseline_end      TEXT NOT NULL,
    current_status    TEXT NOT NULL,
    synthetic_tag     TEXT NOT NULL DEFAULT 'SYNTHETIC_DEMO'
);

CREATE TABLE IF NOT EXISTS pm_daily_work_logs (
    log_id                 TEXT PRIMARY KEY,
    project_id             TEXT NOT NULL REFERENCES pm_projects(project_id),
    task_id                TEXT NOT NULL REFERENCES pm_tasks(task_id),
    work_date              TEXT NOT NULL,
    work_timestamp_utc     TEXT NOT NULL,
    department             TEXT NOT NULL,
    responsible_team       TEXT NOT NULL,
    planned_qty            DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    actual_qty             DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    completion_status      TEXT NOT NULL,
    progress_delta_pct     DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    material_id            TEXT,
    material_consumed_qty  DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    po_id                  TEXT,
    vendor_id              TEXT,
    variance_reason        TEXT NOT NULL DEFAULT '',
    evidence_ref           TEXT NOT NULL DEFAULT '',
    quality_status         TEXT NOT NULL DEFAULT 'PASSED',
    workforce_planned      INTEGER NOT NULL DEFAULT 0,
    workforce_actual       INTEGER NOT NULL DEFAULT 0,
    notes                  TEXT NOT NULL DEFAULT '',
    synthetic_tag          TEXT NOT NULL DEFAULT 'SYNTHETIC_DEMO'
);

CREATE INDEX IF NOT EXISTS idx_pm_worklogs_proj_date
    ON pm_daily_work_logs(project_id, work_date, work_timestamp_utc);

CREATE TABLE IF NOT EXISTS pm_daily_snapshots (
    snapshot_id               TEXT PRIMARY KEY,
    project_id                TEXT NOT NULL REFERENCES pm_projects(project_id),
    snapshot_date             TEXT NOT NULL,
    cumulative_completion_pct DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    planned_completion_pct    DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    daily_contribution_pct    DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    completed_tasks           INTEGER NOT NULL DEFAULT 0,
    in_progress_tasks         INTEGER NOT NULL DEFAULT 0,
    pending_tasks             INTEGER NOT NULL DEFAULT 0,
    blocked_tasks             INTEGER NOT NULL DEFAULT 0,
    total_tasks               INTEGER NOT NULL DEFAULT 0,
    actual_spent_inr          BIGINT NOT NULL DEFAULT 0,
    workday_type              TEXT NOT NULL DEFAULT 'NORMAL',
    synthetic_tag             TEXT NOT NULL DEFAULT 'SYNTHETIC_DEMO'
);

CREATE INDEX IF NOT EXISTS idx_pm_snapshots_proj_date
    ON pm_daily_snapshots(project_id, snapshot_date);

CREATE TABLE IF NOT EXISTS pm_daily_financials (
    fin_id            TEXT PRIMARY KEY,
    project_id        TEXT NOT NULL REFERENCES pm_projects(project_id),
    txn_date          TEXT NOT NULL,
    txn_timestamp_utc TEXT NOT NULL,
    category          TEXT NOT NULL,
    planned_amount_inr BIGINT NOT NULL DEFAULT 0,
    actual_amount_inr  BIGINT NOT NULL DEFAULT 0,
    is_commitment     INTEGER NOT NULL DEFAULT 0,
    is_payment        INTEGER NOT NULL DEFAULT 0,
    reference_id      TEXT NOT NULL DEFAULT '',
    description       TEXT NOT NULL DEFAULT '',
    synthetic_tag     TEXT NOT NULL DEFAULT 'SYNTHETIC_DEMO'
);

CREATE INDEX IF NOT EXISTS idx_pm_fin_proj_date
    ON pm_daily_financials(project_id, txn_date);

CREATE TABLE IF NOT EXISTS pm_daily_issues (
    issue_id            TEXT PRIMARY KEY,
    project_id          TEXT NOT NULL REFERENCES pm_projects(project_id),
    reported_date       TEXT NOT NULL,
    updated_date        TEXT NOT NULL,
    task_id             TEXT,
    material_id         TEXT,
    po_id               TEXT,
    vendor_id           TEXT,
    severity            TEXT NOT NULL DEFAULT 'HIGH',
    title               TEXT NOT NULL,
    root_cause_status   TEXT NOT NULL DEFAULT 'UNKNOWN',
    root_cause_detail   TEXT NOT NULL DEFAULT '',
    business_impact     TEXT NOT NULL DEFAULT '',
    schedule_impact_days INTEGER NOT NULL DEFAULT 0,
    estimated_cost_inr  BIGINT NOT NULL DEFAULT 0,
    responsible_team    TEXT NOT NULL DEFAULT '',
    resolution_status   TEXT NOT NULL DEFAULT 'OPEN',
    evidence_ref        TEXT NOT NULL DEFAULT '',
    synthetic_tag       TEXT NOT NULL DEFAULT 'SYNTHETIC_DEMO'
);

CREATE INDEX IF NOT EXISTS idx_pm_issues_proj_date
    ON pm_daily_issues(project_id, updated_date);

CREATE TABLE IF NOT EXISTS pm_generated_reports (
    report_id        TEXT PRIMARY KEY,
    project_id       TEXT NOT NULL,
    org_id           TEXT NOT NULL DEFAULT 'ORG-ALPHA-DC',
    reporting_date   TEXT NOT NULL,
    timezone         TEXT NOT NULL DEFAULT 'Asia/Kolkata',
    generated_by     TEXT NOT NULL DEFAULT 'guest',
    generated_at     TEXT NOT NULL,
    data_snapshot_at TEXT NOT NULL,
    storage_location TEXT NOT NULL,
    filename         TEXT NOT NULL,
    file_size_bytes  BIGINT NOT NULL DEFAULT 0,
    report_status    TEXT NOT NULL DEFAULT 'READY',
    summary_json     TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_pm_reports_proj_user
    ON pm_generated_reports(project_id, generated_by, reporting_date DESC);
"""


def rewrite_qmark_to_pyformat(sql: str, escape_percent_in_literals: bool = True) -> str:
    """Convert sqlite '?' parameter markers into psycopg '%s' outside string literals."""
    out: list[str] = []
    in_single = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_single and i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_single = not in_single
        elif ch == "%":
            out.append("%%" if (not in_single or escape_percent_in_literals) else "%")
        elif ch == "?" and not in_single:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


class _PgCursorWrapper:
    """Cursor facade mimicking sqlite3.Cursor (.fetchone, .fetchall, .rowcount, .lastrowid)."""

    def __init__(self, cur: psycopg.Cursor[Any], lastrowid: Optional[int] = None) -> None:
        self._cur = cur
        self.lastrowid: int = int(lastrowid) if lastrowid is not None else 0
        self.rowcount: int = cur.rowcount

    def fetchone(self) -> Any:
        return self._cur.fetchone()

    def fetchall(self) -> list[Any]:
        return self._cur.fetchall()


class _PgCompatConn:
    """Connection facade wrapping a pooled psycopg connection with sqlite3-like execute()."""

    def __init__(self, pool: Optional[ConnectionPool], conn: psycopg.Connection[Any], in_tx: bool = False) -> None:
        self._pool = pool
        self._conn = conn
        self._in_tx = in_tx
        self._closed = False

    def __enter__(self) -> "_PgCompatConn":
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()

    def execute(self, sql: str, params: Any = ()) -> _PgCursorWrapper:
        has_params = bool(params)
        rewritten = rewrite_qmark_to_pyformat(sql, escape_percent_in_literals=has_params).strip()
        lastrowid: Optional[int] = None
        is_action_insert = bool(
            re.match(r"^INSERT\s+INTO\s+action_log\b", rewritten, re.IGNORECASE)
            and not re.search(r"\bRETURNING\b", rewritten, re.IGNORECASE)
        )
        if is_action_insert:
            rewritten = rewritten.rstrip(";") + " RETURNING log_id"

        try:
            cur = self._conn.execute(rewritten, tuple(params) if params else None)
            if is_action_insert:
                row = cur.fetchone()
                if row and "log_id" in row:
                    lastrowid = int(row["log_id"])
            return _PgCursorWrapper(cur, lastrowid=lastrowid)
        except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
            raise _translate_pg_error(exc, "postgresql://***") from exc

    def executemany(self, sql: str, params_seq: Any) -> None:
        rows = list(params_seq)
        if not rows:
            return
        rewritten = rewrite_qmark_to_pyformat(sql, escape_percent_in_literals=True).strip()
        try:
            with self._conn.cursor() as cur:
                cur.executemany(rewritten, rows)
        except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
            raise _translate_pg_error(exc, "postgresql://***") from exc

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if not self._in_tx and self._pool is not None:
            try:
                self._pool.putconn(self._conn)
            except Exception:
                try:
                    self._conn.close()
                except Exception:
                    pass


class _SharedPoolEntry:
    """Reference-counted shared ConnectionPool entry preventing duplicate pools per (dsn, schema)."""

    def __init__(self, pool: ConnectionPool) -> None:
        self.pool = pool
        self.refcount = 0
        self.opened = False
        self.permanently_closed = False
        self.lock = threading.RLock()


class PostgresPoolAdapter:
    """Pooled PostgreSQL backend powering StateStore & LangGraph checkpoints against Supabase."""

    _active_adapters: weakref.WeakSet["PostgresPoolAdapter"] = weakref.WeakSet()
    _initialized_schemas: set[str] = set()
    _pool_registry_lock = threading.RLock()
    _shared_pools: dict[tuple[str, Optional[str]], _SharedPoolEntry] = {}

    def __init__(
        self,
        dsn: str,
        schema_name: Optional[str] = None,
        *,
        defer_init: bool = False,
        connect_timeout: Optional[int] = None,
        pool_timeout: Optional[float] = None,
        max_size: Optional[int] = None,
    ) -> None:
        self.dsn = normalize_postgres_dsn(dsn)
        self.schema_name: Optional[str] = schema_name.strip() if schema_name and schema_name.strip() else None
        if self.schema_name and not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", self.schema_name):
            raise DatabaseConfigError(f"Invalid PostgreSQL schema name: {self.schema_name}")
        self.masked_dsn = mask_postgres_dsn(self.dsn)
        self._closed = False

        is_test_schema = bool(self.schema_name and self.schema_name.startswith("pytest_"))
        is_vercel = bool(os.getenv("VERCEL") or os.getenv("VERCEL_ENV"))
        eff_connect_timeout = int(
            connect_timeout
            if connect_timeout is not None
            else (os.getenv("PG_CONNECT_TIMEOUT") or (8 if is_vercel else 10))
        )
        eff_pool_timeout = float(
            pool_timeout
            if pool_timeout is not None
            else (os.getenv("PG_POOL_TIMEOUT") or (10.0 if is_vercel else 15.0))
        )
        eff_max_size = int(
            max_size
            if max_size is not None
            else (
                int(os.getenv("PG_POOL_MAX_SIZE"))
                if (os.getenv("PG_POOL_MAX_SIZE") or "").isdigit()
                else (2 if is_test_schema else (4 if is_vercel else 6))
            )
        )
        eff_min_size = 0 if is_vercel else 1
        self._pool_timeout = eff_pool_timeout
        self._is_shared = not is_test_schema
        self._pool_key = (self.dsn, self.schema_name)

        conn_kwargs: dict[str, Any] = {
            "row_factory": dict_row,
            "autocommit": True,
            "prepare_threshold": None,
            "connect_timeout": eff_connect_timeout,
            "keepalives": 1,
            "keepalives_idle": 30,
            "keepalives_interval": 10,
            "keepalives_count": 3,
        }
        if self.schema_name:
            conn_kwargs["options"] = f"-c search_path={self.schema_name},public"

        def _make_pool() -> ConnectionPool:
            return ConnectionPool(
                conninfo=self.dsn,
                min_size=eff_min_size,
                max_size=max(eff_min_size, eff_max_size),
                open=False,
                timeout=eff_pool_timeout,
                max_lifetime=600.0,
                max_idle=60.0 if is_vercel else 180.0,
                reconnect_timeout=min(15.0, max(5.0, eff_pool_timeout)),
                check=ConnectionPool.check_connection,
                kwargs=conn_kwargs,
            )

        if self._is_shared:
            with PostgresPoolAdapter._pool_registry_lock:
                entry = PostgresPoolAdapter._shared_pools.get(self._pool_key)
                if entry is None or entry.permanently_closed or (entry.opened and entry.pool.closed):
                    entry = _SharedPoolEntry(_make_pool())
                    PostgresPoolAdapter._shared_pools[self._pool_key] = entry
                entry.refcount += 1
                self._pool_entry = entry
                self.pool = entry.pool
        else:
            entry = _SharedPoolEntry(_make_pool())
            entry.refcount = 1
            self._pool_entry = entry
            self.pool = entry.pool

        PostgresPoolAdapter._active_adapters.add(self)
        if not defer_init:
            self.ensure_ready()

    def _ensure_pool_open(self) -> None:
        with self._pool_entry.lock:
            if self._closed or self._pool_entry.permanently_closed:
                raise DatabaseUnavailableError("PostgreSQL connection pool is closed.")
            if not self._pool_entry.opened:
                self.pool.open(wait=False)
                self._pool_entry.opened = True
            elif self.pool.closed:
                raise DatabaseUnavailableError("PostgreSQL connection pool is closed.")

    def ensure_ready(self) -> None:
        """Open pool lazily and run idempotent schema setup once per (dsn, schema)."""
        self._ensure_pool_open()
        schema_key = f"{self.dsn}::{self.schema_name or 'public'}"
        if not self.schema_name and schema_key in PostgresPoolAdapter._initialized_schemas:
            return
        with self._pool_entry.lock:
            if not self.schema_name and schema_key in PostgresPoolAdapter._initialized_schemas:
                return
            self._init_schema_with_retry(schema_key)

    def _init_schema_with_retry(self, schema_key: str) -> None:
        last_exc: Optional[BaseException] = None
        for attempt in range(2):
            try:
                with self.pool.connection(timeout=self._pool_timeout) as conn:
                    if self.schema_name:
                        conn.execute(f"CREATE SCHEMA IF NOT EXISTS {self.schema_name}")
                        conn.execute(f"SET search_path TO {self.schema_name}, public")
                    with conn.transaction():
                        conn.execute(POSTGRES_SCHEMA_SQL)
                PostgresPoolAdapter._initialized_schemas.add(schema_key)
                return
            except (PoolTimeout, psycopg.OperationalError, psycopg.InterfaceError) as exc:
                last_exc = exc
                if attempt == 0 and isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError)):
                    time.sleep(0.25)
                    continue
                break
        assert last_exc is not None
        raise _translate_pg_error(last_exc, self.masked_dsn) from last_exc

    def health_check(self, timeout: float = 5.0) -> dict[str, Any]:
        """Lightweight connectivity probe returning safe diagnostic state (never leaks secrets)."""
        t0 = time.perf_counter()
        try:
            self._ensure_pool_open()
            with self.pool.connection(timeout=timeout) as conn:
                conn.execute("SELECT 1").fetchone()
            return {
                "connected": True,
                "target": self.masked_dsn,
                "latency_ms": int((time.perf_counter() - t0) * 1000),
            }
        except Exception as exc:
            translated = _translate_pg_error(exc, self.masked_dsn)
            code = getattr(translated, "error_code", "database_unavailable")
            msg = getattr(translated, "safe_message", sanitize_error_text(translated))
            return {
                "connected": False,
                "target": self.masked_dsn,
                "latency_ms": int((time.perf_counter() - t0) * 1000),
                "error_code": code,
                "message": msg,
            }

    def connect(self) -> _PgCompatConn:
        self.ensure_ready()
        last_exc: Optional[BaseException] = None
        for attempt in range(2):
            try:
                raw = self.pool.getconn(timeout=self._pool_timeout)
                return _PgCompatConn(self.pool, raw, in_tx=False)
            except (PoolTimeout, psycopg.OperationalError, psycopg.InterfaceError) as exc:
                last_exc = exc
                if attempt == 0 and isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError)):
                    time.sleep(0.2)
                    continue
                break
        assert last_exc is not None
        raise _translate_pg_error(last_exc, self.masked_dsn) from last_exc

    @contextmanager
    def transaction(self, immediate: bool = False) -> Iterator[_PgCompatConn]:
        self.ensure_ready()
        try:
            with self.pool.connection(timeout=self._pool_timeout) as raw:
                with raw.transaction():
                    if immediate:
                        raw.execute("SELECT pg_advisory_xact_lock(7042026)")
                    yield _PgCompatConn(None, raw, in_tx=True)
        except (PoolTimeout, psycopg.OperationalError, psycopg.InterfaceError) as exc:
            raise _translate_pg_error(exc, self.masked_dsn) from exc

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._is_shared:
            with PostgresPoolAdapter._pool_registry_lock:
                self._pool_entry.refcount = max(0, self._pool_entry.refcount - 1)
                if self._pool_entry.refcount == 0:
                    self._pool_entry.permanently_closed = True
                    PostgresPoolAdapter._shared_pools.pop(self._pool_key, None)
                    try:
                        if self._pool_entry.opened and not self.pool.closed:
                            self.pool.close()
                    except Exception:
                        pass
        else:
            self._pool_entry.permanently_closed = True
            try:
                if self._pool_entry.opened and not self.pool.closed:
                    self.pool.close()
            except Exception:
                pass


def close_all_pools() -> None:
    """Deterministically close all active shared and standalone PostgreSQL pools on server shutdown."""
    with PostgresPoolAdapter._pool_registry_lock:
        for entry in list(PostgresPoolAdapter._shared_pools.values()):
            try:
                if not entry.pool.closed:
                    entry.pool.close()
            except Exception:
                pass
        PostgresPoolAdapter._shared_pools.clear()
    for adapter in list(PostgresPoolAdapter._active_adapters):
        try:
            if not adapter.pool.closed:
                adapter.pool.close()
        except Exception:
            pass


_SCHEMA_RAW_CONNS: dict[str, list[Any]] = {}


def register_schema_connection(schema_name: Optional[str], conn: Any) -> None:
    """Track auxiliary per-schema PostgreSQL connections (e.g., LangGraph checkpointer) for deterministic cleanup."""
    if not schema_name:
        return
    _SCHEMA_RAW_CONNS.setdefault(schema_name, []).append(conn)


def close_pools_for_schema(schema_name: Optional[str]) -> None:
    """Close any active connection pools & auxiliary connections bound to a given PostgreSQL test schema."""
    if not schema_name:
        return
    for adapter in list(PostgresPoolAdapter._active_adapters):
        if adapter.schema_name == schema_name:
            adapter.close()
    for conn in _SCHEMA_RAW_CONNS.pop(schema_name, []):
        try:
            conn.close()
        except Exception:
            pass
