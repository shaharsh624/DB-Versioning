// The pgv server's API, as the browser uses it (decision 63).
// Sign-in sets an HttpOnly session cookie the page cannot read; every request that changes something
// must also send the CSRF token returned at sign-in (decision 60).

export type Grant = { name: string; role: "read" | "write" | "admin"; view_data: boolean };
export type Me = { username: string; is_admin: boolean; repositories: { repository: string; role: string; view_data: boolean }[] };
export type CommitInfo = { id: string; parents: string[]; message: string; author: string; time: string; pg_major: number };
export type CommitDetail = CommitInfo & { tables: Record<string, { rows: number; chunks: number; key: string[] }>; objects: string[] };
export type RowRef = { record: string; key?: string; values?: Record<string, string | null> };
export type RowChange = {
  record: string; columns: string[]; old_key?: string; new_key?: string;
  values?: Record<string, { old: string | null; new: string | null }>;
};
export type TableDiff = {
  added: RowRef[]; removed: RowRef[]; changed: RowChange[]; key_changed: RowChange[];
  counts: { added: number; removed: number; changed: number; key_changed: number };
};
export type SchemaChange = { what: string; name: string; change: string; detail: string };
export type Diff = {
  old: string; new: string; view_data: boolean; schema: SchemaChange[]; tables: Record<string, TableDiff>;
  tables_added: Record<string, number>; tables_removed: Record<string, number>;
};
export type Compare = { base: string; head: string; merge_base: string | null; ahead: number; behind: number; diff: Diff | null; diff_error?: string };
export type Refs = { branches: Record<string, string>; protected: Record<string, number> };

export class ApiError extends Error {
  constructor(public status: number, message: string) { super(message); }
}

let csrf: string | null = sessionStorageGet("pgv.csrf");

function sessionStorageGet(key: string): string | null {
  try { return window.sessionStorage.getItem(key); } catch { return null; }
}
function sessionStorageSet(key: string, value: string | null) {
  try {
    if (value === null) window.sessionStorage.removeItem(key); else window.sessionStorage.setItem(key, value);
  } catch { /* storage may be unavailable: the token then lives in memory only */ }
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const method = (init.method ?? "GET").toUpperCase();
  const headers = new Headers(init.headers);
  if (init.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  if (!["GET", "HEAD", "OPTIONS"].includes(method) && csrf) headers.set("X-CSRF-Token", csrf);
  const r = await fetch(`/api/v1${path}`, { ...init, method, headers, credentials: "same-origin" });
  const body = r.status === 204 ? null : await r.json().catch(() => null);
  if (!r.ok) throw new ApiError(r.status, (body && body.error) || r.statusText);
  return body as T;
}

export async function signIn(username: string, password: string): Promise<void> {
  const r = await api<{ csrf_token: string }>("/session", { method: "POST", body: JSON.stringify({ username, password }) });
  csrf = r.csrf_token;
  sessionStorageSet("pgv.csrf", csrf);
}

export async function signOut(): Promise<void> {
  try { await api("/session", { method: "DELETE" }); } finally { csrf = null; sessionStorageSet("pgv.csrf", null); }
}

export const short = (id: string | null | undefined) => (id ? id.slice(0, 12) : "none");
