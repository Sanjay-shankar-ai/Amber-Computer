-- =============================================================================
-- Amber Computer V2 — Proposed Migration 002:
-- Multi-Tenant Organizations, Projects, RBAC Memberships, Invitations,
-- Workspace Gmail Connections, Security Audit Logs & Complete Table Isolation
-- =============================================================================
-- STATUS: PROPOSED LOCAL MIGRATION ONLY — NOT APPLIED TO PRODUCTION SUPABASE.
-- Review carefully and run ONLY against a dedicated V2 staging/production database
-- AFTER 001_google_auth_profiles_and_workspaces.sql.
--
-- IMPORTANT SECURITY NOTE:
--   PostgreSQL Row-Level Security (RLS) policies below protect Supabase PostgREST
--   / `authenticated` role queries, while privileged backend DB connections
--   (e.g., `postgres` pooler role) bypass RLS by default. Therefore, Amber Computer
--   ALSO enforces explicit tenant predicates (`organization_id`, `workspace_id`,
--   `project_id`) and centralized RBAC checks in the Starlette application layer
--   (`src/auth/rbac.py`, `src/auth/tenant.py`, `src/storage/tenant_store.py`).
-- =============================================================================

BEGIN;

-- ---------------------------------------------------------------------------
-- 1. Organizations
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.organizations (
    organization_id TEXT PRIMARY KEY,
    slug            TEXT NOT NULL UNIQUE,
    name            TEXT NOT NULL,
    industry        TEXT NOT NULL DEFAULT 'Commercial Construction',
    owner_user_id   TEXT NOT NULL REFERENCES public.user_profiles(user_id),
    settings_json   JSONB NOT NULL DEFAULT '{}'::jsonb,
    is_demo         BOOLEAN NOT NULL DEFAULT FALSE,
    status          TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'suspended', 'archived')),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_organizations_owner
    ON public.organizations (owner_user_id, status);

-- ---------------------------------------------------------------------------
-- 2. Extend Workspaces with Organization Foreign Key & Tenant Settings
-- ---------------------------------------------------------------------------
ALTER TABLE public.workspaces
    ADD COLUMN IF NOT EXISTS organization_id TEXT REFERENCES public.organizations(organization_id) ON DELETE CASCADE,
    ADD COLUMN IF NOT EXISTS is_demo         BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS settings_json   JSONB NOT NULL DEFAULT '{}'::jsonb;

CREATE INDEX IF NOT EXISTS idx_workspaces_org
    ON public.workspaces (organization_id, status);

-- ---------------------------------------------------------------------------
-- 3. Construction Projects (Multi-Project per Organization / Workspace)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.projects (
    project_id             TEXT PRIMARY KEY,
    organization_id        TEXT NOT NULL REFERENCES public.organizations(organization_id) ON DELETE CASCADE,
    workspace_id           TEXT NOT NULL REFERENCES public.workspaces(workspace_id) ON DELETE CASCADE,
    code                   TEXT NOT NULL,
    name                   TEXT NOT NULL,
    location               TEXT NOT NULL DEFAULT '',
    currency               TEXT NOT NULL DEFAULT 'INR',
    allocated_budget_inr   BIGINT NOT NULL DEFAULT 0,
    start_date             DATE,
    target_completion_date DATE,
    status                 TEXT NOT NULL DEFAULT 'active'
                           CHECK (status IN ('planning', 'active', 'on_hold', 'completed', 'archived')),
    is_demo                BOOLEAN NOT NULL DEFAULT FALSE,
    created_by             TEXT,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (organization_id, code)
);

CREATE INDEX IF NOT EXISTS idx_projects_org_ws
    ON public.projects (organization_id, workspace_id, status);

-- ---------------------------------------------------------------------------
-- 4. Upgrade Workspace Memberships to Canonical 6-Role RBAC Matrix
-- ---------------------------------------------------------------------------
ALTER TABLE public.workspace_memberships
    ADD COLUMN IF NOT EXISTS organization_id TEXT REFERENCES public.organizations(organization_id) ON DELETE CASCADE,
    ADD COLUMN IF NOT EXISTS invited_by      TEXT,
    ADD COLUMN IF NOT EXISTS accepted_at     TIMESTAMPTZ;

ALTER TABLE public.workspace_memberships
    DROP CONSTRAINT IF EXISTS workspace_memberships_role_check;

ALTER TABLE public.workspace_memberships
    ADD CONSTRAINT workspace_memberships_role_check
    CHECK (role IN (
        'organization_owner',
        'project_manager',
        'procurement_manager',
        'site_engineer',
        'viewer',
        'demo_evaluator',
        'admin',
        'member',
        'procurement_lead'
    ));

CREATE INDEX IF NOT EXISTS idx_workspace_memberships_org_user
    ON public.workspace_memberships (organization_id, user_id, status);

-- ---------------------------------------------------------------------------
-- 5. Organization Invitations (Single-Use SHA-256 Token Hash, Role-Bound)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.organization_invitations (
    invitation_id   TEXT PRIMARY KEY,
    organization_id TEXT NOT NULL REFERENCES public.organizations(organization_id) ON DELETE CASCADE,
    workspace_id    TEXT NOT NULL REFERENCES public.workspaces(workspace_id) ON DELETE CASCADE,
    invited_email   TEXT NOT NULL,
    assigned_role   TEXT NOT NULL
                    CHECK (assigned_role IN ('project_manager', 'procurement_manager', 'site_engineer', 'viewer')),
    token_hash      TEXT NOT NULL UNIQUE,
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'accepted', 'revoked', 'expired')),
    invited_by      TEXT NOT NULL,
    accepted_by     TEXT,
    accepted_at     TIMESTAMPTZ,
    expires_at      TIMESTAMPTZ NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_org_invitations_org_status
    ON public.organization_invitations (organization_id, status, expires_at);

CREATE INDEX IF NOT EXISTS idx_org_invitations_email_status
    ON public.organization_invitations (LOWER(invited_email), status);

-- ---------------------------------------------------------------------------
-- 6. Workspace-Scoped Gmail / Mailbox Connections (Encrypted Refs Only)
-- ---------------------------------------------------------------------------
-- NOTE: Never store plaintext OAuth refresh/access tokens in this table.
--       `encrypted_credentials_ref` holds a Vault/KMS key ID or envelope ciphertext.
CREATE TABLE IF NOT EXISTS public.workspace_gmail_connections (
    connection_id             TEXT PRIMARY KEY,
    organization_id           TEXT NOT NULL REFERENCES public.organizations(organization_id) ON DELETE CASCADE,
    workspace_id              TEXT NOT NULL REFERENCES public.workspaces(workspace_id) ON DELETE CASCADE,
    mailbox_email             TEXT NOT NULL,
    provider                  TEXT NOT NULL DEFAULT 'gmail_oauth'
                              CHECK (provider IN ('gmail_oauth', 'smtp_relay')),
    encrypted_credentials_ref TEXT,
    scopes_json               JSONB NOT NULL DEFAULT '[]'::jsonb,
    status                    TEXT NOT NULL DEFAULT 'disconnected'
                              CHECK (status IN ('disconnected', 'connected', 'revoked')),
    connected_by              TEXT,
    connected_at              TIMESTAMPTZ,
    revoked_at                TIMESTAMPTZ,
    created_at                TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at                TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (workspace_id, mailbox_email)
);

CREATE INDEX IF NOT EXISTS idx_workspace_gmail_ws_status
    ON public.workspace_gmail_connections (workspace_id, status);

-- ---------------------------------------------------------------------------
-- 7. Structured Security & Governance Audit Trail
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.security_audit_logs (
    audit_id         BIGSERIAL PRIMARY KEY,
    event_id         TEXT NOT NULL UNIQUE,
    organization_id  TEXT,
    workspace_id     TEXT,
    project_id       TEXT,
    actor_user_id    TEXT NOT NULL,
    actor_email      TEXT,
    actor_roles_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    action           TEXT NOT NULL,
    resource_type    TEXT NOT NULL DEFAULT '',
    resource_id      TEXT,
    outcome          TEXT NOT NULL CHECK (outcome IN ('SUCCESS', 'DENIED', 'BLOCKED', 'ERROR')),
    reason           TEXT,
    metadata_json    JSONB NOT NULL DEFAULT '{}'::jsonb,
    ip_address       TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_sec_audit_org_time
    ON public.security_audit_logs (organization_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_sec_audit_ws_action_time
    ON public.security_audit_logs (workspace_id, action, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_sec_audit_actor_time
    ON public.security_audit_logs (actor_user_id, created_at DESC);

-- ---------------------------------------------------------------------------
-- 8. Complete Tenant Scoping Columns + Foreign Keys + Composite Indexes
--    Across ALL Verified Amber Computer Operational Tables
-- ---------------------------------------------------------------------------
DO $$
DECLARE
    tbl TEXT;
    all_tenant_tables TEXT[] := ARRAY[
        -- Workspace dataset tables (src/storage/pg_workspace.py)
        'project_meta',
        'project_floors',
        'materials_bom',
        'vendors',
        'purchase_orders',
        'schedule_activities',
        'delay_events',
        'submittal_log',
        'bid_documents',
        'project_emails',
        'workspace_documents',
        -- Orchestrator, workflow, approval, memory & audit tables (src/storage/pg_adapter.py)
        'jobs',
        'plan_headers',
        'task_steps',
        'action_log',
        'approvals',
        'citations',
        'disagreements',
        'processed_events',
        'llm_runs',
        'vendor_notes',
        'conversations',
        'conversation_memory',
        'messages',
        'waiting_vendor_replies',
        'uploaded_documents',
        'vendor_contacts_memory',
        'vendor_budget_alerts',
        'floor_progress_updates',
        'vendor_quotations',
        'rfq_barriers',
        'payment_approvals',
        'knowledge_chunks',
        -- Ecosystem procurement & sourcing tables (src/storage/ecosystem_store.py)
        'eco_organizations',
        'eco_departments',
        'eco_warehouses',
        'eco_vendors',
        'eco_materials',
        'eco_vendor_catalog',
        'eco_purchase_requisitions',
        'eco_rfqs',
        'eco_quotations',
        'eco_purchase_orders',
        'eco_po_lines',
        'eco_shipments',
        'eco_inspections',
        'eco_invoices',
        'eco_payments',
        'eco_delay_events',
        'eco_communications',
        'eco_sourcing_requests',
        -- Daily project tracking & report tables (src/storage/daily_report_store.py)
        'pm_projects',
        'pm_milestones',
        'pm_tasks',
        'pm_daily_work_logs',
        'pm_daily_snapshots',
        'pm_daily_financials',
        'pm_daily_issues',
        'pm_generated_reports'
    ];
    ckpt_tables TEXT[] := ARRAY[
        'checkpoints',
        'checkpoint_blobs',
        'checkpoint_writes'
    ];
    fk_name TEXT;
BEGIN
    FOREACH tbl IN ARRAY all_tenant_tables LOOP
        IF to_regclass('public.' || tbl) IS NOT NULL THEN
            EXECUTE format('ALTER TABLE public.%I ADD COLUMN IF NOT EXISTS organization_id TEXT', tbl);
            EXECUTE format('ALTER TABLE public.%I ADD COLUMN IF NOT EXISTS workspace_id TEXT', tbl);
            EXECUTE format('ALTER TABLE public.%I ADD COLUMN IF NOT EXISTS project_id TEXT', tbl);

            EXECUTE format(
                'CREATE INDEX IF NOT EXISTS %I ON public.%I (workspace_id, project_id)',
                'idx_' || tbl || '_ws_proj',
                tbl
            );
            EXECUTE format(
                'CREATE INDEX IF NOT EXISTS %I ON public.%I (organization_id, workspace_id)',
                'idx_' || tbl || '_org_ws',
                tbl
            );

            fk_name := 'fk_' || tbl || '_workspace';
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = fk_name
            ) THEN
                EXECUTE format(
                    'ALTER TABLE public.%I ADD CONSTRAINT %I FOREIGN KEY (workspace_id) REFERENCES public.workspaces(workspace_id) ON DELETE RESTRICT NOT VALID',
                    tbl,
                    fk_name
                );
            END IF;
        END IF;
    END LOOP;

    -- LangGraph PostgresSaver checkpoint tables (created lazily by checkpointer.setup())
    FOREACH tbl IN ARRAY ckpt_tables LOOP
        IF to_regclass('public.' || tbl) IS NOT NULL THEN
            EXECUTE format('ALTER TABLE public.%I ADD COLUMN IF NOT EXISTS organization_id TEXT', tbl);
            EXECUTE format('ALTER TABLE public.%I ADD COLUMN IF NOT EXISTS workspace_id TEXT', tbl);
            EXECUTE format('ALTER TABLE public.%I ADD COLUMN IF NOT EXISTS project_id TEXT', tbl);
            EXECUTE format(
                'CREATE INDEX IF NOT EXISTS %I ON public.%I (workspace_id, thread_id)',
                'idx_' || tbl || '_ws_thread',
                tbl
            );
        END IF;
    END LOOP;
END;
$$;

-- ---------------------------------------------------------------------------
-- 9. RBAC Helper Functions & Row-Level Security Policies
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.user_has_workspace_role(
    target_workspace_id TEXT,
    allowed_roles TEXT[]
)
RETURNS BOOLEAN
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
    SELECT EXISTS (
        SELECT 1
        FROM public.workspace_memberships wm
        WHERE wm.user_id = auth.uid()::TEXT
          AND wm.workspace_id = target_workspace_id
          AND wm.status = 'active'
          AND wm.role = ANY(allowed_roles)
    );
$$;

ALTER TABLE public.organizations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.projects ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.organization_invitations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.workspace_gmail_connections ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.security_audit_logs ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS organizations_select_member ON public.organizations;
CREATE POLICY organizations_select_member
    ON public.organizations
    FOR SELECT
    TO authenticated
    USING (
        EXISTS (
            SELECT 1
            FROM public.workspace_memberships wm
            WHERE wm.organization_id = organizations.organization_id
              AND wm.user_id = auth.uid()::TEXT
              AND wm.status = 'active'
        )
    );

DROP POLICY IF EXISTS projects_select_member ON public.projects;
CREATE POLICY projects_select_member
    ON public.projects
    FOR SELECT
    TO authenticated
    USING (public.user_has_workspace_access(workspace_id));

DROP POLICY IF EXISTS projects_manage_owner_or_pm ON public.projects;
CREATE POLICY projects_manage_owner_or_pm
    ON public.projects
    FOR ALL
    TO authenticated
    USING (public.user_has_workspace_role(workspace_id, ARRAY['organization_owner', 'project_manager', 'admin']))
    WITH CHECK (public.user_has_workspace_role(workspace_id, ARRAY['organization_owner', 'project_manager', 'admin']));

DROP POLICY IF EXISTS invitations_select_owner_or_invitee ON public.organization_invitations;
CREATE POLICY invitations_select_owner_or_invitee
    ON public.organization_invitations
    FOR SELECT
    TO authenticated
    USING (
        public.user_has_workspace_role(workspace_id, ARRAY['organization_owner', 'admin'])
        OR LOWER(invited_email) = LOWER(COALESCE((SELECT email FROM public.user_profiles WHERE user_id = auth.uid()::TEXT), ''))
    );

DROP POLICY IF EXISTS gmail_connections_owner_only ON public.workspace_gmail_connections;
CREATE POLICY gmail_connections_owner_only
    ON public.workspace_gmail_connections
    FOR SELECT
    TO authenticated
    USING (public.user_has_workspace_role(workspace_id, ARRAY['organization_owner', 'project_manager', 'admin']));

DROP POLICY IF EXISTS security_audit_owner_or_pm ON public.security_audit_logs;
CREATE POLICY security_audit_owner_or_pm
    ON public.security_audit_logs
    FOR SELECT
    TO authenticated
    USING (
        workspace_id IS NOT NULL
        AND public.user_has_workspace_role(workspace_id, ARRAY['organization_owner', 'project_manager', 'admin'])
    );

-- Apply strict workspace-scoped RLS policies to every operational table when present
DO $$
DECLARE
    tbl TEXT;
    operational_rls_tables TEXT[] := ARRAY[
        'project_meta', 'project_floors', 'materials_bom', 'vendors', 'purchase_orders',
        'schedule_activities', 'delay_events', 'submittal_log', 'bid_documents',
        'project_emails', 'workspace_documents',
        'plan_headers', 'task_steps', 'action_log', 'approvals', 'citations',
        'disagreements', 'processed_events', 'llm_runs', 'vendor_notes',
        'waiting_vendor_replies', 'vendor_contacts_memory', 'vendor_budget_alerts',
        'floor_progress_updates', 'vendor_quotations', 'rfq_barriers',
        'payment_approvals', 'knowledge_chunks',
        'eco_organizations', 'eco_departments', 'eco_warehouses', 'eco_vendors',
        'eco_materials', 'eco_vendor_catalog', 'eco_purchase_requisitions',
        'eco_rfqs', 'eco_quotations', 'eco_purchase_orders', 'eco_po_lines',
        'eco_shipments', 'eco_inspections', 'eco_invoices', 'eco_payments',
        'eco_delay_events', 'eco_communications', 'eco_sourcing_requests',
        'pm_projects', 'pm_milestones', 'pm_tasks', 'pm_daily_work_logs',
        'pm_daily_snapshots', 'pm_daily_financials', 'pm_daily_issues'
    ];
    pol_name TEXT;
BEGIN
    FOREACH tbl IN ARRAY operational_rls_tables LOOP
        IF to_regclass('public.' || tbl) IS NOT NULL THEN
            EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', tbl);
            pol_name := tbl || '_workspace_isolation';
            EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I', pol_name, tbl);
            EXECUTE format(
                'CREATE POLICY %I ON public.%I FOR ALL TO authenticated USING (workspace_id IS NOT NULL AND public.user_has_workspace_access(workspace_id)) WITH CHECK (workspace_id IS NOT NULL AND public.user_has_workspace_access(workspace_id))',
                pol_name,
                tbl
            );
        END IF;
    END LOOP;
END;
$$;

COMMIT;
