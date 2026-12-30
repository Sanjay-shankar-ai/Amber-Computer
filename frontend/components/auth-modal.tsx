"use client";

import React, { useEffect, useState } from "react";
import { AnimatePresence, motion } from "framer-motion";
import { Eye, EyeOff, Loader2, LogIn, LogOut, Mail, ShieldCheck, UserPlus, X } from "lucide-react";
import { useApp } from "@/lib/app-context";
import { cn } from "@/lib/utils";

/** Official multi-color Google "G" identity mark */
function GoogleBrandMark({ className }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 24 24" aria-hidden="true">
      <path
        fill="#4285F4"
        d="M23.49 12.27c0-.79-.07-1.54-.2-2.27H12v4.51h6.47c-.29 1.48-1.14 2.73-2.4 3.58v3h3.86c2.26-2.09 3.56-5.17 3.56-8.82z"
      />
      <path
        fill="#34A853"
        d="M12 24c3.24 0 5.95-1.08 7.93-2.91l-3.86-3c-1.08.72-2.45 1.16-4.07 1.16-3.13 0-5.78-2.11-6.73-4.96H1.29v3.09C3.26 21.3 7.31 24 12 24z"
      />
      <path
        fill="#FBBC05"
        d="M5.27 14.29c-.25-.72-.38-1.49-.38-2.29s.14-1.57.38-2.29V6.62H1.29C.47 8.24 0 10.06 0 12s.47 3.76 1.29 5.38l3.98-3.09z"
      />
      <path
        fill="#EA4335"
        d="M12 4.75c1.77 0 3.35.61 4.6 1.8l3.42-3.42C17.95 1.19 15.24 0 12 0 7.31 0 3.26 2.7 1.29 6.62l3.98 3.09c.95-2.85 3.6-4.96 6.73-4.96z"
      />
    </svg>
  );
}

export function AuthModal() {
  const {
    authUser,
    authModalOpen,
    authModalTab,
    authErrorNotice,
    clearAuthErrorNotice,
    googleAuthEnabled,
    setAuthModalTab,
    closeAuthModal,
    loginWithGoogle,
    loginUser,
    registerUser,
    requestPasswordReset,
    logoutUser,
  } = useApp();

  const [fullName, setFullName] = useState("");
  const [email, setEmail] = useState("");
  const [roleTitle, setRoleTitle] = useState("");
  const [company, setCompany] = useState("");
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [rememberMe, setRememberMe] = useState(true);
  const [showPassword, setShowPassword] = useState(false);
  const [forgotMode, setForgotMode] = useState(false);
  const [forgotSent, setForgotSent] = useState(false);
  const [busy, setBusy] = useState(false);
  const [googleBusy, setGoogleBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const anyBusy = busy || googleBusy;
  const visibleError = error || authErrorNotice;

  useEffect(() => {
    if (!authModalOpen) return;
    setError(null);
    setGoogleBusy(false);
    setForgotMode(false);
    setForgotSent(false);
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !anyBusy) closeAuthModal();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [authModalOpen, authModalTab, anyBusy, closeAuthModal]);

  const handleForgotSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (anyBusy) return;
    setError(null);
    clearAuthErrorNotice();
    const cleanEmail = email.trim();
    if (!cleanEmail || !cleanEmail.includes("@")) {
      setError("Please enter a valid email address to receive a recovery link.");
      return;
    }
    setBusy(true);
    try {
      await requestPasswordReset(cleanEmail);
      setForgotSent(true);
    } catch (err: any) {
      setError(err?.message || "Could not start password recovery. Please try again.");
    } finally {
      setBusy(false);
    }
  };

  const handleGoogleLogin = async () => {
    if (anyBusy) return;
    setError(null);
    clearAuthErrorNotice();
    setGoogleBusy(true);
    try {
      await loginWithGoogle(undefined, rememberMe);
    } catch (err: any) {
      setError(err?.message || "Could not start Google sign-in. Please try again.");
      setGoogleBusy(false);
    }
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (anyBusy) return;
    setError(null);
    clearAuthErrorNotice();

    const cleanEmail = email.trim();
    if (!cleanEmail) {
      setError(
        authModalTab === "login"
          ? "Please enter your username or email address."
          : "Please enter a valid email address."
      );
      return;
    }
    if (authModalTab === "register" && !cleanEmail.includes("@")) {
      setError("Please enter a valid email address.");
      return;
    }

    if (authModalTab === "register") {
      if (fullName.trim().length < 2) {
        setError("Please enter your full name.");
        return;
      }
      if (password.length < 6) {
        setError("Password must be at least 6 characters.");
        return;
      }
      if (password !== confirmPassword) {
        setError("Passwords do not match.");
        return;
      }
      setBusy(true);
      try {
        await registerUser({
          full_name: fullName.trim(),
          email: cleanEmail,
          password,
          role_title: roleTitle.trim(),
          company: company.trim(),
          remember_me: rememberMe,
        });
        setPassword("");
        setConfirmPassword("");
      } catch (err: any) {
        setError(err?.message || "Registration failed.");
      } finally {
        setBusy(false);
      }
      return;
    }

    if (!password) {
      setError("Please enter your password.");
      return;
    }
    setBusy(true);
    try {
      await loginUser(cleanEmail, password, rememberMe);
      setPassword("");
    } catch (err: any) {
      setError(err?.message || "Sign in failed.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <AnimatePresence>
      {authModalOpen && (
        <>
          <motion.div
            key="auth-backdrop"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            onClick={() => {
              if (!anyBusy) closeAuthModal();
            }}
            className="fixed inset-0 z-50 bg-navy-deep/50 backdrop-blur-[3px]"
            aria-hidden="true"
          />

          <div
            className="fixed inset-0 z-50 flex items-center justify-center p-4 pointer-events-none"
            role="dialog"
            aria-modal="true"
            aria-label={authUser ? "Account details" : "User login and registration"}
            data-testid="auth-modal"
          >
            <motion.div
              key="auth-card"
              initial={{ opacity: 0, scale: 0.96, y: 10 }}
              animate={{ opacity: 1, scale: 1, y: 0 }}
              exit={{ opacity: 0, scale: 0.96, y: 8 }}
              transition={{ duration: 0.18, ease: [0.2, 0, 0, 1] }}
              onClick={(e) => e.stopPropagation()}
              className="pointer-events-auto w-full max-w-md max-h-[92vh] overflow-y-auto rounded-card border border-sand bg-paper shadow-elevated"
            >
              {/* Architectural Navy Header */}
              <div className="bg-navy px-5 py-4 text-white flex items-center justify-between gap-3">
                <div className="flex items-center gap-2.5 min-w-0">
                  <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-control border border-gold/40 bg-navy-deep text-gold">
                    <ShieldCheck className="h-4 w-4" />
                  </span>
                  <div className="min-w-0">
                    <p className="font-mono text-[10px] uppercase tracking-widest text-gold">
                      Amber Computer · Secure Access
                    </p>
                    <h2 className="truncate font-heading text-base font-bold text-white">
                      {authUser
                        ? "Signed In Account"
                        : authModalTab === "login"
                        ? "Sign In to Workspace"
                        : "Create Your Account"}
                    </h2>
                  </div>
                </div>
                <button
                  type="button"
                  disabled={anyBusy}
                  onClick={closeAuthModal}
                  aria-label="Close login modal"
                  className="flex h-8 w-8 shrink-0 items-center justify-center rounded-control text-beige/80 hover:bg-white/10 hover:text-white disabled:opacity-40 cursor-pointer"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
              <div className="h-[2px] w-full bg-gold" />

              {authUser ? (
                <div className="p-5 space-y-4">
                  <div className="rounded-control border border-sand bg-beige/55 p-3.5 flex items-start gap-3">
                    {authUser.avatar_url ? (
                      <img
                        src={authUser.avatar_url}
                        alt={authUser.full_name}
                        referrerPolicy="no-referrer"
                        className="h-10 w-10 shrink-0 rounded-full border border-gold/50 object-cover"
                      />
                    ) : (
                      <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-navy font-heading text-xs font-bold text-white">
                        {(authUser.full_name || "U").slice(0, 2).toUpperCase()}
                      </span>
                    )}
                    <div className="min-w-0 space-y-1">
                      <p className="truncate text-sm font-semibold text-navy">{authUser.full_name}</p>
                      <p className="flex items-center gap-1.5 truncate text-xs text-ink-muted font-mono">
                        <Mail className="h-3.5 w-3.5 shrink-0 text-gold-ink" />
                        <span className="truncate">{authUser.email}</span>
                      </p>
                      {(authUser.role_title || authUser.company) && (
                        <p className="text-xs text-ink pt-0.5">
                          {[authUser.role_title, authUser.company].filter(Boolean).join(" · ")}
                        </p>
                      )}
                    </div>
                  </div>
                  <div className="flex items-center justify-end gap-2">
                    <button
                      type="button"
                      onClick={closeAuthModal}
                      className="btn-secondary px-4 py-2 text-xs cursor-pointer"
                    >
                      Close
                    </button>
                    <button
                      type="button"
                      onClick={() => void logoutUser()}
                      className="btn-primary px-4 py-2 text-xs cursor-pointer"
                    >
                      <LogOut className="h-3.5 w-3.5" />
                      <span>Sign Out</span>
                    </button>
                  </div>
                </div>
              ) : (
                <div className="p-5 space-y-4">
                  {/* Primary Enterprise Google OAuth Button */}
                  <div className="space-y-1.5">
                    <button
                      type="button"
                      onClick={() => void handleGoogleLogin()}
                      disabled={anyBusy}
                      data-testid="google-signin-btn"
                      className={cn(
                        "flex w-full items-center justify-center gap-2.5 rounded-control border border-sand bg-white px-4 py-2.5 text-sm font-semibold text-navy shadow-soft transition-all duration-150",
                        "hover:border-navy/40 hover:bg-beige/55 active:scale-[0.99]",
                        "disabled:cursor-not-allowed disabled:opacity-60 cursor-pointer"
                      )}
                    >
                      {googleBusy ? (
                        <>
                          <Loader2 className="h-4 w-4 animate-spin text-navy" />
                          <span>Connecting to Google...</span>
                        </>
                      ) : (
                        <>
                          <GoogleBrandMark className="h-4 w-4 shrink-0" />
                          <span>Continue with Google</span>
                        </>
                      )}
                    </button>
                    {!googleAuthEnabled && (
                      <p className="text-center text-[11px] text-ink-muted">
                        Configure Supabase public environment keys to activate Google OAuth.
                      </p>
                    )}
                  </div>

                  {/* Clean Divider */}
                  <div className="relative flex items-center py-0.5">
                    <div className="flex-grow border-t border-sand" />
                    <span className="mx-3 shrink-0 font-mono text-[10px] uppercase tracking-wider text-ink-muted">
                      or workspace credentials
                    </span>
                    <div className="flex-grow border-t border-sand" />
                  </div>

                  {/* Login / Register Switcher */}
                  <div
                    role="tablist"
                    aria-label="Authentication mode"
                    className="grid grid-cols-2 rounded-control border border-sand bg-beige p-1 text-xs"
                  >
                    <button
                      type="button"
                      role="tab"
                      disabled={anyBusy}
                      aria-selected={authModalTab === "login"}
                      onClick={() => {
                        setAuthModalTab("login");
                        setError(null);
                        clearAuthErrorNotice();
                      }}
                      className={cn(
                        "inline-flex items-center justify-center gap-1.5 rounded px-3 py-1.5 font-semibold transition-colors cursor-pointer",
                        authModalTab === "login"
                          ? "bg-navy text-white shadow-soft"
                          : "text-ink-muted hover:text-navy"
                      )}
                    >
                      <LogIn className="h-3.5 w-3.5" />
                      <span>Login</span>
                    </button>
                    <button
                      type="button"
                      role="tab"
                      disabled={anyBusy}
                      aria-selected={authModalTab === "register"}
                      onClick={() => {
                        setAuthModalTab("register");
                        setError(null);
                        clearAuthErrorNotice();
                      }}
                      className={cn(
                        "inline-flex items-center justify-center gap-1.5 rounded px-3 py-1.5 font-semibold transition-colors cursor-pointer",
                        authModalTab === "register"
                          ? "bg-navy text-white shadow-soft"
                          : "text-ink-muted hover:text-navy"
                      )}
                    >
                      <UserPlus className="h-3.5 w-3.5" />
                      <span>Register</span>
                    </button>
                  </div>

                  {visibleError && (
                    <div
                      role="alert"
                      className="rounded-control border border-status-risk/35 bg-status-risk-bg px-3 py-2 text-xs text-status-risk"
                    >
                      {visibleError}
                    </div>
                  )}

                  {forgotMode ? (
                    <form
                      method="post"
                      autoComplete="on"
                      onSubmit={(e) => void handleForgotSubmit(e)}
                      className="space-y-3"
                    >
                      <div className="space-y-1">
                        <h3 className="font-heading text-sm font-bold text-navy">
                          Reset or Set Your Amber Password
                        </h3>
                        <p className="text-xs text-ink-muted leading-relaxed">
                          Enter your email address and we&apos;ll send a secure link to establish or
                          reset your Amber workspace password.
                        </p>
                      </div>

                      {forgotSent ? (
                        <div
                          role="status"
                          className="rounded-control border border-status-success/35 bg-status-success-bg px-3 py-2.5 text-xs text-status-success leading-relaxed"
                        >
                          If an account exists for that email address, a secure password recovery
                          link has been sent. Open the link in your email to set or reset your Amber
                          password.
                        </div>
                      ) : (
                        <>
                          <div>
                            <label
                              className="mb-1 block text-xs font-medium text-navy"
                              htmlFor="auth-forgot-email"
                            >
                              Account Email
                            </label>
                            <input
                              id="auth-forgot-email"
                              name="email"
                              type="email"
                              autoComplete="username"
                              required
                              disabled={anyBusy}
                              value={email}
                              onChange={(e) => setEmail(e.target.value)}
                              placeholder="you@company.com"
                              className="w-full rounded-control border border-sand bg-white px-3 py-2 text-sm text-ink placeholder:text-ink-muted focus:border-navy focus:outline-none disabled:opacity-60"
                            />
                          </div>

                          <button
                            type="submit"
                            disabled={anyBusy}
                            data-testid="forgot-password-submit-btn"
                            className="btn-primary w-full py-2.5 text-sm disabled:opacity-60 cursor-pointer"
                          >
                            {busy ? (
                              <>
                                <Loader2 className="h-4 w-4 animate-spin" />
                                <span>Sending Reset Link...</span>
                              </>
                            ) : (
                              <span>Send Recovery Link</span>
                            )}
                          </button>
                        </>
                      )}

                      <button
                        type="button"
                        disabled={anyBusy}
                        onClick={() => {
                          setForgotMode(false);
                          setForgotSent(false);
                          setError(null);
                        }}
                        className="w-full text-center text-xs font-semibold text-navy underline-offset-2 hover:underline cursor-pointer"
                      >
                        Back to Sign In
                      </button>
                    </form>
                  ) : (
                  <form
                    method="post"
                    autoComplete="on"
                    onSubmit={(e) => void handleSubmit(e)}
                    className="space-y-3"
                  >
                    {authModalTab === "register" && (
                      <div>
                        <label className="mb-1 block text-xs font-medium text-navy" htmlFor="auth-full-name">
                          Full Name
                        </label>
                        <input
                          id="auth-full-name"
                          name="name"
                          type="text"
                          autoComplete="name"
                          required
                          disabled={anyBusy}
                          value={fullName}
                          onChange={(e) => setFullName(e.target.value)}
                          placeholder="e.g. Hariharan S."
                          className="w-full rounded-control border border-sand bg-white px-3 py-2 text-sm text-ink placeholder:text-ink-muted focus:border-navy focus:outline-none disabled:opacity-60"
                        />
                      </div>
                    )}

                    <div>
                      <label className="mb-1 block text-xs font-medium text-navy" htmlFor="auth-email">
                        {authModalTab === "login" ? "Username or Work Email" : "Work Email"}
                      </label>
                      <input
                        id="auth-email"
                        name={authModalTab === "login" ? "username" : "email"}
                        type={authModalTab === "login" ? "text" : "email"}
                        autoComplete={authModalTab === "login" ? "username" : "email"}
                        required
                        disabled={anyBusy}
                        value={email}
                        onChange={(e) => setEmail(e.target.value)}
                        placeholder={
                          authModalTab === "login"
                            ? "ProjectManager or coordinator@carebridge.com"
                            : "you@company.com"
                        }
                        className="w-full rounded-control border border-sand bg-white px-3 py-2 text-sm text-ink placeholder:text-ink-muted focus:border-navy focus:outline-none disabled:opacity-60"
                      />
                    </div>

                    {authModalTab === "register" && (
                      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                        <div>
                          <label className="mb-1 block text-xs font-medium text-navy" htmlFor="auth-role">
                            Role (Optional)
                          </label>
                          <input
                            id="auth-role"
                            name="organization-title"
                            type="text"
                            autoComplete="organization-title"
                            disabled={anyBusy}
                            value={roleTitle}
                            onChange={(e) => setRoleTitle(e.target.value)}
                            placeholder="Project Manager"
                            className="w-full rounded-control border border-sand bg-white px-3 py-2 text-sm text-ink placeholder:text-ink-muted focus:border-navy focus:outline-none disabled:opacity-60"
                          />
                        </div>
                        <div>
                          <label className="mb-1 block text-xs font-medium text-navy" htmlFor="auth-company">
                            Company (Optional)
                          </label>
                          <input
                            id="auth-company"
                            name="organization"
                            type="text"
                            autoComplete="organization"
                            disabled={anyBusy}
                            value={company}
                            onChange={(e) => setCompany(e.target.value)}
                            placeholder="Alpha Builders"
                            className="w-full rounded-control border border-sand bg-white px-3 py-2 text-sm text-ink placeholder:text-ink-muted focus:border-navy focus:outline-none disabled:opacity-60"
                          />
                        </div>
                      </div>
                    )}

                    <div>
                      <div className="mb-1 flex items-center justify-between gap-2">
                        <label className="block text-xs font-medium text-navy" htmlFor="auth-password">
                          Password
                        </label>
                        {authModalTab === "login" && googleAuthEnabled && (
                          <button
                            type="button"
                            disabled={anyBusy}
                            data-testid="forgot-password-btn"
                            onClick={() => {
                              setForgotMode(true);
                              setForgotSent(false);
                              setError(null);
                              clearAuthErrorNotice();
                            }}
                            className="text-[11px] font-semibold text-navy hover:text-gold-ink underline-offset-2 hover:underline cursor-pointer"
                          >
                            Forgot password?
                          </button>
                        )}
                      </div>
                      <div className="relative">
                        <input
                          id="auth-password"
                          name="password"
                          type={showPassword ? "text" : "password"}
                          autoComplete={
                            authModalTab === "register" ? "new-password" : "current-password"
                          }
                          required
                          disabled={anyBusy}
                          value={password}
                          onChange={(e) => setPassword(e.target.value)}
                          placeholder={
                            authModalTab === "register"
                              ? "At least 6 characters"
                              : "Enter your password"
                          }
                          className="w-full rounded-control border border-sand bg-white px-3 py-2 pr-10 text-sm text-ink placeholder:text-ink-muted focus:border-navy focus:outline-none disabled:opacity-60"
                        />
                        <button
                          type="button"
                          onClick={() => setShowPassword((v) => !v)}
                          aria-label={showPassword ? "Hide password" : "Show password"}
                          className="absolute right-2.5 top-1/2 -translate-y-1/2 text-ink-muted hover:text-navy cursor-pointer"
                        >
                          {showPassword ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
                        </button>
                      </div>
                    </div>

                    {authModalTab === "register" && (
                      <div>
                        <label
                          className="mb-1 block text-xs font-medium text-navy"
                          htmlFor="auth-confirm-password"
                        >
                          Confirm Password
                        </label>
                        <input
                          id="auth-confirm-password"
                          name="confirm-password"
                          type={showPassword ? "text" : "password"}
                          autoComplete="new-password"
                          required
                          disabled={anyBusy}
                          value={confirmPassword}
                          onChange={(e) => setConfirmPassword(e.target.value)}
                          placeholder="Re-enter password"
                          className="w-full rounded-control border border-sand bg-white px-3 py-2 text-sm text-ink placeholder:text-ink-muted focus:border-navy focus:outline-none disabled:opacity-60"
                        />
                      </div>
                    )}

                    <label
                      htmlFor="auth-remember-me"
                      className="flex items-center gap-2 pt-0.5 text-xs text-ink select-none cursor-pointer"
                    >
                      <input
                        id="auth-remember-me"
                        name="remember_me"
                        type="checkbox"
                        checked={rememberMe}
                        disabled={anyBusy}
                        onChange={(e) => setRememberMe(e.target.checked)}
                        className="h-3.5 w-3.5 rounded border-sand text-navy accent-navy cursor-pointer"
                      />
                      <span>Remember me on this device</span>
                    </label>

                    <button
                      type="submit"
                      disabled={anyBusy}
                      data-testid="auth-submit-btn"
                      className="btn-primary w-full py-2.5 text-sm disabled:opacity-60 cursor-pointer"
                    >
                      {authModalTab === "login" ? (
                        <>
                          {busy ? (
                            <Loader2 className="h-4 w-4 animate-spin" />
                          ) : (
                            <LogIn className="h-4 w-4" />
                          )}
                          <span>{busy ? "Signing In..." : "Sign In"}</span>
                        </>
                      ) : (
                        <>
                          {busy ? (
                            <Loader2 className="h-4 w-4 animate-spin" />
                          ) : (
                            <UserPlus className="h-4 w-4" />
                          )}
                          <span>{busy ? "Creating Account..." : "Create Account"}</span>
                        </>
                      )}
                    </button>
                  </form>
                  )}

                  {/* Preserved Hackathon Evaluator Demo Account */}
                  {authModalTab === "login" && (
                    <div className="rounded-control border border-sand bg-beige/65 px-3 py-2.5 flex items-center justify-between gap-2 text-xs">
                      <div className="min-w-0">
                        <p className="font-semibold text-navy">Evaluator Demo Account</p>
                        <p className="font-mono text-[11px] text-ink-muted truncate">
                          User: <span className="text-ink font-medium">ProjectManager</span> · Pass:{" "}
                          <span className="text-ink font-medium">CoordinatorPass123!</span>
                        </p>
                      </div>
                      <button
                        type="button"
                        disabled={anyBusy}
                        onClick={() => {
                          setEmail("ProjectManager");
                          setPassword("CoordinatorPass123!");
                          setError(null);
                          clearAuthErrorNotice();
                        }}
                        className="shrink-0 rounded border border-navy/25 bg-white px-2.5 py-1 text-[11px] font-semibold text-navy hover:bg-beige disabled:opacity-50 cursor-pointer"
                      >
                        Auto-fill
                      </button>
                    </div>
                  )}

                  <p className="text-center text-xs text-ink-muted">
                    {authModalTab === "login" ? (
                      <>
                        New user?{" "}
                        <button
                          type="button"
                          disabled={anyBusy}
                          onClick={() => {
                            setAuthModalTab("register");
                            setError(null);
                            clearAuthErrorNotice();
                          }}
                          className="font-semibold text-navy underline-offset-2 hover:underline cursor-pointer"
                        >
                          Create an account
                        </button>
                      </>
                    ) : (
                      <>
                        Already have an account?{" "}
                        <button
                          type="button"
                          disabled={anyBusy}
                          onClick={() => {
                            setAuthModalTab("login");
                            setError(null);
                            clearAuthErrorNotice();
                          }}
                          className="font-semibold text-navy underline-offset-2 hover:underline cursor-pointer"
                        >
                          Sign in
                        </button>
                      </>
                    )}
                  </p>
                </div>
              )}
            </motion.div>
          </div>
        </>
      )}
    </AnimatePresence>
  );
}
