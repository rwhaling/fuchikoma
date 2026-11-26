import json

import pytest

from core import commands
from core.state import HANDLED_IDS_KEEP, LockBusy, RunLock, Volume, atomic_write_text


def test_atomic_write_and_mode(tmp_path):
    p = tmp_path / "a" / "b.txt"
    atomic_write_text(p, "hello")
    assert p.read_text() == "hello"
    assert (p.stat().st_mode & 0o777) == 0o600
    assert [x.name for x in p.parent.iterdir()] == ["b.txt"]  # no temp files left


def test_layout_and_permissions(tmp_path):
    v = Volume(tmp_path)
    v.ensure_layout()
    assert v.matrix_dir.is_dir() and v.work_dir.is_dir() and v.pi_agent_dir.is_dir()
    assert v.permissions_ok()


def test_handled_ids_trim_and_dedupe(tmp_path):
    v = Volume(tmp_path)
    v.ensure_layout()
    for i in range(HANDLED_IDS_KEEP + 20):
        v.add_handled_id(f"$e{i}")
    v.add_handled_id("$e600")  # re-adding moves it to the end, no duplicate
    ids = v.get_handled_ids()
    assert len(ids) == HANDLED_IDS_KEEP
    assert ids[-1] == "$e600" and ids.count("$e600") == 1
    assert "$e0" not in ids


def test_handled_ids_corrupt_file(tmp_path):
    v = Volume(tmp_path)
    v.ensure_layout()
    (v.matrix_dir / "handled_ids.json").write_text("{not json")
    assert v.get_handled_ids() == []


def test_next_batch_roundtrip(tmp_path):
    v = Volume(tmp_path)
    v.ensure_layout()
    assert v.get_next_batch() is None
    v.set_next_batch("s123_456")
    assert v.get_next_batch() == "s123_456"


def test_lock_busy_then_expired(tmp_path):
    path = tmp_path / "lock"
    a = RunLock(path, "job-a")
    a.acquire(now=1000)
    b = RunLock(path, "job-b")
    with pytest.raises(LockBusy):
        b.acquire(now=1000 + 31 * 60)
    b.acquire(now=1000 + 33 * 60)  # older than 32 min: stale, taken over
    a.release()  # not a's lock any more; must not delete it
    assert json.loads(path.read_text())["job"] == "job-b"
    b.release()
    assert not path.exists()


def test_archive_session(tmp_path):
    v = Volume(tmp_path)
    v.ensure_layout()
    assert v.archive_session() is None
    v.session_file.write_text("{}\n")
    first = v.archive_session(now=0)
    v.session_file.write_text("{}\n")
    second = v.archive_session(now=0)
    assert first != second and first.exists() and second.exists()
    assert not v.session_file.exists()


@pytest.mark.parametrize(
    "body,expected",
    [
        ("!new", "new"),
        ("  !STATUS  ", "status"),
        ("!new please", "new"),
        ("!resume", None),
        ("hello !new", None),
        ("!", None),
        ("", None),
    ],
)
def test_parse(body, expected):
    cmd = commands.parse(body)
    assert (cmd.name if cmd else None) == expected


def test_split_short_and_empty():
    assert commands.split_message("hi") == ["hi"]
    assert commands.split_message("   ") == ["(empty reply)"]


def test_split_prefers_paragraphs():
    text = ("a" * 60 + "\n\n") * 10
    parts = commands.split_message(text, limit=150)
    assert all(len(p) <= 150 for p in parts)
    assert "".join(p.replace("\n", "") for p in parts) == "a" * 600


def test_split_hard_cut():
    parts = commands.split_message("x" * 1000, limit=300)
    assert [len(p) for p in parts] == [300, 300, 300, 100]
