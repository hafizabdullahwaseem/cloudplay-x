import { api } from "../api.js";
import { h, clear, hero, card, btn, badge, stat, rate, pct, bytes, poller, errorState, prefs, download, toast, unavailable, banner, num, duration } from "../ui.js";
import { lineChart } from "../charts.js";
import { createSampler, refreshMs } from "../metrics.js";

const NI = () => badge("Not integrated", "muted");

export default async function mount(host, { signal }) {
  const sampler = createSampler(120);
  const body = h("div", { class: "page" });
  const status = h("span", { class: "hint" });
  let lastErr = null, sys0 = null;

  const select = h("select", { class: "input", style: "width:auto", "aria-label": "Refresh interval", on: { change: (e) => { prefs.set("refreshMs", Number(e.target.value)); poll.stop(); poll.start(); paintStatus(); } } },
    ...[[2000, "2 s"], [5000, "5 s"], [10000, "10 s"], [30000, "30 s"]].map(([v, l]) => h("option", { value: v, selected: v === refreshMs(prefs) }, `Every ${l}`)));

  async function sample() {
    try {
      const sys = await api.system({ signal }); if (signal.aborted) return;
      sys0 = sys; lastErr = null; sampler.add(sys);
    } catch (e) { if (signal.aborted) return; lastErr = e; }
    paint();
  }
  const poll = poller(sample, () => refreshMs(prefs));
  const paintStatus = () => { status.textContent = poll.running() ? `Monitoring • every ${refreshMs(prefs) / 1000}s • samples kept in memory only` : "Monitoring stopped"; };

  function exportReport() {
    const out = { exported_at: new Date().toISOString(), interval_ms: refreshMs(prefs), note: "History covers only this page session. Null means the backend does not measure it.",
      latest: sampler.latest ? { ...sampler.latest, sys: undefined, hist: undefined } : null, history: sampler.hist, host: sys0 ? { cores: sys0.cpu?.cores, loadavg: sys0.loadavg, uptime_s: sys0.host_uptime_seconds } : null };
    download("cloudplay-performance-report.json", JSON.stringify(out, null, 2)); toast("Report exported");
  }

  const toolbar = h("div", { class: "toolbar" },
    btn("Start Monitoring", { ic: "play", kind: "green", onClick: () => { poll.start(); paintStatus(); } }),
    btn("Stop Monitoring", { ic: "stop", kind: "orange", onClick: () => { poll.stop(); paintStatus(); } }),
    btn("Refresh", { ic: "refresh", onClick: sample }), btn("Export Report", { ic: "download", onClick: exportReport }), select, status);

  function paint() {
    const r = sampler.latest; clear(body);
    if (lastErr && !r) return body.append(errorState(lastErr, sample));
    if (!r) return body.append(card("Performance", "pulse", h("p", { class: "muted" }, "Collecting first sample…")));
    const sys = r.sys, H = sampler.hist;
    body.append(lastErr ? banner("warn", "Last refresh failed; showing the previous sample.", "alert") : "",
      h("div", { class: "grid g4" },
        stat("CPU Usage", r.cpu === null ? "—" : pct(r.cpu, 0), { ic: "pulse", sub: r.cpu === null ? "needs a second sample" : `${sys.cpu?.cores ?? "?"} cores • load ${sys.loadavg ? sys.loadavg[0].toFixed(2) : "—"}`, bar: r.cpu ?? 0, barKind: r.cpu > 85 ? "red" : "" }),
        stat("RAM Usage", r.ram === null ? "—" : pct(r.ram, 0), { ic: "chip", sub: sys.memory ? `${bytes(sys.memory.used_bytes)} of ${bytes(sys.memory.total_bytes)}` : "unavailable", bar: r.ram ?? 0, barKind: r.ram > 90 ? "red" : "purple" }),
        stat("Disk Read / Write", r.diskR === null ? "—" : `${rate(r.diskR)} / ${rate(r.diskW)}`, { ic: "database", sub: "physical disks" }),
        stat("Network ↓ / ↑", r.netRx === null ? "—" : `${rate(r.netRx)} / ${rate(r.netTx)}`, { ic: "wifi", sub: "all non-loopback interfaces" })),
      h("div", { class: "grid g2" },
        card("CPU & RAM", "pulse", h("div", null, lineChart([{ name: "CPU", color: "#2f7bff", values: H.cpu }, { name: "RAM", color: "#8b5cf6", values: H.ram }], { unit: (v) => `${v.toFixed(0)}%`, maxHint: 100 }),
          h("div", { class: "legend" }, h("span", null, h("i", { style: "background:#2f7bff" }), "CPU"), h("span", null, h("i", { style: "background:#8b5cf6" }), "RAM")))),
        card("Disk & Network", "swap", h("div", null, lineChart([{ name: "Disk read", color: "#22d3ee", values: H.diskR }, { name: "Disk write", color: "#f59e0b", values: H.diskW },
          { name: "Net down", color: "#22c55e", values: H.netRx }, { name: "Net up", color: "#c084fc", values: H.netTx }], { unit: (v) => rate(v) }),
          h("div", { class: "legend" }, ...[["#22d3ee", "Disk read"], ["#f59e0b", "Disk write"], ["#22c55e", "Net down"], ["#c084fc", "Net up"]].map(([c, l]) => h("span", null, h("i", { style: `background:${c}` }), l)))))),
      card("Not yet measured by the backend", "clock", h("div", { class: "grid g3" },
        ...[["Cache Hit Rate", sys.cache_hit_rate], ["Read Latency", sys.read_latency], ["Active Transfers", sys.active_transfers], ["Active Game Sessions", sys.game_sessions], ["Model Load Activity", sys.model_load]]
          .map(([l, v]) => h("div", { class: "kv-row" }, h("span", { class: "k" }, l), h("span", { class: "v" }, v === null || v === undefined ? NI() : String(v)))))),
      h("p", { class: "notice-small" }, `Host uptime ${duration(sys.host_uptime_seconds)} • history is kept in this tab only and is cleared on reload.`));
  }

  host.append(hero("Performance Monitor", "Real-time CPU, memory, disk and network metrics from the host.", "See everything. Waste nothing.", "pulse"), toolbar, body);
  paintStatus(); poll.start();
  const quick = setTimeout(() => { if (!signal.aborted && poll.running()) sample(); }, 1500); // rates need two samples
  return { destroy: () => { poll.stop(); clearTimeout(quick); } };
}
