import { api, describeError } from "../api.js";
import { h, clear, hero, card, table, btn, badge, bytes, num, pct, ago, progress, loadInto, emptyState, unavailable, notice,
  confirmAction, runAction, withAuth, modal, kv, stat, banner, toast } from "../ui.js";
import { donut } from "../charts.js";

const TYPES = { game: "Gaming Cache", ai_model: "AI Model Cache", ai_agent: "Agent Cache", skill: "Skill Cache" };
const LABEL = { game: "Game", ai_model: "AI Model", ai_agent: "AI Agent", skill: "Skill" };

export default async function mount(host, { signal }) {
  const area = h("div", { class: "page" });
  let rerun, d;
  const unsupported = (t, lines, cmd) => () => notice(t, lines, cmd);

  async function pinDialog() {
    const [g, m, a] = await Promise.all([api.games().catch(() => ({ games: [] })), api.models().catch(() => ({ models: [] })), api.agents().catch(() => ({ agents: [], skills: [] }))]);
    const pools = { game: g.games.map((x) => [x.game_id, x.name]), ai_model: m.models.map((x) => [x.model_id, x.name]),
      ai_agent: a.agents.map((x) => [x.agent_id, x.name]), skill: (a.skills || []).map((x) => [x.skill_id, x.name]) };
    const type = h("select", { class: "input" }, ...Object.keys(pools).map((k) => h("option", { value: k }, LABEL[k])));
    const asset = h("select", { class: "input" });
    const fill = () => { clear(asset).append(...(pools[type.value].length ? pools[type.value].map(([id, n]) => h("option", { value: id }, n)) : [h("option", { value: "" }, "(none registered)")])); };
    type.addEventListener("change", fill); fill();
    const ok = await modal({ title: "Pin to cache", body: [h("p", null, "Downloads the selected item from the cloud into the local cache. The backend refuses the pin, without downloading, if it would exceed the cache budget or the free-disk reserve, or if no valid cloud source is recorded for the item."),
      h("div", { class: "field" }, h("label", null, "Type"), type), h("div", { class: "field" }, h("label", null, "Item"), asset)],
      actions: [{ label: "Cancel", value: false }, { label: "Pin", value: true, kind: "primary" }] });
    if (!ok || !asset.value) return;
    if (await runAction(null, () => api.pin(Number(asset.value), type.value), { success: "Pinned to cache" })) rerun();
  }

  // ---- eviction: always by exact block_id; the UI reports what the backend really did ----
  const describeResult = (r) => r.status === "evicted" ? `Evicted ${r.asset_type} #${r.asset_id} (freed ${bytes(r.freed_bytes || 0)})`
    : r.status === "stale_record_removed" ? "No file was left on disk; the stale cache record was removed" : `Unexpected result: ${r.status}`;

  async function evictEntry(e) {
    if (!e) return;
    if (!e.evictable) return toast(e.eviction_state === "missing"
      ? "The cached file is already gone; nothing to evict" : `Not evictable: ${e.eviction_reason || "outside the cache folder"}`, "warn");
    const ok = await confirmAction({ title: "Evict cached item", danger: true, confirmLabel: "Evict",
      message: "This removes only the local cached copy. The original file on your cloud is never deleted.", detail: `${LABEL[e.asset_type]}: ${e.name}\n${bytes(e.bytes)}\nblock #${e.block_id}` });
    if (!ok) return;
    const r = await runAction(null, () => api.evictBlock(e.block_id), { success: describeResult });
    rerun();   // refresh either way: the backend state may have changed
    return r;
  }

  async function clearSafe() {
    const safe = d.entries.filter((e) => e.evictable);   // confirmed safe by the backend classifier
    if (!safe.length) return toast("No safely evictable entries", "warn");
    const total = safe.reduce((a, e) => a + e.bytes, 0);
    const skipped = d.entries.length - safe.length;
    const ok = await confirmAction({ title: "Clear safe cache", danger: true, confirmLabel: `Evict ${safe.length} item${safe.length > 1 ? "s" : ""}`,
      message: "Removes only the listed local cached copies. Cloud originals are never deleted and nothing outside the cache folder is touched.",
      detail: `${safe.length} entries • ${bytes(total)}\n${skipped} other entr${skipped === 1 ? "y" : "ies"} left untouched (protected or already missing)` });
    if (!ok) return;
    const tally = { evicted: 0, stale: 0, refused: 0, failed: 0, freed: 0 }; const problems = [];
    for (const e of safe) {
      try {
        const r = await withAuth(() => api.evictBlock(e.block_id));
        if (r.status === "evicted") { tally.evicted++; tally.freed += r.freed_bytes || 0; } else tally.stale++;
      } catch (err) {
        if (err.kind === "auth") { problems.push("API key not provided; stopped"); break; }
        (err.status === 409 ? (tally.refused++) : (tally.failed++));
        problems.push(`${e.name}: ${describeError(err)}`);
      }
    }
    const parts = [`Evicted ${tally.evicted} (freed ${bytes(tally.freed)})`];
    if (tally.stale) parts.push(`${tally.stale} stale record(s) removed`);
    if (tally.refused) parts.push(`${tally.refused} refused as protected`);
    if (tally.failed) parts.push(`${tally.failed} failed`);
    const bad = problems.length;
    toast(parts.join(" • "), bad ? "warn" : "ok", bad ? 9000 : 4000);
    if (problems.length) await notice("Some items were not evicted", problems.slice(0, 10));
    rerun();
  }

  const STATE_BADGE = { Verified: "ok", Failed: "bad", Unavailable: "warn" };
  async function verifyEntry(e) {
    const r = await runAction(null, () => api.verifyBlock(e.block_id), {});
    if (r) toast(`${e.name}: ${r.state}${r.reason ? " — " + r.reason : ""}${r.source ? " (" + r.source + ")" : ""}`, r.state === "Verified" ? "ok" : "warn", 6000);
    rerun();
  }
  async function toggleLock(e) {
    if (await runAction(null, () => api.lockBlock(e.block_id, !e.locked), { success: e.locked ? "Unlocked" : "Locked: protected from eviction" })) rerun();
  }

  const toolbar = () => h("div", { class: "toolbar" },
    btn("Set Cache Budget", { ic: "database", kind: "purple", unavailable: true, onClick: unsupported("Set Cache Budget",
      ["The budget is read from the CLOUDPLAY_BUDGET_BYTES environment variable (current source: " + d.budget.source + "). There is no endpoint to change it at runtime yet."], "CLOUDPLAY_BUDGET_BYTES=21474836480 python3 -m src.cli.main serve-api") }),
    btn("Change Cache Directory", { ic: "folder", unavailable: true, onClick: unsupported("Change Cache Directory",
      ["The cache folder is chosen with CLOUDPLAY_CACHE when the server starts. Moving an existing cache is not supported yet."], "CLOUDPLAY_CACHE=/path/to/cache python3 -m src.cli.main serve-api") }),
    btn("Pin", { ic: "download", kind: "green", onClick: pinDialog }),
    btn("Unpin", { ic: "x", kind: "orange", onClick: evictPicker }),
    btn("Clear Safe Cache", { ic: "trash", kind: "danger", onClick: clearSafe }),
    btn("Refresh", { ic: "refresh", onClick: () => rerun() }));

  async function evictPicker() {
    const safe = d.entries.filter((e) => e.evictable);
    if (!safe.length) return toast("No safely evictable entries", "warn");
    const sel = h("select", { class: "input" }, ...safe.map((e) => h("option", { value: e.block_id }, `${LABEL[e.asset_type]}: ${e.name} (${bytes(e.bytes)})`)));
    const ok = await modal({ title: "Unpin (evict one item)", body: [h("p", null, "Choose the exact cached item to remove from the local cache."), h("div", { class: "field" }, h("label", null, "Item"), sel)],
      actions: [{ label: "Cancel", value: false }, { label: "Continue", value: true, kind: "primary" }] });
    if (ok) evictEntry(safe.find((e) => String(e.block_id) === sel.value));
  }

  function physicalCard() {
    const p = d.physical; if (!p) return null;
    const rows = [["Registered (database)", p.registered_bytes, "bytes the database says are cached"], ["Physical (on disk)", p.physical_bytes, "regular files actually present; symlinks never counted"],
      ["Temporary", p.temporary_bytes, "interrupted transfers (.tmp / .partial)"], ["Orphan", p.orphan_bytes, "files no record points at; never deleted automatically"],
      ["Protected (locked)", p.protected_bytes, "locked against eviction"], ["Available disk", p.available_disk_bytes, "free space on the cache disk"]];
    const issues = [];
    if (p.missing_block_ids?.length) issues.push(`${p.missing_block_ids.length} record(s) point at a missing file`);
    if (p.size_mismatches?.length) issues.push(`${p.size_mismatches.length} file(s) differ in size from their record`);
    if (p.symlinks_ignored) issues.push(`${p.symlinks_ignored} symlink(s) ignored`);
    return card("Physical Cache Accounting", "database", h("div", { class: "kv" },
      ...rows.map(([k, v, t]) => h("div", { class: "kv-row", title: t }, h("span", { class: "k" }, k), h("span", { class: "v" }, v == null ? "—" : bytes(v)))),
      ...(issues.length ? [h("div", { class: "muted" }, issues.join(" • "))] : []),
      ...(p.orphans?.length ? [h("div", { class: "muted" }, "Orphans: " + p.orphans.map((o) => `${o.path} (${bytes(o.bytes)})`).join(", "))] : []),
      h("div", { class: "muted" }, "Budget safety uses the larger of Registered and Physical.")));
  }

  function render(data) {
    d = data;
    const used = d.budget.used_bytes, bud = d.budget.bytes, p = bud ? (used / bud) * 100 : 0;
    return h("div", { class: "page" }, toolbar(),
      d.budget.config_errors?.length ? banner("warn", `Cache limits are misconfigured, so pins are refused: ${d.budget.config_errors.join("; ")}`, "alert") : null,
      d.budget.over_budget ? banner("warn", "Cache usage exceeds the budget. Evict items to bring it back under.", "alert") : null,
      h("div", { class: "grid g4" },
        stat("Cache Budget", bytes(bud), { ic: "database", sub: `source: ${d.budget.source} • enforced on pin • free-disk reserve ${bytes(d.budget.min_free_bytes ?? 0)}` }),
        stat("Current Usage", bytes(used), { ic: "database", sub: pct(p, 1) + " of budget", bar: p, barKind: p > 90 ? "red" : "" }),
        stat("Free Disk Space", d.disk ? bytes(d.disk.free_bytes) : "—", { ic: "database", sub: d.disk ? `of ${bytes(d.disk.total_bytes)}` : "unavailable" }),
        stat("Cached Entries", num(d.entries.length), { ic: "cube", sub: `${num(d.entries.filter((e) => e.evictable).length)} safely evictable` })),
      h("div", { class: "grid g-main-side" },
        card("Cache by Type", "database", h("div", { class: "kv" }, ...Object.entries(TYPES).map(([k, l]) => { const t = d.by_type[k] || { bytes: 0, blocks: 0 };
          return h("div", { class: "kv-row" }, h("span", { class: "k" }, l), h("span", { class: "v" }, `${bytes(t.bytes)} • ${num(t.blocks)} block${t.blocks === 1 ? "" : "s"}`)); }))),
        card("Budget", "pulse", h("div", { style: "display:flex;justify-content:center" }, donut(p, { label: "of budget", color: p > 90 ? "#f0526b" : "#2f7bff" })))),
      physicalCard(),
      card("Pinned / Cached Files", "pin", table([
        { label: "Name", render: (e) => h("b", null, e.name) }, { label: "Type", render: (e) => LABEL[e.asset_type] || e.asset_type },
        { label: "Size", render: (e) => bytes(e.bytes) }, { label: "Cached", render: (e) => ago(e.cached_at) },
        { label: "Last used (est.)", render: (e) => h("span", { title: e.access_recorded ? "recorded by the app (pin/verify/touch); game reads are not observable without FUSE" : "no use recorded; showing cached time" }, ago(e.last_accessed_at)) },
        { label: "Integrity", render: (e) => badge(e.verify_state, STATE_BADGE[e.verify_state] || "info") },
        { label: "File on disk", render: (e) => e.file_present === null ? "—" : e.file_present ? badge("Present", "ok") : badge("Missing", "bad") },
        { label: "Eviction", render: (e) => e.locked ? badge("Locked", "info") : e.eviction_state === "safe" ? badge("Safe", "ok") : e.eviction_state === "missing" ? badge("Stale (file gone)", "warn") : h("span", { title: e.eviction_reason || "" }, badge("Protected", "warn")) },
        { label: "", cls: "right", render: (e) => h("span", { class: "row-actions" }, btn("Verify", { sm: true, onClick: () => verifyEntry(e) }),
          btn(e.locked ? "Unlock" : "Lock", { sm: true, onClick: () => toggleLock(e) }), btn("Evict", { sm: true, kind: "danger", disabled: !e.evictable, onClick: () => evictEntry(e) })) }], d.entries,
        { empty: emptyState("Nothing cached yet", "Pin a game, model or agent to make it available locally.", "database") })),
      card("LRU Candidates", "clock", table([
        { label: "Next to evict", render: (e) => h("b", null, e.name) }, { label: "Type", render: (e) => LABEL[e.asset_type] || e.asset_type },
        { label: "Size", render: (e) => bytes(e.bytes) }, { label: "Last used (est.)", render: (e) => ago(e.last_accessed_at) },
        { label: "", cls: "right", render: (e) => btn("Evict", { sm: true, kind: "danger", disabled: !e.evictable, onClick: () => evictEntry(e) }) }], d.lru_candidates,
        { empty: emptyState("No candidates", "Nothing in the cache can be safely evicted.", "clock") })),
      card("Cache History", "clock", d.history === null ? unavailable("Cache history not integrated", "GET /api/cache → history is null: pin/evict events are not logged") : h("div")));
  }

  host.append(hero("Smart Cache", "Intelligent local caching with a strict, transparent eviction policy.", "Fast where it matters.", "database"), area);
  rerun = await loadInto(area, (s) => api.cache({ signal: s }), render, { signal });
}
