// Pure, DOM-free logic for the Cloud Storage page (unit-tested in Node).

export const REMOTE_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$/;

// Turn a display name into a valid remote name suggestion.
export function suggestRemoteName(display, taken = []) {
  let base = String(display || "").trim().replace(/[^A-Za-z0-9_-]+/g, "_").replace(/^[^A-Za-z0-9]+/, "")
    .replace(/_+/g, "_").replace(/_$/, "").slice(0, 36);
  if (!base) base = "cloud";
  const used = new Set(taken.map((t) => String(t).toLowerCase()));
  let name = base, n = 2;
  while (used.has(name.toLowerCase())) name = `${base.slice(0, 36)}_${n++}`;
  return name;
}

// Returns "" when valid, else a human message.
export function validateRemoteName(name, taken = []) {
  const v = String(name ?? "");
  if (!v) return "Enter a remote name.";
  if (!REMOTE_NAME_RE.test(v)) return "Use letters, digits, _ or - (start with a letter or digit, max 40 characters).";
  if (taken.some((t) => String(t).toLowerCase() === v.toLowerCase())) return "A remote with this name already exists.";
  return "";
}
export function validateDisplayName(name) {
  const v = String(name ?? "").trim();
  if (!v) return "Enter a display name.";
  if (v.length > 80) return "Keep the display name under 80 characters.";
  return "";
}

// ---------- mount options ----------
export const DEFAULT_MOUNT_OPTIONS = Object.freeze({
  read_only: true, vfs_cache_mode: "off", vfs_cache_max_size: "1G", dir_cache_time_s: 300,
  auto_mount: false, reconnect: "auto",
});
export const CACHE_MODES = ["off", "minimal", "writes", "full"];

// Normalise user edits. Read/write with cache mode "off" is not usable, so it is
// raised to "writes"; `note` tells the UI why.
export function normalizeOptions(o = {}) {
  const out = { ...DEFAULT_MOUNT_OPTIONS, ...o };
  let note = "";
  out.read_only = !!out.read_only;
  out.auto_mount = !!out.auto_mount;
  if (!CACHE_MODES.includes(out.vfs_cache_mode)) out.vfs_cache_mode = "off";
  if (!["auto", "manual"].includes(out.reconnect)) out.reconnect = "auto";
  let t = Math.round(Number(out.dir_cache_time_s));
  if (!Number.isFinite(t)) t = 300;
  out.dir_cache_time_s = Math.max(10, Math.min(3600, t));
  const size = String(out.vfs_cache_max_size || "").trim();
  out.vfs_cache_max_size = /^\d{1,6}(\.\d+)?[KMGT]?$/i.test(size) ? size.toUpperCase() : "1G";
  if (!out.read_only && out.vfs_cache_mode === "off") {
    out.vfs_cache_mode = "writes";
    note = "Read/write needs at least the “writes” cache mode, so it was selected.";
  }
  return { options: out, note };
}
export const cacheModeHelp = {
  off: "No local cache (lowest disk and memory use). Best for read-only browsing.",
  minimal: "Caches only files opened for both reading and writing.",
  writes: "Caches files being written so uploads can be retried. Needed for read/write.",
  full: "Caches everything read or written. Fast but uses much more disk; not recommended on low-resource PCs.",
};

// ---------- wizard state machine ----------
export const ACCOUNT_STEPS = ["provider", "details", "auth", "test", "finish"];
export const ACCOUNT_STEP_LABELS = { provider: "Provider", details: "Details", auth: "Authentication", test: "Test", finish: "Finish" };
export function nextStep(steps, cur) { const i = steps.indexOf(cur); return i >= 0 && i < steps.length - 1 ? steps[i + 1] : cur; }
export function prevStep(steps, cur) { const i = steps.indexOf(cur); return i > 0 ? steps[i - 1] : cur; }

// Can the wizard advance from `step`? Returns { ok, reason }.
export function canAdvance(step, st = {}) {
  switch (step) {
    case "provider": return st.provider ? { ok: true } : { ok: false, reason: "Choose a provider." };
    case "details": {
      const e = validateDisplayName(st.displayName) || validateRemoteName(st.remoteName, st.taken || []) || (st.fieldError || "");
      return e ? { ok: false, reason: e } : { ok: true };
    }
    case "auth": return st.authState === "succeeded" || st.credentialsDone ? { ok: true } : { ok: false, reason: "Authentication has not completed." };
    case "test": return st.testOk ? { ok: true } : { ok: false, reason: "Run Test Connection successfully first." };
    default: return { ok: false, reason: "" };
  }
}

// Auth session state -> UI message/kind. Never claims success unless the backend said so.
export function authMessage(session) {
  const state = session && session.state;
  switch (state) {
    case "starting": return { kind: "info", text: "Preparing the sign-in…", busy: true, final: false };
    case "waiting_for_browser": return { kind: "info", text: "Waiting for you to sign in in your browser. Come back here when you have approved access.", busy: true, final: false };
    case "succeeded": return { kind: "ok", text: "Signed in. CLOUDPLAY X received the authorization.", busy: false, final: true };
    case "failed": return { kind: "bad", text: (session.message || "Authentication failed.") , busy: false, final: true };
    case "cancelled": return { kind: "warn", text: "Authentication was cancelled.", busy: false, final: true };
    case "timeout": return { kind: "warn", text: "The sign-in took too long and was stopped. You can try again.", busy: false, final: true };
    default: return { kind: "info", text: "Checking sign-in status…", busy: true, final: false };
  }
}
export const isFinalAuth = (s) => ["succeeded", "failed", "cancelled", "timeout"].includes(s && s.state);

// ---------- errors ----------
const ERR_TEXT = {
  auth_expired: "The sign-in for this account has expired or was revoked. Press Reconnect account.",
  auth_failed: "The provider rejected the sign-in. Check the details or sign in again.",
  network: "Could not reach the provider. Check your internet connection.",
  not_found: "The remote path was not found.",
  timeout: "The provider did not answer in time.",
  rclone_missing: "rclone is not installed on this computer.",
  unknown: "The connection failed for an unknown reason.",
};
export function errorText(err) {
  if (!err) return "";
  const base = ERR_TEXT[err.code] || ERR_TEXT.unknown;
  return err.message ? `${base} ${err.message}` : base;
}

// ---------- browsing ----------
export function parentOf(path) {
  const p = String(path || "").replace(/^\/+|\/+$/g, "");
  if (!p) return null;
  const i = p.lastIndexOf("/");
  return i < 0 ? "" : p.slice(0, i);
}
export function breadcrumbs(path) {
  const parts = String(path || "").split("/").filter(Boolean);
  const out = [{ name: "Root", path: "" }];
  parts.forEach((name, i) => out.push({ name, path: parts.slice(0, i + 1).join("/") }));
  return out;
}
export function joinPath(base, name) { return [String(base || "").replace(/^\/+|\/+$/g, ""), name].filter(Boolean).join("/"); }

// Back/forward stack.
export function makeHistory(start = { account: null, path: "" }) {
  let stack = [start], i = 0;
  const same = (a, b) => a.account === b.account && a.path === b.path;
  return {
    get current() { return stack[i]; },
    push(loc) { if (same(stack[i], loc)) return; stack = stack.slice(0, i + 1); stack.push(loc); i = stack.length - 1; },
    back() { if (i > 0) i--; return stack[i]; },
    forward() { if (i < stack.length - 1) i++; return stack[i]; },
    canBack: () => i > 0,
    canForward: () => i < stack.length - 1,
  };
}
export function filterEntries(entries, text) {
  const q = String(text || "").trim().toLowerCase();
  return q ? entries.filter((e) => String(e.name).toLowerCase().includes(q)) : entries;
}
export function fileType(e) {
  if (e.is_dir) return "Folder";
  const m = /\.([A-Za-z0-9]{1,8})$/.exec(e.name || "");
  return m ? `${m[1].toUpperCase()} file` : "File";
}
export function validateFolderName(name) {
  const v = String(name ?? "").trim();
  if (!v) return "Enter a folder name.";
  if (/[\/\\\u0000-\u001f]/.test(v) || v === "." || v === "..") return "A folder name cannot contain / or \\ or be . or ..";
  if (v.length > 200) return "Folder name is too long.";
  return "";
}

// ---------- transfers ----------
export const transferActive = (t) => t.status === "queued" || t.status === "running";
export const anyActive = (list) => list.some(transferActive);
export function transferPercent(t) {
  if (!t.progress_known || t.percent === null || t.percent === undefined) return null;
  return Math.max(0, Math.min(100, Number(t.percent)));
}
export function transferLabel(t) {
  return { queued: "Queued", running: "Running", succeeded: "Done", failed: "Failed", cancelled: "Cancelled" }[t.status] || String(t.status);
}
export const canCancel = (t) => transferActive(t);
export const canRetry = (t) => t.status === "failed" || t.status === "cancelled";

// ---------- drives ----------
export function driveKind(d) {
  if (!d.managed) return "legacy";
  return d.status;
}
export function canRemoveDrive(d) { return !!d.managed && d.status === "unmounted"; }
export function remotePathLabel(d) { return d.remote_path || "—"; }
