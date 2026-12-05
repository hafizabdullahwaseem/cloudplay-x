// Cloud File Browser: browse, search, new folder, copy into the local cache. No delete/upload/move.
import { api } from "../../api.js";
import { reconnectAccount } from "./reconnect.js";
import { h, btn, badge, card, table, bytes, ago, clear, emptyState, errorState, banner } from "../../ui.js";
import { icon } from "../../icons.js";
import { act, selectInput } from "./dialog.js";
import { askName } from "./folderpicker.js";
import { breadcrumbs, parentOf, makeHistory, filterEntries, fileType, validateFolderName } from "./logic.js";

// ctx: { data, onQueued, signal }.  Returns { el, goTo, destroy }.
export function fileBrowser(ctx) {
  const accounts = ctx.data.accounts;
  const st = { account: accounts[0] ? accounts[0].account_id : null, path: "", entries: [], truncated: false, filter: "", deep: false, q: "", selected: new Map(), loading: false, error: null };
  const hist = makeHistory({ account: st.account, path: "" });
  let ctrl = null, alive = true;
  const body = h("div"), bar = h("div", { class: "toolbar browser-bar" }), crumbs = h("div", { class: "crumbs" }), host = h("div");

  async function load(push = true) {
    ctrl?.abort(); ctrl = new AbortController();
    st.loading = true; st.error = null; st.selected.clear(); paint();
    try {
      const d = await api.browse(st.account, st.path, st.deep ? st.q : "", st.deep && !!st.q, { signal: ctrl.signal });
      if (!alive) return;
      st.entries = d.entries; st.truncated = !!d.truncated;
    } catch (err) { if (err && err.name === "AbortError" || !alive) return; st.error = err; st.entries = []; }
    st.loading = false;
    if (push) hist.push({ account: st.account, path: st.path });
    paint();
  }
  const open = (account, path, push = true) => { st.account = account; st.path = path || ""; st.filter = ""; st.q = ""; if (push) hist.push({ account, path: st.path }); load(false); };
  const goHist = (loc) => { st.account = loc.account; st.path = loc.path; load(false); };

  function toolbar() {
    clear(bar);
    if (!accounts.length) return;
    const sel = selectInput(accounts.map((a) => ({ value: String(a.account_id), label: a.name })), String(st.account), (v) => open(Number(v), ""), "bacct");
    sel.classList.add("sel-auto");
    const search = h("input", { class: "input grow", type: "search", placeholder: st.deep ? "Search subfolders (press Enter)" : "Filter this folder", value: st.deep ? st.q : st.filter, "aria-label": "Search files" });
    search.addEventListener("input", () => { if (!st.deep) { st.filter = search.value; paintTable(); } else st.q = search.value; });
    search.addEventListener("keydown", (e) => { if (e.key === "Enter" && st.deep) { st.q = search.value; load(false); } });
    const deep = h("input", { type: "checkbox" }); deep.checked = st.deep;
    deep.addEventListener("change", () => { st.deep = deep.checked; st.filter = ""; st.q = ""; if (!st.deep) load(false); else paint(); });
    const copyB = btn(`Copy to local cache${st.selected.size ? ` (${st.selected.size})` : ""}`, { ic: "download", kind: "primary", disabled: !st.selected.size, title: st.selected.size ? "Copy the selected items from the cloud into the local cache" : "Select files or folders first", onClick: async () => {
      const items = [...st.selected.values()].map((e) => ({ path: e.path, is_dir: e.is_dir }));
      const r = await act(copyB, () => api.syncToCache(st.account, items), { success: (x) => `${x.transfers.length} transfer${x.transfers.length === 1 ? "" : "s"} queued` });
      if (r) { st.selected.clear(); paint(); ctx.onQueued(); } } });
    bar.append(sel,
      btn("", { ic: "left", sm: true, disabled: !hist.canBack(), title: "Back", onClick: () => goHist(hist.back()) }),
      btn("", { ic: "right", sm: true, disabled: !hist.canForward(), title: "Forward", onClick: () => goHist(hist.forward()) }),
      btn("", { ic: "up", sm: true, disabled: parentOf(st.path) === null, title: "Up one folder", onClick: () => open(st.account, parentOf(st.path)) }),
      btn("", { ic: "refresh", sm: true, title: "Refresh this folder", onClick: () => load(false) }),
      search, h("label", { class: "check" }, deep, h("span", null, "Search subfolders")),
      btn("New folder", { ic: "newfolder", sm: true, title: "Create a folder in the cloud here", onClick: async () => {
        const name = await askName("New cloud folder", "Folder name", { validate: validateFolderName });
        if (!name) return;
        if (await act(null, () => api.makeFolder(st.account, st.path, name), { success: "Folder created" })) load(false); } }),
      copyB,
      btn("Upload", { sm: true, disabled: true, unavailable: true, title: "Not available in this version" }));
  }
  function crumbBar() {
    clear(crumbs);
    breadcrumbs(st.path).forEach((c, i) => { if (i) crumbs.append(h("span", { class: "sep" }, "/")); crumbs.append(h("button", { type: "button", class: "crumb", on: { click: () => open(st.account, c.path) } }, c.name)); });
  }
  function badges(e) {
    return h("span", { class: "row-actions" }, badge("Cloud original", "info"), e.cached ? badge("Local cached copy", "ok") : null,
      e.mounted_path ? h("span", { title: e.mounted_path }, badge("Mounted", "purple")) : null, e.pinned ? badge("Pinned asset", "warn") : null);
  }
  function paintTable() {
    clear(host);
    if (!accounts.length) return host.append(emptyState("No connected account", "Connect an account to browse its files.", "cloud"));
    if (st.loading) return host.append(h("div", { class: "skeleton", style: "width:70%;margin:14px 0" }), h("div", { class: "skeleton", style: "width:55%;margin:14px 0" }));
    if (st.error && st.error.body && st.error.body.code === "auth_expired") {
      const acct = accounts.find((a) => a.account_id === st.account);
      return host.append(h("div", { class: "state error", role: "alert" }, icon("alert"),
        h("h4", null, "Sign-in expired"),
        h("p", null, "The sign-in for this account has expired or was revoked. Reconnect it to browse your files. Nothing was deleted."),
        acct ? btn("Reconnect account", { kind: "primary", ic: "refresh", onClick: () => reconnectAccount(acct, { onDone: () => ctx.reload() }) }) : null));
    }
    if (st.error) return host.append(errorState(st.error, () => load(false)));
    const rows = st.deep ? st.entries : filterEntries(st.entries, st.filter);
    host.append(...[
      st.truncated ? banner("warn", "Only the first entries are shown. Use search to narrow down.", "alert") : null,
      table([
        { label: "", render: (e) => { const c = h("input", { type: "checkbox", "aria-label": `Select ${e.name}` }); c.checked = st.selected.has(e.path);
          c.addEventListener("change", () => { c.checked ? st.selected.set(e.path, e) : st.selected.delete(e.path); toolbar(); }); return c; } },
        { label: "Name", render: (e) => e.is_dir
          ? h("button", { type: "button", class: "linklike", on: { click: () => open(st.account, e.path) } }, icon("folder"), e.name)
          : h("span", { class: "fname" }, icon("file"), e.name, st.deep ? h("em", { class: "faint" }, ` ${e.path}`) : null) },
        { label: "Type", render: fileType }, { label: "Size", cls: "right", render: (e) => (e.is_dir ? "—" : bytes(e.size)) },
        { label: "Modified", render: (e) => (e.modified ? ago(e.modified) : "—") }, { label: "Where", render: badges }],
      rows, { empty: emptyState(st.filter || st.q ? "No matches" : "This folder is empty", st.filter || st.q ? "Try a different search." : "Nothing is stored here yet.", "folder") })].filter(Boolean));
  }
  function paint() { toolbar(); crumbBar(); paintTable(); }
  body.append(bar, crumbs, host);
  const c = card("Cloud File Browser", "folder", body);
  if (accounts.length) load(false); else paint();
  return { el: c, goTo: (account, path) => { open(account, path); c.scrollIntoView?.({ block: "start" }); }, destroy() { alive = false; ctrl?.abort(); } };
}
