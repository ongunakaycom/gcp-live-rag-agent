export type Role = "user" | "assistant";

export interface ChatMessage {
  id: string;
  role: Role;
  content: string;
}

export type ServerStatus = "waking" | "ready" | "offline";

// ---------------------------------------------------------------------------
// Models
// ---------------------------------------------------------------------------
// LLM inference is now powered by Groq. The free tier always uses the server
// Groq key; the model list reflects the Groq models the frontend may request
// (the backend selects the free-tier model regardless).
export const MODELS = [
  { id: "openai/gpt-oss-120b", label: "GPT-OSS 120B" },
  { id: "openai/gpt-oss-20b", label: "GPT-OSS 20B" },
] as const;

export const DEFAULT_MODEL = MODELS[0].id;

export const QUICK_PROMPTS = [
  "How do I deploy a containerized app to Cloud Run with a custom domain?",
  "Show me a Kubernetes YAML for a GKE Deployment with 3 replicas and a liveness probe.",
  "How do I set up Workload Identity between GKE and a Cloud Storage bucket?",
  "What is the difference between Cloud Run and GKE Autopilot, and when should I use each?",
  "Give me a Dockerfile best-practice template for a Node.js app on Artifact Registry.",
] as const;

// ---------------------------------------------------------------------------
// Anonymous identity
// ---------------------------------------------------------------------------
// The backend enforces the free daily quota per anonymous browser id. The id
// is random, contains no personal data, and is stored in localStorage so it
// survives reloads (sessionStorage would reset the quota on every new tab).
const CLIENT_ID_STORAGE_KEY = "gcp_rag_client_id";
const CLIENT_ID_PATTERN = /^[A-Za-z0-9_-]{8,64}$/;

function randomClientId(): string {
  const bytes = new Uint8Array(16);
  if (typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function") {
    crypto.getRandomValues(bytes);
  } else {
    for (let index = 0; index < bytes.length; index += 1) {
      bytes[index] = Math.floor(Math.random() * 256);
    }
  }
  const suffix = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  return `web-${suffix}`;
}

/** Return the persistent anonymous browser id, creating it on first visit. */
export function getOrCreateClientId(): string {
  if (typeof window === "undefined") return "";
  try {
    const existing = window.localStorage.getItem(CLIENT_ID_STORAGE_KEY);
    if (existing && CLIENT_ID_PATTERN.test(existing)) return existing;
    const created = randomClientId();
    window.localStorage.setItem(CLIENT_ID_STORAGE_KEY, created);
    return created;
  } catch {
    // Storage can be blocked (privacy mode). A per-page id still works for
    // this visit; the server never relies on the browser to be honest anyway.
    return randomClientId();
  }
}

// ---------------------------------------------------------------------------
// Health + quota
// ---------------------------------------------------------------------------
export async function pingHealth(apiUrl: string): Promise<boolean> {
  try {
    const response = await fetch(`${apiUrl}/health`, { cache: "no-store" });
    return response.ok;
  } catch {
    return false;
  }
}

export interface QuotaSnapshot {
  available: boolean;
  limit: number;
  remaining: number | null;
  resetsAt: string | null;
}

export async function fetchQuota(
  apiUrl: string,
  clientId: string
): Promise<QuotaSnapshot | null> {
  if (!clientId) return null;
  try {
    const response = await fetch(`${apiUrl}/quota`, {
      cache: "no-store",
      headers: { "x-client-id": clientId },
    });
    if (!response.ok) return null;
    const body = await response.json().catch(() => ({}));
    return {
      available: Boolean(body?.available),
      limit: typeof body?.limit === "number" ? body.limit : 3,
      remaining:
        typeof body?.remaining === "number" ? body.remaining : null,
      resetsAt: typeof body?.resets_at === "string" ? body.resets_at : null,
    };
  } catch {
    return null;
  }
}

// ---------------------------------------------------------------------------
// Chat
// ---------------------------------------------------------------------------
export interface ChatApiResult {
  ok: boolean;
  status?: number;
  reply?: string;
  detail?: string;
  remaining?: number | null;
  mode?: "free";
  model?: string;
}

export interface ChatOptions {
  clientId: string;
  /** JWT access token from auth (login/signup). Required for chat. */
  token?: string;
  model?: string;
}

function errorDetail(body: unknown, fallback: string): string {
  if (
    body &&
    typeof body === "object" &&
    "detail" in body &&
    typeof (body as { detail?: unknown }).detail === "string"
  ) {
    return (body as { detail: string }).detail;
  }
  return fallback;
}

export async function sendChat(
  apiUrl: string,
  message: string,
  options: ChatOptions
): Promise<ChatApiResult> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (options.clientId) headers["x-client-id"] = options.clientId;
  if (options.token) headers["Authorization"] = `Bearer ${options.token}`;

  try {
    const response = await fetch(`${apiUrl}/chat`, {
      method: "POST",
      headers,
      body: JSON.stringify({ message }),
    });
    const body = await response.json().catch(() => ({}));

    if (!response.ok) {
      return {
        ok: false,
        status: response.status,
        detail: errorDetail(
          body,
          "The agent service returned an unexpected error. Please try again."
        ),
      };
    }
    return {
      ok: true,
      reply: body?.reply ?? "",
      remaining: body?.remaining_free_queries ?? null,
      mode: "free",
      model: typeof body?.model === "string" ? body.model : options.model,
    };
  } catch {
    return {
      ok: false,
      detail:
        "Could not reach the agent service. It may still be waking up — try again in a few seconds.",
    };
  }
}

// ---------------------------------------------------------------------------
// Auth (email verification is mandatory before any authenticated access)
// ---------------------------------------------------------------------------
export interface User {
  user_id: string;
  email: string;
  email_verified: boolean;
}

export interface AuthResult {
  ok: boolean;
  status?: number;
  access_token?: string;
  detail?: string;
  email_verified?: boolean;
}

export async function signup(
  apiUrl: string,
  email: string,
  password: string
): Promise<AuthResult> {
  try {
    const response = await fetch(`${apiUrl}/auth/signup`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password }),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      return {
        ok: false,
        status: response.status,
        detail: errorDetail(body, "Signup failed."),
      };
    }
    return {
      ok: true,
      access_token: body.access_token,
    };
  } catch {
    return { ok: false, detail: "Could not reach server for signup." };
  }
}

export async function login(
  apiUrl: string,
  email: string,
  password: string
): Promise<AuthResult> {
  try {
    const response = await fetch(`${apiUrl}/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password }),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      return {
        ok: false,
        status: response.status,
        detail: errorDetail(body, "Login failed."),
        email_verified: Boolean(body?.email_verified),
      };
    }
    return {
      ok: true,
      access_token: body.access_token,
    };
  } catch {
    return { ok: false, detail: "Could not reach server for login." };
  }
}

export async function googleLogin(
  apiUrl: string,
  credential: string
): Promise<AuthResult> {
  try {
    const response = await fetch(`${apiUrl}/auth/google`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ credential }),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      return {
        ok: false,
        status: response.status,
        detail: errorDetail(body, "Google sign-in failed."),
      };
    }
    return {
      ok: true,
      access_token: body.access_token,
    };
  } catch {
    return { ok: false, detail: "Could not reach server for Google sign-in." };
  }
}

export async function fetchMe(apiUrl: string, token: string): Promise<User | null> {
  try {
    const response = await fetch(`${apiUrl}/auth/me`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (!response.ok) return null;
    return (await response.json()) as User;
  } catch {
    return null;
  }
}

export interface VerifyResult {
  ok: boolean;
  status?: number;
  detail?: string;
  email?: string;
}

export async function verifyEmail(
  apiUrl: string,
  token: string
): Promise<VerifyResult> {
  try {
    const response = await fetch(`${apiUrl}/auth/verify?token=${encodeURIComponent(token)}`);
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      return {
        ok: false,
        status: response.status,
        detail: errorDetail(body, "Verification failed."),
      };
    }
    return { ok: true, email: typeof body?.email === "string" ? body.email : undefined };
  } catch {
    return { ok: false, detail: "Could not reach server to verify email." };
  }
}

export interface ResendResult {
  ok: boolean;
  status?: number;
  detail?: string;
}

export async function resendVerification(
  apiUrl: string,
  email: string
): Promise<ResendResult> {
  try {
    const response = await fetch(`${apiUrl}/auth/resend-verification`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email }),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      return {
        ok: false,
        status: response.status,
        detail: errorDetail(body, "Could not resend verification email."),
      };
    }
    return { ok: true };
  } catch {
    return { ok: false, detail: "Could not reach server to resend verification." };
  }
}
