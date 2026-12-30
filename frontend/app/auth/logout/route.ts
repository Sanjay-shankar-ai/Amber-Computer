import { NextResponse, type NextRequest } from "next/server";
import { createSupabaseServerClient } from "@/lib/supabase/server";

const DEMO_SESSION_COOKIE = "amber_demo_session";
const REMEMBER_ME_COOKIE = "amber_remember_me";

/**
 * Server-side logout endpoint clearing Supabase SSR auth cookies,
 * the HttpOnly demo workspace cookie, and the Remember me preference cleanly.
 */
export async function POST(_request: NextRequest) {
  try {
    const supabase = await createSupabaseServerClient();
    if (supabase) {
      await supabase.auth.signOut();
    }
  } catch {
    // Continue clearing cookies even if upstream signOut fails
  }

  const isProd = process.env.NODE_ENV === "production";
  const res = NextResponse.json({ logged_out: true });
  res.cookies.set(DEMO_SESSION_COOKIE, "", {
    httpOnly: true,
    sameSite: "lax",
    secure: isProd,
    path: "/",
    maxAge: 0,
  });
  res.cookies.set(REMEMBER_ME_COOKIE, "", {
    sameSite: "lax",
    secure: isProd,
    path: "/",
    maxAge: 0,
  });
  return res;
}
