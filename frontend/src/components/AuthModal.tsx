"use client";

import { FormEvent, useEffect, useState } from "react";
import { useSearchParams } from "next/navigation";
import {
  signup,
  login,
  fetchMe,
  verifyEmail,
  resendVerification,
  User,
  AuthResult,
} from "@/lib/api";

interface AuthModalProps {
  open: boolean;
  initialMode?: "login" | "signup" | "verify";
  initialToken?: string | null;
  onSuccess: (user: User, token: string) => void;
  onClose: () => void;
}

type Mode = "login" | "signup" | "verify";

export default function AuthModal({
  open,
  initialMode = "login",
  initialToken,
  onSuccess,
  onClose,
}: AuthModalProps) {
  const searchParams = useSearchParams();
  const [mode, setMode] = useState<Mode>(initialMode);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [verifyEmailValue, setVerifyEmail] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [verified, setVerified] = useState(false);

  useEffect(() => {
    if (!open) return;
    if (initialMode === "verify") {
      setMode("verify");
    } else {
      setIsLoginMode(initialMode === "login" ? "login" : "signup", false);
    }
    setError(null);
    // A verification token passed from the page (a ?token=... link was opened
    // directly) — verify it now.
    if (initialToken) {
      void handleVerifyToken(initialToken);
    } else {
      // Fallback: a ?token=... still present in the URL (e.g. AuthModal used
      // standalone without the page clearing it first).
      const token = searchParams?.get("token");
      if (token) {
        void handleVerifyToken(token);
      }
    }
  }, [initialMode, initialToken, open, searchParams]);

  function setIsLoginMode(next: Mode, fromUrl: boolean) {
    if (fromUrl || mode !== next) setMode(next);
  }

  if (!open) return null;

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    setIsLoading(true);

    const apiUrl = process.env.NEXT_PUBLIC_API_URL ?? "";
    const res: AuthResult = mode === "login"
      ? await login(apiUrl, email, password)
      : await signup(apiUrl, email, password);

    setIsLoading(false);

    if (res.ok && res.access_token) {
      // Persist the token so handleCheckVerified can re-fetch /auth/me after verification.
      sessionStorage.setItem("gcp_rag_token", res.access_token);
      // After signup/login, confirm verification status before granting access.
      const userData = await fetchMe(apiUrl, res.access_token);
      if (userData) {
        if (userData.email_verified) {
          onSuccess(userData, res.access_token);
          onClose();
          return;
        }
        // Account exists but is not yet verified: guide the user to verify.
        setVerifyEmail(userData.email);
        setMode("verify");
        setError(
          "Please verify your email address before signing in. Check your inbox."
        );
        return;
      }
    }

    // Surface verification-gating errors clearly.
    if (res.status === 403 && res.detail === "EMAIL_NOT_VERIFIED") {
      setVerifyEmail(email);
      setMode("verify");
      setError("Please verify your email address before signing in.");
    } else {
      setError(res.detail ?? "Authentication failed. Please check your credentials.");
    }
  };

  const handleResend = async () => {
    setError(null);
    setIsLoading(true);
    const apiUrl = process.env.NEXT_PUBLIC_API_URL ?? "";
    const res = await resendVerification(apiUrl, verifyEmailValue || email);
    setIsLoading(false);
    if (res.ok) {
      setError(null);
      setMode("verify");
      return;
    }
    setError(res.detail ?? "Could not resend verification email.");
  };

  const handleCheckVerified = async () => {
    setError(null);
    setIsLoading(true);
    const apiUrl = process.env.NEXT_PUBLIC_API_URL ?? "";
    // Re-use the token from the last login/signup if we have one stored; otherwise
    // ask the user to log in again once they've clicked the link in their inbox.
    const token = sessionStorage.getItem("gcp_rag_token");
    if (token) {
      const userData = await fetchMe(apiUrl, token);
      if (userData?.email_verified) {
        // Re-login to obtain a fresh JWT with email_verified=true so that
        // subsequent /chat calls are not rejected with 403 EMAIL_NOT_VERIFIED.
        const loginRes = await login(apiUrl, userData.email, password);
        const freshToken = loginRes.ok && loginRes.access_token ? loginRes.access_token : token;
        if (loginRes.ok && loginRes.access_token) {
          sessionStorage.setItem("gcp_rag_token", freshToken);
        }
        setVerified(true);
        onSuccess(userData, freshToken);
        onClose();
        return;
      }
    }
    setIsLoading(false);
    setError(
      "Not verified yet. Please open the verification link from your inbox, then click Continue."
    );
  };

  const handleVerifyToken = async (token: string) => {
    setIsLoading(true);
    const apiUrl = process.env.NEXT_PUBLIC_API_URL ?? "";
    const res = await verifyEmail(apiUrl, token);
    setIsLoading(false);
    if (res.ok) {
      setVerified(true);
      setVerifyEmail(res.email ?? email);
      setError("Email verified successfully. You can now log in.");
      setMode("login");
      setEmail(res.email ?? "");
    } else {
      setError(res.detail ?? "Invalid or expired verification token.");
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-3 backdrop-blur-sm"
      role="dialog"
      aria-modal={true}
      onClick={onClose}
    >
      <div
        className="w-[92vw] max-w-md rounded-xl border border-subtle bg-[#111827]/95 p-6 shadow-2xl backdrop-blur-md"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between border-b border-subtle pb-4">
          <div className="flex gap-4">
            <button
              type="button"
              onClick={() => {
                setMode("login");
                setError(null);
              }}
              className={`text-sm font-semibold transition-colors ${
                mode === "login" ? "text-accent underline underline-offset-4" : "text-ink-secondary hover:text-ink-primary"
              }`}
            >
              Log In
            </button>
            <button
              type="button"
              onClick={() => {
                setMode("signup");
                setError(null);
              }}
              className={`text-sm font-semibold transition-colors ${
                mode === "signup" ? "text-accent underline underline-offset-4" : "text-ink-secondary hover:text-ink-primary"
              }`}
            >
              Sign Up
            </button>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="text-ink-passive hover:text-ink-primary text-lg font-bold"
          >
            &times;
          </button>
        </div>

        {mode === "verify" && (
          <div className="mt-5 space-y-4">
            <p className="text-sm text-ink-primary">
              A verification link was sent to{" "}
              <span className="font-medium">{verifyEmailValue || email}</span>.
              Please open your inbox and click the link, then return here.
            </p>
            <button
              type="button"
              disabled={isLoading}
              onClick={handleResend}
              className="w-full rounded-lg border border-subtle bg-elevated px-3 py-2 text-sm font-medium text-ink-secondary transition-colors hover:border-accent/50 hover:text-ink-primary disabled:opacity-50"
            >
              {isLoading ? "Sending…" : "Resend verification email"}
            </button>
            <button
              type="button"
              disabled={isLoading}
              onClick={handleCheckVerified}
              className="w-full rounded-lg bg-accent px-3 py-2 text-sm font-medium text-canvas transition-colors hover:bg-accent-hover disabled:opacity-50"
            >
              {isLoading ? "Checking…" : "I verified my email — continue"}
            </button>
            {error && (
              <div className="rounded-lg border border-danger/40 bg-danger/10 p-3 text-xs text-danger">
                {error}
              </div>
            )}
          </div>
        )}

        {mode !== "verify" && (
          <form onSubmit={handleSubmit} className="mt-5 space-y-4">
            <div>
              <label className="block text-xs font-medium uppercase tracking-wide text-ink-passive mb-1.5">
                Email Address
              </label>
              <input
                type="email"
                required
                autoComplete="username"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="you@example.com"
                className="w-full rounded-lg border border-subtle bg-canvas px-3 py-2.5 text-sm text-ink-primary placeholder:text-ink-passive focus:border-accent focus:outline-none"
              />
            </div>

            <div>
              <label className="block text-xs font-medium uppercase tracking-wide text-ink-passive mb-1.5">
                Password
              </label>
              <input
                type="password"
                required
                autoComplete={mode === "login" ? "current-password" : "new-password"}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="••••••••"
                className="w-full rounded-lg border border-subtle bg-canvas px-3 py-2.5 text-sm text-ink-primary placeholder:text-ink-passive focus:border-accent focus:outline-none"
              />
            </div>

            {error && (
              <div className="rounded-lg border border-danger/40 bg-danger/10 p-3 text-xs text-danger">
                {error}
              </div>
            )}

            <button
              type="submit"
              disabled={isLoading}
              className="w-full rounded-lg bg-accent py-2.5 text-sm font-medium text-canvas transition-colors hover:bg-accent-hover disabled:opacity-50"
            >
              {isLoading ? "Please wait…" : mode === "login" ? "Log In" : "Create Account"}
            </button>
          </form>
        )}
      </div>
    </div>
  );
}
