"""list_outputs and fetch_batch: paging, filters, refusals, payload cutoff."""

from __future__ import annotations

import base64
import io
import os

import pytest
from PIL import Image

import handler
from handler import dispatch
from test_contract import NoComfy


def put(root, rel, size=(64, 48), mtime=None):
    p = root / "outputs" / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if rel.endswith((".png", ".jpg", ".jpeg", ".webp")):
        Image.new("RGB", size, (120, 60, 30)).save(p)
    else:
        p.write_text("not an image")
    if mtime is not None:
        os.utime(p, (mtime, mtime))
        os.utime(p.parent, (mtime, mtime))
    return p


def ls(root, **inp):
    return dispatch({"input": {"action": "list_outputs", **inp}}, client=NoComfy(), volume_root=root)


def fetch(root, files, **inp):
    return dispatch({"input": {"action": "fetch_batch", "files": files, **inp}}, client=NoComfy(), volume_root=root)


def test_runs_newest_first_with_counts(tmp_path):
    put(tmp_path, "old/a.png", mtime=1_700_000_000)
    put(tmp_path, "new/a.png", mtime=1_800_000_000)
    put(tmp_path, "new/b.png", mtime=1_800_000_000)
    put(tmp_path, "new/contact_sheet.jpg", mtime=1_800_000_000)
    put(tmp_path, "new/manifest.jsonl", mtime=1_800_000_000)
    os.utime(tmp_path / "outputs" / "new", (1_800_000_000, 1_800_000_000))
    out = ls(tmp_path)
    assert out["mode"] == "runs" and out["total"] == 2
    assert [(r["name"], r["count"]) for r in out["runs"]] == [("new", 2), ("old", 1)]


def test_no_outputs_yet(tmp_path):
    assert ls(tmp_path)["runs"] == [] and ls(tmp_path, glob="*.png")["files"] == []


def test_prefix_and_glob_select_files_sorted_by_path(tmp_path):
    for rel in ("run-b/z_v2.png", "run-a/b_v2.png", "run-a/a_v2.jpg", "run-a/c.png", "other/d_v2.png", "run-a/notes.txt"):
        put(tmp_path, rel)
    out = ls(tmp_path, prefix="run-", glob="*_v2.*")
    assert out["mode"] == "files" and [f["path"] for f in out["files"]] == ["run-a/a_v2.jpg", "run-a/b_v2.png", "run-b/z_v2.png"]
    assert all(f["bytes"] > 0 and isinstance(f["mtime"], int) for f in out["files"])
    assert [f["path"] for f in ls(tmp_path, prefix="run-a")["files"]] == ["run-a/a_v2.jpg", "run-a/b_v2.png", "run-a/c.png"]
    assert [f["path"] for f in ls(tmp_path, prefix="run-a/b")["files"]] == ["run-a/b_v2.png"]
    assert [f["path"] for f in ls(tmp_path, glob="d_*")["files"]] == ["other/d_v2.png"]


def test_pagination_is_stable(tmp_path):
    for i in range(7):
        put(tmp_path, f"r/img_{i:02d}.png")
    pages = [ls(tmp_path, prefix="r", offset=o, limit=3) for o in (0, 3, 6)]
    assert [f["path"][-10:] for p in pages for f in p["files"]] == [f"img_{i:02d}.png" for i in range(7)]
    assert pages[0]["total"] == 7 and pages[2]["files"][0]["path"] == "r/img_06.png"
    assert ls(tmp_path, prefix="r", limit=5000)["limit"] == 200  # clamped


@pytest.mark.parametrize("inp", [
    {"prefix": "../etc"}, {"prefix": "/etc"}, {"prefix": "a/../../b"}, {"glob": "../*"}, {"offset": "1"}, {"limit": True},
])
def test_list_refuses_bad_input(tmp_path, inp):
    with pytest.raises(ValueError):
        ls(tmp_path, **inp)


def test_fetch_batch_returns_jpeg_previews_in_order(tmp_path):
    put(tmp_path, "r/a.png", size=(4000, 2000))
    put(tmp_path, "r/b.png", size=(300, 600))
    out = fetch(tmp_path, ["r/b.png", "r/a.png"], max_side=1024)
    assert out["count"] == 2 and out["partial"] is False and [i["file"] for i in out["images"]] == ["r/b.png", "r/a.png"]
    big = Image.open(io.BytesIO(base64.b64decode(out["images"][1]["data_b64"])))
    assert big.format == "JPEG" and max(big.size) == 1024
    out = fetch(tmp_path, ["r/a.png"], max_side=50)
    assert max(Image.open(io.BytesIO(base64.b64decode(out["images"][0]["data_b64"]))).size) == 256  # clamped


def test_fetch_batch_missing_and_unreadable_go_to_errors(tmp_path):
    put(tmp_path, "r/a.png")
    (tmp_path / "outputs" / "r" / "broken.png").write_bytes(b"not a png")
    out = fetch(tmp_path, ["r/missing.png", "r/a.png", "r/broken.png"])
    assert out["count"] == 1 and out["partial"] is True
    assert [e["file"] for e in out["errors"]] == ["r/missing.png", "r/broken.png"]


def test_fetch_batch_payload_cutoff(tmp_path, monkeypatch):
    for i in range(4):
        put(tmp_path, f"r/{i}.png", size=(400, 400))
    one = len(fetch(tmp_path, ["r/0.png"])["images"][0]["data_b64"])
    monkeypatch.setattr(handler, "MAX_BATCH_PAYLOAD", int(one * 2.5))
    out = fetch(tmp_path, [f"r/{i}.png" for i in range(4)])
    assert out["count"] == 2 and out["partial"] is True and out["skipped"] == ["r/2.png", "r/3.png"]
    monkeypatch.setattr(handler, "MAX_BATCH_PAYLOAD", 10)
    assert fetch(tmp_path, ["r/0.png"])["count"] == 1  # the first image always fits


@pytest.mark.parametrize("files", [[], "r/a.png", ["../x.png"], ["/etc/passwd"], ["a/../../x.png"], [f"r/{i}.png" for i in range(11)]])
def test_fetch_batch_refuses_bad_input(tmp_path, files):
    with pytest.raises(ValueError):
        fetch(tmp_path, files)


def test_errors_come_back_as_status_error(tmp_path, monkeypatch):
    monkeypatch.setattr(handler, "VOLUME_ROOT", tmp_path)
    out = handler.handler({"id": "x", "input": {"action": "fetch_batch", "files": ["../x.png"]}})
    assert out["status"] == "error" and "invalid file" in out["error"]
