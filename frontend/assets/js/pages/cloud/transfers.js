// Transfer Activity. Polls every 2 s ONLY while a transfer is queued/running and the page is visible.
import { api } from "../../api.js";
import { h, btn, badge, card, bytes, rate, ago, clear, emptyState, progress, errorState } from "../../ui.js";
import { act } from "./dialog.js";
import { anyActive, transferPercent, transferLabel, canCancel, canRetry } from "./logic.js";

const KIND = { queued: "muted", running: "info", succeeded: "ok", failed: "bad", cancelled: "warn" };
const POLL_MS = 2000;

// ctx: { signal }. Returns { el, refresh, destroy }.
export function transfersCard(ctx) {
  const host = h("div");
  let timer = null, alive = true, list = [], err = null, loaded = false;
  const stop = () => { clearTimeout(timer); timer = null; };
  const schedule = () => { stop(); if (alive && anyActive(list) && !document.hidden) timer = setTimeout(refresh, POLL_MS); };
  async function refresh() {
    stop();
    try { const d = await api.transfers(50, { signal: ctx.signal }); list = d.transfers; err = null; }
    catch (e) { if (!alive || (e && e.name === "AbortError")) return; err = e; }
    loaded = true;
    if (!alive) return;
    paint(); schedule();
  }
  const onVis = () => { if (!document.hidden && !timer && anyActive(list)) refresh(); };
  document.addEventListener("visibilitychange", onVis);

  function row(t) {
    const pct = transferPercent(t);
    const bar = t.status === "running" || t.status === "queued"
      ? (pct !== null ? progress(pct) : h("div", { class: "progress indeterminate", role: "progressbar", "aria-label": "Progress unknown" }, h("i")))
      : null;
    const acts = h("div", { class: "row-actions" });
    if (canCancel(t)) { const b = btn("Cancel", { sm: true, onClick: async () => { if (await act(b, () => api.cancelTransfer(t.transfer_id))) refresh(); } }); acts.append(b); }
    if (canRetry(t)) { const b = btn("Retry", { sm: true, ic: "refresh", onClick: async () => { if (await act(b, () => api.retryTransfer(t.transfer_id), { success: "Retry queued" })) refresh(); } }); acts.append(b); }
    const sizeTxt = t.bytes_done != null ? `${bytes(t.bytes_done)}${t.bytes_total != null ? ` / ${bytes(t.bytes_total)}` : ""}` : "";
    return h("div", { class: "transfer" },
      h("div", { class: "t-main" }, h("b", { class: "mono ellipsis", title: t.remote_path }, t.remote_path || "(root)"), badge(transferLabel(t), KIND[t.status] || "muted"),
        t.is_dir ? badge("Folder", "muted") : null, t.retry_of ? badge("Retry", "muted") : null),
      bar,
      h("div", { class: "t-meta" }, h("span", null, sizeTxt), t.speed_bps ? h("span", null, rate(t.speed_bps)) : null,
        pct !== null ? h("span", null, `${pct.toFixed(0)}%`) : (t.status === "running" ? h("span", { class: "faint" }, "progress unknown") : null),
        t.files_done != null ? h("span", null, `${t.files_done} file${t.files_done === 1 ? "" : "s"}`) : null,
        h("span", { class: "faint" }, t.finished_at ? ago(t.finished_at) : t.started_at ? `started ${ago(t.started_at)}` : ago(t.created_at)),
        h("span", { class: "faint", title: t.dest_display }, t.dest_display ? `→ ${t.dest_display}` : "")),
      t.error ? h("div", { class: "err" }, t.error) : null, acts);
  }
  function paint() {
    clear(host);
    if (err) return host.append(errorState(err, refresh));
    if (!loaded) return host.append(h("div", { class: "skeleton", style: "width:60%;margin:12px 0" }));
    if (!list.length) return host.append(emptyState("No transfers yet", "Select files in the Cloud File Browser and choose “Copy to local cache”.", "swap"));
    host.append(h("div", { class: "transfer-list" }, list.map(row)),
      h("p", { class: "help" }, "Cancel and Retry are available. Pause is not available in this version: rclone cannot suspend a copy safely."));
  }
  const el = card("Transfer Activity", "swap", host, btn("Refresh", { ic: "refresh", sm: true, onClick: refresh }));
  paint(); refresh();
  return { el, refresh, destroy() { alive = false; stop(); document.removeEventListener("visibilitychange", onVis); } };
}
