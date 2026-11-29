"""Tests for local-disk browsing when IMAGE_OUTPUTS_DIR is set (shared volume)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.app import ConfigError, Settings
from core.images import ImageBroker, ImageSettings, UsageLedger, status_line

CONTRACTS = Path(__file__).resolve().parents[2] / "contracts" / "image-worker"


class ExplodingEndpoint:
    """Fails the test if any browse action calls the GPU endpoint."""

    def __init__(self):
        self.calls = 0

    def run(self, job_input, cancel=None):
        self.calls += 1
        raise AssertionError(f"GPU endpoint should not be called for local browse: {job_input}")


@pytest.fixture(autouse=True)
def _decode_as_current_user(monkeypatch):
    """These tests use decode_as=None: decode directly as the current user, as
    on CI (an unprivileged runner). Run as root (e.g. in a container), the
    decoder now refuses to decode without a user to drop to, so present the
    process as unprivileged here. The real runuser path needs a `pi` user with
    Pillow installed, which only the worker image has; the refusal itself is
    tested in test_root_without_an_unprivileged_user_refuses_to_decode."""
    from core import images

    if os.geteuid() == 0:
        monkeypatch.setattr(images.os, "geteuid", lambda: 1000)


def _make_png(path: Path, size=(64, 48), color=(40, 120, 200)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format="PNG")


def _broker(tmp_path: Path, outputs_dir: Path, **kwargs) -> tuple[ImageBroker, ExplodingEndpoint]:
    ep = ExplodingEndpoint()
    settings = ImageSettings(
        endpoint_id="ep-1", api_key="k-secret", outputs_dir=outputs_dir, decode_as=None, **kwargs
    )
    ledger = UsageLedger(tmp_path / "usage.json", lambda: 1700000000.0)
    return ImageBroker(settings, ep, ledger, "fk-test"), ep


def _assert_same_shape(actual, example, path="$") -> None:
    """Same recursive JSON-type check as image-worker/tests/test_contract.py."""
    if isinstance(example, bool):
        assert isinstance(actual, bool), f"{path}: expected bool, got {type(actual).__name__}"
    elif isinstance(example, (int, float)):
        assert isinstance(actual, (int, float)) and not isinstance(actual, bool), (
            f"{path}: expected number, got {type(actual).__name__}"
        )
    elif isinstance(example, str):
        assert isinstance(actual, str), f"{path}: expected str, got {type(actual).__name__}"
    elif isinstance(example, list):
        assert isinstance(actual, list), f"{path}: expected list, got {type(actual).__name__}"
        if example:
            assert actual, f"{path}: expected non-empty list"
            for i, item in enumerate(actual):
                _assert_same_shape(item, example[0], f"{path}[{i}]")
    elif isinstance(example, dict):
        assert isinstance(actual, dict), f"{path}: expected dict, got {type(actual).__name__}"
        for k, v in example.items():
            assert k in actual, f"{path}: missing key {k!r}"
            _assert_same_shape(actual[k], v, f"{path}.{k}")


def _base_env(outputs_dir: str | None = None, *, e2ee: bool = False, passphrase: str = "") -> dict[str, str]:
    env = {
        "MATRIX_ROOM_ID": "!room:example.org",
        "MATRIX_HUMAN_USERS": "@owner:example.org",
        "MATRIX_BOT_USER": "@bot:example.org",
        "IMAGE_ENDPOINT_ID": "ep-1",
        "IMAGE_RUNPOD_KEY": "k-secret",
    }
    if outputs_dir is not None:
        env["IMAGE_OUTPUTS_DIR"] = outputs_dir
    if e2ee:
        from core.recovery_key import RecoveryKey

        env["MATRIX_E2EE"] = "1"
        env["MATRIX_BOT_PASSWORD"] = "pw-secret"
        env["MATRIX_BOT_RECOVERY_KEY"] = RecoveryKey(b"\x01" * 32, b"\x02" * 32).encode()
        if passphrase:
            env["MATRIX_CRYPTO_STORE_PASSPHRASE"] = passphrase
    return env


def test_settings_from_env_validates_outputs_dir_and_e2ee_passphrase(tmp_path: Path):
    out = tmp_path / "outputs"
    out.mkdir()

    s = ImageSettings.from_env(_base_env(str(out)))
    assert s is not None
    assert s.outputs_dir == out

    s_none = ImageSettings.from_env(_base_env())
    assert s_none is not None
    assert s_none.outputs_dir is None

    # Relative path is refused
    with pytest.raises(ConfigError, match="absolute"):
        Settings.from_env(_base_env("relative/outputs"))

    # Missing directory is refused
    with pytest.raises(ConfigError, match="does not exist"):
        Settings.from_env(_base_env(str(tmp_path / "does-not-exist")))

    # Shared volume + E2EE without MATRIX_CRYPTO_STORE_PASSPHRASE is refused
    with pytest.raises(ConfigError, match="MATRIX_CRYPTO_STORE_PASSPHRASE"):
        Settings.from_env(_base_env(str(out), e2ee=True, passphrase=""))

    # Shared volume + E2EE WITH passphrase succeeds
    ok = Settings.from_env(_base_env(str(out), e2ee=True, passphrase="strong-passphrase"))
    assert ok.images is not None
    assert ok.images.outputs_dir == out


def test_status_line_shows_browse_mode(tmp_path: Path):
    out = tmp_path / "outputs"
    out.mkdir()
    ledger = UsageLedger(tmp_path / "usage.json", lambda: 1700000000.0)

    local_s = ImageSettings(endpoint_id="ep-1", api_key="k", outputs_dir=out)
    remote_s = ImageSettings(endpoint_id="ep-1", api_key="k", outputs_dir=None)
    assert "images: on (shared volume)" in status_line(local_s, ledger)
    assert "images: on (via GPU worker)" in status_line(remote_s, ledger)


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


def test_local_list_and_fetch_refuse_symlink_escapes_and_enforce_caps(tmp_path: Path):
    out = tmp_path / "outputs"
    secret_dir = tmp_path / "outside_dir"
    secret_img = secret_dir / "private_photo.png"
    _make_png(secret_img)
    (out / "run-a").mkdir(parents=True)
    _make_png(out / "run-a" / "ok.png")
    # Symlinked file inside a normal run dir
    (out / "run-a" / "escape.png").symlink_to(secret_img)
    # Symlinked run directory pointing outside outputs/
    (out / "run-sym").symlink_to(secret_dir)

    broker, ep = _broker(tmp_path, out, max_browse_images_per_turn=1)

    # Listing must ignore both the symlinked run dir and the symlinked file
    runs = broker.handle({"action": "list"})
    assert [r["name"] for r in runs["runs"]] == ["run-a"]
    assert runs["runs"][0]["count"] == 1

    sym_files = broker.handle({"action": "list", "prefix": "run-sym"})
    assert sym_files["files"] == []

    a_files = broker.handle({"action": "list", "prefix": "run-a"})
    assert [f["path"] for f in a_files["files"]] == ["run-a/ok.png"]

    # Fetch refuses symlink escapes
    escaped = broker.handle({"action": "fetch", "file": "run-a/escape.png"})
    assert escaped["ok"] is False
    assert "escapes" in escaped["error"]

    escaped_dir = broker.handle({"action": "fetch", "file": "run-sym/private_photo.png"})
    assert escaped_dir["ok"] is False
    assert "escapes" in escaped_dir["error"]

    # Browse cap still enforced
    ok1 = broker.handle({"action": "fetch", "file": "run-a/ok.png"})
    assert ok1["ok"] is True
    capped = broker.handle({"action": "fetch", "file": "run-a/ok.png"})
    assert capped["ok"] is False
    assert "0 more images" in capped["error"]
    assert ep.calls == 0


def test_local_browse_matches_contract_shapes(tmp_path: Path):
    """Hold the local browse path to the same contracts/image-worker/ shapes as the remote path."""
    out = tmp_path / "outputs"
    _make_png(out / "run-a" / "img_01_v2.png")
    _make_png(out / "run-a" / "img_02_v2.png")
    _make_png(out / "run-b" / "img_03_v1.png")

    broker, ep = _broker(tmp_path, out)

    runs_ex = json.loads((CONTRACTS / "list_outputs.runs.response.json").read_text())
    runs_ex.pop("status", None)
    runs_resp = broker.handle({"action": "list"})
    _assert_same_shape(runs_resp, runs_ex)

    files_ex = json.loads((CONTRACTS / "list_outputs.files.response.json").read_text())
    files_ex.pop("status", None)
    files_resp = broker.handle({"action": "list", "prefix": "run-a", "glob": "*_v2.png"})
    _assert_same_shape(files_resp, files_ex)

    batch_ex = json.loads((CONTRACTS / "fetch_batch.response.json").read_text())
    batch_ex.pop("status", None)
    batch_resp = broker.handle({
        "action": "fetch_batch",
        "files": ["run-a/img_01_v2.png", "run-a/img_02_v2.png", "run-a/missing.png"],
        "max_side": 1280,
    })
    _assert_same_shape(batch_resp, batch_ex)
    assert ep.calls == 0


def test_decoder_refuses_images_over_64_megapixels(tmp_path: Path):
    """Pillow only raises above 2x MAX_IMAGE_PIXELS; the decoder turns the
    1x-2x warning into an error, so ~66 MP is refused, not decoded."""
    out = tmp_path / "outputs"
    (out / "run-a").mkdir(parents=True)
    Image.new("L", (8100, 8100)).save(out / "run-a" / "big.png")  # 65.6 MP, under Pillow's 128 MP hard limit
    _make_png(out / "run-a" / "ok.png", size=(7000, 9000))  # 63 MP: allowed
    broker, ep = _broker(tmp_path, out)
    reply = broker.handle({"action": "fetch_batch", "files": ["run-a/big.png", "run-a/ok.png"], "max_side": 256})
    assert reply["ok"] is True and reply["count"] == 1
    assert [i["file"] for i in reply["images"]] == ["run-a/ok.png"]
    assert reply["errors"][0]["file"] == "run-a/big.png"
    assert "DecompressionBomb" in reply["errors"][0]["error"]
    assert ep.calls == 0


def test_root_without_an_unprivileged_user_refuses_to_decode(tmp_path: Path, monkeypatch):
    import subprocess

    from core import images

    out = tmp_path / "outputs"
    _make_png(out / "run-a" / "ok.png")
    monkeypatch.setattr(images.os, "geteuid", lambda: 0)

    def no_subprocess(*a, **k):
        raise AssertionError("must not start a decoder as root")

    monkeypatch.setattr(subprocess, "run", no_subprocess)
    broker, _ = _broker(tmp_path, out)  # _broker uses decode_as=None
    reply = broker.handle({"action": "fetch", "file": "run-a/ok.png"})
    assert reply["ok"] is False and "refusing to decode images as root" in reply["error"]
    assert broker.to_post == []
