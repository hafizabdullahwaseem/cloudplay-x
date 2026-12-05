// Frontend action error handling: api.js is the only network layer, so the
// error contract the pages rely on (status/kind/detail) is verified here with
// a stubbed fetch.  Run: node --test tests/frontend/
import test from "node:test";
import assert from "node:assert/strict";
import { api, ApiError, describeError, request, setShutdownToken, canQuit } from "../../frontend/assets/js/api.js";

const reply = (status, body) => async () => ({
  ok: status >= 200 && status < 300, status, statusText: "X",
  text: async () => (body === undefined ? "" : typeof body === "string" ? body : JSON.stringify(body)),
});
const calls = [];
const stub = (fn) => { globalThis.fetch = async (url, init) => { calls.push({ url, init }); return fn(url, init); }; };

test("evictBlock posts the exact block_id as JSON", async () => {
  stub(reply(200, { ok: true, status: "evicted" }));
  calls.length = 0;
  const r = await api.evictBlock(7);
  assert.equal(r.status, "evicted");
  assert.deepEqual(JSON.parse(calls[0].init.body), { block_id: 7 });
  assert.equal(calls[0].url, "/api/evict");
});

test("409 protected eviction surfaces status and backend detail", async () => {
  stub(reply(409, { ok: false, error: "eviction refused", detail: "file is outside the cache directory", status: "protected" }));
  await assert.rejects(api.evictBlock(3), (e) => {
    assert.ok(e instanceof ApiError);
    assert.equal(e.status, 409);
    assert.equal(e.kind, "http");
    assert.match(describeError(e), /outside the cache directory/);
    return true;
  });
});

test("404 and 500 are reported, not swallowed", async () => {
  stub(reply(404, { error: "not found", detail: "no such cache block" }));
  await assert.rejects(api.evictBlock(1), (e) => e.status === 404 && /no such cache block/.test(describeError(e)));
  stub(reply(500, { error: "eviction failed", detail: "could not delete file (PermissionError)" }));
  await assert.rejects(api.evictBlock(1), (e) => e.status === 500 && /PermissionError/.test(describeError(e)));
});

test("401 becomes an auth error so the UI can ask for the key", async () => {
  stub(reply(401, { error: "unauthorized" }));
  await assert.rejects(api.pin(1, "skill"), (e) => e.kind === "auth" && e.status === 401);
});

test("pin budget rejection carries the machine code body detail", async () => {
  stub(reply(409, { error: "cache conflict", code: "budget_exceeded", detail: "only 0 bytes remain" }));
  await assert.rejects(api.pin(1, "ai_model"), (e) => e.status === 409 && /only 0 bytes remain/.test(e.message));
});

test("writes are never retried", async () => {
  calls.length = 0;
  stub(reply(502, { error: "bad gateway" }));
  await assert.rejects(api.pin(1, "game"));
  assert.equal(calls.length, 1);
});

test("offline fetch failure becomes kind=offline", async () => {
  globalThis.fetch = async () => { throw new TypeError("fetch failed"); };
  await assert.rejects(request("POST", "/api/evict", { body: { block_id: 1 } }), (e) => e.kind === "offline");
});

test("schema guard rejects a malformed agents response", async () => {
  stub(reply(200, { agents: "nope" }));
  await assert.rejects(api.agents({ retry: false }), (e) => e.kind === "schema");
});

test("dependencies call hits the per-agent endpoint", async () => {
  stub(reply(200, { dependencies: [] }));
  calls.length = 0;
  await api.dependencies(5);
  assert.equal(calls[0].url, "/api/agents/5/dependencies");
});

test("invalid JSON from the backend is a parse error", async () => {
  stub(reply(200, "<html>"));
  await assert.rejects(api.cache({ retry: false }), (e) => e.kind === "parse");
});

test("shutdown token is held in memory and sent only to /api/shutdown", async () => {
  setShutdownToken(null);
  assert.equal(canQuit(), false);
  setShutdownToken("tok-123");
  assert.equal(canQuit(), true);
  stub(reply(200, { ok: true }));
  calls.length = 0;
  await api.quit();
  assert.equal(calls[0].url, "/api/shutdown");
  assert.equal(calls[0].init.headers["X-CloudPlay-Shutdown"], "tok-123");
  stub(reply(200, { ok: true }));
  calls.length = 0;
  await api.ping();
  assert.equal(calls[0].url, "/api/ping");
  assert.equal(JSON.stringify(calls[0].init?.headers || {}).includes("tok-123"), false);
  setShutdownToken(null);
});

test("cache verify/lock/touch post exact payloads", async () => {
  stub(reply(200, { ok: true, state: "Verified" }));
  calls.length = 0;
  await api.verifyBlock(4);
  await api.verifyAsset("ai_model", 2);
  await api.lockBlock(4, true);
  await api.touchBlock(4);
  assert.deepEqual(calls.map((c) => c.url), ["/api/cache/verify", "/api/cache/verify", "/api/cache/lock", "/api/cache/touch"]);
  assert.deepEqual(JSON.parse(calls[1].init.body), { asset_type: "ai_model", asset_id: 2 });
  assert.deepEqual(JSON.parse(calls[2].init.body), { block_id: 4, locked: true });
});
