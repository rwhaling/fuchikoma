"""Runpod Serverless GPU handler for headless ComfyUI batch execution.

Reads models from <VOLUME_ROOT>/models/ and writes full-resolution outputs to
<VOLUME_ROOT>/outputs/<run_id>/. Returns compact JPEG contact sheets or previews
in the job response so a calling agent (e.g. fuchikoma) can forward them without
mounting this volume.

Supported actions (input["action"], default "run_batch"):
  - "list_models": list files in <VOLUME_ROOT>/models/* + disk usage
  - "inspect":     list_models + ComfyUI system_stats + installed node class names
  - "run_batch":   run a list of ComfyUI API workflows, save PNGs, return contact sheet / previews
  - "fetch_image": return one saved image from <VOLUME_ROOT>/outputs/<path> (as JPEG preview or PNG)
  - "download_model": download a model/LoRA URL into <VOLUME_ROOT>/models/<folder>/<filename>
  - "list_outputs":  list saved runs, or saved images filtered by prefix/glob, a page at a time
  - "fetch_batch":   JPEG previews of up to MAX_FETCH_BATCH saved images in one call

list_outputs, fetch_image and fetch_batch only read the volume: they never
start ComfyUI, so a warm or cold worker answers them in seconds.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from comfy_client import (  # noqa: E402
    MODEL_FOLDERS,
    ComfyClient,
    ComfyError,
    ComfyTimeout,
    atomic_write_bytes,
    b64_bytes,
    build_contact_sheet,
    disk_summary,
    encode_preview_jpeg,
    list_models_on_disk,
    safe_subpath,
)

VOLUME_ROOT = Path(os.environ.get("VOLUME_ROOT", "/runpod-volume"))
MODELS_ROOT = VOLUME_ROOT / "models"
OUTPUTS_ROOT = VOLUME_ROOT / "outputs"
COMFY_URL = os.environ.get("COMFY_URL", "http://127.0.0.1:8188")
EXTRA_PATHS_CFG = Path(os.environ.get("EXTRA_MODEL_PATHS_CONFIG", "/app/extra_model_paths.yaml"))
MIN_FREE_GB = float(os.environ.get("MIN_FREE_GB", "2.0"))
MAX_PREVIEW_IMAGES = 4
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp")
SKIP_NAMES = ("contact_sheet.jpg",)  # grids of other images, not outputs to browse
MAX_LIST_LIMIT = 200
MAX_FETCH_BATCH = int(os.environ.get("MAX_FETCH_BATCH", "10"))
# Stop adding images once the base64 in the response would pass this: Runpod
# limits the size of a job's result.
MAX_BATCH_PAYLOAD = int(os.environ.get("MAX_BATCH_PAYLOAD_BYTES", str(7 * 1024 * 1024)))
# Wall-clock budget for one job, counted from when the job starts (so ComfyUI's
# startup counts). Keep it under the endpoint's execution timeout (600 s
# recommended) with room to save and return results.
JOB_BUDGET_SECONDS = float(os.environ.get("JOB_BUDGET_SECONDS", "540"))
MIN_SECONDS_PER_JOB = 30.0

# Download tokens a caller may ask for, by environment variable name, and the
# only hosts (or their subdomains) each one is ever sent to. A caller can't
# name any other variable: this worker's environment may hold other secrets.
# To add a source, add it here, not in the job input.
TOKEN_HOSTS: dict[str, tuple[str, ...]] = {
    "HF_TOKEN": ("huggingface.co", "hf.co"),
    "CIVITAI_TOKEN": ("civitai.com",),
}

_comfy_proc: subprocess.Popen | None = None


def log(msg: str) -> None:
    print(f"[fuchikoma-image] {msg}", flush=True)


def _find_comfy_paths() -> tuple[Path, str]:
    """Locate ComfyUI directory and its Python interpreter."""
    cfg = Path("/app/comfy_paths.json")
    if cfg.exists():
        data = json.loads(cfg.read_text(encoding="utf-8"))
        return Path(data["comfy_dir"]), data["python_bin"]
    env_dir = os.environ.get("COMFYUI_DIR")
    if env_dir:
        return Path(env_dir), os.environ.get("COMFYUI_PYTHON", "python3")
    for candidate in (
        Path("/runpod-slim/ComfyUI"),
        Path("/comfyui"),
        Path("/workspace/runpod-slim/ComfyUI"),
        Path("/opt/ComfyUI"),
    ):
        if (candidate / "main.py").exists():
            return candidate, os.environ.get("COMFYUI_PYTHON", "python3")
    raise ComfyError("Could not locate ComfyUI main.py; set COMFYUI_DIR")


def ensure_comfy_started(client: ComfyClient) -> None:
    """Boot headless ComfyUI once per container lifecycle."""
    global _comfy_proc
    if client.ready():
        return
    if os.environ.get("COMFY_EXTERNAL") == "1":
        client.wait_ready(timeout=60.0)
        return
    if _comfy_proc is None or _comfy_proc.poll() is not None:
        comfy_dir, py_bin = _find_comfy_paths()
        cmd = [
            py_bin,
            "-u",
            str(comfy_dir / "main.py"),
            "--listen",
            "127.0.0.1",
            "--port",
            "8188",
            "--disable-auto-launch",
        ]
        if EXTRA_PATHS_CFG.exists():
            cmd += ["--extra-model-paths-config", str(EXTRA_PATHS_CFG)]
        log(f"starting ComfyUI: {' '.join(cmd)}")
        _comfy_proc = subprocess.Popen(cmd, cwd=str(comfy_dir))
    client.wait_ready(timeout=180.0)
    log("ComfyUI is ready")


def _clean_id(val: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", val.strip())
    if not cleaned or cleaned in (".", ".."):
        raise ValueError(f"invalid identifier: {val!r}")
    return cleaned[:96]


def handle_list_models(models_root: Path, volume_root: Path) -> dict[str, Any]:
    return {
        "status": "ok",
        "models": list_models_on_disk(models_root),
        "disk": disk_summary(volume_root),
    }


def handle_inspect(client: ComfyClient, models_root: Path, volume_root: Path) -> dict[str, Any]:
    ensure_comfy_started(client)
    return {
        "status": "ok",
        "models": list_models_on_disk(models_root),
        "disk": disk_summary(volume_root),
        "system_stats": client.system_stats(),
        "node_count": len(nodes := client.object_info_summary()),
        "nodes": nodes,
    }


def handle_run_batch(
    inp: dict[str, Any],
    client: ComfyClient,
    outputs_root: Path,
    volume_root: Path,
    deadline: float | None = None,
    clock=time.monotonic,
) -> dict[str, Any]:
    """Run the batch in order within the job's time budget.

    Each workflow gets min(job_timeout_seconds, time left). A workflow that
    fails or times out is recorded in `errors` (a timed-out one is interrupted
    in ComfyUI) and the batch carries on; once less than MIN_SECONDS_PER_JOB is
    left, the remaining ids are listed in `skipped`. Either sets `partial`.
    """
    if deadline is None:
        deadline = clock() + JOB_BUDGET_SECONDS
    jobs = inp.get("jobs")
    if not isinstance(jobs, list) or not jobs:
        raise ValueError("run_batch requires a non-empty 'jobs' list")

    du = disk_summary(volume_root)
    if du["free_gb"] < MIN_FREE_GB:
        raise ComfyError(f"insufficient free space on volume: {du['free_gb']} GB < {MIN_FREE_GB} GB")

    run_id = _clean_id(str(inp.get("run_id") or time.strftime("run-%Y%m%dT%H%M%SZ", time.gmtime())))
    run_dir = safe_subpath(outputs_root, run_id)
    run_dir.mkdir(parents=True, exist_ok=True)

    ensure_comfy_started(client)

    per_job_timeout = float(inp.get("job_timeout_seconds", 600))
    want_contact_sheet = bool(inp.get("contact_sheet", True))
    want_previews = bool(inp.get("return_previews", len(jobs) <= MAX_PREVIEW_IMAGES))
    tile_width = int(inp.get("tile_width", 384))

    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    skipped: list[str] = []
    sheet_items: list[tuple[str, Path]] = []
    previews: list[dict[str, Any]] = []
    manifest_path = run_dir / "manifest.jsonl"

    for idx, item in enumerate(jobs, 1):
        if not isinstance(item, dict) or not isinstance(item.get("workflow"), dict):
            raise ValueError(f"job {idx} must be a dict containing 'workflow'")
    ids = [_clean_id(str(item.get("id") or f"job_{idx:03d}")) for idx, item in enumerate(jobs, 1)]

    for idx, (item, jid) in enumerate(zip(jobs, ids), 1):
        remaining = deadline - clock()
        if remaining < MIN_SECONDS_PER_JOB:
            skipped = ids[idx - 1 :]
            log(f"time budget used up; skipping {len(skipped)} job(s)")
            break
        t0 = clock()
        try:
            imgs = client.run_workflow(item["workflow"], timeout=min(per_job_timeout, remaining))
        except ComfyError as e:
            if isinstance(e, ComfyTimeout):
                try:
                    client.interrupt()
                except ComfyError:
                    pass
            errors.append({"id": jid, "error": str(e)[:500], "timed_out": isinstance(e, ComfyTimeout)})
            log(f"[{idx}/{len(jobs)}] {jid} failed: {e}")
            continue
        elapsed = round(clock() - t0, 1)
        saved_rel: list[str] = []
        for k, (orig_name, raw_bytes) in enumerate(imgs):
            ext = Path(orig_name).suffix.lower() or ".png"
            fname = f"{jid}{ext}" if len(imgs) == 1 else f"{jid}_{k}{ext}"
            dest = safe_subpath(run_dir, fname)
            atomic_write_bytes(dest, raw_bytes)
            rel = str(dest.relative_to(outputs_root))
            saved_rel.append(rel)
            label = jid if len(imgs) == 1 else f"{jid}_{k}"
            sheet_items.append((label, dest))
            if want_previews and len(previews) < MAX_PREVIEW_IMAGES:
                previews.append(
                    {
                        "id": label,
                        "file": rel,
                        "mime": "image/jpeg",
                        "data_b64": b64_bytes(encode_preview_jpeg(dest)),
                    }
                )
        rec = {"id": jid, "files": saved_rel, "seconds": elapsed}
        results.append(rec)
        with manifest_path.open("a", encoding="utf-8") as mf:
            mf.write(json.dumps(rec) + "\n")
        log(f"[{idx}/{len(jobs)}] {jid} -> {saved_rel} ({elapsed}s)")

    out: dict[str, Any] = {
        "status": "ok",
        "run_id": run_id,
        "output_dir": str(run_dir),
        "count": len(sheet_items),
        "results": results,
        "disk": disk_summary(volume_root),
    }
    if errors or skipped:
        out["partial"] = True
        out["errors"] = errors
        out["skipped"] = skipped
    if want_contact_sheet and sheet_items:
        sheet_bytes = build_contact_sheet(sheet_items, tile_width=tile_width)
        sheet_path = run_dir / "contact_sheet.jpg"
        atomic_write_bytes(sheet_path, sheet_bytes)
        out["contact_sheet_file"] = str(sheet_path.relative_to(outputs_root))
        out["contact_sheet_b64"] = b64_bytes(sheet_bytes)
    if previews:
        out["previews"] = previews
    return out


def handle_fetch_image(inp: dict[str, Any], outputs_root: Path) -> dict[str, Any]:
    rel = str(inp.get("file") or "")
    path = safe_subpath(outputs_root, rel)
    if not path.is_file():
        raise FileNotFoundError(f"image not found: {rel}")
    raw = bool(inp.get("raw", False))
    if raw:
        data = path.read_bytes()
        mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    else:
        data = encode_preview_jpeg(path, max_side=int(inp.get("max_side", 1600)))
        mime = "image/jpeg"
    return {
        "status": "ok",
        "file": rel,
        "mime": mime,
        "bytes": len(data),
        "data_b64": b64_bytes(data),
    }


def _int_in(inp: dict[str, Any], key: str, default: int, lo: int, hi: int) -> int:
    value = inp.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{key} must be an integer")
    return max(lo, min(hi, value))


def _check_rel(value: str, what: str) -> str:
    """A relative path or prefix under outputs/: no '..', no absolute path."""
    if value.startswith("/") or "\\" in value or ".." in value.split("/"):
        raise ValueError(f"invalid {what}: {value!r}")
    return value


def _is_output_image(p: Path) -> bool:
    return p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS and not p.name.startswith(".") and p.name not in SKIP_NAMES


def handle_list_outputs(inp: dict[str, Any], outputs_root: Path) -> dict[str, Any]:
    """Runs (newest first) when neither prefix nor glob is given; otherwise the
    matching image files, sorted by path so offset/limit pages are stable."""
    prefix = _check_rel(str(inp.get("prefix") or ""), "prefix")
    pattern = str(inp.get("glob") or "")
    if "/" in pattern:
        raise ValueError("glob matches file names only; put directories in prefix")
    offset = _int_in(inp, "offset", 0, 0, 10**9)
    limit = _int_in(inp, "limit", 50, 1, MAX_LIST_LIMIT)
    run_dirs = sorted(d for d in outputs_root.iterdir() if d.is_dir() and not d.name.startswith(".")) if outputs_root.is_dir() else []

    if not prefix and not pattern:
        runs = []
        for d in run_dirs:
            runs.append({
                "name": d.name,
                "count": sum(1 for p in d.iterdir() if _is_output_image(p)),
                "mtime": int(d.stat().st_mtime),
            })
        runs.sort(key=lambda r: (-r["mtime"], r["name"]))
        return {"status": "ok", "mode": "runs", "total": len(runs), "offset": offset, "limit": limit,
                "runs": runs[offset : offset + limit]}

    # A prefix like "run-a/img_" names one run; "run-" can match several.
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
    return {"status": "ok", "mode": "files", "total": len(files), "offset": offset, "limit": limit,
            "files": files[offset : offset + limit]}


def handle_fetch_batch(inp: dict[str, Any], outputs_root: Path) -> dict[str, Any]:
    """JPEG previews of several saved images in one call. A missing file goes
    into `errors`; once the response would pass MAX_BATCH_PAYLOAD, the rest
    go into `skipped`. Either sets `partial`."""
    files = inp.get("files")
    if not isinstance(files, list) or not files or not all(isinstance(f, str) and f for f in files):
        raise ValueError("fetch_batch needs a non-empty 'files' list of paths")
    if len(files) > MAX_FETCH_BATCH:
        raise ValueError(f"fetch_batch takes at most {MAX_FETCH_BATCH} files")
    max_side = _int_in(inp, "max_side", 1280, 256, 2048)
    paths = [safe_subpath(outputs_root, _check_rel(f, "file")) for f in files]

    images: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    skipped: list[str] = []
    payload = 0
    for i, (rel, path) in enumerate(zip(files, paths)):
        if not path.is_file() or path.suffix.lower() not in IMAGE_EXTENSIONS:
            errors.append({"file": rel, "error": "not found"})
            continue
        try:
            data = b64_bytes(encode_preview_jpeg(path, max_side=max_side, jpeg_quality=85))
        except Exception as e:  # an unreadable image shouldn't sink the page
            errors.append({"file": rel, "error": f"{type(e).__name__}: {e}"[:200]})
            continue
        if images and payload + len(data) > MAX_BATCH_PAYLOAD:
            skipped = files[i:]
            break
        payload += len(data)
        images.append({"file": rel, "mime": "image/jpeg", "data_b64": data})
    return {
        "status": "ok",
        "count": len(images),
        "partial": bool(errors or skipped),
        "images": images,
        "errors": errors,
        "skipped": skipped,
    }


def handle_download_model(inp: dict[str, Any], models_root: Path, volume_root: Path) -> dict[str, Any]:
    folder = str(inp.get("folder") or "")
    if folder not in MODEL_FOLDERS:
        raise ValueError(f"folder must be one of {MODEL_FOLDERS}")
    filename = _clean_id(str(inp.get("filename") or ""))
    url = str(inp.get("url") or "")
    if not url.startswith("https://"):
        raise ValueError("url must start with https://")

    # Check the token rules before touching the disk or the network.
    token = _download_token(inp.get("bearer_token_env"), url)
    token_hosts = TOKEN_HOSTS[str(inp["bearer_token_env"])] if token else ()
    dest = safe_subpath(models_root / folder, filename)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and not inp.get("overwrite"):
        return {
            "status": "ok",
            "skipped": True,
            "path": f"{folder}/{filename}",
            "size_mb": round(dest.stat().st_size / (1024 * 1024), 1),
        }

    # Same floor as run_batch: leave MIN_FREE_GB free after the download.
    free = shutil.disk_usage(volume_root).free
    max_bytes = int(free - MIN_FREE_GB * 1024**3)
    if max_bytes <= 0:
        raise DiskSpaceError(f"insufficient free space on volume: {free / 1024**3:.2f} GB free, {MIN_FREE_GB} GB must stay free")

    fd, tmp = tempfile.mkstemp(prefix=f".{filename}.", dir=str(dest.parent))
    os.close(fd)
    try:
        download_to(url, Path(tmp), token, token_hosts=token_hosts, max_bytes=max_bytes)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise

    return {
        "status": "ok",
        "skipped": False,
        "path": f"{folder}/{filename}",
        "size_mb": round(dest.stat().st_size / (1024 * 1024), 1),
        "disk": disk_summary(volume_root),
    }


def _host_allowed(host: str, allowed: tuple[str, ...]) -> bool:
    host = host.lower().rstrip(".")
    return any(host == a or host.endswith("." + a) for a in allowed)


def _download_token(token_env: Any, url: str) -> str | None:
    """The token for this download, or None. Refuses unknown variable names
    and hosts that token isn't meant for, before anything is sent."""
    if not token_env:
        return None
    name = str(token_env)
    if name not in TOKEN_HOSTS:
        raise ValueError(f"bearer_token_env must be one of {sorted(TOKEN_HOSTS)}")
    host = urllib.parse.urlsplit(url).hostname or ""
    if not _host_allowed(host, TOKEN_HOSTS[name]):
        raise ValueError(f"{name} is only sent to {', '.join(TOKEN_HOSTS[name])}, not {host!r}")
    token = os.environ.get(name)
    if not token:
        raise ValueError(f"{name} is not set on this endpoint")
    return token


class DiskSpaceError(RuntimeError):
    pass


class _TokenRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follows redirects, re-attaching the token only when the new URL is
    https and on one of the token's own hosts.

    urllib carries ordinary headers across redirects but not *unredirected*
    ones, so the token is always attached as unredirected and decided again
    at every hop: a same-host redirect (e.g. a renamed Hugging Face repo)
    keeps it; a redirect to a CDN, another site, or plain http drops it.
    """

    def __init__(self, token: str | None, hosts: tuple[str, ...]):
        super().__init__()
        self.token = token
        self.hosts = hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and self.token:
            parts = urllib.parse.urlsplit(newurl)
            if parts.scheme == "https" and _host_allowed(parts.hostname or "", self.hosts):
                new.add_unredirected_header("Authorization", f"Bearer {self.token}")
        return new


def download_to(
    url: str,
    path: Path,
    token: str | None = None,
    *,
    token_hosts: tuple[str, ...] = (),
    max_bytes: int | None = None,
    timeout: float = 600,
) -> None:
    """Stream `url` into `path`.

    The token goes to `url` (already checked by `_download_token`) and, after
    a redirect, only to https URLs on `token_hosts`. With `max_bytes`, a
    download whose Content-Length is too large is refused before any data is
    written, and one without a Content-Length is cut off once it passes the
    limit. The caller deletes the partial file.
    """
    req = urllib.request.Request(url, headers={"User-Agent": "fuchikoma-image/1.0"})
    if token:
        req.add_unredirected_header("Authorization", f"Bearer {token}")
    opener = urllib.request.build_opener(_TokenRedirectHandler(token, token_hosts))
    with opener.open(req, timeout=timeout) as r, open(path, "wb") as out:
        if max_bytes is not None:
            length = r.headers.get("Content-Length")
            if length and length.isdigit() and int(length) > max_bytes:
                raise DiskSpaceError(
                    f"download is {int(length) / 1024**3:.2f} GB but only {max_bytes / 1024**3:.2f} GB may be used"
                )
        written = 0
        while chunk := r.read(1 << 20):
            written += len(chunk)
            if max_bytes is not None and written > max_bytes:
                raise DiskSpaceError(f"download passed the {max_bytes / 1024**3:.2f} GB space limit; stopped")
            out.write(chunk)


def dispatch(
    job: dict[str, Any],
    *,
    client: ComfyClient | None = None,
    volume_root: Path = VOLUME_ROOT,
    clock=time.monotonic,
) -> dict[str, Any]:
    inp = job.get("input") or {}
    deadline = clock() + JOB_BUDGET_SECONDS
    action = str(inp.get("action") or "run_batch")
    models_root = volume_root / "models"
    outputs_root = volume_root / "outputs"
    comfy = client or ComfyClient(COMFY_URL)

    log(f"job {job.get('id')} action={action}")
    if action == "list_models":
        return handle_list_models(models_root, volume_root)
    if action == "inspect":
        return handle_inspect(comfy, models_root, volume_root)
    if action == "run_batch":
        return handle_run_batch(inp, comfy, outputs_root, volume_root, deadline=deadline, clock=clock)
    if action == "fetch_image":
        return handle_fetch_image(inp, outputs_root)
    if action == "list_outputs":
        return handle_list_outputs(inp, outputs_root)
    if action == "fetch_batch":
        return handle_fetch_batch(inp, outputs_root)
    if action == "download_model":
        return handle_download_model(inp, models_root, volume_root)
    raise ValueError(f"unknown action: {action!r}")


def handler(job: dict[str, Any]) -> dict[str, Any]:
    try:
        return dispatch(job)
    except Exception as e:
        log(f"error: {type(e).__name__}: {e}")
        return {"status": "error", "error": f"{type(e).__name__}: {e}"}


if __name__ == "__main__":
    import runpod

    runpod.serverless.start({"handler": handler})
