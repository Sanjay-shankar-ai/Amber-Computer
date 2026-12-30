"use client";

import React, { useEffect, useState } from "react";
import { AnimatePresence, motion } from "framer-motion";
import { CheckCircle2, Eye, EyeOff, KeyRound, Loader2, Mail, ShieldCheck, X } from "lucide-react";
import { useApp } from "@/lib/app-context";

function evaluatePasswordStrength(pw: string) {
  return {
    minLength: pw.length >= 8,
    hasUpper: /[A-Z]/.test(pw),
    hasLower: /[a-z]/.test(pw),
    hasNumber: /\d/.test(pw),
  };
}

export function SetPasswordModal() {
  const {
    authUser,
    setPasswordModalOpen,
    setPasswordMode,
    closeSetPasswordModal,
    updateSupabasePassword,
    loginWithGoogle,
  } = useApp();

  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [showNew, setShowNew] = useState(false);
  const [showConfirm, setShowConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [reauthRequired, setReauthRequired] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const checks = evaluatePasswordStrength(newPassword);
  const meetsStrength =
    checks.minLength && checks.hasUpper && checks.hasLower && checks.hasNumber;

  useEffect(() => {
    if (!setPasswordModalOpen) return;
    setNewPassword("");
    setConfirmPassword("");
    setShowNew(false);
    setShowConfirm(false);
    setError(null);
    setReauthRequired(false);
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !busy) closeSetPasswordModal();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [setPasswordModalOpen, busy, closeSetPasswordModal]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (busy) return;
    setError(null);
    setReauthRequired(false);

    if (!meetsStrength) {
      setError(
        "Password must be at least 8 characters and include uppercase, lowercase, and a number."
      );
      return;
    }
    if (newPassword !== confirmPassword) {
      setError("Passwords do not match.");
      return;
    }

    setBusy(true);
    try {
      await updateSupabasePassword(newPassword);
      setNewPassword("");
      setConfirmPassword("");
    } catch (err: any) {
      const msg = String(err?.message || "Could not save password. Please try again.");
      if (msg.startsWith("REAUTH_REQUIRED:")) {
        setReauthRequired(true);
        setError(msg.replace(/^REAUTH_REQUIRED:\s*/, ""));
      } else {
        setError(msg);
      }
    } finally {
      setBusy(false);
    }
  };

  const handleReauthGoogle = async () => {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await loginWithGoogle("/chat?reset_password=1");
    } catch (err: any) {
      setError(err?.message || "Could not start Google re-authentication.");
      setBusy(false);
    }
  };

  const headingTitle =
    setPasswordMode === "recovery"
      ? "Reset Amber Password"
      : setPasswordMode === "update"
      ? "Update Amber Password"
      : "Set Amber Password";

  return (
    <AnimatePresence>
      {setPasswordModalOpen && (
        <>
          <motion.div
            key="set-pw-backdrop"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            onClick={() => {
              if (!busy) closeSetPasswordModal();
            }}
            className="fixed inset-0 z-50 bg-navy-deep/50 backdrop-blur-[3px]"
            aria-hidden="true"
          />

          <div
            className="fixed inset-0 z-50 flex items-center justify-center p-4 pointer-events-none"
            role="dialog"
            aria-modal="true"
            aria-label={headingTitle}
            data-testid="set-password-modal"
          >
            <motion.div
              key="set-pw-card"
              initial={{ opacity: 0, scale: 0.96, y: 10 }}
              animate={{ opacity: 1, scale: 1, y: 0 }}
              exit={{ opacity: 0, scale: 0.96, y: 8 }}
              transition={{ duration: 0.18, ease: [0.2, 0, 0, 1] }}
              onClick={(e) => e.stopPropagation()}
              className="pointer-events-auto w-full max-w-md overflow-hidden rounded-card border border-sand bg-paper shadow-elevated"
            >
              {/* Navy & Gold Header */}
              <div className="bg-navy px-5 py-4 text-white flex items-center justify-between gap-3">
                <div className="flex items-center gap-2.5 min-w-0">
                  <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-control border border-gold/40 bg-navy-deep text-gold">
                    <KeyRound className="h-4 w-4" />
                  </span>
                  <div className="min-w-0">
                    <p className="font-mono text-[10px] uppercase tracking-widest text-gold">
                      Amber Computer · Account Credentials
                    </p>
                    <h2 className="truncate font-heading text-base font-bold text-white">
                      {headingTitle}
                    </h2>
                  </div>
                </div>
                <button
                  type="button"
                  disabled={busy}
                  onClick={closeSetPasswordModal}
                  aria-label="Close set password modal"
                  className="flex h-8 w-8 shrink-0 items-center justify-center rounded-control text-beige/80 hover:bg-white/10 hover:text-white disabled:opacity-40 cursor-pointer"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
              <div className="h-[2px] w-full bg-gold" />

              <form
                method="post"
                autoComplete="on"
                onSubmit={(e) => void handleSubmit(e)}
                className="p-5 space-y-3.5"
              >
                <p className="text-xs text-ink-muted leading-relaxed">
                  Establish an Amber-specific password so you can sign in with either{" "}
                  <strong className="text-navy">Google</strong> or your{" "}
                  <strong className="text-navy">email and Amber password</strong> using the same
                  account. Do not enter your Google account password.
                </p>

                {/* Verified Email Address (Read-Only) */}
                <div>
                  <label
                    htmlFor="set-pw-email"
                    className="mb-1 flex items-center justify-between text-xs font-medium text-navy"
                  >
                    <span>Verified Email Address</span>
                    <span className="inline-flex items-center gap-1 font-mono text-[10px] text-status-success">
                      <ShieldCheck className="h-3 w-3" />
                      Verified
                    </span>
                  </label>
                  <div className="relative">
                    <Mail className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-gold-ink" />
                    <input
                      id="set-pw-email"
                      name="username"
                      type="email"
                      autoComplete="username"
                      readOnly
                      value={authUser?.email || ""}
                      className="w-full rounded-control border border-sand bg-beige/65 pl-8 pr-3 py-2 font-mono text-xs text-navy focus:outline-none"
                    />
                  </div>
                </div>

                {error && (
                  <div
                    role="alert"
                    className="rounded-control border border-status-risk/35 bg-status-risk-bg px-3 py-2 text-xs text-status-risk space-y-2"
                  >
                    <p>{error}</p>
                    {reauthRequired && (
                      <button
                        type="button"
                        onClick={() => void handleReauthGoogle()}
                        className="rounded border border-navy/30 bg-white px-2.5 py-1 text-[11px] font-semibold text-navy hover:bg-beige cursor-pointer"
                      >
                        Re-authenticate with Google
                      </button>
                    )}
                  </div>
                )}

                {/* New Password */}
                <div>
                  <label
                    htmlFor="set-pw-new"
                    className="mb-1 block text-xs font-medium text-navy"
                  >
                    New Password
                  </label>
                  <div className="relative">
                    <input
                      id="set-pw-new"
                      name="new-password"
                      type={showNew ? "text" : "password"}
                      autoComplete="new-password"
                      required
                      disabled={busy}
                      value={newPassword}
                      onChange={(e) => setNewPassword(e.target.value)}
                      placeholder="Create a strong Amber password"
                      className="w-full rounded-control border border-sand bg-white px-3 py-2 pr-10 text-sm text-ink placeholder:text-ink-muted focus:border-navy focus:outline-none disabled:opacity-60"
                    />
                    <button
                      type="button"
                      onClick={() => setShowNew((v) => !v)}
                      aria-label={showNew ? "Hide new password" : "Show new password"}
                      className="absolute right-2.5 top-1/2 -translate-y-1/2 text-ink-muted hover:text-navy cursor-pointer"
                    >
                      {showNew ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
                    </button>
                  </div>
                  <div className="mt-1.5 grid grid-cols-2 gap-1 text-[11px]">
                    {[
                      { ok: checks.minLength, label: "8+ characters" },
                      { ok: checks.hasUpper, label: "Uppercase letter" },
                      { ok: checks.hasLower, label: "Lowercase letter" },
                      { ok: checks.hasNumber, label: "At least 1 number" },
                    ].map((rule) => (
                      <span
                        key={rule.label}
                        className={
                          rule.ok
                            ? "inline-flex items-center gap-1 text-status-success"
                            : "inline-flex items-center gap-1 text-ink-muted"
                        }
                      >
                        <CheckCircle2 className="h-3 w-3 shrink-0" />
                        <span>{rule.label}</span>
                      </span>
                    ))}
                  </div>
                </div>

                {/* Confirm Password */}
                <div>
                  <label
                    htmlFor="set-pw-confirm"
                    className="mb-1 block text-xs font-medium text-navy"
                  >
                    Confirm Password
                  </label>
                  <div className="relative">
                    <input
                      id="set-pw-confirm"
                      name="confirm-password"
                      type={showConfirm ? "text" : "password"}
                      autoComplete="new-password"
                      required
                      disabled={busy}
                      value={confirmPassword}
                      onChange={(e) => setConfirmPassword(e.target.value)}
                      placeholder="Re-enter your new password"
                      className="w-full rounded-control border border-sand bg-white px-3 py-2 pr-10 text-sm text-ink placeholder:text-ink-muted focus:border-navy focus:outline-none disabled:opacity-60"
                    />
                    <button
                      type="button"
                      onClick={() => setShowConfirm((v) => !v)}
                      aria-label={showConfirm ? "Hide confirmation password" : "Show confirmation password"}
                      className="absolute right-2.5 top-1/2 -translate-y-1/2 text-ink-muted hover:text-navy cursor-pointer"
                    >
                      {showConfirm ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
                    </button>
                  </div>
                </div>

                {/* Actions */}
                <div className="flex items-center justify-end gap-2 pt-2">
                  <button
                    type="button"
                    disabled={busy}
                    onClick={closeSetPasswordModal}
                    className="btn-secondary px-4 py-2 text-xs disabled:opacity-50 cursor-pointer"
                  >
                    Cancel
                  </button>
                  <button
                    type="submit"
                    disabled={busy || !meetsStrength || !confirmPassword}
                    data-testid="save-password-btn"
                    className="btn-primary px-4 py-2 text-xs disabled:opacity-50 cursor-pointer"
                  >
                    {busy ? (
                      <>
                        <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        <span>Saving...</span>
                      </>
                    ) : (
                      <>
                        <KeyRound className="h-3.5 w-3.5" />
                        <span>Save Password</span>
                      </>
                    )}
                  </button>
                </div>
              </form>
            </motion.div>
          </div>
        </>
      )}
    </AnimatePresence>
  );
}
