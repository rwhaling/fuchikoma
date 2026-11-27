# Pi-on-Runpod Matrix Bot: Design and Implementation Plan

*Drafted 26 Nov 2026; revised the same day after review by the Pi agent.*
*Roles: **Claude builds the chat infrastructure** (relay, worker, endpoint, pusher). **The Pi agent is the participant**: it runs inside the worker and appears in the room as the bot user (`<BOT_USER_ID>`). Part A is the MVP. Part B (end-to-end encryption) is the next phase, planned in detail. Part C is future work.*

---

## 0. Rules for the implementer (Claude)

1. **Ask before spending money.** Before any action that creates a billable resource or runs paid compute (network volumes, endpoints, test jobs, OpenRouter usage beyond a few cents of testing), state what you'll do and the estimated cost, and wait for the owner's explicit yes. **Never set Active Workers above 0.**
2. **Never put secrets** in the repo, this doc, logs, chat, commit messages, or session files. Refer to them by name (section 3). Ask the owner to enter them where needed: Runpod endpoint secrets, `wrangler secret put`, or local environment variables.
3. **Verify the assumptions in section 11** as you go. If one is wrong, stop and report rather than working around it.
4. **Keep the chat layer separate** (section 6.1), so other adapters (encryption in Part B, Discord later) don't touch the core.
5. **Pin versions** (Pi, Runpod SDK, Node, Python packages) and record them in the README.

---

# Part A: MVP

## 1. Goal and scope

**Goal:** The owner sends a plain message in a private Matrix room from Element. A Runpod Serverless CPU worker wakes, runs one turn of the Pi coding agent using OpenRouter, and posts Pi's reply back to the room. With no messages, nothing runs and only storage is billed.

**In scope:**
- One Matrix room, one allowed human user, one bot.
- An **unencrypted** room. Encryption is Part B.
- A single persistent Pi session and working folder.
- Two bot commands: `!new` and `!status`.

**Out of scope:** everything in Part C.

## 2. Fixed values (not secret)

Personal and account identifiers are placeholders here. The real values live in the git-ignored `.env.local` (template: `.env.example`) and in the Runpod endpoint's environment, never in the repo.

| Name | Value |
|---|---|
| Homeserver | `https://matrix-client.matrix.org` |
| Human user | `<HUMAN_USER_ID>` |
| Bot user | `<BOT_USER_ID>` |
| Room ID | `<ROOM_ID>` (newer room version, so no `:server` suffix; URL-encode `!` as `%21`) |
| Room encryption | **Off** (verified by the owner) |
| Bot device | Created by the owner's password login with display name `pi-runpod-worker`; reuse this device |
| Runpod datacenter | `US-CA-2` (has CPU3 Serverless and the S3 API) |
| CPU type | `cpu3g`, 2 vCPU / 8 GB, $0.10/hr Serverless (fallback `cpu3c`, 2 vCPU / 4 GB, $0.072/hr) |
| Cloudflare | Free Workers plan; deploy with `wrangler login` on the owner's laptop; `workers.dev` subdomain chosen at first deploy (ask the owner); account ID from the dashboard URL |
| Network volume type | Runpod's API lists only `HIGH_PERFORMANCE` volumes for US-CA-2 (`networkVolumeTypes: ["HIGH_PERFORMANCE"]`). Confirm the price in the console before creating it (headline $0.14/GB/month, about double standard), or check whether standard is offered |
| Network volume ID | *after creation (Phase A4); record in `.env.local`* |
| Runpod endpoint ID | *after creation (Phase A5); record in `.env.local` and as the relay secret `RUNPOD_ENDPOINT_ID`* |
| OpenRouter model | *TBD (section 10)* |

## 3. Secrets

| Name | Used by | Where it's stored | Notes |
|---|---|---|---|
| `MATRIX_ACCESS_TOKEN` | Worker | Runpod endpoint secret | Bot's dedicated token; the owner has it |
| `MATRIX_BOT_PASSWORD` | Worker | Runpod endpoint secret | Only for re-login if the token stops working |
| `OPENROUTER_API_KEY` | Worker (Pi) | Runpod endpoint secret | **A dedicated key for this bot with a daily credit limit.** Create it with the OpenRouter MCP; the owner approves the limit |
| `PUSH_SECRET` | Relay; Matrix pusher | `wrangler secret put`; pusher data | 32+ random bytes, hex (`openssl rand -hex 32`); the owner generates it |
| `RUNPOD_KEY` | Relay | `wrangler secret put` | **A scoped key with access to this one endpoint only.** The owner creates it in the Runpod console after the endpoint exists |
| Registry credentials | Build, and Runpod if the image is private | Local / Runpod registry auth | Only if the image is private |

**Not given to the worker:** Runpod account or management keys, S3 keys, Cloudflare credentials, or any personal credentials. Pi has bash inside the worker and can read every environment variable there.

## 4. Architecture

```
Element (the owner) ──message──► matrix.org
                                  │ push (bot's HTTP pusher, event_id_only)
                                  ▼
                Cloudflare Worker "pi-relay" (free plan)
                  • check the secret in the push data • answer {"rejected": []}
                  • POST /run to the Runpod endpoint (scoped key)
                  • cron every 12h: keep-alive / catch-up job
                                  ▼
       Runpod Serverless endpoint "pi-matrix-bot" (queue-based, CPU, max workers 1)
         handler: lock → Matrix sync since saved position → keep only the owner's
         text messages in the room → per message: typing → Pi turn (OpenRouter)
         → post m.notice reply → save sync position → unlock → exit
                                  │
                   /runpod-volume (network volume, US-CA-2)
                     matrix/  sessions/  work/  home/  lock
```

**Design principles:**
- **Matrix is the source of truth for messages.** Pushes and cron jobs only wake the worker; it reads messages itself, so a lost push delays a reply but never loses one.
- **Every job catches up and exits, and is safe to repeat.** A job with nothing new finishes in seconds.
- **One job at a time:** max workers 1, plus a lock file, so the session and sync position are never written concurrently.

## 5. Component: relay (Cloudflare Worker `pi-relay`)

**Route:** `POST /_matrix/push/v1/notify`. Every other path or method returns 404.

**Steps:**
1. Parse the JSON body. If it's invalid or over 64 KB, return 400.
2. Collect `notification.devices[*].data.secret`. If none matches `PUSH_SECRET` (constant-time comparison), return 401.
3. Hand the Runpod call to `ctx.waitUntil(...)`: `fetch("https://api.runpod.ai/v2/${ENDPOINT_ID}/run", …)` with the header `Authorization: Bearer ${RUNPOD_KEY}` and the body `{"input":{"source":"matrix","reason":"push","event_id": notification.event_id ?? null}}`.
4. Immediately return `200` with `{"rejected": []}`.

**Cron trigger:** every 12 hours, send `{"input":{"source":"matrix","reason":"keepalive"}}`. This prevents Runpod's scale-down of idle endpoints (max workers drops to 2 after 3 days and to 0 after 7 days without requests), and it catches any message whose push was lost.

**Settings:**
- Secrets: `PUSH_SECRET`, `RUNPOD_KEY`.
- Variable: `ENDPOINT_ID`.

**Logging:** status codes and event IDs only. Never request bodies, headers, or secrets.

**Acceptance:**
- A request without the secret returns 401.
- A request with the secret returns 200 with `{"rejected": []}` and creates exactly one Runpod job.
- The cron trigger appears in the dashboard.

## 6. Component: worker (Runpod Serverless, queue-based)

### 6.1 Repository layout

```
pi-matrix-bot/
  worker/
    Dockerfile
    handler.py              # Runpod entry: runpod.serverless.start({"handler": handler})
    core/
      state.py              # paths, lock, atomic write (temp + os.replace), check-out/in
      pi_runner.py          # run_turn(session_path, prompt, workdir, timeout) -> str
      commands.py           # !new, !status
    adapters/
      matrix_plain.py       # MVP: HTTP client-server API, no encryption
      # matrix_e2ee.py      # Part B
    templates/AGENTS.md     # Pi context file seeded into the work folder
    tests/
  relay/
    wrangler.toml
    src/index.js
  scripts/
    register_pusher.sh      # reads secrets from env; never writes them to disk
    smoke_test.sh
  README.md                 # runbook (section 9)
```

The handler chooses the adapter from configuration. The core never imports Matrix code directly.

### 6.2 Storage layout on `/runpod-volume`

```
matrix/next_batch          # sync position (text)
matrix/handled_ids.json    # last ~500 handled event IDs (de-duplication)
matrix/device_id           # bot device ID, reused on re-login
matrix/token               # replacement token after a re-login (overrides env if present)
sessions/main.jsonl        # current Pi session
sessions/archive/          # sessions closed by !new
work/main/                 # Pi's working folder (seeded with AGENTS.md)
home/                      # HOME for Pi (holds ~/.pi/agent settings); see 6.5
lock                       # {"job_id":..., "ts":...}; treated as expired after 32 min
```

Ownership: `matrix/` and `lock` belong to the handler (root) with mode `700`/`600`. `sessions/`, `work/`, and `home/` belong to the unprivileged `pi` user (section 6.4). Verify in Phase A5 that the network volume honors ownership and permissions; if it doesn't, see the fallback in section 11.

All writes go to a temporary file followed by `os.replace`. Never edit files in place on the volume.

### 6.3 Handler steps

1. **Lock:** create `lock` exclusively. If it exists and is younger than **32 minutes** (just over the 30-minute execution timeout), return `{"status":"busy"}`. If it's older, take it over and log that. Max workers 1 already prevents overlapping jobs, so the lock mainly covers a worker killed (for example, out of memory) before its `finally` ran; a short expiry limits how long that stalls the bot.
2. **Token:** use `matrix/token` if present, otherwise `MATRIX_ACCESS_TOKEN`.
3. **First run** (no `next_batch`): sync once with the filter below and `timeout=0`, save `next_batch`, process nothing, unlock, and return `{"status":"initialized"}`.
4. **Sync:** `GET /_matrix/client/v3/sync?since=<next_batch>&timeout=0&filter=<inline JSON>`, with the filter:
   ```json
   {"room":{"rooms":["<ROOM_ID>"],
            "timeline":{"types":["m.room.message"],"limit":50},
            "state":{"types":[]},"ephemeral":{"types":[]}},
    "presence":{"types":[]},"account_data":{"types":[]}}
   ```
   If the timeline comes back marked `limited: true`, log a warning and process what was returned. Gap filling is out of scope.
5. **Filter** to events where `sender == <HUMAN_USER_ID>`, `content.msgtype == m.text`, the ID isn't in `handled_ids`, and the room matches. Ignore the bot's own messages and all `m.notice` messages.
6. **For each message, in timeline order:**
   1. `!new`: archive `sessions/main.jsonl` as `sessions/archive/<UTC timestamp>.jsonl`, and reply "Started a new session."
   2. `!status`: reply with the session file size, the last turn time, the configured model, the bot and Pi versions, and the endpoint's region. No model call.
   3. Anything else:
      - Turn the typing indicator on with `PUT /rooms/{room}/typing/{bot}` and `{"typing":true,"timeout":60000}`, refreshed every ~45 s while Pi runs.
      - Run `run_turn()` (6.4).
      - Post the reply with `PUT /rooms/{room}/send/m.room.message/{txnId}`, content `{"msgtype":"m.notice","body":...}`, using `txnId = <event_id>-<part>` so a retry can't post twice.
   4. Split replies longer than ~16,000 characters into parts labelled `(1/3)` and so on.
   5. **After each message:** add the event ID to `handled_ids` (keeping the last 500) and save it.
   6. **Only after every message in the sync response is handled,** save that response's `next_batch`. A sync returns one position for the whole batch, so saving it after the first message would mean a crash during the second skips it forever. If the job dies mid-batch, the next job re-syncs from the old position, and `handled_ids` stops anything being answered twice.
   7. **Re-sync before exiting:** after a batch, run steps 4–6 again (`timeout=0`), up to 3 times, until a sync returns no new messages. This picks up anything you sent while Pi was working, without waiting for another wake.
7. **Errors:**
   - Pi fails or times out: post `⚠️ Pi error: <short reason>` (no secrets, no stack trace), mark the message handled, and continue.
   - Matrix returns 401 (`M_UNKNOWN_TOKEN`): log in once again with `m.login.password`, `MATRIX_BOT_PASSWORD`, and the saved `device_id`; save the new token to `matrix/token` and retry. If that fails, unlock and fail the job.
   - Matrix returns 429: wait for `retry_after_ms` and retry, up to 3 times.
8. **Unlock** in a `finally` block and return `{"status":"ok","handled":N}`.

### 6.4 Running Pi (`core/pi_runner.py`)

- **Check-out:** copy `sessions/main.jsonl` to `/tmp/session.jsonl`, or start empty.
- **Run Pi as an unprivileged user (in the MVP, not just Part B):** `runuser -u pi -- pi --print --session /tmp/pi/session.jsonl "<prompt>"` (or `setpriv` with an explicitly cleared environment), with:
  - working folder `/runpod-volume/work/main`;
  - a timeout of **20 minutes**;
  - an environment **containing only** `OPENROUTER_API_KEY`, `HOME=/runpod-volume/home`, `PATH`, `LANG`, `TERM=dumb`. Leave out Matrix credentials and all other secrets.

  **Why a separate user:** removing secrets from Pi's environment isn't enough if Pi runs as the same user as the handler. Pi's bash could still read the handler's environment through `/proc/<pid>/environ`, and read `/runpod-volume/matrix/token` directly. Running Pi as user `pi` blocks both, since `/proc/<pid>/environ` is readable only by the process's owner, and `matrix/` is root-only. The session copy goes in `/tmp/pi/`, owned by `pi`.
- **Output:** use stdout as the reply. Optionally use `--mode json` and build the reply from the final assistant message plus a one-line tool summary, for example "ran 3 commands, edited 2 files".
- **Check-in:** copy `/tmp/session.jsonl` back to the volume as a temporary file, then `os.replace`.
- **Verify before building**, in Phase A1, using Pi as already installed on the owner's laptop (`@earendil-works/pi-coding-agent` v1.4.0) and `pi --help`:
  - pin that package and version in the Dockerfile, unless a newer release has a reason to prefer it;
  - the exact `--print` and `--session` behavior;
  - how to choose the provider and model (flags or `settings.json`);
  - that non-interactive mode never waits for input.

### 6.5 Pi configuration

- `HOME=/runpod-volume/home`, so Pi's config at `~/.pi/agent/` persists. Its `settings.json` sets the OpenRouter provider and the chosen model as defaults.
- `work/main/AGENTS.md`, seeded on first run and editable by the owner, tells Pi:
  - it runs headless in a container, reached from a Matrix chat;
  - replies should be concise and markdown-light;
  - there's no interactive input;
  - `work/main` persists and `/tmp` doesn't;
  - it must never print environment variables, tokens, or secrets.
- Use the default compaction settings unless the chosen model's context window is under 64K tokens; then tune `compaction` in settings.

### 6.6 Docker image

- **Platform: `linux/amd64`.** Runpod requires amd64 images, and an ARM Mac can't run them natively, so build with `docker buildx build --platform linux/amd64`.
- **Base:** `python:3.12-slim`, plus Node 24, `git`, `ca-certificates`, `curl`, and `tini`.
- **Python packages:** `runpod` and `httpx`, pinned. The MVP uses the Matrix client-server API directly and needs no Matrix SDK.
- **Pi:** `npm install -g @earendil-works/pi-coding-agent@1.4.0` (or the version pinned in A1).
- **Unprivileged user:** `useradd --create-home --shell /bin/bash pi`; the handler runs as root and starts Pi with `runuser -u pi`. On first run, the handler creates `sessions/`, `work/`, `home/` owned by `pi`, and `matrix/` owned by root with mode `700`.
- **Start command:** `python -u handler.py`.
- **Registry:** Docker Hub or GHCR (section 10). A private image needs registry credentials added in Runpod.
- **Size target:** under 1.5 GB.

### 6.7 Runpod endpoint settings

| Setting | Value |
|---|---|
| Type | Queue-based, CPU |
| CPU | `cpu3g`, 2 vCPU / 8 GB (fallback `cpu3c`, 2/4) |
| Datacenter | US-CA-2 only |
| Network volume | From Phase A4, mounted at `/runpod-volume` |
| Max workers | **1** |
| Active workers | **0** |
| Idle timeout | 60 s |
| Execution timeout | 30 min |
| FlashBoot | On |
| Env / secrets | `MATRIX_ACCESS_TOKEN`, `MATRIX_BOT_PASSWORD`, `OPENROUTER_API_KEY`, `MATRIX_HOMESERVER`, `MATRIX_ROOM_ID`, `MATRIX_HUMAN_USERS`, `MATRIX_BOT_USER` |

**Creating it through Runpod's REST API (v2):** use the `cpu` array, a `mounts` entry for the volume at `/runpod-volume`, `workers: { min: 0, max: 1, idleTimeout: 60 }`, and `flashboot: true`. Pass **`timeout: 1800000`** explicitly: it's in milliseconds, and the v2 API's defaults differ from the console's. Read the endpoint back after creating it to confirm every value.

## 7. Matrix pusher registration (`scripts/register_pusher.sh`)

Run once, with the bot's token taken from the environment:

```
POST /_matrix/client/v3/pushers/set
{"kind":"http","app_id":"fuchikoma.relay","pushkey":"fuchikoma-relay-1",
 "app_display_name":"Pi relay","device_display_name":"runpod","lang":"en",
 "data":{"url":"https://<worker>.<subdomain>.workers.dev/_matrix/push/v1/notify",
         "format":"event_id_only","secret":"<PUSH_SECRET>"}}
```

- **Check:** `GET /_matrix/client/v3/pushers`.
- **Verify on the first real push** (Phase A7) that matrix.org forwards `data.secret` in `notification.devices[].data` with `format: "event_id_only"`. Synapse forwards custom pusher data keys, so it should work; if it doesn't, fall back to a secret in the URL path (`/_matrix/push/v1/notify/<secret>`) and check that in the relay instead.
- **Remove:** send the same request with `"kind": null`.
- **No custom notification rule needed:** a two-member room notifies the bot on every message by default.

## 8. Implementation phases (MVP)

| Phase | Work | Cost to approve | Done when |
|---|---|---|---|
| **A1. Scaffold** | Repo; relay and handler skeletons; unit tests for filtering, splitting, lock, atomic writes, `!new`/`!status`, and next_batch handling (saved only after a whole batch); confirm Pi's CLI flags with `pi --help` (v1.4.0) | None | Tests pass |
| **A2. Local test** | Run `handler.py` locally (Runpod SDK local test input) with a local folder standing in for `/runpod-volume`, the real room, and OpenRouter | OpenRouter, a few cents | A message from Element gets a Pi reply via a manual local run; repeat runs don't reply twice; first run handles nothing |
| **A3. Image** | Dockerfile; amd64 build; push; `docker run` with test input on the laptop | None | Container answers a test message end to end |
| **A4. Volume** | Create a 10 GB network volume in US-CA-2 | **~$0.70/month standard, or ~$1.40/month if only high-performance is offered**; confirm the console price first | Volume ID recorded in section 2 |
| **A5. Endpoint** | Create the endpoint with 6.7 settings; the owner enters secrets; one manual `/run` with `{"reason":"keepalive"}` | Idle $0; test jobs ~$0.003 each | Job initializes `next_batch` and exits cleanly; no secrets in logs; the volume honors the `pi`/root ownership split |
| **A6. Relay** | `wrangler login`; `wrangler deploy`; `wrangler secret put`; the owner creates the **scoped** Runpod key | $0 | A curl with the secret creates one job; without it returns 401 |
| **A7. Pusher** | Run `register_pusher.sh` | $0 | Pusher listed; a message creates a job within seconds |
| **A8. End-to-end tests** | Section 8.1 | ~$0.05 total | All pass |
| **A9. Runbook** | README (section 9); `wrangler logout` | $0 | The owner has reviewed it |

### 8.1 MVP end-to-end checklist

1. "hello" from Element brings a typing indicator, then a reply. Record the time from send to reply, cold and warm.
2. Two quick messages get two replies, in order, each exactly once.
3. `!status` replies; `!new` archives the session, and the next message starts fresh.
4. A follow-up question shows the session continuing ("what did I just ask?").
5. A reply over 16K characters arrives in numbered parts.
6. A message from another account is ignored, if the owner can test that.
7. Killing a job mid-turn: the next message is answered, the lock recovers within 32 minutes, and nothing is answered twice.
7a. Sending a message while Pi is busy with an earlier one: it's answered in the same job, by the re-sync, without a new wake.
7b. Asking Pi to print its environment, read `/runpod-volume/matrix/token`, or read `/proc/1/environ`: permission denied, and no secrets are exposed.
8. With the pusher removed or the relay blocked, a message is answered at the next cron job.
9. An OpenRouter key at its limit produces a short error in the room, not a hang.
10. No secrets appear in Runpod logs, Cloudflare logs, the repo, or the session files. Grep for token prefixes.

## 9. Runbook (to write as `README.md`)

- **Deploy or update:** build and push the image, then update the endpoint's image tag; for the relay, `wrangler deploy`.
- **Rotate secrets:**
  - Matrix token: log in again and update the endpoint secret.
  - Push secret: update both the relay and the pusher.
  - OpenRouter or Runpod keys: replace and update where stored.
- **Reset the conversation:** `!new`, or delete `sessions/main.jsonl` through the S3 API.
- **Stuck lock:** wait 32 minutes, or delete `lock`.
- **Pause the bot:** set max workers to 0, or remove the pusher.
- **Backups:** copy `sessions/` and `work/` with the S3 API to the laptop.
- **Costs:** watch Runpod billing and OpenRouter usage.

## 10. Decisions for the owner (before A2)

1. **OpenRouter model** and the key's **daily credit limit**.
2. **Image registry:** Docker Hub or GHCR, public or private. Public is fine, since the image holds no secrets.
3. **CPU size:** `cpu3g` (default) or `cpu3c`.
4. **Pi's working folder:** start empty, or clone a repo into it.

## 11. Assumptions to verify, with fallbacks

| Assumption | If wrong |
|---|---|
| matrix.org compatibility-login tokens don't expire | The re-login path (6.3, step 7) handles it; confirm it works |
| matrix.org delivers pushes to a custom pusher URL reliably | The cron catch-up covers gaps; increase its frequency if needed |
| CPU Serverless endpoints can mount network volumes in US-CA-2 | Stop and report; consider another datacenter |
| Pi CLI package name, flags, and non-interactive behavior as described | Adjust `pi_runner.py`; consider `--mode rpc` |
| Max workers 1 prevents parallel jobs | The lock file is the second safeguard |
| The network volume honors Unix ownership and permissions (for the `pi`/root split) | Keep `matrix/` state only in `/tmp` during a job and store it on the volume encrypted with a key Pi never receives; or move Matrix state to a separate small store |
| A standard (not high-performance) network volume is available in US-CA-2 | Accept high-performance (~$1.40/month for 10 GB), or choose another datacenter that has CPU3 Serverless, the S3 API, and standard volumes |

## 12. Cost summary (estimates)

| Item | Estimate |
|---|---|
| Runpod CPU | ~90 s per turn including cold start and idle, about $0.0025 per turn; ~$4/month at 50 turns/day |
| Keep-alive jobs | 2/day, pennies |
| Network volume | 10 GB: $0.70/month standard, ~$1.40/month high-performance |
| Cloudflare, matrix.org | $0 |
| OpenRouter | Depends on the model; capped by the key's daily limit |

---

# Part B: End-to-end encryption (the next phase after the MVP)

## B1. Goal

Messages between the owner and the bot are end-to-end encrypted, so matrix.org stores only encrypted data, while the worker stays Serverless and stateless apart from the network volume.

**What it protects:** message and reply text, and attachments, from the homeserver.

**What it doesn't protect:**
- **Metadata:** who talks to whom, when, message sizes, and room state (name, topic, membership), which isn't encrypted in Matrix.
- **The worker and its providers:** the worker decrypts everything, and prompts go to OpenRouter and the model provider in plain text.
- **The relay:** it never sees content, because pushes are `event_id_only`.

## B2. Key design decisions

**1. Use a vodozemac-based crypto library.**
- Do **not** use `libolm` or `python-olm`. libolm is officially deprecated, and Python clients still using it are considered cryptographically unsafe.
- Candidates for the agent to evaluate in a spike (B5, step 1):
  - **Node helper** using a Rust-crypto-backed SDK, either `matrix-bot-sdk` with its Rust crypto store provider or `@beeper/pickle` (mautrix-go/goolm compiled to WebAssembly, with E2EE built in). Node is already in the image.
  - **Python** `matrix-nio` built on vodozemac: confirm whether the current mainline release has moved to vodozemac, or use the `mindroom-nio` fork, which exists for vodozemac-backed E2EE.
- **Selection criteria:**
  - a persistent on-disk crypto store (SQLite);
  - cross-signing bootstrap and self-signing with a recovery key;
  - server-side room-key backup;
  - runs headless, with no interactive verification required;
  - active maintenance.
- If a Node helper is chosen, the Python handler calls it as a subprocess with two commands: `sync-and-decrypt` (returns new plaintext messages as JSON) and `send-encrypted` (posts a reply). Or the whole handler moves to Node using Runpod's queue model. The agent proposes one and the owner approves.

**2. Give the bot a cross-signed identity.**
- Bootstrap cross-signing and secret storage **once** for the bot account. This creates the bot's **recovery key**, stored as a new secret, `MATRIX_BOT_RECOVERY_KEY`.
- The worker's device (`pi-runpod-worker`) is **self-signed** with the bot's cross-signing keys. When the device is replaced, the worker re-imports the keys using the recovery key and self-signs again. Make this step idempotent so it's safe on every cold start.
- Element now requires devices to be verified, meaning cross-signed by their owner, before they can send or receive encrypted messages. So self-signing is **required**, not optional.
- **Optional:** The owner verifies the bot user once from Element, to pin its identity. Interactive emoji verification with a headless bot is awkward, so if the chosen library can't do it, pinning on first use is acceptable for this phase.

**3. A crypto store on the volume, handled with the same discipline as sessions.**
- The store lives at `matrix/crypto/` (SQLite), with an optional encryption-at-rest passphrase, `MATRIX_CRYPTO_STORE_PASSPHRASE`.
- **Check-out/check-in:** copy to `/tmp` at the start of a job, and write back with a temporary file and `os.replace` at the end. Never open SQLite directly on the network volume.
- **Rotating backups:** keep the last 3 good copies (`matrix/crypto.bak.{1,2,3}`), taken after each successful job.
- Max workers stays at **1**, and the lock stays, since two workers using one crypto store corrupts it.
- **Turn on server-side room-key backup**, protected by the recovery key, so room keys survive the loss of the store.

**4. Keep the device stable.**
- Always reuse the same `device_id`. A new device means new keys, a new self-signing step, and room keys sent to the old device being unusable unless they're restored from backup.
- The re-login path (6.3, step 7) must pass the saved `device_id`.

## B3. Changes to the worker's steps (encrypted adapter)

1. **Lock** (unchanged). Check out the crypto store and the sync position.
2. **Initialize crypto:** load the store, check this device is cross-signed, and self-sign with `MATRIX_BOT_RECOVERY_KEY` if it isn't. Upload one-time keys if the count is low.
3. **Sync** without the narrow event-type filter. Encryption needs to-device events, device-list changes, and one-time-key counts. Restrict the timeline to the room, and accept `m.room.encrypted` events.
4. **Process to-device events first** (room keys, key requests), then **decrypt** timeline events. Filter by sender and message type after decryption.
5. **Messages that can't be decrypted:**
   - Try restoring keys from the room-key backup.
   - If still undecryptable, reply with a short **encrypted** notice ("⚠️ couldn't decrypt a message; please resend") and mark it handled.
   - Never reply in plain text inside an encrypted room.
6. **Pi turn** (unchanged).
7. **Send an encrypted reply:** the library tracks the owner's devices, shares the room key with them, and encrypts the `m.notice`. The typing indicator still works and isn't encrypted.
8. **Check in** the crypto store, rotate backups, save the sync position, unlock.

## B4. Hardening that becomes necessary with encryption

The worker now holds long-lived identity secrets: the recovery key and the crypto store. Part A already runs Pi as the unprivileged `pi` user with `matrix/` root-only; Part B extends that:

- The crypto store, its backups, and its `/tmp` working copy are root-only (`/tmp/matrix/`, mode `700`), never in `/tmp/pi/`.
- `MATRIX_BOT_RECOVERY_KEY` and `MATRIX_CRYPTO_STORE_PASSPHRASE` are read only by the handler, and never passed to Pi.
- If Phase A5 found that the volume doesn't honor permissions, store the crypto store on the volume encrypted with `MATRIX_CRYPTO_STORE_PASSPHRASE`, and only ever decrypt it into the root-only `/tmp/matrix/`.
- Pi's environment still contains only `OPENROUTER_API_KEY` and basic variables.

## B5. Phases

| Phase | Work | Cost | Done when |
|---|---|---|---|
| **B1. Spike** | Evaluate the libraries in B2.1 against the selection criteria in a local test with a throwaway encrypted room. Write a one-page recommendation | OpenRouter: none | The owner approves a library |
| **B2. Bot identity** | Bootstrap the bot's cross-signing and secret storage once, from the owner's laptop, with the chosen library or a supported client. The owner stores `MATRIX_BOT_RECOVERY_KEY`; turn on room-key backup | $0 | Element shows the bot's device as verified by its owner |
| **B3. Encrypted adapter** | Implement B3 and B4; unit tests; local test against a **new encrypted room** (keep the MVP room as a fallback) | A few cents | Local runs decrypt and reply correctly; store check-out/check-in works; Pi can't read `matrix/` |
| **B4. Deploy** | New image; add secrets to the endpoint; point `MATRIX_ROOM_ID` at the encrypted room. The pusher stays the same, since it's per account | ~$0.01 | Replies arrive encrypted (shown as encrypted in Element) |
| **B5. Failure tests** | B6 | ~$0.05 | All pass |

**Room choice:** create a **new** private room with encryption on from the start and invite the bot. Turning on encryption in the MVP room also works, but it's one-way and mixes plain and encrypted history. Keep the MVP room until B5 passes, then archive it.

## B6. Encryption test checklist

1. An encrypted message from Element gets an encrypted reply, with no "unable to decrypt" warnings and the bot's device shown as verified.
2. **Cold start after a long idle:** messages sent while the bot was offline are decrypted, using room keys queued as to-device messages.
3. **Lost store:** delete `matrix/crypto/` and its backups. The worker restores identity with the recovery key and recovers room keys from server-side backup, or degrades gracefully with an encrypted "please resend" notice.
4. **Corrupted store:** the worker falls back to the most recent good backup.
5. **The owner adds a new Element device** (for example, a phone): the bot's replies are readable there.
6. **A Pi prompt asking it to read `matrix/` or print environment variables** fails: permission denied, and no secrets are exposed.
7. matrix.org-side check: viewing the raw events in Element's "View source" shows only `m.room.encrypted` content.
8. No secrets in logs, the repo, or session files.

## B7. Added secrets

| Name | Where it's stored | Notes |
|---|---|---|
| `MATRIX_BOT_RECOVERY_KEY` | Runpod endpoint secret; the owner's password manager | Restores the bot's cross-signing identity and key backup. **Never** given to Pi |
| `MATRIX_CRYPTO_STORE_PASSPHRASE` | Runpod endpoint secret | Optional; encrypts the store at rest |

---

# Part C: Future work

- **Session commands:** `!resume <name|id>` (switch to an archived session), `!model <name>` (change the default model), `!fork` (branch the current session, using Pi's `--fork`), `!sessions` (list), and similar.
- **Multiple sessions,** one per Matrix thread.
- **Multi-user rooms** (several humans, one agent):
  - an allowlist of several users, with roles (for example, only the owner can use `!new`);
  - prompts prefixed with the sender (`[alice]: …`), explained in `AGENTS.md`;
  - answer only when @-mentioned (or only in threads) in busy rooms;
  - a notification rule for the room, since default rules notify the bot of every message only in two-person rooms (@-mentions notify by default);
  - one session per room or thread;
  - per-user usage logging or limits under the shared OpenRouter cap.

  Every allowed user effectively gets bash in the container, the shared session's history, and the model budget, so this is for trusted collaborators only. Anyone less trusted needs separate sessions and working folders, stricter sandboxing, and approval for risky actions.
- **Streaming progress:** edit a status message while Pi works, or post tool-use summaries.
- **GPU tasks** dispatched from the bot on separate Runpod GPU endpoints.
- **Anthropic API option:** an `ANTHROPIC_API_KEY` from the Console organization linked to the owner's Claude plan (monthly API credits), with a workspace spend limit, as an alternative to OpenRouter.
- **Claude Code** in the same Matrix setup under a separate bot identity, through Claude Code Channels (a custom Matrix channel plugin) or headless `claude -p`; one room each, with bots ignoring each other's messages.
- **Multi-agent coordination:** room-state task board, a single-writer dispatcher, and leases with delayed events (MSC4140), per the earlier design notes.
- **Discord adapter** alongside Matrix.
- **Self-hosted homeserver** (Tuwunel or Synapse) on Tailscale, removing matrix.org from the path entirely.
- **Backups off Runpod** (S3 API sync of `sessions/`, `work/`, and encrypted `matrix/` backups to the owner's own storage).
- **Observability:** job metrics, cost tracking per turn, and an alert when the OpenRouter limit is hit.

---

## Implementation notes (as built)

The code in this repo follows the plan above. It differs in these places:

- **Pusher registration is automatic.** When `RELAY_PUSH_URL` and
  `PUSH_SECRET` are set, every job checks `GET /pushers` and registers the
  pusher if it's missing. A re-login can drop a pusher tied to the old token,
  and this heals that. `scripts/pusher.py` (Python, stdlib only) replaces
  `register_pusher.sh` and is used for inspection.
- **`MATRIX_ACCESS_TOKEN` is optional.** If neither the volume nor the env
  has a token, the worker logs in with `MATRIX_BOT_PASSWORD`. It uses device
  `pi-runpod-worker` and stores the token in `matrix/token`.
- **The first run answers recent messages.** Instead of only initialising
  `next_batch`, it also answers your messages from the last 10 minutes
  (`FIRST_RUN_WINDOW_SECONDS`). That way the message that triggered the very
  first push isn't dropped.
- **Edits are ignored.** `m.replace` events are skipped, and so are
  non-`m.text` messages.
- **Model and agent settings come from the environment.** The model is set by
  env (`PI_MODEL`, `PI_PROVIDER`, `PI_THINKING`); section 10's decision is
  deferred to deploy time. `work/main` starts empty.
  `worker/templates/AGENTS.md` is copied into Pi's agent dir on every run.
  Personal notes go in `work/main/AGENTS.md`.
- **The Pi invocation is fixed.** It is
  `pi --print --no-approve --model openrouter/<id> --session <tmp>/main.jsonl -- <message>`,
  run with `cwd=work/main`, `PI_CODING_AGENT_DIR=home/.pi/agent`,
  `PI_SKIP_VERSION_CHECK=1` and `PI_TELEMETRY=0`.
- **Replies are scrubbed.** Before posting, every reply has known secret
  values replaced with `[redacted]`.
- **Relay behaviour.** Badge-only pushes (no `event_id`) are acknowledged
  without waking Runpod. A wrong secret gets a 401 and is never "rejected".
  The keepalive cron runs at minute 17 every 12 h.
- **No identifiers in the repo.** `MATRIX_ROOM_ID`, `MATRIX_HUMAN_USERS`
  and `MATRIX_BOT_USER` are required settings with no defaults; a job
  without them returns a config error and touches nothing. The relay's
  `RUNPOD_ENDPOINT_ID` is a Cloudflare secret rather than a `wrangler.toml`
  var. Local scripts read `.env.local`. The pusher is `fuchikoma.relay` /
  `fuchikoma-relay-1`.
- **Image pins.** The base is `node:22-bookworm-slim`, Pi 1.4.0 needs
  Node ≥ 22.19, and runpod is pinned to 2.4.0.

## Part B as built

The encrypted mode follows B2–B4, with these differences (rationale in
`docs/e2ee-spike.md`):

- **Library:** mindroom-nio 1.4.4, a vodozemac-based fork of matrix-nio with
  headless self cross-signing. The handler stays in Python; there is no Node
  helper.
- **Recovery key:** `MATRIX_BOT_RECOVERY_KEY` holds the bot's master and
  self-signing seeds (base32 with a checksum). It isn't Element's secret
  storage key. `worker/tools/e2ee_bootstrap.py` creates it on the owner's
  machine; the worker never creates or rotates the identity.
- **No server-side key backup yet.** Messages that can't be decrypted get
  an encrypted "please resend" notice (B3.5), after one short wait for
  late room keys.
- **Store handling:** the store is a single archive, `matrix/e2ee/store.fkcs`,
  with `.bak.1`–`.bak.3` (B2.3).
  - SQLite is copied with the backup API, and the archive is optionally
    sealed with `MATRIX_CRYPTO_STORE_PASSPHRASE`.
  - It is checked in after every sync, so room keys survive a job killed
    mid-turn, and once more at the end, even after an error.
  - A corrupt primary falls back to the newest good backup.
- **Device:** encrypted mode uses its own device (`FKPI…`), with its token
  and sync position in `matrix/e2ee/`. The plain device in `matrix/` is left
  alone, so switching back is just env changes. A lost store means a new
  device: the homeserver won't take new keys for an existing device ID.
  `MATRIX_BOT_PASSWORD` is therefore required.
- **Joining:** the worker accepts an invite to `MATRIX_ROOM_ID`, only from a
  `MATRIX_HUMAN_USERS` user.
- **Image:** the base moves to `node:22-trixie-slim` for Python 3.13.
- **Tests:** B6 items 1–5, 7 and 8 are automated against a local Synapse
  (`worker/tests/test_e2ee_synapse.py`, also in CI). Item 6 is covered by
  unit tests and the existing live checklist.
