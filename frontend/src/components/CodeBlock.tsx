"use client";

import { useState } from "react";
import { Prism as SyntaxHighlighter } from "react-syntax-highlighter";
import { oneDark } from "react-syntax-highlighter/dist/esm/styles/prism";

interface CodeBlockProps {
  language?: string;
  value: string;
}

const LANGUAGE_LABELS: Record<string, string> = {
  bash: "bash",
  shell: "shell",
  sh: "shell",
  yaml: "yaml",
  yml: "yaml",
  dockerfile: "dockerfile",
  json: "json",
  python: "python",
  javascript: "javascript",
  typescript: "typescript",
  sql: "sql",
  hcl: "hcl",
  terraform: "terraform",
};

export default function CodeBlock({ language, value }: CodeBlockProps) {
  const [copied, setCopied] = useState(false);
  const lang = (language ?? "").toLowerCase();
  const label = LANGUAGE_LABELS[lang] ?? lang ?? "code";

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      // Clipboard unavailable (e.g. insecure context): keep the button silent.
    }
  };

  return (
    <div className="group my-4 max-w-full overflow-hidden rounded-lg border border-subtle">
      <div className="flex items-center justify-between border-b border-subtle bg-elevated px-3 py-1.5">
        <span className="font-mono text-[11px] uppercase tracking-wide text-ink-passive">
          {label}
        </span>
        <button
          type="button"
          onClick={handleCopy}
          className="rounded-md border border-subtle px-2 py-0.5 text-[11px] font-medium text-ink-secondary transition-colors hover:border-accent/60 hover:text-ink-primary"
        >
          {copied ? "Copied!" : "Copy"}
        </button>
      </div>
      <div className="overflow-x-auto">
        <SyntaxHighlighter
          language={lang || "text"}
          style={oneDark}
          customStyle={{
            margin: 0,
            borderRadius: 0,
            fontSize: "13px",
            background: "#1E293B",
          }}
          codeTagProps={{
            style: { whiteSpace: "pre", wordBreak: "normal" },
          }}
        >
          {value.replace(/\n$/, "")}
        </SyntaxHighlighter>
      </div>
    </div>
  );
}
