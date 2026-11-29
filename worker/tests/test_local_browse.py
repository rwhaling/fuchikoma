"""Tests for local-disk browsing when IMAGE_OUTPUTS_DIR is set (shared volume)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.images import ImageBroker, ImageSettings, UsageLedger


class ExplodingEndpoint:
    """Fails the test if any browse action calls the GPU endpoint."""

    def __init__(self):
        self.calls = 0

    def run(self, job_input, cancel=None):
        self.calls += 1
        raise AssertionError(f"GPU endpoint should not be called for local browse: {job_input}")


def _make_png(path: Path, size=(64, 48), color=(40, 120, 200)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format="PNG")


def _broker(tmp_path: Path, outputs_dir: Path, **kwargs) -> tuple[ImageBroker, ExplodingEndpoint]:
    ep = ExplodingEndpoint()
    settings = ImageSettings(endpoint_id="ep-1", api_key="k-secret", outputs_dir=outputs_dir, **kwargs)
    ledger = UsageLedger(tmp_path / "usage.json", lambda: 1700000000.0)
    return ImageBroker(settings, ep, ledger, "fk-test"), ep


def test_settings_from_env_parses_outputs_dir():
    s = ImageSettings.from_env({
        "IMAGE_ENDPOINT_ID": "ep-1",
        "IMAGE_RUNPOD_KEY": "k-secret",
        "IMAGE_OUTPUTS_DIR": "/runpod-volume/outputs",
    })
    assert s is not None
    assert s.outputs_dir == Path("/runpod-volume/outputs")

    s_none = ImageSettings.from_env({"IMAGE_ENDPOINT_ID": "ep-1", "IMAGE_RUNPOD_KEY": "k-secret"})
    assert s_none is not None
    assert s_none.outputs_dir is None


def test_local_list_runs_and_files_never_calls_gpu(tmp_path: Path):
    out = tmp_path / "outputs"
    _make_png(out / "run-a" / "img_01_v1.png")
    _make_png(out / "run-a" / "img_01_v2.png")
    _make_png(out / "run-a" / "contact_sheet.jpg")  # excluded
    (out / "run-a" / "manifest.jsonl").write_text("{}\n")
    _make_png(out / "run-b" / "img_02_v2.png")
    os.utime(out / "run-a", (1000, 1000))
    os.utime(out / "run-b", (2000, 2000))

    broker, ep = _broker(tmp_path, out)

    runs = broker.handle({"action": "list"})
    assert runs["ok"] is True
    assert runs["mode"] == "runs"
    assert runs["total"] == 2
    assert [r["name"] for r in runs["runs"]] == ["run-b", "run-a"]
    assert [r["count"] for r in runs["runs"]] == [1, 2]

    files = broker.handle({"action": "list", "prefix": "run-", "glob": "*_v2.png"})
    assert files["ok"] is True
    assert files["mode"] == "files"
    assert [f["path"] for f in files["files"]] == ["run-a/img_01_v2.png", "run-b/img_02_v2.png"]

    paged = broker.handle({"action": "list", "prefix": "run-a", "offset": 1, "limit": 1})
    assert paged["ok"] is True
    assert [f["path"] for f in paged["files"]] == ["run-a/img_01_v2.png"]
    assert ep.calls == 0
    assert broker.calls == 0


def test_local_fetch_and_fetch_batch_encode_jpeg_with_zero_gpu(tmp_path: Path):
    out = tmp_path / "outputs"
    _make_png(out / "run-a" / "one.png", size=(400, 200))
    _make_png(out / "run-a" / "two.png", size=(300, 300))
    (out / "run-a" / "corrupt.png").write_bytes(b"not a png")

    broker, ep = _broker(tmp_path, out)

    single = broker.handle({"action": "fetch", "file": "run-a/one.png", "max_side": 256})
    assert single["ok"] is True
    assert single["posted"] is True
    assert len(broker.to_post) == 1
    assert broker.to_post[0].mime == "image/jpeg"
    assert broker.to_post[0].data[:2] == b"\xff\xd8"

    batch = broker.handle({
        "action": "fetch_batch",
        "files": ["run-a/two.png", "run-a/missing.png", "run-a/corrupt.png"],
        "max_side": 256,
        "delay": 5,
    })
    assert batch["ok"] is True
    assert batch["count"] == 1
    assert batch["partial"] is True
    assert len(batch["errors"]) == 2
    assert len(broker.to_post) == 2
    assert broker.to_post[1].delay_before == 5.0
    assert ep.calls == 0
    assert broker.calls == 0
    assert broker.summary() == "🖼 2 saved images, local disk"


def test_local_fetch_refuses_symlink_escape_and_enforces_caps(tmp_path: Path):
    out = tmp_path / "outputs"
    secret_img = tmp_path / "outside.png"
    _make_png(secret_img)
    (out / "run-a").mkdir(parents=True)
    (out / "run-a" / "escape.png").symlink_to(secret_img)
    _make_png(out / "run-a" / "ok.png")

    broker, ep = _broker(tmp_path, out, max_browse_images_per_turn=1)

    escaped = broker.handle({"action": "fetch", "file": "run-a/escape.png"})
    assert escaped["ok"] is False
    assert "escapes" in escaped["error"]

    ok1 = broker.handle({"action": "fetch", "file": "run-a/ok.png"})
    assert ok1["ok"] is True
    capped = broker.handle({"action": "fetch", "file": "run-a/ok.png"})
    assert capped["ok"] is False
    assert "0 more images" in capped["error"]
    assert ep.calls == 0
