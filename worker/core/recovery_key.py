"""MATRIX_BOT_RECOVERY_KEY: the bot's cross-signing seeds in one string.

The bot's identity is a cross-signing master key and a self-signing key
(see mindroom-nio's nio/crypto/cross_signing.py). Their two 32-byte private
seeds are all that's needed to sign a new worker device after the crypto
store is lost, so the recovery key is exactly those seeds:

    bytes   = 0x01 (version) || master_seed (32) || self_signing_seed (32) || sha256(prev)[:4]
    string  = base32(bytes), no padding, in groups of 4 separated by spaces

This is fuchikoma's own format. It is NOT an Element "Security Key" and
can't be entered in Element. Whitespace and case are ignored on input.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

VERSION = 1
SEED_LEN = 32


class RecoveryKeyError(ValueError):
    pass


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii").rstrip("=")


def _unb64(data: str) -> bytes:
    return base64.b64decode(data + "=" * (-len(data) % 4))


@dataclass(frozen=True)
class RecoveryKey:
    master_seed: bytes
    self_signing_seed: bytes

    def __post_init__(self):
        if len(self.master_seed) != SEED_LEN or len(self.self_signing_seed) != SEED_LEN:
            raise RecoveryKeyError("seeds must be 32 bytes each")

    def __repr__(self) -> str:  # never show the seeds in logs or tracebacks
        return "RecoveryKey(<redacted>)"

    def encode(self) -> str:
        raw = bytes([VERSION]) + self.master_seed + self.self_signing_seed
        raw += hashlib.sha256(raw).digest()[:4]
        text = base64.b32encode(raw).decode("ascii").rstrip("=")
        return " ".join(text[i : i + 4] for i in range(0, len(text), 4))

    @classmethod
    def decode(cls, text: str) -> "RecoveryKey":
        compact = "".join(text.split()).upper()
        try:
            raw = base64.b32decode(compact + "=" * (-len(compact) % 8))
        except (ValueError, base64.binascii.Error) as e:
            raise RecoveryKeyError("recovery key is not valid base32") from e
        if len(raw) != 1 + 2 * SEED_LEN + 4:
            raise RecoveryKeyError("recovery key has the wrong length")
        if raw[0] != VERSION:
            raise RecoveryKeyError(f"unsupported recovery key version {raw[0]}")
        body, check = raw[:-4], raw[-4:]
        if hashlib.sha256(body).digest()[:4] != check:
            raise RecoveryKeyError("recovery key checksum mismatch (typo?)")
        return cls(body[1 : 1 + SEED_LEN], body[1 + SEED_LEN :])

    # --- nio's cross-signing sidecar ---------------------------------------

    def sidecar_payload(self, user_id: str) -> dict:
        """The sidecar nio reads, for an identity already uploaded to the server."""
        return {
            "user_id": user_id,
            "master_seed": _b64(self.master_seed),
            "self_signing_seed": _b64(self.self_signing_seed),
            "uploaded": True,
            "signed_devices": [],
        }

    def matches_sidecar(self, path: Path) -> bool:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return _unb64(data["master_seed"]) == self.master_seed and _unb64(data["self_signing_seed"]) == self.self_signing_seed
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def public_keys(self) -> tuple[str, str]:
        """(master, self-signing) public keys, unpadded base64, as the server lists them."""
        from nio.crypto.cross_signing import _public_key_b64

        return _public_key_b64(self.master_seed), _public_key_b64(self.self_signing_seed)
