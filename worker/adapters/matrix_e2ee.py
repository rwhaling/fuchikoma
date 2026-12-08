"""Encrypted-room adapter: mindroom-nio (vodozemac) behind a small sync API.

The rest of the worker is synchronous and talks to Matrix through two calls,
`sync(since)` and `send_notice(...)`. This module provides the same two calls
for an encrypted room. nio is asyncio-based, so it runs on its own event loop
in a background thread; the typing indicator (another thread) and the main
thread can both submit work to it.

What a sync does here:
  1. /sync with full_state (so nio learns the room's members and that it is
     encrypted), restricted to the configured room.
  2. Key maintenance: upload device/one-time keys, query and claim keys, send
     queued to-device messages (room keys for the owner's devices).
  3. Accept an invite to the configured room, but only from a human user.
  4. Cross-sign this device with the bot's self-signing key (once per device).
  5. Decrypt timeline events. If some can't be decrypted, wait briefly for
     late room keys with one more sync and try again; anything still
     undecryptable is returned with `fuchikoma_undecryptable: True`.

Sending refuses outright unless nio knows the room is encrypted, so the bot
never answers in plain text inside an encrypted room.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import threading
from pathlib import Path
from typing import Any

from nio import (
    AsyncClient,
    AsyncClientConfig,
    ErrorResponse,
    MegolmEvent,
)
from nio.crypto.cross_signing import cross_signing_sidecar_path
from nio.exceptions import EncryptionError, LocalProtocolError

from .matrix_plain import MatrixError, SyncBatch, Unauthorized, image_info

log = logging.getLogger("fuchikoma.e2ee")

UNAUTHORIZED_CODES = {"M_UNKNOWN_TOKEN", "M_MISSING_TOKEN"}


class E2EEError(MatrixError):
    def __init__(self, message: str):
        super().__init__(0, "FK_E2EE", message)


def e2ee_sync_filter(room_id: str | tuple[str, ...] | list[str], limit: int = 50) -> dict[str, Any]:
    """Only the configured room(s), but every event type: decryption needs
    m.room.encrypted in the timeline and membership/encryption state."""
    rooms = [room_id] if isinstance(room_id, str) else list(room_id)
    return {
        "room": {
            "rooms": rooms,
            "timeline": {"limit": limit},
            "ephemeral": {"types": []},
            "account_data": {"types": []},
        },
        "presence": {"types": []},
        "account_data": {"types": []},
    }


def _raise_for(resp: Any, what: str) -> None:
    if isinstance(resp, ErrorResponse):
        code = resp.status_code or "M_UNKNOWN"
        if code in UNAUTHORIZED_CODES:
            raise Unauthorized(401, code, f"{what}: {resp.message}")
        raise MatrixError(0, code, f"{what}: {resp.message}")


class LoopThread:
    """An asyncio loop on a daemon thread; `run` blocks until a coroutine finishes."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="nio-loop", daemon=True)
        self.thread.start()

    def run(self, coro, timeout: float | None = None):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=5)
        if not self.thread.is_alive():
            self.loop.close()


class EncryptedRoomClient:
    def __init__(
        self,
        homeserver: str,
        user_id: str,
        device_id: str,
        access_token: str,
        store_dir: Path,
        room_id: str,
        human_users: tuple[str, ...],
        recovery=None,  # core.recovery_key.RecoveryKey
        key_wait_ms: int = 3000,
        timeline_limit: int = 50,
        request_timeout: float = 60.0,
        extra_room_ids: tuple[str, ...] = (),
    ):
        self.homeserver = homeserver
        self.user_id = user_id
        self.device_id = device_id
        self.token = access_token
        self.store_dir = store_dir
        self.room_id = room_id
        self.room_ids = (room_id, *(r for r in extra_room_ids if r and r != room_id))
        self.human_users = human_users
        self.recovery = recovery
        self.key_wait_ms = key_wait_ms
        self.filter = e2ee_sync_filter(self.room_ids, timeline_limit)
        self.request_timeout = request_timeout
        self.loop: LoopThread | None = None
        self.client: AsyncClient | None = None
        self.cross_signing = "not checked"
        self.joined_now = False

    # --- lifecycle -------------------------------------------------------

    def open(self) -> None:
        self._prepare_identity()
        self.loop = LoopThread()
        self.loop.run(self._open())

    async def _open(self) -> None:
        cfg = AsyncClientConfig(encryption_enabled=True, store_sync_tokens=False, request_timeout=self.request_timeout)
        self.client = AsyncClient(self.homeserver, self.user_id, self.device_id, store_path=str(self.store_dir), config=cfg)
        self.client.restore_login(self.user_id, self.device_id, self.token)

    def _prepare_identity(self) -> None:
        """Make the store's cross-signing sidecar match MATRIX_BOT_RECOVERY_KEY.

        The recovery key is the source of truth: a missing sidecar (new or lost
        store) or one from an older identity is rewritten from it, marked as
        already uploaded so the worker only signs its device and never needs
        to upload (or rotate) the bot's cross-signing keys itself.
        """
        if self.recovery is None:
            return
        path = cross_signing_sidecar_path(str(self.store_dir), self.user_id)
        if path.exists() and self.recovery.matches_sidecar(path):
            return
        if path.exists():
            log.warning("store identity differs from MATRIX_BOT_RECOVERY_KEY; using the recovery key")
        path.write_text(json.dumps(self.recovery.sidecar_payload(self.user_id)), encoding="utf-8")
        path.chmod(0o600)

    def set_token(self, token: str) -> None:
        self.token = token
        if self.client is not None:
            self.client.access_token = token

    def close(self) -> None:
        if self.loop is None:
            return
        try:
            if self.client is not None:
                self.loop.run(self._close(), timeout=30)
        finally:
            self.loop.stop()
            self.loop = None

    async def _close(self) -> None:
        assert self.client is not None
        await self.client.close()
        db = getattr(self.client.store, "database", None)
        if db is not None and not db.is_closed():
            db.close()

    # --- sync ------------------------------------------------------------

    def sync(self, since: str | None) -> SyncBatch:
        assert self.loop is not None
        return self.loop.run(self._sync(since))

    async def _maintain(self) -> None:
        c = self.client
        assert c is not None
        if c.should_upload_keys:
            _raise_for(await c.keys_upload(), "keys upload")
        if c.should_query_keys:
            _raise_for(await c.keys_query(), "keys query")
        if c.should_claim_keys:
            _raise_for(await c.keys_claim(c.get_users_for_key_claiming()), "keys claim")
        for r in await c.send_to_device_messages():
            _raise_for(r, "to-device")

    async def _sync_once(self, since: str | None, timeout_ms: int = 0):
        c = self.client
        assert c is not None
        resp = await c.sync(timeout=timeout_ms, sync_filter=self.filter, since=since, full_state=True)
        _raise_for(resp, "sync")
        await self._maintain()
        return resp

    def _invited_by_human(self, resp, room_id: str) -> bool:
        info = resp.rooms.invite.get(room_id)
        if info is None:
            return False
        for ev in info.invite_state:
            if (
                getattr(ev, "state_key", None) == self.user_id
                and getattr(ev, "membership", None) == "invite"
                and getattr(ev, "sender", None) in self.human_users
            ):
                return True
        return False

    async def _ensure_cross_signed(self) -> None:
        c = self.client
        assert c is not None
        if self.recovery is None:
            self.cross_signing = "no recovery key"
            return
        try:
            self.cross_signing = await c.ensure_cross_signing()
        except LocalProtocolError as e:
            # Most likely the server's cross-signing keys don't match the
            # recovery key (re-run the bootstrap). Keep answering: the owner
            # sees "cross-signed: NO" in !status.
            self.cross_signing = "failed"
            log.warning("cross-signing failed: %s", str(e)[:200])

    async def _sync(self, since: str | None) -> SyncBatch:
        c = self.client
        assert c is not None
        resp = await self._sync_once(since)
        joined_any = False
        for rid in self.room_ids:
            if rid not in resp.rooms.join and self._invited_by_human(resp, rid):
                _raise_for(await c.join(rid), "join")
                joined_any = True
        if joined_any:
            self.joined_now = True
            resp = await self._sync_once(resp.next_batch)
        if self.cross_signing == "not checked":
            await self._ensure_cross_signed()

        items, limited = self._timeline(resp)
        next_batch = resp.next_batch
        if any(isinstance(ev, MegolmEvent) for _, ev in items):
            # Room keys can trail the message by a moment: give them one more
            # (long-polling) sync before giving up on those events.
            extra = await self._sync_once(next_batch, self.key_wait_ms)
            more, more_limited = self._timeline(extra)
            items += more
            limited = limited or more_limited
            next_batch = extra.next_batch
            items = [(rid, self._retry_decrypt(ev)) for rid, ev in items]
        return SyncBatch([self._as_dict(ev, rid) for rid, ev in items], next_batch, limited)

    def _timeline(self, resp) -> tuple[list[tuple[str, object]], bool]:
        out: list[tuple[str, object]] = []
        limited = False
        for rid in self.room_ids:
            room = resp.rooms.join.get(rid)
            if room is None:
                continue
            for ev in room.timeline.events:
                out.append((rid, ev))
            limited = limited or bool(room.timeline.limited)
        out.sort(key=lambda pair: getattr(pair[1], "server_timestamp", 0))
        return out, limited

    def _retry_decrypt(self, item):
        if not isinstance(item, MegolmEvent):
            return item
        try:
            return self.client.decrypt_event(item)
        except (EncryptionError, LocalProtocolError):
            return item

    @staticmethod
    def _as_dict(item, room_id: str | None = None) -> dict:
        if isinstance(item, MegolmEvent):
            d = {
                "type": "m.room.encrypted",
                "event_id": item.event_id,
                "sender": item.sender,
                "origin_server_ts": item.server_timestamp,
                "content": {},
                "fuchikoma_undecryptable": True,
            }
            if room_id:
                d["room_id"] = room_id
            return d
        source = dict(getattr(item, "source", {}) or {})
        source["fuchikoma_decrypted"] = bool(getattr(item, "decrypted", False))
        if room_id:
            source.setdefault("room_id", room_id)
        return source

    # --- send ------------------------------------------------------------

    def send_notice(
        self, room_id: str, body: str, txn_id: str | None = None, formatted_body: str | None = None
    ) -> str:
        assert self.loop is not None
        return self.loop.run(self._send_notice(room_id, body, txn_id, formatted_body))

    async def _send_notice(
        self, room_id: str, body: str, txn_id: str | None, formatted_body: str | None = None
    ) -> str:
        content: dict = {"msgtype": "m.notice", "body": body}
        if formatted_body:
            content["format"] = "org.matrix.custom.html"
            content["formatted_body"] = formatted_body
        return await self._send_encrypted(room_id, content, txn_id)

    def _require_encrypted(self, room_id: str) -> None:
        room = self.client.rooms.get(room_id) if self.client else None
        if room is None or not room.encrypted:
            raise E2EEError(f"refusing to send: {room_id} is not known to be an encrypted room")

    async def _send_encrypted(self, room_id: str, content: dict, txn_id: str | None) -> str:
        c = self.client
        assert c is not None
        self._require_encrypted(room_id)
        resp = await c.room_send(room_id, "m.room.message", content, tx_id=txn_id, ignore_unverified_devices=True)
        _raise_for(resp, "send")
        await self._maintain()
        return getattr(resp, "event_id", "")

    def send_image(self, room_id: str, data: bytes, mime: str, filename: str, txn_id: str | None = None) -> str:
        assert self.loop is not None
        return self.loop.run(self._send_image(room_id, data, mime, filename, txn_id))

    async def _send_image(self, room_id: str, data: bytes, mime: str, filename: str, txn_id: str | None) -> str:
        """Encrypt the image, upload the ciphertext, and send an m.image whose
        `file` carries the key: the homeserver only ever stores ciphertext."""
        c = self.client
        assert c is not None
        # Check before uploading anything, so no media is stored for a room
        # we'd then refuse to post to.
        self._require_encrypted(room_id)
        resp, keys = await c.upload(
            lambda *_: io.BytesIO(data), content_type=mime, filename=filename, encrypt=True, filesize=len(data)
        )
        _raise_for(resp, "upload")
        if not keys or not getattr(resp, "content_uri", None):
            raise E2EEError("encrypted upload returned no key or content URI")
        content = {
            "msgtype": "m.image",
            "body": filename,
            "file": {**keys, "url": resp.content_uri},
            "info": image_info(data, mime),
        }
        return await self._send_encrypted(room_id, content, txn_id)

    # --- status ----------------------------------------------------------

    def info(self) -> dict:
        return {"device_id": self.device_id, "cross_signing": self.cross_signing}
