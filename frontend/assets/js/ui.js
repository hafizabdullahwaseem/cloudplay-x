// Shared UI helpers. All dynamic text goes through textContent / DOM nodes,
// never innerHTML, so backend data cannot inject markup.
import { icon } from "./icons.js";
import { ApiError, describeError, setToken, hasToken } from "./api.js";

export function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "on") for (const [ev, fn] of Object.entries(v)) el.addEventListener(ev, fn);
      else if (k === "style") el.style.cssText = String(v); // CSSOM: allowed by our strict CSP (setAttribute would be blocked)
      else if (k === "dataset") Object.assign(el.dataset, v);
      else if (v === true) el.setAttribute(k, "");
      else el.setAttribute(k, String(v));
    }
  }
  append(el, kids);
  return el;
}
function append(el, kids) {
  for (const k of kids.flat(Infinity)) {
    if (k === null || k === undefined || k === false) continue;
    el.append(k instanceof Node ? k : document.createTextNode(String(k)));
  }
}
export const clear = (el) => { while (el.firstChild) el.removeChild(el.firstChild); return el; };

// ---------- formatting ----------
export function bytes(n, digits = 1) {
  if (n === null || n === undefined || Number.isNaN(Number(n))) return "—";
  n = Number(n);
  if (n === 0) return "0 B";
  const u = ["B", "KB", "MB", "GB", "TB", "PB"];
  const i = Math.max(0, Math.min(Math.floor(Math.log(Math.abs(n)) / Math.log(1024)), u.length - 1));
  const v = n / 1024 ** i;
  return `${v.toFixed(i === 0 ? 0 : digits)} ${u[i]}`;
}
export const rate = (n) => (n === null || n === undefined ? "—" : `${bytes(n)}/s`);
export const pct = (n, d = 0) => (n === null || n === undefined || Number.isNaN(n) ? "—" : `${Number(n).toFixed(d)}%`);
export const num = (n) => (n === null || n === undefined ? "—" : Number(n).toLocaleString());
export function ago(iso) {
  if (!iso) return "—";
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return "—";
  const s = Math.max(0, Math.round((Date.now() - t) / 1000));
  if (s < 45) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} d ago`;
}
export function duration(sec) {
  if (sec === null || sec === undefined) return "—";
  sec = Math.floor(sec);
  const d = Math.floor(sec / 86400), hh = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
  return d ? `${d}d ${hh}h` : hh ? `${hh}h ${m}m` : m ? `${m}m ${sec % 60}s` : `${sec}s`;
}

// ---------- small components ----------
export const badge = (text, kind = "muted", ic) => h("span", { class: `badge ${kind}` }, ic ? icon(ic) : null, text);
export function statusBadge(status) {
  const s = String(status ?? "").toLowerCase();
  if (["cached", "ready", "mounted", "connected", "active", "ok", "verified"].includes(s)) return badge(status, "ok");
  if (["not cached", "unmounted", "inactive", "disabled", "idle"].includes(s)) return badge(status, "muted");
  if (["error", "failed", "missing"].includes(s)) return badge(status, "bad");
  return badge(status || "Unknown", "info");
}
export function btn(label, { ic, kind = "", sm = false, onClick, title, unavailable = false, disabled = false } = {}) {
  return h("button", {
    class: `btn ${kind} ${sm ? "sm" : ""} ${unavailable ? "is-unavailable" : ""}`.trim(),
    type: "button", title: title || (unavailable ? "Not available: the backend does not support this yet" : null),
    disabled, on: onClick ? { click: onClick } : null,
  }, ic ? icon(ic) : null, label);
}
export const card = (title, ic, body, extra) => h("section", { class: "card" },
  h("div", { class: "card-h" }, ic ? icon(ic) : null, h("h3", null, title), h("span", { class: "spacer" }), extra || null), body);
export function progress(value, kind = "") {
  const v = Math.max(0, Math.min(100, Number(value) || 0));
  const i = h("i"); i.style.width = `${v}%`;
  return h("div", { class: `progress ${kind}`, role: "progressbar", "aria-valuenow": Math.round(v), "aria-valuemin": 0, "aria-valuemax": 100 }, i);
}
export function stat(label, value, { ic, sub, subKind = "", bar, barKind = "" } = {}) {
  return h("div", { class: "card stat" },
    h("div", { class: "stat-icon" }, icon(ic || "cloud")),
    h("div", { class: "body" }, h("div", { class: "label" }, label), h("div", { class: "value" }, value),
      sub ? h("div", { class: `sub ${subKind}` }, sub) : null, bar !== undefined ? progress(bar, barKind) : null));
}
export function kv(rows) {
  return h("div", { class: "kv" }, rows.map(([k, v, ic]) => h("div", { class: "kv-row" },
    h("span", { class: "k" }, ic ? icon(ic) : null, k), h("span", { class: "v" }, v))));
}

export function hero(title, sub, tagline, ic = "cloud") {
  return h("div", { class: "hero" }, icon(ic, "hero-icon"), h("div", null, h("h2", null, title), h("p", null, sub)),
    tagline ? h("div", { class: "tagline" }, tagline) : null);
}
export function table(columns, rows, { onRow, selected, empty } = {}) {
  if (!rows.length) return empty || emptyState("Nothing here yet", "No records to show.");
  return h("div", { class: "table-wrap" }, h("table", { class: "data" },
    h("thead", null, h("tr", null, columns.map((c) => h("th", { class: c.cls || "" }, c.label)))),
    h("tbody", null, rows.map((r) => {
      const tr = h("tr", { class: selected && selected(r) ? "selected" : "" },
        columns.map((c) => h("td", { class: c.cls || "" }, c.render(r))));
      if (onRow) { tr.style.cursor = "pointer"; tr.addEventListener("click", () => onRow(r)); }
      return tr;
    }))));
}

// ---------- states ----------
export const emptyState = (title, text, ic = "info", action) =>
  h("div", { class: "state" }, icon(ic), h("h4", null, title), h("p", null, text), action || null);
export const unavailable = (title, reason) =>
  h("div", { class: "state" }, icon("clock"), h("h4", null, title || "Not yet integrated"),
    h("p", null, "The backend does not provide this data yet, so nothing is shown rather than an invented value."),
    reason ? h("p", { class: "reason" }, reason) : null);
export function loadingState(lines = 3) {
  return h("div", { class: "card", "aria-busy": "true", "aria-label": "Loading" },
    Array.from({ length: lines }, (_, i) => h("div", { class: "skeleton", style: `width:${90 - i * 15}%;margin:12px 0` })));
}
export function errorState(err, onRetry) {
  const offline = err instanceof ApiError && err.kind === "offline";
  return h("div", { class: "state error", role: "alert" }, icon(offline ? "wifi" : "alert"),
    h("h4", null, offline ? "Backend offline" : "Could not load data"), h("p", null, describeError(err)),
    onRetry ? btn("Retry", { ic: "refresh", sm: true, onClick: onRetry }) : null);
}
export const banner = (kind, text, ic = "info") => h("div", { class: `banner ${kind}`, role: kind === "bad" ? "alert" : "status" }, icon(ic), text);

// ---------- toasts & dialogs ----------
let toastHost;
export function toast(text, kind = "ok", ms = 4200) {
  toastHost ||= document.body.appendChild(h("div", { class: "toasts", "aria-live": "polite" }));
  const t = h("div", { class: `toast ${kind}` }, icon(kind === "ok" ? "check" : kind === "bad" ? "alert" : "info"), h("span", null, text));
  toastHost.append(t);
  setTimeout(() => t.remove(), ms);
}

export function modal({ title, body, actions }) {
  return new Promise((resolve) => {
    const dlg = h("dialog", { "aria-label": title });
    const done = (v) => { dlg.close(); dlg.remove(); resolve(v); };
    dlg.append(h("div", { class: "dlg-h" }, title), h("div", { class: "dlg-b" }, body),
      h("div", { class: "dlg-f" }, actions.map((a) => btn(a.label, { kind: a.kind || "", onClick: () => done(a.value) }))));
    dlg.addEventListener("cancel", (e) => { e.preventDefault(); done(undefined); });
    document.body.append(dlg);
    dlg.showModal();
  });
}
export async function confirmAction({ title, message, confirmLabel = "Confirm", danger = false, detail }) {
  const body = [h("p", null, message), detail ? h("div", { class: "code" }, detail) : null];
  return (await modal({ title, body, actions: [{ label: "Cancel", value: false },
    { label: confirmLabel, value: true, kind: danger ? "danger" : "primary" }] })) === true;
}
export function notice(title, paragraphs, command) {
  return modal({ title, body: [paragraphs.map((p) => h("p", null, p)), command ? h("div", { class: "code" }, command) : null],
    actions: [{ label: "Close", value: true, kind: "primary" }] });
}

// Run fn; on a 401 ask for the API key once and retry. Errors are re-thrown
// so callers (e.g. multi-item operations) can report each one separately.
export async function withAuth(fn) {
  try { return await fn(); }
  catch (err) {
    if (err instanceof ApiError && err.kind === "auth" && await askToken()) return fn();
    throw err;
  }
}

// Run a backend write with busy state, auth prompt, and toast feedback.
export async function runAction(button, fn, { success } = {}) {
  if (button) button.disabled = true;
  try {
    const res = await withAuth(fn);
    if (success) toast(typeof success === "function" ? success(res) : success, "ok");
    return res;
  } catch (err) {
    toast(describeError(err), "bad", 7000);
    return null;
  } finally { if (button) button.disabled = false; }
}
async function askToken() {
  const input = h("input", { class: "input", type: "password", autocomplete: "off", spellcheck: "false", placeholder: "API key" });
  const ok = await modal({ title: "API key required",
    body: [h("p", null, "The backend has CLOUDPLAY_API_KEY set. Enter it to continue. It is kept in memory only and cleared when you close or reload this tab."),
      h("div", { class: "field" }, input)],
    actions: [{ label: "Cancel", value: false }, { label: "Use key", value: true, kind: "primary" }] });
  if (ok && input.value) { setToken(input.value); return true; }
  return false;
}
export { hasToken };

// ---------- page lifecycle ----------
// Pages return { el, refresh, destroy }. `loadInto` renders loading/error/ready.
export async function loadInto(host, fetcher, render, { signal } = {}) {
  clear(host).append(loadingState());
  const run = async () => {
    try {
      const data = await fetcher(signal);
      if (signal?.aborted) return;
      clear(host).append(render(data, run));
    } catch (err) {
      if (signal?.aborted || err?.name === "AbortError") return;
      clear(host).append(errorState(err, run));
    }
  };
  await run();
  return run;
}

export function poller(fn, ms) {
  let timer = null, stopped = false;
  const tick = async () => {
    if (stopped) return;
    if (!document.hidden) { try { await fn(); } catch { /* handled in fn */ } }
    if (!stopped && timer !== "paused") timer = setTimeout(tick, ms());
  };
  return {
    start() { stopped = false; clearTimeout(timer); timer = setTimeout(tick, 0); },
    stop() { stopped = true; clearTimeout(timer); },
    running: () => !stopped,
  };
}

export function download(filename, text, type = "application/json") {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const a = h("a", { href: url, download: filename });
  document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
}

// Deterministic cover colour from a name (no external art, no tracking).
export function coverStyle(name) {
  let x = 0; for (const c of String(name)) x = (x * 31 + c.charCodeAt(0)) >>> 0;
  const a = x % 360, b = (a + 48) % 360;
  return `background:linear-gradient(135deg,hsl(${a} 70% 34%),hsl(${b} 75% 22%))`;
}
export const initials = (name) => String(name).split(/[\s_\-.]+/).filter(Boolean).slice(0, 2).map((w) => w[0].toUpperCase()).join("") || "?";

// Persist only harmless per-viewer UI prefs.
export const prefs = {
  get(k, d) { try { const v = localStorage.getItem("cpx." + k); return v === null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem("cpx." + k, JSON.stringify(v)); } catch { /* ignore */ } },
};
