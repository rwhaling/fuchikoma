"""One Serverless job: catch up on the Matrix room and answer each new message.

    lock -> pick token -> (ensure pusher) -> sync -> per message:
        !new / !status handled locally, anything else is one Pi turn
    -> save handled_ids per message -> save next_batch after the batch
    -> re-sync up to MAX_RESYNC times -> unlock

With MATRIX_E2EE=1 the same loop runs against an encrypted room: the crypto
store is checked out of matrix/e2ee/ into a private temp dir first, the
Matrix device is a separate one (matrix/e2ee/device_id), and sync/send go
through adapters.matrix_e2ee (see core/e2ee.py).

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
    PlainTransport,
    Unauthorized,
    pusher_body,
)

from . import commands
from .chat_runner import (
    ChatError,
    ChatState,
    format_chat_reply,
    list_assets,
    load_character,
    load_chat_history,
    load_preset,
    resolve_asset_name,
    run_chat_turn,
    save_chat_history,
)
from .formatting import markdown_to_html
from .images import ImageBroker, ImageSettings, ImageSocket, RunpodEndpoint, UsageLedger, status_line
from .pi_runner import PiConfig, PiResult, _lookup_user, format_reply, install_agents_md, run_turn
from .recovery_key import RecoveryKey, RecoveryKeyError
from .state import LockBusy, RunLock, Volume

SECRET_ENV_NAMES = (
    "MATRIX_ACCESS_TOKEN",
    "MATRIX_BOT_PASSWORD",
    "OPENROUTER_API_KEY",
    "PUSH_SECRET",
    "RUNPOD_KEY",
    "MATRIX_BOT_RECOVERY_KEY",
    "MATRIX_CRYPTO_STORE_PASSPHRASE",
    "IMAGE_RUNPOD_KEY",
)

REQUIRED_ENV = ("MATRIX_ROOM_ID", "MATRIX_HUMAN_USERS", "MATRIX_BOT_USER")
REQUIRED_E2EE_ENV = ("MATRIX_BOT_RECOVERY_KEY", "MATRIX_BOT_PASSWORD")

UNDECRYPTABLE_NOTICE = "⚠️ I couldn't decrypt one of your messages. Please send it again."


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


class ConfigError(Exception):
    pass


TEMPLATE_AGENTS_MD = Path(__file__).resolve().parent.parent / "templates" / "AGENTS.md"


@dataclass
class Settings:
    homeserver: str = "https://matrix-client.matrix.org"
    room_id: str = ""
    extra_room_ids: tuple[str, ...] = ()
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
    e2ee: bool = False
    recovery_key: RecoveryKey | None = None
    images: ImageSettings | None = None  # None: image generation is off
    pi: PiConfig = field(default_factory=PiConfig)

    @classmethod
    def from_env(cls, env: dict[str, str]) -> "Settings":
        """Identity settings have no defaults: they live only in the
        deployment's environment (Runpod endpoint env, or .env.local)."""
        missing = [n for n in REQUIRED_ENV if not env.get(n, "").strip()]
        if missing:
            raise ConfigError(f"missing required setting(s): {', '.join(missing)}")
        humans = tuple(u.strip() for u in env["MATRIX_HUMAN_USERS"].split(",") if u.strip())
        e2ee = _truthy(env.get("MATRIX_E2EE"))
        recovery = None
        if e2ee:
            missing = [n for n in REQUIRED_E2EE_ENV if not env.get(n, "").strip()]
            if missing:
                raise ConfigError(f"MATRIX_E2EE is on but missing: {', '.join(missing)}")
            try:
                recovery = RecoveryKey.decode(env["MATRIX_BOT_RECOVERY_KEY"])
            except RecoveryKeyError as e:
                raise ConfigError(f"MATRIX_BOT_RECOVERY_KEY: {e}") from None
        try:
            images = ImageSettings.from_env(env)
        except ValueError as e:
            raise ConfigError(f"image settings: {e}") from None
        if images is not None and images.outputs_dir is not None and e2ee:
            if not env.get("MATRIX_CRYPTO_STORE_PASSPHRASE", "").strip():
                raise ConfigError(
                    "MATRIX_CRYPTO_STORE_PASSPHRASE is required when IMAGE_OUTPUTS_DIR is set with MATRIX_E2EE=1"
                )
        primary_room = env["MATRIX_ROOM_ID"].strip()
        extra_rooms = tuple(
            dict.fromkeys(
                r.strip()
                for r in env.get("MATRIX_ROOM_IDS", "").split(",")
                if r.strip() and r.strip() != primary_room
            )
        )
        return cls(
            homeserver=env.get("MATRIX_HOMESERVER", cls.homeserver),
            room_id=primary_room,
            extra_room_ids=extra_rooms,
            human_users=humans,
            bot_user=env["MATRIX_BOT_USER"].strip(),
            device_id=env.get("MATRIX_DEVICE_ID", cls.device_id),
            device_display_name=env.get("MATRIX_DEVICE_DISPLAY_NAME", cls.device_display_name),
            volume_root=Path(env.get("VOLUME_ROOT", "/runpod-volume")),
            first_run_window=float(env.get("FIRST_RUN_WINDOW_SECONDS", 600)),
            max_resync=int(env.get("MAX_RESYNC", 3)),
            relay_push_url=env.get("RELAY_PUSH_URL") or None,
            e2ee=e2ee,
            recovery_key=recovery,
            images=images,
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
        e2ee_client_factory: Callable[..., object] | None = None,
        tmp_root: str | None = None,
        image_endpoint_factory: Callable[[ImageSettings], object] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        chat_turn: Callable[[Volume, str, ChatState], PiResult] | None = None,
    ):
        self.s = settings
        self.env = env
        self.volume = Volume(settings.volume_root)
        self.now = now
        self.job_id = job_id
        self.scrub = Scrubber(env)
        self.client = client or MatrixClient(settings.homeserver, None)
        # Per-turn additions to Pi's env (only the image socket path; see
        # pi_runner.TURN_ENV_ALLOWED). Injected pi_turn fakes can read it too.
        self.turn_env: dict[str, str] = {}
        self.pi_turn = pi_turn or (
            lambda vol, prompt, session_file=None: run_turn(
                vol, prompt, self.s.pi, self.env, turn_env=self.turn_env, session_file=session_file
            )
        )
        self.chat_turn = chat_turn or (
            lambda vol, prompt, st, history_path=None: run_chat_turn(
                vol, prompt, st, self.s.pi.model, self.env.get("OPENROUTER_API_KEY", ""), history_path=history_path
            )
        )
        self.stats = {"handled": 0, "pi_turns": 0, "syncs": 0, "errors": []}
        # Plain mode keeps token/device/next_batch in matrix/; encrypted mode
        # uses its own device and keeps them in matrix/e2ee/.
        self.auth = self.volume.auth(e2ee=settings.e2ee)
        self.transport = None
        self.e2ee_job = None
        self.e2ee_client_factory = e2ee_client_factory
        self.tmp_root = tmp_root
        self.image_endpoint_factory = image_endpoint_factory
        self.sleep = sleep  # paced image posting; injectable for tests
        self.image_ledger = UsageLedger(self.volume.matrix_dir / "image_usage.json", now)

    # --- auth ------------------------------------------------------------

    def pick_token(self) -> None:
        token = self.auth.get_token()
        if not token and not self.s.e2ee:
            # MATRIX_ACCESS_TOKEN belongs to the plain device; encrypted mode
            # always logs in its own device with the password.
            token = self.env.get("MATRIX_ACCESS_TOKEN")
        self.client.token = token
        self.scrub.add(token)
        if not token:
            self.relogin()

    def relogin(self) -> None:
        password = self.env.get("MATRIX_BOT_PASSWORD")
        if not password:
            raise Unauthorized(401, "M_UNKNOWN_TOKEN", "token rejected and MATRIX_BOT_PASSWORD is not set")
        if self.s.e2ee:
            from .e2ee import new_device_id

            device_id = self.auth.get_device_id() or new_device_id()
            display = f"{self.s.device_display_name} (e2ee)"
        else:
            device_id = self.auth.get_device_id() or self.s.device_id
            display = self.s.device_display_name
        log(f"logging in with password (device {device_id})")
        data = self.client.login_password(self.s.bot_user, password, device_id, display)
        self.auth.set_token(data["access_token"])
        self.auth.set_device_id(data.get("device_id", device_id))
        self.scrub.add(data["access_token"])
        if self.transport is not None:
            self.transport.set_token(data["access_token"])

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
            if self.s.e2ee:
                self._open_e2ee()
            else:
                self.pick_token()
                self.transport = PlainTransport(self.client, self.s.room_id, extra_room_ids=self.s.extra_room_ids)
            self.ensure_pusher()
            self._sync_rounds()
            return {"status": "ok", "reason": reason, **self.stats}
        finally:
            self._close_transport()
            lock.release()

    # --- encrypted mode --------------------------------------------------

    def _open_e2ee(self) -> None:
        from .e2ee import E2EEJob

        job = E2EEJob(self.volume, self.env.get("MATRIX_CRYPTO_STORE_PASSPHRASE"), tmp_root=self.tmp_root)
        self.e2ee_job = job
        res = job.check_out()
        for problem in res.problems:
            log(f"crypto store: skipped {problem}")
        if res.source is None or not self.auth.get_device_id():
            # No usable store: this device's keys are gone. The server still
            # holds its old public keys and won't accept new ones for the same
            # device id, so start a new device (password login; cross-signed
            # from MATRIX_BOT_RECOVERY_KEY on the first sync).
            if self.auth.get_device_id():
                log("crypto store lost; starting a new device")
                self.stats["new_device"] = True
            self.auth.forget_device()
            job.discard_store()
        elif res.source != "store.fkcs":
            log(f"crypto store restored from {res.source}")
            self.stats["store_restored_from"] = res.source
        self.pick_token()
        factory = self.e2ee_client_factory or _default_e2ee_client
        factory_kwargs = dict(
            homeserver=self.s.homeserver,
            user_id=self.s.bot_user,
            device_id=self.auth.get_device_id(),
            access_token=self.client.token,
            store_dir=job.dir,
            room_id=self.s.room_id,
            human_users=self.s.human_users,
            recovery=self.s.recovery_key,
        )
        if self.s.extra_room_ids:
            factory_kwargs["extra_room_ids"] = self.s.extra_room_ids
        self.transport = factory(**factory_kwargs)
        self.transport.open()

    def _flush_store(self) -> None:
        if self.e2ee_job is not None:
            self.e2ee_job.check_in()

    def _close_transport(self) -> None:
        try:
            if self.transport is not None:
                try:
                    self.transport.close()
                except Exception as e:  # never lose the store over a close error
                    log(f"transport close failed: {type(e).__name__}")
            if self.e2ee_job is not None:
                try:
                    self.e2ee_job.check_in()
                finally:
                    self.e2ee_job.cleanup()
        finally:
            self.transport = None
            self.e2ee_job = None

    # --- main loop (continued) -------------------------------------------

    def _sync_rounds(self) -> None:
        for round_no in range(1 + self.s.max_resync):
            since = self.auth.get_next_batch()
            batch = self.call(self.transport.sync, since)
            self.stats["syncs"] += 1
            # Persist room keys received by this sync before any long Pi turn.
            self._flush_store()
            if batch.limited:
                log("timeline was limited; older messages in the gap are skipped")
            first_run = since is None
            todo = self._select(batch.events, first_run)
            for ev in todo:
                self._handle(ev)
                self.volume.add_handled_id(ev["event_id"])
                self.stats["handled"] += 1
            # Whole batch handled: now it is safe to advance.
            if batch.next_batch:
                self.auth.set_next_batch(batch.next_batch)
            if not todo:
                break

    def _select(self, events: list[dict], first_run: bool) -> list[dict]:
        handled = set(self.volume.get_handled_ids())
        cutoff_ms = (self.now() - self.s.first_run_window) * 1000
        out = []
        for ev in events:
            if ev.get("sender") not in self.s.human_users:
                continue
            if ev.get("event_id") in handled:
                continue
            if first_run and ev.get("origin_server_ts", 0) < cutoff_ms:
                continue
            if ev.get("fuchikoma_undecryptable"):
                out.append(ev)  # answered with a "please resend" notice
                continue
            content = ev.get("content") or {}
            if ev.get("type") != "m.room.message":
                continue
            if content.get("msgtype") != "m.text" or not isinstance(content.get("body"), str):
                continue
            if (content.get("m.relates_to") or {}).get("rel_type") == "m.replace":
                continue  # edits; the MVP ignores them
            out.append(ev)
        return out

    def _handle(self, ev: dict) -> None:
        event_id = ev["event_id"]
        room_id = ev.get("room_id") or self.s.room_id
        if ev.get("fuchikoma_undecryptable"):
            log(f"could not decrypt {event_id}")
            self.stats.setdefault("undecryptable", 0)
            self.stats["undecryptable"] += 1
            self.reply(event_id, UNDECRYPTABLE_NOTICE, room_id=room_id)
            return
        body = ev["content"]["body"]
        cmd = commands.parse(body)
        if cmd:
            self._handle_command(event_id, cmd, room_id)
            return

        chat_state = self._load_chat_state(room_id)
        if chat_state.mode == "chat":
            log(f"chat turn for {event_id} in {room_id} ({len(body)} chars)")
            self.stats["chat_turns"] = self.stats.get("chat_turns", 0) + 1
            hist_path = self._chat_history_path(room_id)
            with Typing(lambda on: self.call(self.client.typing, room_id, self.s.bot_user, on), self.s.typing_refresh):
                result = self._run_chat(body, chat_state, hist_path)
            if not result.ok:
                self.stats["errors"].append({"event_id": event_id, "exit": result.exit_code, "timed_out": result.timed_out})
            self.reply(event_id, format_chat_reply(result), room_id=room_id)
            return

        log(f"pi turn for {event_id} in {room_id} ({len(body)} chars)")
        self.stats["pi_turns"] += 1
        session_file = self._pi_session_path(room_id)
        broker = self._image_broker()
        with Typing(lambda on: self.call(self.client.typing, room_id, self.s.bot_user, on), self.s.typing_refresh):
            if broker is None:
                result = self._run_pi(body, session_file)
            else:
                pi_ids = _lookup_user(self.s.pi.run_as) if self.s.pi.run_as else None
                with ImageSocket(broker, pi_ids, tmp_root=self.tmp_root) as sock:
                    self.turn_env = sock.env
                    try:
                        result = self._run_pi(body, session_file)
                    finally:
                        self.turn_env = {}
        if not result.ok:
            self.stats["errors"].append({"event_id": event_id, "exit": result.exit_code, "timed_out": result.timed_out})
        text = format_reply(result, self.s.pi.timeout)
        if broker is not None and broker.summary():
            text = f"{text}\n\n{broker.summary()}"
            self.stats["image_jobs"] = self.stats.get("image_jobs", 0) + broker.turn_jobs
        self.reply(event_id, text, room_id=room_id)
        if broker is not None:
            self._post_images(event_id, broker, room_id=room_id)

    def _run_pi(self, body: str, session_file: Path) -> PiResult:
        try:
            return self.pi_turn(self.volume, body, session_file=session_file)
        except TypeError:
            return self.pi_turn(self.volume, body)

    def _run_chat(self, body: str, state: ChatState, history_path: Path) -> PiResult:
        try:
            return self.chat_turn(self.volume, body, state, history_path=history_path)
        except TypeError:
            return self.chat_turn(self.volume, body, state)

    # --- images ----------------------------------------------------------

    def _image_broker(self) -> ImageBroker | None:
        settings = self.s.images
        if settings is None:
            return None
        factory = self.image_endpoint_factory or _default_image_endpoint
        prefix = "fk-" + time.strftime("%Y%m%dT%H%M%S", time.gmtime(self.now()))
        return ImageBroker(settings, factory(settings), self.image_ledger, prefix)

    def _post_images(self, event_id: str, broker: ImageBroker, room_id: str | None = None) -> None:
        """Images go out after the text reply, each as its own m.image, waiting
        `delay_before` between them when Pi asked for paced posting (the GPU
        worker is already done by then; only this CPU job waits). A failed
        upload gets a short notice instead of failing the job: a retried job
        would run Pi (and the GPU) again."""
        target_room = room_id or self.s.room_id
        for i, img in enumerate(broker.to_post):
            if i and img.delay_before > 0:
                self.sleep(img.delay_before)
            try:
                self.call(self.transport.send_image, target_room, img.data, img.mime, img.name, f"{event_id}-img{i}")
                self.stats["images_posted"] = self.stats.get("images_posted", 0) + 1
            except MatrixError as e:
                log(f"image post failed: {e.status} {e.errcode}")
                self.reply(f"{event_id}-imgerr{i}", f"⚠️ Couldn't post {img.name}: {self.scrub(str(e))[:200]}", room_id=target_room)

    # --- chat mode & commands --------------------------------------------

    def _all_rooms(self) -> tuple[str, ...]:
        return (self.s.room_id, *self.s.extra_room_ids)

    def _room_dir(self, room_id: str | None = None) -> Path:
        rid = room_id or self.s.room_id
        return self.volume.room_sessions_dir(rid, self.s.room_id)

    def _pi_session_path(self, room_id: str | None = None) -> Path:
        return self._room_dir(room_id) / "main.jsonl"

    def _chat_state_path(self, room_id: str | None = None) -> Path:
        return self._room_dir(room_id) / "chat_state.json"

    def _chat_history_path(self, room_id: str | None = None) -> Path:
        return self._room_dir(room_id) / "chat.jsonl"

    def _load_chat_state(self, room_id: str | None = None) -> ChatState:
        rid = room_id or self.s.room_id
        path = self._chat_state_path(rid)
        if not path.exists():
            # Primary room defaults to Pi coding-agent mode; secondary rooms default to chat mode.
            return ChatState(mode="pi" if rid == self.s.room_id else "chat")
        return ChatState.load(path)

    def _archive_room_file(self, src: Path, prefix: str, room_id: str) -> Path | None:
        if not src.exists() or src.stat().st_size == 0:
            return None
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self.now()))
        arch_dir = self._room_dir(room_id) / "archive"
        arch_dir.mkdir(parents=True, exist_ok=True)
        dst = arch_dir / f"{prefix}-{stamp}.jsonl"
        n = 2
        while dst.exists():
            dst = arch_dir / f"{prefix}-{stamp}-{n}.jsonl"
            n += 1
        os.replace(src, dst)
        return dst

    def _archive_chat_history(self, room_id: str | None = None) -> Path | None:
        rid = room_id or self.s.room_id
        return self._archive_room_file(self._chat_history_path(rid), "chat", rid)

    def _rooms_summary(self) -> str:
        lines = ["🏠 Configured rooms"]
        for i, rid in enumerate(self._all_rooms(), 1):
            st = self._load_chat_state(rid)
            role = "primary" if rid == self.s.room_id else "extra"
            if st.mode == "chat":
                n_msg = len(load_chat_history(self._chat_history_path(rid)))
                lines.append(f"{i}. `{rid}` ({role}) — chat | preset: `{st.preset or 'none'}` | char: `{st.character or 'none'}` | {n_msg} msgs")
            else:
                lines.append(f"{i}. `{rid}` ({role}) — pi")
        return "\n".join(lines)

    def _handle_command(self, event_id: str, cmd: commands.Command, room_id: str | None = None) -> None:
        rid = room_id or self.s.room_id
        st = self._load_chat_state(rid)
        if cmd.name == "status":
            self.reply(event_id, self.status_text(rid), room_id=rid)
            return
        if cmd.name == "rooms":
            self.reply(event_id, self._rooms_summary(), room_id=rid)
            return
        if cmd.name == "new":
            if st.mode == "chat":
                archived = self._archive_chat_history(rid)
                msg = f"🆕 New chat session started. Archived previous as {archived.name}." if archived else "🆕 New chat session started."
                if st.character:
                    try:
                        char = load_character(self.volume.work_dir / "characters", st.character, boundary=self.volume.work_dir)
                        if char.first_mes:
                            greeting = char.first_mes.replace("{{char}}", char.name).replace("{{user}}", st.user_name)
                            save_chat_history(self._chat_history_path(rid), [{"role": "assistant", "content": greeting}])
                            msg = f"{msg}\n\n{greeting}"
                    except ChatError:
                        pass
                self.reply(event_id, msg, room_id=rid)
            else:
                archived = (
                    self.volume.archive_session(self.now())
                    if rid == self.s.room_id
                    else self._archive_room_file(self._pi_session_path(rid), "main", rid)
                )
                msg = f"🆕 New session started. Archived previous as {archived.name}." if archived else "🆕 New session started (there was no previous session)."
                self.reply(event_id, msg, room_id=rid)
            return
        if cmd.name == "mode":
            arg = cmd.args.strip().lower()
            if not arg:
                self.reply(event_id, f"Current mode: `{st.mode}` (use `!mode pi` or `!mode chat`).", room_id=rid)
                return
            if arg not in ("pi", "chat"):
                self.reply(event_id, "Usage: `!mode pi` or `!mode chat`.", room_id=rid)
                return
            st.mode = arg
            st.save(self._chat_state_path(rid))
            if arg == "chat":
                detail = f"preset={st.preset or 'none'}, char={st.character or 'none'}, model={st.model or self.s.pi.model or 'unset'}"
                self.reply(event_id, f"💬 Switched to **chat** mode ({detail}). Presets live in `presets/`, characters in `characters/`.", room_id=rid)
            else:
                self.reply(event_id, "🛠 Switched to **pi** coding-agent mode.", room_id=rid)
            return
        if cmd.name == "preset":
            presets_dir = self.volume.work_dir / "presets"
            if not cmd.args:
                avail = list_assets(presets_dir, (".json",), boundary=self.volume.work_dir)
                listing = "\n".join(f"{i}. `{n}`" for i, n in enumerate(avail, 1)) if avail else "(none in presets/)"
                self.reply(event_id, f"Active preset: `{st.preset or 'none'}`\n{listing}", room_id=rid)
                return
            if cmd.args.lower() in ("clear", "none", "off"):
                st.preset = None
                st.save(self._chat_state_path(rid))
                self.reply(event_id, "Cleared active preset.", room_id=rid)
                return
            try:
                resolved = resolve_asset_name(presets_dir, cmd.args, (".json",), boundary=self.volume.work_dir)
                p = load_preset(presets_dir, resolved, boundary=self.volume.work_dir)
            except ChatError as e:
                self.reply(event_id, f"⚠️ {e}", room_id=rid)
                return
            st.preset = p.name
            st.save(self._chat_state_path(rid))
            self.reply(event_id, f"✅ Active preset set to `{p.name}`" + (f" (model: `{p.model}`)" if p.model else "") + ".", room_id=rid)
            return
        if cmd.name == "char":
            chars_dir = self.volume.work_dir / "characters"
            if not cmd.args:
                avail = list_assets(chars_dir, (".json", ".png"), boundary=self.volume.work_dir)
                listing = "\n".join(f"{i}. `{n}`" for i, n in enumerate(avail, 1)) if avail else "(none in characters/)"
                self.reply(event_id, f"Active character: `{st.character or 'none'}`\n{listing}", room_id=rid)
                return
            if cmd.args.lower() in ("clear", "none", "off"):
                st.character = None
                st.save(self._chat_state_path(rid))
                self.reply(event_id, "Cleared active character.", room_id=rid)
                return
            try:
                resolved = resolve_asset_name(
                    chars_dir, cmd.args, (".json", ".png"), check_char_name=True, boundary=self.volume.work_dir
                )
                c = load_character(chars_dir, resolved, boundary=self.volume.work_dir)
            except ChatError as e:
                self.reply(event_id, f"⚠️ {e}", room_id=rid)
                return
            st.character = resolved
            st.save(self._chat_state_path(rid))
            self.reply(event_id, f"✅ Active character set to **{c.name}** (`{st.character}`).", room_id=rid)
            return
        if cmd.name == "model":
            if not cmd.args:
                eff = st.model or self.s.pi.model or "(unset)"
                self.reply(event_id, f"Chat model override: `{st.model or 'none'}` (effective: `{eff}`).", room_id=rid)
                return
            if cmd.args.lower() in ("clear", "none", "default"):
                st.model = None
                st.save(self._chat_state_path(rid))
                self.reply(event_id, f"Cleared chat model override (back to `{self.s.pi.model or 'unset'}`).", room_id=rid)
                return
            st.model = cmd.args.strip()
            st.save(self._chat_state_path(rid))
            self.reply(event_id, f"✅ Chat model override set to `{st.model}`.", room_id=rid)
            return
        if cmd.name == "undo":
            if st.mode != "chat":
                self.reply(event_id, "`!undo` is only available in chat mode (`!mode chat`).", room_id=rid)
                return
            hist_path = self._chat_history_path(rid)
            hist = load_chat_history(hist_path)
            if not hist:
                self.reply(event_id, "Nothing to undo.", room_id=rid)
                return
            if hist[-1]["role"] == "assistant":
                hist.pop()
            if hist and hist[-1]["role"] == "user":
                hist.pop()
            save_chat_history(hist_path, hist)
            self.reply(event_id, f"↩️ Removed the last turn ({len(hist)} messages left).", room_id=rid)
            return
        if cmd.name == "regen":
            if st.mode != "chat":
                self.reply(event_id, "`!regen` is only available in chat mode (`!mode chat`).", room_id=rid)
                return
            hist_path = self._chat_history_path(rid)
            orig_hist = load_chat_history(hist_path)
            hist = list(orig_hist)
            if hist and hist[-1]["role"] == "assistant":
                hist.pop()
            if not hist or hist[-1]["role"] != "user":
                self.reply(event_id, "No previous user message to regenerate.", room_id=rid)
                return
            last_user = hist.pop()["content"]
            save_chat_history(hist_path, hist)
            with Typing(lambda on: self.call(self.client.typing, rid, self.s.bot_user, on), self.s.typing_refresh):
                result = self._run_chat(last_user, st, hist_path)
            if not result.ok:
                # Restore original history so a transient error never drops the user's last message.
                save_chat_history(hist_path, orig_hist)
                self.stats["errors"].append({"event_id": event_id, "exit": result.exit_code, "timed_out": result.timed_out})
            self.reply(event_id, format_chat_reply(result), room_id=rid)
            return

    def reply(self, event_id: str, text: str, room_id: str | None = None) -> None:
        target_room = room_id or self.s.room_id
        parts = commands.split_message(self.scrub(text), self.s.reply_limit)
        for i, part in enumerate(parts):
            if len(parts) > 1:
                part = f"{part}\n\n({i + 1}/{len(parts)})"
            html_body = markdown_to_html(part)
            self.call(self.transport.send_notice, target_room, part, f"{event_id}-{i}", html_body)

    def status_text(self, room_id: str | None = None) -> str:
        rid = room_id or self.s.room_id
        v = self.volume
        lines = ["📟 fuchikoma status"]
        if len(self._all_rooms()) > 1:
            lines.append(f"• rooms: {len(self._all_rooms())} configured (this room: {rid})")
        sess_file = self._pi_session_path(rid)
        if sess_file.exists():
            st_stat = sess_file.stat()
            with open(sess_file, "rb") as f:
                entries = sum(1 for _ in f)
            age = self.now() - st_stat.st_mtime
            lines.append(f"• session: main.jsonl, {entries} entries, {st_stat.st_size / 1024:.0f} KiB, last turn {_ago(age)}")
        else:
            lines.append("• session: none yet (next message starts one)")
        arch_dir = self._room_dir(rid) / "archive"
        archived = len(list(arch_dir.glob("*.jsonl"))) if arch_dir.exists() else 0
        lines.append(f"• archived sessions: {archived}")
        st = self._load_chat_state(rid)
        if st.mode == "chat":
            lines.append(f"• mode: chat (preset: {st.preset or 'none'}, char: {st.character or 'none'}, model: {st.model or self.s.pi.model or 'unset'})")
        else:
            lines.append("• mode: pi")
        lines.append(f"• model: {self.s.pi.model_ref if self.s.pi.model else '(PI_MODEL not set)'}")
        lines.append(f"• pi: {self.env.get('PI_VERSION', 'unknown')}, runs as {self.s.pi.run_as or 'current user'}")
        try:
            du = shutil.disk_usage(v.root)
            lines.append(f"• volume: {du.used / 1e9:.1f} GB used of {du.total / 1e9:.1f} GB")
        except OSError:
            pass
        lines.append(f"• secrets dir private: {'yes' if v.permissions_ok() else 'NO'}")
        lines.append(self._e2ee_status_line())
        lines.append(status_line(self.s.images, self.image_ledger))
        lines.append(f"• handled ids remembered: {len(v.get_handled_ids())}")
        worker = self.env.get("RUNPOD_POD_ID", "local")
        lines.append(f"• worker: {worker}, job {self.job_id}, image {self.env.get('IMAGE_REVISION', 'dev')}")
        return "\n".join(lines)


    def _e2ee_status_line(self) -> str:
        if not self.s.e2ee:
            return "• e2ee: off"
        info = self.transport.info() if self.transport is not None else {}
        job = self.e2ee_job.status() if self.e2ee_job is not None else {}
        signed = {"already_signed": "yes", "device_signed": "yes", "uploaded_and_signed": "yes"}.get(
            info.get("cross_signing", ""), f"NO ({info.get('cross_signing', 'unknown')})"
        )
        source = job.get("store_source") or "new"
        return (
            f"• e2ee: on, device {info.get('device_id', '?')}, cross-signed: {signed}, "
            f"store: {source} ({job.get('backups', 0)} backups, "
            f"{'encrypted at rest' if job.get('sealed') else 'not encrypted at rest'})"
        )


def _default_image_endpoint(settings: ImageSettings) -> RunpodEndpoint:
    return RunpodEndpoint(settings.endpoint_id, settings.api_key, timeout=settings.job_timeout, poll=settings.poll_interval)


def _default_e2ee_client(**kwargs):
    from adapters.matrix_e2ee import EncryptedRoomClient

    return EncryptedRoomClient(**kwargs)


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
