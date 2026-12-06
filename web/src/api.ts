export interface LocalUser {
  uid: string;
  role: "receiver" | "supervisor";
  site_ids: string[];
  display_name: string;
}

export interface AppConfig {
  app_env: "local" | "hosted";
  uses_emulator: boolean;
  public_demo: boolean;
  live: { model: string; location: string; project: string; transcription: boolean };
  languages: string[];
  local_users: LocalUser[];
  usage_stop_usd: number;
  rates: { retrieved: string; source: string; currency: string };
  metric_definitions: Record<string, string>;
}

export interface Totals {
  expected: number;
  delivered: number;
  damaged: number;
  available: number;
  held: number;
  missing: number;
  over?: number;
}

export interface Order {
  po: string;
  supplier?: string;
  sku: string;
  item_name: string;
  item_name_hi: string;
  unit: string;
  expected_qty: number;
  status: string;
  receipt_id?: string | null;
}

export interface Draft {
  draft_id: string;
  po: string;
  unit: string;
  expected: number;
  delivered: number | null;
  damaged: number | null;
  revision: number;
  status: string;
  totals: Totals | null;
  missing_fields: string[];
  review_reasons: string[];
  history?: { revision: number; delivered: number | null; damaged: number | null; changed: string[]; at: string }[];
}

const IDENTITY_KEY = "petisetgo.localUser";

export const identity = {
  get(): string | null {
    return localStorage.getItem(IDENTITY_KEY);
  },
  set(uid: string): void {
    localStorage.setItem(IDENTITY_KEY, uid);
  },
};

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  constructor(status: number, code: string, message: string) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

function headers(json = false): HeadersInit {
  const h: Record<string, string> = {};
  const uid = identity.get();
  if (uid) h["X-Local-User"] = uid;
  if (json) h["Content-Type"] = "application/json";
  return h;
}

export async function api<T>(path: string, init: { method?: string; body?: unknown } = {}): Promise<T> {
  const res = await fetch(path, {
    method: init.method ?? (init.body !== undefined ? "POST" : "GET"),
    headers: headers(init.body !== undefined),
    body: init.body !== undefined ? JSON.stringify(init.body) : undefined,
  });
  if (!res.ok) {
    let code = String(res.status);
    let message = res.statusText;
    try {
      const data = await res.json();
      code = data.code ?? code;
      message = data.message ?? data.detail ?? message;
    } catch {
      /* not JSON */
    }
    throw new ApiError(res.status, code, message);
  }
  return res.json() as Promise<T>;
}

export async function downloadCsv(path: string, filename: string): Promise<void> {
  const res = await fetch(path, { headers: headers() });
  if (!res.ok) throw new ApiError(res.status, String(res.status), "Export failed");
  const url = URL.createObjectURL(await res.blob());
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

export function voiceUrl(params: Record<string, string>): string {
  const q = new URLSearchParams(params);
  const uid = identity.get();
  if (uid) q.set("user", uid);
  const scheme = location.protocol === "https:" ? "wss" : "ws";
  return `${scheme}://${location.host}/ws/voice?${q.toString()}`;
}

export function newOperationId(prefix: string): string {
  return `${prefix}-${crypto.randomUUID()}`;
}
