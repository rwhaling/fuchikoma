#!/usr/bin/env python3
"""fuchikoma-image: ask the worker for images (Pi's side of docs/image-api.md).

    fuchikoma-image status                      limits and what's left today (free)
    fuchikoma-image models                      models on the image volume (starts a GPU worker)
    fuchikoma-image run FLOW.json [FLOW.json…]  run ComfyUI API-format workflows
    fuchikoma-image fetch RUN_ID/NAME.png       a bigger preview of one saved image

Images are saved under ./images/<run_id>/ and, unless --no-post is given,
posted to the chat after your reply. A FLOW.json file holds either one
workflow in ComfyUI's API format or {"jobs": [{"id": ..., "workflow": {...}}]}.

This talks to a socket the worker opens for the current turn only
($FUCHIKOMA_IMAGE_SOCKET). There is no key here: the worker holds it, and it
enforces the limits. Standard library only.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import sys
from pathlib import Path

SOCKET_ENV = "FUCHIKOMA_IMAGE_SOCKET"
TIMEOUT = 30 * 60  # a cold GPU start plus a batch can take many minutes


def call(request: dict) -> dict:
    path = os.environ.get(SOCKET_ENV)
    if not path:
        sys.exit("fuchikoma-image: image generation is not available in this turn (no image endpoint configured)")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(TIMEOUT)
        try:
            s.connect(path)
        except OSError as e:
            sys.exit(f"fuchikoma-image: can't reach the worker's image socket: {e.strerror or e}")
        s.sendall(json.dumps(request).encode("utf-8") + b"\n")
        chunks = []
        while chunk := s.recv(1 << 16):
            chunks.append(chunk)
    reply = json.loads(b"".join(chunks) or b"{}")
    if not reply.get("ok"):
        sys.exit(f"fuchikoma-image: {reply.get('error', 'no reply from the worker')}")
    return reply


def save_images(reply: dict, folder: str) -> list[str]:
    out_dir = Path("images") / _safe(folder)
    out_dir.mkdir(parents=True, exist_ok=True)
    saved = []
    for img in reply.get("images", []):
        dest = out_dir / _safe(img.get("name", "image.jpg"))
        dest.write_bytes(base64.b64decode(img["data_b64"]))
        saved.append(str(dest))
    return saved


def _safe(name: str) -> str:
    cleaned = "".join(c if c.isalnum() or c in "._-" else "_" for c in str(name)).strip(".")
    return cleaned or "image"


def load_jobs(paths: list[str]) -> list[dict]:
    jobs = []
    for p in paths:
        data = json.loads(Path(p).read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("jobs"), list):
            jobs.extend(data["jobs"])
        elif isinstance(data, dict):
            jobs.append({"id": Path(p).stem, "workflow": data})
        else:
            sys.exit(f"fuchikoma-image: {p} must hold a workflow object or {{\"jobs\": [...]}}")
    return jobs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="fuchikoma-image", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="limits and what's left today (no GPU)")
    sub.add_parser("models", help="list models on the image volume (starts a GPU worker)")
    run = sub.add_parser("run", help="run ComfyUI API-format workflows")
    run.add_argument("files", nargs="+")
    run.add_argument("--no-post", action="store_true", help="save the previews here but don't post them to the chat")
    fetch = sub.add_parser("fetch", help="a bigger JPEG preview of one saved image")
    fetch.add_argument("file", help="<run_id>/<name>.png, as listed in a run's results")
    fetch.add_argument("--max-side", type=int, default=1600)
    fetch.add_argument("--no-post", action="store_true")
    args = ap.parse_args(argv)

    if args.cmd in ("status", "models"):
        reply = call({"action": args.cmd})
        reply.pop("ok", None)
        print(json.dumps(reply, indent=2))
        return 0

    if args.cmd == "run":
        reply = call({"action": "run", "jobs": load_jobs(args.files), "post": not args.no_post})
        saved = save_images(reply, reply.get("run_id", "run"))
    else:
        reply = call({"action": "fetch", "file": args.file, "max_side": args.max_side, "post": not args.no_post})
        saved = save_images(reply, args.file.split("/")[0])

    summary = {k: reply[k] for k in ("run_id", "results", "partial", "errors", "skipped", "jobs_left_today", "file") if k in reply}
    summary["saved"] = saved
    summary["posted_to_chat_after_reply"] = reply.get("posted", False)
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
