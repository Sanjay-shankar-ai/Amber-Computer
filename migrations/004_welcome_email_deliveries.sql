-- =============================================================================
-- Amber Computer V2 — Proposed Migration 004: First-Time Welcome Email Ledger
-- =============================================================================
-- STATUS: LOCAL PROPOSED MIGRATION ONLY (NOT APPLIED TO PRODUCTION).
-- NOTE: `src/auth/welcome_email.py` already tracks deliveries durably via the
-- existing PostgreSQL `action_log` table (`idempotency_key = 'welcome_email:<uuid>'`)
-- with zero schema changes required. Applying this optional migration adds a
-- dedicated normalized ledger table keyed by verified Supabase user UUID.
-- =============================================================================

CREATE TABLE IF NOT EXISTS public.welcome_email_deliveries (
    user_id              TEXT PRIMARY KEY,
    email                TEXT NOT NULL,
    status               TEXT NOT NULL CHECK (status IN ('SENDING', 'SENT', 'FAILED')),
    attempt_count        INTEGER NOT NULL DEFAULT 0,
    provider_message_id  TEXT,
    last_error           TEXT,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    sent_at              TIMESTAMPTZ,
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_welcome_email_status
    ON public.welcome_email_deliveries(status, updated_at);

ALTER TABLE public.welcome_email_deliveries ENABLE ROW LEVEL SECURITY;

-- Restrict direct PostgREST access: backend service connection manages transactional records
DROP POLICY IF EXISTS welcome_email_self_read ON public.welcome_email_deliveries;
CREATE POLICY welcome_email_self_read
    ON public.welcome_email_deliveries
    FOR SELECT
    TO authenticated
    USING (user_id = auth.uid()::text);
