import { api } from "../api.js";
import { h, clear, hero, card, btn, badge, statusBadge, bytes, num, pct, loadInto, emptyState, notice, confirmAction,
  runAction, modal, coverStyle, initials, kv, prefs, toast } from "../ui.js";
import { icon } from "../icons.js";

const NOT_TRACKED = () => badge("Not tracked", "muted");

export default async function mount(host, { signal }) {
  const area = h("div", { class: "page" });
  let rerun, games = [], selectedId = null;
  const f = { q: "", status: "all", sort: "name", view: prefs.get("gamesView", "grid") };

  const unsupported = (t, lines, cmd) => () => notice(t, lines, cmd);
  const selected = () => games.find((g) => g.game_id === selectedId) || null;

  async function addGame() {
    const fields = { name: h("input", { class: "input", maxlength: 200, required: true }),
      cloud_path: h("input", { class: "input", placeholder: "gdrive:/Games/MyGame", maxlength: 500 }),
      executable: h("input", { class: "input", placeholder: "optional", maxlength: 500 }),
      steam: h("input", { class: "input", inputmode: "numeric", placeholder: "optional" }) };
    const err = h("div", { class: "err" });
    const row = (label, el, help) => h("div", { class: "field" }, h("label", null, label), el, help ? h("span", { class: "help" }, help) : null);
    const res = await modal({ title: "Add Game (from cloud)",
      body: [h("p", null, "Registers a game that already exists on a cloud remote. Nothing is downloaded and nothing is executed."),
        row("Game name", fields.name), row("Cloud path", fields.cloud_path, "rclone path, e.g. remote:/Games/Name"),
        row("Executable (optional)", fields.executable), row("Steam App ID (optional)", fields.steam), err],
      actions: [{ label: "Cancel", value: false }, { label: "Add game", value: true, kind: "primary" }] });
    if (!res) return;
    const steam = fields.steam.value.trim();
    const payload = { name: fields.name.value.trim(), cloud_path: fields.cloud_path.value.trim() };
    if (fields.executable.value.trim()) payload.executable = fields.executable.value.trim();
    if (steam) { if (!/^\d+$/.test(steam)) return toast("Steam App ID must be a number", "bad"); payload.steam_app_id = Number(steam); }
    if (await runAction(null, () => api.addGame(payload), { success: "Game added to library" })) rerun();
  }

  async function pin(g) {
    const ok = await confirmAction({ title: "Pin to cache", confirmLabel: "Pin & download",
      message: `Download “${g.name}” from the cloud into the local cache? This may use significant disk space and bandwidth.`,
      detail: `source: ${g.cloud_path || "(none)"}${g.size_bytes ? `\nsize: ${bytes(g.size_bytes)}` : ""}` });
    if (!ok) return;
    if (await runAction(null, () => api.pin(g.game_id, "game"), { success: `Pinned “${g.name}” to cache` })) rerun();
  }

  const toolbar = () => h("div", { class: "toolbar" },
    btn("Add Game", { ic: "plus", kind: "primary", onClick: addGame }),
    btn("Import Game", { ic: "upload", kind: "purple", unavailable: true, onClick: unsupported("Import Game",
      ["Importing a local game folder into the cloud needs an upload job runner, which the backend does not have yet. Nothing was uploaded."]) }),
    btn("Launch", { ic: "play", kind: "green", unavailable: true, onClick: unsupported("Launch",
      ["Launching is only offered once the backend can start a game session. No launcher is integrated, so no game was started."]) }),
    btn("Optimize & Prepare", { ic: "rocket", kind: "orange", unavailable: true, onClick: unsupported("Optimize & Prepare",
      ["The prefetch optimizer exists in Python but is not exposed over the API yet."], "POST /api/games/{id}/optimize  (proposed)") }),
    btn("Install Locally", { ic: "download", unavailable: true, onClick: unsupported("Install Locally",
      ["Installing is not implemented. Use “Pin to Cache” to make a local copy for reads."]) }),
    btn("Game Settings", { ic: "settings", unavailable: true, onClick: unsupported("Game Settings", ["Per-game settings have no backend storage yet."]) }));

  function visible() {
    const q = f.q.trim().toLowerCase();
    let r = games.filter((g) => (!q || g.name.toLowerCase().includes(q) || String(g.cloud_path || "").toLowerCase().includes(q))
      && (f.status === "all" || (f.status === "cached" ? g.local_status === "Cached" : g.local_status !== "Cached")));
    r = [...r].sort((a, b) => f.sort === "size" ? (b.size_bytes || 0) - (a.size_bytes || 0) : a.name.localeCompare(b.name));
    return r;
  }

  const cacheBadge = (g) => g.local_status === "Cached" ? badge("Cached", "ok") : badge(g.local_status || "Unknown", "muted");

  function gridView(list) {
    return h("div", { class: "game-grid" }, list.map((g) => h("button", { type: "button", class: `game-card ${g.game_id === selectedId ? "selected" : ""}`,
      on: { click: () => { selectedId = g.game_id; paint(); } }, "aria-pressed": g.game_id === selectedId },
      h("div", { class: "cover", style: coverStyle(g.name) }, initials(g.name)),
      h("div", { class: "gc-body" }, h("div", { class: "gc-name ellipsis" }, g.name),
        h("div", { class: "gc-meta" }, icon("gamepad"), g.size_bytes ? bytes(g.size_bytes) : "Size unknown", cacheBadge(g))))));
  }
  function listView(list) {
    return h("div", { class: "table-wrap" }, h("table", { class: "data" },
      h("thead", null, h("tr", null, ["Name", "Size", "Cloud Location", "Cache", "Compatibility", "Execution", "Last Played"].map((c) => h("th", null, c)))),
      h("tbody", null, list.map((g) => { const tr = h("tr", { class: g.game_id === selectedId ? "selected" : "", style: "cursor:pointer" },
        h("td", null, h("b", null, g.name)), h("td", null, g.size_bytes ? bytes(g.size_bytes) : "—"), h("td", { class: "mono" }, g.cloud_path || "—"),
        h("td", null, cacheBadge(g)), h("td", null, NOT_TRACKED()), h("td", null, NOT_TRACKED()), h("td", null, NOT_TRACKED()));
        tr.addEventListener("click", () => { selectedId = g.game_id; paint(); }); return tr; }))));
  }

  function details() {
    const g = selected();
    if (!g) return card("Game Details", "gamepad", emptyState("Select a game", "Choose a game card to see its details and actions.", "gamepad"));
    return h("section", { class: "card" }, h("div", { class: "details-cover", style: coverStyle(g.name) }, initials(g.name)),
      h("h3", { style: "font-size:20px;margin-bottom:8px" }, g.name), h("div", { style: "margin-bottom:10px" }, cacheBadge(g)),
      kv([["Game Size", g.size_bytes ? bytes(g.size_bytes) : "Unknown"], ["Cloud Location", h("span", { class: "mono" }, g.cloud_path || "—")],
        ["Compatibility", NOT_TRACKED()], ["Execution Mode", NOT_TRACKED()], ["Last Played", NOT_TRACKED()],
        ["Steam App ID", g.steam_app_id ?? "—"], ["Executable", h("span", { class: "mono ellipsis" }, g.executable || "—")]]),
      h("div", { class: "toolbar", style: "margin-top:12px" },
        btn("Pin to Cache", { ic: "download", kind: "green", onClick: () => pin(g) }),
        btn("Optimize", { ic: "rocket", kind: "purple", unavailable: true, onClick: unsupported("Optimize", ["Not exposed by the backend yet."]) }),
        btn("Settings", { ic: "settings", unavailable: true, onClick: unsupported("Game Settings", ["No backend storage yet."]) }),
        btn("Remove", { ic: "trash", kind: "danger", unavailable: true, onClick: unsupported("Remove from Library",
          ["There is no delete endpoint, so nothing was removed. Cloud files are never touched by this app."]) })),
      h("p", { class: "notice-small" }, "Launch and Install are hidden until the backend can do them safely."));
  }

  const body = h("div", { class: "grid g-main-side" });
  const listHost = h("div"), sideHost = h("div");
  body.append(listHost, sideHost);

  function paint() {
    const list = visible();
    clear(listHost).append(list.length ? (f.view === "grid" ? gridView(list) : listView(list))
      : emptyState(games.length ? "No games match your filters" : "Your library is empty",
        games.length ? "Try clearing the search or filters." : "Use “Add Game” to register a game that lives on your cloud storage.", "gamepad"));
    clear(sideHost).append(details());
    const cached = games.filter((g) => g.local_status === "Cached");
    stats.textContent = `${num(games.length)} games • ${bytes(games.reduce((a, g) => a + (g.size_bytes || 0), 0))} total • ${games.length ? pct((cached.length / games.length) * 100) : "—"} cached`;
  }
  const stats = h("span", { class: "hint" });

  const controls = h("div", { class: "filters" },
    h("input", { class: "input grow", type: "search", placeholder: "Search games…", "aria-label": "Search games",
      on: { input: (e) => { f.q = e.target.value; paint(); } } }),
    ...[["status", [["all", "All Games"], ["cached", "Cached"], ["not", "Not Cached"]]], ["sort", [["name", "Sort: Name"], ["size", "Sort: Size"]]]].map(([k, opts]) =>
      h("select", { class: "input", "aria-label": k, on: { change: (e) => { f[k] = e.target.value; paint(); } } },
        opts.map(([v, l]) => h("option", { value: v }, l)))),
    h("div", { class: "segmented" },
      ...[["grid", "Grid", "grid"], ["list", "List", "list"]].map(([v, l, ic]) => h("button", { type: "button", class: f.view === v ? "active" : "",
        on: { click: (e) => { f.view = v; prefs.set("gamesView", v); controls.querySelectorAll(".segmented button").forEach((b) => b.classList.remove("active")); e.currentTarget.classList.add("active"); paint(); } } }, icon(ic), l))),
    btn("Refresh", { ic: "refresh", kind: "primary", onClick: () => rerun() }));

  host.append(hero("Game Library", "Manage your games, optimize performance and launch with ease.", "Your Games. Anywhere. Anytime.", "gamepad"), area);
  area.append(toolbar(), controls, stats);
  const content = h("div"); area.append(content);
  rerun = await loadInto(content, (s) => api.games({ signal: s }).then((d) => d.games), (list) => {
    games = list; if (!games.some((g) => g.game_id === selectedId)) selectedId = games[0]?.game_id ?? null;
    queueMicrotask(paint); return body; }, { signal });
}
