"use client";

import { Suspense, useCallback, useEffect, useState } from "react";
import AuthModal from "@/components/AuthModal";
import ChatArea from "@/components/ChatArea";
import Header from "@/components/Header";
import Sidebar from "@/components/Sidebar";
import {
  ChatMessage,
  ServerStatus,
  getOrCreateClientId,
  fetchQuota,
  pingHealth,
  sendChat,
  User,
} from "@/lib/api";

const DAILY_LIMIT = 20;
const HEALTH_POLL_MS = 10000;

export default function Home() {
  const [serverStatus, setServerStatus] = useState<ServerStatus>("waking");
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const [remaining, setRemaining] = useState<number | null>(null);
  const [quotaBlocked, setQuotaBlocked] = useState(false);

  // Auth state
  const [authModalOpen, setAuthModalOpen] = useState(false);
  const [authMode, setAuthMode] = useState<"login" | "signup" | "verify">("login");
  const [verifyToken, setVerifyToken] = useState<string | null>(null);
  const [user, setUser] = useState<User | null>(null);
  const [token, setToken] = useState<string | null>(null);
  const [clientId, setClientId] = useState("");

  const apiUrl = process.env.NEXT_PUBLIC_API_URL ?? "";

  // Restore logged-in user session
  useEffect(() => {
    try {
      const saved = localStorage.getItem("gcp_rag_auth");
      if (saved) {
        const parsed = JSON.parse(saved);
        if (parsed?.user && parsed?.token) {
          setUser(parsed.user);
          setToken(parsed.token);
        }
      }
    } catch {
      // ignore malformed storage
    }

    // Restore/create anonymous client id for free-tier quota tracking
    const id = getOrCreateClientId();
    if (id) setClientId(id);
  }, []);

  // A verification link from the email (?token=...) opened directly in the
  // browser: open the modal in verify mode so the user can confirm their email.
  // Clear the token from the URL so a refresh doesn't re-trigger verification.
  useEffect(() => {
    if (typeof window === "undefined") return;
    const params = new URLSearchParams(window.location.search);
    const token = params.get("token");
    if (token) {
      setVerifyToken(token);
      setAuthMode("verify");
      setAuthModalOpen(true);
      window.history.replaceState({}, document.title, window.location.pathname);
    }
  }, []);

  // Persist auth session
  useEffect(() => {
    if (user && token) {
      localStorage.setItem("gcp_rag_auth", JSON.stringify({ user, token }));
    } else {
      localStorage.removeItem("gcp_rag_auth");
    }
  }, [user, token]);

  // Refresh remaining free quota when the client id is ready.
  useEffect(() => {
    if (!clientId) return;
    fetchQuota(apiUrl, clientId).then((snapshot) => {
      if (snapshot?.remaining !== null && snapshot?.remaining !== undefined) {
        setRemaining(snapshot.remaining);
      }
    });
  }, [apiUrl, clientId]);

  // Wake the Render free-tier server and keep the status indicator fresh.
  useEffect(() => {
    let cancelled = false;

    const poll = async () => {
      const ready = await pingHealth(apiUrl);
      if (!cancelled) setServerStatus(ready ? "ready" : "waking");
    };

    poll();
    const interval = setInterval(poll, HEALTH_POLL_MS);
    return () => {
      cancelled = true;
      clearInterval(interval);
    };
  }, [apiUrl]);

  const handleAuthSuccess = (userData: User, newToken: string) => {
    setUser(userData);
    setToken(newToken);
    setAuthModalOpen(false);
    sessionStorage.setItem("gcp_rag_token", newToken);
  };

  const handleLogout = useCallback(() => {
    setUser(null);
    setToken(null);
    sessionStorage.removeItem("gcp_rag_token");
    setAuthModalOpen(false);
  }, []);

  const handleSend = useCallback(
    async (message: string) => {
      if (isLoading) return;
      if (!user || !token) {
        setAuthMode("login");
        setAuthModalOpen(true);
        return;
      }

      const userMessage: ChatMessage = {
        id: `user-${Date.now()}`,
        role: "user",
        content: message,
      };
      setMessages((previous) => [...previous, userMessage]);
      setIsLoading(true);

      const result = await sendChat(apiUrl, message, {
        clientId,
        token: token ?? undefined,
      });

      if (result.ok && result.reply !== undefined) {
        setMessages((previous) => [
          ...previous,
          {
            id: `assistant-${Date.now()}`,
            role: "assistant",
            content: result.reply as string,
          },
        ]);
        setQuotaBlocked(false);
        if (result.remaining !== null && result.remaining !== undefined) {
          setRemaining(result.remaining);
        }
      } else if (result.status === 403) {
        // Unverified: force the user to complete email verification.
        setAuthMode("login");
        setAuthModalOpen(true);
      } else if (result.status === 401) {
        handleLogout();
        setMessages((previous) => [
          ...previous,
          {
            id: `assistant-error-${Date.now()}`,
            role: "assistant",
            content: `**Error**\n\nYour session expired. Please log in again.`,
          },
        ]);
      } else if (result.status === 429) {
        setQuotaBlocked(true);
        setRemaining(0);
      } else {
        setMessages((previous) => [
          ...previous,
          {
            id: `assistant-error-${Date.now()}`,
            role: "assistant",
            content: `**Error**\n\n${result.detail ?? "Something went wrong. Please try again."}`,
          },
        ]);
      }

      setIsLoading(false);
    },
    [apiUrl, clientId, token, user, isLoading, handleLogout]
  );

  const isAuthenticated = Boolean(user && token);
  const openAuthModal = (mode: "login" | "signup") => {
    setAuthMode(mode);
    setAuthModalOpen(true);
  };

  return (
    <main className="flex h-screen flex-col overflow-hidden bg-canvas">
      <Header
        remaining={remaining}
        dailyLimit={DAILY_LIMIT}
        serverReady={serverStatus === "ready"}
        userEmail={user?.email ?? null}
        onOpenAuth={openAuthModal}
        onLogout={handleLogout}
      />
      <div className="flex min-h-0 flex-1 overflow-hidden">
        <div className="hidden w-80 shrink-0 lg:block">
          <Sidebar
            isAuthenticated={isAuthenticated}
            remaining={remaining}
            dailyLimit={DAILY_LIMIT}
            serverReady={serverStatus === "ready"}
            onQuickPrompt={(prompt) => handleSend(prompt)}
          />
        </div>
        <div className="flex min-w-0 flex-1 flex-col">
          <ChatArea
            messages={messages}
            isLoading={isLoading}
            isAuthenticated={isAuthenticated}
            quotaBlocked={quotaBlocked}
            onSend={handleSend}
            onDismissQuotaBanner={() => setQuotaBlocked(false)}
            onOpenAuth={openAuthModal}
          />
        </div>
      </div>
      <Suspense fallback={null}>
        <AuthModal
          open={authModalOpen}
          initialMode={authMode}
          initialToken={verifyToken}
          onSuccess={handleAuthSuccess}
          onClose={() => setAuthModalOpen(false)}
        />
      </Suspense>
    </main>
  );
}
