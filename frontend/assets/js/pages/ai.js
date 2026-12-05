import { api } from "../api.js";
import { h, clear, hero, card, table, btn, badge, statusBadge, num, loadInto, emptyState, unavailable, notice, confirmAction,
  runAction, withAuth, banner, download, toast, modal } from "../ui.js";
import { describeError } from "../api.js";

export default async function mount(host, { signal }) {
  const area = h("div", { class: "page" });
  let rerun, data = { agents: [], skills: [], models: [] }, tab = "agents", selAgent = null;
  const unsupported = (t, lines, cmd) => () => notice(t, lines, cmd);
  const modelOf = (id) => data.models.find((m) => m.model_id === id);

  // Shows the backend's dependency plan (model + skills) with one state per
  // item, then downloads each ready item in turn and reports the real result
  // of every one. Nothing is executed.
  const STATE = { cached: ["already cached", "ok"], ready: ["ready to download", "info"], unavailable: ["unavailable", "warn"],
    pinned: ["pinned", "ok"], failed: ["failed", "bad"] };
  const depRows = (deps, notes = new Map()) => h("div", { class: "page", style: "gap:8px" }, ...deps.map((d) => {
    const [t, tone] = STATE[d.state] || [d.state, "warn"];
    const note = notes.get(d) || d.reason;
    return h("div", null, h("b", null, `${d.role}: ${d.name || "#" + d.asset_id}`), " ", badge(t, tone), note ? h("div", { class: "muted" }, note) : null);
  }));

  async function pinDeps(a) {
    if (!a) return toast("Select an agent first", "warn");
    let plan;
    try { plan = await api.dependencies(a.agent_id); }
    catch (err) { return toast(describeError(err), "bad", 7000); }
    const deps = plan.dependencies.map((d) => ({ ...d }));
    if (!deps.length) return toast("This agent has no model or skill dependencies", "info");
    const todo = deps.filter((d) => d.state === "ready");
    const go = await modal({ title: `Pin dependencies for “${a.name}”`,
      body: [h("p", null, todo.length ? "Ready items will be downloaded into the local cache. The backend checks the cache budget and free disk space first. Nothing is executed."
        : "Nothing needs downloading."), depRows(deps)],
      actions: todo.length ? [{ label: "Cancel", value: false }, { label: `Download ${todo.length} item(s)`, value: true, kind: "primary" }]
        : [{ label: "Close", value: false, kind: "primary" }] });
    if (go !== true) return;
    const notes = new Map();
    for (const d of todo) {
      try { await withAuth(() => api.pin(d.asset_id, d.asset_type)); d.state = "pinned"; }
      catch (err) { d.state = "failed"; notes.set(d, describeError(err)); }
    }
    const failed = todo.filter((d) => d.state === "failed").length;
    await modal({ title: failed ? `${failed} of ${todo.length} failed` : "Dependencies pinned", body: [depRows(deps, notes)],
      actions: [{ label: "Close", value: true, kind: "primary" }] });
    rerun();
  }
  function exportConfig() {
    // Config blobs may hold secrets, so only non-sensitive fields leave the page.
    const out = { exported_at: new Date().toISOString(), note: "Agent config contents are intentionally omitted.",
      agents: data.agents.map(({ agent_id, name, agent_type, model_id, config_present, status, local_status }) => ({ agent_id, name, agent_type, model_id, config_present, status, local_status })),
      skills: data.skills.map(({ skill_id, name, agent_id, version, status, local_status }) => ({ skill_id, name, agent_id, version, status, local_status })) };
    download("cloudplay-ai-config.json", JSON.stringify(out, null, 2));
    toast("Exported (config contents omitted)");
  }

  const toolbar = () => h("div", { class: "toolbar" },
    btn("Add Agent", { ic: "plus", kind: "primary", unavailable: true, onClick: unsupported("Add Agent", ["No agent-creation endpoint exists yet. Agents are never executed by this app."], "POST /api/agents (proposed)") }),
    btn("Import Agent", { ic: "upload", kind: "purple", unavailable: true, onClick: unsupported("Import Agent", ["Importing needs a validated manifest format and a sandbox review step. An imported agent is never run automatically."]) }),
    btn("Open Workspace", { ic: "folder", unavailable: true, onClick: unsupported("Open Workspace", ["Workspaces have no backend model yet."]) }),
    btn("Pin Dependencies", { ic: "pin", kind: "green", onClick: () => pinDeps(data.agents.find((a) => a.agent_id === selAgent)) }),
    btn("Add Skill", { ic: "plus", unavailable: true, onClick: unsupported("Add Skill", ["No skill-creation endpoint exists. Skills are never executed automatically."]) }),
    btn("Configure Tool", { ic: "settings", unavailable: true, onClick: unsupported("Configure Tool", ["There is no MCP tool registry in the backend."]) }),
    btn("Export Configuration", { ic: "download", onClick: exportConfig }),
    btn("Refresh", { ic: "refresh", onClick: () => rerun() }));

  const tabsEl = () => h("div", { class: "tabs", role: "tablist" }, ...[["agents", "AI Agents"], ["skills", "Skills"], ["tools", "Tools & MCP"], ["workspaces", "Workspaces"]].map(([id, l]) =>
    h("button", { class: `tab ${tab === id ? "active" : ""}`, role: "tab", "aria-selected": tab === id, type: "button", on: { click: () => { tab = id; paint(); } } }, l)));

  function agentsTab() {
    return card("AI Agents", "bot", table([
      { label: "Agent", render: (a) => h("b", null, a.name) },
      { label: "Type", render: (a) => a.agent_type || "—" },
      { label: "Description", render: () => h("span", { class: "muted" }, "—") },
      { label: "Version", render: () => h("span", { class: "muted" }, "—") },
      { label: "Required Model", render: (a) => { const m = modelOf(a.model_id); return m ? h("span", null, m.name, " ", m.local_status === "Cached" ? badge("cached", "ok") : badge("not cached", "warn")) : badge(`#${a.model_id} missing`, "bad"); } },
      { label: "Skills", render: (a) => num(data.skills.filter((s) => s.agent_id === a.agent_id).length) },
      // The API never returns raw config; it only says whether one exists.
      { label: "Config", render: (a) => a.config_present ? h("span", { class: "muted" }, "Configured (hidden)") : h("span", { class: "muted" }, "None") },
      { label: "Status", render: (a) => statusBadge(a.status) },
      { label: "Cache", render: (a) => statusBadge(a.local_status) },
    ], data.agents, { onRow: (a) => { selAgent = a.agent_id; paint(); }, selected: (a) => a.agent_id === selAgent,
      empty: emptyState("No agents registered", "Agents appear here once they are added to the catalogue.", "bot") }));
  }
  const skillsTab = () => card("Skills", "folder", table([
    { label: "Skill", render: (s) => h("b", null, s.name) }, { label: "Version", render: (s) => s.version || "—" },
    { label: "Bound Agent", render: (s) => data.agents.find((a) => a.agent_id === s.agent_id)?.name || (s.agent_id ? badge(`#${s.agent_id} missing`, "bad") : "—") },
    { label: "Directory", render: (s) => h("span", { class: "mono" }, s.skill_directory || "—") },
    { label: "Status", render: (s) => statusBadge(s.status) }, { label: "Cache", render: (s) => statusBadge(s.local_status) },
  ], data.skills, { empty: emptyState("No skills registered", "Skills appear here once they are added to the catalogue.", "folder") }));

  const missing = (title, endpoint, fields) => card(title, "info", unavailable("API not available", `${endpoint} does not exist. Needed: ${fields}. See docs/FRONTEND_API_MAPPING.md`));

  function paint() {
    clear(content).append(tabsEl(), tab === "agents" ? agentsTab() : tab === "skills" ? skillsTab()
      : tab === "tools" ? missing("Tools & MCP", "GET /api/tools", "tool name, server command, enabled flag, last status (never secrets)")
      : missing("Workspaces", "GET /api/workspaces", "name, path, owning agent, cache status, size"));
  }
  const content = h("div", { class: "page", style: "gap:12px" });
  host.append(hero("AI Workspace", "Manage agents, skills, tools and workspaces stored in your cloud.", "Build • Run • Create", "bot"), area);
  area.append(toolbar(), banner("info", "Imported agents and skills are never executed automatically."), content);
  const wrap = h("div"); area.append(wrap);
  rerun = await loadInto(wrap, async (s) => {
    const [a, m] = await Promise.all([api.agents({ signal: s }), api.models({ signal: s }).catch(() => ({ models: [] }))]);
    return { agents: a.agents, skills: a.skills, models: m.models };
  }, (d) => { data = d; if (!d.agents.some((a) => a.agent_id === selAgent)) selAgent = d.agents[0]?.agent_id ?? null; queueMicrotask(paint); return h("div"); }, { signal });
}
