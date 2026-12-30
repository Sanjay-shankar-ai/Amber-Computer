-- =============================================================================
-- Amber Computer V2 — Proposed Migration 001:
-- Google OAuth User Profiles, Workspaces, Memberships & Row-Level Security
-- =============================================================================
-- STATUS: PROPOSED LOCAL MIGRATION ONLY — NOT APPLIED TO PRODUCTION SUPABASE.
-- Review carefully before applying to a staging or production database.
--
-- Security invariants enforced by this migration:
--   1. New Google OAuth users are provisioned with access_status = 'onboarding_pending'
--      and ZERO workspace memberships (never auto-granted admin, project_manager,
--      or access to existing Project Alpha records).
--   2. Role and workspace membership changes require service-role / admin execution.
--   3. Row-Level Security (RLS) restricts authenticated Supabase clients to their
--      own profile, memberships, conversations, memory, reports, and assigned workspaces.
-- =============================================================================

BEGIN;

-- 1. User Profiles (bridges Supabase auth.users and Amber workspace identity)
CREATE TABLE IF NOT EXISTS public.user_profiles (
    user_id       TEXT PRIMARY KEY,
    auth_user_id  UUID UNIQUE REFERENCES auth.users(id) ON DELETE CASCADE,
    email         TEXT NOT NULL,
    full_name     TEXT NOT NULL,
    avatar_url    TEXT,
    auth_provider TEXT NOT NULL DEFAULT 'google'
                  CHECK (auth_provider IN ('google', 'supabase', 'demo', 'local')),
    role_title    TEXT NOT NULL DEFAULT '',
    company       TEXT NOT NULL DEFAULT '',
    access_status TEXT NOT NULL DEFAULT 'onboarding_pending'
                  CHECK (access_status IN ('onboarding_pending', 'active', 'suspended')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_user_profiles_email
    ON public.user_profiles (LOWER(email));

-- 2. Construction Workspaces
CREATE TABLE IF NOT EXISTS public.workspaces (
    workspace_id      TEXT PRIMARY KEY,
    name              TEXT NOT NULL,
    organization_name TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'active'
                      CHECK (status IN ('active', 'archived')),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Seed reference row for Project Alpha workspace (does NOT assign any users automatically)
INSERT INTO public.workspaces (workspace_id, name, organization_name, status)
VALUES ('PRJ-ALPHA-DC', 'Project Alpha — 24MW Tier III Data Center', 'Atlas Cloud Infrastructure', 'active')
ON CONFLICT (workspace_id) DO NOTHING;

-- 3. Explicit Workspace Memberships & Roles (least privilege by default)
CREATE TABLE IF NOT EXISTS public.workspace_memberships (
    membership_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  TEXT NOT NULL REFERENCES public.workspaces(workspace_id) ON DELETE CASCADE,
    user_id       TEXT NOT NULL REFERENCES public.user_profiles(user_id) ON DELETE CASCADE,
    role          TEXT NOT NULL DEFAULT 'member'
                  CHECK (role IN ('viewer', 'member', 'procurement_lead', 'project_manager', 'admin', 'demo_evaluator')),
    status        TEXT NOT NULL DEFAULT 'active'
                  CHECK (status IN ('invited', 'active', 'revoked')),
    granted_by    TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (workspace_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_workspace_memberships_user
    ON public.workspace_memberships (user_id, status);

CREATE INDEX IF NOT EXISTS idx_workspace_memberships_workspace
    ON public.workspace_memberships (workspace_id, status);

-- 4. Automatic Profile Provisioning Trigger for New Supabase Auth Users
--    Strictly creates an 'onboarding_pending' profile with ZERO automatic workspace
--    access and ZERO automatic admin/project_manager roles.
CREATE OR REPLACE FUNCTION public.handle_new_auth_user()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_provider TEXT;
    v_name     TEXT;
    v_avatar   TEXT;
BEGIN
    v_provider := CASE
        WHEN LOWER(COALESCE(NEW.raw_app_meta_data->>'provider', '')) = 'google' THEN 'google'
        ELSE 'supabase'
    END;

    v_name := COALESCE(
        NULLIF(TRIM(NEW.raw_user_meta_data->>'full_name'), ''),
        NULLIF(TRIM(NEW.raw_user_meta_data->>'name'), ''),
        NULLIF(SPLIT_PART(COALESCE(NEW.email, ''), '@', 1), ''),
        'Amber User'
    );

    v_avatar := COALESCE(
        NULLIF(TRIM(NEW.raw_user_meta_data->>'avatar_url'), ''),
        NULLIF(TRIM(NEW.raw_user_meta_data->>'picture'), '')
    );

    INSERT INTO public.user_profiles (
        user_id,
        auth_user_id,
        email,
        full_name,
        avatar_url,
        auth_provider,
        access_status,
        created_at,
        updated_at
    )
    VALUES (
        NEW.id::TEXT,
        NEW.id,
        LOWER(COALESCE(NEW.email, '')),
        v_name,
        v_avatar,
        v_provider,
        'onboarding_pending',
        COALESCE(NEW.created_at, NOW()),
        NOW()
    )
    ON CONFLICT (user_id) DO UPDATE SET
        email = EXCLUDED.email,
        full_name = EXCLUDED.full_name,
        avatar_url = COALESCE(EXCLUDED.avatar_url, public.user_profiles.avatar_url),
        updated_at = NOW();

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS on_auth_user_created ON auth.users;
CREATE TRIGGER on_auth_user_created
    AFTER INSERT ON auth.users
    FOR EACH ROW
    EXECUTE FUNCTION public.handle_new_auth_user();

-- 5. Prevent self-escalation of access_status by authenticated non-service roles
CREATE OR REPLACE FUNCTION public.prevent_profile_status_self_escalation()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    IF CURRENT_USER IN ('authenticated', 'anon') THEN
        IF NEW.access_status IS DISTINCT FROM OLD.access_status THEN
            RAISE EXCEPTION 'Forbidden: access_status cannot be modified by end users.';
        END IF;
        IF NEW.auth_provider IS DISTINCT FROM OLD.auth_provider THEN
            RAISE EXCEPTION 'Forbidden: auth_provider cannot be modified by end users.';
        END IF;
    END IF;
    NEW.updated_at := NOW();
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_prevent_profile_status_self_escalation ON public.user_profiles;
CREATE TRIGGER trg_prevent_profile_status_self_escalation
    BEFORE UPDATE ON public.user_profiles
    FOR EACH ROW
    EXECUTE FUNCTION public.prevent_profile_status_self_escalation();

-- 6. Non-destructive workspace scoping columns for existing Amber operational tables
--    (Preserves all existing rows; NULL workspace_id stays isolated from new Google users)
DO $$
BEGIN
    IF to_regclass('public.conversations') IS NOT NULL THEN
        ALTER TABLE public.conversations ADD COLUMN IF NOT EXISTS workspace_id TEXT;
        CREATE INDEX IF NOT EXISTS idx_conversations_user_workspace
            ON public.conversations (user_id, workspace_id);
    END IF;

    IF to_regclass('public.conversation_memory') IS NOT NULL THEN
        ALTER TABLE public.conversation_memory ADD COLUMN IF NOT EXISTS workspace_id TEXT;
    END IF;

    IF to_regclass('public.uploaded_documents') IS NOT NULL THEN
        ALTER TABLE public.uploaded_documents ADD COLUMN IF NOT EXISTS owner_user_id TEXT;
        ALTER TABLE public.uploaded_documents ADD COLUMN IF NOT EXISTS workspace_id TEXT;
        CREATE INDEX IF NOT EXISTS idx_uploaded_documents_owner_workspace
            ON public.uploaded_documents (owner_user_id, workspace_id);
    END IF;

    IF to_regclass('public.jobs') IS NOT NULL THEN
        ALTER TABLE public.jobs ADD COLUMN IF NOT EXISTS owner_user_id TEXT;
        ALTER TABLE public.jobs ADD COLUMN IF NOT EXISTS workspace_id TEXT;
        CREATE INDEX IF NOT EXISTS idx_jobs_owner_workspace
            ON public.jobs (owner_user_id, workspace_id);
    END IF;

    IF to_regclass('public.pm_generated_reports') IS NOT NULL THEN
        ALTER TABLE public.pm_generated_reports ADD COLUMN IF NOT EXISTS workspace_id TEXT;
        CREATE INDEX IF NOT EXISTS idx_pm_generated_reports_owner_workspace
            ON public.pm_generated_reports (generated_by, workspace_id);
    END IF;
END;
$$;

-- 7. Helper function for RLS workspace authorization checks
CREATE OR REPLACE FUNCTION public.user_has_workspace_access(target_workspace_id TEXT)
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
    );
$$;

-- 8. Row-Level Security (RLS) on Identity & Workspace Tables
ALTER TABLE public.user_profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.workspaces ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.workspace_memberships ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS user_profiles_select_own ON public.user_profiles;
CREATE POLICY user_profiles_select_own
    ON public.user_profiles
    FOR SELECT
    TO authenticated
    USING (auth.uid()::TEXT = user_id);

DROP POLICY IF EXISTS user_profiles_update_own ON public.user_profiles;
CREATE POLICY user_profiles_update_own
    ON public.user_profiles
    FOR UPDATE
    TO authenticated
    USING (auth.uid()::TEXT = user_id)
    WITH CHECK (auth.uid()::TEXT = user_id);

DROP POLICY IF EXISTS workspace_memberships_select_own ON public.workspace_memberships;
CREATE POLICY workspace_memberships_select_own
    ON public.workspace_memberships
    FOR SELECT
    TO authenticated
    USING (auth.uid()::TEXT = user_id);

DROP POLICY IF EXISTS workspaces_select_member ON public.workspaces;
CREATE POLICY workspaces_select_member
    ON public.workspaces
    FOR SELECT
    TO authenticated
    USING (public.user_has_workspace_access(workspace_id));

-- 9. Proposed RLS Policies for User-Scoped Operational Tables (when present)
DO $$
BEGIN
    IF to_regclass('public.conversations') IS NOT NULL THEN
        ALTER TABLE public.conversations ENABLE ROW LEVEL SECURITY;
        DROP POLICY IF EXISTS conversations_user_isolation ON public.conversations;
        CREATE POLICY conversations_user_isolation
            ON public.conversations
            FOR ALL
            TO authenticated
            USING (
                user_id = auth.uid()::TEXT
                AND (workspace_id IS NULL OR public.user_has_workspace_access(workspace_id))
            )
            WITH CHECK (
                user_id = auth.uid()::TEXT
                AND (workspace_id IS NULL OR public.user_has_workspace_access(workspace_id))
            );
    END IF;

    IF to_regclass('public.conversation_memory') IS NOT NULL THEN
        ALTER TABLE public.conversation_memory ENABLE ROW LEVEL SECURITY;
        DROP POLICY IF EXISTS conversation_memory_user_isolation ON public.conversation_memory;
        CREATE POLICY conversation_memory_user_isolation
            ON public.conversation_memory
            FOR ALL
            TO authenticated
            USING (
                user_id = auth.uid()::TEXT
                AND (workspace_id IS NULL OR public.user_has_workspace_access(workspace_id))
            )
            WITH CHECK (
                user_id = auth.uid()::TEXT
                AND (workspace_id IS NULL OR public.user_has_workspace_access(workspace_id))
            );
    END IF;

    IF to_regclass('public.messages') IS NOT NULL AND to_regclass('public.conversations') IS NOT NULL THEN
        ALTER TABLE public.messages ENABLE ROW LEVEL SECURITY;
        DROP POLICY IF EXISTS messages_user_isolation ON public.messages;
        CREATE POLICY messages_user_isolation
            ON public.messages
            FOR ALL
            TO authenticated
            USING (
                EXISTS (
                    SELECT 1 FROM public.conversations c
                    WHERE c.conversation_id = messages.conversation_id
                      AND c.user_id = auth.uid()::TEXT
                )
            )
            WITH CHECK (
                EXISTS (
                    SELECT 1 FROM public.conversations c
                    WHERE c.conversation_id = messages.conversation_id
                      AND c.user_id = auth.uid()::TEXT
                )
            );
    END IF;

    IF to_regclass('public.pm_generated_reports') IS NOT NULL THEN
        ALTER TABLE public.pm_generated_reports ENABLE ROW LEVEL SECURITY;
        DROP POLICY IF EXISTS pm_generated_reports_owner_isolation ON public.pm_generated_reports;
        CREATE POLICY pm_generated_reports_owner_isolation
            ON public.pm_generated_reports
            FOR ALL
            TO authenticated
            USING (
                generated_by = auth.uid()::TEXT
                AND (workspace_id IS NULL OR public.user_has_workspace_access(workspace_id))
            )
            WITH CHECK (
                generated_by = auth.uid()::TEXT
                AND (workspace_id IS NULL OR public.user_has_workspace_access(workspace_id))
            );
    END IF;

    IF to_regclass('public.uploaded_documents') IS NOT NULL THEN
        ALTER TABLE public.uploaded_documents ENABLE ROW LEVEL SECURITY;
        DROP POLICY IF EXISTS uploaded_documents_owner_isolation ON public.uploaded_documents;
        CREATE POLICY uploaded_documents_owner_isolation
            ON public.uploaded_documents
            FOR ALL
            TO authenticated
            USING (
                owner_user_id = auth.uid()::TEXT
                AND (workspace_id IS NULL OR public.user_has_workspace_access(workspace_id))
            )
            WITH CHECK (
                owner_user_id = auth.uid()::TEXT
                AND (workspace_id IS NULL OR public.user_has_workspace_access(workspace_id))
            );
    END IF;

    IF to_regclass('public.jobs') IS NOT NULL THEN
        ALTER TABLE public.jobs ENABLE ROW LEVEL SECURITY;
        DROP POLICY IF EXISTS jobs_owner_isolation ON public.jobs;
        CREATE POLICY jobs_owner_isolation
            ON public.jobs
            FOR ALL
            TO authenticated
            USING (
                owner_user_id = auth.uid()::TEXT
                AND (workspace_id IS NULL OR public.user_has_workspace_access(workspace_id))
            )
            WITH CHECK (
                owner_user_id = auth.uid()::TEXT
                AND (workspace_id IS NULL OR public.user_has_workspace_access(workspace_id))
            );
    END IF;
END;
$$;

COMMIT;
