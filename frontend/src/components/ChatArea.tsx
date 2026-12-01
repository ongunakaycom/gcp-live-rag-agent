"use client";

import { FormEvent, useEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import CodeBlock from "./CodeBlock";
import SourceCards, { extractSources } from "./SourceCards";
import { ChatMessage } from "@/lib/api";

interface ChatAreaProps {
  messages: ChatMessage[];
  isLoading: boolean;
  isAuthenticated: boolean;
  quotaBlocked: boolean;
  onSend: (message: string) => void;
  onDismissQuotaBanner: () => void;
  onOpenByok: () => void;
  onOpenAuth: (mode: "login" | "signup") => void;
}

export default function ChatArea({
  messages,
  isLoading,
  isAuthenticated,
  quotaBlocked,
  onSend,
  onDismissQuotaBanner,
  onOpenByok,
  onOpenAuth,
}: ChatAreaProps) {
  const [input, setInput] = useState("");
  const bottomRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, isLoading]);

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (!isAuthenticated) {
      onOpenAuth("login");
      return;
    }
    const message = input.trim();
    if (!message || isLoading) return;
    setInput("");
    onSend(message);
  };

  return (
    <div className="flex h-full flex-col">
      <div className="w-full flex-1 overflow-y-auto px-3 py-6 sm:px-6">
        <div className="mx-auto flex w-full max-w-4xl flex-col gap-6">
          {messages.length === 0 && (
            <div className="mt-16 text-center">
              <h2 className="text-2xl font-semibold text-ink-primary">
                Ask anything about Google Cloud &amp; Kubernetes
              </h2>
              <p className="mx-auto mt-2 max-w-xl break-words text-sm text-ink-secondary">
                Answers are grounded in the official documentation with source
                links. Commands and YAML are always given as copyable code
                blocks.
              </p>
            </div>
          )}

          {messages.map((message) => {
            const { body, sources } =
              message.role === "assistant"
                ? extractSources(message.content)
                : { body: message.content, sources: [] };
            return (
              <div
                key={message.id}
                className={
                  message.role === "user"
                    ? "ml-auto w-fit max-w-[85%] break-words rounded-2xl rounded-br-md bg-accent px-4 py-3 text-sm text-canvas"
                    : "w-full max-w-[95%] break-words rounded-2xl rounded-bl-md border border-subtle bg-surface px-4 py-3 text-sm text-ink-secondary sm:max-w-[92%]"
                }
              >
                {message.role === "assistant" ? (
                  <>
                    <div className="max-w-none [&_a]:text-accent [&_a:hover]:underline [&_code]:break-words [&_h2]:mt-4 [&_h2]:text-base [&_h2]:font-semibold [&_h2]:text-ink-primary [&_h3]:mt-3 [&_h3]:text-sm [&_h3]:font-semibold [&_h3]:text-ink-primary [&_li]:my-0.5 [&_ol]:my-2 [&_ol]:list-decimal [&_ol]:pl-5 [&_p]:my-2 [&_pre]:overflow-x-auto [&_strong]:text-ink-primary [&_table]:w-full [&_table]:table-fixed [&_td]:break-words [&_th]:break-words [&_ul]:my-2 [&_ul]:list-disc [&_ul]:pl-5">
                      <ReactMarkdown
                        remarkPlugins={[remarkGfm]}
                        components={{
                          table({ children }) {
                            return (
                              <div className="overflow-x-auto">
                                <table className="min-w-full text-[13px]">
                                  {children}
                                </table>
                              </div>
                            );
                          },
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
                                className="rounded bg-elevated px-1.5 py-0.5 font-mono text-[13px] text-ink-primary"
                                {...props}
                              >
                                {text}
                              </code>
                            );
                          },
                        }}
                      >
                        {body}
                      </ReactMarkdown>
                    </div>
                    <SourceCards sources={sources} />
                  </>
                ) : (
                  <p className="whitespace-pre-wrap">{message.content}</p>
                )}
              </div>
            );
          })}

          {isLoading && (
            <div className="max-w-[95%] rounded-2xl rounded-bl-md border border-subtle bg-surface px-4 py-3">
              <div className="flex items-center gap-1.5">
                <span className="h-2 w-2 animate-bounce rounded-full bg-ink-passive [animation-delay:-0.3s]" />
                <span className="h-2 w-2 animate-bounce rounded-full bg-ink-passive [animation-delay:-0.15s]" />
                <span className="h-2 w-2 animate-bounce rounded-full bg-ink-passive" />
                <span className="ml-2 text-xs text-ink-passive">
                  Searching the documentation and generating an answer...
                </span>
              </div>
            </div>
          )}

          {quotaBlocked && (
            <div className="rounded-xl border border-danger/40 bg-danger/10 p-4">
              <h3 className="text-sm font-semibold text-danger">
                Free daily limit reached
              </h3>
              <p className="mt-1 break-words text-xs leading-relaxed text-ink-secondary">
                You have used all 3 free queries for today. Enter your own
                Gemini API key to continue without limits — it takes under a
                minute and is free from Google AI Studio.
              </p>
              <div className="mt-3 flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={onOpenByok}
                  className="rounded-md bg-danger px-3 py-1.5 text-xs font-semibold text-white transition-colors hover:bg-danger/80"
                >
                  Enter your own Gemini API Key (BYOK)
                </button>
                <button
                  type="button"
                  onClick={onDismissQuotaBanner}
                  className="rounded-md border border-danger/40 px-3 py-1.5 text-xs font-medium text-danger transition-colors hover:bg-danger/20"
                >
                  I&apos;ve added my key
                </button>
              </div>
            </div>
          )}

          <div ref={bottomRef} />
        </div>
      </div>

      <form
        onSubmit={handleSubmit}
        className="sticky bottom-0 border-t border-subtle bg-surface px-3 pb-safe py-3 sm:px-6 sm:py-4"
      >
        {!isAuthenticated && (
          <div className="mx-auto mb-3 flex max-w-4xl flex-wrap items-center justify-between gap-2 rounded-xl border border-accent/40 bg-accent/10 px-4 py-2.5 text-xs">
            <span className="text-ink-primary">
              Please log in or sign up to ask questions.
            </span>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => onOpenAuth("login")}
                className="rounded-md border border-subtle bg-elevated px-3 py-1 font-medium text-ink-primary transition-colors hover:border-accent/50"
              >
                Log In
              </button>
              <button
                type="button"
                onClick={() => onOpenAuth("signup")}
                className="rounded-md bg-accent px-3 py-1 font-semibold text-canvas transition-colors hover:bg-accent-hover"
              >
                Sign Up
              </button>
            </div>
          </div>
        )}
        <div className="mx-auto flex max-w-4xl items-end gap-3">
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
            disabled={!isAuthenticated}
            placeholder={
              isAuthenticated
                ? "Ask about GCP, GKE, Cloud Run, YAML, kubectl, gcloud..."
                : "Log in or sign up to ask questions..."
            }
            className="max-h-40 min-h-[44px] w-full flex-1 resize-none rounded-xl border border-subtle bg-canvas px-4 py-2.5 text-sm text-ink-primary placeholder:text-ink-passive focus:border-accent focus:outline-none disabled:cursor-not-allowed disabled:opacity-60"
          />
          <button
            type="submit"
            disabled={!isAuthenticated || isLoading || !input.trim()}
            className="h-[44px] shrink-0 rounded-xl bg-accent px-4 text-sm font-semibold text-canvas transition-colors hover:bg-accent-hover disabled:cursor-not-allowed disabled:opacity-40 sm:px-5"
          >
            {isLoading ? "Sending..." : "Send"}
          </button>
        </div>
        <p className="mx-auto mt-2 max-w-4xl break-words text-[11px] text-ink-passive">
          Answers are generated from the official documentation and may be
          inaccurate. Always verify before running commands in production.
        </p>
      </form>
    </div>
  );
}
