// Reconnect an account whose browser sign-in expired or was revoked (rclone does the sign-in itself).
import { api, describeError } from "../../api.js";
import { h, btn, banner, clear, toast } from "../../ui.js";
import { icon } from "../../icons.js";
import { openDialog } from "./dialog.js";
import { authMessage, isFinalAuth, errorText } from "./logic.js";

const POLL_MS = 1500;

// reconnectAccount(account, { onDone }) -> opens a dialog; onDone(result) runs after the dialog closes.
export function reconnectAccount(a, { onDone } = {}) {
  let alive = true, timer = null, session = null, started = false, result = null, err = "";
  const dlg = openDialog({ title: `Reconnect ${a.name}`, size: "md", onDismiss: () => cancel() });
  const stop = () => { if (timer) { clearTimeout(timer); timer = null; } };
  const finish = () => { alive = false; stop(); dlg.close(); if (onDone) onDone(result); };
  const cancel = async () => {
    stop();
    if (started && session && !isFinalAuth(session)) { try { await api.cancelAuth(a.account_id); } catch { /* already finished */ } }
    finish();
  };

  async function start() {
    try { const r = await api.reconnectAccount(a.account_id); session = r.auth.session; started = true; }
    catch (e) { err = describeError(e); }
    render(); if (session && !isFinalAuth(session)) poll();
  }
  function poll(fails = 0) {
    stop();
    timer = setTimeout(async () => {
      if (!alive) return;
      try {
        session = await api.accountAuth(a.account_id);
        if (session.state === "succeeded") { render(); return verify(); }
        render(); if (!isFinalAuth(session)) poll();
      } catch (e) {
        if (fails >= 2) { session = { state: "failed", message: `Lost contact with the backend: ${describeError(e)}` }; return render(); }
        poll(fails + 1);
      }
    }, POLL_MS);
  }
  async function verify() {                       // after a successful sign-in, prove it works
    try { result = await api.testAccount(a.account_id); } catch (e) { result = { ok: false, error: { message: describeError(e) } }; }
    render();
  }
  function render() {
    if (!alive) return;
    clear(dlg.body); clear(dlg.foot);
    if (err) { dlg.body.append(banner("bad", err, "alert")); dlg.foot.append(btn("Close", { kind: "primary", onClick: finish })); return; }
    if (!session) { dlg.body.append(h("div", { class: "state" }, icon("refresh", "spin"), h("h4", null, "Starting the sign-in…"))); dlg.foot.append(btn("Cancel", { onClick: cancel })); return; }
    const m = authMessage(session);
    if (result) {
      dlg.body.append(result.ok
        ? banner("ok", "Reconnected. This account works again. Your files were not touched.", "check")
        : banner("bad", `Signed in, but the test still failed. ${errorText(result.error)}`, "alert"));
      dlg.foot.append(btn("Done", { kind: "primary", onClick: finish })); return;
    }
    if (session.state === "succeeded") {
      dlg.body.append(h("div", { class: "state" }, icon("refresh", "spin"), h("h4", null, "Signed in — checking the connection…")));
      return;
    }
    dlg.body.append(
      h("p", { class: "help" }, "Your provider’s sign-in page opens in your browser. Approve access there, then come back here. Nothing is deleted."),
      h("div", { class: "auth-box" }, m.busy ? icon("refresh", "spin") : icon("alert"), h("div", null, h("b", null, m.text))),
      session.auth_url && !isFinalAuth(session)
        ? h("a", { class: "btn primary", href: session.auth_url, target: "_blank", rel: "noopener noreferrer" }, icon("link"), "Open sign-in page") : null);
    if (isFinalAuth(session)) dlg.foot.append(btn("Close", { onClick: finish }), btn("Try again", { kind: "primary", onClick: () => { session = null; started = false; err = ""; render(); start(); } }));
    else dlg.foot.append(btn("Cancel sign-in", { onClick: cancel }));
  }
  render(); start();
  return dlg;
}
