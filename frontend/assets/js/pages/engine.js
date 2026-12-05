import { api } from "../api.js";
import { h, hero, card, table, btn, badge, num, pct, ago, loadInto, emptyState, unavailable, notice, stat, banner } from "../ui.js";

const NOT = ["Useful Prefetch", "Wasted Prefetch", "Sequential Prediction", "Startup Prediction", "Active Prefetch Queue", "Workload Priorities"];

export default async function mount(host, { signal }) {
  const area = h("div", { class: "page" });
  let rerun;
  const unsupported = (t) => () => notice(t, ["The prefetch engine runs inside the Python optimizer and is not exposed over the API. This button changed nothing."], "POST /api/engine/control  (proposed)");
  const toolbar = () => h("div", { class: "toolbar" },
    ...["Enable Prediction", "Disable Prediction", "Start Prefetch", "Pause Prefetch", "Reset Profile", "Configure Priorities"].map((l) =>
      btn(l, { unavailable: true, kind: l.startsWith("Enable") ? "green" : l.startsWith("Disable") ? "orange" : l.startsWith("Reset") ? "danger" : "", onClick: unsupported(l) })),
    btn("Refresh", { ic: "refresh", onClick: () => rerun() }));

  function render(d) {
    const p = d.prediction, r = d.reads;
    const acc = p.avg_accuracy;
    return h("div", { class: "page" }, toolbar(),
      banner("info", "Only values recorded in the database are shown. Anything the backend does not measure is marked “Not integrated”."),
      h("div", { class: "grid g4" },
        stat("Prediction Accuracy", acc === null || acc === undefined ? "—" : pct(acc * 100, 1), { ic: "bolt", sub: p.resolved ? `${num(p.resolved)} resolved predictions` : "No resolved predictions yet" }),
        stat("Prediction Events", num(p.events), { ic: "pulse", sub: p.last_event ? `last ${ago(p.last_event)}` : "none recorded" }),
        stat("Recorded Reads", num(r.total), { ic: "database", sub: r.last_read ? `last ${ago(r.last_read)}` : "none recorded" }),
        stat("Learned Sequences", num(p.distinct_sequences), { ic: "brain", sub: "Markov history" })),
      card("Read Patterns (per game)", "pulse", table([
        { label: "Game", render: (g) => h("b", null, g.name) }, { label: "Reads", render: (g) => num(g.reads) }, { label: "Last read", render: (g) => ago(g.last_read) }],
        d.per_game, { empty: emptyState("No games", "Add a game to start collecting read patterns.", "gamepad") })),
      card("Markov Prediction", "brain", p.events ? h("p", null, `${num(p.events)} prediction events across ${num(p.distinct_sequences)} distinct sequences.`) : unavailable("No predictions recorded yet", "prediction_events table is empty")),
      h("div", { class: "grid g3" }, ...NOT.map((n) => card(n, "clock", unavailable("Not yet integrated", d.not_integrated.length ? "see not_integrated in GET /api/engine" : "")))));
  }
  host.append(hero("Intelligent Engine", "Read-pattern learning and predictive prefetch.", "Predict. Prefetch. Play.", "bolt"), area);
  rerun = await loadInto(area, (s) => api.engine({ signal: s }), render, { signal });
}
