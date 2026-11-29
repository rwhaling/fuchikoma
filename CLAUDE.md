# CLAUDE.md: working on fuchikoma

Instructions for coding agents that maintain this repo. Claude Code reads
this file automatically; point other agents at it. Read this first, then
`README.md` (runbook), `docs/architecture.md` (components, trust
boundaries, who holds which secret), `docs/agent-bootstrap.md` (agent-driven
bootstrap and Task Capsules) and `docs/plan.md` (original design,
encryption phase, future work).

This is **not** the bot's own prompt. The deployed Pi agent's instructions
live in `worker/templates/AGENTS.md` and are baked into the image. The
deployed agent runs in `work/main` on the volume and never sees this file.

## What this is

A private Matrix room where the owner chats with a Pi coding agent. Nothing
runs while idle:

```
Element → matrix.org → HTTP pusher → relay/ (Cloudflare Worker, free plan)
        → POST api.runpod.ai/v2/<endpoint>/run → worker/ (Runpod Serverless CPU)
        → /sync the room → one `pi --print` turn per message → m.notice reply
```

- `relay/` is a Matrix push gateway. It checks the pusher secret, answers
  `{"rejected":[]}`, and queues a Runpod job via `ctx.waitUntil`. A cron
  (`17 */12 * * *`) sends a `keepalive` job, which keeps the endpoint from
  being scaled away and also catches up on any lost pushes.
- `worker/` is the Runpod image. Each job does the same thing:
  1. Take the lock.
  2. Pick a token, re-logging in on 401.
  3. Make sure the pusher is registered.
  4. Sync since `next_batch`.
  5. Handle each new `m.text` from the human: `!new` and `!status` locally,
     anything else is one Pi turn.
  6. Save `handled_ids` after each message, and `next_batch` only after the
     whole batch is handled.
  7. Re-sync up to 3 times.
- State lives on the network volume at `/runpod-volume` (layout in
  `worker/core/state.py` and the README).
- `image-worker/` is a separate GPU worker: headless ComfyUI on its own Runpod
  endpoint and (by default) its own volume (models, outputs). Optionally both
  endpoints may mount one shared volume with `IMAGE_OUTPUTS_DIR` set on the
  chat worker for zero-GPU local browsing (see `docs/image-api.md` for the
  trust trade-off and required `MATRIX_CRYPTO_STORE_PASSPHRASE`). It came from
  the former `fuchikoma-image` repo, and its image is still
  `ghcr.io/<owner>/fuchikoma-image`. It doesn't import from `worker/`.
- Images reach the chat through `worker/core/images.py`. During a Pi turn the
  root handler serves a Unix socket; Pi runs `fuchikoma-image` to ask it for
  images. The handler queues jobs on the image endpoint with
  `IMAGE_RUNPOD_KEY`, enforces the caps, and posts previews after the reply.
  The format on both sides is in `docs/image-api.md`, with example payloads in
  `contracts/image-worker/`. Images are off unless `IMAGE_ENDPOINT_ID` and
  `IMAGE_RUNPOD_KEY` are set.

## Ground rules (owner's standing preferences)

1. **No personal or account identifiers in the repo, ever.** That covers code,
   tests, docs, commit messages and comments. It means no names, Matrix user,
   bot or room IDs, Runpod endpoint or volume IDs, Cloudflare account or
   subdomain, emails, or account numbers.
   - Real values live only in the git-ignored `.env.local` (template
     `.env.example`), the Runpod endpoint env, and Cloudflare secrets.
   - Tests use `@alice:example.org`, `@bot:example.org`, `!room:example.org`.
   - Docs use placeholders like `<HUMAN_USER_ID>`, `<ROOM_ID>`,
     `ghcr.io/<owner>/...`.
   - Before committing, grep the diff for anything identifying.
2. **No secrets anywhere.** Refer to secrets by name only:
   `OPENROUTER_API_KEY`, `MATRIX_BOT_PASSWORD`, `MATRIX_ACCESS_TOKEN`,
   `PUSH_SECRET`, `RUNPOD_KEY`, `IMAGE_RUNPOD_KEY`. Never print, log, echo, or commit their
   values. Scripts read them from the environment or `.env.local` and must
   never print them.
3. **Confirm before anything that costs money, with an estimate.** This
   includes:
   - creating volumes or endpoints
   - running a Runpod job (including `smoke_test.py runpod`)
   - **any image-worker job.** It runs on a GPU worker, the most expensive
     thing here. That includes `list_models`, which still cold-starts a GPU
     worker. Give the GPU type and an estimated runtime. Asking Pi in the live
     room for an image counts too.
   - changing the worker type
   - anything that calls OpenRouter

   Free: tests, builds, relay deploys on the free plan, and Matrix API calls.
4. **Never set Active Workers above 0.** Max workers stays 1.
5. **Pi never gets Matrix credentials, the push secret, the Runpod key, or
   the E2EE secrets** (`MATRIX_BOT_RECOVERY_KEY`,
   `MATRIX_CRYPTO_STORE_PASSPHRASE`, the crypto store).
   - Pi runs as user `pi` via `/usr/sbin/runuser`, with an environment built
     from scratch in `pi_runner.build_env`.
   - Keep that allow-list short. Adding a variable to it is a security
     review, not a refactor.
   - That includes any key for the image endpoint. `IMAGE_RUNPOD_KEY` stays
     with the root handler; Pi only asks for images over the per-turn socket.
   - The one per-turn addition to Pi's env is `FUCHIKOMA_IMAGE_SOCKET`, a
     path (`pi_runner.TURN_ENV_ALLOWED`). Anything added there must never
     carry a secret.
   - The socket accepts only the `pi` user (`SO_PEERCRED`) and only
     `status`/`models`/`run`/`fetch`/`list`/`fetch_batch`. Never expose
     `download_model` or raw full-size images through it.
6. **image-worker download tokens come only from `TOKEN_HOSTS`** in
   `image-worker/handler.py`: a fixed env-var name mapped to the hosts it
   may be sent to. Never let a job input pick an arbitrary variable or host.
7. **Normal commits only.** Don't force-push or rewrite history without the
   owner's explicit OK.

## Code map

| Path | Purpose |
|---|---|
| `worker/handler.py` | Runpod entry point (`runpod.serverless.start`) |
| `worker/core/app.py` | `Settings` (env), `Bot.run()` orchestration, `!status`, secret scrubbing, typing indicator |
| `worker/core/state.py` | Volume layout, atomic writes (temp + `os.replace`), `RunLock` (32-min expiry), `handled_ids` (last 500) |
| `worker/core/pi_runner.py` | Session checkout to `/tmp` → `pi --print` as `pi` → check-in; minimal env; 20-min timeout; `format_reply` |
| `worker/core/commands.py` | `!new` / `!status` parsing, reply splitting (~16k chars) |
| `worker/adapters/matrix_plain.py` | Tiny Matrix C-S client: sync, send `m.notice`, typing, password login, pushers; 429 retry; `Unauthorized` on 401. `PlainTransport` + `SyncBatch` |
| `worker/adapters/matrix_e2ee.py` | `EncryptedRoomClient`: mindroom-nio on a background asyncio loop. Same `sync`/`send_notice` as `PlainTransport`; key upkeep, invite accept, self cross-signing, decrypt with one key-wait retry; refuses to send to a room not known as encrypted |
| `worker/core/e2ee.py` | Encrypted mode per job: crypto store checked out to a root-only `/tmp` dir, checked in after every sync and at the end (even on error); new device id `FKPI…` |
| `worker/core/crypto_store.py` | `store.fkcs` archive (tar via SQLite backup API, optional AES-GCM + scrypt), 3 rotating backups, corrupt-primary fallback |
| `worker/core/recovery_key.py` | `MATRIX_BOT_RECOVERY_KEY` = the bot's cross-signing seeds + checksum, base32 (fuchikoma's own format) |
| `worker/tools/e2ee_bootstrap.py` | Run by the owner, once: create/check the bot's cross-signing identity; writes the recovery key to a 0600 file; prints no secrets |
| `worker/core/images.py` | Images for Pi: `ImageSettings` (env), `RunpodEndpoint` (`/run`, poll `/status`, `/cancel` on timeout), `UsageLedger` (per-day count in `matrix/image_usage.json`), `ImageBroker` (allowed actions, caps, previews to post, cost line), `ImageSocket` (per-turn Unix socket, pi-only) |
| `worker/tools/fuchikoma_image.py` | Pi's `fuchikoma-image` command (stdlib only): `status`, `models`, `run`, `fetch`, `ls`, `fetch-batch`; saves to `./images/<run_id>/` or `./images/browse/<run>/` |
| `contracts/image-worker/` | Example request/response payloads for the image endpoint; tested by both workers (`docs/image-api.md`) |
| `worker/templates/AGENTS.md` | The deployed Pi agent's instructions (copied into its agent dir every run) |
| `worker/Dockerfile` | `node:22-trixie-slim` (Python 3.13; mindroom-nio needs ≥ 3.12) + python3 venv + `pi@1.4.0` + user `pi` (uid 1001) |
| `relay/src/index.js` | Push gateway + keepalive cron |
| `image-worker/handler.py` | GPU worker entry point: `list_models`, `inspect`, `run_batch` (time budget, partial results), `fetch_image`, `list_outputs` and `fetch_batch` (read-only browsing, never start ComfyUI; 7 MiB payload cutoff), `download_model` (token/host allow-list) |
| `image-worker/comfy_client.py` | ComfyUI HTTP client (`/prompt`, `/history`, `/view`, `/interrupt`), contact sheets, `safe_subpath` |
| `image-worker/Dockerfile` | `runpod/comfyui:1.3.3-comfyuiv0.30.0-cuda13.0` + an isolated handler venv; detects ComfyUI's path at build time |
| `.github/workflows/image-worker.yml` | image-worker tests + image, only when `image-worker/**` or `contracts/**` changes (the main `ci.yml` skips image-worker-only changes) |
| `scripts/pusher.py`, `scripts/smoke_test.py`, `scripts/envfile.py` | Stdlib-only ops scripts; read `.env.local`; send an explicit User-Agent |
| `.github/workflows/ci.yml` | Tests, Synapse-backed E2EE tests, then a linux/amd64 image → `ghcr.io/<owner>/fuchikoma-worker:{latest,sha-…}` (PRs build without pushing) |

Required worker env: `MATRIX_ROOM_ID`, `MATRIX_HUMAN_USERS`,
`MATRIX_BOT_USER`, `PI_MODEL`. They have no defaults; a job without the
first three returns a config error and does nothing (a missing `PI_MODEL`
is reported per message). With `MATRIX_E2EE=1`, `MATRIX_BOT_RECOVERY_KEY`
and `MATRIX_BOT_PASSWORD` are required too. See the README for the full
table.

## Testing

```sh
cd worker && pip install -r requirements-dev.txt && python -m pytest -q   # in-memory homeserver + fake pi binary
cd relay && node --test test/*.test.js
cd image-worker && PYTHONPATH=. python -m pytest -q   # mock ComfyUI server, fake clock; no GPU
python3 scripts/smoke_test.py relay --bad-secret    # free: expects health 200, notify 401
# E2EE integration (free, local Synapse; see worker/tests/synapse/start_synapse.sh)
FUCHIKOMA_TEST_HOMESERVER=http://127.0.0.1:8008 FUCHIKOMA_TEST_REGISTRATION_SECRET=local-test-only \
  python -m pytest -q tests/test_e2ee_synapse.py
```

- Add tests with every behaviour change. Worker tests must stay offline: use
  `FakeMatrix`, the fake `pi` script, and the contract examples as the fake
  image endpoint (`test_images.FakeEndpoint`), not the network.
- Changing the image request/response format means changing
  `contracts/image-worker/` and keeping both `image-worker/tests/test_contract.py`
  and `worker/tests/test_images.py` passing. The one exception
  is `test_e2ee_synapse.py`, which runs against a throwaway local Synapse
  and is skipped unless one is configured.
- Never test E2EE with the bot's real token. Its device belongs to the
  deployed worker, and a `/sync` from anywhere else can use up the room
  keys sent to that device.
- **Costs money; ask first:** `smoke_test.py relay` with the real secret
  (wakes Runpod), `smoke_test.py runpod`, and any message to the live room
  that reaches Pi.
- CI runs on every push to `main` and publishes to GHCR (same visibility as
  the repo/package). If the package is private, Runpod pulls it with a
  read-only classic token (`read:packages`); public packages need no registry
  auth.

## Pi 1.4.0 facts this code depends on

These were checked against the package docs and a local run. Re-check them
if you bump `PI_VERSION`.

- `--print` writes the final assistant text to stdout. It exits nonzero on
  an `error`, `aborted`, or `length` stop reason, and still prints the
  partial text for `length`.
- `--session <path>` opens that file, or creates a new session at exactly
  that path. Subsequent runs append to it.
- `--model openrouter/<id>` uses `OPENROUTER_API_KEY` from the environment.
- `--no-approve` ignores trust-gated project config in the cwd. `AGENTS.md`
  still loads.
- `PI_CODING_AGENT_DIR` sets the config dir. `PI_SKIP_VERSION_CHECK=1` and
  `PI_TELEMETRY=0` are set.

## Deployment state and gotchas

- **Status:** deployed (relay, endpoint, volume) and working end to end.
  Runpod CPU, queue-based, idle timeout 60 s, execution timeout 1800 s,
  FlashBoot on, US-CA-2, about $1.40/mo for the volume.
- **`RUNPOD_ENDPOINT_ID`** is a Cloudflare *secret* (`wrangler secret put`),
  not a `[vars]` entry. Keep `wrangler.toml` free of deployment values.
- **The relay's `RUNPOD_KEY` is a scoped Runpod key.** It has only Read +
  Write on this one endpoint, under "Serverless endpoints", and nothing under
  "Developer API" or GraphQL. **It expires.** When it does, pushes and the
  keepalive silently stop waking the worker. Check its expiry in Runpod →
  Credentials.
- **Never return a rejected pushkey from the relay.** That makes matrix.org
  delete the pusher. Bad auth gets a 401. Badge-only pushes (no `event_id`)
  are acknowledged without waking anything.
- **Cloudflare blocks Python's default `Python-urllib` User-Agent** with a
  403 (error 1010). Scripts must send their own User-Agent.
- **Cloudflare error 1042 on a workers.dev URL** means no Worker serves that
  hostname. The usual cause is a wrong subdomain in `RELAY_URL`.
- **`runuser` must be called by absolute path** (`/usr/sbin/runuser`). The
  subprocess uses Pi's minimal `PATH`, which doesn't include `/usr/sbin`.
- **The worker registers the pusher itself** every run when `RELAY_PUSH_URL`
  and `PUSH_SECRET` are set. A re-login can drop it, and this heals it.
- **First run with no `next_batch`** answers only messages from the last
  10 min (`FIRST_RUN_WINDOW_SECONDS`).

## E2EE facts this code depends on (mindroom-nio 1.4.4)

- `AsyncClient.ensure_cross_signing()` signs the current device with the
  self-signing seed from `<store>/<user>_cross_signing.json`. With
  `uploaded: true` in that file it never uploads keys, so it needs no
  password or other UIA.
- The homeserver refuses new device keys for a device id that already has
  keys. A lost store therefore always means a new device.
- Decrypted events keep `event_id`/`sender`/`origin_server_ts` in `.source`.
  An `m.notice` decodes as `RoomMessageNotice`, not `RoomMessageText`.
- `ErrorResponse.status_code` is the Matrix errcode (e.g. `M_UNKNOWN_TOKEN`),
  not the HTTP status.

## Not yet verified

- Whether matrix.org forwards `data.secret` to the gateway. A path-suffix
  fallback exists in the relay.
- Whether the volume honours chmod/chown. `!status` shows "secrets dir
  private: yes/NO".
- Whether matrix.org access tokens expire. Re-login on 401 covers it.
- E2EE on matrix.org/Element: the MAS `org.matrix.cross_signing_reset`
  approval in the bootstrap tool, and Element showing the bot as verified.
  Tested against Synapse only.

## Roadmap

1. **Now: end-to-end encryption** (`docs/plan.md` Part B,
   `docs/e2ee-spike.md`). Built and tested against Synapse, behind
   `MATRIX_E2EE=1`. Still to do: bootstrap the real bot, then deploy to a new
   encrypted room and run the B6 checks there. Not done yet: server-side key
   backup, sharing keys only with cross-signed owner devices, and deleting
   stale bot devices.

   Encryption can be turned on for a room later but never turned off.
2. **Image support.** Built (`docs/image-api.md`): the format plus contracts, the
   per-turn socket and `fuchikoma-image`, caps and a cost line, and `m.image`
   posting, encrypted in E2EE mode (tested against Synapse). Still to do:
   - a live test against the real image endpoint;
   - thumbnails on `m.image`;
   - capturing all of Pi's assistant text in a turn, not just the final
     message: `pi --print` drops text written before a tool call. For now
     `AGENTS.md` tells Pi to put everything in its final message. Check how Pi
     1.4.0 can emit the full turn before changing `pi_runner.py`;
   - images sent *to* Pi (img2img), which needs an upload action and ComfyUI's
     input directory;
   - other backends (CPU ComfyUI with API nodes, direct image APIs) behind the
     same format.
3. Later (Part C):
   - `!resume`, `!model`, `!fork`
   - multi-user rooms
   - Discord
   - GPU tasks on separate endpoints
   - a self-hosted homeserver
