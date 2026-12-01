"use client";

import { useCallback, useEffect, useState } from "react";
import ByokModal from "@/components/ByokModal";
import ChatArea from "@/components/ChatArea";
import Header from "@/components/Header";
import Sidebar from "@/components/Sidebar";
import {
  ChatMessage,
  ServerStatus,
  pingHealth,
  sendChat,
} from "@/lib/api";

const DAILY_LIMIT = 3;
const HEALTH_POLL_MS = 10000;

export default function Home() {
  const [serverStatus, setServerStatus] = useState<ServerStatus>("waking");
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const [apiKey, setApiKey] = useState("");
  const [model, setModel] = useState<string>("gemini-flash-latest");
  const [remaining, setRemaining] = useState<number | null>(null);
  const [quotaBlocked, setQuotaBlocked] = useState(false);
  const [byokModalOpen, setByokModalOpen] = useState(false);

  const apiUrl = process.env.NEXT_PUBLIC_API_URL ?? "";

  // Restore the BYOK key from sessionStorage (never persisted server-side).
  useEffect(() => {
    const savedKey = sessionStorage.getItem("gemini_api_key") ?? "";
    const savedModel = sessionStorage.getItem("gemini_model");
    if (savedKey) setApiKey(savedKey);
    if (savedModel) setModel(savedModel);
  }, []);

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

  const handleApiKeyChange = (key: string) => {
    setApiKey(key);
    sessionStorage.setItem("gemini_api_key", key);
    if (key) setQuotaBlocked(false);
  };

  const handleModelChange = (next: string) => {
    setModel(next);
    sessionStorage.setItem("gemini_model", next);
  };

  const handleSend = useCallback(
    async (message: string) => {
      if (isLoading) return;

      const userMessage: ChatMessage = {
        id: `user-${Date.now()}`,
        role: "user",
        content: message,
      };
      setMessages((previous) => [...previous, userMessage]);
      setIsLoading(true);

      const result = await sendChat(apiUrl, message, apiKey, model);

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
    [apiKey, apiUrl, isLoading, model]
  );

  const isByok = apiKey.trim().length > 0;

  return (
    <main className="flex h-screen flex-col overflow-hidden bg-canvas">
      <Header
        isByok={isByok}
        remaining={remaining}
        dailyLimit={DAILY_LIMIT}
        serverReady={serverStatus === "ready"}
        onOpenByok={() => setByokModalOpen(true)}
      />
      <div className="flex min-h-0 flex-1 overflow-hidden">
        <div className="hidden w-80 shrink-0 lg:block">
          <Sidebar
            isByok={isByok}
            remaining={remaining}
            dailyLimit={DAILY_LIMIT}
            apiKey={apiKey}
            model={model}
            serverReady={serverStatus === "ready"}
            onApiKeyChange={handleApiKeyChange}
            onModelChange={handleModelChange}
            onQuickPrompt={(prompt) => handleSend(prompt)}
          />
        </div>
        <div className="flex min-w-0 flex-1 flex-col">
          <ChatArea
            messages={messages}
            isLoading={isLoading}
            quotaBlocked={quotaBlocked && !isByok}
            onSend={handleSend}
            onDismissQuotaBanner={() => setQuotaBlocked(false)}
            onOpenByok={() => setByokModalOpen(true)}
          />
        </div>
      </div>
      <ByokModal
        open={byokModalOpen}
        apiKey={apiKey}
        onSave={handleApiKeyChange}
        onClose={() => setByokModalOpen(false)}
      />
    </main>
  );
}
