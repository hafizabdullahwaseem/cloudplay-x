import { api } from "../api.js";
import { h, clear, hero, card, table, btn, badge, statusBadge, bytes, num, loadInto, emptyState, notice, confirmAction,
  runAction, modal, banner, toast } from "../ui.js";

const FORMATS = ["GGUF", "Safetensors", "ONNX"];

export default async function mount(host, { signal }) {
  const area = h("div", { class: "page" });
  let rerun, models = [], providers = {}, selId = null, fmt = "all";
  const sel = () => models.find((m) => m.model_id === selId) || null;
  const unsupported = (t, lines, cmd) => () => notice(t, lines, cmd);

  async function addModel() {
    const f = { name: h("input", { class: "input", maxlength: 200 }),
      format: h("select", { class: "input" }, ...["GGUF", "Safetensors", "ONNX", "PyTorch", "other"].map((x) => h("option", { value: x }, x))),
      size: h("input", { class: "input", inputmode: "numeric", placeholder: "bytes (optional)" }),
      quant: h("input", { class: "input", placeholder: "e.g. Q4_K_M (optional)" }),
      sum: h("input", { class: "input mono", placeholder: "hex checksum (optional)", spellcheck: "false" }),
      path: h("input", { class: "input", placeholder: "remote:/AI/models/file.gguf" }) };
    const row = (l, el, help) => h("div", { class: "field" }, h("label", null, l), el, help ? h("span", { class: "help" }, help) : null);
    const ok = await modal({ title: "Add Cloud Model",
      body: [h("p", null, "Registers a model that already lives on your cloud storage. Nothing is downloaded."),
        row("Model name", f.name), row("Format", f.format), row("Cloud path", f.path), row("Size in bytes", f.size),
        row("Quantization", f.quant), row("SHA-256 checksum", f.sum, "Compared with the file by Verify Integrity when it is a 64-hex SHA-256.")],
      actions: [{ label: "Cancel", value: false }, { label: "Add model", value: true, kind: "primary" }] });
    if (!ok) return;
    const size = f.size.value.trim();
    if (size && !/^\d+$/.test(size)) return toast("Size must be a whole number of bytes", "bad");
    const payload = { name: f.name.value.trim(), format: f.format.value, size_bytes: size ? Number(size) : 0 };
    if (f.quant.value.trim()) payload.quantization = f.quant.value.trim();
    if (f.sum.value.trim()) payload.checksum = f.sum.value.trim();
    if (f.path.value.trim()) payload.model_path = f.path.value.trim();
    if (await runAction(null, () => api.addModel(payload), { success: "Model added" })) rerun();
  }

  async function pin(m) {
    if (!m) return toast("Select a model first", "warn");
    const ok = await confirmAction({ title: "Download & pin model", confirmLabel: "Download",
      message: `Download “${m.name}” into the local cache? Large models can take a long time and a lot of disk space.`,
      detail: `source: ${m.model_path || "(drive path)"}${m.size_bytes ? `\nsize: ${bytes(m.size_bytes)}` : ""}` });
    if (ok && await runAction(null, () => api.pin(m.model_id, "ai_model"), { success: `Pinned “${m.name}”` })) rerun();
  }

  async function verify(m) {
    if (!m) return toast("Select a model first", "warn");
    const r = await runAction(null, () => api.verifyAsset("ai_model", m.model_id), {});
    if (!r) return;
    const src = r.blocks?.[0]?.source;
    const how = src === "catalogue" ? "against the catalogue SHA-256" : src === "baseline" ? "against the SHA-256 recorded when it was cached (detects later corruption, not a wrong original)" : "";
    const lines = r.state === "Verified" ? [`Verified ${how}.`] : r.state === "Unavailable" ? ["No SHA-256 is recorded for this file, so it cannot be verified.", ...r.problems]
      : r.state === "NotCached" ? ["The model is not cached; pin it first."] : ["Verification FAILED.", ...r.problems];
    await notice(`Integrity: ${r.state}`, lines);
    rerun();
  }

  const toolbar = () => h("div", { class: "toolbar" },
    btn("Import Model", { ic: "upload", kind: "purple", unavailable: true, onClick: unsupported("Import Model", ["Importing a local file needs an upload job runner, which does not exist yet. Use Add Cloud Model for files already on your cloud."]) }),
    btn("Add Cloud Model", { ic: "plus", kind: "primary", onClick: addModel }),
    btn("Download Model", { ic: "download", kind: "green", onClick: () => pin(sel()) }),
    btn("Pause Download", { ic: "pause", unavailable: true, onClick: unsupported("Pause Download", ["Downloads run as a single blocking rclone copy; there is no job to pause."]) }),
    btn("Resume Download", { ic: "play", unavailable: true, onClick: unsupported("Resume Download", ["No resumable job tracking exists yet. Pinning again will retry the transfer."]) }),
    btn("Verify Integrity", { ic: "shield", onClick: () => verify(sel()) }),
    btn("Pin to Local Cache", { ic: "pin", onClick: () => pin(sel()) }),
    btn("Connect Runtime", { ic: "link", unavailable: true, onClick: unsupported("Connect Runtime", ["No inference runtime (llama.cpp, Ollama, ONNX Runtime) is integrated."]) }),
    btn("Test Model", { ic: "play", unavailable: true, onClick: unsupported("Test Model", ["A model can only be tested once a runtime is connected."]) }),
    btn("Refresh", { ic: "refresh", onClick: () => rerun() }));

  const readiness = (m) => m.local_status === "Cached" ? badge("Cached — runtime not connected", "info") : badge("Not ready — not cached", "warn");

  function render(list) {
    const rows = list.filter((m) => fmt === "all" || m.format === fmt);
    return h("div", { class: "page" },
      banner("info", "Mounting a remote drive does not make a model ready for local inference. A model is only ready once it is cached locally and a runtime is connected."),
      h("div", { class: "chip-row" }, ...[["all", "All formats"], ...FORMATS.map((x) => [x, x])].map(([v, l]) =>
        h("button", { class: `chip ${fmt === v ? "active" : ""}`, type: "button", on: { click: () => { fmt = v; rerunRender(); } } }, l))),
      card("Models", "brain", table([
        { label: "Model", render: (m) => h("b", null, m.name) },
        { label: "Size", render: (m) => m.size_bytes ? bytes(m.size_bytes) : "—" },
        { label: "Format / Quant", render: (m) => h("span", null, badge(m.format || "?", "purple"), m.quantization ? ` ${m.quantization}` : "") },
        { label: "Provider", render: (m) => providers[m.account_id] || "—" },
        { label: "Cloud Location", render: (m) => h("span", { class: "mono" }, m.model_path || "—") },
        { label: "Local Cache", render: (m) => statusBadge(m.local_status) },
        { label: "Checksum", render: (m) => m.checksum ? badge("Recorded, not verified", "warn") : badge("None recorded", "muted") },
        { label: "Runtime / RAM", render: () => h("span", { class: "muted", title: "No runtime integrated; no reliable RAM source in the backend" }, "Not integrated / —") },
        { label: "Readiness", render: readiness },
      ], rows, { onRow: (m) => { selId = m.model_id; rerunRender(); }, selected: (m) => m.model_id === selId,
        empty: emptyState(models.length ? "No models in this format" : "No models registered", models.length ? "Pick another format filter." : "Use “Add Cloud Model” to register a GGUF, Safetensors or ONNX file from your cloud.", "brain") })));
  }

  const holder = h("div");
  let lastList = [];
  const rerunRender = () => clear(holder).append(render(lastList));

  host.append(hero("Model Library", "Manage local LLM models stored in your cloud and cached on this machine.", "Cloud storage. Local inference.", "brain"), area);
  area.append(toolbar(), holder);
  rerun = await loadInto(holder, async (s) => {
    const [m, c] = await Promise.all([api.models({ signal: s }), api.cloud({ signal: s }).catch(() => null)]);
    providers = c ? Object.fromEntries(c.accounts.map((a) => [a.account_id, a.provider])) : {};
    return m.models;
  }, (list) => { models = list; lastList = list; if (!list.some((m) => m.model_id === selId)) selId = list[0]?.model_id ?? null; return render(list); }, { signal });
}
