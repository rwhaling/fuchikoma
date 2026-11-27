"""A tiny Matrix client-server API client for an unencrypted room.

Only what the MVP needs: sync, send m.notice, typing, password login,
pusher get/set. Retries 429 up to 3 times using retry_after_ms; raises
Unauthorized on 401 so the caller can re-login.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import quote

import requests

RETRIES_429 = 3
PUSHER_APP_ID = "fuchikoma.relay"
PUSHER_KEY = "fuchikoma-relay-1"


class MatrixError(Exception):
    def __init__(self, status: int, errcode: str | None, message: str):
        super().__init__(f"{status} {errcode}: {message}")
        self.status = status
        self.errcode = errcode


class Unauthorized(MatrixError):
    pass


def q(value: str) -> str:
    """Percent-encode a path segment (room IDs start with '!', user IDs with '@')."""
    return quote(value, safe="")


def sync_filter(room_id: str, limit: int = 50) -> dict[str, Any]:
    return {
        "room": {
            "rooms": [room_id],
            "timeline": {"types": ["m.room.message"], "limit": limit},
            "state": {"types": []},
            "ephemeral": {"types": []},
            "account_data": {"types": []},
        },
        "presence": {"types": []},
        "account_data": {"types": []},
    }


class MatrixClient:
    def __init__(
        self,
        homeserver: str,
        access_token: str | None,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        timeout: float = 30.0,
    ):
        self.base = homeserver.rstrip("/")
        self.token = access_token
        self.http = session or requests.Session()
        self.sleep = sleep
        self.timeout = timeout

    # --- plumbing --------------------------------------------------------

    def _request(self, method: str, path: str, *, params=None, body=None, auth=True) -> dict:
        url = f"{self.base}/_matrix/client/v3{path}"
        headers = {}
        if auth:
            if not self.token:
                raise Unauthorized(401, "M_MISSING_TOKEN", "no access token")
            headers["Authorization"] = f"Bearer {self.token}"
        for attempt in range(RETRIES_429 + 1):
            resp = self.http.request(
                method,
                url,
                params=params,
                json=body,
                headers=headers,
                timeout=self.timeout,
            )
            if resp.status_code == 429 and attempt < RETRIES_429:
                self.sleep(_retry_after_seconds(resp))
                continue
            break
        data = _json(resp)
        if resp.status_code == 401:
            raise Unauthorized(401, data.get("errcode"), data.get("error", "unauthorized"))
        if resp.status_code >= 400:
            raise MatrixError(resp.status_code, data.get("errcode"), data.get("error", resp.text[:200]))
        return data

    # --- endpoints -------------------------------------------------------

    def whoami(self) -> dict:
        return self._request("GET", "/account/whoami")

    def login_password(self, user: str, password: str, device_id: str | None, display_name: str) -> dict:
        body: dict[str, Any] = {
            "type": "m.login.password",
            "identifier": {"type": "m.id.user", "user": user},
            "password": password,
            "initial_device_display_name": display_name,
        }
        if device_id:
            body["device_id"] = device_id
        data = self._request("POST", "/login", body=body, auth=False)
        self.token = data["access_token"]
        return data

    def sync(self, since: str | None, filter_obj: dict, timeout_ms: int = 0) -> dict:
        params = {"filter": json.dumps(filter_obj, separators=(",", ":")), "timeout": str(timeout_ms)}
        if since:
            params["since"] = since
        return self._request("GET", "/sync", params=params)

    def send_notice(self, room_id: str, body: str, txn_id: str | None = None) -> str:
        txn = q(txn_id or uuid.uuid4().hex)
        content = {"msgtype": "m.notice", "body": body}
        data = self._request("PUT", f"/rooms/{q(room_id)}/send/m.room.message/{txn}", body=content)
        return data.get("event_id", "")

    def typing(self, room_id: str, user_id: str, typing: bool, timeout_ms: int = 60000) -> None:
        body: dict[str, Any] = {"typing": typing}
        if typing:
            body["timeout"] = timeout_ms
        self._request("PUT", f"/rooms/{q(room_id)}/typing/{q(user_id)}", body=body)

    def get_pushers(self) -> list[dict]:
        return self._request("GET", "/pushers").get("pushers", [])

    def set_pusher(self, pusher: dict) -> None:
        self._request("POST", "/pushers/set", body=pusher)


def pusher_body(url: str, secret: str, pushkey: str = PUSHER_KEY, app_id: str = PUSHER_APP_ID) -> dict:
    return {
        "kind": "http",
        "app_id": app_id,
        "pushkey": pushkey,
        "app_display_name": "Pi relay",
        "device_display_name": "runpod",
        "lang": "en",
        "data": {"url": url, "format": "event_id_only", "secret": secret},
    }


@dataclass
class SyncBatch:
    """One sync's worth of timeline events for the configured room."""

    events: list[dict]
    next_batch: str | None
    limited: bool


class PlainTransport:
    """The unencrypted room: sync and send go straight through MatrixClient.

    The encrypted adapter (matrix_e2ee.EncryptedRoomClient) has the same
    methods, so the Bot doesn't care which one it has.
    """

    def __init__(self, client: MatrixClient, room_id: str):
        self.client = client
        self.room_id = room_id
        self.filter = sync_filter(room_id)

    def open(self) -> None:
        pass

    def sync(self, since: str | None) -> SyncBatch:
        resp = self.client.sync(since, self.filter, 0)
        events, limited = room_messages(resp, self.room_id)
        return SyncBatch(events, resp.get("next_batch"), limited)

    def send_notice(self, room_id: str, body: str, txn_id: str | None = None) -> str:
        return self.client.send_notice(room_id, body, txn_id)

    def set_token(self, token: str) -> None:
        pass  # shares the MatrixClient, whose token the Bot updates

    def close(self) -> None:
        pass

    def info(self) -> dict:
        return {}


def room_messages(sync_response: dict, room_id: str) -> tuple[list[dict], bool]:
    """Timeline events for one room from a sync response, plus the `limited` flag."""
    room = sync_response.get("rooms", {}).get("join", {}).get(room_id)
    if not room:
        return [], False
    timeline = room.get("timeline", {})
    return list(timeline.get("events", [])), bool(timeline.get("limited"))


def _retry_after_seconds(resp) -> float:
    data = _json(resp)
    ms = data.get("retry_after_ms")
    if ms is None:
        header = resp.headers.get("Retry-After") if hasattr(resp, "headers") else None
        try:
            return max(0.5, float(header)) if header else 2.0
        except ValueError:
            return 2.0
    return max(0.1, min(float(ms) / 1000.0, 60.0))


def _json(resp) -> dict:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}
