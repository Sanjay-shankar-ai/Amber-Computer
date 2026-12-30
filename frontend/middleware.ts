import type { NextRequest } from "next/server";
import { updateSessionAndGuardRoutes } from "@/lib/supabase/middleware";

export async function middleware(request: NextRequest) {
  return updateSessionAndGuardRoutes(request);
}

export const config = {
  runtime: "nodejs",
  matcher: [
    /*
     * Match all request paths except static files, media, and Next.js build assets.
     */
    "/((?!_next/static|_next/image|favicon.ico|.*\\.(?:svg|png|jpg|jpeg|gif|webp|mp4|webm|ico|ttf|woff|woff2|css|js)$).*)",
  ],
};
