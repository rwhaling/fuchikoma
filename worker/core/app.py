"""One Serverless job: catch up on the Matrix room and answer each new message.

    lock -> pick token -> (ensure pusher) -> sync -> per message:
        !new / !status handled locally, anything else is one Pi turn
    -> save handled_ids per message -> save next_batch after the batch
    -> re-sync up to MAX_RESYNC times -> unlock

The sync position is saved only after a whole batch is handled, so a crash
mid-batch re-delivers the unhandled messages next time; handled_ids stops
the ones already answered from being answered twice.
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from adapters.matrix_plain import (
    MatrixClient,
    MatrixError,
    Unauthorized,
    pusher_body,
    room_messages,
    sync_filter,
)

from . import commands
from .pi_runner import PiConfig, PiResult, _lookup_user, format_reply, install_agents_md, run_turn
from .state import LockBusy, RunLock, Volume

SECRET_ENV_NAMES = (
    "MATRIX_ACCESS_TOKEN",
    "MATRIX_BOT_PASSWORD",
    "OPENROUTER_API_KEY",
    "PUSH_SECRET",
    "RUNPOD_KEY",
    "MATRIX_BOT_RECOVERY_KEY",
    "MATRIX_CRYPTO_STORE_PASSPHRASE",
)

REQUIRED_ENV = ("MATRIX_ROOM_ID", "MATRIX_HUMAN_USERS", "MATRIX_BOT_USER")


class ConfigError(Exception):
    pass


TEMPLATE_AGENTS_MD = Path(__file__).resolve().parent.parent / "templates" / "AGENTS.md"


@dataclass
class Settings:
    homeserver: str = "https://matrix-client.matrix.org"
    room_id: str = ""
    human_users: tuple[str, ...] = ()
    bot_user: str = ""
    device_id: str = "pi-runpod-worker"
    device_display_name: str = "pi-runpod-worker"
    volume_root: Path = Path("/runpod-volume")
    first_run_window: float = 600.0
    max_resync: int = 3
    typing_refresh: float = 45.0
    reply_limit: int = 16000
    relay_push_url: str | None = None
    pi: PiConfig = field(default_factory=PiConfig)

    @classmethod
    def from_env(cls, env: dict[str, str]) -> "Settings":
        """Identity settings have no defaults: they live only in the
        deployment's environment (Runpod endpoint env, or .env.local)."""
        missing = [n for n in REQUIRED_ENV if not env.get(n, "").strip()]
        if missing:
            raise ConfigError(f"missing required setting(s): {', '.join(missing)}")
        humans = tuple(u.strip() for u in env["MATRIX_HUMAN_USERS"].split(",") if u.strip())
        return cls(
            homeserver=env.get("MATRIX_HOMESERVER", cls.homeserver),
            room_id=env["MATRIX_ROOM_ID"].strip(),
            human_users=humans,
            bot_user=env["MATRIX_BOT_USER"].strip(),
            device_id=env.get("MATRIX_DEVICE_ID", cls.device_id),
            device_display_name=env.get("MATRIX_DEVICE_ID", cls.device_display_name),
            volume_root=Path(env.get("VOLUME_ROOT", "/runpod-volume")),
            first_run_window=float(env.get("FIRST_RUN_WINDOW_SECONDS", 600)),
            max_resync=int(env.get("MAX_RESYNC", 3)),
            relay_push_url=env.get("RELAY_PUSH_URL") or None,
            pi=PiConfig.from_env(env),
        )


def log(msg: str) -> None:
    print(f"[fuchikoma] {msg}", flush=True)


class Scrubber:
    """Removes secret values from anything posted to the room or logged."""

    def __init__(self, env: dict[str, str]):
        self.values = {env[n] for n in SECRET_ENV_NAMES if len(env.get(n, "")) >= 8}

    def add(self, value: str | None) -> None:
        if value and len(value) >= 8:
            self.values.add(value)

    def __call__(self, text: str) -> str:
        for v in sorted(self.values, key=len, reverse=True):
            text = text.replace(v, "[redacted]")
        return text


class Typing:
    """Keeps the typing indicator alive while Pi works."""

    def __init__(self, notify: Callable[[bool], None], refresh: float):
        self.notify = notify
        self.refresh = refresh
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.notify(True)
            except Exception as e:  # typing is cosmetic; never fail the turn
                log(f"typing failed: {type(e).__name__}")
            self.stop_event.wait(self.refresh)

    def __enter__(self) -> "Typing":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop_event.set()
        self.thread.join(timeout=5)
        try:
            self.notify(False)
        except Exception:
            pass


class Bot:
    def __init__(
        self,
        settings: Settings,
        env: dict[str, str],
        client: MatrixClient | None = None,
        pi_turn: Callable[[Volume, str], PiResult] | None = None,
        now: Callable[[], float] = time.time,
        job_id: str = "local",
    ):
        self.s = settings
        self.env = env
        self.volume = Volume(settings.volume_root)
        self.now = now
        self.job_id = job_id
        self.scrub = Scrubber(env)
        self.client = client or MatrixClient(settings.homeserver, None)
        self.pi_turn = pi_turn or (lambda vol, prompt: run_turn(vol, prompt, self.s.pi, self.env))
        self.stats = {"handled": 0, "pi_turns": 0, "syncs": 0, "errors": []}

    # --- auth ------------------------------------------------------------

    def pick_token(self) -> None:
        token = self.volume.get_token() or self.env.get("MATRIX_ACCESS_TOKEN")
        self.client.token = token
        self.scrub.add(token)
        if not token:
            self.relogin()

    def relogin(self) -> None:
        password = self.env.get("MATRIX_BOT_PASSWORD")
        if not password:
            raise Unauthorized(401, "M_UNKNOWN_TOKEN", "token rejected and MATRIX_BOT_PASSWORD is not set")
        device_id = self.volume.get_device_id() or self.s.device_id
        log(f"logging in with password (device {device_id})")
        data = self.client.login_password(self.s.bot_user, password, device_id, self.s.device_display_name)
        self.volume.set_token(data["access_token"])
        self.volume.set_device_id(data.get("device_id", device_id))
        self.scrub.add(data["access_token"])

    def call(self, fn: Callable, *args, **kwargs):
        """Run a Matrix call, re-logging in once on 401."""
        try:
            return fn(*args, **kwargs)
        except Unauthorized:
            self.relogin()
            return fn(*args, **kwargs)

    # --- pusher ----------------------------------------------------------

    def ensure_pusher(self) -> None:
        url, secret = self.s.relay_push_url, self.env.get("PUSH_SECRET")
        if not url or not secret:
            return
        wanted = pusher_body(url, secret)
        try:
            for p in self.call(self.client.get_pushers):
                if (
                    p.get("pushkey") == wanted["pushkey"]
                    and p.get("app_id") == wanted["app_id"]
                    and p.get("data", {}).get("url") == url
                ):
                    return
            self.call(self.client.set_pusher, wanted)
            log("registered HTTP pusher")
        except MatrixError as e:
            log(f"ensure_pusher failed: {e.status} {e.errcode}")

    # --- main loop -------------------------------------------------------

    def run(self, reason: str = "push") -> dict:
        pi_ids = _lookup_user(self.s.pi.run_as) if self.s.pi.run_as else None
        self.volume.ensure_layout(*(pi_ids or (None, None)))
        lock = RunLock(self.volume.lock_file, self.job_id)
        try:
            lock.acquire(now=self.now())
        except LockBusy as e:
            log(f"busy: {e}")
            return {"status": "busy", "lock_age_seconds": round(e.age_seconds)}
        try:
            install_agents_md(self.volume, TEMPLATE_AGENTS_MD, pi_ids)
            self.pick_token()
            self.ensure_pusher()
            self._sync_rounds()
            return {"status": "ok", "reason": reason, **self.stats}
        finally:
            lock.release()

    def _sync_rounds(self) -> None:
        filt = sync_filter(self.s.room_id)
        for round_no in range(1 + self.s.max_resync):
            since = self.volume.get_next_batch()
            resp = self.call(self.client.sync, since, filt, 0)
            self.stats["syncs"] += 1
            events, limited = room_messages(resp, self.s.room_id)
            if limited:
                log("timeline was limited; older messages in the gap are skipped")
            first_run = since is None
            todo = self._select(events, first_run)
            for ev in todo:
                self._handle(ev)
                self.volume.add_handled_id(ev["event_id"])
                self.stats["handled"] += 1
            # Whole batch handled: now it is safe to advance.
            if resp.get("next_batch"):
                self.volume.set_next_batch(resp["next_batch"])
            if not todo:
                break

    def _select(self, events: list[dict], first_run: bool) -> list[dict]:
        handled = set(self.volume.get_handled_ids())
        cutoff_ms = (self.now() - self.s.first_run_window) * 1000
        out = []
        for ev in events:
            content = ev.get("content") or {}
            if ev.get("type") != "m.room.message":
                continue
            if ev.get("sender") not in self.s.human_users:
                continue
            if content.get("msgtype") != "m.text" or not isinstance(content.get("body"), str):
                continue
            if (content.get("m.relates_to") or {}).get("rel_type") == "m.replace":
                continue  # edits; the MVP ignores them
            if ev.get("event_id") in handled:
                continue
            if first_run and ev.get("origin_server_ts", 0) < cutoff_ms:
                continue
            out.append(ev)
        return out

    def _handle(self, ev: dict) -> None:
        body = ev["content"]["body"]
        event_id = ev["event_id"]
        cmd = commands.parse(body)
        if cmd and cmd.name == "new":
            archived = self.volume.archive_session(self.now())
            msg = f"🆕 New session started. Archived previous as {archived.name}." if archived else "🆕 New session started (there was no previous session)."
            self.reply(event_id, msg)
            return
        if cmd and cmd.name == "status":
            self.reply(event_id, self.status_text())
            return

        log(f"pi turn for {event_id} ({len(body)} chars)")
        self.stats["pi_turns"] += 1
        with Typing(lambda on: self.call(self.client.typing, self.s.room_id, self.s.bot_user, on), self.s.typing_refresh):
            result = self.pi_turn(self.volume, body)
        if not result.ok:
            self.stats["errors"].append({"event_id": event_id, "exit": result.exit_code, "timed_out": result.timed_out})
        self.reply(event_id, format_reply(result, self.s.pi.timeout))

    def reply(self, event_id: str, text: str) -> None:
        parts = commands.split_message(self.scrub(text), self.s.reply_limit)
        for i, part in enumerate(parts):
            if len(parts) > 1:
                part = f"{part}\n\n({i + 1}/{len(parts)})"
            self.call(self.client.send_notice, self.s.room_id, part, f"{event_id}-{i}")

    def status_text(self) -> str:
        v = self.volume
        lines = ["📟 fuchikoma status"]
        if v.session_file.exists():
            st = v.session_file.stat()
            with open(v.session_file, "rb") as f:
                entries = sum(1 for _ in f)
            age = self.now() - st.st_mtime
            lines.append(f"• session: main.jsonl, {entries} entries, {st.st_size / 1024:.0f} KiB, last turn {_ago(age)}")
        else:
            lines.append("• session: none yet (next message starts one)")
        archived = len(list(v.archive_dir.glob("*.jsonl"))) if v.archive_dir.exists() else 0
        lines.append(f"• archived sessions: {archived}")
        lines.append(f"• model: {self.s.pi.model_ref if self.s.pi.model else '(PI_MODEL not set)'}")
        lines.append(f"• pi: {self.env.get('PI_VERSION', 'unknown')}, runs as {self.s.pi.run_as or 'current user'}")
        try:
            du = shutil.disk_usage(v.root)
            lines.append(f"• volume: {du.used / 1e9:.1f} GB used of {du.total / 1e9:.1f} GB")
        except OSError:
            pass
        lines.append(f"• secrets dir private: {'yes' if v.permissions_ok() else 'NO'}")
        lines.append(f"• handled ids remembered: {len(v.get_handled_ids())}")
        worker = self.env.get("RUNPOD_POD_ID", "local")
        lines.append(f"• worker: {worker}, job {self.job_id}, image {self.env.get('IMAGE_REVISION', 'dev')}")
        return "\n".join(lines)


def _ago(seconds: float) -> str:
    seconds = max(0, seconds)
    if seconds < 90:
        return f"{seconds:.0f}s ago"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min ago"
    if seconds < 172800:
        return f"{seconds / 3600:.1f} h ago"
    return f"{seconds / 86400:.1f} days ago"


def run_job(job: dict, env: dict[str, str] | None = None) -> dict:
    env = dict(os.environ if env is None else env)
    job_input = job.get("input") or {}
    reason = str(job_input.get("reason", "push"))
    try:
        settings = Settings.from_env(env)
    except ConfigError as e:
        log(f"config error: {e}")
        return {"status": "error", "error": str(e)}
    bot = Bot(settings, env, job_id=str(job.get("id", "local")))
    try:
        return bot.run(reason)
    except MatrixError as e:
        log(f"matrix error: {e.status} {e.errcode}")
        return {"status": "error", "error": bot.scrub(str(e))}
