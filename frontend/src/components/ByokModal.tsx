"use client";

import { FormEvent, useEffect, useState } from "react";

interface ByokModalProps {
  open: boolean;
  apiKey: string;
  onSave: (key: string) => void;
  onClose: () => void;
}

export default function ByokModal({
  open,
  apiKey,
  onSave,
  onClose,
}: ByokModalProps) {
  const [draft, setDraft] = useState(apiKey);

  useEffect(() => {
    if (open) setDraft(apiKey);
  }, [open, apiKey]);

  if (!open) return null;

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    onSave(draft);
    onClose();
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-end justify-center bg-black/60 p-3 backdrop-blur-sm sm:items-center"
      role="dialog"
      aria-modal="true"
      aria-label="Bring your own Gemini API key"
      onClick={onClose}
    >
      <div
        className="w-[92vw] max-w-md rounded-xl border border-subtle bg-[#111827]/90 p-5 shadow-2xl backdrop-blur-md sm:p-6"
        onClick={(event) => event.stopPropagation()}
      >
        <h2 className="text-base font-semibold text-ink-primary">
          Use your own Gemini API key
        </h2>
        <p className="mt-1 text-xs leading-relaxed text-ink-secondary">
          Unlimited queries with your own key. Free trial mode stays at 3
          queries per day.
        </p>

        <form onSubmit={handleSubmit}>
          <input
            type="password"
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            placeholder="Enter your Gemini API Key..."
            autoFocus
            autoComplete="off"
            spellCheck={false}
            className="mt-4 w-full rounded-lg border border-subtle bg-canvas px-3 py-2.5 font-mono text-sm text-ink-primary placeholder:text-ink-passive focus:border-accent focus:outline-none"
          />
          <a
            href="https://aistudio.google.com/app/apikey"
            target="_blank"
            rel="noopener noreferrer"
            className="mt-2 inline-block text-xs text-accent hover:underline"
          >
            Get a free key from Google AI Studio →
          </a>
          <p className="mt-2 text-[11px] leading-relaxed text-ink-passive">
            Your key is stored locally in your browser session and never saved
            on our servers.
          </p>

          <div className="mt-5 flex flex-col gap-2 sm:flex-row sm:justify-end">
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg border border-subtle px-4 py-2 text-sm font-medium text-ink-secondary transition-colors hover:text-ink-primary"
            >
              Cancel
            </button>
            <button
              type="submit"
              className="rounded-lg bg-accent px-4 py-2 text-sm font-medium text-canvas transition-colors hover:bg-accent-hover"
            >
              Save key
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
