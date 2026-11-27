"""Encrypted mode, per job: a private /tmp copy of the crypto store.

    check_out()  newest good archive from matrix/e2ee/ -> root-only temp dir
    check_in()   temp dir -> matrix/e2ee/store.fkcs (rotating backups)
    cleanup()    remove the temp dir

The Bot checks in after every sync (so room keys received early in a job
survive the job being killed during a long Pi turn) and once more at the end,
including after errors. The temp dir is created by root with mode 0700, so
Pi, which runs as the `pi` user, can't read it.
"""

from __future__ import annotations

import os
import secrets
import shutil
import string
import tempfile
from pathlib import Path

from .crypto_store import CheckoutResult, CryptoStoreArchive
from .state import Volume

DEVICE_PREFIX = "FKPI"


def new_device_id() -> str:
    return DEVICE_PREFIX + "".join(secrets.choice(string.ascii_uppercase) for _ in range(8))


class E2EEJob:
    def __init__(self, volume: Volume, passphrase: str | None, tmp_root: str | None = None):
        self.archive = CryptoStoreArchive(volume.e2ee_dir, passphrase)
        self.sealed = bool(passphrase)
        self.dir = Path(tempfile.mkdtemp(prefix="fuchikoma-crypto-", dir=tmp_root))
        os.chmod(self.dir, 0o700)
        self.checkout: CheckoutResult | None = None

    def check_out(self) -> CheckoutResult:
        self.checkout = self.archive.checkout(self.dir)
        return self.checkout

    def has_store(self) -> bool:
        return any(self.dir.glob("*.db"))

    def discard_store(self) -> None:
        for p in self.dir.iterdir():
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()

    def check_in(self) -> None:
        # Never write an archive without a database: on the next job nio would
        # create a new Olm account for an existing device, which the server
        # rejects (it already holds that device's keys).
        if self.has_store():
            self.archive.checkin(self.dir)

    def cleanup(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    def status(self) -> dict:
        return {
            "store_source": self.checkout.source if self.checkout else None,
            "backups": self.archive.backup_count(),
            "sealed": self.sealed,
        }
