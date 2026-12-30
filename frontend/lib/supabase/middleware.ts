import { createServerClient } from "@supabase/ssr";
import { NextResponse, type NextRequest } from "next/server";
import {
  DEFAULT_POST_LOGIN_PATH,
  getSupabasePublicConfig,
  sanitizeRedirectPath,
} from "@/lib/auth-redirect";

const PROTECTED_PREFIXES = ["/chat", "/chatbot", "/vendor-mail", "/sourcing"];
const ONBOARDING_PREFIX = "/onboarding";
const DEMO_SESSION_COOKIE = "amber_demo_session";
const REMEMBER_ME_COOKIE = "amber_remember_me";

function buildCookieWriteOptions(
  options: Record<string, any> | undefined,
  value: string,
  isProd: boolean,
  isSessionOnly: boolean
): Record<string, any> {
  const isDeleting = !value || options?.maxAge === 0;
  const nextOpts: Record<string, any> = {
    ...options,
    sameSite: "lax",
    secure: isProd,
    path: "/",
  };
  if (isSessionOnly && !isDeleting) {
    delete nextOpts.maxAge;
    delete nextOpts.expires;
  }
  return nextOpts;
}

function isProtectedWorkspacePath(pathname: string): boolean {
  return PROTECTED_PREFIXES.some(
    (prefix) => pathname === prefix || pathname.startsWith(`${prefix}/`)
  );
}

function isOnboardingPath(pathname: string): boolean {
  return pathname === ONBOARDING_PREFIX || pathname.startsWith(`${ONBOARDING_PREFIX}/`);
}

function resolveBackendBaseForServer(request: NextRequest): string {
  const configured = (process.env.NEXT_PUBLIC_AMBER_API_URL || "").trim().replace(/\/+$/, "");
  if (configured.startsWith("http://") || configured.startsWith("https://")) {
    return configured;
  }
  if (configured.startsWith("/")) {
    return `${request.nextUrl.origin}${configured}`;
  }
  return "http://127.0.0.1:8100";
}

async function verifyDemoCookieWithBackend(
  request: NextRequest,
  demoCookie: string
): Promise<boolean> {
  try {
    const base = resolveBackendBaseForServer(request);
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 3500);
    try {
      const res = await fetch(`${base}/api/auth/me`, {
        method: "GET",
        headers: {
          Accept: "application/json",
          Cookie: `${DEMO_SESSION_COOKIE}=${encodeURIComponent(demoCookie)}`,
        },
        cache: "no-store",
        signal: controller.signal,
      });
      if (!res.ok) return false;
      const data = await res.json().catch(() => ({}));
      return Boolean(data?.user?.user_id);
    } finally {
      clearTimeout(timer);
    }
  } catch {
    return false;
  }
}

export async function updateSessionAndGuardRoutes(request: NextRequest): Promise<NextResponse> {
  const { pathname, search } = request.nextUrl;

  const isSessionOnly = request.cookies.get(REMEMBER_ME_COOKIE)?.value === "0";

  // Always allow public landing, auth callback/logout handlers, API proxy routes, and static assets
  if (
    pathname === "/" ||
    pathname.startsWith("/auth/") ||
    pathname.startsWith("/amber-api/") ||
    pathname.startsWith("/api/") ||
    pathname.startsWith("/_next/")
  ) {
    const { url, anonKey, configured } = getSupabasePublicConfig();
    if (!configured || pathname !== "/") {
      return NextResponse.next();
    }
    let passthrough = NextResponse.next({ request });
    const isProd = process.env.NODE_ENV === "production";
    const supabase = createServerClient(url, anonKey, {
      cookieOptions: { sameSite: "lax", secure: isProd, path: "/" },
      cookies: {
        getAll: () => request.cookies.getAll(),
        setAll(cookiesToSet) {
          cookiesToSet.forEach(({ name, value }) => request.cookies.set(name, value));
          passthrough = NextResponse.next({ request });
          cookiesToSet.forEach(({ name, value, options }) =>
            passthrough.cookies.set(
              name,
              value,
              buildCookieWriteOptions(options, value, isProd, isSessionOnly)
            )
          );
        },
      },
    });
    await supabase.auth.getUser().catch(() => null);
    return passthrough;
  }

  const requiresAuth = isProtectedWorkspacePath(pathname) || isOnboardingPath(pathname);
  if (!requiresAuth) {
    return NextResponse.next();
  }

  let response = NextResponse.next({ request });
  const isProd = process.env.NODE_ENV === "production";
  const { url, anonKey, configured } = getSupabasePublicConfig();

  // 1. Check Supabase SSR cookie session first (cryptographically verified via getUser())
  if (configured) {
    const supabase = createServerClient(url, anonKey, {
      cookieOptions: { sameSite: "lax", secure: isProd, path: "/" },
      cookies: {
        getAll: () => request.cookies.getAll(),
        setAll(cookiesToSet) {
          cookiesToSet.forEach(({ name, value }) => request.cookies.set(name, value));
          response = NextResponse.next({ request });
          cookiesToSet.forEach(({ name, value, options }) =>
            response.cookies.set(
              name,
              value,
              buildCookieWriteOptions(options, value, isProd, isSessionOnly)
            )
          );
        },
      },
    });

    const { data: userData } = await supabase.auth.getUser().catch(() => ({ data: { user: null } }));
    if (userData?.user) {
      // No mandatory onboarding: authenticated Google users go directly to /chat
      if (isOnboardingPath(pathname)) {
        return NextResponse.redirect(new URL(DEFAULT_POST_LOGIN_PATH, request.url));
      }
      return response;
    }
  }

  // 2. Fallback: Check preserved Demo / local workspace HttpOnly session cookie against backend
  const demoCookie = request.cookies.get(DEMO_SESSION_COOKIE)?.value?.trim();
  if (demoCookie) {
    const ok = await verifyDemoCookieWithBackend(request, demoCookie);
    if (ok) {
      if (isOnboardingPath(pathname)) {
        return NextResponse.redirect(new URL(DEFAULT_POST_LOGIN_PATH, request.url));
      }
      return response;
    }
    response.cookies.delete(DEMO_SESSION_COOKIE);
  }

  // 3. Unauthenticated access to protected route -> redirect cleanly to landing with login prompt (no loop)
  const safeNext = sanitizeRedirectPath(
    isOnboardingPath(pathname) ? DEFAULT_POST_LOGIN_PATH : `${pathname}${search}`,
    DEFAULT_POST_LOGIN_PATH
  );
  const loginRedirect = new URL("/", request.url);
  loginRedirect.searchParams.set("login", "1");
  loginRedirect.searchParams.set("next", safeNext);
  return NextResponse.redirect(loginRedirect);
}
