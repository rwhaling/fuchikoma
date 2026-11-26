// fuchikoma relay: a Matrix push gateway that wakes the Runpod endpoint.
//
// matrix.org --(HTTP pusher)--> POST /_matrix/push/v1/notify --> this Worker
//   -> answer {"rejected": []} immediately (never reject: that deletes the pusher)
//   -> ctx.waitUntil(POST https://api.runpod.ai/v2/<endpoint>/run)
//
// A cron trigger also sends a "keepalive" job so the idle endpoint is not
// scaled away, and so any message whose push was lost gets answered.
//
// Secrets (wrangler secret put): PUSH_SECRET, RUNPOD_KEY, RUNPOD_ENDPOINT_ID

const NOTIFY_PATH = "/_matrix/push/v1/notify";
const OK = () => json({ rejected: [] });

export function json(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

// Constant-time string comparison (length leak only).
export function safeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  const enc = new TextEncoder();
  const x = enc.encode(a);
  const y = enc.encode(b);
  let diff = x.length ^ y.length;
  const n = Math.max(x.length, y.length);
  for (let i = 0; i < n; i++) diff |= (x[i % x.length] ?? 0) ^ (y[i % y.length] ?? 0);
  return diff === 0 && x.length > 0;
}

// The secret arrives in notification.devices[*].data.secret (Synapse forwards
// the pusher's data minus url/format). A secret path suffix is accepted as a
// fallback: register the pusher url as .../notify/<secret> if data is not
// forwarded by the homeserver.
export function authorised(url, body, secret) {
  if (!secret) return false;
  const devices = body?.notification?.devices;
  if (Array.isArray(devices)) {
    for (const d of devices) {
      if (safeEqual(d?.data?.secret, secret)) return true;
    }
  }
  const suffix = url.pathname.slice(NOTIFY_PATH.length).replace(/^\//, "");
  if (suffix.length === 0) return false;
  let decoded;
  try {
    decoded = decodeURIComponent(suffix);
  } catch {
    return false; // malformed percent-encoding, e.g. /notify/%ZZ
  }
  return safeEqual(decoded, secret);
}

export async function wakeRunpod(env, input, fetchImpl = fetch) {
  const res = await fetchImpl(`https://api.runpod.ai/v2/${env.RUNPOD_ENDPOINT_ID}/run`, {
    method: "POST",
    headers: {
      authorization: `Bearer ${env.RUNPOD_KEY}`,
      "content-type": "application/json",
    },
    body: JSON.stringify({ input: { source: "matrix", ...input } }),
  });
  if (!res.ok) {
    console.log(`runpod /run failed: ${res.status}`);
  } else {
    const data = await res.json().catch(() => ({}));
    console.log(`runpod job ${data.id ?? "?"} ${data.status ?? ""} (${input.reason})`);
  }
  return res.status;
}

export async function handleNotify(request, env, ctx, fetchImpl = fetch) {
  const url = new URL(request.url);
  let body;
  try {
    body = await request.json();
  } catch {
    return json({ errcode: "M_NOT_JSON", error: "body must be JSON" }, 400);
  }
  if (!authorised(url, body, env.PUSH_SECRET)) {
    // 401, not "rejected": a bad secret must not make the homeserver drop a
    // real pusher, and strangers learn nothing useful.
    return json({ errcode: "M_FORBIDDEN", error: "forbidden" }, 401);
  }
  const n = body.notification ?? {};
  // event_id_only pushers also send badge-count updates with no event; skip them.
  if (!n.event_id) return OK();
  ctx.waitUntil(
    wakeRunpod(env, { reason: "push", event_id: n.event_id, room_id: n.room_id }, fetchImpl).catch((e) =>
      console.log(`runpod /run error: ${e}`),
    ),
  );
  return OK();
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (url.pathname === "/" || url.pathname === "/health") {
      return new Response("fuchikoma relay ok\n");
    }
    if (url.pathname === NOTIFY_PATH || url.pathname.startsWith(NOTIFY_PATH + "/")) {
      if (request.method !== "POST") return json({ errcode: "M_UNRECOGNIZED" }, 405);
      return handleNotify(request, env, ctx);
    }
    return json({ errcode: "M_NOT_FOUND" }, 404);
  },

  async scheduled(event, env, ctx) {
    ctx.waitUntil(wakeRunpod(env, { reason: "keepalive", cron: event.cron }));
  },
};
