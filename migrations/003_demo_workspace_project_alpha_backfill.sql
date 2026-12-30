-- =============================================================================
-- Amber Computer V2 — Proposed Migration 003:
-- Non-Destructive Project Alpha Demo Workspace Backfill
-- =============================================================================
-- STATUS: PROPOSED LOCAL MIGRATION ONLY — NOT APPLIED TO PRODUCTION SUPABASE.
-- Run ONLY against a dedicated V2 staging/production database AFTER migrations
-- 001 and 002 have been applied.
--
-- Purpose:
--   Associates existing Project Alpha demonstration records with a dedicated,
--   isolated demo organization (`ORG-DEMO-ALPHA`), demo workspace (`WS-DEMO-ALPHA`),
--   and demo project (`PRJ-ALPHA-DC`) WITHOUT deleting, modifying, or overwriting
--   existing dataset values or any newly created real tenant records.
-- =============================================================================

BEGIN;

-- 1. Create dedicated system profile for the isolated Demo Organization owner
INSERT INTO public.user_profiles (
    user_id,
    auth_user_id,
    email,
    full_name,
    avatar_url,
    auth_provider,
    role_title,
    company,
    access_status
)
VALUES (
    'DEMO-SYSTEM-OWNER',
    NULL,
    'coordinator@carebridge.com',
    'ProjectManager',
    NULL,
    'demo',
    'Demo Evaluator',
    'Atlas Cloud Infrastructure (Demo)',
    'active'
)
ON CONFLICT (user_id) DO NOTHING;

-- 2. Create Dedicated Isolated Demo Organization
INSERT INTO public.organizations (
    organization_id,
    slug,
    name,
    industry,
    owner_user_id,
    settings_json,
    is_demo,
    status
)
VALUES (
    'ORG-DEMO-ALPHA',
    'atlas-demo-alpha',
    'Atlas Cloud Infrastructure (Demo)',
    'Data Center & Mission Critical Construction',
    'DEMO-SYSTEM-OWNER',
    '{"currency": "INR", "timezone": "Asia/Kolkata", "external_email_enabled": false, "demo_sandbox": true}'::jsonb,
    TRUE,
    'active'
)
ON CONFLICT (organization_id) DO NOTHING;

-- 3. Create Dedicated Isolated Demo Workspace
INSERT INTO public.workspaces (
    workspace_id,
    organization_id,
    name,
    organization_name,
    is_demo,
    settings_json,
    status
)
VALUES (
    'WS-DEMO-ALPHA',
    'ORG-DEMO-ALPHA',
    'Project Alpha Demo Workspace',
    'Atlas Cloud Infrastructure (Demo)',
    TRUE,
    '{"allow_real_smtp": false, "sandbox_mode": "per_session"}'::jsonb,
    'active'
)
ON CONFLICT (workspace_id) DO UPDATE SET
    organization_id = EXCLUDED.organization_id,
    is_demo = TRUE,
    updated_at = NOW();

-- Ensure legacy PRJ-ALPHA-DC workspace row (if created by Migration 001) also links safely to ORG-DEMO-ALPHA
UPDATE public.workspaces
SET organization_id = 'ORG-DEMO-ALPHA', is_demo = TRUE, updated_at = NOW()
WHERE workspace_id = 'PRJ-ALPHA-DC' AND organization_id IS NULL;

-- 4. Register Project Alpha inside public.projects under the Demo Workspace
INSERT INTO public.projects (
    project_id,
    organization_id,
    workspace_id,
    code,
    name,
    location,
    currency,
    allocated_budget_inr,
    start_date,
    target_completion_date,
    status,
    is_demo,
    created_by
)
VALUES (
    'PRJ-ALPHA-DC',
    'ORG-DEMO-ALPHA',
    'WS-DEMO-ALPHA',
    'ALPHA-DC-24MW',
    'Project Alpha — 24MW Tier III Data Center',
    'Bengaluru, India',
    'INR',
    2187312000,
    DATE '2026-08-10',
    DATE '2027-08-31',
    'active',
    TRUE,
    'DEMO-SYSTEM-OWNER'
)
ON CONFLICT (project_id) DO NOTHING;

-- 5. Assign ONLY the demo evaluator profile to WS-DEMO-ALPHA (NEVER real Google users)
INSERT INTO public.workspace_memberships (
    organization_id,
    workspace_id,
    user_id,
    role,
    status,
    granted_by,
    accepted_at
)
VALUES (
    'ORG-DEMO-ALPHA',
    'WS-DEMO-ALPHA',
    'DEMO-SYSTEM-OWNER',
    'demo_evaluator',
    'active',
    'migration-003-demo-seed',
    NOW()
)
ON CONFLICT (workspace_id, user_id) DO NOTHING;

-- 6. Non-Destructive Backfill: Tag existing NULL-tenant legacy records into WS-DEMO-ALPHA
--    Existing rows belonging to real organizations (workspace_id IS NOT NULL) are NEVER touched.
DO $$
DECLARE
    tbl TEXT;
    backfill_tables TEXT[] := ARRAY[
        'project_meta', 'project_floors', 'materials_bom', 'vendors', 'purchase_orders',
        'schedule_activities', 'delay_events', 'submittal_log', 'bid_documents',
        'project_emails', 'workspace_documents',
        'jobs', 'plan_headers', 'task_steps', 'action_log', 'approvals', 'citations',
        'disagreements', 'processed_events', 'llm_runs', 'vendor_notes',
        'conversations', 'conversation_memory', 'messages', 'waiting_vendor_replies',
        'uploaded_documents', 'vendor_contacts_memory', 'vendor_budget_alerts',
        'floor_progress_updates', 'vendor_quotations', 'rfq_barriers',
        'payment_approvals', 'knowledge_chunks',
        'eco_organizations', 'eco_departments', 'eco_warehouses', 'eco_vendors',
        'eco_materials', 'eco_vendor_catalog', 'eco_purchase_requisitions',
        'eco_rfqs', 'eco_quotations', 'eco_purchase_orders', 'eco_po_lines',
        'eco_shipments', 'eco_inspections', 'eco_invoices', 'eco_payments',
        'eco_delay_events', 'eco_communications', 'eco_sourcing_requests',
        'pm_projects', 'pm_milestones', 'pm_tasks', 'pm_daily_work_logs',
        'pm_daily_snapshots', 'pm_daily_financials', 'pm_daily_issues',
        'pm_generated_reports',
        'checkpoints', 'checkpoint_blobs', 'checkpoint_writes'
    ];
    fk_name TEXT;
BEGIN
    FOREACH tbl IN ARRAY backfill_tables LOOP
        IF to_regclass('public.' || tbl) IS NOT NULL THEN
            EXECUTE format(
                'UPDATE public.%I SET organization_id = COALESCE(organization_id, %L), workspace_id = COALESCE(workspace_id, %L), project_id = COALESCE(project_id, %L) WHERE workspace_id IS NULL',
                tbl,
                'ORG-DEMO-ALPHA',
                'WS-DEMO-ALPHA',
                'PRJ-ALPHA-DC'
            );

            fk_name := 'fk_' || tbl || '_workspace';
            IF EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = fk_name AND NOT convalidated
            ) THEN
                EXECUTE format('ALTER TABLE public.%I VALIDATE CONSTRAINT %I', tbl, fk_name);
            END IF;
        END IF;
    END LOOP;
END;
$$;

COMMIT;

-- =============================================================================
-- Optional Post-Backfill Verification Query (run manually after applying 003):
--   SELECT 'jobs' AS tbl, COUNT(*) AS missing_ws FROM public.jobs WHERE workspace_id IS NULL
--   UNION ALL
--   SELECT 'conversations', COUNT(*) FROM public.conversations WHERE workspace_id IS NULL
--   UNION ALL
--   SELECT 'project_emails', COUNT(*) FROM public.project_emails WHERE workspace_id IS NULL;
-- =============================================================================
