# Bootstrapping & Task Development with a Coding Agent

This guide shows how to use a local coding agent (such as [Pi](https://pi.dev)
or Claude Code) to:

1. **Bootstrap a fresh `fuchikoma` deployment** end-to-end (Cloudflare relay,
   Runpod Serverless CPU + optional GPU endpoints, Network Volume, Matrix E2EE).
2. **Develop private "Task Capsules"** (domain playbooks, workflow scripts,
   prompting skills) on your volume while keeping this repository 100% generic
   and secret-free.

---

## 1. Local Agent Prerequisites

Give your local coding agent access to the tools it needs to inspect, deploy,
and verify infrastructure without manual copy-paste:

| Tool | Purpose | Setup |
|---|---|---|
| **Runpod MCP server** | Create/inspect volumes, endpoints, secrets, stock, and billing via structured tool calls | Connect Runpod's hosted MCP server (`https://mcp.runpod.io/`; see Runpod's MCP docs for current auth setup) |
| **`gh` CLI** | Inspect GitHub Actions builds, published GHCR SHA tags, and PRs | `gh auth login` |
| **`wrangler` CLI** | Deploy the Cloudflare Worker push gateway (`relay/`) | `npx wrangler login` |
| **Python ≥ 3.12** | Run local tests, `scripts/smoke_test.py`, and one-time `tools/e2ee_bootstrap.py` | Local venv |

### Ground rules to give your agent up front
Have your agent read **[CLAUDE.md](../CLAUDE.md#ground-rules-owners-standing-preferences)**
first — all of its security, secret-handling, and commit rules apply to
deployments too. In particular:

- **Quote costs and get explicit approval** before creating billable resources
  or running GPU jobs, and **never set Active Workers (`workers.min`) above `0`**.
- **Verify every mutation with a read-back** (`get_endpoint`, `list_pods`,
  `list_network_volumes`) — especially deleting temporary staging pods.

---

## 2. Agent-Driven Bootstrap Sequence

Have your coding agent walk through these stages in order:

### Stage A — Pick a datacenter & storage layout
- Check live CPU **and** GPU stock in the same datacenter before creating any
  network volume (volumes cannot be moved across datacenters).
- **Two-volume layout (default, strongest isolation):**
  - Small volume (`10 GB`) for chat state (`matrix/`, `sessions/`, `home/`, `work/`).
  - Separate larger volume (`50+ GB`) for `image-worker/` (`models/`, `outputs/`).
- **Single shared volume (optional, instant `$0`-GPU mobile browsing):**
  - One volume (`50+ GB`) mounted by both endpoints in a datacenter with both
    CPU and GPU capacity.
  - Set `IMAGE_OUTPUTS_DIR=/runpod-volume/outputs` on the chat endpoint,
    `MIN_FREE_GB=5` on the image endpoint, and **always set
    `MATRIX_CRYPTO_STORE_PASSPHRASE`** (enforced at startup with `MATRIX_E2EE=1`).
    See [docs/image-api.md](image-api.md#shared-volume-local-browsing-image_outputs_dir)
    for the full trust trade-off.

### Stage B — Deploy the chat worker & relay
1. Fork or clone this repo; push to `main` so CI publishes
   `ghcr.io/<owner>/fuchikoma-worker:sha-<short>`. *(If the repo and GHCR
   package are public, Runpod needs no registry auth token; if private, add a
   classic GitHub PAT with `read:packages` only.)*
2. Create Runpod secrets (`openrouter_api_key`, `matrix_bot_password`,
   `push_secret`).
3. Create the CPU Serverless endpoint (`cpu3g` — optionally with fallback CPU
   flavors such as `cpu5g` / `cpu3c` to avoid single-pool throttling — `min: 0`,
   `max: 1`, `idleTimeout: 60`, `timeout: 1800`, FlashBoot ON) mounting the volume.
4. Create a **scoped** Runpod API key restricted to that single CPU endpoint,
   and deploy `relay/` with `wrangler secret put` + `wrangler deploy`.
5. Smoke test:
   - `python3 scripts/smoke_test.py relay --bad-secret` → expects `401` (free).
   - `python3 scripts/smoke_test.py runpod` → registers the pusher (<1¢).
   - Send `!status` in Element → verifies the full loop with `$0` LLM spend.

### Stage C — Turn on End-to-End Encryption (recommended)
1. Run `e2ee_bootstrap` locally once from `worker/` (Python ≥ 3.12) to create
   the bot's cross-signing identity (`~/fuchikoma-recovery-key.txt`, mode `0600`):
   ```sh
   cd worker && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   .venv/bin/python -m tools.e2ee_bootstrap   # reads MATRIX_BOT_USER from .env.local
   ```
   *(On matrix.org, replacing an existing cross-signing identity with `--replace`
   requires browser approval; the tool prints the URL.)*
2. Save the recovery key and a random `MATRIX_CRYPTO_STORE_PASSPHRASE`
   (`openssl rand -hex 32`) as Runpod secrets, then delete the local key file.
3. Create a new encrypted private Matrix room, invite the bot, set
   `MATRIX_E2EE=1` + `MATRIX_ROOM_ID=<new room>` + the two secret refs on the
   CPU endpoint, and verify `!status` reports `e2ee: on, cross-signed: yes`.

### Stage D — Optional GPU image worker (`image-worker/`)
1. Deploy `ghcr.io/<owner>/fuchikoma-image:sha-<short>` on a GPU Serverless
   endpoint (pick a GPU pool with `HIGH` stock in your volume's datacenter,
   `min: 0`, `max: 1`, `idleTimeout: 30`, FlashBoot ON).
2. Stage base model weights onto `/runpod-volume/models/` — cheapest via a
   short-lived CPU pod mounting the volume (check the hourly price shown before
   creating it, and terminate it immediately after with `list_pods` read-back),
   or via `download_model`.
3. Create a **second scoped** Runpod API key (Read/Write, restricted to the GPU
   endpoint only), store it as a Runpod secret, and set `IMAGE_ENDPOINT_ID`,
   `IMAGE_RUNPOD_KEY`, and `IMAGE_GPU_PRICE_PER_HOUR` on the chat endpoint.
4. **Test in Element (note: each GPU request bills active GPU time):**
   - Send `!status` (free; should show `images: on (via GPU worker)` or
     `images: on (shared volume)`).
   - Ask Pi to list the models on the image volume (Pi runs `fuchikoma-image
     models` internally through its per-turn socket — you don't type
     `fuchikoma-image` directly in Element).
   - Ask Pi for a 1–2 image test run.

---

## 3. Developing Private Task Capsules

Keep your domain-specific work (prompting guides, workflow builders, dataset
notes, preferences) **out of the public `fuchikoma` repo**. Instead, package
each workflow as a self-contained **Task Capsule** in a local-only directory
and upload it to `/runpod-volume/work/main/<task-name>/` (owned by `pi`, uid
`1001:1001`).

### Recommended capsule structure
```text
/runpod-volume/work/main/
  AGENTS.md                  # Short index: one line per capsule -> path to TASK.md
  <task-name>/
    TASK.md                  # Goals, preferences, staged model filenames, CLI rules
    build_workflow.py        # Small stdlib helper that emits valid ComfyUI API JSON
    skills/                  # Domain/prompting guides the deployed agent can read
    workflows/               # Reference API-format workflow JSON templates
```

### How Pi finds capsules & visibility notes
- **Discovery:** Pi automatically loads `AGENTS.md` from its agent dir (copied
  from `worker/templates/AGENTS.md`) and from its working directory
  (`/runpod-volume/work/main/AGENTS.md`), so keeping a short 1-line-per-capsule
  index in `work/main/AGENTS.md` lets Pi find `<task-name>/TASK.md` on demand
  without bloating the main system prompt.
- **Visibility:** Capsules live in `work/main/`, which is readable and writable
  by `pi` (so anything Pi reads or executes can access them), and in
  shared-volume mode the GPU worker can read them too. Keep workflow knowledge
  in capsules — **never credentials or secrets**.

---

## 4. Context & Cost Hygiene Tips

- **Watch LLM context growth in long sessions:** Images and large tool outputs
  accumulate quickly in token count. Compact or restart long sessions regularly
  (e.g. `/compact` in Pi or Claude Code), and delegate visual inspection
  (contact sheets, screenshots) to a separate stateless session (such as
  `pi --print --no-session`) that returns only a short text/JSON critique to
  your main coding session.
- **Pick the right `PI_MODEL` for the job:** Switching models on the chat
  worker is a single env var (`PI_MODEL` on the Runpod endpoint, zero code
  change). Fast, low-cost OpenRouter models work well for routine orchestration
  and browsing; save frontier models for architecture and debugging.
- **Batch GPU work by model/LoRA:** In ComfyUI, swapping a UNET or LoRA
  re-patches weights on every swap. Grouping workflows by `(model, lora,
  weight)` keeps steady-state throughput noticeably faster.
