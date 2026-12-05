// Add Account wizard: Provider -> Details -> Authentication -> Test -> Finish.
import { api, describeError } from "../../api.js";
import { h, btn, badge, banner, toast, clear, kv } from "../../ui.js";
import { icon, providerIcon } from "../../icons.js";
import { openDialog, act, field, textInput, selectInput, checkbox, stepper } from "./dialog.js";
import { ACCOUNT_STEPS, ACCOUNT_STEP_LABELS, suggestRemoteName, validateRemoteName, validateDisplayName,
  authMessage, isFinalAuth, errorText } from "./logic.js";

const POLL_MS = 1500;

// Resolves true when an account was finished (list should refresh), else false.
export function addAccountWizard({ providers, takenRemotes }) {
  return new Promise((resolve) => {
    const st = { step: "provider", provider: null, displayName: "", remoteName: "", remoteEdited: false,
      options: {}, secrets: {}, account: null, session: null, authErr: "", creating: false,
      credentialsDone: false, test: null, testing: false, finished: false };
    let pollTimer = null, alive = true, finishedOk = false;

    const stopPoll = () => { clearTimeout(pollTimer); pollTimer = null; };
    const dlg = openDialog({ title: "Add cloud account", size: "lg", onDismiss: () => cancel() });
    const done = (v) => { alive = false; stopPoll(); dlg.close(); resolve(v); };

    async function cancel() {
      stopPoll();
      if (st.account && !st.finished) {
        try { await api.cancelAuth(st.account.account_id); } catch (err) { toast(`Could not clean up the unfinished account: ${describeError(err)}`, "warn", 7000); }
      }
      done(finishedOk);
    }
    const cancelBtn = (label = "Cancel") => btn(label, { onClick: cancel });

    function render() {
      stopPoll();
      clear(dlg.body); clear(dlg.foot);
      dlg.body.append(stepper(ACCOUNT_STEPS, ACCOUNT_STEP_LABELS, st.step));
      ({ provider: stepProvider, details: stepDetails, auth: stepAuth, test: stepTest, finish: stepFinish })[st.step]();
    }
    const go = (s) => { st.step = s; render(); };

    // ---- 1. provider ----
    function stepProvider() {
      dlg.body.append(h("p", { class: "muted" }, "Choose where your files live. Only providers supported by the installed rclone are shown."));
      const featured = providers.filter((p) => p.featured), others = providers.filter((p) => !p.featured);
      const grid = (list) => h("div", { class: "provider-grid" }, list.map((p) => {
        const b = h("button", { type: "button", class: `provider ${st.provider && st.provider.id === p.id ? "selected" : ""}`, "aria-pressed": st.provider && st.provider.id === p.id ? "true" : "false",
          on: { click: () => { st.provider = p; st.options = {}; st.secrets = {}; render(); } } },
          providerIcon(p.icon), h("b", null, p.label), h("span", null, p.description || ""),
          h("em", null, p.auth === "browser" ? "Sign in with your browser" : "Account details"));
        return b;
      }));
      dlg.body.append(grid(featured));
      if (others.length) dlg.body.append(h("h4", { class: "sect" }, "Other providers"), grid(others));
      dlg.body.append(h("p", { class: "help" }, "Not tested against real accounts of every provider; see Build Status."));
      dlg.foot.append(cancelBtn(), btn("Next", { kind: "primary", disabled: !st.provider, onClick: () => {
        if (!st.displayName) st.displayName = st.provider.label;
        if (!st.remoteEdited) st.remoteName = suggestRemoteName(st.displayName, takenRemotes());
        go("details");
      } }));
    }

    // ---- 2. details ----
    function fieldRow(f) {
      const val = f.type === "password" ? st.secrets[f.name] : st.options[f.name];
      const set = (v) => { if (f.type === "password") st.secrets[f.name] = v; else st.options[f.name] = v; };
      const idn = `f-${f.name}`;
      let input;
      if (f.type === "bool") return h("div", { class: "field" }, checkbox(f.label || f.name, val === undefined ? f.default === true || f.default === "true" : val === true || val === "true", (c) => set(c ? "true" : "false"), f.help));
      if (f.type === "enum") {
        const opts = [{ value: "", label: f.default ? `Default (${f.default})` : "Default" }, ...(f.choices || []).map((c) => ({ value: c.value, label: c.value }))];
        input = selectInput(opts, val || "", set, idn);
      } else input = textInput(val ?? "", { id: idn, type: f.type === "password" ? "password" : "text", placeholder: f.default ? String(f.default) : "", onInput: set });
      return field(`${f.label || f.name}${f.required ? " *" : ""}`, input, { id: idn, help: f.help });
    }
    function missingRequired() {
      const f = (st.provider.fields || []).find((x) => x.required && !x.advanced && x.type !== "bool" &&
        !String((x.type === "password" ? st.secrets[x.name] : st.options[x.name]) ?? "").trim());
      return f ? `“${f.label || f.name}” is required.` : "";
    }
    function stepDetails() {
      const p = st.provider, fields = p.fields || [];
      const err = h("div", { class: "err" });
      const rn = textInput(st.remoteName, { id: "remote-name", maxlength: 40, onInput: (v) => { st.remoteEdited = true; st.remoteName = v; check(); } });
      const dn = textInput(st.displayName, { id: "display-name", maxlength: 80, onInput: (v) => {
        st.displayName = v; if (!st.remoteEdited) { st.remoteName = suggestRemoteName(v, takenRemotes()); rn.value = st.remoteName; } check(); } });
      const nextB = btn("Continue", { kind: "primary", onClick: () => begin() });
      function check() {
        const e = validateDisplayName(st.displayName) || validateRemoteName(st.remoteName, takenRemotes()) || missingRequired();
        err.textContent = e; nextB.disabled = !!e;
      }
      dlg.body.append(
        h("div", { class: "prov-head" }, providerIcon(p.icon), h("b", null, p.label), badge(p.auth === "browser" ? "Browser sign-in" : "Account details", "info")),
        field("Display name", dn, { id: "display-name", help: "Shown in CLOUDPLAY X." }),
        field("Remote name", rn, { id: "remote-name", help: "Internal name. Letters, digits, _ and - only; must be unique." }),
        ...fields.filter((f) => !f.advanced).map(fieldRow));
      const adv = fields.filter((f) => f.advanced);
      if (adv.length) dlg.body.append(h("details", { class: "adv" }, h("summary", null, "Advanced options (optional)"), adv.map(fieldRow)));
      if (p.auth === "credentials") dlg.body.append(h("p", { class: "help" }, "Passwords are sent once to the local backend, stored by rclone, and never kept in this page."));
      dlg.body.append(err);
      dlg.foot.append(btn("Back", { onClick: () => go("provider") }), cancelBtn(), nextB);
      check();
    }

    // ---- 3. authentication ----
    function payload() {
      const opts = {};
      for (const [k, v] of Object.entries(st.options)) if (v !== "" && v !== undefined && v !== null) opts[k] = String(v);
      const sec = {};
      for (const [k, v] of Object.entries(st.secrets)) if (v) sec[k] = String(v);
      return { provider: st.provider.id, remote_name: st.remoteName, display_name: st.displayName.trim(), options: opts, secrets: sec };
    }
    async function begin() {
      st.authErr = ""; st.session = null; st.creating = true; st.credentialsDone = false;
      go("auth");
      let res;
      try { res = await api.createAccount(payload()); }
      catch (err) { st.creating = false; st.authErr = describeError(err); st.secrets = {}; if (alive && st.step === "auth") stepAuthRender(); return; }
      st.secrets = {};                       // never keep secrets after submit
      st.creating = false;
      if (!alive) return;
      st.account = res.account;
      if (res.auth && res.auth.required) st.session = res.auth.session; else st.credentialsDone = true;
      if (st.step === "auth") stepAuthRender();
    }
    function stepAuth() { stepAuthRender(); }
    function stepAuthRender() {
      stopPoll();
      clear(dlg.body); clear(dlg.foot);
      dlg.body.append(stepper(ACCOUNT_STEPS, ACCOUNT_STEP_LABELS, "auth"));
      const retry = btn("Try again", { kind: "primary", onClick: () => retryAuth() });
      if (st.creating) {
        dlg.body.append(h("div", { class: "state" }, icon("refresh", "spin"), h("h4", null, "Setting up the account…")));
        dlg.foot.append(cancelBtn()); return;
      }
      if (st.authErr) {
        dlg.body.append(banner("bad", st.authErr, "alert"));
        dlg.foot.append(btn("Back", { onClick: () => go("details") }), cancelBtn()); return;
      }
      if (st.credentialsDone) {
        dlg.body.append(banner("ok", "The remote was created. Next, test that it can be reached.", "check"));
        dlg.foot.append(cancelBtn(), btn("Next: Test Connection", { kind: "primary", onClick: () => go("test") })); return;
      }
      const s = st.session || { state: "starting" };
      const m = authMessage(s);
      dlg.body.append(
        h("div", { class: "auth-box" }, m.busy ? icon("refresh", "spin") : icon(m.kind === "ok" ? "check" : "alert"), h("div", null, h("b", null, m.text),
          s.state === "waiting_for_browser" ? h("p", { class: "help" }, "Your browser should open automatically. If it did not, use the button below.") : null)),
        s.auth_url && !isFinalAuth(s) ? h("a", { class: "btn primary", href: s.auth_url, target: "_blank", rel: "noopener noreferrer" }, icon("link"), "Open sign-in page") : null,
        m.kind === "bad" || m.kind === "warn" ? banner(m.kind, m.text, "alert") : null);
      if (s.state === "succeeded") {
        dlg.foot.append(cancelBtn(), btn("Next: Test Connection", { kind: "primary", onClick: () => go("test") }));
      } else if (isFinalAuth(s)) {
        dlg.foot.append(cancelBtn(), retry);
      } else {
        dlg.foot.append(cancelBtn("Cancel sign-in"));
        schedulePoll();
      }
    }
    async function retryAuth() {
      if (st.account) { try { await api.cancelAuth(st.account.account_id); } catch { /* already gone */ } st.account = null; }
      if (st.provider.auth === "browser") begin(); else go("details");
    }
    function schedulePoll(fails = 0) {
      stopPoll();
      pollTimer = setTimeout(async () => {
        if (!alive || st.step !== "auth" || !st.account) return;
        try {
          st.session = await api.accountAuth(st.account.account_id);
          if (!alive || st.step !== "auth") return;
          if (isFinalAuth(st.session)) return stepAuthRender();
          stepAuthRender(); // re-renders and re-schedules
        } catch (err) {
          if (!alive || st.step !== "auth") return;
          if (fails >= 2) { st.session = { state: "failed", message: `Lost contact with the backend: ${describeError(err)}` }; return stepAuthRender(); }
          schedulePoll(fails + 1);
        }
      }, POLL_MS);
    }

    // ---- 4. test ----
    function stepTest() {
      const out = h("div", { class: "test-out" });
      const showResult = () => {
        clear(out);
        if (st.testing) return out.append(h("div", { class: "state" }, icon("refresh", "spin"), h("h4", null, "Testing the connection…"), h("p", null, "A read-only request is sent to the provider.")));
        const r = st.test;
        if (!r) return out.append(h("p", { class: "muted" }, "Press Test Connection to check that CLOUDPLAY X can read this account. Nothing is changed in your cloud."));
        out.append(banner(r.ok ? "ok" : "bad", r.ok ? "Connection works." : "Connection failed.", r.ok ? "check" : "alert"),
          kv([["Status", r.ok ? badge("Connected", "ok") : badge("Failed", "bad")], ["Provider", st.provider.label], ["Remote name", h("span", { class: "mono" }, r.remote_name || st.remoteName)],
            ["Account accessible", r.accessible ? "Yes" : "No"], ["Response time", r.latency_ms != null ? `${r.latency_ms} ms` : "—"],
            ["Folders at root", r.root_entries != null ? String(r.root_entries) : "—"],
            r.quota ? ["Storage", `${fmt(r.quota.used)} used of ${fmt(r.quota.total)}`] : ["Storage", "Not reported by this provider"]]),
          r.error ? h("div", { class: "banner bad" }, icon("alert"), h("div", null, h("b", null, errorText(r.error)), r.error.hint ? h("p", { class: "help" }, r.error.hint) : null)) : null);
      };
      dlg.body.append(out);
      const tb = btn(st.test ? "Test again" : "Test Connection", { kind: "primary", disabled: st.testing, onClick: async () => {
        st.testing = true; render();
        try { st.test = await api.testAccount(st.account.account_id); }
        catch (err) { st.test = { ok: false, accessible: false, error: { code: "unknown", message: describeError(err) } }; }
        st.testing = false; if (alive) render();
      } });
      showResult();
      dlg.foot.append(cancelBtn(), tb, btn("Next", { kind: "primary", disabled: !(st.test && st.test.ok), onClick: () => go("finish") }));
    }

    // ---- 5. finish ----
    function stepFinish() {
      if (st.finished) {
        dlg.body.append(h("div", { class: "state" }, icon("check"), h("h4", null, "Account connected"),
          h("p", null, `${st.displayName} is now listed under Connected Accounts. You can mount it as a drive or browse its files.`)));
        dlg.foot.append(btn("Close", { kind: "primary", onClick: () => done(true) }));
        return;
      }
      dlg.body.append(h("p", null, "Everything checks out. Finish to add this account to CLOUDPLAY X."),
        kv([["Display name", st.displayName], ["Provider", st.provider.label], ["Remote name", h("span", { class: "mono" }, st.remoteName)]]));
      const fb = btn("Finish", { kind: "green", onClick: async () => {
        const r = await act(fb, () => api.finishAccount(st.account.account_id));
        if (r) { st.finished = true; finishedOk = true; render(); }
      } });
      dlg.foot.append(btn("Back", { onClick: () => go("test") }), cancelBtn(), fb);
    }
    const fmt = (n) => (n == null ? "—" : `${(n / 1024 ** 3).toFixed(1)} GB`);
    render();
  });
}
