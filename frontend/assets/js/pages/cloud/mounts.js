// Mount Manager: mounted drive cards + safe unmount.
import { api, describeError, ApiError } from "../../api.js";
import { h, btn, badge, card, banner, emptyState, confirmAction, toast, ago, modal, withAuth } from "../../ui.js";
import { icon } from "../../icons.js";
import { openDialog, act, field, textInput, selectInput, checkbox } from "./dialog.js";
import { mountWizard } from "./mountwizard.js";
import { CACHE_MODES, cacheModeHelp, normalizeOptions, canRemoveDrive } from "./logic.js";

const KIND = { mounted: "ok", unmounted: "muted", mounting: "info", unmounting: "info", reconnecting: "info", error: "bad", stale: "warn" };
const LABEL = { mounted: "Mounted", unmounted: "Not mounted", mounting: "Mounting…", unmounting: "Unmounting…", reconnecting: "Reconnecting…", error: "Error", stale: "Stale (needs reconnect)" };

export function driveStatusBadge(d) {
  if (!d.managed) return d.mounted_live === null ? badge("Unknown", "muted") : d.mounted_live ? badge("Mounted", "ok") : badge("Not mounted", "warn");
  return badge(LABEL[d.status] || d.status, KIND[d.status] || "info");
}

async function unmountFlow(d, ctx) {
  let chk;
  try { chk = await withAuth(() => api.unmountCheck(d.drive_id)); } catch (err) { return toast(describeError(err), "bad", 8000); }
  if (!chk.active) toast("This drive is not mounted any more; its status will be refreshed.", "warn");
  const body = [h("p", null, `“${d.name}” (${d.mount_path}) will be disconnected from this computer. Your cloud files are not deleted.`)];
  if (chk.warnings && chk.warnings.length) body.push(banner("warn", "Possible ongoing activity:", "alert"), h("ul", { class: "plain" }, chk.warnings.map((w) => h("li", null, w))));
  if (chk.open_files && chk.open_files.length) body.push(h("p", { class: "help" }, "Programs using this drive: ", chk.open_files.map((f) => `${f.name} (${f.pid})`).join(", "), ". Close them first to avoid losing unsaved work."));
  const ok = (await modal({ title: `Unmount ${d.name}`, body, actions: [{ label: "Cancel", value: false }, { label: "Unmount", value: true, kind: "danger" }] })) === true;
  if (!ok) return;
  await doUnmount(d, ctx, false);
}
async function doUnmount(d, ctx, lazy) {
  try {
    await withAuth(() => api.unmount(d.drive_id, lazy));
    toast(`${d.name} unmounted`, "ok");
  } catch (err) {
    if (err instanceof ApiError && err.status === 409 && err.body && err.body.code === "busy") {
      const howto = Array.isArray(err.body.howto) ? err.body.howto : [];
      const v = await modal({ title: "The drive is busy", body: [h("p", null, err.detail || "Something is still using this drive."), howto.length ? h("ul", { class: "plain" }, howto.map((x) => h("li", null, x))) : null,
        h("p", { class: "help" }, "“Detach now” unmounts lazily: the folder disappears immediately, but programs that still have files open may lose unsaved data.")],
        actions: [{ label: "Close", value: "close" }, { label: "Detach now (lazy)", value: "lazy", kind: "danger" }, { label: "Retry", value: "retry", kind: "primary" }] });
      if (v === "retry") return doUnmount(d, ctx, false);
      if (v === "lazy" && await confirmAction({ title: "Detach now?", danger: true, confirmLabel: "Detach now", message: "Open files may lose unsaved changes. Only this CLOUDPLAY X drive is detached." })) return doUnmount(d, ctx, true);
    } else toast(describeError(err), "bad", 9000);
  }
  ctx.reload();
}

async function driveSettings(d, ctx) {
  let o = normalizeOptions(d.options || {}).options, name = d.name, note = "";
  const dlg = openDialog({ title: `Settings: ${d.name}`, size: "md" });
  const draw = () => {
    dlg.body.replaceChildren();
    const upd = (p) => { const r = normalizeOptions({ ...o, ...p }); o = r.options; note = r.note; draw(); };
    dlg.body.append(field("Drive name", textInput(name, { id: "sn", maxlength: 80, onInput: (v) => { name = v; } }), { id: "sn" }),
      checkbox("Read-only (safer)", o.read_only, (c) => upd({ read_only: c })),
      note ? banner("info", note) : null,
      field("Directory cache time (seconds)", textInput(String(o.dir_cache_time_s), { id: "sd", onInput: (v) => { o.dir_cache_time_s = v; } }), { id: "sd" }),
      field("VFS cache mode", selectInput(CACHE_MODES.map((m) => ({ value: m })), o.vfs_cache_mode, (v) => upd({ vfs_cache_mode: v }), "sc"), { id: "sc", help: cacheModeHelp[o.vfs_cache_mode] }),
      field("VFS cache maximum size", textInput(o.vfs_cache_max_size, { id: "sm", onInput: (v) => { o.vfs_cache_max_size = v; } }), { id: "sm" }),
      checkbox("Mount automatically when CLOUDPLAY X starts", o.auto_mount, (c) => { o.auto_mount = c; }),
      field("If the connection drops", selectInput([{ value: "auto", label: "Reconnect automatically" }, { value: "manual", label: "Wait for me" }], o.reconnect, (v) => { o.reconnect = v; }, "sr"), { id: "sr" }));
  };
  draw();
  const save = btn("Save", { kind: "primary", onClick: async () => {
    const r = normalizeOptions(o);
    const res = await act(save, () => api.updateDrive(d.drive_id, { name: name.trim() || d.name, options: r.options }));
    if (!res) return;
    toast(res.restart_required ? "Saved. Unmount and mount again for mount options to take effect." : "Saved", res.restart_required ? "warn" : "ok", 7000);
    dlg.close(); ctx.reload();
  } });
  dlg.foot.append(btn("Cancel", { onClick: () => dlg.close() }), save);
}

function driveCard(d, ctx) {
  const acct = ctx.data.accounts.find((a) => a.account_id === d.account_id);
  const legacy = !d.managed, mounted = d.managed && d.status === "mounted", transient = ["mounting", "unmounting", "reconnecting"].includes(d.status);
  const why = legacy ? "Not managed by CLOUDPLAY X: it was not mounted by this app" : "";
  const row = h("div", { class: "row-actions wrap" });
  const mk = (label, ic, fn, { kind = "", disabled = false, title = "" } = {}) => { const b = btn(label, { sm: true, ic, kind, disabled: disabled || legacy && label !== "Browse Files" || transient, title: title || (legacy && label !== "Browse Files" ? why : ""), onClick: () => fn(b) }); return b; };
  row.append(...[
    mk("Open Drive", "folder", async (b) => { await act(b, () => api.openDrive(d.drive_id)); }, { disabled: !mounted, title: mounted ? "Open in your file manager" : "The drive is not mounted" }),
    mk("Browse Files", "search", () => ctx.browseTo(d.account_id, d.remote_subpath || ""), { disabled: !acct, title: acct ? "Browse this folder in the cloud file browser" : "Account is not connected" }),
    mk("Unmount", "eject", () => unmountFlow(d, ctx), { kind: "orange", disabled: !(mounted || d.status === "error" || d.status === "stale") }),
    mk("Reconnect", "refresh", async (b) => { if (await act(b, () => api.reconnect(d.drive_id), { success: `${d.name} reconnected` })) ctx.reload(); }, { disabled: !d.managed }),
    mk("Settings", "settings", () => driveSettings(d, ctx), { disabled: !d.managed }),
    canRemoveDrive(d) ? btn("Remove record", { sm: true, title: "Forget this drive entry (cloud data and the local folder are untouched)", onClick: async () => {
      if (!(await confirmAction({ title: "Remove drive record", message: `Remove “${d.name}” from the list? Nothing is deleted from your cloud or your computer.`, confirmLabel: "Remove" }))) return;
      if (await act(null, () => api.deleteDrive(d.drive_id), { success: "Drive record removed" })) ctx.reload(); } }) : null].filter(Boolean));
  return h("div", { class: "drive-card" },
    h("div", { class: "drive-head" }, icon("database"), h("b", null, d.name), driveStatusBadge(d), d.read_only || (d.options && d.options.read_only) ? badge("Read-only", "ok") : badge("Read / write", d.managed ? "warn" : "muted"),
      legacy ? badge("Not managed by CLOUDPLAY X", "muted") : null),
    h("div", { class: "kv" },
      ...[["Provider", d.provider || "—"], ["Remote path", h("span", { class: "mono" }, d.remote_path || "—")], ["Local path", h("span", { class: "mono" }, d.mount_path)],
        ["Last status", d.last_status_at ? ago(d.last_status_at) : "—"]].map(([k, v]) => h("div", { class: "kv-row" }, h("span", { class: "k" }, k), h("span", { class: "v" }, v)))),
    d.last_error ? h("div", { class: "banner bad" }, icon("alert"), d.last_error) : null, row);
}

// ctx: { data, drivesInfo, reload, browseTo, signal }
export function mountsCard(ctx) {
  const { drives, fuse, settings } = ctx.drivesInfo;
  const rcloneOff = !ctx.data.rclone.installed, fuseBad = fuse && fuse.ok === false;
  const noAcct = !ctx.data.accounts.length;
  const reason = rcloneOff ? "rclone is not installed" : fuseBad ? `FUSE3 is not ready: ${fuse.message || ""}` : noAcct ? "Connect an account first" : "";
  const mountB = btn("Mount Drive", { ic: "play", kind: "green", disabled: !!reason, title: reason || "Mount a cloud folder as a local folder", onClick: async () => {
    const dr = await mountWizard({ accounts: ctx.data.accounts });
    if (dr) { toast(`${dr.name} mounted at ${dr.mount_path}`, "ok", 6000); ctx.reload(); } } });
  const body = h("div", { class: "stack" },
    fuseBad ? banner("bad", `Mounting is unavailable: ${fuse.message || "FUSE3 is not ready."}${(fuse.details || []).length ? " " + fuse.details.join(" ") : ""}`, "alert") : null,
    settings ? h("div", { class: "toolbar" }, checkbox("Unmount drives when CLOUDPLAY X quits", settings.unmount_on_exit, async (c) => {
      const r = await act(null, () => api.setCloudSettings({ unmount_on_exit: c }), { success: "Setting saved" });
      if (!r) ctx.reload(); })) : null,
    drives.length ? h("div", { class: "drive-grid" }, drives.map((d) => driveCard(d, ctx)))
      : emptyState("No drives yet", reason ? `Mount Drive is unavailable: ${reason}.` : "Mount a cloud folder to use it like a normal folder.", "database"));
  return card("Mount Manager", "database", body, mountB);
}
