// Connected Accounts + Remote Drives (rclone remotes) manager.
import { api, describeError } from "../../api.js";
import { h, btn, badge, card, table, emptyState, banner, confirmAction, toast, ago, loadInto } from "../../ui.js";
import { providerIcon } from "../../icons.js";
import { openDialog, act, field, textInput, selectInput } from "./dialog.js";
import { askName } from "./folderpicker.js";
import { addAccountWizard } from "./wizard.js";
import { reconnectAccount } from "./reconnect.js";
import { validateDisplayName, validateRemoteName, errorText } from "./logic.js";

const NO_RCLONE = "rclone is not installed, so this is unavailable";

function testBadge(a) {
  if (a.last_test_ok === true) return badge("Connected", "ok");
  if (a.needs_reconnect) return badge("Sign-in expired", "warn");
  if (a.last_test_ok === false) return badge("Test failed", "bad");
  return badge("Not tested", "muted");
}
const cfgBadge = (s) => ({ configured: badge("Configured", "ok"), missing: badge("Missing in rclone", "bad"), auth_incomplete: badge("Sign-in incomplete", "warn") }[s] || badge("Unknown", "muted"));

export async function testAndReport(a, button) {
  const r = await act(button, () => api.testAccount(a.account_id));
  if (!r) return null;
  if (r.ok) toast(`${a.name}: connection works${r.latency_ms != null ? ` (${r.latency_ms} ms)` : ""}`, "ok");
  else toast(`${a.name}: ${errorText(r.error)}`, "bad", 9000);
  if (!r.ok && r.error && r.error.can_reconnect) a.needs_reconnect = true;
  return r;
}

async function editAccount(a, ctx) {
  let providers = [];
  try { providers = (await api.cloudProviders()).providers; } catch { /* edit display name only */ }
  const p = providers.find((x) => x.id === a.provider);
  const st = { name: a.name, options: {}, secrets: {} };
  const dlg = openDialog({ title: `Edit ${a.name}`, size: "md" });
  const err = h("div", { class: "err" });
  dlg.body.append(field("Display name", textInput(st.name, { id: "en", maxlength: 80, onInput: (v) => { st.name = v; } }), { id: "en" }));
  if (a.managed && p) {
    const rows = (p.fields || []).filter((f) => !f.advanced && f.type !== "bool").map((f) => {
      const set = (v) => { if (f.type === "password") st.secrets[f.name] = v; else st.options[f.name] = v; };
      const input = f.type === "enum" ? selectInput([{ value: "", label: "(unchanged)" }, ...(f.choices || []).map((c) => ({ value: c.value }))], "", set, `ef-${f.name}`)
        : textInput("", { id: `ef-${f.name}`, type: f.type === "password" ? "password" : "text", placeholder: f.type === "password" ? "Leave empty to keep the current password" : "(unchanged)", onInput: set });
      return field(f.label || f.name, input, { id: `ef-${f.name}`, help: f.help });
    });
    if (rows.length) dlg.body.append(h("h4", { class: "sect" }, "Connection settings"), rows);
  } else if (!a.managed) dlg.body.append(h("p", { class: "help" }, "This remote was created outside CLOUDPLAY X, so only the display name can be changed here."));
  dlg.body.append(err);
  const save = btn("Save", { kind: "primary", onClick: async () => {
    const e = validateDisplayName(st.name); if (e) { err.textContent = e; return; }
    const body = { display_name: st.name.trim() };
    const o = Object.fromEntries(Object.entries(st.options).filter(([, v]) => v !== ""));
    const s = Object.fromEntries(Object.entries(st.secrets).filter(([, v]) => v));
    if (Object.keys(o).length) body.options = o;
    if (Object.keys(s).length) body.secrets = s;
    const r = await act(save, () => api.updateAccount(a.account_id, body), { success: "Account updated" });
    st.secrets = {};
    if (r) { dlg.close(); ctx.reload(); }
  } });
  dlg.foot.append(btn("Cancel", { onClick: () => dlg.close() }), save);
}

async function renameRemote(a, ctx) {
  const name = await askName("Rename remote", "New remote name", { initial: a.remote_name, validate: (v) => validateRemoteName(v, [], false) });
  if (!name || name === a.remote_name) return;
  const r = await act(null, () => api.renameRemote(a.account_id, name), { success: `Renamed to ${name}` });
  if (r) ctx.reload();
}

async function disconnect(a, ctx) {
  const ok = await confirmAction({ title: `Disconnect ${a.name}`, danger: true, confirmLabel: "Disconnect",
    message: "The cloud account configuration will be removed from CLOUDPLAY X" + (a.managed ? " and from rclone (CLOUDPLAY X created it)" : " (the rclone remote itself is left as it is, because CLOUDPLAY X did not create it)")
      + ". The original cloud data stays untouched; no files are deleted from your cloud.",
    detail: a.remote_name });
  if (!ok) return;
  const r = await act(null, () => api.deleteAccount(a.account_id), { success: `${a.name} disconnected` });
  if (r) ctx.reload();
}

export async function startWizard(ctx) {
  let providers;
  try { providers = (await api.cloudProviders()).providers; } catch (err) { return toast(describeError(err), "bad", 8000); }
  if (!providers.length) return toast("No supported providers were reported by rclone.", "bad");
  let remotes = [];
  try { remotes = (await api.cloudRemotes()).remotes.map((r) => r.remote_name); } catch { /* validated again by the backend */ }
  const takenRemotes = () => [...remotes, ...ctx.data.accounts.map((x) => x.remote_name).filter(Boolean)];
  if (await addAccountWizard({ providers, takenRemotes })) ctx.reload();
}

export function accountsCard(ctx) {
  const d = ctx.data, off = !d.rclone.installed;
  const add = btn("Add Account", { ic: "plus", kind: "primary", disabled: off, title: off ? NO_RCLONE : "Connect a cloud account", onClick: () => startWizard(ctx) });
  const t = table([
    { label: "Account", render: (a) => h("span", { class: "acct" }, providerIcon(a.provider_icon || providerIconId(a.provider)), h("b", null, a.name), a.is_default ? badge("default", "info") : null) },
    { label: "Provider", render: (a) => a.provider_label || a.provider },
    { label: "Remote", render: (a) => h("span", { class: "mono" }, a.remote_name || a.remote_path || "—") },
    { label: "Status", render: (a) => h("span", { class: "row-actions" }, testBadge(a), a.config_status ? cfgBadge(a.config_status) : null) },
    { label: "Last test", render: (a) => a.last_test_at ? h("span", { title: a.last_test_error || "" }, ago(a.last_test_at)) : "—" },
    { label: "Actions", cls: "right", render: (a) => {
      const row = h("div", { class: "row-actions" });
      const tb = btn("Test", { sm: true, disabled: off, title: off ? NO_RCLONE : "Run a read-only connection test", onClick: async () => { await testAndReport(a, tb); ctx.reload(); } });
      if (a.needs_reconnect) row.append(btn("Reconnect account", { sm: true, kind: "primary", ic: "refresh", title: "Sign in again in your browser. Your files are not affected.", onClick: () => reconnectAccount(a, { onDone: () => ctx.reload() }) }));
      row.append(tb,
        btn("Edit", { sm: true, ic: "edit", title: "Edit this account", onClick: () => editAccount(a, ctx) }),
        btn("Rename", { sm: true, disabled: !a.managed, title: a.managed ? "Rename the rclone remote" : "Only remotes created by CLOUDPLAY X can be renamed", onClick: () => renameRemote(a, ctx) }),
        btn("Disconnect", { sm: true, kind: "danger", onClick: () => disconnect(a, ctx) }));
      return row;
    } },
  ], d.accounts, { empty: emptyState("No cloud accounts connected", off ? "Install rclone first (sudo apt install rclone), then add an account." : "Add an account to get started. Sign-in happens in your browser.", "cloud", add) });
  return card("Connected Accounts", "cloud", t, h("span", { class: "row-actions" }, h("span", { class: "hint" }, `${d.accounts.length} account${d.accounts.length === 1 ? "" : "s"}`), add));
}
// Fallback glyph id from rclone type when the backend sends no icon.
export function providerIconId(type) { return ({ drive: "gdrive", onedrive: "onedrive", dropbox: "dropbox", box: "box", webdav: "webdav", sftp: "sftp" })[type] || "cloud"; }

// ---------- Remote Drives (rclone remotes) ----------
export function remotesCard(ctx) {
  const host = h("div");
  const off = ctx.data.rclone && !ctx.data.rclone.installed;
  const refreshB = btn("Refresh", { ic: "refresh", sm: true, onClick: () => load() });
  const renderRemotes = (r) => h("div", null,
    r.encrypted ? banner("warn", "rclone’s configuration file is password-protected. CLOUDPLAY X cannot edit it, so adding or changing remotes is unavailable.", "alert") : null,
    table([
      { label: "Remote", render: (x) => h("b", { class: "mono" }, x.remote_name) },
      { label: "Type", render: (x) => x.type },
      { label: "In CLOUDPLAY X", render: (x) => x.registered ? badge("Registered", "ok") : badge("Not registered", "muted") },
      { label: "Created by", render: (x) => x.managed ? badge("CLOUDPLAY X", "info") : badge("rclone / you", "muted") },
      { label: "Config", render: (x) => cfgBadge(x.config_status) },
      { label: "Actions", cls: "right", render: (x) => {
        const row = h("div", { class: "row-actions" });
        if (!x.registered) {
          const ib = btn("Import", { sm: true, ic: "plus", title: "Show this existing rclone remote in CLOUDPLAY X (its rclone settings are not changed)", onClick: async () => {
            const res = await act(ib, () => api.importRemote(x.remote_name), { success: `${x.remote_name} imported` });
            if (res) ctx.reload(); } });
          row.append(ib);
        } else {
          const acct = ctx.data.accounts.find((a) => a.account_id === x.account_id);
          if (acct) { const tb = btn("Test", { sm: true, onClick: async () => { await testAndReport(acct, tb); ctx.reload(); } }); row.append(tb); }
        }
        return row;
      } },
    ], r.remotes, { empty: emptyState("No rclone remotes found", "Add an account to create one.", "database") }),
    h("p", { class: "help" }, `rclone configuration: `, h("span", { class: "mono" }, r.config_file || "unknown")));
  const load = () => loadInto(host, (s) => api.cloudRemotes({ signal: s }), renderRemotes, { signal: ctx.signal });
  if (!off) load(); else host.append(emptyState("rclone is not installed", "Remote management needs rclone.", "alert"));
  return card("Remote Drives (rclone remotes)", "database", host, off ? null : refreshB);
}
