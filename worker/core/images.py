"""Images for Pi without giving Pi a key: the root-side go-between.

    Pi ──fuchikoma-image (CLI, runs as `pi`)──▶ Unix socket ──▶ ImageBroker (root)
        ──IMAGE_RUNPOD_KEY──▶ image endpoint (image-worker/) ──▶ JPEG previews
        ──▶ the CLI saves them in Pi's work dir; the Bot posts them after the reply

The socket only exists while a Pi turn runs, and only the `pi` user can
connect to it (checked with SO_PEERCRED). The broker decides what Pi may do:

  * actions: status, models (list_models), run (run_batch), fetch (fetch_image).
    Never download_model, raw full-size images, or anything else.
  * caps (endpoint env): workflows per request, per turn and per day, and GPU
    calls per turn. The per-day count lives in matrix/image_usage.json.
  * a GPU-time estimate per turn, posted with the reply and shown in !status.

The request/response format on both sides is in docs/image-api.md, with
example payloads in contracts/image-worker/.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import socketserver
import struct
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


class ImageError(Exception):
    """A refusal or failure that is reported to Pi (never contains secrets)."""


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
    max_calls_per_turn: int = 6
    gpu_price_per_hour: float | None = None
    idle_seconds: int = 30
    job_timeout: float = 900.0
    poll_interval: float = 3.0
    max_workflow_bytes: int = 512 * 1024

    @classmethod
    def from_env(cls, env: dict[str, str]) -> "ImageSettings | None":
        """None (images off) unless both IMAGE_ENDPOINT_ID and IMAGE_RUNPOD_KEY are set."""
        endpoint = env.get("IMAGE_ENDPOINT_ID", "").strip()
        key = env.get("IMAGE_RUNPOD_KEY", "").strip()
        if not endpoint or not key:
            return None
        price = env.get("IMAGE_GPU_PRICE_PER_HOUR", "").strip()
        return cls(
            endpoint_id=endpoint,
            api_key=key,
            max_jobs_per_request=_int(env, "IMAGE_MAX_JOBS_PER_REQUEST", 4),
            max_jobs_per_turn=_int(env, "IMAGE_MAX_JOBS_PER_TURN", 8),
            max_jobs_per_day=_int(env, "IMAGE_MAX_JOBS_PER_DAY", 40),
            max_calls_per_turn=_int(env, "IMAGE_MAX_CALLS_PER_TURN", 6),
            gpu_price_per_hour=float(price) if price else None,
            idle_seconds=_int(env, "IMAGE_IDLE_SECONDS", 30),
            job_timeout=float(_int(env, "IMAGE_JOB_TIMEOUT_SECONDS", 900)),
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


# --- broker ----------------------------------------------------------------------


@dataclass
class PendingImage:
    name: str
    mime: str
    data: bytes = field(repr=False)


class ImageBroker:
    """Handles one Pi turn's image requests. Not thread-safe; the socket
    server handles one connection at a time."""

    ACTIONS = ("status", "models", "run", "fetch")

    def __init__(self, settings: ImageSettings, endpoint: RunpodEndpoint, ledger: UsageLedger, run_prefix: str):
        self.s = settings
        self.endpoint = endpoint
        self.ledger = ledger
        self.run_prefix = run_prefix
        self.calls = 0
        self.turn_jobs = 0
        self.turn_seconds = 0.0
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
            "limits": {
                "jobs_per_request": self.s.max_jobs_per_request,
                "jobs_per_turn": self.s.max_jobs_per_turn,
                "jobs_per_day": self.s.max_jobs_per_day,
                "gpu_calls_per_turn": self.s.max_calls_per_turn,
            },
            "today": {"jobs": today["jobs"], "gpu_seconds": today["gpu_seconds"]},
            "turn": {"jobs": self.turn_jobs, "gpu_calls": self.calls, "gpu_seconds": round(self.turn_seconds, 1)},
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

    def _run(self, req: dict) -> dict:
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
        if n > self.s.max_jobs_per_request:
            raise ImageError(f"at most {self.s.max_jobs_per_request} workflows per request (got {n})")
        if self.turn_jobs + n > self.s.max_jobs_per_turn:
            raise ImageError(f"this turn has {self.s.max_jobs_per_turn - self.turn_jobs} workflows left (asked for {n})")
        used = self.ledger.get()["jobs"]
        if used + n > self.s.max_jobs_per_day:
            raise ImageError(f"today's image limit is {self.s.max_jobs_per_day} workflows; {max(0, self.s.max_jobs_per_day - used)} left")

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

    def _fetch(self, req: dict) -> dict:
        file = req.get("file")
        if not isinstance(file, str) or not file or file.startswith("/") or ".." in file.split("/"):
            raise ImageError("fetch needs 'file': a path like <run_id>/<name>.png from a run's results")
        max_side = req.get("max_side", 1600)
        if not isinstance(max_side, int) or not 64 <= max_side <= MAX_FETCH_SIDE:
            raise ImageError(f"max_side must be an integer from 64 to {MAX_FETCH_SIDE}")
        # Always a JPEG preview: full-size PNGs stay on the image volume.
        out = self._gpu({"action": "fetch_image", "file": file, "max_side": max_side})
        image = PendingImage(Path(file).stem + ".jpg", out.get("mime", "image/jpeg"), _b64(out.get("data_b64")))
        if req.get("post", True):
            self.to_post.append(image)
        return {"file": file, "images": [_wire(image)], "posted": bool(req.get("post", True))}

    def summary(self) -> str:
        """One line for the reply, or "" if no GPU call was made this turn."""
        if not self.calls:
            return ""
        jobs = f"{self.turn_jobs} workflow{'s' if self.turn_jobs != 1 else ''}"
        return f"🖼 {jobs}, image GPU ≈{self.turn_seconds:.0f} s{self.s.cost(self.turn_seconds)}"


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
    return (
        f"• images: on, today {today['jobs']}/{settings.max_jobs_per_day} workflows, "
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
