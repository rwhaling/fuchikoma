"""Volume layout, atomic writes and the run lock.

Everything that must survive between Serverless jobs lives on the network
volume (mounted at /runpod-volume by default). Writes go through a temp file
plus os.replace so a crash mid-write never leaves a torn file behind.

Layout:
    matrix/            root-only (0700): next_batch, handled_ids.json, device_id, token
    matrix/e2ee/       root-only (0700), encrypted mode only: token, device_id,
                       next_batch, store.fkcs (+ .bak.1..3), see crypto_store.py
    sessions/          root-only (0700): main.jsonl, archive/
    work/main/         Pi's working directory (owned by the pi user)
    home/              Pi's HOME (owned by the pi user); Pi config in home/.pi/agent
    lock               JSON {"started": <epoch>, "job": <id>}
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

HANDLED_IDS_KEEP = 500
LOCK_EXPIRY_SECONDS = 32 * 60


def room_slug(room_id: str) -> str:
    """Stable filesystem-safe slug for a Matrix room ID."""
    return hashlib.sha256(room_id.encode("utf-8")).hexdigest()[:16]


def atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def atomic_write_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def atomic_copy(src: Path, dst: Path, mode: int = 0o600) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{dst.name}.", dir=str(dst.parent))
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            while chunk := inp.read(1 << 20):
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except FileNotFoundError:
        return None


@dataclass
class AuthState:
    """Token, device id and sync position for one Matrix device.

    The plain adapter keeps these directly in matrix/; encrypted mode uses a
    separate device and keeps its own copies in matrix/e2ee/.
    """

    dir: Path

    def get_token(self) -> str | None:
        return read_text(self.dir / "token")

    def set_token(self, token: str) -> None:
        atomic_write_text(self.dir / "token", token + "\n")

    def get_device_id(self) -> str | None:
        return read_text(self.dir / "device_id")

    def set_device_id(self, device_id: str) -> None:
        atomic_write_text(self.dir / "device_id", device_id + "\n")

    def get_next_batch(self) -> str | None:
        return read_text(self.dir / "next_batch")

    def set_next_batch(self, token: str) -> None:
        atomic_write_text(self.dir / "next_batch", token + "\n")

    def forget_device(self) -> None:
        """Drop the token and device id (the sync position is kept)."""
        for name in ("token", "device_id"):
            try:
                (self.dir / name).unlink()
            except FileNotFoundError:
                pass


@dataclass
class Volume:
    root: Path

    @property
    def matrix_dir(self) -> Path:
        return self.root / "matrix"

    @property
    def e2ee_dir(self) -> Path:
        return self.matrix_dir / "e2ee"

    def auth(self, e2ee: bool = False) -> AuthState:
        return AuthState(self.e2ee_dir if e2ee else self.matrix_dir)

    @property
    def sessions_dir(self) -> Path:
        return self.root / "sessions"

    @property
    def archive_dir(self) -> Path:
        return self.sessions_dir / "archive"

    def room_sessions_dir(self, room_id: str, primary_room_id: str) -> Path:
        """Primary room keeps sessions/ directly (zero migration); extra rooms live under sessions/rooms/<slug>/."""
        if room_id == primary_room_id:
            return self.sessions_dir
        d = self.sessions_dir / "rooms" / room_slug(room_id)
        d.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
        return d

    @property
    def session_file(self) -> Path:
        return self.sessions_dir / "main.jsonl"

    @property
    def work_dir(self) -> Path:
        return self.root / "work" / "main"

    @property
    def home_dir(self) -> Path:
        return self.root / "home"

    @property
    def pi_agent_dir(self) -> Path:
        return self.home_dir / ".pi" / "agent"

    @property
    def lock_file(self) -> Path:
        return self.root / "lock"

    # --- setup -----------------------------------------------------------

    def ensure_layout(self, pi_uid: int | None = None, pi_gid: int | None = None) -> None:
        """Create directories and set ownership/permissions.

        Secrets-bearing dirs are root-only; Pi's dirs belong to the pi user.
        chmod/chown failures are tolerated (some network filesystems ignore
        them); the result is reported by !status via `permissions_ok`.
        """
        for d in (self.matrix_dir, self.e2ee_dir, self.sessions_dir, self.archive_dir):
            d.mkdir(parents=True, exist_ok=True)
            _try(os.chmod, d, 0o700)
        for d in (self.work_dir, self.home_dir, self.pi_agent_dir):
            d.mkdir(parents=True, exist_ok=True)
            if pi_uid is not None:
                _try(os.chown, d, pi_uid, pi_gid if pi_gid is not None else -1)
        # The intermediate dirs created by mkdir(parents=True) under home/.
        if pi_uid is not None:
            for d in (self.home_dir / ".pi", self.root / "work"):
                _try(os.chown, d, pi_uid, pi_gid if pi_gid is not None else -1)

    def permissions_ok(self) -> bool:
        try:
            dirs = [self.matrix_dir] + ([self.e2ee_dir] if self.e2ee_dir.exists() else [])
            return all((d.stat().st_mode & 0o077) == 0 for d in dirs)
        except FileNotFoundError:
            return False

    # --- matrix state ----------------------------------------------------

    def get_next_batch(self) -> str | None:
        return read_text(self.matrix_dir / "next_batch")

    def set_next_batch(self, token: str) -> None:
        atomic_write_text(self.matrix_dir / "next_batch", token + "\n")

    def get_handled_ids(self) -> list[str]:
        raw = read_text(self.matrix_dir / "handled_ids.json")
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return []
        return [x for x in data if isinstance(x, str)] if isinstance(data, list) else []

    def add_handled_id(self, event_id: str) -> None:
        ids = [i for i in self.get_handled_ids() if i != event_id]
        ids.append(event_id)
        ids = ids[-HANDLED_IDS_KEEP:]
        atomic_write_text(self.matrix_dir / "handled_ids.json", json.dumps(ids))

    def get_token(self) -> str | None:
        return read_text(self.matrix_dir / "token")

    def set_token(self, token: str) -> None:
        atomic_write_text(self.matrix_dir / "token", token + "\n")

    def get_device_id(self) -> str | None:
        return read_text(self.matrix_dir / "device_id")

    def set_device_id(self, device_id: str) -> None:
        atomic_write_text(self.matrix_dir / "device_id", device_id + "\n")

    # --- sessions --------------------------------------------------------

    def archive_session(self, now: float | None = None) -> Path | None:
        """Move main.jsonl into archive/. Returns the archive path, or None."""
        if not self.session_file.exists():
            return None
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now or time.time()))
        dst = self.archive_dir / f"main-{stamp}.jsonl"
        n = 1
        while dst.exists():
            dst = self.archive_dir / f"main-{stamp}-{n}.jsonl"
            n += 1
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        os.replace(self.session_file, dst)
        return dst


class LockBusy(Exception):
    def __init__(self, age_seconds: float, holder: str | None):
        super().__init__(f"lock held for {age_seconds:.0f}s by {holder}")
        self.age_seconds = age_seconds
        self.holder = holder


class RunLock:
    """A lock file on the volume. Max workers is 1, so this is belt and braces;
    it also protects against a stale worker still running after a timeout."""

    def __init__(self, path: Path, job_id: str, expiry: float = LOCK_EXPIRY_SECONDS):
        self.path = path
        self.job_id = job_id
        self.expiry = expiry
        self.held = False

    def acquire(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        raw = read_text(self.path)
        if raw:
            try:
                info = json.loads(raw)
                started = float(info.get("started", 0))
                holder = info.get("job")
            except (ValueError, AttributeError):
                started, holder = 0.0, None
            age = now - started
            if 0 <= age < self.expiry:
                raise LockBusy(age, holder)
        atomic_write_text(self.path, json.dumps({"started": now, "job": self.job_id}))
        self.held = True

    def release(self) -> None:
        if not self.held:
            return
        raw = read_text(self.path)
        try:
            mine = raw is not None and json.loads(raw).get("job") == self.job_id
        except (ValueError, AttributeError):
            mine = False
        if mine:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
        self.held = False

    def __enter__(self) -> "RunLock":
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()


def _try(fn, *args) -> None:
    try:
        fn(*args)
    except OSError:
        pass
