/**
 * Typed client for Amber Computer V2 multi-tenant Organization, Workspace,
 * Project, Member, Invitation, and Security Audit APIs.
 */
import { getAuthHeaders } from "./chat-api";

export interface OrganizationProject {
  project_id: string;
  code: string;
  name: string;
  location: string;
  currency: string;
  allocated_budget_inr: number;
  start_date?: string | null;
  target_completion_date?: string | null;
  status: string;
  is_demo?: boolean;
  created_at?: string | null;
}

export interface WorkspaceMembership {
  organization_id: string;
  organization_name: string;
  industry: string;
  workspace_id: string;
  workspace_name: string;
  role: string;
  role_label: string;
  permissions: string[];
  is_demo: boolean;
  settings: Record<string, unknown>;
  projects: OrganizationProject[];
}

export interface WorkspaceGmailStatus {
  connected: boolean;
  mode: string;
  mailbox_email?: string | null;
  provider?: string;
  external_dispatch_allowed: boolean;
  connected_at?: string | null;
  note?: string;
}

export interface WorkspaceMemberRecord {
  user_id: string;
  full_name: string;
  email: string;
  avatar_url?: string | null;
  auth_provider?: string;
  role: string;
  role_label: string;
  status: string;
  is_demo?: boolean;
  created_at?: string | null;
}

export interface OrganizationInvitationRecord {
  invitation_id: string;
  organization_id: string;
  workspace_id: string;
  invited_email: string;
  assigned_role: string;
  role_label: string;
  status: string;
  invite_code?: string;
  invited_by?: string;
  expires_at?: string | null;
  created_at?: string | null;
}

export interface SecurityAuditEntry {
  event_id: string;
  organization_id?: string | null;
  workspace_id?: string | null;
  project_id?: string | null;
  actor_user_id: string;
  actor_email?: string | null;
  actor_roles: string[];
  action: string;
  resource_type: string;
  resource_id?: string | null;
  outcome: "SUCCESS" | "DENIED" | "BLOCKED" | "ERROR";
  reason?: string | null;
  metadata?: Record<string, unknown>;
  created_at: string;
}

export interface WorkspaceContextResponse {
  user: Record<string, unknown>;
  v2_schema_ready: boolean;
  role_labels: Record<string, string>;
  assignable_invite_roles: string[];
  gmail_connection: WorkspaceGmailStatus;
}

async function wsFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`/amber-api${path}`, {
    ...init,
    credentials: "include",
    headers: {
      "Content-Type": "application/json",
      ...getAuthHeaders(),
      ...(init?.headers || {}),
    },
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const msg =
      (typeof data?.detail === "string" && data.detail) ||
      (typeof data?.error?.message === "string" && data.error.message) ||
      `Request failed (${res.status})`;
    const err = new Error(msg) as Error & { status?: number; code?: string };
    err.status = res.status;
    err.code = data?.error?.code;
    throw err;
  }
  return data as T;
}

export const workspaceApi = {
  getContext: () => wsFetch<WorkspaceContextResponse>("/api/workspaces/context"),

  createOrganization: (payload: {
    organization_name: string;
    industry: string;
    first_project_name: string;
    first_project_code?: string;
    first_project_location?: string;
    first_project_budget_inr?: number;
  }) =>
    wsFetch<{
      organization_id: string;
      workspace_id: string;
      name: string;
      industry: string;
      project: OrganizationProject;
      role: string;
    }>("/api/organizations", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  updateOrganizationSettings: (
    orgId: string,
    payload: { name?: string; industry?: string; settings?: Record<string, unknown> }
  ) =>
    wsFetch<{ organization_id: string; name: string; industry: string; settings: Record<string, unknown> }>(
      `/api/organizations/${encodeURIComponent(orgId)}/settings`,
      { method: "PATCH", body: JSON.stringify(payload) }
    ),

  listProjects: (orgId: string) =>
    wsFetch<{ count: number; projects: OrganizationProject[] }>(
      `/api/organizations/${encodeURIComponent(orgId)}/projects`
    ),

  createProject: (
    orgId: string,
    payload: {
      name: string;
      code?: string;
      location?: string;
      allocated_budget_inr?: number;
    }
  ) =>
    wsFetch<OrganizationProject>(`/api/organizations/${encodeURIComponent(orgId)}/projects`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  listMembers: (orgId: string) =>
    wsFetch<{ count: number; members: WorkspaceMemberRecord[] }>(
      `/api/organizations/${encodeURIComponent(orgId)}/members`
    ),

  updateMemberRole: (orgId: string, memberUserId: string, role: string) =>
    wsFetch<{ user_id: string; role: string; role_label: string }>(
      `/api/organizations/${encodeURIComponent(orgId)}/members/${encodeURIComponent(memberUserId)}`,
      { method: "PATCH", body: JSON.stringify({ role }) }
    ),

  removeMember: (orgId: string, memberUserId: string) =>
    wsFetch<{ removed: boolean; user_id: string }>(
      `/api/organizations/${encodeURIComponent(orgId)}/members/${encodeURIComponent(memberUserId)}`,
      { method: "DELETE" }
    ),

  listInvitations: (orgId: string) =>
    wsFetch<{ count: number; invitations: OrganizationInvitationRecord[] }>(
      `/api/organizations/${encodeURIComponent(orgId)}/invitations`
    ),

  createInvitation: (
    orgId: string,
    payload: { invited_email: string; assigned_role: string; expires_in_days?: number }
  ) =>
    wsFetch<OrganizationInvitationRecord>(
      `/api/organizations/${encodeURIComponent(orgId)}/invitations`,
      { method: "POST", body: JSON.stringify(payload) }
    ),

  revokeInvitation: (orgId: string, invitationId: string) =>
    wsFetch<{ revoked: boolean; invitation_id: string }>(
      `/api/organizations/${encodeURIComponent(orgId)}/invitations/${encodeURIComponent(invitationId)}`,
      { method: "DELETE" }
    ),

  acceptInvitation: (inviteCode: string) =>
    wsFetch<{
      invitation_id: string;
      organization_id: string;
      organization_name: string;
      workspace_id: string;
      role: string;
      role_label: string;
    }>("/api/invitations/accept", {
      method: "POST",
      body: JSON.stringify({ invite_code: inviteCode }),
    }),

  listAuditLogs: (orgId: string, limit = 100) =>
    wsFetch<{ count: number; entries: SecurityAuditEntry[] }>(
      `/api/organizations/${encodeURIComponent(orgId)}/audit-logs?limit=${limit}`
    ),
};
