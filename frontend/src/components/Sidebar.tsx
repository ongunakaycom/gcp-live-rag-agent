"use client";

import { MODELS, QUICK_PROMPTS } from "@/lib/api";

interface SidebarProps {
  isByok: boolean;
  remaining: number | null;
  dailyLimit: number;
  apiKey: string;
  model: string;
  serverReady: boolean;
  onApiKeyChange: (key: string) => void;
  onModelChange: (model: string) => void;
  onQuickPrompt: (prompt: string) => void;
}

export default function Sidebar({
  isByok,
  remaining,
  dailyLimit,
  apiKey,
  model,
  serverReady,
  onApiKeyChange,
  onModelChange,
  onQuickPrompt,
}: SidebarProps) {
  return (
    <aside className="flex h-full w-full flex-col gap-6 overflow-y-auto border-r border-surface-border bg-surface-raised p-5">
      <div>
        <h1 className="text-lg font-semibold text-white">
          GCP &amp; K8s Live RAG Agent
        </h1>
        <p className="mt-1 text-xs text-zinc-500">
          Grounded answers from the official Google Cloud documentation.
        </p>
      </div>

      <div className="flex items-center gap-2 rounded-lg border border-surface-border bg-surface px-3 py-2 text-xs">
        <span
          className={`h-2 w-2 rounded-full ${
            serverReady ? "bg-emerald-400" : "animate-pulse bg-amber-400"
          }`}
        />
        <span className="text-zinc-400">
          {serverReady ? "Server Ready" : "Waking up server..."}
        </span>
      </div>

      <div>
        <span className="text-xs font-medium uppercase tracking-wide text-zinc-500">
          Mode
        </span>
        <div
          className={`mt-2 rounded-lg border px-3 py-2 text-sm font-medium ${
            isByok
              ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-300"
              : "border-accent/40 bg-accent/10 text-accent"
          }`}
        >
          {isByok
            ? "BYOK Unlimited Mode"
            : `Free Trial Mode (Remaining: ${remaining ?? dailyLimit}/${dailyLimit})`}
        </div>
      </div>

      <div>
        <label
          htmlFor="api-key-input"
          className="text-xs font-medium uppercase tracking-wide text-zinc-500"
        >
          Gemini API Key (BYOK)
        </label>
        <input
          id="api-key-input"
          type="password"
          value={apiKey}
          onChange={(event) => onApiKeyChange(event.target.value)}
          placeholder="Enter your Gemini API Key..."
          autoComplete="off"
          spellCheck={false}
          className="mt-2 w-full rounded-lg border border-surface-border bg-surface px-3 py-2 font-mono text-sm text-zinc-200 placeholder:text-zinc-600 focus:border-accent focus:outline-none"
        />
        <a
          href="https://aistudio.google.com/app/apikey"
          target="_blank"
          rel="noopener noreferrer"
          className="mt-2 inline-block text-xs text-accent hover:underline"
        >
          Get a free key from Google AI Studio →
        </a>
        <p className="mt-2 text-[11px] leading-relaxed text-zinc-600">
          Your key is stored locally in your browser session and never saved on
          our servers.
        </p>
      </div>

      <div>
        <span className="text-xs font-medium uppercase tracking-wide text-zinc-500">
          Model
        </span>
        <select
          value={model}
          onChange={(event) => onModelChange(event.target.value)}
          disabled={!isByok}
          className="mt-2 w-full rounded-lg border border-surface-border bg-surface px-3 py-2 text-sm text-zinc-200 focus:border-accent focus:outline-none disabled:cursor-not-allowed disabled:opacity-40"
        >
          {MODELS.map((option) => (
            <option key={option.id} value={option.id}>
              {option.label}
            </option>
          ))}
        </select>
        {!isByok && (
          <p className="mt-1 text-[11px] text-zinc-600">
            Free mode uses gemini-2.5-flash-lite on the server. Add your own key
            to choose a model.
          </p>
        )}
      </div>

      <div>
        <span className="text-xs font-medium uppercase tracking-wide text-zinc-500">
          Quick Prompts
        </span>
        <div className="mt-2 flex flex-col gap-2">
          {QUICK_PROMPTS.map((prompt) => (
            <button
              key={prompt}
              type="button"
              onClick={() => onQuickPrompt(prompt)}
              className="rounded-lg border border-surface-border bg-surface px-3 py-2 text-left text-xs leading-relaxed text-zinc-400 transition-colors hover:border-accent/50 hover:text-zinc-200"
            >
              {prompt}
            </button>
          ))}
        </div>
      </div>
    </aside>
  );
}
