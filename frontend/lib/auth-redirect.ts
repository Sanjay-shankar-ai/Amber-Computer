/**
 * Open-redirect-safe destination validation and environment-driven app origin helpers.
 * Never hardcodes localhost for production OAuth callbacks.
 */

export const DEFAULT_POST_LOGIN_PATH = "/chat";
export const ONBOARDING_PATH = "/onboarding";

const ALLOWED_REDIRECT_PREFIXES = [
  "/",
  "/chat",
  "/chatbot",
  "/vendor-mail",
  "/sourcing",
  "/onboarding",
  "/workspace",
];

/**
 * Validate and normalize a post-authentication redirect path.
 * Rejects absolute URLs, protocol-relative URLs (//evil.com), backslashes,
 * control characters, and auth callback loops.
 */
export function sanitizeRedirectPath(
  candidate: string | null | undefined,
  fallback: string = DEFAULT_POST_LOGIN_PATH
): string {
  if (!candidate) return fallback;
  const trimmed = candidate.trim();
  if (!trimmed.startsWith("/")) return fallback;
  if (trimmed.startsWith("//") || trimmed.startsWith("/\\")) return fallback;
  if (/[\r\n\t\\]/.test(trimmed)) return fallback;
  if (trimmed.includes("://")) return fallback;

  // Prevent redirect loops back into auth handlers
  if (trimmed.startsWith("/auth/")) return fallback;

  // Extract pathname without query/hash for prefix allowlist check
  const pathname = trimmed.split(/[?#]/, 1)[0] || "/";
  const allowed = ALLOWED_REDIRECT_PREFIXES.some(
    (prefix) => pathname === prefix || (prefix !== "/" && pathname.startsWith(`${prefix}/`))
  );
  return allowed ? trimmed : fallback;
}

/**
 * Resolve the canonical application origin from explicit environment configuration
 * or the active browser / request origin (never hardcodes localhost in production).
 */
export function resolveAppOrigin(requestOrigin?: string): string {
  const configured = (process.env.NEXT_PUBLIC_APP_URL || "").trim().replace(/\/+$/, "");
  if (configured && /^https?:\/\//i.test(configured)) {
    return configured;
  }
  if (typeof window !== "undefined" && window.location?.origin) {
    return window.location.origin.replace(/\/+$/, "");
  }
  if (requestOrigin && /^https?:\/\//i.test(requestOrigin)) {
    return requestOrigin.replace(/\/+$/, "");
  }
  return "";
}

/**
 * Resolve Supabase public URL and publishable/anon key from environment variables.
 * Never reads or references service-role keys or Google Client Secrets.
 */
export function getSupabasePublicConfig(): { url: string; anonKey: string; configured: boolean } {
  const url = (process.env.NEXT_PUBLIC_SUPABASE_URL || "").trim().replace(/\/+$/, "");
  const anonKey = (
    process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY ||
    process.env.NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY ||
    ""
  ).trim();
  return {
    url,
    anonKey,
    configured: Boolean(url && anonKey),
  };
}
