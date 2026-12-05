// In-app graphical folder pickers (a web page cannot open a native chooser that returns a path).
import { api } from "../../api.js";
import { h, btn, clear, emptyState, errorState } from "../../ui.js";
import { icon } from "../../icons.js";
import { openDialog, act, field, textInput } from "./dialog.js";
import { breadcrumbs, parentOf, validateFolderName } from "./logic.js";

const crumbBar = (items, go) => h("div", { class: "crumbs" }, items.flatMap((c, i) => [
  i ? h("span", { class: "sep" }, "/") : null,
  h("button", { type: "button", class: "crumb", on: { click: () => go(c.path) } }, c.name)]));

// Local folder picker. Resolves with the chosen absolute path or null.
export function pickLocalFolder({ start, suggested } = {}) {
  return new Promise((resolve) => {
    let cur = null;
    const dlg = openDialog({ title: "Choose a local folder", size: "md", onDismiss: () => fin(null) });
    const fin = (v) => { dlg.close(); resolve(v); };
    const list = h("div", { class: "picker-list" });
    const head = h("div");
    const selectB = btn("Use this folder", { kind: "primary", disabled: true, onClick: () => fin(cur.path) });
    async function load(path) {
      clear(list).append(h("div", { class: "skeleton", style: "width:80%;margin:10px 0" }));
      try {
        const d = await api.localDirs(path);
        if (!dlg.isOpen()) return;
        cur = d;
        selectB.disabled = !d.writable;
        selectB.title = d.writable ? "" : "This folder is not writable";
        const rootsRow = h("div", { class: "chip-row" }, (d.roots || []).map((r) => h("button", { type: "button", class: "chip", on: { click: () => load(r.path) } }, icon("folder"), r.label)));
        clear(head).append(rootsRow, h("div", { class: "mono picker-path", title: d.path }, d.path));
        clear(list);
        if (d.parent) list.append(h("button", { type: "button", class: "picker-row", on: { click: () => load(d.parent) } }, icon("up"), h("span", null, "..  (parent folder)")));
        if (!d.dirs.length) list.append(emptyState("No sub-folders", "Use New folder to create one, or choose this folder.", "folder"));
        for (const x of d.dirs) {
          const row = h("button", { type: "button", class: "picker-row", disabled: x.selectable === false ? true : null, title: x.writable ? x.path : `${x.path} (not writable)`, on: { click: () => load(x.path) } },
            icon("folder"), h("span", null, x.name), x.writable ? null : h("em", { class: "faint" }, "read-only"));
          list.append(row);
        }
      } catch (err) { clear(list).append(errorState(err, () => load(path))); }
    }
    const newB = btn("New folder", { ic: "newfolder", onClick: async () => {
      const name = await askName("New folder", "Folder name");
      if (!name) return;
      const r = await act(newB, () => api.makeLocalDir(cur.path, name), { success: "Folder created" });
      if (r) load(r.path);
    } });
    dlg.body.append(head, list);
    if (suggested) dlg.body.append(h("p", { class: "help" }, "Suggested location: ", h("span", { class: "mono" }, suggested)));
    dlg.foot.append(btn("Cancel", { onClick: () => fin(null) }), newB, selectB);
    load(start || suggested || "");
  });
}

// Remote folder picker (cloud directories only). Resolves with a sub-path ("" = root) or null.
export function pickRemoteFolder({ accountId, start = "" }) {
  return new Promise((resolve) => {
    let path = start;
    const dlg = openDialog({ title: "Choose a cloud folder", size: "md", onDismiss: () => fin(null) });
    const fin = (v) => { dlg.close(); resolve(v); };
    const crumbs = h("div"), list = h("div", { class: "picker-list" });
    async function load(p) {
      path = p;
      clear(crumbs).append(crumbBar(breadcrumbs(p), load));
      clear(list).append(h("div", { class: "skeleton", style: "width:70%;margin:10px 0" }));
      try {
        const d = await api.browse(accountId, p);
        if (!dlg.isOpen()) return;
        clear(list);
        const dirs = d.entries.filter((e) => e.is_dir);
        if (parentOf(p) !== null) list.append(h("button", { type: "button", class: "picker-row", on: { click: () => load(parentOf(p)) } }, icon("up"), h("span", null, ".. (parent folder)")));
        if (!dirs.length) list.append(emptyState("No sub-folders here", "You can mount this folder.", "folder"));
        for (const e of dirs) list.append(h("button", { type: "button", class: "picker-row", on: { click: () => load(e.path) } }, icon("folder"), h("span", null, e.name)));
      } catch (err) { clear(list).append(errorState(err, () => load(p))); }
    }
    dlg.body.append(crumbs, list);
    dlg.foot.append(btn("Cancel", { onClick: () => fin(null) }), btn("Use this folder", { kind: "primary", onClick: () => fin(path) }));
    load(start);
  });
}

// Small text prompt dialog. Resolves with the validated name or null.
export function askName(title, label, { initial = "", validate = validateFolderName } = {}) {
  return new Promise((resolve) => {
    const dlg = openDialog({ title, size: "sm", onDismiss: () => fin(null) });
    const fin = (v) => { dlg.close(); resolve(v); };
    const err = h("div", { class: "err" });
    const input = textInput(initial, { id: "ask-name", maxlength: 200 });
    const ok = btn("Create", { kind: "primary", onClick: () => { const e = validate(input.value); if (e) { err.textContent = e; return; } fin(input.value.trim()); } });
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") ok.click(); });
    dlg.body.append(field(label, input, { id: "ask-name" }), err);
    dlg.foot.append(btn("Cancel", { onClick: () => fin(null) }), ok);
    input.focus();
  });
}
