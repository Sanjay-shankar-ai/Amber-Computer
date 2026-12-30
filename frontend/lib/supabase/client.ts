"use client";

import { createBrowserClient } from "@supabase/ssr";
import type { SupabaseClient } from "@supabase/supabase-js";
import { getSupabasePublicConfig } from "@/lib/auth-redirect";

export const REMEMBER_ME_COOKIE = "amber_remember_me";

let _browserClient: SupabaseClient | null = null;
let _browserClientSessionOnly: boolean | null = null;

/**
 * Read the non-sensitive Remember me preference cookie (defaults to true for returning users).
 */
export function getRememberMePreference(): boolean {
  if (typeof document === "undefined") return true;
  const parts = document.cookie.split(";").map((c) => c.trim());
  const match = parts.find((c) => c.startsWith(`${REMEMBER_ME_COOKIE}=`));
  if (!match) return true;
  return match.split("=")[1] !== "0";
}

/**
 * Persist the non-sensitive Remember me preference flag (never stores tokens or credentials).
 */
export function setRememberMePreference(remember: boolean): void {
  if (typeof document === "undefined") return;
  const securePart =
    typeof window !== "undefined" && window.location.protocol === "https:" ? "; Secure" : "";
  if (remember) {
    document.cookie = `${REMEMBER_ME_COOKIE}=1; Path=/; Max-Age=31536000; SameSite=Lax${securePart}`;
  } else {
    // Session cookie: expires automatically when browser closes
    document.cookie = `${REMEMBER_ME_COOKIE}=0; Path=/; SameSite=Lax${securePart}`;
  }
  _browserClient = null;
  _browserClientSessionOnly = null;
}

export function clearRememberMePreference(): void {
  if (typeof document === "undefined") return;
  document.cookie = `${REMEMBER_ME_COOKIE}=; Path=/; Max-Age=0; SameSite=Lax`;
  _browserClient = null;
  _browserClientSessionOnly = null;
}

/**
 * Return a browser-side Supabase SSR client backed by secure cookies and PKCE OAuth flow.
 * Respects Remember me preference for cookie lifetime without storing tokens in localStorage.
 */
export function createSupabaseBrowserClient(): SupabaseClient | null {
  const { url, anonKey, configured } = getSupabasePublicConfig();
  if (!configured) {
    return null;
  }
  const sessionOnly = !getRememberMePreference();
  if (!_browserClient || _browserClientSessionOnly !== sessionOnly) {
    const isHttps = typeof window !== "undefined" && window.location.protocol === "https:";
    _browserClient = createBrowserClient(url, anonKey, {
      cookieOptions: {
        path: "/",
        sameSite: "lax",
        secure: isHttps,
        ...(sessionOnly ? { maxAge: undefined } : {}),
      },
      auth: {
        flowType: "pkce",
        detectSessionInUrl: false, // Handled server-side in /auth/callback
        persistSession: true,
        autoRefreshToken: true,
      },
    });
    _browserClientSessionOnly = sessionOnly;
  }
  return _browserClient;
}
