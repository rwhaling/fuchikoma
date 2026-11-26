import { test } from "node:test";
import assert from "node:assert/strict";
import worker, { authorised, handleNotify, safeEqual } from "../src/index.js";

const ENV = { PUSH_SECRET: "push-secret-xyz", RUNPOD_KEY: "rk", RUNPOD_ENDPOINT_ID: "ep123" };

function notify(body, path = "/_matrix/push/v1/notify") {
  return new Request(`https://relay.example${path}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: typeof body === "string" ? body : JSON.stringify(body),
  });
}

function pushBody({ secret = ENV.PUSH_SECRET, event_id = "$ev1" } = {}) {
  return {
    notification: {
      event_id,
      room_id: "!room:example.org",
      counts: { unread: 1 },
      devices: [{ app_id: "fuchikoma.relay", pushkey: "fuchikoma-relay-1", data: { secret } }],
    },
  };
}

function fakeCtx() {
  const pending = [];
  return { pending, waitUntil: (p) => pending.push(p) };
}

function fakeFetch() {
  const calls = [];
  const impl = async (url, init) => {
    calls.push({ url, init });
    return new Response(JSON.stringify({ id: "job1", status: "IN_QUEUE" }), { status: 200 });
  };
  return { calls, impl };
}

test("safeEqual", () => {
  assert.equal(safeEqual("abc", "abc"), true);
  assert.equal(safeEqual("abc", "abd"), false);
  assert.equal(safeEqual("abc", "abcd"), false);
  assert.equal(safeEqual("", ""), false);
  assert.equal(safeEqual(undefined, "x"), false);
});

test("authorised via data.secret or path suffix", () => {
  const base = new URL("https://r/_matrix/push/v1/notify");
  assert.equal(authorised(base, pushBody(), ENV.PUSH_SECRET), true);
  assert.equal(authorised(base, pushBody({ secret: "wrong" }), ENV.PUSH_SECRET), false);
  const withPath = new URL(`https://r/_matrix/push/v1/notify/${ENV.PUSH_SECRET}`);
  assert.equal(authorised(withPath, { notification: {} }, ENV.PUSH_SECRET), true);
  assert.equal(authorised(base, pushBody(), undefined), false);
});

test("valid push wakes runpod and answers rejected: []", async () => {
  const ctx = fakeCtx();
  const f = fakeFetch();
  const res = await handleNotify(notify(pushBody()), ENV, ctx, f.impl);
  assert.equal(res.status, 200);
  assert.deepEqual(await res.json(), { rejected: [] });
  await Promise.all(ctx.pending);
  assert.equal(f.calls.length, 1);
  assert.equal(f.calls[0].url, "https://api.runpod.ai/v2/ep123/run");
  assert.equal(f.calls[0].init.headers.authorization, "Bearer rk");
  const sent = JSON.parse(f.calls[0].init.body);
  assert.deepEqual(sent, {
    input: { source: "matrix", reason: "push", event_id: "$ev1", room_id: "!room:example.org" },
  });
});

test("bad secret is 401 and does not call runpod", async () => {
  const ctx = fakeCtx();
  const f = fakeFetch();
  const res = await handleNotify(notify(pushBody({ secret: "nope" })), ENV, ctx, f.impl);
  assert.equal(res.status, 401);
  assert.equal(ctx.pending.length, 0);
});

test("badge-only notification (no event_id) is acknowledged without waking", async () => {
  const ctx = fakeCtx();
  const f = fakeFetch();
  const body = pushBody();
  delete body.notification.event_id;
  const res = await handleNotify(notify(body), ENV, ctx, f.impl);
  assert.deepEqual(await res.json(), { rejected: [] });
  assert.equal(ctx.pending.length, 0);
});

test("malformed path secret is 401, not a throw", async () => {
  const base = new URL("https://r/_matrix/push/v1/notify/%ZZ");
  assert.equal(authorised(base, { notification: {} }, ENV.PUSH_SECRET), false);
  const ctx = fakeCtx();
  const res = await handleNotify(notify({ notification: { event_id: "$x" } }, "/_matrix/push/v1/notify/%ZZ"), ENV, ctx, fakeFetch().impl);
  assert.equal(res.status, 401);
  assert.equal(ctx.pending.length, 0);
});

test("non-JSON body is 400", async () => {
  const res = await handleNotify(notify("not json"), ENV, fakeCtx(), fakeFetch().impl);
  assert.equal(res.status, 400);
});

test("routing: health, 404, 405", async () => {
  const ctx = fakeCtx();
  assert.equal((await worker.fetch(new Request("https://r/health"), ENV, ctx)).status, 200);
  assert.equal((await worker.fetch(new Request("https://r/other"), ENV, ctx)).status, 404);
  assert.equal(
    (await worker.fetch(new Request("https://r/_matrix/push/v1/notify"), ENV, ctx)).status,
    405,
  );
});

test("scheduled sends keepalive", async (t) => {
  const calls = [];
  const orig = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    return new Response("{}", { status: 200 });
  };
  t.after(() => (globalThis.fetch = orig));
  const ctx = fakeCtx();
  await worker.scheduled({ cron: "17 */12 * * *" }, ENV, ctx);
  await Promise.all(ctx.pending);
  assert.equal(calls.length, 1);
  assert.equal(JSON.parse(calls[0].init.body).input.reason, "keepalive");
});
