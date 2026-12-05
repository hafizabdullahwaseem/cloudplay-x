// Cloud Storage page (Phase 5.3): accounts, wizard, remotes, mounts, browser, transfers, diagnostics.
import { api } from "../api.js";
import { h, hero, banner, loadInto } from "../ui.js";
import { accountsCard, remotesCard } from "./cloud/accounts.js";
import { mountsCard } from "./cloud/mounts.js";
import { fileBrowser } from "./cloud/browser.js";
import { transfersCard } from "./cloud/transfers.js";
import { diagnosticsCard } from "./cloud/diagnostics.js";

export default async function mount(host, { signal }) {
  const area = h("div", { class: "page" });
  host.append(hero("Cloud Storage", "Connect accounts, mount drives and browse your cloud files without a terminal.", "Your Cloud. Your Control.", "cloud"), area);
  let parts = [];
  const destroyParts = () => { parts.forEach((p) => p.destroy && p.destroy()); parts = []; };
  let rerun;
  const reload = () => rerun && rerun();

  const fetchAll = async (s) => {
    const [data, drivesInfo] = await Promise.all([api.cloud({ signal: s }), api.drives({ signal: s }).catch((e) => ({ drives: [], error: e }))]);
    return { data, drivesInfo };
  };
  const render = ({ data, drivesInfo }) => {
    destroyParts();
    if (!drivesInfo.drives) drivesInfo.drives = [];
    const ctx = { data, drivesInfo, reload, signal, browseTo: (a, p) => browser.goTo(a, p), onQueued: () => transfers.refresh() };
    const browser = fileBrowser(ctx), transfers = transfersCard(ctx);
    parts.push(browser, transfers);
    return h("div", { class: "page" },
      !data.rclone.installed ? banner("bad", "rclone is not installed. Install it (sudo apt install rclone) to connect accounts, mount drives and transfer files.", "alert") : null,
      drivesInfo.error ? banner("warn", "Mount status could not be loaded. Accounts and browsing still work.", "alert") : null,
      accountsCard(ctx), remotesCard(ctx), mountsCard(ctx), browser.el, transfers.el, diagnosticsCard(ctx));
  };
  rerun = await loadInto(area, fetchAll, render, { signal });
  return { destroy() { destroyParts(); } };
}
