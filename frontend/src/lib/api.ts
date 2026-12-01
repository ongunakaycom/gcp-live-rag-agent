export type Role = "user" | "assistant";

export interface ChatMessage {
  id: string;
  role: Role;
  content: string;
}

export type ServerStatus = "waking" | "ready" | "offline";

export const MODELS = [
  { id: "gemini-flash-latest", label: "Gemini Flash (Latest)" },
  { id: "gemini-pro-latest", label: "Gemini Pro (Latest)" },
] as const;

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
  mode?: "free" | "byok";
  model?: string;
  keySource?: "header" | "stored" | null;
}

export interface ChatOptions {
  clientId: string;
  /** Ephemeral key typed by the user; takes precedence over a stored key. */
  apiKey?: string;
  model: string;
  /** Ask the backend to decrypt and use the key saved in its encrypted vault. */
  useStoredKey?: boolean;
  /** JWT access token from auth (login/signup). */
  token?: string;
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
  if (options.apiKey) headers["x-gemini-api-key"] = options.apiKey;
  else if (options.useStoredKey) headers["x-use-stored-key"] = "1";
  if (options.token) headers["Authorization"] = `Bearer ${options.token}`;

  try {
    const response = await fetch(`${apiUrl}/chat`, {
      method: "POST",
      headers,
      body: JSON.stringify({ message, model: options.model }),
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
      mode: body?.mode === "byok" ? "byok" : "free",
      model: typeof body?.model === "string" ? body.model : options.model,
      keySource: body?.key_source ?? null,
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
// Encrypted BYOK key vault
// ---------------------------------------------------------------------------
export interface StoredKeyStatus {
  stored: boolean;
  storageEnabled: boolean;
  hint: string | null;
  model: string | null;
  updatedAt: string | null;
  lastUsedAt: string | null;
}

export interface KeySaveResult {
  ok: boolean;
  status?: number;
  detail?: string;
  hint?: string | null;
  model?: string | null;
}

export async function fetchKeyStatus(
  apiUrl: string,
  clientId: string
): Promise<StoredKeyStatus | null> {
  if (!clientId) return null;
  try {
    const response = await fetch(`${apiUrl}/byok/key`, {
      cache: "no-store",
      headers: { "x-client-id": clientId },
    });
    if (!response.ok) return null;
    const body = await response.json().catch(() => ({}));
    return {
      stored: Boolean(body?.stored),
      storageEnabled: Boolean(body?.storage_enabled),
      hint: typeof body?.hint === "string" ? body.hint : null,
      model: typeof body?.model === "string" ? body.model : null,
      updatedAt: typeof body?.updated_at === "string" ? body.updated_at : null,
      lastUsedAt:
        typeof body?.last_used_at === "string" ? body.last_used_at : null,
    };
  } catch {
    return null;
  }
}

export async function saveKey(
  apiUrl: string,
  clientId: string,
  apiKey: string,
  model: string
): Promise<KeySaveResult> {
  if (!clientId) {
    return { ok: false, detail: "The browser identity is not ready yet. Please retry." };
  }
  try {
    const response = await fetch(`${apiUrl}/byok/key`, {
      method: "PUT",
      headers: {
        "Content-Type": "application/json",
        "x-client-id": clientId,
      },
      body: JSON.stringify({ api_key: apiKey, model }),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      return {
        ok: false,
        status: response.status,
        detail: errorDetail(
          body,
          "The key could not be saved. Please try again."
        ),
      };
    }
    return {
      ok: true,
      hint: typeof body?.hint === "string" ? body.hint : null,
      model: typeof body?.model === "string" ? body.model : null,
    };
  } catch {
    return {
      ok: false,
      detail: "Could not reach the server to save the key. Please try again.",
    };
  }
}

export interface User {
  user_id: string;
  email: string;
}

export interface AuthResult {
  ok: boolean;
  status?: number;
  access_token?: string;
  detail?: string;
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

export async function deleteStoredKey(
  apiUrl: string,
  clientId: string
): Promise<boolean> {
  if (!clientId) return false;
  try {
    const response = await fetch(`${apiUrl}/byok/key`, {
      method: "DELETE",
      headers: { "x-client-id": clientId },
    });
    return response.ok;
  } catch {
    return false;
  }
}
