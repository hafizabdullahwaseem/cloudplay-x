import { api } from "../api.js";
import { h, clear, hero, card, btn, badge, kv, bytes, duration, loadInto, emptyState, download, toast, banner, num } from "../ui.js";

const redact = (t) => String(t).replace(/(bearer\s+)[^\s"']+/gi, "$1[REDACTED]")
  .replace(/((?:token|secret|password|passwd|api[_-]?key|authorization)\s*[=:]\s*)[^\s"',;]+/gi, "$1[REDACTED]");
const GROUPS = [["cache", "Cache Errors"], ["cloud", "Cloud Connection Errors"], ["models", "Model Integrity Errors"], ["agents", "Agent Dependency Errors"]];
const yn = (ok, yes = "OK", no = "Problem") => ok ? badge(yes, "ok") : badge(no, "bad");

export default async function mount(host, { signal }) {
  const area = h("div", { class: "page" });
  let rerun, logs = [], health = null, logBox;

  async function exportReport() {
    if (!health) return;
    const report = { exported_at: new Date().toISOString(), note: "Sanitized: secrets redacted and home directory replaced with ~.", health, logs };
    download("cloudplay-diagnostics.json", redact(JSON.stringify(report, null, 2))); toast("Sanitized report exported");
  }
  const toolbar = () => h("div", { class: "toolbar" },
    btn("Run Health Check", { ic: "stethoscope", kind: "primary", onClick: () => rerun() }), btn("Refresh", { ic: "refresh", onClick: () => rerun() }),
    btn("Open Logs", { ic: "file", onClick: () => { logBox?.scrollIntoView({ behavior: "smooth", block: "center" }); logBox?.focus(); } }),
    btn("Export Sanitized Report", { ic: "download", onClick: exportReport }));

  function render([hl, lg]) {
    health = hl; logs = lg.lines.map(redact);
    const all = Object.values(hl.problems).flat(); const errs = all.filter((p) => p.severity === "error").length;
    logBox = h("pre", { class: "logbox", tabindex: "0", "aria-label": "Application logs" }, logs.length ? logs.join("\n") : "No log lines yet.");
    queueMicrotask(() => { logBox.scrollTop = logBox.scrollHeight; });
    return h("div", { class: "page" }, toolbar(),
      all.length ? banner(errs ? "bad" : "warn", `${errs} error(s), ${all.length - errs} warning(s) found.`, "alert") : banner("info", "All checks passed.", "info"),
      h("div", { class: "grid g3" },
        card("Application", "dashboard", kv([["Application", yn(hl.app.ok, "Running")], ["Version", hl.app.version]])),
        card("API", "link", kv([["API", yn(hl.api.ok, "Responding")], ["Uptime", duration(hl.api.uptime_seconds)]])),
        card("SQLite", "database", kv([["Integrity", yn(hl.sqlite.ok, "ok")], ["Schema version", hl.sqlite.schema_version ?? "—"], ["Size", hl.sqlite.size_bytes ? bytes(hl.sqlite.size_bytes) : "—"]])),
        card("rclone", "cloud", kv([["Installed", yn(hl.rclone.installed, "Yes", "Not installed")], ["Version", h("span", { class: "mono" }, hl.rclone.version || "—")], ["Remotes", num(hl.rclone.remotes.length)]])),
        card("FUSE3", "folder", kv([["fusermount3", yn(hl.fuse3.fusermount3, "Found", "Missing")], ["/dev/fuse", yn(hl.fuse3.dev_fuse, "Present", "Missing")]])),
        card("Cache directory", "database", kv([["Exists", yn(hl.cache_dir.exists)], ["Writable", yn(hl.cache_dir.writable)], ["Path", h("span", { class: "mono ellipsis" }, hl.cache_dir.path)]]))),
      h("div", { class: "grid g2" }, ...GROUPS.map(([k, label]) => card(label, "alert", hl.problems[k].length
        ? h("ul", { class: "list-plain" }, hl.problems[k].map((p) => h("li", null, badge(p.severity, p.severity === "error" ? "bad" : "warn"), " ", redact(p.message))))
        : h("p", { class: "muted" }, "None found.")))),
      card("Application Logs", "file", logBox, h("span", { class: "hint" }, "redacted • last 300 lines")));
  }
  host.append(hero("Diagnostics", "Verify every dependency and see what needs attention.", "Know your system.", "stethoscope"), area);
  rerun = await loadInto(area, (s) => Promise.all([api.health({ signal: s }), api.logs({ signal: s })]), render, { signal });
}
