#!/usr/bin/env python3
"""Unprivileged single-image JPEG preview encoder for shared-volume browsing.

Invoked as a short-lived subprocess (under `runuser -u pi` in production) with
memory and CPU rlimits and a clean environment so Pillow never parses untrusted
image bytes inside the root handler process that holds Matrix/E2EE secrets.

Usage: encode_preview.py <image_path> <max_side>
Writes JPEG bytes to stdout; exits nonzero on error.
"""

from __future__ import annotations

import io
import resource
import sys
import warnings

# 64 MP ceiling (well below Pillow's default ~179 MP decompression-bomb limit).
MAX_IMAGE_PIXELS = 64_000_000
MAX_MEMORY_BYTES = 512 * 1024 * 1024
MAX_CPU_SECONDS = 10


def _apply_limits() -> None:
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (MAX_CPU_SECONDS, MAX_CPU_SECONDS))
    except (OSError, ValueError):
        pass
    # RLIMIT_AS isn't enforced on macOS; apply where supported (Linux).
    if sys.platform.startswith("linux"):
        try:
            resource.setrlimit(resource.RLIMIT_AS, (MAX_MEMORY_BYTES, MAX_MEMORY_BYTES))
        except (OSError, ValueError):
            pass


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        sys.stderr.write("usage: encode_preview.py <path> <max_side>\n")
        return 2
    path, max_side = argv[1], int(argv[2])
    _apply_limits()

    from PIL import Image

    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    # Pillow only *raises* above 2x MAX_IMAGE_PIXELS and merely warns between
    # 1x and 2x; make the warning an error so the 64 MP ceiling is real.
    warnings.simplefilter("error", Image.DecompressionBombWarning)
    with Image.open(path) as img:
        if img.mode != "RGB":
            img = img.convert("RGB")
        img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85, optimize=True)
    sys.stdout.buffer.write(buf.getvalue())
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv))
    except Exception as exc:
        sys.stderr.write(f"{type(exc).__name__}: {exc}\n")
        raise SystemExit(1)
