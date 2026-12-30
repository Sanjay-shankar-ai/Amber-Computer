"use client";

import React, { createContext, useCallback, useContext, useEffect, useState } from "react";
import { amberApi } from "./api-client";
import {
  DEFAULT_POST_LOGIN_PATH,
  getSupabasePublicConfig,
  ONBOARDING_PATH,
  resolveAppOrigin,
  sanitizeRedirectPath,
} from "./auth-redirect";
import { chatApi, setActiveAuthToken, setActiveTenantHeaders } from "./chat-api";
import { CITATIONS, SOURCE_DOCUMENTS } from "./fixtures";
import {
  clearRememberMePreference,
  createSupabaseBrowserClient,
  setRememberMePreference,
} from "./supabase/client";
import { SourceDocumentView, SourceRef } from "./types";
import {
  OrganizationProject,
  WorkspaceGmailStatus,
  WorkspaceMembership,
  workspaceApi,
} from "./workspace-api";

export interface ToastItem {
  id: string;
  title: string;
  detail?: string;
  tone: "ok" | "warn" | "risk" | "info";
}

export type ChatThemeMode = "light" | "dark";
export type AuthModalTab = "login" | "register";
export type SetPasswordModalMode = "set" | "update" | "recovery";

export interface AuthUser {
  user_id: string;
  full_name: string;
  email: string;
  role_title: string;
  company: string;
  created_at: string;
  avatar_url?: string | null;
  auth_provider?: "google" | "supabase" | "demo" | "local";
  linked_providers?: string[];
  has_password_auth?: boolean;
  email_verified?: boolean;
  roles?: string[];
  permissions?: string[];
  organization_ids?: string[];
  workspace_ids?: string[];
  memberships?: WorkspaceMembership[];
  active_organization_id?: string | null;
  active_workspace_id?: string | null;
  active_project_id?: string | null;
  is_demo_session?: boolean;
  access_status?: "active" | "onboarding_pending";
  can_execute_external_actions?: boolean;
}

const CHAT_THEME_KEY = "amber_chat_theme";
const AUTH_TOKEN_KEY = "amber_auth_token";
const ACTIVE_TENANT_STORAGE_KEY = "amber_active_tenant_selection_v2";
const PROJECT_VIEW_CACHE_STORAGE_KEY = "amber_project_view_cache_v1";
const ACTIVE_CONV_STORAGE_KEY = "amber_active_conversation_id";

function clearClientTenantCaches(): void {
  chatApi.invalidateConversationCache();
  if (typeof window === "undefined") return;
  try {
    window.sessionStorage.removeItem(PROJECT_VIEW_CACHE_STORAGE_KEY);
    window.localStorage.removeItem(ACTIVE_CONV_STORAGE_KEY);
  } catch {}
}

const AUTH_ERROR_MESSAGES: Record<string, string> = {
  cancelled: "Google sign-in was cancelled. You can try again or sign in with workspace credentials.",
  oauth_failed: "Google sign-in could not be completed. Please try again.",
  missing_code: "Authentication callback was missing an authorization code. Please try signing in again.",
  config_missing: "Google authentication is not yet configured in this environment. Set NEXT_PUBLIC_SUPABASE_URL and NEXT_PUBLIC_SUPABASE_ANON_KEY.",
  exchange_failed: "We could not complete your Google session handshake. Please try again.",
  session_invalid: "Your Google session could not be verified. Please sign in again.",
  session_expired: "Your session has expired. Please sign in again to continue.",
};

async function authFetch(path: string, init?: RequestInit): Promise<any> {
  const res = await fetch(`/amber-api${path}`, {
    ...init,
    credentials: "include",
    headers: {
      "Content-Type": "application/json",
      ...(init?.headers || {}),
    },
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data?.detail || `Request failed (${res.status})`);
  }
  return data;
}

interface AppContextValue {
  backendOnline: boolean;

  // Chat-only theme (applies strictly on /chat and /chatbot; never landing page)
  chatTheme: ChatThemeMode;
  setChatTheme: (theme: ChatThemeMode) => void;
  toggleChatTheme: () => void;

  // Scroll-triggered header CTA visibility (driven by IntersectionObserver on hero CTA)
  heroCtaVisible: boolean;
  setHeroCtaVisible: (visible: boolean) => void;

  // Landing page 6-second cinematic intro -> 7th-second UI reveal state
  landingIntroDone: boolean;
  setLandingIntroDone: (done: boolean) => void;

  // Source Viewer Drawer
  sourceDrawerOpen: boolean;
  activeCitation: SourceRef | null;
  activeSourceDoc: SourceDocumentView | null;
  allCitations: SourceRef[];
  openSourceViewer: (citation: SourceRef) => Promise<void>;
  closeSourceViewer: () => void;
  stepCitation: (delta: -1 | 1) => void;

  // User Authentication Modal & Unified Session (Google OAuth via Supabase + Demo Workspace)
  authUser: AuthUser | null;
  authToken: string | null;
  authLoading: boolean;
  authErrorNotice: string | null;
  clearAuthErrorNotice: () => void;
  googleAuthEnabled: boolean;
  pendingRedirectPath: string | null;
  authModalOpen: boolean;
  authModalTab: AuthModalTab;
  setAuthModalTab: (tab: AuthModalTab) => void;
  openAuthModal: (tab?: AuthModalTab) => void;
  closeAuthModal: () => void;
  setPasswordModalOpen: boolean;
  setPasswordMode: SetPasswordModalMode;
  openSetPasswordModal: (mode?: SetPasswordModalMode) => void;
  closeSetPasswordModal: () => void;
  openChatOrAuth: (e?: React.MouseEvent, targetPath?: string) => void;
  loginWithGoogle: (nextPath?: string, rememberMe?: boolean) => Promise<void>;
  loginUser: (email: string, password: string, rememberMe?: boolean) => Promise<void>;
  registerUser: (payload: {
    full_name: string;
    email: string;
    password: string;
    role_title?: string;
    company?: string;
    remember_me?: boolean;
  }) => Promise<void>;
  updateSupabasePassword: (newPassword: string) => Promise<void>;
  requestPasswordReset: (email: string) => Promise<void>;
  logoutUser: () => Promise<void>;

  // Multi-Tenant Workspace, Organization, Project & RBAC State
  memberships: WorkspaceMembership[];
  activeMembership: WorkspaceMembership | null;
  activeOrganizationId: string | null;
  activeWorkspaceId: string | null;
  activeProjectId: string | null;
  activeProject: OrganizationProject | null;
  activeRole: string;
  activeRoleLabel: string;
  activePermissions: string[];
  gmailConnection: WorkspaceGmailStatus | null;
  v2SchemaReady: boolean;
  workspaceVersion: number;
  hasPermission: (permission: string) => boolean;
  switchWorkspace: (workspaceId: string, projectId?: string | null) => void;
  refreshWorkspaceContext: () => Promise<AuthUser | null>;

  // Toasts
  toasts: ToastItem[];
  pushToast: (title: string, detail?: string, tone?: ToastItem["tone"]) => void;
  dismissToast: (id: string) => void;
}

const AppContext = createContext<AppContextValue | null>(null);

export function AppProvider({ children }: { children: React.ReactNode }) {
  const [backendOnline, setBackendOnline] = useState(false);
  const [chatTheme, setChatThemeState] = useState<ChatThemeMode>("light");
  const [heroCtaVisible, setHeroCtaVisible] = useState(true);
  const [landingIntroDone, setLandingIntroDone] = useState(false);

  useEffect(() => {
    try {
      const saved = window.localStorage.getItem(CHAT_THEME_KEY);
      if (saved === "light" || saved === "dark") {
        setChatThemeState(saved);
      }
    } catch {}
  }, []);

  const setChatTheme = useCallback((theme: ChatThemeMode) => {
    setChatThemeState(theme);
    try {
      window.localStorage.setItem(CHAT_THEME_KEY, theme);
    } catch {}
  }, []);

  const toggleChatTheme = useCallback(() => {
    setChatThemeState((prev) => {
      const next: ChatThemeMode = prev === "dark" ? "light" : "dark";
      try {
        window.localStorage.setItem(CHAT_THEME_KEY, next);
      } catch {}
      return next;
    });
  }, []);

  const [sourceDrawerOpen, setSourceDrawerOpen] = useState(false);
  const [activeCitation, setActiveCitation] = useState<SourceRef | null>(null);
  const [activeSourceDoc, setActiveSourceDoc] = useState<SourceDocumentView | null>(null);

  const [authUser, setAuthUser] = useState<AuthUser | null>(null);
  const [authToken, setAuthToken] = useState<string | null>(null);
  const [authLoading, setAuthLoading] = useState(true);
  const [authErrorNotice, setAuthErrorNotice] = useState<string | null>(null);
  const [pendingRedirectPath, setPendingRedirectPath] = useState<string | null>(null);
  const [authModalOpen, setAuthModalOpen] = useState(false);
  const [authModalTab, setAuthModalTab] = useState<AuthModalTab>("login");
  const [setPasswordModalOpen, setSetPasswordModalOpen] = useState(false);
  const [setPasswordMode, setSetPasswordMode] = useState<SetPasswordModalMode>("set");
  const googleAuthEnabled = getSupabasePublicConfig().configured;

  const [activeWorkspaceId, setActiveWorkspaceId] = useState<string | null>(null);
  const [activeProjectId, setActiveProjectId] = useState<string | null>(null);
  const [gmailConnection, setGmailConnection] = useState<WorkspaceGmailStatus | null>(null);
  const [v2SchemaReady, setV2SchemaReady] = useState<boolean>(false);
  const [workspaceVersion, setWorkspaceVersion] = useState<number>(0);

  const [toasts, setToasts] = useState<ToastItem[]>([]);

  const applyTenantSelection = useCallback(
    (user: AuthUser | null, preferredWs?: string | null, preferredPrj?: string | null) => {
      if (!user || !user.memberships || user.memberships.length === 0) {
        setActiveWorkspaceId(null);
        setActiveProjectId(null);
        setActiveTenantHeaders(null);
        return;
      }

      let savedWs = preferredWs || null;
      let savedPrj = preferredPrj || null;
      if (!savedWs && typeof window !== "undefined") {
        try {
          const raw = window.localStorage.getItem(`${ACTIVE_TENANT_STORAGE_KEY}:${user.user_id}`);
          if (raw) {
            const parsed = JSON.parse(raw) as { workspaceId?: string; projectId?: string };
            savedWs = parsed.workspaceId || null;
            savedPrj = parsed.projectId || null;
          }
        } catch {}
      }

      const chosen =
        user.memberships.find((m) => m.workspace_id === savedWs) ||
        user.memberships.find((m) => m.workspace_id === user.active_workspace_id) ||
        user.memberships[0];

      const chosenProj =
        chosen.projects.find((p) => p.project_id === savedPrj) ||
        chosen.projects.find((p) => p.project_id === user.active_project_id) ||
        chosen.projects[0] ||
        null;

      const nextWs = chosen.workspace_id;
      const nextPrj = chosenProj?.project_id || null;

      setActiveWorkspaceId(nextWs);
      setActiveProjectId(nextPrj);
      setActiveTenantHeaders({
        orgId: chosen.organization_id,
        workspaceId: nextWs,
        projectId: nextPrj,
      });
      if (typeof window !== "undefined") {
        try {
          window.localStorage.setItem(
            `${ACTIVE_TENANT_STORAGE_KEY}:${user.user_id}`,
            JSON.stringify({ orgId: chosen.organization_id, workspaceId: nextWs, projectId: nextPrj })
          );
        } catch {}
      }
    },
    []
  );

  const clearAuthErrorNotice = useCallback(() => setAuthErrorNotice(null), []);

  const pushToast = useCallback(
    (title: string, detail?: string, tone: ToastItem["tone"] = "info") => {
      const id = `t-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
      setToasts((prev) => [...prev.slice(-3), { id, title, detail, tone }]);
      window.setTimeout(() => {
        setToasts((prev) => prev.filter((x) => x.id !== id));
      }, 4500);
    },
    []
  );

  const dismissToast = useCallback((id: string) => {
    setToasts((prev) => prev.filter((x) => x.id !== id));
  }, []);

  const hydrateBackendProfile = useCallback(
    async (bearerToken?: string | null): Promise<AuthUser | null> => {
      try {
        const headers: Record<string, string> = {};
        if (bearerToken) {
          headers.Authorization = `Bearer ${bearerToken}`;
        }
        const d = await authFetch("/api/auth/me", { headers });
        if (d?.user) {
          const u = d.user as AuthUser;
          setAuthUser(u);
          applyTenantSelection(u);
          return u;
        }
      } catch {
        // ignore invalid/expired session
      }
      return null;
    },
    [applyTenantSelection]
  );

  const memberships = authUser?.memberships || [];
  const activeMembership =
    memberships.find((m) => m.workspace_id === activeWorkspaceId) || memberships[0] || null;
  const activeOrganizationId = activeMembership?.organization_id || authUser?.active_organization_id || null;
  const activeProject =
    activeMembership?.projects.find((p) => p.project_id === activeProjectId) ||
    activeMembership?.projects[0] ||
    null;
  const activeRole = activeMembership?.role || authUser?.roles?.[0] || "viewer";
  const activeRoleLabel = activeMembership?.role_label || authUser?.role_title || activeRole;
  const activePermissions = activeMembership?.permissions || authUser?.permissions || [];

  const hasPermission = useCallback(
    (permission: string) => activePermissions.includes(permission),
    [activePermissions]
  );

  const switchWorkspace = useCallback(
    (workspaceId: string, projectId?: string | null) => {
      if (!authUser) return;
      const target = (authUser.memberships || []).find((m) => m.workspace_id === workspaceId);
      if (!target) return;
      const nextProj =
        (projectId && target.projects.find((p) => p.project_id === projectId)?.project_id) ||
        target.projects[0]?.project_id ||
        null;

      // Immediately clear ALL tenant-sensitive frontend caches before updating context
      clearClientTenantCaches();
      applyTenantSelection(authUser, target.workspace_id, nextProj);
      setWorkspaceVersion((v) => v + 1);
      pushToast(
        "Workspace switched",
        `${target.organization_name}${nextProj ? ` · ${target.projects.find((p) => p.project_id === nextProj)?.name || nextProj}` : ""}`,
        "info"
      );
      void workspaceApi
        .getContext()
        .then((ctx) => {
          setGmailConnection(ctx.gmail_connection || null);
          setV2SchemaReady(Boolean(ctx.v2_schema_ready));
        })
        .catch(() => {});
    },
    [applyTenantSelection, authUser, pushToast]
  );

  const refreshWorkspaceContext = useCallback(async (): Promise<AuthUser | null> => {
    const u = await hydrateBackendProfile(authToken);
    setWorkspaceVersion((v) => v + 1);
    return u;
  }, [authToken, hydrateBackendProfile]);

  // Inspect query parameters (?login=1&next=...&auth_error=...) once on client entry
  useEffect(() => {
    if (typeof window === "undefined") return;
    const params = new URLSearchParams(window.location.search);
    const errCode = params.get("auth_error");
    const loginFlag = params.get("login");
    const nextParam = params.get("next");
    const resetPwFlag = params.get("reset_password");

    if (nextParam) {
      setPendingRedirectPath(sanitizeRedirectPath(nextParam, DEFAULT_POST_LOGIN_PATH));
    }
    if (resetPwFlag === "1") {
      setSetPasswordMode("recovery");
      setSetPasswordModalOpen(true);
    }
    if (errCode) {
      setAuthErrorNotice(
        AUTH_ERROR_MESSAGES[errCode] || "Authentication could not be completed. Please try again."
      );
      setAuthModalTab("login");
      setAuthModalOpen(true);
    } else if (loginFlag === "1") {
      setAuthModalTab("login");
      setAuthModalOpen(true);
    }

    if (errCode || loginFlag || nextParam || resetPwFlag) {
      params.delete("auth_error");
      params.delete("login");
      params.delete("next");
      params.delete("reset_password");
      const remaining = params.toString();
      const cleanUrl = `${window.location.pathname}${remaining ? `?${remaining}` : ""}${window.location.hash}`;
      window.history.replaceState({}, "", cleanUrl);
    }
  }, []);

  // Unified session hydration: Supabase SSR Google session + preserved Demo/local session
  useEffect(() => {
    let active = true;
    const supabase = createSupabaseBrowserClient();

    async function initAuth() {
      setAuthLoading(true);
      try {
        // 1. Check Supabase OAuth session first (verified with getUser(), refreshing expired access token cleanly)
        if (supabase) {
          const { data: userRes } = await supabase.auth.getUser().catch(() => ({ data: { user: null } }));
          if (active && userRes?.user) {
            const { data: sessRes } = await supabase.auth.getSession().catch(() => ({ data: { session: null } }));
            let accessToken = sessRes?.session?.access_token ?? null;
            if (!accessToken) {
              const { data: refRes } = await supabase.auth.refreshSession().catch(() => ({ data: { session: null } }));
              accessToken = refRes?.session?.access_token ?? null;
            }
            if (accessToken) {
              setAuthToken(accessToken);
              setActiveAuthToken(accessToken);
              const backendUser = await hydrateBackendProfile(accessToken);
              if (active && !backendUser) {
                // Fallback display profile derived strictly from verified Supabase getUser()
                const u = userRes.user;
                const meta = (u.user_metadata || {}) as Record<string, any>;
                setAuthUser({
                  user_id: u.id,
                  full_name: String(meta.full_name || meta.name || u.email || "Google User"),
                  email: String(u.email || ""),
                  avatar_url: meta.avatar_url || meta.picture || null,
                  auth_provider: (u.app_metadata?.provider === "google" ? "google" : "supabase"),
                  role_title: "Demo Workspace User",
                  company: "",
                  roles: ["google_demo_user"],
                  workspace_ids: ["WS-DEMO-ALPHA"],
                  access_status: "active",
                  can_execute_external_actions: false,
                  created_at: String(u.created_at || ""),
                });
              }
              return;
            }
          }
        }

        // 2. Fallback: existing Demo / local workspace session (sessionStorage for session-only, localStorage for Remember me, or HttpOnly cookie)
        let savedToken: string | null = null;
        try {
          savedToken =
            window.sessionStorage.getItem(AUTH_TOKEN_KEY) ||
            window.localStorage.getItem(AUTH_TOKEN_KEY);
        } catch {}
        if (savedToken) {
          setActiveAuthToken(savedToken);
        }
        const backendUser = await hydrateBackendProfile(savedToken);
        if (active && backendUser) {
          if (savedToken) setAuthToken(savedToken);
        } else if (active && savedToken) {
          try {
            window.sessionStorage.removeItem(AUTH_TOKEN_KEY);
            window.localStorage.removeItem(AUTH_TOKEN_KEY);
          } catch {}
          setActiveAuthToken(null);
          setAuthToken(null);
        }
      } finally {
        if (active) setAuthLoading(false);
      }
    }

    void initAuth();

    // Subscribe to Supabase auth token refreshes & sign-out events
    if (!supabase) {
      return () => {
        active = false;
      };
    }

    const {
      data: { subscription },
    } = supabase.auth.onAuthStateChange((event, session) => {
      if (!active) return;
      if (event === "SIGNED_OUT") {
        setActiveAuthToken(null);
        setAuthToken(null);
        setAuthUser(null);
        chatApi.invalidateConversationCache();
        return;
      }
      if (event === "PASSWORD_RECOVERY" && session?.access_token) {
        setAuthToken(session.access_token);
        setActiveAuthToken(session.access_token);
        void hydrateBackendProfile(session.access_token);
        setSetPasswordMode("recovery");
        setSetPasswordModalOpen(true);
        return;
      }
      if ((event === "SIGNED_IN" || event === "TOKEN_REFRESHED") && session?.access_token) {
        setAuthToken(session.access_token);
        setActiveAuthToken(session.access_token);
        void hydrateBackendProfile(session.access_token);
      }
    });

    return () => {
      active = false;
      subscription.unsubscribe();
    };
  }, [hydrateBackendProfile]);

  // Probe live backend health silently once on mount
  useEffect(() => {
    amberApi
      .health()
      .then(() => setBackendOnline(true))
      .catch(() => setBackendOnline(false));
  }, []);

  const allCitations = Object.values(CITATIONS);

  const openSourceViewer = useCallback(
    async (citation: SourceRef) => {
      setActiveCitation(citation);
      setSourceDrawerOpen(true);

      const key = `${citation.document}|${citation.locator}`;
      if (backendOnline) {
        try {
          const doc = await amberApi.fetchSource(citation.document, citation.locator);
          setActiveSourceDoc(doc);
          return;
        } catch {
          // fallback cleanly to fixture or inline excerpt view
        }
      }
      if (SOURCE_DOCUMENTS[key]) {
        setActiveSourceDoc(SOURCE_DOCUMENTS[key]);
      } else {
        setActiveSourceDoc({
          document: citation.document,
          title: citation.document.toUpperCase(),
          source_type: citation.source_type,
          locator: citation.locator,
          pdf_lines: [
            { lineNo: 1, text: `SOURCE LOCATOR: ${citation.locator}` },
            { lineNo: 2, text: citation.excerpt, highlight: true },
          ],
          cited_by: citation.citedBy || ["Active Query Finding"],
        });
      }
    },
    [backendOnline]
  );

  const closeSourceViewer = useCallback(() => {
    setSourceDrawerOpen(false);
  }, []);

  const stepCitation = useCallback(
    (delta: -1 | 1) => {
      if (!activeCitation) return;
      const idx = allCitations.findIndex(
        (c) => c.document === activeCitation.document && c.locator === activeCitation.locator
      );
      if (idx === -1) return;
      const next = allCitations[(idx + delta + allCitations.length) % allCitations.length];
      void openSourceViewer(next);
    },
    [activeCitation, allCitations, openSourceViewer]
  );

  const openAuthModal = useCallback((tab: AuthModalTab = "login") => {
    setAuthModalTab(tab);
    setAuthModalOpen(true);
  }, []);

  const closeAuthModal = useCallback(() => {
    setAuthModalOpen(false);
  }, []);

  const openSetPasswordModal = useCallback(
    (mode?: SetPasswordModalMode) => {
      if (mode) {
        setSetPasswordMode(mode);
      } else {
        setSetPasswordMode(authUser?.has_password_auth ? "update" : "set");
      }
      setSetPasswordModalOpen(true);
    },
    [authUser?.has_password_auth]
  );

  const closeSetPasswordModal = useCallback(() => {
    setSetPasswordModalOpen(false);
  }, []);

  const openChatOrAuth = useCallback(
    (e?: React.MouseEvent, targetPath: string = "/chat?new=1") => {
      if (authUser) return;
      e?.preventDefault();
      setPendingRedirectPath(sanitizeRedirectPath(targetPath, DEFAULT_POST_LOGIN_PATH));
      setAuthModalTab("login");
      setAuthModalOpen(true);
    },
    [authUser]
  );

  const loginWithGoogle = useCallback(
    async (nextPath?: string, rememberMe: boolean = true) => {
      setRememberMePreference(rememberMe);
      const supabase = createSupabaseBrowserClient();
      if (!supabase) {
        throw new Error(AUTH_ERROR_MESSAGES.config_missing);
      }
      const origin = resolveAppOrigin();
      if (!origin) {
        throw new Error("Could not determine application callback URL.");
      }
      const safeNext = sanitizeRedirectPath(
        nextPath || pendingRedirectPath || DEFAULT_POST_LOGIN_PATH,
        DEFAULT_POST_LOGIN_PATH
      );
      const callbackUrl = `${origin}/auth/callback?next=${encodeURIComponent(safeNext)}&remember=${rememberMe ? "1" : "0"}`;

      // Request ONLY identity permissions (no Gmail read/write/send scopes; select_account preserves returning account choice without forcing consent)
      const { error } = await supabase.auth.signInWithOAuth({
        provider: "google",
        options: {
          redirectTo: callbackUrl,
          queryParams: {
            prompt: "select_account",
          },
        },
      });
      if (error) {
        throw new Error(error.message || AUTH_ERROR_MESSAGES.oauth_failed);
      }
    },
    [pendingRedirectPath]
  );

  const loginUser = useCallback(
    async (email: string, password: string, rememberMe: boolean = true) => {
      setRememberMePreference(rememberMe);
      const cleanIdent = email.trim();
      const lowIdent = cleanIdent.toLowerCase();
      const isSharedDemoIdent =
        lowIdent === "projectmanager" || lowIdent === "coordinator@carebridge.com";

      // 1. Unified Supabase email + password sign-in (resolves to the exact same verified Supabase UUID as Google OAuth)
      const supabase = createSupabaseBrowserClient();
      if (supabase && cleanIdent.includes("@") && !isSharedDemoIdent) {
        const { data: sbData, error: sbError } = await supabase.auth.signInWithPassword({
          email: lowIdent,
          password,
        });
        if (!sbError && sbData?.session?.access_token) {
          const { data: verifiedUserRes, error: verifyErr } = await supabase.auth.getUser();
          if (verifyErr || !verifiedUserRes?.user) {
            await supabase.auth.signOut().catch(() => {});
            throw new Error("Your session could not be verified. Please try again.");
          }
          const accessToken = sbData.session.access_token;
          setAuthToken(accessToken);
          setActiveAuthToken(accessToken);
          clearClientTenantCaches();
          try {
            window.localStorage.removeItem(AUTH_TOKEN_KEY);
            window.sessionStorage.removeItem(AUTH_TOKEN_KEY);
          } catch {}
          const backendUser = await hydrateBackendProfile(accessToken);
          const displayName =
            backendUser?.full_name ||
            String(
              verifiedUserRes.user.user_metadata?.full_name ||
                verifiedUserRes.user.user_metadata?.name ||
                verifiedUserRes.user.email ||
                "User"
            );
          if (!backendUser) {
            const u = verifiedUserRes.user;
            const meta = (u.user_metadata || {}) as Record<string, any>;
            const providers: string[] = Array.isArray(u.app_metadata?.providers)
              ? u.app_metadata.providers
              : [];
            setAuthUser({
              user_id: u.id,
              full_name: displayName,
              email: String(u.email || lowIdent),
              avatar_url: meta.avatar_url || meta.picture || null,
              auth_provider: providers.includes("google") ? "google" : "supabase",
              linked_providers: providers,
              has_password_auth: true,
              email_verified: true,
              role_title: "Demo Workspace User",
              company: "",
              roles: ["google_demo_user"],
              workspace_ids: ["WS-DEMO-ALPHA"],
              access_status: "active",
              can_execute_external_actions: false,
              created_at: String(u.created_at || ""),
            });
          }
          setWorkspaceVersion((v) => v + 1);
          setAuthModalOpen(false);
          setAuthErrorNotice(null);
          pushToast("Signed in", `Welcome back, ${displayName}.`, "ok");

          if (typeof window !== "undefined") {
            const dest = sanitizeRedirectPath(
              pendingRedirectPath && pendingRedirectPath !== ONBOARDING_PATH
                ? pendingRedirectPath
                : DEFAULT_POST_LOGIN_PATH,
              DEFAULT_POST_LOGIN_PATH
            );
            setPendingRedirectPath(null);
            if (window.location.pathname === "/" || pendingRedirectPath) {
              window.location.assign(dest);
            }
          }
          return;
        }
        // If Supabase password sign-in fails, fall through ONLY to check preserved legacy local accounts via cryptographic password check
      }

      // 2. Preserved evaluator demo account & legacy local backend credential login
      let data: any;
      try {
        data = await authFetch("/api/auth/login", {
          method: "POST",
          body: JSON.stringify({ email: cleanIdent, password, remember_me: rememberMe }),
        });
      } catch {
        throw new Error(
          "Invalid username/email or password. If you signed up with Google, sign in with Google once and set an Amber password in your account menu, or use Forgot password."
        );
      }
      setAuthUser(data.user);
      setAuthToken(data.token);
      setActiveAuthToken(data.token);
      clearClientTenantCaches();
      applyTenantSelection(data.user as AuthUser);
      setWorkspaceVersion((v) => v + 1);
      try {
        if (rememberMe) {
          window.localStorage.setItem(AUTH_TOKEN_KEY, data.token);
          window.sessionStorage.removeItem(AUTH_TOKEN_KEY);
        } else {
          window.sessionStorage.setItem(AUTH_TOKEN_KEY, data.token);
          window.localStorage.removeItem(AUTH_TOKEN_KEY);
        }
      } catch {}
      setAuthModalOpen(false);
      setAuthErrorNotice(null);
      pushToast("Signed in", `Welcome back, ${data.user.full_name}.`, "ok");

      if (pendingRedirectPath && typeof window !== "undefined") {
        const dest = sanitizeRedirectPath(
          pendingRedirectPath === ONBOARDING_PATH ? DEFAULT_POST_LOGIN_PATH : pendingRedirectPath,
          DEFAULT_POST_LOGIN_PATH
        );
        setPendingRedirectPath(null);
        window.location.assign(dest);
      }
    },
    [applyTenantSelection, hydrateBackendProfile, pendingRedirectPath, pushToast]
  );

  const updateSupabasePassword = useCallback(
    async (newPassword: string) => {
      const supabase = createSupabaseBrowserClient();
      if (!supabase) {
        throw new Error(AUTH_ERROR_MESSAGES.config_missing);
      }
      const { data: userRes, error: userErr } = await supabase.auth.getUser();
      if (userErr || !userRes?.user) {
        throw new Error("REAUTH_REQUIRED: Your session needs fresh authentication before setting a password.");
      }
      const { error } = await supabase.auth.updateUser({ password: newPassword });
      if (error) {
        const msg = (error.message || "").toLowerCase();
        if (msg.includes("reauth") || msg.includes("nonce") || msg.includes("recent")) {
          throw new Error("REAUTH_REQUIRED: Please re-authenticate with Google to confirm your identity before setting a password.");
        }
        throw new Error(error.message || "Could not update password. Please try again.");
      }
      // Refresh session JWT so updated linked providers ("email") reflect cleanly
      const { data: refData } = await supabase.auth.refreshSession().catch(() => ({ data: { session: null } }));
      const nextTok = refData?.session?.access_token || authToken;
      if (nextTok) {
        setAuthToken(nextTok);
        setActiveAuthToken(nextTok);
        await hydrateBackendProfile(nextTok);
      } else {
        setAuthUser((prev) =>
          prev
            ? {
                ...prev,
                has_password_auth: true,
                linked_providers: Array.from(new Set([...(prev.linked_providers || []), "email"])),
              }
            : prev
        );
      }
      setSetPasswordModalOpen(false);
      pushToast(
        "Amber password saved",
        "You can now sign in with either Google or your email and Amber password.",
        "ok"
      );
    },
    [authToken, hydrateBackendProfile, pushToast]
  );

  const requestPasswordReset = useCallback(async (email: string) => {
    const supabase = createSupabaseBrowserClient();
    if (!supabase) {
      throw new Error(AUTH_ERROR_MESSAGES.config_missing);
    }
    const origin = resolveAppOrigin();
    if (!origin) {
      throw new Error("Could not determine application callback URL.");
    }
    const redirectTo = `${origin}/auth/callback?type=recovery&next=${encodeURIComponent("/chat?reset_password=1")}`;
    // Always complete cleanly without revealing whether an email address is registered
    await supabase.auth.resetPasswordForEmail(email.trim().toLowerCase(), { redirectTo }).catch(() => {});
  }, []);

  const registerUser = useCallback(
    async (payload: {
      full_name: string;
      email: string;
      password: string;
      role_title?: string;
      company?: string;
      remember_me?: boolean;
    }) => {
      const rememberMe = payload.remember_me !== false;
      setRememberMePreference(rememberMe);
      const data = await authFetch("/api/auth/register", {
        method: "POST",
        body: JSON.stringify({ ...payload, remember_me: rememberMe }),
      });
      setAuthUser(data.user);
      setAuthToken(data.token);
      setActiveAuthToken(data.token);
      try {
        if (rememberMe) {
          window.localStorage.setItem(AUTH_TOKEN_KEY, data.token);
          window.sessionStorage.removeItem(AUTH_TOKEN_KEY);
        } else {
          window.sessionStorage.setItem(AUTH_TOKEN_KEY, data.token);
          window.localStorage.removeItem(AUTH_TOKEN_KEY);
        }
      } catch {}
      setAuthModalOpen(false);
      setAuthErrorNotice(null);
      chatApi.invalidateConversationCache();
      pushToast("Account created", `Signed in as ${data.user.full_name}.`, "ok");

      if (pendingRedirectPath && typeof window !== "undefined") {
        const dest = sanitizeRedirectPath(
          pendingRedirectPath === ONBOARDING_PATH ? DEFAULT_POST_LOGIN_PATH : pendingRedirectPath,
          DEFAULT_POST_LOGIN_PATH
        );
        setPendingRedirectPath(null);
        window.location.assign(dest);
      }
    },
    [pendingRedirectPath, pushToast]
  );

  const logoutUser = useCallback(async () => {
    const tok = authToken;
    setAuthUser(null);
    setAuthToken(null);
    setActiveAuthToken(null);
    setActiveTenantHeaders(null);
    setActiveWorkspaceId(null);
    setActiveProjectId(null);
    setGmailConnection(null);
    setAuthModalOpen(false);
    setAuthErrorNotice(null);
    clearClientTenantCaches();
    clearRememberMePreference();
    try {
      window.localStorage.removeItem(AUTH_TOKEN_KEY);
      window.sessionStorage.removeItem(AUTH_TOKEN_KEY);
    } catch {}

    const supabase = createSupabaseBrowserClient();
    if (supabase) {
      await supabase.auth.signOut().catch(() => {});
    }
    await fetch("/auth/logout", { method: "POST", credentials: "include" }).catch(() => {});
    if (tok) {
      await authFetch("/api/auth/logout", {
        method: "POST",
        headers: { Authorization: `Bearer ${tok}` },
      }).catch(() => {});
    }

    pushToast("Signed out", "You have been securely signed out.", "info");
    if (typeof window !== "undefined" && window.location.pathname !== "/") {
      window.location.assign("/");
    }
  }, [authToken, pushToast]);

  return (
    <AppContext.Provider
      value={{
        backendOnline,
        chatTheme,
        setChatTheme,
        toggleChatTheme,
        heroCtaVisible,
        setHeroCtaVisible,
        landingIntroDone,
        setLandingIntroDone,
        sourceDrawerOpen,
        activeCitation,
        activeSourceDoc,
        allCitations,
        openSourceViewer,
        closeSourceViewer,
        stepCitation,
        authUser,
        authToken,
        authLoading,
        authErrorNotice,
        clearAuthErrorNotice,
        googleAuthEnabled,
        pendingRedirectPath,
        authModalOpen,
        authModalTab,
        setAuthModalTab,
        openAuthModal,
        closeAuthModal,
        setPasswordModalOpen,
        setPasswordMode,
        openSetPasswordModal,
        closeSetPasswordModal,
        openChatOrAuth,
        loginWithGoogle,
        loginUser,
        registerUser,
        updateSupabasePassword,
        requestPasswordReset,
        logoutUser,
        memberships,
        activeMembership,
        activeOrganizationId,
        activeWorkspaceId,
        activeProjectId,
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
        toasts,
        pushToast,
        dismissToast,
      }}
    >
      {children}
    </AppContext.Provider>
  );
}

export function useApp() {
  const ctx = useContext(AppContext);
  if (!ctx) throw new Error("useApp must be used inside AppProvider");
  return ctx;
}
