import { createServerClient } from "@supabase/ssr";
import type { SupabaseClient } from "@supabase/supabase-js";
import { cookies } from "next/headers";
import { getSupabasePublicConfig } from "@/lib/auth-redirect";

const REMEMBER_ME_COOKIE = "amber_remember_me";

/**
 * Create a request-scoped Next.js 15 Server Supabase client using async cookies().
 * Honors the non-sensitive `amber_remember_me` preference so session-only logins
 * write browser-session cookies (omitting maxAge/expires) while remembered logins
 * preserve persistent cookies across browser restarts.
 */
export async function createSupabaseServerClient(opts?: {
  sessionOnly?: boolean;
}): Promise<SupabaseClient | null> {
  const { url, anonKey, configured } = getSupabasePublicConfig();
  if (!configured) {
    return null;
  }

  const cookieStore = await cookies();
  const isProd = process.env.NODE_ENV === "production";
  const isSessionOnly =
    opts?.sessionOnly ?? cookieStore.get(REMEMBER_ME_COOKIE)?.value === "0";

  return createServerClient(url, anonKey, {
    cookieOptions: {
      sameSite: "lax",
      secure: isProd,
      path: "/",
    },
    cookies: {
      getAll() {
        return cookieStore.getAll();
      },
      setAll(cookiesToSet) {
        try {
          cookiesToSet.forEach(({ name, value, options }) => {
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
            cookieStore.set(name, value, nextOpts);
          });
        } catch {
          // Called from a Server Component where mutating cookies is disallowed;
          // Next.js middleware handles session refresh writes.
        }
      },
    },
  });
}
