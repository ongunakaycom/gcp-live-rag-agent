"use client";

import { MODELS, QUICK_PROMPTS } from "@/lib/api";

interface SidebarProps {
  isAuthenticated: boolean;
  remaining: number | null;
  dailyLimit: number;
  serverReady: boolean;
  onQuickPrompt: (prompt: string) => void;
}

export default function Sidebar({
  isAuthenticated,
  remaining,
  dailyLimit,
  serverReady,
  onQuickPrompt,
}: SidebarProps) {
  const remainingValue = remaining ?? dailyLimit;

  return (
    <aside className="flex h-full w-full flex-col gap-6 overflow-y-auto border-r border-subtle bg-surface p-5">
      <div>
        <h1 className="text-lg font-semibold text-ink-primary">
          GCP &amp; K8s Live RAG Agent
        </h1>
        <p className="mt-1 break-words text-xs text-ink-passive">
          Grounded answers from the official Google Cloud documentation.
        </p>
      </div>

      <div className="flex items-center gap-2 rounded-lg border border-subtle bg-canvas px-3 py-2 text-xs">
        <span
          className={`h-2 w-2 shrink-0 rounded-full ${
            serverReady ? "bg-success" : "animate-pulse bg-warning"
          }`}
        />
        <span className="text-ink-secondary">
          {serverReady ? "Server Ready" : "Waking up server..."}
        </span>
      </div>

      <div>
        <span className="text-xs font-medium uppercase tracking-wide text-ink-passive">
          Plan
        </span>
        <div className="mt-2 rounded-lg border border-accent/40 bg-accent/10 px-3 py-2 text-sm font-medium text-accent">
          Free Tier (Remaining: {remainingValue}/{dailyLimit})
        </div>
        {!isAuthenticated && (
          <p className="mt-1 break-words text-[11px] text-ink-passive">
            Sign up and verify your email to start asking questions.
          </p>
        )}
      </div>

      <div>
        <span className="text-xs font-medium uppercase tracking-wide text-ink-passive">
          Model
        </span>
        <div className="mt-2 rounded-lg border border-subtle bg-canvas px-3 py-2 text-sm text-ink-secondary">
          {MODELS.find((option) => option.id === "@cf/openai/gpt-oss-20b")?.label ??
            "GPT-OSS 20B (Cloudflare)"}
          <p className="mt-1 break-words text-[11px] text-ink-passive">
            Free mode uses the server Cloudflare Workers AI credentials; the model is
            chosen by the backend.
          </p>
        </div>
      </div>

      <div>
        <span className="text-xs font-medium uppercase tracking-wide text-ink-passive">
          Quick Prompts
        </span>
        <div className="mt-2 flex flex-col gap-2">
          {QUICK_PROMPTS.map((prompt) => (
            <button
              key={prompt}
              type="button"
              onClick={() => onQuickPrompt(prompt)}
              className="break-words rounded-lg border border-subtle bg-canvas px-3 py-2 text-left text-xs leading-relaxed text-ink-secondary transition-colors hover:border-accent/50 hover:text-ink-primary"
            >
              {prompt}
            </button>
          ))}
        </div>
      </div>
    </aside>
  );
}
