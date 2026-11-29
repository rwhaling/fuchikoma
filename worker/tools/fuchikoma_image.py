#!/usr/bin/env python3
"""fuchikoma-image: ask the worker for images (Pi's side of docs/image-api.md).

    fuchikoma-image status                      limits and what's left today (free)
    fuchikoma-image models                      models on the image volume (starts a GPU worker)
    fuchikoma-image run [--async] FLOW.json…    run ComfyUI API-format workflows (--async queues without waiting)
    fuchikoma-image job-status ID               check status of an async run_id or job_id
    fuchikoma-image job-cancel ID               cancel a queued/running async run_id or job_id
    fuchikoma-image fetch RUN_ID/NAME.png       a bigger preview of one saved image
    fuchikoma-image ls [--prefix P] [--glob G] [--offset N] [--limit N]
                                                saved runs, or saved images matching P/G
    fuchikoma-image fetch-batch [--delay S] FILE [FILE…]
                                                post up to 10 saved images, S seconds apart

Images are saved under ./images/<run_id>/ and, unless --no-post is given,
posted to the chat after your reply, each as its own image. ls, fetch and
fetch-batch read saved outputs only: they never start ComfyUI. A FLOW.json file holds either one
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
    out_dir = Path("images").joinpath(*(_safe(part) for part in folder.split("/")))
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
    run.add_argument("--async", dest="async_run", action="store_true", help="queue the batch and return immediately with job_id and run_id")
    jst = sub.add_parser("job-status", help="check status of an async run_id or job_id")
    jst.add_argument("job_id", help="run_id or job_id returned by `run --async`")
    jcn = sub.add_parser("job-cancel", help="cancel a queued/running async run_id or job_id")
    jcn.add_argument("job_id", help="run_id or job_id returned by `run --async`")
    fetch = sub.add_parser("fetch", help="a bigger JPEG preview of one saved image")
    fetch.add_argument("file", help="<run_id>/<name>.png, as listed in a run's results")
    fetch.add_argument("--max-side", type=int, default=1600)
    fetch.add_argument("--no-post", action="store_true")
    ls = sub.add_parser("ls", help="list saved runs, or saved images under --prefix / matching --glob")
    ls.add_argument("--prefix", default="", help="a run (run-a), several runs (run-), or a path start (run-a/img_)")
    ls.add_argument("--glob", default="", help="file-name pattern, e.g. '*_v2.png'")
    ls.add_argument("--offset", type=int, default=0)
    ls.add_argument("--limit", type=int, default=50)
    batch = sub.add_parser("fetch-batch", help="post up to 10 saved images, optionally paced")
    batch.add_argument("files", nargs="+", help="<run_id>/<name>.png paths, as `ls` lists them")
    batch.add_argument("--max-side", type=int, default=1280)
    batch.add_argument("--delay", type=float, default=0.0, help="seconds between posted images (0-15)")
    batch.add_argument("--no-post", action="store_true")
    args = ap.parse_args(argv)

    if args.cmd in ("status", "models"):
        reply = call({"action": args.cmd})
        reply.pop("ok", None)
        print(json.dumps(reply, indent=2))
        return 0

    if args.cmd == "ls":
        reply = call({"action": "list", "prefix": args.prefix, "glob": args.glob, "offset": args.offset, "limit": args.limit})
        reply.pop("ok", None)
        print(json.dumps(reply, indent=2))
        return 0

    if args.cmd == "fetch-batch":
        reply = call({"action": "fetch_batch", "files": args.files, "max_side": args.max_side,
                      "delay": args.delay, "post": not args.no_post})
        saved = []
        for img in reply.get("images", []):  # keep each run's images apart: names repeat across runs
            run = img.get("file", "").split("/")[0] or "browse"
            saved += save_images({"images": [img]}, f"browse/{_safe(run)}")
        summary = {k: reply.get(k) for k in ("count", "partial", "errors", "skipped")}
        summary["saved"] = saved
        summary["posted_to_chat_after_reply"] = reply.get("posted", False)
        summary["seconds_between_images"] = reply.get("delay", 0)
        print(json.dumps(summary, indent=2))
        return 0

    if args.cmd == "job-status":
        reply = call({"action": "job_status", "job_id": args.job_id})
        reply.pop("ok", None)
        print(json.dumps(reply, indent=2))
        return 0

    if args.cmd == "job-cancel":
        reply = call({"action": "job_cancel", "job_id": args.job_id})
        reply.pop("ok", None)
        print(json.dumps(reply, indent=2))
        return 0

    if args.cmd == "run":
        if args.async_run:
            reply = call({"action": "submit", "jobs": load_jobs(args.files)})
            reply.pop("ok", None)
            print(json.dumps(reply, indent=2))
            return 0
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
