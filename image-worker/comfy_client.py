"""ComfyUI HTTP client, contact-sheet builder, and safe volume path helpers."""

from __future__ import annotations

import base64
import io
import json
import math
import os
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageOps

MODEL_FOLDERS = (
    "checkpoints",
    "diffusion_models",
    "text_encoders",
    "vae",
    "loras",
    "controlnet",
    "embeddings",
    "upscale_models",
)


class ComfyError(RuntimeError):
    pass


class ComfyTimeout(ComfyError):
    pass


def safe_subpath(root: Path, rel: str) -> Path:
    """Resolve `rel` strictly inside `root`, rejecting traversal or absolute paths."""
    if not rel or rel.startswith("/") or "\\" in rel:
        raise ValueError(f"invalid relative path: {rel!r}")
    root_resolved = root.resolve()
    target = (root_resolved / rel).resolve()
    if target != root_resolved and root_resolved not in target.parents:
        raise ValueError(f"path escapes root: {rel!r}")
    return target


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def list_models_on_disk(models_root: Path) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for folder in MODEL_FOLDERS:
        d = models_root / folder
        if not d.is_dir():
            out[folder] = []
            continue
        entries = []
        for p in sorted(d.iterdir()):
            if p.is_file() and not p.name.startswith(".") and p.stat().st_size > 0:
                entries.append({"name": p.name, "size_mb": round(p.stat().st_size / (1024 * 1024), 1)})
        out[folder] = entries
    return out


def build_contact_sheet(
    items: list[tuple[str, Path]],
    *,
    tile_width: int = 384,
    max_cols: int = 4,
    jpeg_quality: int = 84,
) -> bytes:
    """Build a labeled JPEG contact sheet from `(label, image_path)` pairs."""
    if not items:
        raise ValueError("no images for contact sheet")
    first = Image.open(items[0][1])
    tile_h = max(128, int(tile_width * first.height / max(1, first.width)))
    cols = min(max_cols, len(items))
    rows = math.ceil(len(items) / cols)
    pad = 8
    label_h = 24
    canvas = Image.new(
        "RGB",
        (cols * (tile_width + pad) + pad, rows * (tile_h + label_h + pad) + pad),
        (24, 24, 24),
    )
    draw = ImageDraw.Draw(canvas)
    for idx, (label, path) in enumerate(items):
        r, c = divmod(idx, cols)
        x = pad + c * (tile_width + pad)
        y = pad + r * (tile_h + label_h + pad)
        with Image.open(path) as im:
            rgb = ImageOps.fit(im.convert("RGB"), (tile_width, tile_h), method=Image.Resampling.LANCZOS)
            canvas.paste(rgb, (x, y + label_h))
        draw.text((x + 6, y + 4), label[:48], fill=(245, 245, 245))
    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
    return buf.getvalue()


def encode_preview_jpeg(path: Path, max_side: int = 1280, jpeg_quality: int = 86) -> bytes:
    with Image.open(path) as im:
        rgb = im.convert("RGB")
        rgb.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
        return buf.getvalue()


def b64_bytes(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


class ComfyClient:
    def __init__(self, base_url: str = "http://127.0.0.1:8188"):
        self.base = base_url.rstrip("/")

    def _req(self, path: str, payload: dict | None = None, timeout: float = 60.0) -> Any:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data else {}
        req = urllib.request.Request(self.base + path, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read()
        except urllib.error.HTTPError as e:
            err = e.read().decode("utf-8", errors="replace")[:500]
            raise ComfyError(f"HTTP {e.code} on {path}: {err}") from e
        except urllib.error.URLError as e:
            raise ComfyError(f"connection error on {path}: {e}") from e
        return json.loads(body) if body else None

    def ready(self) -> bool:
        try:
            self._req("/system_stats", timeout=5.0)
            return True
        except Exception:
            return False

    def wait_ready(self, timeout: float = 180.0, poll: float = 1.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.ready():
                return
            time.sleep(poll)
        raise ComfyError(f"ComfyUI at {self.base} did not become ready within {timeout:.0f}s")

    def system_stats(self) -> dict:
        return self._req("/system_stats", timeout=15.0)

    def interrupt(self) -> None:
        """Stop the prompt ComfyUI is executing (after a timeout), so it
        doesn't hold up the next one."""
        self._req("/interrupt", {}, timeout=15.0)

    def object_info_summary(self) -> list[str]:
        data = self._req("/object_info", timeout=30.0) or {}
        return sorted(data.keys())

    def run_workflow(self, workflow: dict, timeout: float = 600.0, poll: float = 1.0) -> list[tuple[str, bytes]]:
        """Submit one API-format workflow and return `[(filename, png_bytes), ...]`."""
        client_id = str(uuid.uuid4())
        resp = self._req("/prompt", {"prompt": workflow, "client_id": client_id}, timeout=60.0)
        if resp.get("node_errors"):
            raise ComfyError(f"workflow rejected: {json.dumps(resp['node_errors'])[:500]}")
        prompt_id = resp["prompt_id"]

        deadline = time.monotonic() + timeout
        outputs = None
        while time.monotonic() < deadline:
            hist = self._req(f"/history/{prompt_id}", timeout=30.0)
            if hist and prompt_id in hist:
                entry = hist[prompt_id]
                status = entry.get("status", {})
                if status.get("status_str") == "error":
                    msgs = [m for m in status.get("messages", []) if m[0] == "execution_error"]
                    raise ComfyError(f"ComfyUI execution error: {msgs[-1][1] if msgs else status}")
                if status.get("completed") or entry.get("outputs"):
                    outputs = entry.get("outputs") or {}
                    break
            time.sleep(poll)
        if outputs is None:
            raise ComfyTimeout(f"prompt {prompt_id} timed out after {timeout:.0f}s")

        images: list[tuple[str, bytes]] = []
        for node_out in outputs.values():
            for img in node_out.get("images") or []:
                if img.get("type", "output") != "output":
                    continue
                q = urllib.parse.urlencode(
                    {
                        "filename": img["filename"],
                        "subfolder": img.get("subfolder", ""),
                        "type": img.get("type", "output"),
                    }
                )
                with urllib.request.urlopen(f"{self.base}/view?{q}", timeout=120.0) as r:
                    images.append((img["filename"], r.read()))
        return images


def disk_summary(root: Path) -> dict[str, float]:
    du = shutil.disk_usage(root)
    return {
        "total_gb": round(du.total / (1024**3), 2),
        "used_gb": round(du.used / (1024**3), 2),
        "free_gb": round(du.free / (1024**3), 2),
    }
