// Phase 5.3: cloud api client contract + DOM-free page logic. Run: node --test tests/frontend/
import test from "node:test";
import assert from "node:assert/strict";
import { api, ApiError } from "../../frontend/assets/js/api.js";
import * as L from "../../frontend/assets/js/pages/cloud/logic.js";

const calls = [];
const stub = (status = 200, body = {}) => {
  calls.length = 0;
  globalThis.fetch = async (url, init) => { calls.push({ url, init }); return { ok: status < 300, status, statusText: "X", text: async () => JSON.stringify(body) }; };
};
const last = () => calls[calls.length - 1];
const json = () => JSON.parse(last().init.body);

// ---- api methods: [call, method, url, body] ----
const cases = [
  ["cloudProviders", () => api.cloudProviders(), "GET", "/api/cloud/providers", undefined, { providers: [] }],
  ["cloudRemotes", () => api.cloudRemotes(), "GET", "/api/cloud/remotes", undefined, { remotes: [] }],
  ["importRemote", () => api.importRemote("r1", "R"), "POST", "/api/cloud/remotes/import", { remote_name: "r1", display_name: "R" }, { account: {} }],
  ["renameRemote", () => api.renameRemote(3, "new1"), "POST", "/api/cloud/remotes/3/rename", { new_remote_name: "new1" }, { account: {} }],
  ["accounts", () => api.accounts(), "GET", "/api/cloud/accounts", undefined, { accounts: [] }],
  ["createAccount", () => api.createAccount({ provider: "drive" }), "POST", "/api/cloud/accounts", { provider: "drive" }, { account: {} }],
  ["accountAuth", () => api.accountAuth(4), "GET", "/api/cloud/accounts/4/auth", undefined, { session_id: "s", state: "waiting_for_browser" }],
  ["cancelAuth", () => api.cancelAuth(4), "POST", "/api/cloud/accounts/4/auth/cancel", {}, {}],
  ["testAccount", () => api.testAccount(4), "POST", "/api/cloud/accounts/test", { account_id: 4 }, { ok: true }],
  ["finishAccount", () => api.finishAccount(4), "POST", "/api/cloud/accounts/4/finish", {}, { account: {} }],
  ["updateAccount", () => api.updateAccount(4, { display_name: "x" }), "PUT", "/api/cloud/accounts/4", { display_name: "x" }, { account: {} }],
  ["deleteAccount", () => api.deleteAccount(4), "DELETE", "/api/cloud/accounts/4?confirm=yes", undefined, {}],
  ["localDirs", () => api.localDirs("/home/u"), "GET", "/api/cloud/localdirs?path=%2Fhome%2Fu", undefined, { dirs: [] }],
  ["localDirs(no path)", () => api.localDirs(), "GET", "/api/cloud/localdirs", undefined, { dirs: [] }],
  ["makeLocalDir", () => api.makeLocalDir("/home/u", "m"), "POST", "/api/cloud/localdirs", { parent: "/home/u", name: "m" }, { path: "/home/u/m" }],
  ["drives", () => api.drives(), "GET", "/api/cloud/drives", undefined, { drives: [] }],
  ["mountCheck", () => api.mountCheck({ account_id: 1 }), "POST", "/api/cloud/mount/check", { account_id: 1 }, { checks: [] }],
  ["mount", () => api.mount({ account_id: 1 }), "POST", "/api/cloud/mount", { account_id: 1 }, { drive: {} }],
  ["unmountCheck", () => api.unmountCheck(2), "POST", "/api/cloud/unmount/check", { drive_id: 2 }, { warnings: [] }],
  ["unmount", () => api.unmount(2), "POST", "/api/cloud/unmount", { drive_id: 2, confirm: true }, { drive: {} }],
  ["unmount lazy", () => api.unmount(2, true), "POST", "/api/cloud/unmount", { drive_id: 2, confirm: true, lazy: true }, { drive: {} }],
  ["reconnect", () => api.reconnect(2), "POST", "/api/cloud/reconnect", { drive_id: 2 }, { drive: {} }],
  ["updateDrive", () => api.updateDrive(2, { name: "n" }), "PUT", "/api/cloud/drives/2", { name: "n" }, { drive: {} }],
  ["deleteDrive", () => api.deleteDrive(2), "DELETE", "/api/cloud/drives/2", undefined, {}],
  ["openDrive", () => api.openDrive(2), "POST", "/api/cloud/open", { drive_id: 2 }, {}],
  ["browse", () => api.browse(1, "a b/c", "", false), "GET", "/api/cloud/browse?account_id=1&path=a+b%2Fc&deep=0", undefined, { entries: [] }],
  ["browse deep", () => api.browse(1, "", "x", true), "GET", "/api/cloud/browse?account_id=1&q=x&deep=1", undefined, { entries: [] }],
  ["makeFolder", () => api.makeFolder(1, "p", "n"), "POST", "/api/cloud/folder", { account_id: 1, path: "p", name: "n" }, { path: "p/n" }],
  ["syncToCache", () => api.syncToCache(1, [{ path: "a", is_dir: false }]), "POST", "/api/cloud/sync", { account_id: 1, items: [{ path: "a", is_dir: false }] }, { transfers: [] }],
  ["transfers", () => api.transfers(20), "GET", "/api/cloud/transfers?limit=20", undefined, { transfers: [] }],
  ["transfer", () => api.transfer(9), "GET", "/api/cloud/transfers/9", undefined, { transfer: {} }],
  ["cancelTransfer", () => api.cancelTransfer(9), "POST", "/api/cloud/transfers/9/cancel", {}, { transfer: {} }],
  ["retryTransfer", () => api.retryTransfer(9), "POST", "/api/cloud/transfers/9/retry", {}, { transfer: {} }],
  ["diagnostics", () => api.diagnostics(), "GET", "/api/cloud/diagnostics", undefined, { rclone: {} }],
  ["cloudSettings", () => api.cloudSettings(), "GET", "/api/cloud/settings", undefined, { settings: {} }],
  ["setCloudSettings", () => api.setCloudSettings({ unmount_on_exit: false }), "PUT", "/api/cloud/settings", { unmount_on_exit: false }, { settings: {} }],
];
for (const [name, fn, method, url, body, resp] of cases) {
  test(`api.${name}: ${method} ${url}`, async () => {
    stub(200, resp);
    await fn();
    assert.equal(calls.length, 1);
    assert.equal(last().url, url);
    assert.equal(last().init.method, method);
    if (body === undefined) assert.equal(last().init.body, undefined); else assert.deepEqual(json(), body);
  });
}

test("writes are never retried (POST/PUT/DELETE on a 502)", async () => {
  for (const fn of [() => api.mount({}), () => api.updateDrive(1, {}), () => api.deleteAccount(1), () => api.syncToCache(1, [])]) {
    stub(502, { error: "bad gateway" });
    await assert.rejects(fn());
    assert.equal(calls.length, 1);
  }
});

test("409 busy keeps the backend body (code, howto) on the ApiError", async () => {
  stub(409, { error: "busy", code: "busy", detail: "target is busy", howto: ["Close the file manager"] });
  await assert.rejects(api.unmount(1), (e) => e instanceof ApiError && e.status === 409 && e.body.code === "busy" && e.body.howto.length === 1 && /busy/.test(e.message));
});

test("schema guard rejects a response without the expected key", async () => {
  stub(200, { nope: 1 });
  await assert.rejects(api.drives(), (e) => e.kind === "schema");
});

test("long calls use larger timeouts (timer-based check)", async () => {
  const seen = [];
  const real = globalThis.setTimeout;
  globalThis.setTimeout = (fn, ms, ...a) => { seen.push(ms); return real(fn, ms, ...a); };
  try {
    stub(200, { drive: {} }); await api.mount({});
    stub(200, { ok: true }); await api.testAccount(1);
    stub(200, { entries: [] }); await api.browse(1, "", "x", true);
    stub(200, { drive: {} }); await api.unmount(1);
  } finally { globalThis.setTimeout = real; }
  for (const ms of [45000, 60000, 30000]) assert.ok(seen.includes(ms), `timeout ${ms} used`);
});

// ---- logic ----
test("remote name validation mirrors the backend rule", () => {
  assert.equal(L.validateRemoteName("my_drive-1"), "");
  for (const bad of ["", "-x", "a b", "a:b", "a/b", "x".repeat(41), "é"]) assert.notEqual(L.validateRemoteName(bad), "", bad);
  assert.match(L.validateRemoteName("Drive", ["drive"]), /already exists/);
});
test("slug suggestion is valid and unique", () => {
  assert.equal(L.suggestRemoteName("My Google Drive!"), "My_Google_Drive");
  assert.equal(L.validateRemoteName(L.suggestRemoteName("***")), "");
  assert.equal(L.suggestRemoteName("Work", ["work", "Work_2"]), "Work_3");
});
test("read/write with cache mode off is raised to writes with an explanation", () => {
  const r = L.normalizeOptions({ read_only: false, vfs_cache_mode: "off" });
  assert.equal(r.options.vfs_cache_mode, "writes"); assert.ok(r.note);
  const ro = L.normalizeOptions({});
  assert.deepEqual([ro.options.read_only, ro.options.vfs_cache_mode, ro.note], [true, "off", ""]);
});
test("option values are clamped/sanitised", () => {
  const o = L.normalizeOptions({ dir_cache_time_s: "5", vfs_cache_max_size: "lots", vfs_cache_mode: "bogus", reconnect: "x" }).options;
  assert.deepEqual([o.dir_cache_time_s, o.vfs_cache_max_size, o.vfs_cache_mode, o.reconnect], [10, "1G", "off", "auto"]);
  assert.equal(L.normalizeOptions({ dir_cache_time_s: 99999 }).options.dir_cache_time_s, 3600);
  assert.equal(L.normalizeOptions({ vfs_cache_max_size: "500m" }).options.vfs_cache_max_size, "500M");
});
test("wizard guards: cannot skip authentication or test", () => {
  assert.equal(L.canAdvance("provider", {}).ok, false);
  assert.equal(L.canAdvance("provider", { provider: "drive" }).ok, true);
  assert.equal(L.canAdvance("details", { displayName: "A", remoteName: "bad name" }).ok, false);
  assert.equal(L.canAdvance("details", { displayName: "A", remoteName: "good", taken: ["good"] }).ok, false);
  assert.equal(L.canAdvance("details", { displayName: "A", remoteName: "good" }).ok, true);
  assert.equal(L.canAdvance("auth", { authState: "waiting_for_browser" }).ok, false);
  assert.equal(L.canAdvance("auth", { authState: "succeeded" }).ok, true);
  assert.equal(L.canAdvance("test", { testOk: false }).ok, false);
  assert.equal(L.nextStep(L.ACCOUNT_STEPS, "provider"), "details");
  assert.equal(L.nextStep(L.ACCOUNT_STEPS, "finish"), "finish");
  assert.equal(L.prevStep(L.ACCOUNT_STEPS, "provider"), "provider");
});
test("auth state mapping never claims success early", () => {
  for (const s of ["starting", "waiting_for_browser", "foo"]) assert.notEqual(L.authMessage({ state: s }).kind, "ok");
  assert.equal(L.authMessage({ state: "succeeded" }).kind, "ok");
  assert.equal(L.authMessage({ state: "failed", message: "denied" }).text, "denied");
  assert.equal(L.isFinalAuth({ state: "timeout" }), true);
  assert.equal(L.isFinalAuth({ state: "waiting_for_browser" }), false);
});
test("error code text", () => {
  assert.match(L.errorText({ code: "auth_failed" }), /rejected/);
  assert.match(L.errorText({ code: "weird", message: "m" }), /unknown reason\. m/);
  assert.equal(L.errorText(null), "");
});
test("breadcrumbs, parent and joinPath", () => {
  assert.deepEqual(L.breadcrumbs("a/b"), [{ name: "Root", path: "" }, { name: "a", path: "a" }, { name: "b", path: "a/b" }]);
  assert.equal(L.parentOf("a/b"), "a"); assert.equal(L.parentOf("a"), ""); assert.equal(L.parentOf(""), null);
  assert.equal(L.joinPath("/a/", "b"), "a/b"); assert.equal(L.joinPath("", "b"), "b");
});
test("history back/forward and truncation", () => {
  const h = L.makeHistory({ account: 1, path: "" });
  h.push({ account: 1, path: "a" }); h.push({ account: 1, path: "a/b" });
  assert.equal(h.back().path, "a"); assert.ok(h.canForward());
  h.push({ account: 1, path: "z" });
  assert.equal(h.canForward(), false); assert.equal(h.current.path, "z");
  h.push({ account: 1, path: "z" }); assert.equal(h.back().path, "a");
});
test("filter, file type, folder name validation", () => {
  const e = [{ name: "Report.PDF" }, { name: "notes.txt" }];
  assert.equal(L.filterEntries(e, "pdf").length, 1); assert.equal(L.filterEntries(e, "").length, 2);
  assert.equal(L.fileType({ name: "a.mkv" }), "MKV file"); assert.equal(L.fileType({ name: "d", is_dir: true }), "Folder");
  for (const bad of ["", "a/b", "..", "."]) assert.notEqual(L.validateFolderName(bad), "");
  assert.equal(L.validateFolderName("ok name"), "");
});
test("transfer helpers: percent only when progress is known", () => {
  assert.equal(L.transferPercent({ progress_known: false, percent: 40 }), null);
  assert.equal(L.transferPercent({ progress_known: true, percent: 40 }), 40);
  assert.equal(L.transferPercent({ progress_known: true, percent: 140 }), 100);
  assert.equal(L.anyActive([{ status: "succeeded" }]), false); assert.equal(L.anyActive([{ status: "queued" }]), true);
  assert.equal(L.canCancel({ status: "running" }), true); assert.equal(L.canCancel({ status: "failed" }), false);
  assert.equal(L.canRetry({ status: "failed" }), true); assert.equal(L.canRetry({ status: "succeeded" }), false);
});
test("drive helpers: only unmanaged-or-mounted drives cannot be removed", () => {
  assert.equal(L.canRemoveDrive({ managed: true, status: "unmounted" }), true);
  assert.equal(L.canRemoveDrive({ managed: true, status: "mounted" }), false);
  assert.equal(L.canRemoveDrive({ managed: false, status: "unmounted" }), false);
});
