import { api } from "../api.js";
import { icon } from "../icons.js";
import { h, clear, hero, stat, card, kv, bytes, rate, pct, num, ago, btn, badge, progress, poller, unavailable,
  loadingState, errorState, banner, prefs } from "../ui.js";
import { donut, lineChart } from "../charts.js";
import { createSampler, refreshMs } from "../metrics.js";

export default async function mount(host, { signal }) {
  const sampler = createSampler();
  const body = h("div", { class: "page", style: "gap:16px" });
  host.append(hero(h("span", null, "Welcome to CLOUDPLAY ", h("b", null, "X")),
    "Your all-in-one platform for Games, AI and Intelligent Storage.", "Store Smarter. Play Better. Create More.", "cloud"), body);
  body.append(loadingState());

  async function refresh() {
    try {
      const [d, sys, hl] = await Promise.all([api.dashboard({ signal }), api.system({ signal }), api.health({ signal }).catch(() => null)]);
      if (signal.aborted) return;
      const r = sampler.add(sys);
      clear(body).append(...render(d, r, hl));
    } catch (err) {
      if (signal.aborted) return;
      clear(body).append(errorState(err, refresh));
    }
  }
  const poll = poller(refresh, () => refreshMs(prefs));
  poll.start();
  // Rates need two samples: take a quick second one so the chart fills in sooner.
  const quick = setTimeout(() => { if (!signal.aborted) refresh(); }, 1500);
  return { destroy: () => { poll.stop(); clearTimeout(quick); } };
}

function render(d, r, hl) {
  const budget = d.budget_bytes || 0;
  const cachePct = budget ? (d.cache.used_bytes / budget) * 100 : null;
  const disk = d.disk;
  const freePct = disk ? (disk.free_bytes / disk.total_bytes) * 100 : null;
  const live = d.cloud.drives_mounted_live;
  const probs = hl ? Object.values(hl.problems).flat() : [];
  const errs = probs.filter((p) => p.severity === "error").length;

  const stats = h("div", { class: "grid g4" },
    stat("Cloud Accounts", num(d.cloud.accounts), { ic: "cloud",
      sub: d.cloud.accounts ? "Configured" : "None connected", subKind: d.cloud.accounts ? "ok" : "warn" }),
    stat("Mounted Drives", live === null ? "—" : num(live), { ic: "database",
      sub: `${num(d.cloud.drives)} registered`, subKind: live ? "ok" : "" }),
    stat("Local Cache Usage", cachePct === null ? "—" : pct(cachePct, 1), { ic: "database",
      sub: `${bytes(d.cache.used_bytes)} of ${bytes(budget)} budget`, bar: cachePct ?? 0, barKind: cachePct > 90 ? "red" : "" }),
    stat("Free Disk Space", disk ? bytes(disk.free_bytes) : "—", { ic: "database",
      sub: disk ? `${pct(freePct)} of ${bytes(disk.total_bytes)}` : "Unavailable", bar: freePct ?? 0, barKind: freePct < 10 ? "red" : "green" }));

  const storage = card("Storage Overview", "database", h("div", { class: "donut-wrap" },
    donut(cachePct ?? 0, { label: "Cache Used" }),
    h("div", { class: "legend" },
      h("div", null, h("span", null, h("i", { style: "background:#2f7bff" }), "Cached"), h("b", null, bytes(d.cache.used_bytes))),
      h("div", null, h("span", null, h("i", { style: "background:#8d9dc6" }), "Budget left"), h("b", null, bytes(Math.max(0, budget - d.cache.used_bytes)))),
      h("div", null, h("span", null, h("i", { style: "background:#22c55e" }), "Cached blocks"), h("b", null, num(d.cache.blocks))))));

  const haveRate = r.diskR !== null;
  const activity = card("System Activity", "pulse", haveRate ? h("div", null,
    lineChart([{ name: "Disk read", color: "#2f7bff", values: sampler_hist(r, "diskR") },
      { name: "Disk write", color: "#8b5cf6", values: sampler_hist(r, "diskW") }], { unit: (v) => rate(v) }),
    h("div", { class: "legend" }, h("span", null, h("i", { style: "background:#2f7bff" }), "Read"), h("span", null, h("i", { style: "background:#8b5cf6" }), "Write"),
      h("span", { class: "faint" }, "since this page was opened"))) : h("p", { class: "muted" }, "Collecting samples…"));

  const quick = card("Quick Actions", "bolt", h("div", { class: "quick" },
    ...[["Open Cloud Storage", "cloud", "cloud"], ["Open Game Library", "gamepad", "games"], ["Open AI Workspace", "bot", "ai"], ["Open Models", "brain", "models"]]
      .map(([t, ic, to]) => h("a", { class: "btn", href: `#/${to}` }, icon(ic), t))));

  const resources = card("Active Resources", "cube", kv([
    ["Cached Games", num(d.cached.games), "gamepad"], ["Cached AI Models", num(d.cached.models), "brain"],
    ["Active AI Agents", num(d.active_agents), "bot"], ["Catalogued Skills", num(d.storage.skills), "folder"]]));

  const rx = r.netRx, tx = r.netTx;
  const status = card("Current Status", "check", kv([
    ["Network Speed", rx === null ? "—" : h("span", null, `↓ ${rate(rx)}  ↑ ${rate(tx)}`)],
    ["Cache Hit Rate", d.cache_hit_rate === null ? badge("Not integrated", "muted") : pct(d.cache_hit_rate * 100)],
    ["Active Tasks", d.background_tasks === null ? badge("Not integrated", "muted") : num(d.background_tasks)],
    ["System Health", hl ? (errs ? badge(`${errs} error${errs > 1 ? "s" : ""}`, "bad") : probs.length ? badge(`${probs.length} warning${probs.length > 1 ? "s" : ""}`, "warn") : badge("Healthy", "ok")) : "—"]]));

  const recent = card("Recent Activity", "clock", d.recent_activity.length
    ? h("ul", { class: "activity" }, d.recent_activity.map((e) => h("li", null,
      h("span", { class: `dot ${e.kind === "cache" ? "ok" : "info"}` }), h("span", { class: "ellipsis" }, e.text), h("span", { class: "when" }, ago(e.at)))))
    : h("p", { class: "muted" }, "No recorded activity yet."),
    h("a", { href: "#/diagnostics", class: "hint" }, "View All →"));

  return [probs.length && errs ? banner("warn", `${errs} issue(s) need attention — open Diagnostics for details.`, "alert") : null, stats,
    h("div", { class: "grid", style: "grid-template-columns:minmax(0,.8fr) minmax(0,1.3fr) minmax(0,.9fr)" }, storage, activity, quick),
    h("div", { class: "grid g3" }, resources, status, recent)].filter(Boolean);
}
function sampler_hist(r, key) {
  // Dashboard keeps a module-level history via the sampler closure on r.hist.
  return r.hist ? r.hist[key] : [];
}
