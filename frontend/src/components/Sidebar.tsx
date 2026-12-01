"use client";

import { MODELS, QUICK_PROMPTS } from "@/lib/api";

interface SidebarProps {
  isAuthenticated: boolean;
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
  isAuthenticated,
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
          className={`h-2 w-2 rounded-full ${
            serverReady ? "bg-success" : "animate-pulse bg-warning"
          }`}
        />
        <span className="text-ink-secondary">
          {serverReady ? "Server Ready" : "Waking up server..."}
        </span>
      </div>

      <div>
        <span className="text-xs font-medium uppercase tracking-wide text-ink-passive">
          Mode
        </span>
        <div
          className={`mt-2 rounded-lg border px-3 py-2 text-sm font-medium ${
            isByok
              ? "border-ai/40 bg-ai/10 text-ai"
              : "border-accent/40 bg-accent/10 text-accent"
          }`}
        >
          {isByok
            ? "BYOK Unlimited Mode"
            : `Free Trial Mode (Remaining: ${remaining ?? dailyLimit}/${dailyLimit})`}
        </div>
      </div>

      {isAuthenticated && (
        <div>
          <label
            htmlFor="api-key-input"
            className="text-xs font-medium uppercase tracking-wide text-ink-passive"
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
            className="mt-2 w-full rounded-lg border border-subtle bg-canvas px-3 py-2 font-mono text-sm text-ink-primary placeholder:text-ink-passive focus:border-accent focus:outline-none"
          />
          <a
            href="https://aistudio.google.com/app/apikey"
            target="_blank"
            rel="noopener noreferrer"
            className="mt-2 inline-block text-xs text-accent hover:underline"
          >
            Get a free key from Google AI Studio →
          </a>
          <p className="mt-2 break-words text-[11px] leading-relaxed text-ink-passive">
            Your key is stored locally in your browser session and never saved on
            our servers.
          </p>
        </div>
      )}

      <div>
        <span className="text-xs font-medium uppercase tracking-wide text-ink-passive">
          Model
        </span>
        <select
          value={model}
          onChange={(event) => onModelChange(event.target.value)}
          disabled={!isByok}
          className="mt-2 w-full rounded-lg border border-subtle bg-canvas px-3 py-2 text-sm text-ink-primary focus:border-accent focus:outline-none disabled:cursor-not-allowed disabled:opacity-40"
        >
          {MODELS.map((option) => (
            <option key={option.id} value={option.id}>
              {option.label}
            </option>
          ))}
        </select>
        {!isByok && (
          <p className="mt-1 break-words text-[11px] text-ink-passive">
            Free mode uses gemini-flash-lite-latest on the server. Add your own
            key to choose a model.
          </p>
        )}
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
