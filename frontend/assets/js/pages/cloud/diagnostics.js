// Connection Diagnostics (collapsible).
import { api } from "../../api.js";
import { h, btn, badge, card, kv, loadInto, banner } from "../../ui.js";

const yn = (v, good = true) => (v === null || v === undefined ? badge("Unknown", "muted") : v ? badge("Yes", good ? "ok" : "warn") : badge("No", good ? "bad" : "ok"));

export function diagnosticsCard(ctx) {
  const host = h("div");
  let rerun;
  const render = (d) => {
    const r = d.rclone || {}, f = d.fuse || {}, a = d.auth_port || {}, s = d.supervisor || {};
    return h("div", { class: "stack" },
      h("div", { class: "grid g2" },
        h("div", null, h("h4", { class: "sect" }, "rclone"), kv([["Installed", yn(r.installed)], ["Version", h("span", { class: "mono" }, r.version || "—")], ["Config file", h("span", { class: "mono ellipsis", title: r.config_file || "" }, r.config_file || "—")],
          ["Permissions private (0600)", yn(r.config_permissions_ok)], ["Config encrypted", yn(r.config_encrypted, false)]])),
        h("div", null, h("h4", { class: "sect" }, "Mounting"), kv([["FUSE3 ready", yn(f.ok)], ["Detail", f.message || "—"], ["Sign-in port " + (a.port ?? ""), a.free === undefined ? badge("Unknown", "muted") : a.free ? badge("Free", "ok") : badge("In use", "warn")],
          ["Supervisor", s.running ? badge("Running", "ok") : badge("Idle", "muted")], ["Managed mounts", String(s.managed_mounts ?? 0)]]))),
      (f.details || []).length ? h("ul", { class: "plain" }, f.details.map((x) => h("li", null, x))) : null,
      h("h4", { class: "sect" }, "Problems"),
      (d.problems || []).length ? h("div", { class: "stack" }, d.problems.map((p) => banner(p.severity === "error" ? "bad" : "warn", p.message, "alert"))) : banner("ok", "No problems detected.", "check"),
      h("h4", { class: "sect" }, "Recent events"),
      (d.events || []).length ? h("div", { class: "code events" }, d.events.map((e) => `${e.at}  ${String(e.level).toUpperCase()}  ${e.message}`).join("\n")) : h("p", { class: "muted" }, "No events recorded yet."));
  };
  const body = h("details", { class: "diag" }, h("summary", null, "Show diagnostics"), host);
  let loaded = false;
  const load = () => { loaded = true; return loadInto(host, (s) => api.diagnostics({ signal: s }), render, { signal: ctx.signal }).then((r) => { rerun = r; }); };
  body.addEventListener("toggle", () => { if (body.open && !loaded) load(); });
  const refreshB = btn("Refresh", { ic: "refresh", sm: true, onClick: () => { body.open = true; if (rerun) rerun(); else load(); } });
  return card("Connection Diagnostics", "pulse", body, refreshB);
}
