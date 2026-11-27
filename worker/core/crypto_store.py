"""The E2EE crypto store on the volume: one sealed archive plus rotating backups.

nio keeps its Olm/Megolm state in a SQLite database (plus a few sidecar
files, including the bot's cross-signing seeds) inside a directory. SQLite
must never be opened on the network volume, so each job:

    checkout:  matrix/e2ee/store.fkcs  -> unseal -> untar -> /tmp/<private dir>
    checkin:   /tmp/<private dir> -> sqlite backup API -> tar -> seal -> store.fkcs

The archive is written with a temp file plus os.replace, so the volume always
holds a whole archive. The first check-in of a job rotates the previous
archive into store.fkcs.bak.1..3; later check-ins in the same job overwrite
the primary only, so the backups are always copies from earlier jobs.

On checkout, a primary that can't be unsealed, untarred or passes
`PRAGMA integrity_check` is set aside as store.fkcs.corrupt and the newest
good backup is used instead.

Sealing: with MATRIX_CRYPTO_STORE_PASSPHRASE set, the archive is encrypted
with AES-256-GCM under a key derived by scrypt; without it the archive is
stored as-is (the directory is still root-only).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sqlite3
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .state import atomic_write_bytes

MAGIC_PLAIN = b"FKCS0\n"
MAGIC_SEALED = b"FKCS1\n"
BACKUPS = 3
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**15, 8, 1
SKIP_SUFFIXES = (".lock", "-journal", "-wal", "-shm")


class StoreError(Exception):
    pass


# --- sealing -------------------------------------------------------------


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    return hashlib.scrypt(
        passphrase.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32, maxmem=64 * 1024 * 1024
    )


def seal(data: bytes, passphrase: str | None) -> bytes:
    if not passphrase:
        return MAGIC_PLAIN + data
    from Crypto.Cipher import AES  # pycryptodome, a dependency of nio

    salt = os.urandom(16)
    cipher = AES.new(_derive_key(passphrase, salt), AES.MODE_GCM)
    cipher.update(MAGIC_SEALED)
    ct, tag = cipher.encrypt_and_digest(data)
    return MAGIC_SEALED + salt + cipher.nonce + tag + ct


def unseal(blob: bytes, passphrase: str | None) -> bytes:
    if blob.startswith(MAGIC_PLAIN):
        return blob[len(MAGIC_PLAIN) :]
    if not blob.startswith(MAGIC_SEALED):
        raise StoreError("not a crypto store archive")
    if not passphrase:
        raise StoreError("archive is encrypted but MATRIX_CRYPTO_STORE_PASSPHRASE is not set")
    from Crypto.Cipher import AES

    body = blob[len(MAGIC_SEALED) :]
    if len(body) < 16 + 16 + 16:
        raise StoreError("archive is truncated")
    salt, nonce, tag, ct = body[:16], body[16:32], body[32:48], body[48:]
    cipher = AES.new(_derive_key(passphrase, salt), AES.MODE_GCM, nonce=nonce)
    cipher.update(MAGIC_SEALED)
    try:
        return cipher.decrypt_and_verify(ct, tag)
    except ValueError as e:
        raise StoreError("archive failed authentication (wrong passphrase or corrupted)") from e


# --- packing -------------------------------------------------------------


def pack(store_dir: Path) -> bytes:
    """Tar the store directory. SQLite files are copied with the backup API so
    an open database is captured consistently."""
    buf = io.BytesIO()
    with tempfile.TemporaryDirectory(prefix="fkcs-pack-") as staging, tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for src in sorted(store_dir.iterdir()):
            if not src.is_file() or src.name.endswith(SKIP_SUFFIXES):
                continue
            if src.suffix == ".db":
                dst = Path(staging) / src.name
                with sqlite3.connect(src) as s, sqlite3.connect(dst) as d:
                    s.backup(d)
                s.close()
                d.close()
                tar.add(dst, arcname=src.name)
            else:
                tar.add(src, arcname=src.name)
    return buf.getvalue()


def unpack(data: bytes, dest: Path) -> list[str]:
    names = []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for m in tar.getmembers():
            if not m.isfile() or "/" in m.name or m.name.startswith("."):
                raise StoreError(f"unexpected archive member {m.name!r}")
        tar.extractall(dest, filter="data")
        names = [m.name for m in tar.getmembers()]
    for n in names:
        os.chmod(dest / n, 0o600)
    return names


def validate(dest: Path, names: list[str]) -> None:
    for n in names:
        p = dest / n
        if n.endswith(".db"):
            try:
                with sqlite3.connect(p) as conn:
                    row = conn.execute("PRAGMA integrity_check").fetchone()
                conn.close()
            except sqlite3.DatabaseError as e:
                raise StoreError(f"{n}: {e}") from e
            if not row or row[0] != "ok":
                raise StoreError(f"{n}: integrity check failed")
        elif n.endswith(".json"):
            try:
                json.loads(p.read_text(encoding="utf-8"))
            except (ValueError, UnicodeDecodeError) as e:
                raise StoreError(f"{n}: not valid JSON") from e


# --- the archive on the volume -------------------------------------------


@dataclass
class CheckoutResult:
    source: str | None  # "store.fkcs", "store.fkcs.bak.1", ... or None when nothing usable
    problems: list[str] = field(default_factory=list)  # one line per archive that was skipped


class CryptoStoreArchive:
    def __init__(self, directory: Path, passphrase: str | None):
        self.dir = directory
        self.passphrase = passphrase or None
        self._rotated = False

    @property
    def primary(self) -> Path:
        return self.dir / "store.fkcs"

    def backup(self, n: int) -> Path:
        return self.dir / f"store.fkcs.bak.{n}"

    @property
    def corrupt(self) -> Path:
        return self.dir / "store.fkcs.corrupt"

    def candidates(self) -> list[Path]:
        return [self.primary] + [self.backup(n) for n in range(1, BACKUPS + 1)]

    def backup_count(self) -> int:
        return sum(1 for n in range(1, BACKUPS + 1) if self.backup(n).exists())

    def checkout(self, dest: Path) -> CheckoutResult:
        """Unpack the newest usable archive into `dest` (which must be empty)."""
        problems: list[str] = []
        for cand in self.candidates():
            if not cand.exists():
                continue
            try:
                names = unpack(unseal(cand.read_bytes(), self.passphrase), dest)
                validate(dest, names)
            except (StoreError, tarfile.TarError, OSError, EOFError) as e:
                problems.append(f"{cand.name}: {e}")
                _empty_dir(dest)
                if cand == self.primary:
                    # Keep the bad primary for inspection; the next check-in
                    # writes a fresh one without rotating it into the backups.
                    os.replace(cand, self.corrupt)
                    self._rotated = True
                continue
            return CheckoutResult(cand.name, problems)
        return CheckoutResult(None, problems)

    def checkin(self, store_dir: Path) -> None:
        blob = seal(pack(store_dir), self.passphrase)
        self.dir.mkdir(parents=True, exist_ok=True)
        if not self._rotated:
            self._rotate()
            self._rotated = True
        atomic_write_bytes(self.primary, blob)

    def _rotate(self) -> None:
        if not self.primary.exists():
            return
        for n in range(BACKUPS, 1, -1):
            if self.backup(n - 1).exists():
                os.replace(self.backup(n - 1), self.backup(n))
        shutil.copyfile(self.primary, self.backup(1))
        os.chmod(self.backup(1), 0o600)


def _empty_dir(d: Path) -> None:
    for p in d.iterdir():
        if p.is_dir():
            shutil.rmtree(p)
        else:
            p.unlink()
