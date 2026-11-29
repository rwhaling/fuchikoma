# Image API

How the chat worker asks for images, at both of its interfaces. The design
and trust boundaries are in [architecture.md](architecture.md).

```
Pi ──fuchikoma-image──▶ socket ──▶ ImageBroker (root handler) ──IMAGE_RUNPOD_KEY──▶ image backend
   ◀── saved JPEGs ────────────◀── previews ◀──────────────────────────────────────── (image-worker/)
                                   └─▶ posted to the room after Pi's reply (m.image, encrypted in E2EE mode)
```

Example payloads for the backend interface live in
[`contracts/image-worker/`](../contracts/image-worker/). Both sides test against
them: `image-worker/tests/test_contract.py` checks that the real handler's
responses have every field the examples have, with the same JSON types, and
`worker/tests/test_images.py` feeds the same examples to the broker. Change an
example and both test suites must still pass.

## 1. Pi ↔ handler: the `fuchikoma-image` command

Pi runs `fuchikoma-image` (installed in the chat image as
`/usr/local/bin/fuchikoma-image`; source `worker/tools/fuchikoma_image.py`).

| Command | GPU? | What it does |
|---|---|---|
| `status` | no | Limits, and what's used today and this turn |
| `models` | yes | Models on the image volume (`list_models`) |
| `run FLOW.json [...] [--no-post]` | yes | Runs ComfyUI API-format workflows (`run_batch`) |
| `fetch RUN_ID/NAME.png [--max-side N] [--no-post]` | yes | A bigger JPEG preview of one saved image (`fetch_image`) |

A `FLOW.json` holds one workflow in ComfyUI's API format (nodes keyed by id,
each with `class_type` and `inputs`), or `{"jobs": [{"id": ..., "workflow": {...}}]}`.
Results are saved under `./images/<run_id>/` in Pi's working directory, and
posted to the room after Pi's reply unless `--no-post` is given.

**Wire format.** The command connects to the Unix socket named in
`$FUCHIKOMA_IMAGE_SOCKET`, writes one line of JSON, and reads one line back.

```jsonc
// requests
{"action": "status"}
{"action": "models"}
{"action": "run", "jobs": [{"id": "cat", "workflow": {...}}], "post": true}
{"action": "fetch", "file": "fk-20261129T040500-1/cat.png", "max_side": 1600, "post": true}

// every reply
{"ok": true, ...}            // action-specific fields, below
{"ok": false, "error": "..."} // refusals and failures, readable by Pi, never containing secrets
```

A successful `run` reply carries:

- `run_id`, `results`, `partial`, `errors` and `skipped`, passed through from
  the backend;
- `images`: a list of `{name, mime, data_b64}`, the JPEG previews, or the
  contact sheet when there are no previews;
- `posted`;
- `jobs_left_today`.

**What the socket enforces**:
- **Who can connect.** Only the `pi` user (checked with `SO_PEERCRED`). The
  socket lives in a fresh root:pi `0750` directory that exists only for the
  current Pi turn.
- **Which actions.** Only the four above. `download_model`, raw full-size
  images and `inspect` are never reachable.
- **Caps**, set in the endpoint env:

  | Setting | Default | What it limits |
  |---|---|---|
  | `IMAGE_MAX_JOBS_PER_REQUEST` | 4 | workflows in one `run` |
  | `IMAGE_MAX_JOBS_PER_TURN` | 8 | workflows in one Pi turn |
  | `IMAGE_MAX_JOBS_PER_DAY` | 40 | workflows per UTC day, counted in root-only `matrix/image_usage.json` |
  | `IMAGE_MAX_CALLS_PER_TURN` | 6 | GPU calls of any kind in one Pi turn |

- **Request size.** At most 512 KiB per workflow and 4 MiB per request.
  `fetch` paths must be relative, without `..`, and `max_side` must be
  64–2048.

**Cost reporting.** After a turn that used the GPU, the reply ends with a line like
`🖼 2 workflows, image GPU ≈95 s (≈$0.02)`. GPU seconds are Runpod's
`executionTime + delayTime` (the delay includes the cold start) plus
`IMAGE_IDLE_SECONDS` (default 30, the endpoint's idle timeout) per call. The
dollar figure appears only when `IMAGE_GPU_PRICE_PER_HOUR` is set. `!status`
shows the day's totals. The figure is an estimate, not Runpod's bill.

## 2. Handler ↔ image backend: Runpod jobs

The broker queues a job on `IMAGE_ENDPOINT_ID` with `POST /v2/<id>/run`, polls
`GET /status/<job>` every 3 s, and sends `POST /cancel/<job>` when
`IMAGE_JOB_TIMEOUT_SECONDS` (default 900) passes. `IMAGE_RUNPOD_KEY` should be
a scoped Runpod key with access to this one endpoint only. It is separate
from the relay's key, held only by the root handler, and scrubbed from
replies.

Job input (`{"input": ...}`) and the `output` of a completed job:

| Action | Input | Output |
|---|---|---|
| `list_models` | `{"action": "list_models"}` | `status`, `models: {folder: [{name, size_mb}]}`, `disk` |
| `run_batch` | `action`, `run_id`, `jobs: [{id, workflow}]`, `return_previews: true`, `contact_sheet: true` | `status`, `run_id`, `output_dir`, `count`, `results: [{id, files, seconds}]`, `disk`, `contact_sheet_file`, `contact_sheet_b64`, `previews: [{id, file, mime, data_b64}]`; plus `partial`, `errors: [{id, error, timed_out}]`, `skipped: [id]` when not everything ran |
| `fetch_image` | `action`, `file`, `max_side` (the broker never sends `raw`) | `status`, `file`, `mime`, `bytes`, `data_b64` (JPEG) |
| any, on error | | `{"status": "error", "error": "Type: message"}` (the Runpod job still shows COMPLETED) |

Full-size PNGs stay on the image volume under `outputs/<run_id>/`. Only
JPEG previews travel back, inside the job result, which Runpod keeps for a
while after the job ends.

## Adding another backend

The broker only needs `run(job_input) -> output` for the three actions above.
A different backend implements those same actions and outputs. Options:

- the image-worker code on a CPU endpoint, using ComfyUI's API nodes;
- a direct call to a hosted image API from the handler, with no extra
  endpoint.

Either way it gets its own example payloads, checked by both sides' tests.
Pi's side doesn't change.
