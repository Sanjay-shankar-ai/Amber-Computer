import { after, NextResponse, type NextRequest } from "next/server";
import { createSupabaseServerClient } from "@/lib/supabase/server";
import {
  DEFAULT_POST_LOGIN_PATH,
  resolveAppOrigin,
  sanitizeRedirectPath,
} from "@/lib/auth-redirect";

const REMEMBER_ME_COOKIE = "amber_remember_me";
const WELCOME_EMAIL_REQUEST_TIMEOUT_MS = 14000;

function buildErrorRedirect(origin: string, code: string): NextResponse {
  const dest = new URL("/", origin);
  dest.searchParams.set("login", "1");
  dest.searchParams.set("auth_error", code);
  return NextResponse.redirect(dest);
}

function resolveBackendBase(request: NextRequest): string {
  const configured = (process.env.NEXT_PUBLIC_AMBER_API_URL || "").trim().replace(/\/+$/, "");
  if (configured.startsWith("http://") || configured.startsWith("https://")) {
    return configured;
  }
  if (configured.startsWith("/")) {
    return `${request.nextUrl.origin}${configured}`;
  }
  return "http://127.0.0.1:8100";
}

function scheduleFirstTimeWelcomeEmail(
  backendBase: string,
  accessToken: string,
  accountCreatedAt: string | undefined,
  appOrigin: string
): void {
  if (!accessToken || !accountCreatedAt) return;
  // Next.js 15 `after()` hooks into Vercel's waitUntil lifecycle (and runs safely post-response locally),
  // keeping the OAuth redirect fast while letting bounded synchronous backend SMTP + DB persistence finish.
  after(async () => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), WELCOME_EMAIL_REQUEST_TIMEOUT_MS);
    try {
      await fetch(`${backendBase}/api/auth/welcome-email`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${accessToken}`,
        },
        body: JSON.stringify({
          account_created_at: accountCreatedAt,
          app_origin: appOrigin,
        }),
        cache: "no-store",
        signal: controller.signal,
      });
    } catch {
      // Never propagate transactional email errors into the OAuth callback lifecycle
    } finally {
      clearTimeout(timer);
    }
  });
}

/**
 * OAuth & Password Recovery PKCE callback route: /auth/callback
 * 1. Handles OAuth cancellation or upstream provider errors without exposing internals.
 * 2. Exchanges the one-time PKCE authorization code for secure HTTP cookies via Supabase SSR,
 *    honoring the Remember me preference (persistent vs session-only cookie lifetime).
 * 3. Verifies authenticated user identity server-side via getUser().
 * 4. For newly created verified Google OAuth users, fires a non-blocking server-side
 *    welcome-email check without delaying login redirection.
 * 5. Redirects directly to the requested Amber workspace/chatbot destination (default /chat)
 *    or `/chat?reset_password=1` for password recovery, without any onboarding gate.
 */
export async function GET(request: NextRequest) {
  const requestOrigin = resolveAppOrigin(request.nextUrl.origin) || request.nextUrl.origin;
  const searchParams = request.nextUrl.searchParams;

  const oauthError = searchParams.get("error");
  if (oauthError) {
    const normalized = oauthError === "access_denied" ? "cancelled" : "oauth_failed";
    return buildErrorRedirect(requestOrigin, normalized);
  }

  const code = searchParams.get("code");
  if (!code) {
    return buildErrorRedirect(requestOrigin, "missing_code");
  }

  const rememberParam = searchParams.get("remember");
  const rememberMe =
    rememberParam !== null
      ? rememberParam !== "0"
      : request.cookies.get(REMEMBER_ME_COOKIE)?.value !== "0";

  const supabase = await createSupabaseServerClient({ sessionOnly: !rememberMe });
  if (!supabase) {
    return buildErrorRedirect(requestOrigin, "config_missing");
  }

  const { data: exchangeData, error: exchangeError } =
    await supabase.auth.exchangeCodeForSession(code);

  if (exchangeError || !exchangeData?.session) {
    return buildErrorRedirect(requestOrigin, "exchange_failed");
  }

  // Validate user identity with Supabase Auth server rather than trusting session alone
  const { data: userData, error: userError } = await supabase.auth.getUser();
  if (userError || !userData?.user) {
    await supabase.auth.signOut().catch(() => {});
    return buildErrorRedirect(requestOrigin, "session_invalid");
  }

  const callbackType = (searchParams.get("type") || "").trim().toLowerCase();
  const isRecovery = callbackType === "recovery";
  const provider = String(userData.user.app_metadata?.provider || "").toLowerCase();

  // Trigger automated first-time welcome email via Next.js `after()` (serverless waitUntil-compatible; never blocks redirect)
  if (!isRecovery && provider === "google" && exchangeData.session.access_token) {
    scheduleFirstTimeWelcomeEmail(
      resolveBackendBase(request),
      exchangeData.session.access_token,
      userData.user.created_at,
      requestOrigin
    );
  }

  const rawNext = searchParams.get("next");
  const fallbackDest = isRecovery ? "/chat?reset_password=1" : DEFAULT_POST_LOGIN_PATH;
  const safeNext = sanitizeRedirectPath(
    rawNext === "/onboarding" ? DEFAULT_POST_LOGIN_PATH : rawNext,
    fallbackDest
  );

  const redirectResp = NextResponse.redirect(new URL(safeNext, requestOrigin));
  const isProd = process.env.NODE_ENV === "production";
  redirectResp.cookies.set(REMEMBER_ME_COOKIE, rememberMe ? "1" : "0", {
    sameSite: "lax",
    secure: isProd,
    path: "/",
    ...(rememberMe ? { maxAge: 60 * 60 * 24 * 365 } : {}),
  });
  return redirectResp;
}
