"use client";

import { FormEvent, useEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import CodeBlock from "./CodeBlock";
import { ChatMessage } from "@/lib/api";

interface ChatAreaProps {
  messages: ChatMessage[];
  isLoading: boolean;
  quotaBlocked: boolean;
  onSend: (message: string) => void;
  onDismissQuotaBanner: () => void;
}

export default function ChatArea({
  messages,
  isLoading,
  quotaBlocked,
  onSend,
  onDismissQuotaBanner,
}: ChatAreaProps) {
  const [input, setInput] = useState("");
  const bottomRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, isLoading]);

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    const message = input.trim();
    if (!message || isLoading) return;
    setInput("");
    onSend(message);
  };

  return (
    <div className="flex h-full flex-col">
      <div className="flex-1 overflow-y-auto px-6 py-6">
        <div className="mx-auto flex max-w-3xl flex-col gap-6">
          {messages.length === 0 && (
            <div className="mt-16 text-center">
              <h2 className="text-2xl font-semibold text-white">
                Ask anything about Google Cloud &amp; Kubernetes
              </h2>
              <p className="mt-2 text-sm text-zinc-500">
                Answers are grounded in the official documentation with source
                links. Commands and YAML are always given as copyable code
                blocks.
              </p>
            </div>
          )}

          {messages.map((message) => (
            <div
              key={message.id}
              className={
                message.role === "user"
                  ? "ml-auto max-w-[85%] rounded-2xl rounded-br-md bg-accent px-4 py-3 text-sm text-white"
                  : "max-w-[95%] rounded-2xl rounded-bl-md border border-surface-border bg-surface-raised px-4 py-3 text-sm text-zinc-200"
              }
            >
              {message.role === "assistant" ? (
                <div className="prose-invert max-w-none [&_a]:text-accent [&_a:hover]:underline [&_h2]:mt-4 [&_h2]:text-base [&_h2]:font-semibold [&_h2]:text-white [&_h3]:mt-3 [&_h3]:text-sm [&_h3]:font-semibold [&_h3]:text-zinc-100 [&_li]:my-0.5 [&_ol]:my-2 [&_ol]:list-decimal [&_ol]:pl-5 [&_p]:my-2 [&_strong]:text-white [&_ul]:my-2 [&_ul]:list-disc [&_ul]:pl-5">
                  <ReactMarkdown
                    remarkPlugins={[remarkGfm]}
                    components={{
                      code({
                        className,
                        children,
                        ...props
                      }: React.HTMLAttributes<HTMLElement>) {
                        const match = /language-(\w+)/.exec(className ?? "");
                        const text = String(children);
                        if (match || text.includes("\n")) {
                          return (
                            <CodeBlock
                              language={match?.[1]}
                              value={text.replace(/\n$/, "")}
                            />
                          );
                        }
                        return (
                          <code
                            className="rounded bg-zinc-800 px-1.5 py-0.5 font-mono text-[13px] text-zinc-200"
                            {...props}
                          >
                            {text}
                          </code>
                        );
                      },
                    }}
                  >
                    {message.content}
                  </ReactMarkdown>
                </div>
              ) : (
                <p className="whitespace-pre-wrap">{message.content}</p>
              )}
            </div>
          ))}

          {isLoading && (
            <div className="max-w-[95%] rounded-2xl rounded-bl-md border border-surface-border bg-surface-raised px-4 py-3">
              <div className="flex items-center gap-1.5">
                <span className="h-2 w-2 animate-bounce rounded-full bg-zinc-500 [animation-delay:-0.3s]" />
                <span className="h-2 w-2 animate-bounce rounded-full bg-zinc-500 [animation-delay:-0.15s]" />
                <span className="h-2 w-2 animate-bounce rounded-full bg-zinc-500" />
                <span className="ml-2 text-xs text-zinc-500">
                  Searching the documentation and generating an answer...
                </span>
              </div>
            </div>
          )}

          {quotaBlocked && (
            <div className="rounded-xl border border-amber-500/40 bg-amber-500/10 p-4">
              <h3 className="text-sm font-semibold text-amber-300">
                Free daily limit reached
              </h3>
              <p className="mt-1 text-xs leading-relaxed text-amber-200/90">
                You have used all 3 free queries for today. Enter your own
                Gemini API key in the left panel to continue without limits —
                it takes under a minute and is free from Google AI Studio.
              </p>
              <button
                type="button"
                onClick={onDismissQuotaBanner}
                className="mt-3 rounded-md border border-amber-500/40 px-3 py-1 text-xs font-medium text-amber-200 transition-colors hover:bg-amber-500/20"
              >
                I&apos;ve added my key
              </button>
            </div>
          )}

          <div ref={bottomRef} />
        </div>
      </div>

      <form
        onSubmit={handleSubmit}
        className="border-t border-surface-border bg-surface-raised px-6 py-4"
      >
        <div className="mx-auto flex max-w-3xl items-end gap-3">
          <textarea
            value={input}
            onChange={(event) => setInput(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.shiftKey) {
                event.preventDefault();
                handleSubmit(event);
              }
            }}
            rows={1}
            placeholder="Ask about GCP, GKE, Cloud Run, YAML, kubectl, gcloud..."
            className="max-h-40 min-h-[44px] flex-1 resize-none rounded-xl border border-surface-border bg-surface px-4 py-2.5 text-sm text-zinc-200 placeholder:text-zinc-600 focus:border-accent focus:outline-none"
          />
          <button
            type="submit"
            disabled={isLoading || !input.trim()}
            className="h-[44px] rounded-xl bg-accent px-5 text-sm font-medium text-white transition-colors hover:bg-accent-hover disabled:cursor-not-allowed disabled:opacity-40"
          >
            {isLoading ? "Sending..." : "Send"}
          </button>
        </div>
        <p className="mx-auto mt-2 max-w-3xl text-[11px] text-zinc-600">
          Answers are generated from the official documentation and may be
          inaccurate. Always verify before running commands in production.
        </p>
      </form>
    </div>
  );
}
