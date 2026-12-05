// Centralised API service. Every network call in the UI goes through here.
// The Python backend is the source of truth; nothing is computed or cached
// beyond the current page session.

const BASE = ""; // same-origin: the Python server serves this UI, so no CORS.
const DEFAULT_TIMEOUT_MS = 8000;
const RETRY_DELAYS_MS = [400, 1200]; // GET only; writes are never retried.

export class ApiError extends Error {
  constructor(kind, message, { status = null, detail = null, path = "", body = null } = {}) {
    super(message);
    this.name = "ApiError";
    this.kind = kind; // offline | timeout | http | auth | parse | schema
    this.status = status;
    this.detail = detail;
    this.path = path;
    this.body = body; // parsed JSON error body (e.g. {code, howto}) when the backend sent one
  }
}

// Bearer token lives in memory only (never localStorage, never rendered).
let token = null;
export const setToken = (t) => { token = t || null; };
export const hasToken = () => !!token;

// Per-launch shutdown token (browser mode only). Memory only: it is delivered
// in the URL *fragment* (never sent to the server), stripped immediately, and
// never stored in localStorage/sessionStorage or rendered.
let shutdownToken = null;
export const setShutdownToken = (t) => { shutdownToken = t || null; };
export const canQuit = () => !!shutdownToken;

const listeners = new Set();
let online = true;
export function onConnectivity(fn) { listeners.add(fn); return () => listeners.delete(fn); }
function setOnline(v) {
  if (v !== online) { online = v; listeners.forEach((fn) => fn(v)); }
}
export const isOnline = () => online;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function once(method, path, body, timeoutMs, signal) {
  const ctrl = new AbortController();
  let timedOut = false;
  const timer = setTimeout(() => { timedOut = true; ctrl.abort(); }, timeoutMs);
  if (signal) signal.addEventListener("abort", () => ctrl.abort(), { once: true });
  const headers = { Accept: "application/json" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (token) headers.Authorization = `Bearer ${token}`;
  if (shutdownToken && path === "/api/shutdown") headers["X-CloudPlay-Shutdown"] = shutdownToken;
  let res;
  try {
    res = await fetch(BASE + path, {
      method, headers, signal: ctrl.signal, cache: "no-store",
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (err) {
    if (timedOut) throw new ApiError("timeout", `Request timed out after ${timeoutMs / 1000}s`, { path });
    if (signal && signal.aborted) throw err;
    setOnline(false);
    throw new ApiError("offline", "Cannot reach the CLOUDPLAY X backend", { path });
  } finally {
    clearTimeout(timer);
  }
  setOnline(true);

  const text = await res.text();
  let data = null;
  if (text) {
    try { data = JSON.parse(text); }
    catch { throw new ApiError("parse", "Backend returned invalid JSON", { status: res.status, path }); }
  }
  if (!res.ok) {
    const detail = data && (data.detail || data.error) ? String(data.detail || data.error) : res.statusText;
    const kind = res.status === 401 ? "auth" : "http";
    throw new ApiError(kind, detail || `HTTP ${res.status}`, { status: res.status, detail, path, body: data });
  }
  if (data === null || typeof data !== "object") {
    throw new ApiError("schema", "Backend returned an unexpected response", { status: res.status, path });
  }
  return data;
}

// Minimal schema guard: `shape` maps key -> "array" | "object" | "number" | "string".
function validate(path, data, shape) {
  if (!shape) return data;
  for (const [key, type] of Object.entries(shape)) {
    const v = data[key];
    const ok = type === "array" ? Array.isArray(v)
      : type === "object" ? v !== null && typeof v === "object" && !Array.isArray(v)
      : typeof v === type;
    if (!ok) throw new ApiError("schema", `Response from ${path} is missing "${key}" (${type})`, { path });
  }
  return data;
}

export async function request(method, path, { body, shape, timeout = DEFAULT_TIMEOUT_MS, retry, signal } = {}) {
  const attempts = (retry ?? method === "GET") ? RETRY_DELAYS_MS.length + 1 : 1;
  let lastErr;
  for (let i = 0; i < attempts; i++) {
    try {
      return validate(path, await once(method, path, body, timeout, signal), shape);
    } catch (err) {
      lastErr = err;
      const transient = err instanceof ApiError && (err.kind === "offline" || err.kind === "timeout" ||
        (err.kind === "http" && err.status >= 502));
      if (!transient || i === attempts - 1) break;
      await sleep(RETRY_DELAYS_MS[i]);
    }
  }
  throw lastErr;
}

const get = (path, shape, opts = {}) => request("GET", path, { shape, ...opts });
const post = (path, body, shape, timeout) => request("POST", path, { body, shape, timeout });
const put = (path, body, shape, timeout) => request("PUT", path, { body, shape, timeout });
const del = (path, shape, timeout) => request("DELETE", path, { shape, timeout });
const qs = (params) => {
  const u = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== "") u.set(k, String(v));
  const s = u.toString();
  return s ? `?${s}` : "";
};
const id = encodeURIComponent;

export const api = {
  // Stops the launcher-owned local server (browser mode). 404 when not enabled.
  quit: () => request("POST", "/api/shutdown", { body: {}, retry: false }),
  ping: (o) => get("/api/ping", { ok: "boolean" }, { retry: false, ...o }),
  dashboard: (o) => get("/api/dashboard", { cache: "object", storage: "object" }, o),
  games: (o) => get("/api/games", { games: "array" }, o),
  models: (o) => get("/api/models", { models: "array" }, o),
  agents: (o) => get("/api/agents", { agents: "array", skills: "array" }, o),
  cloud: (o) => get("/api/cloud", { accounts: "array", drives: "array", rclone: "object" }, o),
  cache: (o) => get("/api/cache", { budget: "object", entries: "array", by_type: "object" }, o),
  engine: (o) => get("/api/engine", { prediction: "object", reads: "object" }, o),
  system: (o) => get("/api/system", {}, o),
  health: (o) => get("/api/health", { sqlite: "object", problems: "object" }, o),
  logs: (o) => get("/api/logs", { lines: "array" }, o),
  pin: (asset_id, asset_type) => post("/api/pin", { asset_id, asset_type }, { ok: "boolean" }),
  // Exact block eviction. The backend answers 409/404/500 with a JSON body
  // describing what really happened, which request() surfaces as an ApiError.
  evictBlock: (block_id) => post("/api/evict", { block_id }, { ok: "boolean" }),
  verifyBlock: (block_id) => post("/api/cache/verify", { block_id }, { ok: "boolean" }),
  verifyAsset: (asset_type, asset_id) => post("/api/cache/verify", { asset_type, asset_id }, { ok: "boolean" }),
  lockBlock: (block_id, locked) => post("/api/cache/lock", { block_id, locked }, { ok: "boolean" }),
  touchBlock: (block_id) => post("/api/cache/touch", { block_id }, { ok: "boolean" }),
  // Legacy: oldest safely evictable block of a type (kept for compatibility).
  evict: (asset_type) => post("/api/evict", { asset_type }, { ok: "boolean" }),
  dependencies: (agent_id, o) => get(`/api/agents/${encodeURIComponent(agent_id)}/dependencies`, { dependencies: "array" }, o),
  addGame: (payload) => post("/api/games", payload, { ok: "boolean" }),
  addModel: (payload) => post("/api/models", payload, { ok: "boolean" }),

  // ---- Phase 5.3 Cloud Manager (see docs/PHASE_5_3_API.md) ----
  cloudProviders: (o) => get("/api/cloud/providers", { providers: "array" }, o),
  cloudRemotes: (o) => get("/api/cloud/remotes", { remotes: "array" }, o),
  importRemote: (remote_name, display_name) => post("/api/cloud/remotes/import", { remote_name, display_name }, { account: "object" }),
  renameRemote: (account_id, new_remote_name) => post(`/api/cloud/remotes/${id(account_id)}/rename`, { new_remote_name }, { account: "object" }),
  accounts: (o) => get("/api/cloud/accounts", { accounts: "array" }, o),
  createAccount: (payload) => post("/api/cloud/accounts", payload, { account: "object" }, 60000),
  accountAuth: (account_id, o) => get(`/api/cloud/accounts/${id(account_id)}/auth`, { session_id: "string", state: "string" }, { retry: false, ...o }),
  reconnectAccount: (account_id) => post(`/api/cloud/accounts/${id(account_id)}/reconnect`, {}, { auth: "object" }, 20000),
  cancelAuth: (account_id) => post(`/api/cloud/accounts/${id(account_id)}/auth/cancel`, {}, {}),
  testAccount: (account_id) => post("/api/cloud/accounts/test", { account_id }, { ok: "boolean" }, 60000),
  finishAccount: (account_id) => post(`/api/cloud/accounts/${id(account_id)}/finish`, {}, { account: "object" }),
  updateAccount: (account_id, payload) => put(`/api/cloud/accounts/${id(account_id)}`, payload, { account: "object" }),
  deleteAccount: (account_id) => del(`/api/cloud/accounts/${id(account_id)}?confirm=yes`, {}),
  localDirs: (path, o) => get(`/api/cloud/localdirs${qs({ path })}`, { dirs: "array" }, o),
  makeLocalDir: (parent, name) => post("/api/cloud/localdirs", { parent, name }, { path: "string" }),
  drives: (o) => get("/api/cloud/drives", { drives: "array" }, o),
  mountCheck: (payload) => post("/api/cloud/mount/check", payload, { checks: "array" }, 30000),
  mount: (payload) => post("/api/cloud/mount", payload, { drive: "object" }, 45000),
  unmountCheck: (drive_id) => post("/api/cloud/unmount/check", { drive_id }, { warnings: "array" }),
  unmount: (drive_id, lazy = false) => post("/api/cloud/unmount", { drive_id, confirm: true, ...(lazy ? { lazy: true } : {}) }, { drive: "object" }, 30000),
  reconnect: (drive_id) => post("/api/cloud/reconnect", { drive_id }, { drive: "object" }, 45000),
  updateDrive: (drive_id, payload) => put(`/api/cloud/drives/${id(drive_id)}`, payload, { drive: "object" }),
  deleteDrive: (drive_id) => del(`/api/cloud/drives/${id(drive_id)}`, {}),
  openDrive: (drive_id) => post("/api/cloud/open", { drive_id }, {}),
  browse: (account_id, path = "", q = "", deep = false, o = {}) =>
    get(`/api/cloud/browse${qs({ account_id, path, q, deep: deep ? 1 : 0 })}`, { entries: "array" }, { timeout: 60000, retry: false, ...o }),
  makeFolder: (account_id, path, name) => post("/api/cloud/folder", { account_id, path, name }, { path: "string" }, 30000),
  syncToCache: (account_id, items) => post("/api/cloud/sync", { account_id, items }, { transfers: "array" }),
  transfers: (limit, o) => get(`/api/cloud/transfers${qs({ limit })}`, { transfers: "array" }, { retry: false, ...o }),
  transfer: (transfer_id, o) => get(`/api/cloud/transfers/${id(transfer_id)}`, { transfer: "object" }, o),
  cancelTransfer: (transfer_id) => post(`/api/cloud/transfers/${id(transfer_id)}/cancel`, {}, { transfer: "object" }),
  retryTransfer: (transfer_id) => post(`/api/cloud/transfers/${id(transfer_id)}/retry`, {}, { transfer: "object" }),
  diagnostics: (o) => get("/api/cloud/diagnostics", { rclone: "object" }, o),
  cloudSettings: (o) => get("/api/cloud/settings", { settings: "object" }, o),
  setCloudSettings: (settings) => put("/api/cloud/settings", settings, { settings: "object" }),
};

// Friendly one-line text for any thrown error.
export function describeError(err) {
  if (!(err instanceof ApiError)) return String(err && err.message || err);
  switch (err.kind) {
    case "offline": return "Backend is offline. Start it with: python3 -m src.cli.main serve-api";
    case "timeout": return "The backend took too long to respond.";
    case "auth": return "Authorization required for this action.";
    default: return err.message;
  }
}
