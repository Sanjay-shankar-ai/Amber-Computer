"use client";

import React, { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import {
  AlertCircle,
  ArrowLeft,
  Building2,
  Check,
  Copy,
  FolderPlus,
  KeyRound,
  Loader2,
  Lock,
  Mail,
  Plus,
  Shield,
  ShieldAlert,
  ShieldCheck,
  Trash2,
  UserPlus,
  Users,
} from "lucide-react";
import { useApp } from "@/lib/app-context";
import {
  OrganizationInvitationRecord,
  SecurityAuditEntry,
  WorkspaceMemberRecord,
  workspaceApi,
} from "@/lib/workspace-api";
import { cn } from "@/lib/utils";

type SettingsTab = "overview" | "members" | "security";

const ROLE_OPTIONS = [
  { value: "organization_owner", label: "Organization Owner" },
  { value: "project_manager", label: "Project Manager" },
  { value: "procurement_manager", label: "Procurement Manager" },
  { value: "site_engineer", label: "Site Engineer" },
  { value: "viewer", label: "Viewer (Read-Only)" },
];

const INVITE_ROLES = ROLE_OPTIONS.filter((r) => r.value !== "organization_owner");

export default function WorkspaceSettingsPage() {
  const {
    authUser,
    activeMembership,
    activeOrganizationId,
    activeProject,
    activeRole,
    activeRoleLabel,
    activePermissions,
    gmailConnection,
    v2SchemaReady,
    workspaceVersion,
    hasPermission,
    switchWorkspace,
    refreshWorkspaceContext,
    pushToast,
  } = useApp();

  const [tab, setTab] = useState<SettingsTab>("overview");
  const [members, setMembers] = useState<WorkspaceMemberRecord[]>([]);
  const [invitations, setInvitations] = useState<OrganizationInvitationRecord[]>([]);
  const [auditEntries, setAuditEntries] = useState<SecurityAuditEntry[]>([]);
  const [loadingTab, setLoadingTab] = useState(false);
  const [tabError, setTabError] = useState<string | null>(null);

  // Create Project state
  const [newProjName, setNewProjName] = useState("");
  const [newProjCode, setNewProjCode] = useState("");
  const [newProjLoc, setNewProjLoc] = useState("");
  const [newProjBudget, setNewProjBudget] = useState("");

  // Org settings state
  const [editOrgName, setEditOrgName] = useState("");
  const [editIndustry, setEditIndustry] = useState("");

  // Invite form state
  const [inviteEmail, setInviteEmail] = useState("");
  const [inviteRole, setInviteRole] = useState("project_manager");
  const [freshInviteCode, setFreshInviteCode] = useState<string | null>(null);
  const [copiedCode, setCopiedCode] = useState(false);

  const [busy, setBusy] = useState(false);

  const canManageOrg = hasPermission("org:settings_update");
  const canCreateProject = hasPermission("project:create");
  const canInvite = hasPermission("member:invite");
  const canAssignRole = hasPermission("member:role_assign");
  const canManageMembers = hasPermission("member:manage");
  const canReadAudit = hasPermission("audit:read");

  useEffect(() => {
    if (activeMembership) {
      setEditOrgName(activeMembership.organization_name);
      setEditIndustry(activeMembership.industry);
    }
  }, [activeMembership]);

  const loadTabData = useCallback(async () => {
    if (!activeOrganizationId) return;
    setTabError(null);
    setLoadingTab(true);
    try {
      if (tab === "members") {
        const mRes = await workspaceApi.listMembers(activeOrganizationId);
        setMembers(mRes.members || []);
        if (canInvite && !activeMembership?.is_demo) {
          const iRes = await workspaceApi.listInvitations(activeOrganizationId);
          setInvitations(iRes.invitations || []);
        } else {
          setInvitations([]);
        }
      } else if (tab === "security" && canReadAudit) {
        const aRes = await workspaceApi.listAuditLogs(activeOrganizationId, 80);
        setAuditEntries(aRes.entries || []);
      }
    } catch (err: any) {
      setTabError(err?.message || "Failed to load workspace data.");
    } finally {
      setLoadingTab(false);
    }
  }, [activeMembership?.is_demo, activeOrganizationId, canInvite, canReadAudit, tab]);

  useEffect(() => {
    void loadTabData();
  }, [loadTabData, workspaceVersion]);

  if (!activeMembership || !activeOrganizationId) {
    return (
      <div className="mx-auto max-w-3xl px-6 py-16">
        <div className="rounded-card border border-sand bg-paper p-8 text-center shadow-card space-y-4">
          <ShieldAlert className="mx-auto h-10 w-10 text-gold-ink" />
          <h1 className="font-heading text-xl font-bold text-navy">No Active Workspace Selected</h1>
          <p className="text-sm text-ink-muted">
            Create a new organization or accept an authorized invitation to configure workspace
            settings and members.
          </p>
          <Link href="/onboarding" className="btn-primary inline-flex px-5 py-2.5 text-sm">
            Go to Workspace Setup
          </Link>
        </div>
      </div>
    );
  }

  async function handleSaveOrgSettings(e: React.FormEvent) {
    e.preventDefault();
    if (!activeOrganizationId) return;
    setBusy(true);
    try {
      await workspaceApi.updateOrganizationSettings(activeOrganizationId, {
        name: editOrgName.trim(),
        industry: editIndustry.trim(),
      });
      await refreshWorkspaceContext();
      pushToast("Organization updated", "Workspace settings saved.", "ok");
    } catch (err: any) {
      pushToast("Update failed", err?.message || "Could not update settings.", "risk");
    } finally {
      setBusy(false);
    }
  }

  async function handleCreateProject(e: React.FormEvent) {
    e.preventDefault();
    if (!activeOrganizationId || !newProjName.trim()) return;
    setBusy(true);
    try {
      const budget = Number(newProjBudget.replace(/[^\d]/g, "")) || 0;
      const created = await workspaceApi.createProject(activeOrganizationId, {
        name: newProjName.trim(),
        code: newProjCode.trim() || undefined,
        location: newProjLoc.trim(),
        allocated_budget_inr: budget,
      });
      setNewProjName("");
      setNewProjCode("");
      setNewProjLoc("");
      setNewProjBudget("");
      await refreshWorkspaceContext();
      pushToast("Project created", `${created.name} added to ${activeMembership?.organization_name}.`, "ok");
    } catch (err: any) {
      pushToast("Project creation blocked", err?.message || "Could not create project.", "risk");
    } finally {
      setBusy(false);
    }
  }

  async function handleInviteSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!activeOrganizationId || !inviteEmail.trim()) return;
    setBusy(true);
    setFreshInviteCode(null);
    try {
      const inv = await workspaceApi.createInvitation(activeOrganizationId, {
        invited_email: inviteEmail.trim(),
        assigned_role: inviteRole,
      });
      setFreshInviteCode(inv.invite_code || null);
      setInviteEmail("");
      await loadTabData();
      pushToast("Invitation created", `Share the single-use code with ${inv.invited_email}.`, "ok");
    } catch (err: any) {
      pushToast("Invitation failed", err?.message || "Could not create invitation.", "risk");
    } finally {
      setBusy(false);
    }
  }

  async function handleRoleChange(memberUserId: string, nextRole: string) {
    if (!activeOrganizationId) return;
    setBusy(true);
    try {
      await workspaceApi.updateMemberRole(activeOrganizationId, memberUserId, nextRole);
      await loadTabData();
      pushToast("Role updated", "Member permissions updated on backend.", "ok");
    } catch (err: any) {
      pushToast("Role change denied", err?.message || "Unable to change role.", "risk");
    } finally {
      setBusy(false);
    }
  }

  async function handleRemoveMember(memberUserId: string) {
    if (!activeOrganizationId) return;
    setBusy(true);
    try {
      await workspaceApi.removeMember(activeOrganizationId, memberUserId);
      await loadTabData();
      pushToast("Member removed", "Workspace access revoked immediately.", "info");
    } catch (err: any) {
      pushToast("Remove denied", err?.message || "Unable to remove member.", "risk");
    } finally {
      setBusy(false);
    }
  }

  async function handleRevokeInvite(invitationId: string) {
    if (!activeOrganizationId) return;
    setBusy(true);
    try {
      await workspaceApi.revokeInvitation(activeOrganizationId, invitationId);
      await loadTabData();
      pushToast("Invitation revoked", "Code can no longer be redeemed.", "info");
    } catch (err: any) {
      pushToast("Revoke failed", err?.message || "Unable to revoke invitation.", "risk");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="mx-auto max-w-5xl px-4 sm:px-6 py-8 space-y-6">
      {/* Top Breadcrumb & Title */}
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <Link
            href="/chat"
            className="inline-flex items-center gap-1.5 text-xs font-medium text-ink-muted hover:text-navy mb-2"
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            <span>Back to Workspace</span>
          </Link>
          <div className="flex flex-wrap items-center gap-2.5">
            <h1 className="font-heading text-2xl font-bold text-navy">
              {activeMembership.organization_name}
            </h1>
            <span className="inline-flex items-center gap-1 rounded-full border border-gold/50 bg-beige px-2.5 py-0.5 font-mono text-[11px] font-semibold text-navy">
              <ShieldCheck className="h-3 w-3 text-gold-ink" />
              {activeRoleLabel}
            </span>
            {activeMembership.is_demo && (
              <span className="inline-flex items-center rounded-full border border-navy/20 bg-white px-2.5 py-0.5 font-mono text-[10px] font-semibold text-ink-muted">
                ISOLATED DEMO SANDBOX
              </span>
            )}
          </div>
          <p className="mt-1 text-xs text-ink-muted">
            {activeMembership.industry} · Workspace{" "}
            <span className="font-mono text-navy">{activeMembership.workspace_id}</span>
            {activeProject ? (
              <>
                {" "}
                · Active Project <span className="font-mono text-navy">{activeProject.name}</span>
              </>
            ) : null}
          </p>
        </div>

        <Link
          href="/onboarding"
          className="btn-secondary inline-flex items-center gap-1.5 px-3.5 py-2 text-xs"
        >
          <Plus className="h-3.5 w-3.5" />
          <span>Create / Join Organization</span>
        </Link>
      </div>

      {/* Tab Navigation */}
      <div className="flex flex-wrap items-center gap-1.5 border-b border-sand pb-3">
        <button
          type="button"
          onClick={() => setTab("overview")}
          className={cn(
            "inline-flex items-center gap-1.5 rounded-control px-3.5 py-2 text-xs font-semibold transition-colors cursor-pointer",
            tab === "overview"
              ? "bg-navy text-white shadow-soft"
              : "bg-paper border border-sand text-ink-muted hover:text-navy"
          )}
        >
          <Building2 className="h-3.5 w-3.5" />
          <span>Organization & Projects</span>
        </button>
        <button
          type="button"
          onClick={() => setTab("members")}
          className={cn(
            "inline-flex items-center gap-1.5 rounded-control px-3.5 py-2 text-xs font-semibold transition-colors cursor-pointer",
            tab === "members"
              ? "bg-navy text-white shadow-soft"
              : "bg-paper border border-sand text-ink-muted hover:text-navy"
          )}
        >
          <Users className="h-3.5 w-3.5" />
          <span>Members & Invitations</span>
        </button>
        <button
          type="button"
          onClick={() => setTab("security")}
          className={cn(
            "inline-flex items-center gap-1.5 rounded-control px-3.5 py-2 text-xs font-semibold transition-colors cursor-pointer",
            tab === "security"
              ? "bg-navy text-white shadow-soft"
              : "bg-paper border border-sand text-ink-muted hover:text-navy"
          )}
        >
          <Shield className="h-3.5 w-3.5" />
          <span>Security Audit & Gmail Isolation</span>
        </button>
      </div>

      {!v2SchemaReady && (
        <div className="flex items-start gap-2.5 rounded-control border border-gold/50 bg-beige/70 px-4 py-3 text-xs text-navy">
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-gold-ink" />
          <span>
            Multi-tenant V2 SQL migrations (<span className="font-mono">001–003</span>) are staged
            locally and have not been applied to the shared production database yet. Read-only demo
            inspection works now; mutating real organizations requires applying the V2 migrations.
          </span>
        </div>
      )}

      {/* TAB 1: ORGANIZATION & PROJECTS */}
      {tab === "overview" && (
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
          {/* Active Projects */}
          <div className="rounded-card border border-sand bg-paper p-5 shadow-card space-y-4">
            <div className="flex items-center justify-between">
              <h2 className="font-heading text-base font-bold text-navy">Workspace Projects</h2>
              <span className="font-mono text-xs text-ink-muted">
                {activeMembership.projects.length} project(s)
              </span>
            </div>

            {activeMembership.projects.length === 0 ? (
              <div className="rounded-control border border-dashed border-sand bg-beige/40 p-5 text-center text-xs text-ink-muted">
                No construction projects created in this workspace yet.
              </div>
            ) : (
              <div className="space-y-2.5">
                {activeMembership.projects.map((p) => {
                  const isSelected = activeProject?.project_id === p.project_id;
                  return (
                    <div
                      key={p.project_id}
                      className={cn(
                        "flex items-center justify-between gap-3 rounded-control border p-3.5 transition-colors",
                        isSelected
                          ? "border-navy bg-navy/[0.04]"
                          : "border-sand bg-white hover:border-navy/40"
                      )}
                    >
                      <div className="min-w-0">
                        <p className="truncate text-sm font-semibold text-navy">{p.name}</p>
                        <p className="mt-0.5 font-mono text-[11px] text-ink-muted">
                          {p.code} · {p.location || "Location unset"} ·{" "}
                          {p.allocated_budget_inr > 0
                            ? `₹${p.allocated_budget_inr.toLocaleString("en-IN")}`
                            : "Budget unset"}
                        </p>
                      </div>
                      <button
                        type="button"
                        onClick={() => switchWorkspace(activeMembership.workspace_id, p.project_id)}
                        disabled={isSelected}
                        className={cn(
                          "shrink-0 rounded-control px-3 py-1.5 text-xs font-semibold transition-colors",
                          isSelected
                            ? "bg-status-success-bg text-status-success border border-status-success/30"
                            : "border border-navy text-navy hover:bg-navy hover:text-white cursor-pointer"
                        )}
                      >
                        {isSelected ? "Active" : "Switch"}
                      </button>
                    </div>
                  );
                })}
              </div>
            )}

            {/* Add New Project Form */}
            {canCreateProject && !activeMembership.is_demo ? (
              <form
                onSubmit={handleCreateProject}
                className="border-t border-sand pt-4 space-y-3"
              >
                <p className="flex items-center gap-1.5 text-xs font-semibold text-navy">
                  <FolderPlus className="h-3.5 w-3.5 text-gold-ink" />
                  <span>Add Construction Project</span>
                </p>
                <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                  <input
                    type="text"
                    required
                    value={newProjName}
                    onChange={(e) => setNewProjName(e.target.value)}
                    placeholder="Project name *"
                    className="rounded-control border border-sand bg-white px-3 py-2 text-xs text-navy outline-none focus:border-navy"
                  />
                  <input
                    type="text"
                    value={newProjCode}
                    onChange={(e) => setNewProjCode(e.target.value)}
                    placeholder="Code (e.g. PRJ-02)"
                    className="rounded-control border border-sand bg-white px-3 py-2 font-mono text-xs text-navy outline-none focus:border-navy"
                  />
                  <input
                    type="text"
                    value={newProjLoc}
                    onChange={(e) => setNewProjLoc(e.target.value)}
                    placeholder="Site location"
                    className="rounded-control border border-sand bg-white px-3 py-2 text-xs text-navy outline-none focus:border-navy"
                  />
                  <input
                    type="text"
                    value={newProjBudget}
                    onChange={(e) => setNewProjBudget(e.target.value)}
                    placeholder="Budget INR (optional)"
                    className="rounded-control border border-sand bg-white px-3 py-2 font-mono text-xs text-navy outline-none focus:border-navy"
                  />
                </div>
                <button
                  type="submit"
                  disabled={busy}
                  className="btn-primary inline-flex items-center gap-1.5 px-4 py-2 text-xs cursor-pointer disabled:opacity-60"
                >
                  <Plus className="h-3.5 w-3.5" />
                  <span>Create Project</span>
                </button>
              </form>
            ) : (
              <div className="flex items-center gap-2 rounded-control border border-sand bg-beige/40 px-3 py-2 text-xs text-ink-muted">
                <Lock className="h-3.5 w-3.5 shrink-0 text-gold-ink" />
                <span>
                  {activeMembership.is_demo
                    ? "Project creation is disabled in the isolated demo sandbox."
                    : "Your role does not include project creation permission."}
                </span>
              </div>
            )}
          </div>

          {/* Organization Settings + Verified Permissions Matrix */}
          <div className="space-y-6">
            <div className="rounded-card border border-sand bg-paper p-5 shadow-card space-y-4">
              <h2 className="font-heading text-base font-bold text-navy">Organization Settings</h2>
              {canManageOrg && !activeMembership.is_demo ? (
                <form onSubmit={handleSaveOrgSettings} className="space-y-3">
                  <div>
                    <label className="mb-1 block text-xs font-semibold text-navy">
                      Organization Name
                    </label>
                    <input
                      type="text"
                      value={editOrgName}
                      onChange={(e) => setEditOrgName(e.target.value)}
                      className="w-full rounded-control border border-sand bg-white px-3 py-2 text-sm text-navy outline-none focus:border-navy"
                    />
                  </div>
                  <div>
                    <label className="mb-1 block text-xs font-semibold text-navy">Industry</label>
                    <input
                      type="text"
                      value={editIndustry}
                      onChange={(e) => setEditIndustry(e.target.value)}
                      className="w-full rounded-control border border-sand bg-white px-3 py-2 text-sm text-navy outline-none focus:border-navy"
                    />
                  </div>
                  <button
                    type="submit"
                    disabled={busy}
                    className="btn-primary px-4 py-2 text-xs cursor-pointer disabled:opacity-60"
                  >
                    Save Settings
                  </button>
                </form>
              ) : (
                <div className="flex items-start gap-2.5 rounded-control border border-sand bg-beige/40 p-3.5 text-xs text-ink-muted">
                  <Lock className="mt-0.5 h-4 w-4 shrink-0 text-gold-ink" />
                  <div>
                    <p className="font-semibold text-navy">Read-Only Organization Settings</p>
                    <p className="mt-0.5">
                      Only an <span className="font-mono">organization_owner</span> in a live
                      organization can modify organization settings.
                    </p>
                  </div>
                </div>
              )}
            </div>

            {/* Verified Backend Permissions Card */}
            <div className="rounded-card border border-sand bg-paper p-5 shadow-card space-y-3">
              <div className="flex items-center justify-between">
                <h2 className="font-heading text-base font-bold text-navy">
                  Your Verified Permissions
                </h2>
                <span className="font-mono text-[11px] font-semibold text-gold-ink">
                  {activeRole}
                </span>
              </div>
              <p className="text-xs text-ink-muted">
                Enforced authoritatively by the Starlette backend and LangGraph workflow runtime.
              </p>
              <div className="flex flex-wrap gap-1.5 pt-1">
                {activePermissions.map((perm) => (
                  <span
                    key={perm}
                    className="rounded border border-sand bg-beige/60 px-2 py-0.5 font-mono text-[10px] text-navy"
                  >
                    {perm}
                  </span>
                ))}
              </div>
            </div>
          </div>
        </div>
      )}

      {/* TAB 2: MEMBERS & INVITATIONS */}
      {tab === "members" && (
        <div className="space-y-6">
          {tabError && (
            <div className="rounded-control border border-status-risk/30 bg-status-risk-bg px-4 py-3 text-xs text-status-risk">
              {tabError}
            </div>
          )}

          <div className="rounded-card border border-sand bg-paper p-5 shadow-card space-y-4">
            <div className="flex items-center justify-between">
              <h2 className="font-heading text-base font-bold text-navy">Workspace Members</h2>
              {loadingTab && <Loader2 className="h-4 w-4 animate-spin text-navy" />}
            </div>

            <div className="divide-y divide-sand">
              {members.map((m) => (
                <div
                  key={m.user_id}
                  className="flex flex-col gap-3 py-3 sm:flex-row sm:items-center sm:justify-between"
                >
                  <div className="min-w-0">
                    <p className="text-sm font-semibold text-navy">
                      {m.full_name}{" "}
                      {m.user_id === authUser?.user_id && (
                        <span className="ml-1 font-mono text-[10px] text-gold-ink">(You)</span>
                      )}
                    </p>
                    <p className="font-mono text-xs text-ink-muted">{m.email}</p>
                  </div>
                  <div className="flex items-center gap-2">
                    {canAssignRole && !activeMembership.is_demo ? (
                      <select
                        value={m.role}
                        disabled={busy}
                        onChange={(e) => void handleRoleChange(m.user_id, e.target.value)}
                        className="rounded-control border border-sand bg-white px-2.5 py-1.5 text-xs font-medium text-navy"
                      >
                        {ROLE_OPTIONS.map((opt) => (
                          <option key={opt.value} value={opt.value}>
                            {opt.label}
                          </option>
                        ))}
                      </select>
                    ) : (
                      <span className="rounded-full border border-sand bg-beige px-2.5 py-1 font-mono text-[11px] text-navy">
                        {m.role_label}
                      </span>
                    )}
                    {canManageMembers &&
                      !activeMembership.is_demo &&
                      m.user_id !== authUser?.user_id && (
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => void handleRemoveMember(m.user_id)}
                          title="Remove member"
                          className="rounded-control border border-status-risk/30 p-1.5 text-status-risk hover:bg-status-risk-bg cursor-pointer"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      )}
                  </div>
                </div>
              ))}
            </div>
          </div>

          {/* Invitations Panel */}
          <div className="rounded-card border border-sand bg-paper p-5 shadow-card space-y-4">
            <h2 className="flex items-center gap-2 font-heading text-base font-bold text-navy">
              <UserPlus className="h-4 w-4 text-gold-ink" />
              <span>Authorized Invitations</span>
            </h2>

            {canInvite && !activeMembership.is_demo ? (
              <>
                <form
                  onSubmit={handleInviteSubmit}
                  className="grid grid-cols-1 gap-3 sm:grid-cols-12"
                >
                  <input
                    type="email"
                    required
                    value={inviteEmail}
                    onChange={(e) => setInviteEmail(e.target.value)}
                    placeholder="colleague@company.com"
                    className="sm:col-span-6 rounded-control border border-sand bg-white px-3 py-2 text-xs text-navy outline-none focus:border-navy"
                  />
                  <select
                    value={inviteRole}
                    onChange={(e) => setInviteRole(e.target.value)}
                    className="sm:col-span-3 rounded-control border border-sand bg-white px-3 py-2 text-xs text-navy outline-none focus:border-navy"
                  >
                    {INVITE_ROLES.map((r) => (
                      <option key={r.value} value={r.value}>
                        {r.label}
                      </option>
                    ))}
                  </select>
                  <button
                    type="submit"
                    disabled={busy}
                    className="sm:col-span-3 btn-primary inline-flex items-center justify-center gap-1.5 px-4 py-2 text-xs cursor-pointer disabled:opacity-60"
                  >
                    <KeyRound className="h-3.5 w-3.5" />
                    <span>Generate Invite</span>
                  </button>
                </form>

                {freshInviteCode && (
                  <div className="flex flex-wrap items-center justify-between gap-2 rounded-control border border-status-success/40 bg-status-success-bg px-4 py-3 text-xs">
                    <div>
                      <p className="font-semibold text-status-success">
                        One-Time Invitation Code Generated (shown once)
                      </p>
                      <p className="mt-0.5 font-mono text-navy">{freshInviteCode}</p>
                    </div>
                    <button
                      type="button"
                      onClick={() => {
                        void navigator.clipboard?.writeText(freshInviteCode);
                        setCopiedCode(true);
                        setTimeout(() => setCopiedCode(false), 2000);
                      }}
                      className="inline-flex items-center gap-1 rounded-control border border-navy bg-white px-3 py-1.5 text-xs font-semibold text-navy cursor-pointer"
                    >
                      {copiedCode ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                      <span>{copiedCode ? "Copied" : "Copy Code"}</span>
                    </button>
                  </div>
                )}

                {invitations.length > 0 && (
                  <div className="divide-y divide-sand border-t border-sand pt-2">
                    {invitations.map((inv) => (
                      <div
                        key={inv.invitation_id}
                        className="flex flex-wrap items-center justify-between gap-2 py-2.5 text-xs"
                      >
                        <div>
                          <span className="font-mono font-semibold text-navy">
                            {inv.invited_email}
                          </span>
                          <span className="ml-2 text-ink-muted">
                            · {inv.role_label} ·{" "}
                            <strong className="uppercase">{inv.status}</strong>
                          </span>
                        </div>
                        {inv.status === "pending" && (
                          <button
                            type="button"
                            onClick={() => void handleRevokeInvite(inv.invitation_id)}
                            className="text-status-risk hover:underline cursor-pointer"
                          >
                            Revoke
                          </button>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </>
            ) : (
              <div className="flex items-start gap-2.5 rounded-control border border-sand bg-beige/40 p-4 text-xs text-ink-muted">
                <Lock className="mt-0.5 h-4 w-4 shrink-0 text-gold-ink" />
                <div>
                  <p className="font-semibold text-navy">Access Restricted — Member Invitations</p>
                  <p className="mt-0.5">
                    {activeMembership.is_demo
                      ? "Invitations are disabled for the isolated Demo Evaluator workspace."
                      : "Only Organization Owners hold 'member:invite' permission to issue workspace invitations."}
                  </p>
                </div>
              </div>
            )}
          </div>
        </div>
      )}

      {/* TAB 3: SECURITY AUDIT & GMAIL ISOLATION */}
      {tab === "security" && (
        <div className="space-y-6">
          {/* Gmail Isolation Status */}
          <div className="rounded-card border border-sand bg-paper p-5 shadow-card space-y-2.5">
            <div className="flex items-center justify-between">
              <h2 className="flex items-center gap-2 font-heading text-base font-bold text-navy">
                <Mail className="h-4 w-4 text-gold-ink" />
                <span>Workspace Gmail & Procurement Isolation</span>
              </h2>
              <span className="rounded-full border border-sand bg-beige px-2.5 py-0.5 font-mono text-[10px] font-semibold text-navy uppercase">
                {gmailConnection?.mode || "disconnected"}
              </span>
            </div>
            <p className="text-xs leading-relaxed text-ink-muted">
              {gmailConnection?.note ||
                "Google authentication is strictly identity-only and never grants mailbox access. Each organization must explicitly connect its own encrypted mailbox credentials."}
            </p>
          </div>

          {/* Audit Trail */}
          <div className="rounded-card border border-sand bg-paper p-5 shadow-card space-y-4">
            <div className="flex items-center justify-between">
              <h2 className="font-heading text-base font-bold text-navy">
                Security & Governance Audit Trail
              </h2>
              {loadingTab && <Loader2 className="h-4 w-4 animate-spin text-navy" />}
            </div>

            {!canReadAudit ? (
              <div className="flex items-start gap-2.5 rounded-control border border-status-risk/25 bg-status-risk-bg p-4 text-xs text-status-risk">
                <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" />
                <div>
                  <p className="font-semibold">Access Denied — Audit Trail Restricted</p>
                  <p className="mt-0.5">
                    Reading tenant security audit records requires the{" "}
                    <span className="font-mono">audit:read</span> permission (Organization Owner or
                    Project Manager).
                  </p>
                </div>
              </div>
            ) : auditEntries.length === 0 ? (
              <p className="text-xs text-ink-muted">
                No security audit events recorded yet for this organization.
              </p>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-left text-xs">
                  <thead>
                    <tr className="border-b border-sand font-mono text-[10px] uppercase text-ink-muted">
                      <th className="py-2 pr-3">Timestamp</th>
                      <th className="py-2 pr-3">Action</th>
                      <th className="py-2 pr-3">Actor</th>
                      <th className="py-2 pr-3">Outcome</th>
                      <th className="py-2">Detail</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-sand/70">
                    {auditEntries.map((ev) => (
                      <tr key={ev.event_id}>
                        <td className="py-2 pr-3 font-mono text-[11px] text-ink-muted whitespace-nowrap">
                          {ev.created_at.slice(0, 19).replace("T", " ")}
                        </td>
                        <td className="py-2 pr-3 font-mono font-semibold text-navy">{ev.action}</td>
                        <td className="py-2 pr-3 text-ink">{ev.actor_email || ev.actor_user_id}</td>
                        <td className="py-2 pr-3">
                          <span
                            className={cn(
                              "rounded px-1.5 py-0.5 font-mono text-[10px] font-semibold",
                              ev.outcome === "SUCCESS"
                                ? "bg-status-success-bg text-status-success"
                                : "bg-status-risk-bg text-status-risk"
                            )}
                          >
                            {ev.outcome}
                          </span>
                        </td>
                        <td className="py-2 text-ink-muted">{ev.reason || ev.resource_id || "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
