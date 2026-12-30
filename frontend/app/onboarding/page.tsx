"use client";

import { useEffect } from "react";
import { useRouter } from "next/navigation";
import { useApp } from "@/lib/app-context";

/**
 * Onboarding is not required in the simplified Google login flow.
 * Authenticated users are redirected directly to /chat; unauthenticated visitors return to /.
 */
export default function OnboardingRedirectPage() {
  const router = useRouter();
  const { authUser, authLoading } = useApp();

  useEffect(() => {
    if (authLoading) return;
    router.replace(authUser ? "/chat" : "/?login=1");
  }, [authLoading, authUser, router]);

  return (
    <div className="mx-auto flex min-h-[60vh] max-w-md items-center justify-center px-6 py-16">
      <div className="w-full rounded-card border border-sand bg-paper p-8 text-center shadow-card">
        <div className="mx-auto h-7 w-7 animate-spin rounded-full border-2 border-navy border-t-gold" />
        <p className="mt-4 text-sm font-medium text-navy">Opening Amber Computer…</p>
      </div>
    </div>
  );
}
