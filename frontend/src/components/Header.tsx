"use client";

interface HeaderProps {
  isByok: boolean;
  remaining: number | null;
  dailyLimit: number;
  serverReady: boolean;
  userEmail: string | null;
  onOpenByok: () => void;
  onOpenAuth: (mode: "login" | "signup") => void;
  onLogout: () => void;
}

export default function Header({
  isByok,
  remaining,
  dailyLimit,
  serverReady,
  userEmail,
  onOpenByok,
  onOpenAuth,
  onLogout,
}: HeaderProps) {
  const remainingValue = remaining ?? dailyLimit;

  const quotaClasses = isByok
    ? "border-ai/40 bg-ai/10 text-ai"
    : remainingValue === 0
      ? "border-danger/40 bg-danger/10 text-danger"
      : remainingValue === 1
        ? "border-warning/40 bg-warning/10 text-warning"
        : "border-success/40 bg-success/10 text-success";

  return (
    <header className="flex w-full flex-wrap items-center gap-2 border-b border-subtle bg-surface px-4 py-3 md:flex-nowrap md:justify-between md:px-8">
      <div className="flex min-w-0 items-center gap-2.5">
        <span
          className={`h-2 w-2 shrink-0 rounded-full ${
            serverReady ? "bg-success" : "animate-pulse bg-warning"
          }`}
          aria-label={serverReady ? "Server ready" : "Waking up server"}
        />
        <h1 className="truncate text-sm font-semibold text-ink-primary md:text-base">
          GCP &amp; K8s Live RAG Agent
        </h1>
      </div>

      <div className="flex flex-wrap items-center gap-2 md:flex-nowrap">
        <span className="rounded-md border border-success/40 bg-success/10 px-2 py-1 text-[11px] font-medium text-success">
          EU · europe-west1
        </span>
        <span
          className={`rounded-md border px-2 py-1 text-[11px] font-medium ${quotaClasses}`}
        >
          {isByok
            ? "BYOK Unlimited"
            : `${remainingValue}/${dailyLimit} Free Queries`}
        </span>
        {userEmail && (
          <button
            type="button"
            onClick={onOpenByok}
            className="rounded-md border border-subtle bg-elevated px-2.5 py-1 text-[11px] font-medium text-ink-secondary transition-colors hover:border-accent/50 hover:text-ink-primary"
          >
            API Key (BYOK)
          </button>
        )}

        {userEmail ? (
          <div className="flex items-center gap-2 rounded-md border border-subtle bg-elevated px-2.5 py-1 text-[11px]">
            <span className="font-medium text-ink-primary truncate max-w-[140px]">{userEmail}</span>
            <button
              type="button"
              onClick={onLogout}
              className="text-ink-passive hover:text-danger font-medium transition-colors"
              title="Log out"
            >
              Logout
            </button>
          </div>
        ) : (
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={() => onOpenAuth("login")}
              className="rounded-md border border-subtle bg-elevated px-2.5 py-1 text-[11px] font-medium text-ink-secondary transition-colors hover:border-accent/50 hover:text-ink-primary"
            >
              Log In
            </button>
            <button
              type="button"
              onClick={() => onOpenAuth("signup")}
              className="rounded-md bg-accent px-2.5 py-1 text-[11px] font-medium text-canvas transition-colors hover:bg-accent-hover"
            >
              Sign Up
            </button>
          </div>
        )}
      </div>
    </header>
  );
}
