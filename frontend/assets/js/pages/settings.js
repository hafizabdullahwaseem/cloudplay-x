import { api } from "../api.js";
import { h, clear, hero, card, btn, badge, kv, bytes, loadInto, notice, toast, prefs, banner } from "../ui.js";

const CATS = ["General", "Cloud Providers", "Storage", "Cache", "Gaming", "AI Runtime", "Models", "Agents", "Network", "Security", "Startup"];
const ENV = (name, text) => h("div", { class: "field" }, h("label", null, text), h("div", { class: "code" }, name));

export default async function mount(host, { signal }) {
  const area = h("div", { class: "page" });
  let cat = "General", server = null;
  const draft = { refreshMs: prefs.get("refreshMs", 5000), gamesView: prefs.get("gamesView", "grid") };

  const save = () => { prefs.set("refreshMs", Number(draft.refreshMs)); prefs.set("gamesView", draft.gamesView); toast("Interface preferences saved in this browser"); };
  const reset = () => { draft.refreshMs = 5000; draft.gamesView = "grid"; save(); paint(); };

  const toolbar = () => h("div", { class: "toolbar" },
    btn("Save", { ic: "check", kind: "primary", onClick: save }), btn("Apply Changes", { ic: "check", onClick: save }),
    btn("Reset to Defaults", { ic: "refresh", kind: "orange", onClick: reset }),
    btn("Browse Directories", { ic: "folder", unavailable: true, onClick: () => notice("Browse Directories", ["A web page cannot browse the server's folders, and the backend has no directory-listing endpoint. Type the path in the environment variable instead."]) }));

  const readonly = (rows) => h("div", null, banner("info", "These values come from the running backend and are changed with environment variables or the CLI, not from this page."), kv(rows));

  function body() {
    const s = server;
    switch (cat) {
      case "General": return h("div", null,
        h("div", { class: "field" }, h("label", null, "Refresh interval for live pages"),
          h("select", { class: "input", style: "max-width:240px", on: { change: (e) => { draft.refreshMs = Number(e.target.value); } } },
            ...[2000, 5000, 10000, 30000].map((v) => h("option", { value: v, selected: Number(draft.refreshMs) === v }, `${v / 1000} seconds`))),
          h("span", { class: "help" }, "Applies to Dashboard and Performance Monitor. Kept in this browser only.")),
        readonly([["Version", s.app.version], ["API uptime", `${Math.round(s.api.uptime_seconds / 60)} min`]]));
      case "Gaming": return h("div", { class: "field" }, h("label", null, "Default Game Library view"),
        h("select", { class: "input", style: "max-width:240px", on: { change: (e) => { draft.gamesView = e.target.value; } } },
          ...[["grid", "Grid"], ["list", "List"]].map(([v, l]) => h("option", { value: v, selected: draft.gamesView === v }, l))));
      case "Cloud Providers": return h("div", null, readonly([["rclone installed", s.rclone.installed ? badge("Yes", "ok") : badge("No", "bad")], ["rclone version", s.rclone.version || "—"], ["Configured remotes", s.rclone.remotes.join(", ") || "none"]]),
        h("p", { class: "muted", style: "margin-top:12px" }, "Provider credentials are managed by rclone and are never shown or stored by this app."));
      case "Storage": return readonly([["Database", h("span", { class: "mono" }, s.sqlite.path || "—")], ["Schema version", s.sqlite.schema_version ?? "—"]]);
      case "Cache": return h("div", null, readonly([["Cache directory", h("span", { class: "mono" }, s.cache_dir.path)], ["Writable", s.cache_dir.writable ? badge("Yes", "ok") : badge("No", "bad")]]),
        ENV("CLOUDPLAY_CACHE=/path/to/cache", "Cache directory"), ENV("CLOUDPLAY_BUDGET_BYTES=21474836480", "Cache budget (bytes)"));
      case "Network": return h("div", null, readonly([["Bind address", "loopback only (127.0.0.1) by default"]]), ENV("python3 -m src.cli.main serve-api --host 127.0.0.1 --port 8000", "Start the API"));
      case "Security": return h("div", null, readonly([["Cross-origin requests", badge("Refused", "ok")], ["Remote Host headers", badge("Refused", "ok")], ["Secrets in UI", badge("Never displayed", "ok")]]),
        ENV("CLOUDPLAY_API_KEY=<set in your shell, never in this UI>", "Require a Bearer token for write actions"));
      default: return h("div", null, banner("info", `${cat} settings have no backend storage yet, so nothing is editable here and no value is invented.`),
        h("p", { class: "muted" }, "See docs/FRONTEND_API_MAPPING.md → Settings for the proposed GET/PUT /api/settings."));
    }
  }
  const content = h("div");
  function paint() { clear(content).append(card(cat, "settings", body())); nav.querySelectorAll("button").forEach((b) => b.classList.toggle("active", b.textContent === cat)); }
  const nav = h("div", { class: "settings-nav", role: "tablist" }, ...CATS.map((c) => h("button", { type: "button", role: "tab", on: { click: () => { cat = c; paint(); } } }, c)));

  host.append(hero("Settings", "Configure CLOUDPLAY X. Only settings that really exist are editable.", "Your rules.", "settings"), area);
  area.append(toolbar());
  const layout = h("div", { class: "settings-layout" }, nav, content); const wrap = h("div"); area.append(wrap);
  await loadInto(wrap, (s) => api.health({ signal: s }), (hl) => { server = hl; queueMicrotask(paint); return layout; }, { signal });
}
