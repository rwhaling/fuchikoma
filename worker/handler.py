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
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from comfy_client import (  # noqa: E402
    MODEL_FOLDERS,
    ComfyClient,
    ComfyError,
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
) -> dict[str, Any]:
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
    sheet_items: list[tuple[str, Path]] = []
    previews: list[dict[str, Any]] = []
    manifest_path = run_dir / "manifest.jsonl"

    for idx, item in enumerate(jobs, 1):
        if not isinstance(item, dict) or not isinstance(item.get("workflow"), dict):
            raise ValueError(f"job {idx} must be a dict containing 'workflow'")
        jid = _clean_id(str(item.get("id") or f"job_{idx:03d}"))
        t0 = time.monotonic()
        imgs = client.run_workflow(item["workflow"], timeout=per_job_timeout)
        elapsed = round(time.monotonic() - t0, 1)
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


def handle_download_model(inp: dict[str, Any], models_root: Path, volume_root: Path) -> dict[str, Any]:
    folder = str(inp.get("folder") or "")
    if folder not in MODEL_FOLDERS:
        raise ValueError(f"folder must be one of {MODEL_FOLDERS}")
    filename = _clean_id(str(inp.get("filename") or ""))
    url = str(inp.get("url") or "")
    if not url.startswith("https://"):
        raise ValueError("url must start with https://")

    dest = safe_subpath(models_root / folder, filename)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and not inp.get("overwrite"):
        return {
            "status": "ok",
            "skipped": True,
            "path": f"{folder}/{filename}",
            "size_mb": round(dest.stat().st_size / (1024 * 1024), 1),
        }

    headers = {"User-Agent": "fuchikoma-image/1.0"}
    token_env = inp.get("bearer_token_env")
    if token_env:
        tok = os.environ.get(str(token_env))
        if tok:
            headers["Authorization"] = f"Bearer {tok}"

    fd, tmp = tempfile.mkstemp(prefix=f".{filename}.", dir=str(dest.parent))
    os.close(fd)
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=600) as r, open(tmp, "wb") as out:
            shutil.copyfileobj(r, out, length=1 << 20)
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


def dispatch(
    job: dict[str, Any],
    *,
    client: ComfyClient | None = None,
    volume_root: Path = VOLUME_ROOT,
) -> dict[str, Any]:
    inp = job.get("input") or {}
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
        return handle_run_batch(inp, comfy, outputs_root, volume_root)
    if action == "fetch_image":
        return handle_fetch_image(inp, outputs_root)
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
