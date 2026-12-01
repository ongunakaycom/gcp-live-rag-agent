"use client";

import { FormEvent, useEffect, useState } from "react";
import { signup, login, User } from "@/lib/api";

interface AuthModalProps {
  open: boolean;
  initialMode?: "login" | "signup";
  onSuccess: (user: User, token: string) => void;
  onClose: () => void;
}

export default function AuthModal({
  open,
  initialMode = "login",
  onSuccess,
  onClose,
}: AuthModalProps) {
  const [isLogin, setIsLogin] = useState(initialMode === "login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(false);

  useEffect(() => {
    if (open) {
      setIsLogin(initialMode === "login");
      setError(null);
    }
  }, [initialMode, open]);

  if (!open) return null;

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    setIsLoading(true);

    const apiUrl = process.env.NEXT_PUBLIC_API_URL ?? "";
    const res = isLogin
      ? await login(apiUrl, email, password)
      : await signup(apiUrl, email, password);

    setIsLoading(false);

    if (res.ok && res.access_token) {
      // Fetch current user details
      const meRes = await fetch(`${apiUrl}/auth/me`, {
        headers: { Authorization: `Bearer ${res.access_token}` },
      });
      if (meRes.ok) {
        const userData = await meRes.json();
        onSuccess(userData, res.access_token);
        onClose();
        return;
      }
    }

    setError(res.detail ?? "Authentication failed. Please check your credentials.");
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-3 backdrop-blur-sm"
      role="dialog"
      aria-modal="true"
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
                setIsLogin(true);
                setError(null);
              }}
              className={`text-sm font-semibold transition-colors ${
                isLogin ? "text-accent underline underline-offset-4" : "text-ink-secondary hover:text-ink-primary"
              }`}
            >
              Log In
            </button>
            <button
              type="button"
              onClick={() => {
                setIsLogin(false);
                setError(null);
              }}
              className={`text-sm font-semibold transition-colors ${
                !isLogin ? "text-accent underline underline-offset-4" : "text-ink-secondary hover:text-ink-primary"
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

        <form onSubmit={handleSubmit} className="mt-5 space-y-4">
          <div>
            <label className="block text-xs font-medium uppercase tracking-wide text-ink-passive mb-1.5">
              Email Address
            </label>
            <input
              type="email"
              required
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
            {isLoading ? "Please wait..." : isLogin ? "Log In" : "Create Account"}
          </button>
        </form>
      </div>
    </div>
  );
}
