"use client";

import { FormEvent, useCallback, useEffect, useRef, useState } from "react";
import Script from "next/script";
import { useSearchParams } from "next/navigation";
import {
  signup,
  login,
  googleLogin,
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

  // Google Sign-In (OIDC). Hidden entirely when the client id is not configured.
  const googleClientId = (process.env.NEXT_PUBLIC_GOOGLE_CLIENT_ID ?? "").trim();
  const [scriptReady, setScriptReady] = useState(false);
  const [googleLoading, setGoogleLoading] = useState(false);
  const googleButtonContainerRef = useRef<HTMLDivElement | null>(null);

  // Stable callback to (re)set the auth mode.
  const setIsLoginMode = useCallback((next: Mode, fromUrl: boolean) => {
    setMode((prev) => (fromUrl || prev !== next ? next : prev));
  }, []);

  // Verifies an email token (from a ?token=... link).
  const handleVerifyToken = useCallback(async (token: string) => {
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
  }, [email]);

  useEffect(() => {
    if (!open) return;
    if (initialMode === "verify") {
      setMode("verify");
    } else {
      setIsLoginMode(initialMode === "login" ? "login" : "signup", false);
    }
    setError(null);
    if (initialToken) {
      void handleVerifyToken(initialToken);
    } else {
      const token = searchParams?.get("token");
      if (token) {
        void handleVerifyToken(token);
      }
    }
  }, [initialMode, initialToken, open, searchParams, handleVerifyToken, setIsLoginMode]);

  // If the GIS script was already loaded earlier in this page session, mark ready.
  useEffect(() => {
    if (typeof window !== "undefined" && window.google?.accounts?.id) {
      setScriptReady(true);
    }
  }, []);

  // Handles a Google ID token (credential) returned by Google Sign-In.
  const handleGoogleCredential = useCallback(
    async (response: GoogleCredentialResponse) => {
      const credential = response?.credential;
      if (!credential) return;
      setGoogleLoading(true);
      setError(null);
      const apiUrl = process.env.NEXT_PUBLIC_API_URL ?? "";
      const res = await googleLogin(apiUrl, credential);
      setGoogleLoading(false);
      if (res.ok && res.access_token) {
        sessionStorage.setItem("gcp_rag_token", res.access_token);
        const userData = await fetchMe(apiUrl, res.access_token);
        if (userData && userData.email_verified) {
          onSuccess(userData, res.access_token);
          onClose();
          return;
        }
        setError("Google account could not be verified. Please try again.");
        return;
      }
      setError(res.detail ?? "Google sign-in failed. Please try again.");
    },
    [onSuccess, onClose]
  );

  // Keep the latest callback without re-initializing GIS on every parent render.
  const handleGoogleCredentialRef = useRef(handleGoogleCredential);
  useEffect(() => {
    handleGoogleCredentialRef.current = handleGoogleCredential;
  }, [handleGoogleCredential]);

  // Initialize GIS and render the official Google button whenever the modal is
  // open in login/signup mode and both the script and client id are available.
  useEffect(() => {
    if (!open || !googleClientId || mode === "verify") return;
    if (typeof window === "undefined") return;
    const gisAvailable =
      scriptReady || Boolean(window.google?.accounts?.id);
    const googleId = window.google?.accounts?.id;
    const container = googleButtonContainerRef.current;
    if (!gisAvailable || !googleId || !container) return;
    try {
      googleId.initialize({
        client_id: googleClientId,
        callback: (response: GoogleCredentialResponse) => {
          void handleGoogleCredentialRef.current(response);
        },
      });
      container.innerHTML = "";
      googleId.renderButton(container, {
        theme: "filled_black",
        size: "large",
        width: 340,
        text: mode === "signup" ? "signup_with" : "continue_with",
      });
    } catch {
      // GIS unavailable; keep the email/password flow usable.
    }
  }, [open, mode, scriptReady, googleClientId]);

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
      sessionStorage.setItem("gcp_rag_token", res.access_token);
      const userData = await fetchMe(apiUrl, res.access_token);
      if (userData) {
        if (userData.email_verified) {
          onSuccess(userData, res.access_token);
          onClose();
          return;
        }
        setVerifyEmail(userData.email);
        setMode("verify");
        setError(
          "Please verify your email address before signing in. Check your inbox."
        );
        return;
      }
    }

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
    const token = sessionStorage.getItem("gcp_rag_token");
    if (token) {
      const userData = await fetchMe(apiUrl, token);
      if (userData?.email_verified) {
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

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-3 backdrop-blur-sm"
      role="dialog"
      aria-modal={true}
      onClick={onClose}
    >
      {googleClientId && (
        <Script
          id="google-gsi-client"
          src="https://accounts.google.com/gsi/client"
          strategy="afterInteractive"
          onLoad={() => setScriptReady(true)}
          onReady={() => setScriptReady(true)}
        />
      )}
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
          <>
            {googleClientId && (
              <div className="mt-5">
                {scriptReady ? (
                  <div
                    ref={googleButtonContainerRef}
                    className={`flex min-h-[44px] justify-center ${
                      googleLoading ? "pointer-events-none opacity-60" : ""
                    }`}
                  />
                ) : (
                  <div
                    className="mx-auto h-[44px] w-[340px] max-w-full animate-pulse rounded-lg border border-subtle bg-elevated"
                    aria-hidden="true"
                  />
                )}
                {googleLoading && (
                  <p className="mt-2 text-center text-xs text-ink-secondary">
                    Signing in with Google...
                  </p>
                )}
                <div className="my-4 flex items-center gap-3">
                  <span className="h-px flex-1 bg-subtle" />
                  <span className="text-xs uppercase tracking-wide text-ink-passive">
                    or continue with email
                  </span>
                  <span className="h-px flex-1 bg-subtle" />
                </div>
              </div>
            )}
            <form onSubmit={handleSubmit} className={googleClientId ? "space-y-4" : "mt-5 space-y-4"}>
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
          </>
        )}
      </div>
    </div>
  );
}
