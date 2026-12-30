# Amber Computer V2 — Proposed Database Migrations

> **Important:** All SQL files in this directory are **proposed local migrations only**.
> They have **NOT** been executed against the shared production Supabase PostgreSQL database (`zqihkjdhgyxpahyalryj`).
> Apply them in order (`001` → `002` → `003`) **only** to a dedicated V2 staging/production database after review.

## Versioned Migrations

1. **`001_google_auth_profiles_and_workspaces.sql`**
   - Creates `public.user_profiles`, `public.workspaces`, and `public.workspace_memberships`.
   - Adds the `on_auth_user_created` trigger on `auth.users` provisioning new Google sign-ins as `onboarding_pending` with **zero automatic workspace memberships or privileged roles**.
   - Adds `prevent_profile_status_self_escalation` trigger and initial RLS policies.

2. **`002_multi_tenant_organizations_and_isolation.sql`**
   - Creates `public.organizations`, `public.projects`, `public.organization_invitations` (single-use SHA-256 token hashes), `public.workspace_gmail_connections` (encrypted KMS/Vault references only — never plaintext tokens), and `public.security_audit_logs`.
   - Upgrades `public.workspace_memberships` to the canonical 6-role RBAC matrix (`organization_owner`, `project_manager`, `procurement_manager`, `site_engineer`, `viewer`, `demo_evaluator`).
   - Adds `organization_id`, `workspace_id`, and `project_id` columns, composite indexes, workspace foreign keys, and tenant-scoped RLS policies across **all 52 verified operational tables** plus LangGraph `checkpoints` / `checkpoint_blobs` / `checkpoint_writes` tables.

3. **`003_demo_workspace_project_alpha_backfill.sql`**
   - Non-destructively creates the isolated Demo Organization (`ORG-DEMO-ALPHA`), Demo Workspace (`WS-DEMO-ALPHA`), and Demo Project (`PRJ-ALPHA-DC`).
   - Backfills existing `NULL`-tenant legacy Project Alpha rows into `WS-DEMO-ALPHA` (`WHERE workspace_id IS NULL`) without deleting or overwriting any existing or newly created tenant rows, then validates foreign-key constraints.

## Defense-in-Depth Note (RLS + Application Layer)

Backend PostgreSQL connections using the privileged `postgres` pooler role bypass Row-Level Security by default. Therefore:
- RLS policies protect direct Supabase `authenticated` role queries and future PostgREST access.
- Every backend endpoint, storage DAO (`src/storage/tenant_store.py`), middleware (`src/auth/middleware.py`), LangGraph workflow (`src/orchestrator/runner.py`), and MCP tool (`src/mcp_gateway.py`) enforces **explicit application-layer tenant predicates and RBAC permission checks**.

## Behavior Before Migrations Are Applied

Until `001`–`003` are applied to a dedicated V2 database:
- Real Google users remain isolated in `onboarding_pending` and are routed to `/onboarding` (never given access to Project Alpha).
- Attempting to create an organization or accept an invitation cleanly returns HTTP `503` (`v2_schema_migration_required`) rather than mutating the shared production database.
- Demo Evaluator sessions continue to operate inside an isolated per-session demo sandbox (`WS-DEMO-ALPHA`) with real SMTP dispatch and destructive resets blocked (`ALLOW_DEMO_EXTERNAL_ACTIONS=false`).
