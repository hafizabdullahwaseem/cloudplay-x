// Mount Drive wizard: account -> cloud folder -> local folder -> options -> checks & confirm.
import { reconnectAccount } from "./reconnect.js";
import { api, describeError } from "../../api.js";
import { h, btn, badge, banner, clear, kv, withAuth } from "../../ui.js";
import { icon } from "../../icons.js";
import { openDialog, field, textInput, selectInput, checkbox, stepper } from "./dialog.js";
import { pickLocalFolder, pickRemoteFolder } from "./folderpicker.js";
import { DEFAULT_MOUNT_OPTIONS, CACHE_MODES, cacheModeHelp, normalizeOptions } from "./logic.js";

const STEPS = ["account", "remote", "local", "options", "confirm"];
const LABELS = { account: "Account", remote: "Cloud folder", local: "Local folder", options: "Options", confirm: "Confirm" };

// Resolves with the mounted Drive, or null.
export function mountWizard({ accounts, accountId = null, subpath = "" }) {
  return new Promise((resolve) => {
    const st = { step: "account", accountId: accountId || (accounts[0] && accounts[0].account_id), subpath, name: "", mountPath: "", defaultPath: "",
      options: { ...DEFAULT_MOUNT_OPTIONS }, note: "", checks: null, checking: false, mounting: false, error: null };
    const dlg = openDialog({ title: "Mount a cloud drive", size: "lg", onDismiss: (d) => { if (!st.mounting) fin(null); } });
    const fin = (v) => { dlg.close(); resolve(v); };
    const acct = () => accounts.find((a) => a.account_id === st.accountId);
    const go = (s) => { st.step = s; render(); };

    function render() {
      clear(dlg.body); clear(dlg.foot);
      dlg.body.append(stepper(STEPS, LABELS, st.step));
      ({ account: sAccount, remote: sRemote, local: sLocal, options: sOptions, confirm: sConfirm })[st.step]();
    }
    const cancelB = () => btn("Cancel", { disabled: st.mounting, onClick: () => fin(null) });
    const backB = (to) => btn("Back", { disabled: st.mounting, onClick: () => go(to) });

    function sAccount() {
      const sel = selectInput(accounts.map((a) => ({ value: String(a.account_id), label: `${a.name} (${a.provider_label || a.provider})` })), String(st.accountId ?? ""), (v) => { st.accountId = Number(v); st.mountPath = ""; });
      dlg.body.append(field("Connected account", sel, { help: "Only accounts that are connected and active are listed." }));
      dlg.foot.append(cancelB(), btn("Next", { kind: "primary", disabled: !acct(), onClick: () => { if (!st.name) st.name = acct().name; go("remote"); } }));
    }
    function sRemote() {
      const inp = textInput(st.subpath, { id: "sub", placeholder: "Leave empty for the whole drive", onInput: (v) => { st.subpath = v.replace(/^\/+/, ""); } });
      dlg.body.append(field("Cloud folder to mount", inp, { id: "sub", help: "A path inside the account, for example Documents/Projects. Empty mounts the root." }),
        btn("Choose folder…", { ic: "folder", onClick: async () => { const p = await pickRemoteFolder({ accountId: st.accountId, start: st.subpath }); if (p !== null) { st.subpath = p; render(); } } }));
      dlg.foot.append(backB("account"), cancelB(), btn("Next", { kind: "primary", onClick: () => go("local") }));
    }
    function sLocal() {
      const shown = h("input", { class: "input mono", readonly: true, value: st.mountPath || "", placeholder: st.defaultPath ? `Default: ${st.defaultPath}` : "Loading a suggested location…" });
      const next = btn("Next", { kind: "primary", onClick: () => go("options") });
      dlg.body.append(field("Local folder where the drive will appear", shown, { help: "Must be an empty folder you can write to. Leave as default to let CLOUDPLAY X create one in your home folder." }),
        h("div", { class: "toolbar" }, btn("Choose folder…", { ic: "folder", onClick: async () => {
          const p = await pickLocalFolder({ start: st.mountPath || "", suggested: st.defaultPath });
          if (p) { st.mountPath = p; render(); } } }),
        st.mountPath ? btn("Use default", { onClick: () => { st.mountPath = ""; render(); } }) : null),
        field("Drive name", textInput(st.name, { id: "dname", maxlength: 80, onInput: (v) => { st.name = v; } }), { id: "dname" }));
      dlg.foot.append(backB("remote"), cancelB(), next);
      if (!st.defaultPath) api.mountCheck({ account_id: st.accountId, remote_subpath: st.subpath }).then((r) => {
        st.defaultPath = r.default_mount_path || "";
        if (r.defaults) st.options = { ...st.options, ...r.defaults };
        if (dlg.isOpen() && st.step === "local") shown.placeholder = st.defaultPath ? `Default: ${st.defaultPath}` : "";
      }).catch(() => { shown.placeholder = "Could not suggest a location; choose a folder."; });
    }
    function sOptions() {
      const o = st.options;
      const upd = (patch) => { const r = normalizeOptions({ ...st.options, ...patch }); st.options = r.options; st.note = r.note; render(); };
      const modeHelp = h("div", { class: "help" }, cacheModeHelp[o.vfs_cache_mode]);
      dlg.body.append(
        h("div", { class: "segmented" }, [["Read-only (safe)", true], ["Read / write", false]].map(([l, ro]) =>
          h("button", { type: "button", class: o.read_only === ro ? "active" : "", on: { click: () => upd({ read_only: ro }) } }, l))),
        st.note ? banner("info", st.note) : null,
        o.read_only ? null : banner("warn", "Read/write lets programs change or delete files in your cloud. Changes are uploaded to the provider.", "alert"),
        h("details", { class: "adv", open: true }, h("summary", null, "Advanced options"),
          field("Directory cache time (seconds)", textInput(String(o.dir_cache_time_s), { id: "dct", onInput: (v) => { st.options.dir_cache_time_s = v; } }), { id: "dct", help: "How long folder listings are remembered (10–3600). Default 300." }),
          field("VFS cache mode", selectInput(CACHE_MODES.map((m) => ({ value: m })), o.vfs_cache_mode, (v) => upd({ vfs_cache_mode: v }), "vcm"), { id: "vcm" }), modeHelp,
          field("VFS cache maximum size", textInput(o.vfs_cache_max_size, { id: "vcs", onInput: (v) => { st.options.vfs_cache_max_size = v; } }), { id: "vcs", help: "For example 1G or 500M. Only used when the cache mode is not “off”." }),
          checkbox("Mount automatically when CLOUDPLAY X starts", o.auto_mount, (c) => { st.options.auto_mount = c; }),
          field("If the connection drops", selectInput([{ value: "auto", label: "Reconnect automatically (limited retries)" }, { value: "manual", label: "Wait for me to press Reconnect" }], o.reconnect, (v) => { st.options.reconnect = v; }, "rc"), { id: "rc" })));
      dlg.foot.append(backB("local"), cancelB(), btn("Review", { kind: "primary", onClick: () => { const r = normalizeOptions(st.options); st.options = r.options; st.note = r.note; st.checks = null; go("confirm"); } }));
    }
    const payload = () => ({ account_id: st.accountId, name: st.name.trim() || undefined, remote_subpath: st.subpath || undefined, mount_path: st.mountPath || undefined, options: st.options });
    async function runChecks() {
      st.checking = true; st.error = null; render();
      try { st.checks = await api.mountCheck(payload()); if (st.checks.mount_path) st.resolved = st.checks.mount_path; }
      catch (err) { st.error = describeError(err); st.checks = null; }
      st.checking = false; if (dlg.isOpen() && st.step === "confirm") render();
    }
    function sConfirm() {
      if (st.checks === null && !st.checking && !st.error) { runChecks(); return; }
      if (st.checking) { dlg.body.append(h("div", { class: "state" }, icon("refresh", "spin"), h("h4", null, "Checking folder, permissions, FUSE and the cloud folder…"))); dlg.foot.append(cancelB()); return; }
      if (st.error) { dlg.body.append(banner("bad", st.error, "alert")); dlg.foot.append(backB("options"), cancelB(), btn("Check again", { kind: "primary", onClick: () => { st.error = null; render(); } })); return; }
      const c = st.checks, errs = c.checks.filter((x) => !x.ok && x.severity === "error");
      const sev = (x) => x.ok ? "ok" : x.severity === "error" ? "bad" : x.severity === "warn" ? "warn" : "info";
      if (st.mounting) dlg.body.append(h("div", { class: "banner info", role: "status" }, icon("refresh", "spin"), "Mounting… this can take up to 45 seconds. The drive is shown as mounted only after it is verified."));
      if (st.mountError) dlg.body.append(banner("bad", st.mountError, "alert"));
      dlg.body.append(
        h("ul", { class: "checks" }, c.checks.map((x) => h("li", { class: sev(x) }, icon(x.ok ? "check" : "alert"), h("span", null, x.message,
          x.action === "reconnect" ? h("span", { class: "inline-act" }, btn("Reconnect account", { sm: true, kind: "primary", ic: "refresh", onClick: () => reconnectAccount({ account_id: x.account_id, name: "this account" }, { onDone: () => { st.checks = null; render(); } }) })) : null,
          x.detail ? h("details", { class: "tech" }, h("summary", null, "Technical detail"), h("code", null, x.detail)) : null)))),
        kv([["Account", acct().name], ["Cloud folder", h("span", { class: "mono" }, st.subpath || "(root)")], ["Local folder", h("span", { class: "mono" }, c.mount_path || st.mountPath || c.default_mount_path || "—")],
          ["Mode", st.options.read_only ? badge("Read-only", "ok") : badge("Read / write", "warn")], ["VFS cache", `${st.options.vfs_cache_mode}${st.options.vfs_cache_mode === "off" ? "" : ` (max ${st.options.vfs_cache_max_size})`}`],
          ["Auto-mount at start", st.options.auto_mount ? "Yes" : "No"], ["Reconnect", st.options.reconnect === "auto" ? "Automatic" : "Manual"]]),
        h("p", { class: "help" }, "Nothing is copied. Mounting shows your cloud folder as a local folder; unmounting later leaves all cloud data untouched."));
      const mb = btn(st.mounting ? "Mounting…" : "Mount", { kind: "green", ic: "play", disabled: errs.length > 0 || st.mounting, title: errs.length ? "Fix the failed checks first" : "", onClick: async () => {
        st.mounting = true; st.mountError = ""; render();
        try { const r = await withAuth(() => api.mount(payload())); st.mounting = false; return fin(r.drive); }
        catch (err) { st.mounting = false; st.mountError = describeError(err); }
        if (dlg.isOpen()) render();
      } });
      dlg.foot.append(backB("options"), cancelB(), btn("Re-check", { disabled: st.mounting, onClick: () => { st.checks = null; render(); } }), mb);
    }
    render();
  });
}
