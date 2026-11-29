# Architecture

How a message travels from your phone to the Pi agent and back, where the
image worker fits, and which secrets each part holds. For the runbook see
the [README](../README.md); for the design history see [plan.md](plan.md)
and [e2ee-spike.md](e2ee-spike.md).

## Components

```mermaid
flowchart LR
  you["You<br/>Element, phone or laptop"]
  hs["matrix.org<br/>homeserver"]
  or["OpenRouter<br/>model provider"]
  hosts["Model hosts<br/>Hugging Face, Civitai"]

  subgraph cf["Cloudflare · free plan"]
    relay["relay/<br/>push gateway + keepalive cron<br/>🔑 PUSH_SECRET · RUNPOD_KEY (chat)"]
  end

  subgraph cpu["Runpod Serverless · CPU endpoint · 0 active / max 1"]
    handler["Root handler · worker/<br/>lock, sync, decrypt, run Pi, reply<br/>🔑 Matrix password/token · PUSH_SECRET<br/>🔑 E2EE recovery key · store passphrase<br/>🔑 IMAGE_RUNPOD_KEY (image endpoint)"]
    subgraph sandbox["user pi · minimal env"]
      pi["Pi coding agent<br/>pi --print, one turn per message<br/>🔑 OPENROUTER_API_KEY only"]
    end
    cvol[("Chat volume<br/>matrix/ (root 0700) · sessions/ (root)<br/>work/main, home/ (pi)")]
  end

  subgraph gpu["Runpod Serverless · GPU endpoint · image-worker/"]
    img["Image handler + ComfyUI<br/>run_batch · fetch_image · download_model<br/>🔑 HF_TOKEN · CIVITAI_TOKEN (optional)"]
    ivol[("Image volume<br/>models/ · outputs/run_id/")]
  end

  you -- "1 message" --> hs
  hs -- "2 push (event id only)" --> relay
  relay -- "3 POST /run" --> handler
  hs -- "4 /sync" --> handler
  handler -- "5 prompt" --> pi
  pi -- "6 model calls" --> or
  handler -- "7 reply (m.notice)" --> hs
  hs -- "7 reply" --> you
  handler <--> cvol
  pi <--> cvol

  pi -. "a fuchikoma-image (socket)" .-> handler
  handler -. "b run_batch" .-> img
  img -. "c JPEG previews" .-> handler
  handler -. "d m.image after the reply" .-> hs
  img <--> ivol
  img -- "download_model" --> hosts
```

Solid arrows are the chat path; dotted arrows are the image path, used only
when Pi asks for images (and only if `IMAGE_ENDPOINT_ID` and
`IMAGE_RUNPOD_KEY` are set).

## Message path today

1. You send a message in Element. In an encrypted room it leaves your device
   already encrypted.
2. matrix.org pushes to the relay. The push carries only the event id and the
   push secret, never the message.
3. The relay checks the secret and queues a job on the chat endpoint. A cron
   job also wakes it every 12 hours to catch lost pushes.
4. The root handler takes the lock, syncs the room and decrypts new messages.
5. For each message it runs one Pi turn as user `pi`. `!new` and `!status`
   are answered without Pi.
6. Pi calls the model through OpenRouter, with the only secret it has.
7. The handler scrubs known secrets out of the reply and posts it as
   `m.notice`, encrypted in an encrypted room.

## Image path

Details and payloads: [image-api.md](image-api.md).

- **a.** Pi runs `fuchikoma-image`, which asks the handler for images over a
  Unix socket that exists only during the turn and only accepts the `pi`
  user. Pi never holds a Runpod key.
- **b.** The handler checks its caps (allowed actions, workflows per request,
  turn and day, GPU calls per turn), then queues `run_batch` on the GPU
  endpoint with its own scoped key, `IMAGE_RUNPOD_KEY`.
- **c.** The GPU worker renders within its time budget, keeps full-res PNGs on
  its own volume, and returns JPEG previews in the job result. The command
  saves them in Pi's working directory.
- **d.** After Pi's reply (which ends with a GPU-time line), the handler
  uploads the previews to the room as `m.image`: encrypted attachments in an
  encrypted room.

Browsing works the same way with `fuchikoma-image ls` and `fetch-batch`,
which read saved outputs without starting ComfyUI. The handler posts each
image separately, optionally a few seconds apart; the GPU worker is already
idle while they arrive.

Data moves between the workers only as job input and output. The two volumes
are separate and may be in different datacenters.

## Trust boundaries

- **The root handler** is the only part that holds Matrix credentials and
  E2EE keys. The crypto store is only ever opened in a root-only `/tmp` dir.
- **Pi** runs as the unprivileged `pi` user with an environment built from
  scratch (`pi_runner.build_env`). It can read and write `work/` and `home/`,
  but not `matrix/` or `sessions/`. Anything that reaches Pi, including web
  pages and files, should be treated as able to steer it, so Pi gets no key
  it doesn't need.
- **The image worker** holds no chat credentials and, in the default
  two-volume layout, can't reach the chat volume. If it were compromised, it
  would expose GPU time, its models and outputs, and at most the download
  tokens. *(Optional shared-volume mode via `IMAGE_OUTPUTS_DIR` trades away
  that volume boundary for zero-GPU local browsing — the GPU worker can then
  read `matrix/` and `sessions/`, so `MATRIX_CRYPTO_STORE_PASSPHRASE` is
  enforced in E2EE mode; see `docs/image-api.md`.)*
- **Each caller gets its own scoped Runpod key**: the relay's key reaches
  only the chat endpoint, the handler's `IMAGE_RUNPOD_KEY` only the image
  endpoint.
  Scoped keys expire; an expired one silently stops that path.

## Credentials

| Secret | Held by | Purpose | Pi can read it |
|---|---|---|---|
| `PUSH_SECRET` | relay, chat worker | Proves a push came from the bot's pusher; the worker registers the pusher | no |
| `RUNPOD_KEY` | relay | Queues jobs on the chat endpoint only (scoped, expires) | no |
| `OPENROUTER_API_KEY` | chat worker | Model calls; use a dedicated key with a credit limit | **yes, the only one** |
| `MATRIX_BOT_PASSWORD` | chat worker | Bot login and re-login; required in encrypted mode | no |
| `MATRIX_ACCESS_TOKEN` | chat worker | Optional first token; the current one lives in root-only `matrix/` | no |
| `MATRIX_BOT_RECOVERY_KEY` | chat worker | Signs a new bot device after the crypto store is lost | no |
| `MATRIX_CRYPTO_STORE_PASSPHRASE` | chat worker | Optional: encrypts the crypto store archive on the volume | no |
| `IMAGE_RUNPOD_KEY` | chat worker | Lets the handler queue image jobs; scoped to the image endpoint | no, by rule |
| `HF_TOKEN`, `CIVITAI_TOKEN` | image worker | Optional gated downloads, each sent only to its own hosts (`TOKEN_HOSTS`) | no |
| GitHub token, `read:packages` | Runpod account | Pulls both private images from GHCR | no |

## Who can read your messages

- **Your devices:** always.
- **matrix.org:** everything in an unencrypted room. In an encrypted room only
  ciphertext, plus metadata: who, when, and message sizes.
- **The relay:** never. A push carries only an event id.
- **The chat worker:** always. It has to decrypt messages to answer them.
- **OpenRouter and the model provider:** every prompt, in plain text.
- **Runpod job storage:** image workflows (including any prompt text in them)
  and the returned previews, for as long as Runpod keeps job results. This is
  outside Matrix encryption, like prompts sent to OpenRouter.

## Backend variants (future options)

The chat worker stays the CPU coordinator in every variant; only what sits
behind it changes. The image request format should be written down
independently of any backend, so these can be swapped by config.

**Where Pi's model runs**

- **OpenRouter** (today).
- **A Runpod GPU model endpoint** (for example the vLLM worker, which serves
  an OpenAI-compatible API). The GPU is billed only while it generates, and
  Pi's tool work stays on the cheap CPU worker. Expect cold starts of minutes
  for large weights, and check tool-calling quality before relying on an
  open model. `PI_PROVIDER` and `PI_API_KEY_ENV` are already settings; Pi's
  custom-provider config format hasn't been checked yet.
- **Not recommended:** the whole chat worker on a GPU. The GPU would be
  billed for the whole turn, including the minutes Pi spends in the shell.

A **localhost model proxy** in the root handler would let any of these work
without Pi holding a real key. Pi would get a placeholder key and the proxy's
address; the proxy adds the real key and can enforce a token budget per turn.

**Where images are made**

| Backend | Runs on | Good for | Key held by |
|---|---|---|---|
| ComfyUI on GPU (`image-worker/` today) | Runpod GPU endpoint | Local and fine-tuned models, LoRAs | image worker (download tokens only) |
| ComfyUI with API nodes | Runpod CPU endpoint | Hosted models (billed per image via Comfy.org credits) mixed with local CPU steps | image worker (Comfy.org key) |
| Direct image API call | the chat worker's root handler | One prompt in, one image out, no extra pod | root handler |

The image worker's handler only talks to ComfyUI over HTTP, so a CPU variant
would mostly need a different Dockerfile (non-CUDA ComfyUI, `--cpu`). Hosted
APIs bill per image rather than per second, so the handler's caps matter at
least as much there.
