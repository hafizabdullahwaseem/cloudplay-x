// App shell: hash router, sidebar, top status bar. Pages live in ./pages/.
import { api, onConnectivity, isOnline, ApiError, setShutdownToken, canQuit } from "./api.js";
import { icon } from "./icons.js";
import { h, clear, poller, errorState, confirmAction, toast, btn } from "./ui.js";

// Browser mode: the launcher passes a one-time shutdown token in the URL
// fragment (#cpx=...). Take it into memory and remove it from the address bar
// before the router sees it.
(function takeLaunchToken() {
  const m = /(?:^|[#&])cpx=([A-Za-z0-9_-]{16,128})/.exec(location.hash);
  if (!m) return;
  setShutdownToken(m[1]);
  history.replaceState(null, "", location.pathname + location.search + "#/dashboard");
})();

const PAGES = [
  { id: "dashboard", label: "Dashboard", icon: "dashboard" },
  { id: "cloud", label: "Cloud Storage", icon: "cloud" },
  { id: "games", label: "Game Library", icon: "gamepad" },
  { id: "ai", label: "AI Workspace", icon: "bot" },
  { id: "models", label: "Model Library", icon: "brain" },
  { id: "cache", label: "Smart Cache", icon: "database" },
  { id: "engine", label: "Intelligent Engine", icon: "bolt" },
  { id: "monitor", label: "Performance Monitor", icon: "pulse" },
  { id: "settings", label: "Settings", icon: "settings" },
  { id: "diagnostics", label: "Diagnostics", icon: "stethoscope" },
];
const byId = Object.fromEntries(PAGES.map((p) => [p.id, p]));

const sidebar = document.getElementById("sidebar");
const topbar = document.getElementById("topbar");
const main = document.getElementById("main");

// ---------- sidebar ----------
const navLinks = new Map();
for (const p of PAGES) {
  const a = h("a", { class: "nav-item", href: `#/${p.id}` }, icon(p.icon), h("span", null, p.label));
  navLinks.set(p.id, a);
  sidebar.append(a);
}
sidebar.append(h("div", { class: "side-promo" }, h("b", null, "Your Cloud. Your Power."), h("span", null, "Play • Run • Create")));

// ---------- top bar ----------
const dot = h("span", { class: "dot" });
const statusText = h("span", null, "Connecting…");
const ver = h("span", { class: "hide-sm" }, "");
const bellCount = h("span", { class: "count hidden" }, "0");
const bell = h("a", { class: "bell", href: "#/diagnostics", title: "Open Diagnostics", "aria-label": "Open Diagnostics" }, icon("bell"), bellCount);
async function quitApp() {
  const ok = await confirmAction({ title: "Quit CLOUDPLAY X", danger: true, confirmLabel: "Quit",
    message: "This stops the local CLOUDPLAY X service started for this browser tab. Your data and cache are kept." });
  if (!ok) return;
  try { await api.quit(); } catch (err) { return toast(`Could not quit: ${err.message}`, "bad", 7000); }
  healthPoll.stop();
  clear(document.body).append(h("div", { class: "page", style: "padding:48px;text-align:center" },
    h("h2", null, "CLOUDPLAY X has stopped"), h("p", { class: "muted" }, "You can close this tab. Start it again from the applications menu.")));
}
const quitBtn = canQuit() ? btn("Quit", { sm: true, kind: "danger", onClick: quitApp, title: "Stop the local CLOUDPLAY X service" }) : null;

topbar.append(
  h("div", { class: "brand" }, h("img", { src: "assets/img/logo.svg", alt: "" }),
    h("div", null, h("h1", null, "CLOUDPLAY ", h("b", null, "X")), h("p", null, "Intelligent Cloud Storage & Cache Platform"))),
  h("div", { class: "top-spacer" }),
  h("div", { class: "top-meta" }, h("span", { class: "status-chip", role: "status" }, dot, statusText), h("span", { class: "vsep" }), ver, h("span", { class: "vsep" }), bell, quitBtn));

function paintStatus(state, text) {
  dot.className = `dot ${state}`;
  statusText.textContent = text;
}
async function pollHealth() {
  try {
    const hl = await api.health();
    const probs = Object.values(hl.problems).flat();
    const errors = probs.filter((p) => p.severity === "error").length;
    ver.textContent = `v${hl.app?.version ?? "?"}`;
    paintStatus(errors ? "warn" : "ok", errors ? "Online — attention needed" : "System Online");
    bellCount.textContent = String(probs.length);
    bellCount.classList.toggle("hidden", probs.length === 0);
  } catch {
    paintStatus("bad", "Backend Offline");
  }
}
const healthPoll = poller(pollHealth, () => 15000);
onConnectivity((up) => { if (up) pollHealth(); else paintStatus("bad", "Backend Offline"); });

// ---------- page modules ----------
// A failed dynamic import is cached by the browser for that exact URL, so a
// page whose module could not be fetched (backend briefly down) would stay
// broken until reload. Retrying with a unique query string gets a fresh fetch.
const loaded = new Map();
async function loadPage(id) {
  if (loaded.has(id)) return loaded.get(id);
  let mod;
  try { mod = await import(`./pages/${id}.js`); }
  catch { mod = await import(`./pages/${id}.js?retry=${Date.now()}`); }
  loaded.set(id, mod);
  return mod;
}
// Preload the remaining pages while the backend is reachable so navigation
// keeps working if it drops later. Errors are ignored (route() will retry).
function preloadPages() {
  const idle = window.requestIdleCallback || ((fn) => setTimeout(fn, 300));
  idle(() => PAGES.forEach((p) => loadPage(p.id).catch(() => {})));
}

// ---------- router ----------
let current = null; // { destroy }
let navToken = 0;

async function route() {
  const id = (location.hash.replace(/^#\/?/, "") || "dashboard").split("?")[0];
  const page = byId[id] || byId.dashboard;
  const token = ++navToken;
  if (current?.destroy) { try { current.destroy(); } catch { /* ignore */ } }
  current = null;
  for (const [pid, a] of navLinks) {
    a.classList.toggle("active", pid === page.id);
    if (pid === page.id) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  }
  document.title = `${page.label} — CLOUDPLAY X`;
  const host = clear(main);
  const ctrl = new AbortController();
  const wrap = h("div", { class: "page" });
  host.append(wrap);
  try {
    const mod = await loadPage(page.id);
    if (token !== navToken) return;
    const inst = (await mod.default(wrap, { signal: ctrl.signal })) || {};
    if (token !== navToken) { inst.destroy?.(); return; }
    current = { destroy: () => { ctrl.abort(); inst.destroy?.(); } };
  } catch (err) {
    if (token !== navToken) return;
    // A page module that cannot be fetched means the backend/static server is unreachable.
    const fetchFail = err instanceof TypeError && /dynamically imported|Failed to fetch/i.test(err.message);
    clear(wrap).append(errorState(fetchFail ? new ApiError("offline", "Cannot load this page") : err, route));
  }
  main.scrollTop = 0;
  main.focus({ preventScroll: true });
}

window.addEventListener("hashchange", route);
document.addEventListener("visibilitychange", () => { if (!document.hidden) pollHealth(); });
healthPoll.start();
// A hidden tab does not poll; in browser mode send a tiny keep-alive so the
// idle timeout only fires after the tab is really gone.
if (canQuit()) setInterval(() => { if (document.hidden) api.ping().catch(() => {}); }, 120000);
route().then(preloadPages);
if (!isOnline()) paintStatus("bad", "Backend Offline");
