# image-worker

The GPU side of fuchikoma (formerly the separate `fuchikoma-image` repo; the
image is still published as `ghcr.io/<owner>/fuchikoma-image`). A generic
Runpod Serverless GPU wrapper around `runpod/comfyui:1.3.3-comfyuiv0.30.0-cuda13.0`.

Reads models from `/runpod-volume/models/` and writes full-resolution outputs to `/runpod-volume/outputs/<run_id>/`, returning compact JPEG contact sheets and previews in the job response.

## Actions (`input.action`)

- `list_models` — lists files under `/runpod-volume/models/*` and volume disk space.
- `inspect` — `list_models` + ComfyUI `system_stats` and available node class names.
- `run_batch` *(default)* — runs a `jobs: [{id, workflow}]` array in one warm GPU pass, saves full-res PNGs + `manifest.jsonl` under `/runpod-volume/outputs/<run_id>/`, and returns `contact_sheet_b64` (and `previews` when ≤ 4 jobs).
- `fetch_image` — returns a single saved image from `/runpod-volume/outputs/<file>` (JPEG preview by default, or `raw: true` for PNG).
- `download_model` — downloads an `https://` model/LoRA URL into `/runpod-volume/models/<folder>/<filename>` atomically (optional `bearer_token_env` for gated downloads).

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
