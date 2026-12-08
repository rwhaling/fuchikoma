# fuchikoma

A private Matrix room where you chat with a [Pi](https://pi.dev) coding agent
that runs on a Runpod Serverless CPU worker. Nothing runs while you're not
talking to it.

```
You (Element)                matrix.org                 Cloudflare Worker          Runpod Serverless (CPU)
  "fix the tests" ──────▶  your room   ──HTTP pusher──▶  relay/  ──POST /run──▶  worker/handler.py
                                ▲                         (free plan)               │ sync room
                                │                                                   │ pi --print (as user pi)
                                └──────────────── m.notice reply ◀──────────────────┘ state on network volume
```

- **relay/** is a Matrix push gateway on Cloudflare Workers. It checks the
  pusher secret, answers `{"rejected":[]}`, and queues a Runpod job. A cron
  every 12 h sends a `keepalive` job so the idle endpoint isn't scaled away.
  The job also answers any message whose push was lost.
- **worker/** is the Runpod image. Each job takes the lock, syncs the room
  since the last position, and answers every new `m.text` from you. Built-in
  commands (`!new`, `!status`, `!mode pi|chat`, `!preset`, `!char`, `!model`,
  `!regen`, `!undo`) are handled locally. In `pi` mode (default), messages run
  a Pi coding-agent turn; in `chat` mode, messages call OpenRouter directly
  using SillyTavern-compatible JSON presets (`work/main/presets/`) and V2
  character cards (`work/main/characters/`). Replies with Markdown are rendered
  as Matrix `org.matrix.custom.html` for clean formatting in Element.
- **docs/architecture.md** maps every component, the message path, trust
  boundaries and which secrets each part holds.
- **docs/agent-bootstrap.md** walks through using a local coding agent (Pi or
  Claude Code + Runpod MCP) to bootstrap a deployment and develop private Task
  Capsules cleanly outside this repo.
- **docs/plan.md** is the original design and implementation plan (historical
  reference; Part A is implemented and Part B mostly — no server-side room-key
  backup).

The MVP room is unencrypted. End-to-end encryption is built but off by
default (`MATRIX_E2EE=1`). See [Turning on encryption](#turning-on-encryption)
and [docs/e2ee-spike.md](docs/e2ee-spike.md).

## Security model

- Pi runs as the unprivileged `pi` user (`runuser`). Its environment is
  built from scratch and holds only `OPENROUTER_API_KEY`, `HOME`, `PATH`,
  `LANG`, `TERM` and Pi's own config variables.
- Pi never sees the Matrix token or password, the push secret or the Runpod key.
- `matrix/` and `sessions/` on the volume are root-only (0700). The session
  file is copied to a private temp dir for the turn and copied back atomically.
- Anything posted to the room is scrubbed of known secret values first.
- With encryption on, the crypto store is only ever opened in a root-only
  temp dir, never on the volume. `MATRIX_BOT_RECOVERY_KEY` and
  `MATRIX_CRYPTO_STORE_PASSPHRASE` stay with the handler, and the bot
  refuses to send anything unencrypted to the room.
- The relay never rejects a pushkey, because rejecting one would make
  matrix.org delete the pusher. A wrong secret gets a 401 and wakes nothing.

## Layout

```
worker/
  Dockerfile                 node:22 + python3 + pi@1.4.0, user `pi`
  handler.py                 runpod.serverless.start entry point
  core/app.py                the job: lock → token → pusher → sync → handle → save
  core/state.py              volume layout, atomic writes, lock, handled_ids
  core/pi_runner.py          session check-out/in, minimal env, runuser, timeout
  core/commands.py           !new / !status, reply splitting
  core/e2ee.py               encrypted mode per job: crypto store check-out/in
  core/crypto_store.py       sealed store archive on the volume, rotating backups
  core/recovery_key.py       MATRIX_BOT_RECOVERY_KEY format
  core/images.py             root-side image broker (Unix socket, caps, local browse)
  core/formatting.py         safe Markdown-to-HTML renderer (org.matrix.custom.html)
  core/chat_runner.py        direct OpenRouter preset/character chat mode (!mode chat)
  adapters/matrix_plain.py   tiny Matrix C-S client (sync, send, typing, login, pushers)
  adapters/matrix_e2ee.py    encrypted room via mindroom-nio (vodozemac)
  tools/e2ee_bootstrap.py    one-time: create the bot's cross-signing identity
  tools/fuchikoma_image.py   Pi's stdlib CLI (status, models, run, ls, fetch, fetch-batch)
  tools/encode_preview.py    unprivileged subprocess JPEG encoder (shared-volume mode)
  templates/AGENTS.md        Pi's instructions, copied into its agent dir each run
  tests/                     pytest (no network), plus Synapse-backed E2EE tests
relay/
  src/index.js, wrangler.toml, test/   Cloudflare Worker + node:test tests
image-worker/                GPU ComfyUI worker on its own endpoint (see image-worker/README.md)
contracts/image-worker/      example payloads both workers test against (docs/image-api.md)
scripts/
  pusher.py                  list / set / delete the bot's pusher (stdlib only)
  smoke_test.py              relay and runpod smoke tests (stdlib only)
.env.example                 template for the git-ignored .env.local
.github/workflows/ci.yml           chat-worker tests, E2EE tests, linux/amd64 image build
.github/workflows/image-worker.yml image-worker tests + CUDA image build (path-gated)
```

Volume (`/runpod-volume`):

```
matrix/   next_batch  handled_ids.json  device_id  token     (root, 0700)
matrix/e2ee/  token device_id next_batch store.fkcs(.bak.1-3) (root, 0700) encrypted mode only
sessions/ main.jsonl  archive/                                (root, 0700)
work/main/                                                    (pi) Pi's cwd
home/.pi/agent/  AGENTS.md settings.json …                    (pi) Pi's HOME/config
lock
```

## Configuration

Runpod endpoint environment. Store secrets as Runpod secrets and reference
them as `{{ RUNPOD_SECRET_<name> }}`.

| Variable | Required | Notes |
|---|---|---|
| `OPENROUTER_API_KEY` | yes (secret) | Use a dedicated key with a credit limit |
| `PI_MODEL` | yes | OpenRouter model id, e.g. `anthropic/claude-sonnet-4.5`; `openrouter/` is prefixed automatically |
| `MATRIX_BOT_PASSWORD` | yes (secret) | Used to log in when there's no token and to re-login on 401 |
| `MATRIX_ACCESS_TOKEN` | optional (secret) | Initial token. If unset, the worker logs in with the password on first run and keeps the token on the volume |
| `PUSH_SECRET` | yes (secret) | Same value as the relay's `PUSH_SECRET` |
| `RELAY_PUSH_URL` | yes | `https://fuchikoma-relay.<subdomain>.workers.dev/_matrix/push/v1/notify`; the worker registers the pusher itself |
| `PI_THINKING` | no | `off`…`max` |
| `PI_TIMEOUT_SECONDS` | no | Default 1200 (20 min), inside the 30-min execution timeout |
| `MATRIX_ROOM_ID` | yes | The primary private room, e.g. `!abc…` (no default; defaults to `pi` mode) |
| `MATRIX_ROOM_IDS` | no | Optional comma-separated extra room IDs (each gets its own isolated session under `sessions/rooms/<slug>/` and defaults to `chat` mode; view with `!rooms`) |
| `MATRIX_HUMAN_USERS` | yes | Comma-separated user IDs the bot answers (no default) |
| `MATRIX_BOT_USER` | yes | The bot's user ID (no default) |
| `MATRIX_HOMESERVER`, `MATRIX_DEVICE_ID`, `MATRIX_DEVICE_DISPLAY_NAME` | no | Default `https://matrix-client.matrix.org`, `pi-runpod-worker`, `pi-runpod-worker` |
| `MATRIX_E2EE` | no | `1` to use an encrypted room; see [Turning on encryption](#turning-on-encryption) |
| `MATRIX_BOT_RECOVERY_KEY` | with E2EE (secret) | Written by `tools/e2ee_bootstrap.py`; restores the bot's identity on a new device |
| `MATRIX_CRYPTO_STORE_PASSPHRASE` | no (secret) | Encrypts the crypto store at rest (AES-256-GCM, scrypt). Changing it makes the store unreadable, which then forces a new device |
| `IMAGE_ENDPOINT_ID` | for images | The image-worker endpoint. Images are off unless this and `IMAGE_RUNPOD_KEY` are set |
| `IMAGE_RUNPOD_KEY` | for images (secret) | A scoped Runpod key for the image endpoint only; held by the handler, never by Pi |
| `IMAGE_MAX_JOBS_PER_REQUEST`, `_PER_TURN`, `_PER_DAY`, `IMAGE_MAX_CALLS_PER_TURN` | no | Caps; defaults 4, 8, 40 workflows and 6 GPU calls per turn |
| `IMAGE_MAX_ASYNC_JOBS_PER_REQUEST`, `_PER_TURN`, `IMAGE_ASYNC_CHUNK_SIZE` | no | Async `run --async` caps and chunk size; defaults 24, 24 workflows and 8 per Runpod job |
| `IMAGE_MAX_BROWSE_IMAGES_PER_TURN`, `IMAGE_MAX_DRIP_SECONDS` | no | Browsing saved images: default 10 images and 120 s of paced posting per turn |
| `IMAGE_OUTPUTS_DIR` | no | Optional absolute path (e.g. `/runpod-volume/outputs`) when both endpoints share one volume: browses locally with zero GPU calls (requires `MATRIX_CRYPTO_STORE_PASSPHRASE` with E2EE; see `docs/image-api.md`) |
| `IMAGE_GPU_PRICE_PER_HOUR` | no | The image GPU's $/hour, so replies and `!status` show a cost estimate |
| `IMAGE_IDLE_SECONDS`, `IMAGE_JOB_TIMEOUT_SECONDS` | no | Default 30 (match the image endpoint's idle timeout) and 900 (cancel a job after this) |

With E2EE on, `MATRIX_BOT_PASSWORD` is required and `MATRIX_ACCESS_TOKEN` is
not used: the encrypted device logs itself in.

The relay uses three Cloudflare secrets: `PUSH_SECRET`, `RUNPOD_KEY` (scoped
to this endpoint) and `RUNPOD_ENDPOINT_ID`.

**No personal or account identifiers are committed.** The worker has no
built-in user, bot or room IDs; they come only from the endpoint's
environment. For local scripts, copy `.env.example` to `.env.local`
(git-ignored) and fill it in; `scripts/*.py` read it automatically, and
values already in your shell win. Keep secrets in a password manager and
export them per shell rather than writing them to `.env.local`.

## Deploy runbook

Steps marked 💲 cost money. Everything else is free. Never set Active
Workers above 0. *(Prefer automating this with a coding agent? See
[docs/agent-bootstrap.md](docs/agent-bootstrap.md).)*

1. **Image (free).** Push to `main`. CI runs the tests and then publishes
   `ghcr.io/<owner>/fuchikoma-worker:latest` and `:sha-<short>`. If the
   package is private, give Runpod a classic GitHub token with only
   `read:packages` (Settings → Container Registry Auth) and select it on the
   endpoint template; public packages need no registry auth.
2. **OpenRouter (free to set up).** Create a key for this bot with a daily
   or total credit limit, then pick `PI_MODEL`.
3. **Runpod secrets (free).** Create `openrouter_api_key`,
   `matrix_bot_password`, `push_secret`, and optionally `matrix_access_token`.
   Generate the push secret with `openssl rand -hex 32`.
4. 💲 **Network volume.** Create a 10 GB volume (or 50+ GB if sharing one
   volume with `image-worker/`) in a datacenter with available CPU workers
   (and GPU stock if you plan to use `image-worker/`). Standard volumes cost
   ~$0.07/GB/mo (~$0.70/mo for 10 GB); high-performance datacenters cost
   ~$0.14/GB/mo. Check the price shown before you create it.
5. **Endpoint (free while idle).** Create a queue-based endpoint:
   - CPU worker cpu3g (2 vCPU / 8 GB, $0.10/hr) or cpu3c (2 vCPU / 4 GB, $0.072/hr)
   - Active workers 0, max workers 1
   - Idle timeout 60 s, execution timeout 1800 s, FlashBoot on
   - The volume from step 4 attached
   - Image and env from the table above

   You pay per second only while a worker runs.
6. **Runpod API key (free).** Create a restricted key that can only run this
   endpoint. This is the relay's `RUNPOD_KEY`.
7. **Relay (free plan).** In `relay/`:
   - `npx wrangler login`
   - `npx wrangler secret put RUNPOD_ENDPOINT_ID`
   - `npx wrangler secret put PUSH_SECRET`
   - `npx wrangler secret put RUNPOD_KEY`
   - `npx wrangler deploy`

   Check it with `python3 scripts/smoke_test.py relay --bad-secret` (URL from `RELAY_URL`),
   which should return a 401.
8. 💲 **First job.** Run `RUNPOD_KEY=… python3 scripts/smoke_test.py runpod`.
   It costs well under 1¢: one cold start plus a sync. This first job:
   - logs in, or validates the token
   - registers the pusher
   - records the sync position
   - answers any message you sent in the last 10 minutes

   Check the pusher with `MATRIX_ACCESS_TOKEN=… python3 scripts/pusher.py list`.
9. 💲 **End to end.** Send `!status` in Element. You should get a reply
   without any model call. Then send a real prompt. Each message costs:
   - about 0.2–1¢ of CPU time (a 1–5 min turn plus the 60 s idle tail)
   - plus the OpenRouter tokens, which usually dominate

### End-to-end checklist

- [ ] `!status` replies within ~30 s of a cold start. It shows "secrets dir private: yes".
- [ ] A prompt shows the typing indicator, then a reply.
- [ ] A second prompt remembers the first (same session). `!new` resets it.
- [ ] Two quick messages both get answered, once each.
- [ ] Ask Pi to `env | sort`: the reply lists no MATRIX/PUSH/RUNPOD variables.
- [ ] Ask Pi to `ls -la /runpod-volume/matrix`: permission denied.
- [ ] Killing a job mid-turn (cancel in the Runpod console) leaves no duplicate replies after the next message.

## Turning on encryption

The bot keeps a cross-signed identity, so Element treats its device as
verified. Its crypto store lives on the volume. Messages it can't decrypt
get an encrypted "please resend". The design and library choice are in
[docs/e2ee-spike.md](docs/e2ee-spike.md).

1. **Bot identity (free, once, on your machine).** You need Python ≥ 3.12.
   ```sh
   cd worker && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   .venv/bin/python -m tools.e2ee_bootstrap          # reads MATRIX_BOT_USER from .env.local
   ```
   It asks for the bot's password and uploads a new cross-signing identity.
   The recovery key goes to `~/fuchikoma-recovery-key.txt` (mode 0600).
   Nothing secret is printed. If the bot already has cross-signing keys, the
   tool stops; `--replace` overwrites them. On matrix.org, the replacement
   has to be approved in a browser, and the tool tells you where.
   `--check FILE` compares a recovery key with the server without changing
   anything.
2. **Store the key (free).** Copy the key file's contents into your password
   manager and a Runpod secret `matrix_bot_recovery_key`, then delete the file.
   Optionally add a `matrix_crypto_store_passphrase` secret
   (`openssl rand -hex 32`).
3. **New room (free).** In Element, create a new private room with
   encryption on, and invite the bot. Keep the old room as a fallback until
   step 5 passes. Encryption can't be turned off once it's on.
4. **Endpoint env (free).** Set `MATRIX_E2EE=1`,
   `MATRIX_BOT_RECOVERY_KEY={{ RUNPOD_SECRET_matrix_bot_recovery_key }}`,
   optionally the passphrase, and `MATRIX_ROOM_ID=<new room id>`. The
   worker accepts the invite itself, but only to `MATRIX_ROOM_ID` and only
   from a `MATRIX_HUMAN_USERS` user. The pusher stays the same.
5. 💲 **Check.** Send `!status`: it should show
   `e2ee: on, device FKPI…, cross-signed: yes`. Element should show the
   bot's device as verified and the messages as encrypted. Then send a real
   prompt.

To go back, unset `MATRIX_E2EE` and point `MATRIX_ROOM_ID` at the old room.
The plain device's state in `matrix/` is untouched by encrypted mode.

## Images

Pi can make images on the image worker (`image-worker/`, a separate GPU
endpoint) through the `fuchikoma-image` command. The root handler makes the
Runpod calls with its own key, enforces the caps, and posts the previews to
the room after Pi's reply: as `m.image`, encrypted in an encrypted room.
Details: [docs/image-api.md](docs/image-api.md).

1. **Image endpoint.** Deploy `ghcr.io/<owner>/fuchikoma-image` as described in
   `image-worker/README.md`, with max workers 1, and put some models on its
   volume.
2. **Key (free).** Create a scoped Runpod key with access to the image endpoint
   only (not the relay's key). Store it as a Runpod secret `image_runpod_key`.
3. **Chat endpoint env (free).** Set `IMAGE_ENDPOINT_ID=<image endpoint id>`,
   `IMAGE_RUNPOD_KEY={{ RUNPOD_SECRET_image_runpod_key }}`, and optionally the
   caps and `IMAGE_GPU_PRICE_PER_HOUR`. Then deploy the new chat image.
4. 💲 **Check.** Send `!status`; it should show
   `images: on (via GPU worker), today 0/40 workflows` (or `(shared volume)`
   when `IMAGE_OUTPUTS_DIR` is set). Then ask Pi for an image. The first one
   includes a GPU cold start of a few minutes.

Pi can also page through images already on the image volume ("show me 5
images matching `*_v2.png`", then "next, 5 seconds apart"). It posts them one
by one, without starting ComfyUI (and with zero GPU calls when
`IMAGE_OUTPUTS_DIR` is configured on a shared volume).

To turn images off again, unset `IMAGE_ENDPOINT_ID`.

## Development

```sh
cd worker && pip install -r requirements-dev.txt && python -m pytest -q
cd image-worker && pip install -r requirements.txt pytest && PYTHONPATH=. python -m pytest -q
cd relay && node --test test/*.test.js
docker build --platform linux/amd64 -t fuchikoma-worker:dev worker/
```

The worker tests use an in-memory homeserver and a fake `pi` binary, so
nothing touches the network. The E2EE integration tests need a throwaway
local Synapse and are skipped without one:

```sh
python3 -m venv /tmp/synapse-venv && /tmp/synapse-venv/bin/pip install matrix-synapse
SYNAPSE_PYTHON=/tmp/synapse-venv/bin/python worker/tests/synapse/start_synapse.sh /tmp/synapse-data
cd worker && FUCHIKOMA_TEST_HOMESERVER=http://127.0.0.1:8008 \
  FUCHIKOMA_TEST_REGISTRATION_SECRET=local-test-only python -m pytest -q tests/test_e2ee_synapse.py
```

CI runs both. The Pi flags used are `--print`, `--no-approve`,
`--model openrouter/<id>`, `--session <path>` and `--`. They were checked
against the Pi 1.4.0 docs, and a local run confirmed that one session file
is created and reused at the given path.

## Not yet verified on the live services

- Whether matrix.org forwards `data.secret` to the push gateway. If it
  doesn't, register the pusher URL as `…/notify/<PUSH_SECRET>`; the relay
  accepts that too.
- Whether the Runpod network volume honours chmod/chown. `!status` reports it.
- Whether matrix.org access tokens expire. Re-login on 401 covers it either way.
- E2EE against matrix.org and Element. It is tested against Synapse only so
  far. Two things to check: the MAS identity-reset approval in
  `tools/e2ee_bootstrap.py`, and that Element shows the bot's device as
  verified.
