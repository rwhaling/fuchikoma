"""Images for Pi without giving Pi a key: the root-side go-between.

    Pi ──fuchikoma-image (CLI, runs as `pi`)──▶ Unix socket ──▶ ImageBroker (root)
        ──IMAGE_RUNPOD_KEY──▶ image endpoint (image-worker/) ──▶ JPEG previews
        ──▶ the CLI saves them in Pi's work dir; the Bot posts them after the reply

The socket only exists while a Pi turn runs, and only the `pi` user can
connect to it (checked with SO_PEERCRED). The broker decides what Pi may do:

  * actions: status, models (list_models), run (run_batch), fetch (fetch_image),
    list (list_outputs) and fetch_batch. Never download_model, raw full-size
    images, or anything else.
  * caps (endpoint env): workflows per request, per turn and per day, and GPU
    calls per turn. The per-day count lives in matrix/image_usage.json.
  * browsing (fetch, fetch_batch) doesn't count toward the daily workflow cap;
    it has its own per-turn image cap, and paced posting has a total delay
    budget so a turn can't stall the job.
  * a GPU-time estimate per turn, posted with the reply and shown in !status.

The request/response format on both sides is in docs/image-api.md, with
example payloads in contracts/image-worker/.
"""

from __future__ import annotations

import base64
import fnmatch
import json
import os
import shutil
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import requests

from .state import atomic_write_text, read_text

SOCKET_ENV = "FUCHIKOMA_IMAGE_SOCKET"
RUNPOD_API = "https://api.runpod.ai/v2"
USER_AGENT = "fuchikoma-worker/1.0"
TERMINAL = {"COMPLETED", "FAILED", "CANCELLED", "TIMED_OUT"}
MAX_REQUEST_BYTES = 4 * 1024 * 1024
MAX_FETCH_SIDE = 2048
MAX_FETCH_BATCH = 10  # matches the image worker's MAX_FETCH_BATCH
# Mirrors image-worker/handler.py (IMAGE_EXTENSIONS, SKIP_NAMES). Keep in sync;
# local browse contract tests in tests/test_local_browse.py guard against drift.
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp")
SKIP_NAMES = ("contact_sheet.jpg",)
DECODE_TIMEOUT_SECONDS = 15.0
ENCODE_HELPER = Path(__file__).resolve().parents[1] / "tools" / "encode_preview.py"
MAX_POST_DELAY = 15.0
MAX_LIST_LIMIT = 200


class ImageError(Exception):
    """A refusal or failure that is reported to Pi (never contains secrets)."""


class JobNotFound(ImageError):
    """Runpod returned HTTP 404 for a job id (expired or unknown)."""


def _int(env: dict[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    value = int(raw)
    if value < 0:
        raise ValueError(f"{name} must be >= 0")
    return value


@dataclass
class ImageSettings:
    endpoint_id: str
    api_key: str = field(repr=False)
    max_jobs_per_request: int = 4
    max_jobs_per_turn: int = 8
    max_jobs_per_day: int = 40
    max_async_jobs_per_request: int = 24
    max_async_jobs_per_turn: int = 24
    async_chunk_size: int = 8
    max_calls_per_turn: int = 6
    max_status_checks_per_turn: int = 5
    gpu_price_per_hour: float | None = None
    idle_seconds: int = 30
    job_timeout: float = 900.0
    poll_interval: float = 3.0
    max_workflow_bytes: int = 512 * 1024
    max_browse_images_per_turn: int = 10
    max_drip_seconds: int = 120
    outputs_dir: Path | None = None
    decode_as: str | None = "pi"

    @classmethod
    def from_env(cls, env: dict[str, str]) -> "ImageSettings | None":
        """None (images off) unless both IMAGE_ENDPOINT_ID and IMAGE_RUNPOD_KEY are set."""
        endpoint = env.get("IMAGE_ENDPOINT_ID", "").strip()
        key = env.get("IMAGE_RUNPOD_KEY", "").strip()
        if not endpoint or not key:
            return None
        price = env.get("IMAGE_GPU_PRICE_PER_HOUR", "").strip()
        outputs_raw = env.get("IMAGE_OUTPUTS_DIR", "").strip()
        outputs_dir: Path | None = None
        if outputs_raw:
            outputs_dir = Path(outputs_raw)
            if not outputs_dir.is_absolute():
                raise ValueError(f"IMAGE_OUTPUTS_DIR must be an absolute path (got {outputs_raw!r})")
            if not outputs_dir.is_dir():
                raise ValueError(f"IMAGE_OUTPUTS_DIR does not exist or is not a directory: {outputs_raw!r}")
        chunk_size = _int(env, "IMAGE_ASYNC_CHUNK_SIZE", 8)
        if chunk_size < 1:
            raise ValueError("IMAGE_ASYNC_CHUNK_SIZE must be >= 1")
        return cls(
            endpoint_id=endpoint,
            api_key=key,
            max_jobs_per_request=_int(env, "IMAGE_MAX_JOBS_PER_REQUEST", 4),
            max_jobs_per_turn=_int(env, "IMAGE_MAX_JOBS_PER_TURN", 8),
            max_jobs_per_day=_int(env, "IMAGE_MAX_JOBS_PER_DAY", 40),
            max_async_jobs_per_request=_int(env, "IMAGE_MAX_ASYNC_JOBS_PER_REQUEST", 24),
            max_async_jobs_per_turn=_int(env, "IMAGE_MAX_ASYNC_JOBS_PER_TURN", 24),
            async_chunk_size=chunk_size,
            max_calls_per_turn=_int(env, "IMAGE_MAX_CALLS_PER_TURN", 6),
            gpu_price_per_hour=float(price) if price else None,
            idle_seconds=_int(env, "IMAGE_IDLE_SECONDS", 30),
            job_timeout=float(_int(env, "IMAGE_JOB_TIMEOUT_SECONDS", 900)),
            max_browse_images_per_turn=_int(env, "IMAGE_MAX_BROWSE_IMAGES_PER_TURN", 10),
            max_drip_seconds=_int(env, "IMAGE_MAX_DRIP_SECONDS", 120),
            outputs_dir=outputs_dir,
            decode_as=env.get("PI_RUN_AS", "pi") or None,
        )

    def cost(self, seconds: float) -> str:
        if self.gpu_price_per_hour is None:
            return ""
        return f" (≈${seconds * self.gpu_price_per_hour / 3600:.2f})"


# --- Runpod --------------------------------------------------------------------


@dataclass
class JobResult:
    job_id: str
    output: Any
    execution_ms: int
    delay_ms: int


class RunpodEndpoint:
    """Queue one job on an endpoint and wait for it: POST /run, poll
    /status/<id>, POST /cancel/<id> when it runs past `timeout`."""

    def __init__(
        self,
        endpoint_id: str,
        api_key: str,
        *,
        timeout: float = 900.0,
        poll: float = 3.0,
        http: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        base: str = RUNPOD_API,
    ):
        self.url = f"{base.rstrip('/')}/{endpoint_id}"
        self._key = api_key
        self.timeout = timeout
        self.poll = poll
        self.http = http or requests.Session()
        self.sleep = sleep
        self.clock = clock

    def __repr__(self) -> str:
        return "RunpodEndpoint(<redacted>)"

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        try:
            resp = self.http.request(
                method,
                self.url + path,
                json=body,
                headers={"Authorization": f"Bearer {self._key}", "User-Agent": USER_AGENT},
                timeout=30,
            )
        except requests.RequestException as e:
            raise ImageError(f"could not reach the image endpoint: {type(e).__name__}") from None
        if resp.status_code in (401, 403):
            raise ImageError("the image endpoint rejected IMAGE_RUNPOD_KEY (expired, or not scoped to this endpoint?)")
        if resp.status_code == 404:
            raise JobNotFound("the image endpoint returned HTTP 404")
        if resp.status_code >= 400:
            raise ImageError(f"the image endpoint returned HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError:
            raise ImageError("the image endpoint returned something that isn't JSON") from None
        return data if isinstance(data, dict) else {}

    def run(self, job_input: dict, cancel: threading.Event | None = None) -> JobResult:
        """`cancel`, when set (the Pi turn ended), stops the wait at once and
        cancels the Runpod job, so nothing outlives the turn."""
        if cancel is not None and cancel.is_set():
            raise ImageError("the Pi turn has ended")
        data = self._call("POST", "/run", {"input": job_input})
        job_id = str(data.get("id") or "")
        if not job_id:
            raise ImageError("the image endpoint didn't return a job id")
        deadline = self.clock() + self.timeout
        status = data.get("status")
        while status not in TERMINAL:
            if cancel is not None and cancel.is_set():
                self._cancel(job_id)
                raise ImageError("the Pi turn ended, so the image job was cancelled")
            if self.clock() >= deadline:
                self._cancel(job_id)
                raise ImageError(f"the image job didn't finish within {self.timeout / 60:.0f} min and was cancelled")
            if cancel is not None:
                cancel.wait(self.poll)  # wakes at once when the turn ends
            else:
                self.sleep(self.poll)
            if cancel is not None and cancel.is_set():
                continue  # cancel before polling again
            data = self._call("GET", f"/status/{job_id}")
            status = data.get("status")
        if status != "COMPLETED":
            detail = str(data.get("error") or "")[:300]
            raise ImageError(f"the image job ended {status}" + (f": {detail}" if detail else ""))
        return JobResult(job_id, data.get("output"), int(data.get("executionTime") or 0), int(data.get("delayTime") or 0))

    def submit(self, job_input: dict) -> str:
        """Queue one job on the endpoint and return its job_id without waiting."""
        data = self._call("POST", "/run", {"input": job_input})
        job_id = str(data.get("id") or "")
        if not job_id:
            raise ImageError("the image endpoint didn't return a job id")
        return job_id

    def status(self, job_id: str) -> dict:
        """Fetch current status of a previously submitted job without polling."""
        return self._call("GET", f"/status/{job_id}")

    def cancel(self, job_id: str) -> dict:
        """Cancel a previously submitted job."""
        return self._call("POST", f"/cancel/{job_id}")

    def _cancel(self, job_id: str) -> None:
        try:
            self._call("POST", f"/cancel/{job_id}")
        except ImageError:
            pass


# --- usage -----------------------------------------------------------------------


class UsageLedger:
    """Workflows submitted and GPU seconds today (UTC), on the volume."""

    def __init__(self, path: Path, now: Callable[[], float] = time.time):
        self.path = path
        self.now = now

    def _today(self) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(self.now()))

    def get(self) -> dict:
        raw = read_text(self.path)
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}
        if not isinstance(data, dict) or data.get("day") != self._today():
            return {"day": self._today(), "jobs": 0, "gpu_seconds": 0.0}
        return {"day": data["day"], "jobs": int(data.get("jobs", 0)), "gpu_seconds": float(data.get("gpu_seconds", 0.0))}

    def add(self, jobs: int, gpu_seconds: float) -> dict:
        data = self.get()
        data["jobs"] += jobs
        data["gpu_seconds"] = round(data["gpu_seconds"] + gpu_seconds, 1)
        atomic_write_text(self.path, json.dumps(data))
        return data


class AsyncJobStore:
    """Tracks async jobs submitted through this broker (next to image_usage.json).

    Enforces that job-status and job-cancel only touch jobs submitted by this
    broker, maps expired 404s back to their run_id, and ensures each completed
    chunk's GPU seconds are recorded in UsageLedger at most once.
    """

    MAX_GROUPS = 200

    def __init__(self, path: Path):
        self.path = path

    def _load(self) -> dict[str, dict]:
        raw = read_text(self.path)
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict[str, dict]) -> None:
        if len(data) > self.MAX_GROUPS:
            # Keep the most recently added groups.
            keys = list(data.keys())[-self.MAX_GROUPS :]
            data = {k: data[k] for k in keys}
        atomic_write_text(self.path, json.dumps(data))

    def record_chunk(self, run_id: str, job_id: str) -> None:
        """Append one accepted chunk immediately so a later failure never leaves it untracked."""
        data = self._load()
        group = data.get(run_id) or {
            "run_id": run_id,
            "jobs": [],
            "delay_recorded": False,
            "idle_recorded": False,
            "any_executed": False,
        }
        if not any(j.get("id") == job_id for j in group["jobs"]):
            group["jobs"].append({"id": job_id, "recorded": False})
        data[run_id] = group
        self._save(data)

    def lookup(self, ref: str) -> tuple[str, dict] | None:
        """Find a group by run_id or by any of its chunk job_ids."""
        data = self._load()
        if ref in data:
            return ref, data[ref]
        for run_id, group in data.items():
            if any(j.get("id") == ref for j in group.get("jobs", [])):
                return run_id, group
        return None

    def record_terminal_gpu_seconds(
        self, run_id: str, job_id: str, execution_ms: int, delay_ms: int, idle_seconds: int
    ) -> float:
        """Record GPU seconds for a terminal chunk at most once and return the delta added.

        Avoids 2-3x over-counting across chunks in one batch:
        - skips chunks that never executed (execution_ms == 0, e.g. cancelled in queue);
        - counts delay_ms only on the first chunk that actually executed (cold start);
        - adds idle_seconds once per batch once every chunk in the group is recorded.
        """
        data = self._load()
        group = data.get(run_id)
        if not group:
            return 0.0
        target = next((j for j in group.get("jobs", []) if j.get("id") == job_id), None)
        if target is None or target.get("recorded"):
            return 0.0
        target["recorded"] = True
        secs = 0.0
        if execution_ms > 0:
            secs += execution_ms / 1000.0
            group["any_executed"] = True
            if not group.get("delay_recorded"):
                secs += delay_ms / 1000.0
                group["delay_recorded"] = True
        if (
            group.get("any_executed")
            and not group.get("idle_recorded")
            and all(j.get("recorded") for j in group.get("jobs", []))
        ):
            secs += float(idle_seconds)
            group["idle_recorded"] = True
        self._save(data)
        return secs


# --- broker ----------------------------------------------------------------------


@dataclass
class PendingImage:
    name: str
    mime: str
    data: bytes = field(repr=False)
    delay_before: float = 0.0  # seconds to wait after the previous image is posted


class ImageBroker:
    """Handles one Pi turn's image requests. Not thread-safe; the socket
    server handles one connection at a time."""

    ACTIONS = ("status", "models", "run", "submit", "job_status", "job_cancel", "fetch", "list", "fetch_batch")

    def __init__(self, settings: ImageSettings, endpoint: RunpodEndpoint, ledger: UsageLedger, run_prefix: str):
        self.s = settings
        self.endpoint = endpoint
        self.ledger = ledger
        self.async_jobs = AsyncJobStore(ledger.path.with_name("image_jobs.json"))
        self.run_prefix = run_prefix
        self.calls = 0
        self.status_checks = 0
        self.turn_jobs = 0
        self.submitted_jobs = 0
        self.turn_seconds = 0.0
        self.browse_images = 0
        self.drip_seconds = 0.0
        self.to_post: list[PendingImage] = []
        # Set by ImageSocket when the turn ends: stops any running poll and
        # refuses further requests.
        self.cancel = threading.Event()

    # Every reply is {"ok": true, ...} or {"ok": false, "error": "..."}.
    def handle(self, request: Any) -> dict:
        try:
            if not isinstance(request, dict):
                raise ImageError("request must be a JSON object")
            action = request.get("action")
            if action not in self.ACTIONS:
                raise ImageError(f"unknown action {action!r}; allowed: {', '.join(self.ACTIONS)}")
            return {"ok": True, **getattr(self, f"_{action}")(request)}
        except ImageError as e:
            return {"ok": False, "error": str(e)}

    def _status(self, _req: dict) -> dict:
        today = self.ledger.get()
        return {
            "browse": "local" if self.s.outputs_dir is not None else "gpu",
            "limits": {
                "jobs_per_request": self.s.max_jobs_per_request,
                "jobs_per_turn": self.s.max_jobs_per_turn,
                "jobs_per_day": self.s.max_jobs_per_day,
                "async_jobs_per_request": self.s.max_async_jobs_per_request,
                "async_jobs_per_turn": self.s.max_async_jobs_per_turn,
                "async_chunk_size": self.s.async_chunk_size,
                "gpu_calls_per_turn": self.s.max_calls_per_turn,
                "status_checks_per_turn": self.s.max_status_checks_per_turn,
                "browse_images_per_turn": self.s.max_browse_images_per_turn,
                "fetch_batch_files": MAX_FETCH_BATCH,
                "post_delay_seconds": MAX_POST_DELAY,
                "drip_seconds_per_turn": self.s.max_drip_seconds,
            },
            "today": {"jobs": today["jobs"], "gpu_seconds": today["gpu_seconds"]},
            "turn": {
                "jobs": self.turn_jobs,
                "gpu_calls": self.calls,
                "status_checks": self.status_checks,
                "gpu_seconds": round(self.turn_seconds, 1),
                "browse_images": self.browse_images,
                "drip_seconds": self.drip_seconds,
            },
        }

    def _gpu(self, job_input: dict, jobs: int = 0) -> dict:
        if self.calls >= self.s.max_calls_per_turn:
            raise ImageError(f"this turn already used its {self.s.max_calls_per_turn} image-endpoint calls")
        self.calls += 1
        result = self.endpoint.run(job_input, cancel=self.cancel)
        seconds = (result.execution_ms + result.delay_ms) / 1000 + self.s.idle_seconds
        self.turn_seconds += seconds
        self.turn_jobs += jobs
        self.ledger.add(jobs, seconds)
        out = result.output
        if not isinstance(out, dict):
            raise ImageError("the image worker returned no output")
        if out.get("status") != "ok":
            raise ImageError(f"image worker: {str(out.get('error') or 'unknown error')[:300]}")
        return out

    def _models(self, _req: dict) -> dict:
        out = self._gpu({"action": "list_models"})
        return {"models": out.get("models", {}), "disk": out.get("disk", {})}

    def _validate_run_jobs(self, req: dict, *, async_mode: bool = False) -> list[dict]:
        jobs = req.get("jobs")
        if not isinstance(jobs, list) or not jobs:
            raise ImageError("run needs a non-empty 'jobs' list of {id, workflow}")
        clean = []
        for i, job in enumerate(jobs, 1):
            if not isinstance(job, dict) or not isinstance(job.get("workflow"), dict):
                raise ImageError(f"job {i} must be an object with a 'workflow' object (ComfyUI API format)")
            if len(json.dumps(job["workflow"])) > self.s.max_workflow_bytes:
                raise ImageError(f"job {i}'s workflow is larger than {self.s.max_workflow_bytes // 1024} KiB")
            clean.append({"id": str(job.get("id") or f"job_{i:03d}")[:64], "workflow": job["workflow"]})
        n = len(clean)
        per_req = self.s.max_async_jobs_per_request if async_mode else self.s.max_jobs_per_request
        per_turn = self.s.max_async_jobs_per_turn if async_mode else self.s.max_jobs_per_turn
        if n > per_req:
            raise ImageError(f"at most {per_req} workflows per request (got {n})")
        if self.turn_jobs + n > per_turn:
            raise ImageError(f"this turn has {max(0, per_turn - self.turn_jobs)} workflows left (asked for {n})")
        used = self.ledger.get()["jobs"]
        if used + n > self.s.max_jobs_per_day:
            raise ImageError(f"today's image limit is {self.s.max_jobs_per_day} workflows; {max(0, self.s.max_jobs_per_day - used)} left")
        return clean

    def _run(self, req: dict) -> dict:
        clean = self._validate_run_jobs(req)
        n = len(clean)
        run_id = f"{self.run_prefix}-{self.calls + 1}"
        out = self._gpu(
            {"action": "run_batch", "run_id": run_id, "jobs": clean, "return_previews": True, "contact_sheet": True},
            jobs=n,
        )
        images = [
            PendingImage(f"{p.get('id', 'image')}.jpg", p.get("mime", "image/jpeg"), _b64(p.get("data_b64")))
            for p in out.get("previews") or []
        ]
        if not images and out.get("contact_sheet_b64"):
            images = [PendingImage("contact_sheet.jpg", "image/jpeg", _b64(out["contact_sheet_b64"]))]
        if req.get("post", True):
            self.to_post.extend(images)
        today = self.ledger.get()
        return {
            "run_id": out.get("run_id", run_id),
            "results": out.get("results", []),
            "partial": bool(out.get("partial", False)),
            "errors": out.get("errors", []),
            "skipped": out.get("skipped", []),
            "images": [_wire(i) for i in images],
            "posted": bool(req.get("post", True)) and bool(images),
            "jobs_left_today": max(0, self.s.max_jobs_per_day - today["jobs"]),
        }

    def _submit(self, req: dict) -> dict:
        """Fire-and-forget batch submission: splits large batches into budget-sized
        run_batch chunks on the GPU endpoint (all writing into the same run_id)
        without waiting, so outputs can be browsed as they land."""
        clean = self._validate_run_jobs(req, async_mode=True)
        n = len(clean)
        chunk_sz = max(1, self.s.async_chunk_size)
        chunks = [clean[i : i + chunk_sz] for i in range(0, n, chunk_sz)]
        if self.calls + len(chunks) > self.s.max_calls_per_turn:
            raise ImageError(
                f"submitting {len(chunks)} chunk(s) would exceed this turn's {self.s.max_calls_per_turn} image-endpoint calls"
            )
        run_id = f"{self.run_prefix}-{self.calls + 1}"
        job_ids: list[str] = []
        queued_workflows = 0
        for chunk in chunks:
            self.calls += 1
            try:
                jid = self.endpoint.submit(
                    {"action": "run_batch", "run_id": run_id, "jobs": chunk, "return_previews": False, "contact_sheet": False}
                )
            except ImageError as e:
                if job_ids:
                    raise ImageError(
                        f"queued {len(job_ids)} of {len(chunks)} chunks ({queued_workflows} workflows) as {run_id}; "
                        f"the rest failed: {e}"
                    ) from None
                raise
            # Record and charge each accepted chunk immediately so a later failure never leaves it untracked.
            job_ids.append(jid)
            cn = len(chunk)
            queued_workflows += cn
            self.async_jobs.record_chunk(run_id, jid)
            self.turn_jobs += cn
            self.submitted_jobs += cn
            today = self.ledger.add(cn, 0.0)
        return {
            "job_id": job_ids[0],
            "job_ids": job_ids,
            "run_id": run_id,
            "count": queued_workflows,
            "chunks": len(job_ids),
            "status": "IN_QUEUE",
            "jobs_left_today": max(0, self.s.max_jobs_per_day - today["jobs"]),
        }

    def _lookup_submitted(self, ref: Any, action_name: str) -> tuple[str, dict]:
        if not isinstance(ref, str) or not 1 <= len(ref) <= 128 or not all(c.isalnum() or c in "-_" for c in ref):
            raise ImageError(f"{action_name} needs a valid job_id or run_id (letters, digits, '-', '_')")
        found = self.async_jobs.lookup(ref)
        if found is None:
            raise ImageError(f"unknown job {ref!r}: only jobs submitted through fuchikoma-image can be queried or cancelled")
        return found

    def _job_status(self, req: dict) -> dict:
        if self.status_checks >= self.s.max_status_checks_per_turn:
            raise ImageError(f"this turn already used its {self.s.max_status_checks_per_turn} job-status checks")
        run_id, group = self._lookup_submitted(req.get("job_id"), "job_status")
        self.status_checks += 1
        ref = str(req["job_id"])
        # Query all chunks when passed the run_id, or the specific chunk when passed a job_id.
        targets = group["jobs"] if ref == run_id else [j for j in group["jobs"] if j["id"] == ref]
        chunk_states = []
        total_exec = 0
        total_delay = 0
        total_done = 0
        any_partial = False
        all_errors: list[dict] = []
        all_skipped: list[str] = []
        for entry in targets:
            jid = entry["id"]
            try:
                data = self.endpoint.status(jid)
            except JobNotFound:
                raise ImageError(
                    f"job {jid} not found or expired on Runpod; check its outputs with `fuchikoma-image ls --prefix {run_id}`"
                ) from None
            st = str(data.get("status") or "UNKNOWN")
            ex = int(data.get("executionTime") or 0)
            dl = int(data.get("delayTime") or 0)
            total_exec += ex
            total_delay += dl
            out = data.get("output") if isinstance(data.get("output"), dict) else {}
            if st in TERMINAL:
                secs = self.async_jobs.record_terminal_gpu_seconds(run_id, jid, ex, dl, self.s.idle_seconds)
                if secs > 0:
                    self.turn_seconds += secs
                    self.ledger.add(0, secs)
            if out:
                total_done += int(out.get("count") or 0)
                if out.get("partial"):
                    any_partial = True
                all_errors.extend(out.get("errors") or [])
                all_skipped.extend(out.get("skipped") or [])
            chunk_states.append({"job_id": jid, "status": st})

        chunk_counts: dict[str, int] = {}
        for c in chunk_states:
            chunk_counts[c["status"]] = chunk_counts.get(c["status"], 0) + 1
        statuses = set(chunk_counts)
        if statuses == {"IN_QUEUE"}:
            overall = "IN_QUEUE"
        elif statuses & {"IN_QUEUE", "IN_PROGRESS"}:
            overall = "IN_PROGRESS"
        elif statuses == {"COMPLETED"}:
            overall = "COMPLETED"
        elif statuses == {"CANCELLED"}:
            overall = "CANCELLED"
        elif statuses <= {"FAILED", "TIMED_OUT"}:
            overall = "FAILED"
        else:
            overall = "PARTIAL"

        reply: dict[str, Any] = {
            "job_id": ref,
            "run_id": run_id,
            "status": overall,
            "chunk_counts": dict(sorted(chunk_counts.items())),
            "chunks": chunk_states,
            "execution_ms": total_exec,
            "delay_ms": total_delay,
            "count": total_done,
            "partial": any_partial or overall == "PARTIAL",
            "errors": all_errors,
            "skipped": all_skipped,
        }
        return reply

    def _job_cancel(self, req: dict) -> dict:
        run_id, group = self._lookup_submitted(req.get("job_id"), "job_cancel")
        ref = str(req["job_id"])
        targets = group["jobs"] if ref == run_id else [j for j in group["jobs"] if j["id"] == ref]
        cancelled: list[str] = []
        errors: list[dict[str, str]] = []
        for entry in targets:
            jid = entry["id"]
            try:
                self.endpoint.cancel(jid)
                cancelled.append(jid)
            except ImageError as e:
                errors.append({"job_id": jid, "error": str(e)})
        return {"run_id": run_id, "cancelled": cancelled, "errors": errors}

    def _browse_room(self, n: int) -> None:
        left = self.s.max_browse_images_per_turn - self.browse_images
        if n > left:
            raise ImageError(f"this turn can fetch {left} more image{'s' if left != 1 else ''} (asked for {n})")

    def _fetch(self, req: dict) -> dict:
        file = req.get("file")
        if not _valid_rel(file):
            raise ImageError("fetch needs 'file': a path like <run_id>/<name>.png from a run's results")
        max_side = req.get("max_side", 1600)
        if not isinstance(max_side, int) or isinstance(max_side, bool) or not 64 <= max_side <= MAX_FETCH_SIDE:
            raise ImageError(f"max_side must be an integer from 64 to {MAX_FETCH_SIDE}")
        self._browse_room(1)
        # Always a JPEG preview: full-size PNGs stay on the image volume.
        if self.s.outputs_dir is not None:
            data = _local_encode_jpeg(self.s.outputs_dir, file, max_side, run_as=self.s.decode_as)
            image = PendingImage(Path(file).stem + ".jpg", "image/jpeg", data)
        else:
            out = self._gpu({"action": "fetch_image", "file": file, "max_side": max_side})
            image = PendingImage(Path(file).stem + ".jpg", out.get("mime", "image/jpeg"), _b64(out.get("data_b64")))
        self.browse_images += 1
        if req.get("post", True):
            self.to_post.append(image)
        return {"file": file, "images": [_wire(image)], "posted": bool(req.get("post", True))}

    def _list(self, req: dict) -> dict:
        prefix = req.get("prefix", "") or ""
        glob = req.get("glob", "") or ""
        if not isinstance(prefix, str) or (prefix and not _valid_rel(prefix)):
            raise ImageError("prefix must be a relative path under the outputs, like run-a or run-a/img_")
        if not isinstance(glob, str) or "/" in glob:
            raise ImageError("glob matches file names only, like *_v2.png (put directories in prefix)")
        offset = req.get("offset", 0)
        limit = req.get("limit", 50)
        if not _plain_int(offset) or offset < 0:
            raise ImageError("offset must be an integer >= 0")
        if not _plain_int(limit) or not 1 <= limit <= MAX_LIST_LIMIT:
            raise ImageError(f"limit must be an integer from 1 to {MAX_LIST_LIMIT}")
        if self.s.outputs_dir is not None:
            return _local_list_outputs(self.s.outputs_dir, prefix, glob, offset, limit)
        out = self._gpu({"action": "list_outputs", "prefix": prefix, "glob": glob, "offset": offset, "limit": limit})
        reply = {k: out.get(k) for k in ("mode", "total", "offset", "limit")}
        reply["runs" if out.get("mode") == "runs" else "files"] = out.get("runs" if out.get("mode") == "runs" else "files", [])
        return reply

    def _fetch_batch(self, req: dict) -> dict:
        files = req.get("files")
        if not isinstance(files, list) or not files or not all(_valid_rel(f) for f in files):
            raise ImageError("fetch_batch needs 'files': a list of paths like <run_id>/<name>.png, as `list` shows them")
        if len(files) > MAX_FETCH_BATCH:
            raise ImageError(f"fetch_batch takes at most {MAX_FETCH_BATCH} files (got {len(files)})")
        max_side = req.get("max_side", 1280)
        if not _plain_int(max_side) or not 256 <= max_side <= MAX_FETCH_SIDE:
            raise ImageError(f"max_side must be an integer from 256 to {MAX_FETCH_SIDE}")
        delay = req.get("delay", 0)
        if isinstance(delay, bool) or not isinstance(delay, (int, float)) or not 0 <= delay <= MAX_POST_DELAY:
            raise ImageError(f"delay must be from 0 to {MAX_POST_DELAY:.0f} seconds")
        post = bool(req.get("post", True))
        self._browse_room(len(files))
        # The worst case: every file comes back and each waits `delay`.
        gaps = len(files) if self.to_post else len(files) - 1
        if post and self.drip_seconds + delay * gaps > self.s.max_drip_seconds:
            raise ImageError(
                f"posting {len(files)} images {delay:g} s apart would pass this turn's "
                f"{self.s.max_drip_seconds} s posting budget ({self.drip_seconds:g} s used); use fewer images or a shorter delay"
            )

        if self.s.outputs_dir is not None:
            images, sources, errors = _local_fetch_batch(self.s.outputs_dir, files, max_side, run_as=self.s.decode_as)
            partial = bool(errors)
            skipped: list[str] = []
        else:
            out = self._gpu({"action": "fetch_batch", "files": files, "max_side": max_side})
            sources = [str(i.get("file", "image")) for i in out.get("images") or []]
            images = [
                PendingImage(Path(src).stem + ".jpg", i.get("mime", "image/jpeg"), _b64(i.get("data_b64")))
                for src, i in zip(sources, out.get("images") or [])
            ]
            partial = bool(out.get("partial", False))
            errors = out.get("errors", [])
            skipped = out.get("skipped", [])
        self.browse_images += len(images)
        if post:
            for image in images:
                image.delay_before = float(delay) if self.to_post else 0.0
                self.drip_seconds += image.delay_before
                self.to_post.append(image)
        return {
            "count": len(images),
            "partial": partial,
            "errors": errors,
            "skipped": skipped,
            "images": [{**_wire(i), "file": src} for i, src in zip(images, sources)],
            "posted": post and bool(images),
            "delay": delay if post else 0,
        }

    def summary(self) -> str:
        """One line for the reply, or "" if no image action was taken this turn."""
        if not self.calls and not self.browse_images and self.turn_seconds <= 0:
            return ""
        bits = []
        sync_jobs = self.turn_jobs - self.submitted_jobs
        if sync_jobs:
            bits.append(f"{sync_jobs} workflow{'s' if sync_jobs != 1 else ''}")
        if self.submitted_jobs:
            bits.append(f"{self.submitted_jobs} queued async")
        if self.browse_images:
            bits.append(f"{self.browse_images} saved image{'s' if self.browse_images != 1 else ''}")
        if self.turn_seconds > 0:
            bits.append(f"image GPU ≈{self.turn_seconds:.0f} s{self.s.cost(self.turn_seconds)}")
        elif not self.calls:
            bits.append("local disk")
        return "🖼 " + ", ".join(bits)


def _is_output_image(p: Path) -> bool:
    return (
        not p.is_symlink()
        and p.is_file()
        and p.suffix.lower() in IMAGE_EXTENSIONS
        and not p.name.startswith(".")
        and p.name not in SKIP_NAMES
    )


def _safe_local_path(outputs_dir: Path, rel: str) -> Path:
    root = outputs_dir.resolve()
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise ImageError(f"path escapes outputs directory: {rel!r}") from None
    return target


def _local_list_outputs(outputs_dir: Path, prefix: str, pattern: str, offset: int, limit: int) -> dict:
    root = outputs_dir.resolve()
    run_dirs = (
        sorted(d for d in root.iterdir() if not d.is_symlink() and d.is_dir() and not d.name.startswith("."))
        if root.is_dir()
        else []
    )
    if not prefix and not pattern:
        runs = [
            {
                "name": d.name,
                "count": sum(1 for p in d.iterdir() if _is_output_image(p)),
                "mtime": int(d.stat().st_mtime),
            }
            for d in run_dirs
        ]
        runs.sort(key=lambda r: (-r["mtime"], r["name"]))
        return {"mode": "runs", "total": len(runs), "offset": offset, "limit": limit, "runs": runs[offset : offset + limit]}

    run_part = prefix.split("/", 1)[0]
    if "/" in prefix:
        run_dirs = [d for d in run_dirs if d.name == run_part]
    else:
        run_dirs = [d for d in run_dirs if d.name.startswith(run_part)]
    files = []
    for d in run_dirs:
        for p in d.iterdir():
            rel = f"{d.name}/{p.name}"
            if not _is_output_image(p) or not rel.startswith(prefix):
                continue
            if pattern and not fnmatch.fnmatchcase(p.name, pattern):
                continue
            st = p.stat()
            files.append({"path": rel, "bytes": st.st_size, "mtime": int(st.st_mtime)})
    files.sort(key=lambda f: f["path"])
    return {"mode": "files", "total": len(files), "offset": offset, "limit": limit, "files": files[offset : offset + limit]}


def _local_encode_jpeg(outputs_dir: Path, rel: str, max_side: int, *, run_as: str | None = "pi") -> bytes:
    """Decode and JPEG-encode an image in a short-lived unprivileged subprocess
    with a clean environment, rlimits, and a timeout so untrusted image bytes
    are never parsed inside the root handler process."""
    path = _safe_local_path(outputs_dir, rel)
    if not path.is_file() or path.suffix.lower() not in IMAGE_EXTENSIONS:
        raise ImageError(f"image not found: {rel}")
    cmd = [sys.executable, str(ENCODE_HELPER), str(path), str(max_side)]
    if os.geteuid() == 0:
        if not run_as:
            # PI_RUN_AS is empty (local dev): there is no unprivileged user to
            # drop to, and decoding untrusted images as root is what the
            # subprocess exists to avoid.
            raise ImageError("refusing to decode images as root; set PI_RUN_AS to an unprivileged user")
        cmd = ["/usr/sbin/runuser", "-u", run_as, "--", *cmd]
    # Strict allow-list environment: no handler secrets reach the decoder.
    clean_env = {"PATH": "/usr/bin:/bin"}
    try:
        proc = subprocess.run(
            cmd,
            env=clean_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=DECODE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ImageError(f"timed out decoding image {rel}") from None
    except OSError as e:
        raise ImageError(f"could not start image decoder for {rel}: {type(e).__name__}") from None
    if proc.returncode != 0 or not proc.stdout:
        detail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        reason = detail[-1][:160] if detail else f"exit {proc.returncode}"
        raise ImageError(f"could not read image {rel}: {reason}")
    return proc.stdout


def _local_fetch_batch(
    outputs_dir: Path, files: list[str], max_side: int, *, run_as: str | None = "pi"
) -> tuple[list[PendingImage], list[str], list[dict[str, str]]]:
    images: list[PendingImage] = []
    sources: list[str] = []
    errors: list[dict[str, str]] = []
    for rel in files:
        try:
            data = _local_encode_jpeg(outputs_dir, rel, max_side, run_as=run_as)
        except ImageError as e:
            errors.append({"file": rel, "error": str(e)})
            continue
        images.append(PendingImage(Path(rel).stem + ".jpg", "image/jpeg", data))
        sources.append(rel)
    return images, sources, errors


def _plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_rel(value: Any) -> bool:
    """A relative path under the image worker's outputs: no '..', no absolute path."""
    return (
        isinstance(value, str)
        and bool(value)
        and not value.startswith("/")
        and "\\" not in value
        and ".." not in value.split("/")
    )


def _b64(value: Any) -> bytes:
    if not isinstance(value, str):
        raise ImageError("the image worker returned an image without data")
    try:
        return base64.b64decode(value, validate=True)
    except ValueError:
        raise ImageError("the image worker returned an image that isn't valid base64") from None


def _wire(image: PendingImage) -> dict:
    return {"name": image.name, "mime": image.mime, "data_b64": base64.b64encode(image.data).decode("ascii")}


def status_line(settings: ImageSettings | None, ledger: UsageLedger) -> str:
    if settings is None:
        return "• images: off (IMAGE_ENDPOINT_ID / IMAGE_RUNPOD_KEY not set)"
    today = ledger.get()
    mode = "shared volume" if settings.outputs_dir is not None else "via GPU worker"
    return (
        f"• images: on ({mode}), today {today['jobs']}/{settings.max_jobs_per_day} workflows, "
        f"GPU ≈{today['gpu_seconds']:.0f} s{settings.cost(today['gpu_seconds'])}"
    )


# --- the socket Pi talks to ---------------------------------------------------------


class _Server(socketserver.UnixStreamServer):
    allow_reuse_address = False

    def __init__(self, path: str, broker: ImageBroker, allowed_uids: set[int]):
        self.broker = broker
        self.allowed_uids = allowed_uids
        super().__init__(path, _Handler)


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        server: _Server = self.server  # type: ignore[assignment]
        uid = peer_uid(self.connection)
        if uid not in server.allowed_uids:
            self._reply({"ok": False, "error": "not allowed"})
            return
        line = self.rfile.readline(MAX_REQUEST_BYTES + 1)
        if len(line) > MAX_REQUEST_BYTES:
            self._reply({"ok": False, "error": f"request larger than {MAX_REQUEST_BYTES // (1024 * 1024)} MiB"})
            return
        try:
            request = json.loads(line)
        except ValueError:
            self._reply({"ok": False, "error": "request must be one line of JSON"})
            return
        self._reply(server.broker.handle(request))

    def _reply(self, obj: dict) -> None:
        try:
            self.wfile.write(json.dumps(obj).encode("utf-8") + b"\n")
        except OSError:
            pass  # the CLI went away


def peer_uid(conn: socket.socket) -> int | None:
    try:
        creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    except (OSError, AttributeError):
        return None
    _pid, uid, _gid = struct.unpack("3i", creds)
    return uid


class ImageSocket:
    """Serve one broker on a Unix socket for the length of a Pi turn.

    The socket lives in a fresh temp dir owned by root and the pi group
    (0750, socket 0660), so only root and `pi` can reach it, and the server
    additionally checks the connecting process's uid.
    """

    def __init__(self, broker: ImageBroker, pi_ids: tuple[int, int] | None, tmp_root: str | None = None):
        self.broker = broker
        self.pi_ids = pi_ids
        self.tmp_root = tmp_root
        self.dir: str | None = None
        self.path: str | None = None
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    @property
    def env(self) -> dict[str, str]:
        return {SOCKET_ENV: self.path} if self.path else {}

    def __enter__(self) -> "ImageSocket":
        self.dir = tempfile.mkdtemp(prefix="fuchikoma-img-", dir=self.tmp_root)
        self.path = os.path.join(self.dir, "image.sock")
        allowed = {self.pi_ids[0]} if self.pi_ids else {os.getuid()}
        self._server = _Server(self.path, self.broker, allowed)
        if self.pi_ids:
            os.chown(self.dir, -1, self.pi_ids[1])
            os.chown(self.path, -1, self.pi_ids[1])
            os.chmod(self.dir, 0o750)
            os.chmod(self.path, 0o660)
        else:
            os.chmod(self.dir, 0o700)
            os.chmod(self.path, 0o600)
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        # First stop any request still polling Runpod (Pi may have been killed
        # mid-request): shutdown() waits for the request in progress, and an
        # image job can otherwise run for IMAGE_JOB_TIMEOUT_SECONDS.
        self.broker.cancel.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
        if self.dir:
            shutil.rmtree(self.dir, ignore_errors=True)
        self.path = None
