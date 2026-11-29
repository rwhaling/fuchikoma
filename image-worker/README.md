# image-worker

The GPU side of fuchikoma (formerly the separate `fuchikoma-image` repo; the
image is still published as `ghcr.io/<owner>/fuchikoma-image`). A generic
Runpod Serverless GPU wrapper around `runpod/comfyui:1.3.3-comfyuiv0.30.0-cuda13.0`.

Reads models from `/runpod-volume/models/` and writes full-resolution outputs to `/runpod-volume/outputs/<run_id>/`, returning compact JPEG contact sheets and previews in the job response.

## Actions (`input.action`)

- `list_models` — lists files under `/runpod-volume/models/*` and volume disk space.
- `inspect` — `list_models` + ComfyUI `system_stats` and available node class names.
- `run_batch` *(default)* — runs a `jobs: [{id, workflow}]` array in one warm GPU pass, saves full-res PNGs + `manifest.jsonl` under `/runpod-volume/outputs/<run_id>/`, and returns `contact_sheet_b64` (and `previews` when ≤ 4 jobs).
  - The whole job runs within `JOB_BUDGET_SECONDS` (default 540; keep it under the endpoint's execution timeout), counted from job start, ComfyUI startup included. Each workflow gets `min(job_timeout_seconds, time left)`.
  - A workflow that fails or times out goes into `errors` and the batch carries on; a timed-out one is interrupted in ComfyUI. Workflows that no longer fit go into `skipped`. Either case sets `partial: true`, and the response still carries what did finish.
- `fetch_image` — returns a single saved image from `/runpod-volume/outputs/<file>` (JPEG preview by default, or `raw: true` for PNG).
- `download_model` — downloads an `https://` model/LoRA URL into `/runpod-volume/models/<folder>/<filename>` atomically.
  - For gated downloads, `bearer_token_env` may name only a token from `TOKEN_HOSTS` in `handler.py`: `HF_TOKEN` (sent only to huggingface.co / hf.co) or `CIVITAI_TOKEN` (civitai.com). The worker refuses any other name or host before sending anything.
  - After a redirect, the token is re-attached only if the new URL is `https` and on one of that token's hosts. A same-host redirect (for example a renamed Hugging Face repo) keeps it; a redirect to a CDN, another site or plain `http` drops it.
  - Downloads leave `MIN_FREE_GB` free: the worker refuses up front if the volume is already below that, refuses a file whose `Content-Length` won't fit, and stops a download without one once it passes the limit. The partial file is deleted.
  - To add a source, edit `TOKEN_HOSTS`. Never pass a variable name through from a caller.

## Recommended Runpod Serverless settings

- **Type:** Queue-based GPU (`workers.min: 0`, `workers.max: 1`, `idleTimeout: 30`, `timeout: 600000`, `flashboot: FLASHBOOT`)
- **Volume:** Dedicated Network Volume mounted at `/runpod-volume` (separate from chat state)
- **GPU:** `BLACKWELL_32` (`RTX PRO 4500`, `minCudaVersion: 13.0`) or `ADA_24` (`RTX 4090`, `minCudaVersion: 13.0`)

## Development

```bash
cd image-worker
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
PYTHONPATH=. .venv/bin/pytest -q
```
