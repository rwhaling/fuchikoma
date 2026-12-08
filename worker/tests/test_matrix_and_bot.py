import json
import time

import pytest

from adapters.matrix_plain import MatrixClient, MatrixError, Unauthorized, room_messages, sync_filter
from core.app import Bot, Settings
from core.pi_runner import PiConfig, PiResult

ROOM = "!room:example.org"
HUMAN = "@alice:example.org"
BOT = "@bot:example.org"


# --- HTTP-level client tests ------------------------------------------------


class FakeResp:
    def __init__(self, status, data, headers=None):
        self.status_code = status
        self._data = data
        self.headers = headers or {}
        self.text = json.dumps(data)

    def json(self):
        return self._data


class FakeHTTP:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        return self.responses.pop(0)


def test_retries_429_then_succeeds():
    http = FakeHTTP([FakeResp(429, {"retry_after_ms": 1500}), FakeResp(200, {"event_id": "$x"})])
    slept = []
    c = MatrixClient("https://hs/", "tok", session=http, sleep=slept.append)
    assert c.send_notice(ROOM, "hi", "txn1") == "$x"
    assert slept == [1.5]
    method, url, kw = http.calls[0]
    assert method == "PUT"
    assert url == "https://hs/_matrix/client/v3/rooms/%21room%3Aexample.org/send/m.room.message/txn1"
    assert kw["json"] == {"msgtype": "m.notice", "body": "hi"}
    assert kw["headers"]["Authorization"] == "Bearer tok"


def test_gives_up_after_three_429():
    http = FakeHTTP([FakeResp(429, {"retry_after_ms": 1})] * 4)
    c = MatrixClient("https://hs", "tok", session=http, sleep=lambda s: None)
    with pytest.raises(MatrixError) as e:
        c.whoami()
    assert e.value.status == 429 and len(http.calls) == 4


def test_401_raises_unauthorized():
    http = FakeHTTP([FakeResp(401, {"errcode": "M_UNKNOWN_TOKEN", "error": "nope"})])
    c = MatrixClient("https://hs", "tok", session=http)
    with pytest.raises(Unauthorized):
        c.whoami()


def test_sync_params_and_room_messages():
    http = FakeHTTP([FakeResp(200, {"next_batch": "n1"})])
    c = MatrixClient("https://hs", "tok", session=http)
    c.sync("s0", sync_filter(ROOM), 0)
    params = http.calls[0][2]["params"]
    assert params["since"] == "s0" and params["timeout"] == "0"
    assert json.loads(params["filter"])["room"]["rooms"] == [ROOM]
    resp = {"rooms": {"join": {ROOM: {"timeline": {"events": [{"event_id": "$1"}], "limited": True}}}}}
    assert room_messages(resp, ROOM) == ([{"event_id": "$1"}], True)
    assert room_messages({}, ROOM) == ([], False)


# --- Bot flow tests with an in-memory homeserver ----------------------------


class FakeMatrix:
    """Just enough homeserver: a timeline, sync tokens, sends, typing, login."""

    def __init__(self):
        self.timeline = []  # list of events
        self.sent = []
        self.formatted_sent = []  # (room, body, txn)
        self.txns = set()
        self.typing_calls = []
        self.token = None
        self.valid_tokens = {"good"}
        self.logins = []
        self.pushers = []
        self.fail_send_on = None
        self.uploads = []  # (bytes, content_type, filename)
        self.messages = []  # (room, content, txn) for non-notice messages
        self.fail_upload = False

    def add(self, body, sender=HUMAN, ts=None, msgtype="m.text", **extra):
        eid = f"$e{len(self.timeline)}"
        ev = {
            "type": "m.room.message",
            "event_id": eid,
            "sender": sender,
            "origin_server_ts": int((ts if ts is not None else time.time()) * 1000),
            "content": {"msgtype": msgtype, "body": body, **extra},
        }
        self.timeline.append(ev)
        return eid

    def _auth(self):
        if self.token not in self.valid_tokens:
            raise Unauthorized(401, "M_UNKNOWN_TOKEN", "bad token")

    def sync(self, since, filt, timeout_ms=0):
        self._auth()
        start = int(since) if since else 0
        events = self.timeline[start:] if since else self.timeline[-50:]
        return {
            "next_batch": str(len(self.timeline)),
            "rooms": {"join": {ROOM: {"timeline": {"events": list(events), "limited": False}}}},
        }

    def send_notice(self, room, body, txn_id=None, formatted_body=None):
        self._auth()
        if self.fail_send_on and self.fail_send_on in body:
            raise MatrixError(500, "M_UNKNOWN", "boom")
        if txn_id in self.txns:
            return "$dup"
        self.txns.add(txn_id)
        self.sent.append((room, body, txn_id))
        if formatted_body is not None:
            self.formatted_sent.append((room, body, formatted_body, txn_id))
        return f"$sent{len(self.sent)}"

    def send_message(self, room, content, txn_id=None):
        self._auth()
        if txn_id in self.txns:
            return "$dup"
        self.txns.add(txn_id)
        self.messages.append((room, content, txn_id))
        return f"$msg{len(self.messages)}"

    def upload(self, data, content_type, filename):
        self._auth()
        if self.fail_upload:
            raise MatrixError(413, "M_TOO_LARGE", "upload too large")
        self.uploads.append((data, content_type, filename))
        return f"mxc://example.org/media{len(self.uploads)}"

    def typing(self, room, user, typing, timeout_ms=60000):
        self._auth()
        self.typing_calls.append(typing)

    def login_password(self, user, password, device_id, display_name):
        self.logins.append((user, device_id))
        if password != "pw-correct-horse":
            raise MatrixError(403, "M_FORBIDDEN", "bad password")
        self.token = "fresh"
        self.valid_tokens.add("fresh")
        return {"access_token": "fresh", "device_id": device_id}

    def get_pushers(self):
        self._auth()
        return list(self.pushers)

    def set_pusher(self, p):
        self._auth()
        self.pushers.append(p)


def make_bot(tmp_path, fake, env=None, pi_turn=None, **settings):
    env = {"MATRIX_ACCESS_TOKEN": "good", **(env or {})}
    s = Settings(
        room_id=ROOM,
        human_users=(HUMAN,),
        bot_user=BOT,
        volume_root=tmp_path / "vol",
        typing_refresh=0.01,
        pi=PiConfig(model="x/y", run_as=None),
        **settings,
    )
    prompts = []

    def default_turn(vol, prompt):
        prompts.append(prompt)
        # Simulate a message arriving while Pi works on the first one.
        if prompt == "first" and not any(e["content"]["body"] == "during" for e in fake.timeline):
            fake.add("during")
        return PiResult(True, f"echo: {prompt}", 0, "", False, 0.1)

    bot = Bot(s, env, client=fake, pi_turn=pi_turn or default_turn)
    return bot, prompts


def test_first_run_only_answers_recent_messages(tmp_path):
    fake = FakeMatrix()
    fake.add("ancient", ts=time.time() - 3600)
    fake.add("first")
    bot, prompts = make_bot(tmp_path, fake)
    result = bot.run()
    assert result["status"] == "ok"
    # "during" arrived mid-turn and was picked up by the re-sync.
    assert prompts == ["first", "during"]
    assert [b for _, b, _ in fake.sent] == ["echo: first", "echo: during"]
    assert bot.volume.get_next_batch() == str(len(fake.timeline))
    assert True in fake.typing_calls and fake.typing_calls[-1] is False


def test_ignores_bot_own_messages_other_types_and_edits(tmp_path):
    fake = FakeMatrix()
    fake.add("from bot", sender=BOT)
    fake.add("an image", msgtype="m.image")
    fake.add("* edit", **{"m.relates_to": {"rel_type": "m.replace", "event_id": "$x"}})
    fake.add("real one")
    bot, prompts = make_bot(tmp_path, fake)
    bot.run()
    assert prompts == ["real one"]


def test_second_run_is_idempotent(tmp_path):
    fake = FakeMatrix()
    fake.add("hello")
    bot, prompts = make_bot(tmp_path, fake)
    bot.run()
    bot2, prompts2 = make_bot(tmp_path, fake)
    bot2.run()
    assert prompts == ["hello"] and prompts2 == []
    assert len(fake.sent) == 1


def test_crash_mid_batch_redelivers_only_unhandled(tmp_path):
    fake = FakeMatrix()
    bot, _ = make_bot(tmp_path, fake)
    bot.run()  # initialise next_batch with an empty room
    fake.add("one")
    fake.add("two")
    fake.fail_send_on = "echo: two"
    bot, prompts = make_bot(tmp_path, fake)
    with pytest.raises(MatrixError):
        bot.run()
    assert prompts == ["one", "two"]
    assert bot.volume.get_next_batch() == "0"  # not advanced past the failed batch
    assert not bot.volume.lock_file.exists()  # lock released in finally
    fake.fail_send_on = None
    bot, prompts = make_bot(tmp_path, fake)
    bot.run()
    assert prompts == ["two"]  # "one" was remembered in handled_ids
    assert [b for _, b, _ in fake.sent] == ["echo: one", "echo: two"]


def test_new_and_status_do_not_call_model(tmp_path):
    fake = FakeMatrix()
    bot, prompts = make_bot(tmp_path, fake)
    bot.volume.ensure_layout()
    bot.volume.session_file.write_text('{"type":"session"}\n{"x":1}\n')
    fake.add("!status")
    fake.add("!new")
    bot.run()
    assert prompts == []
    status, new = fake.sent[0][1], fake.sent[1][1]
    assert "2 entries" in status and "openrouter/x/y" in status
    assert new.startswith("🆕") and "main-" in new
    assert not bot.volume.session_file.exists()
    assert len(list(bot.volume.archive_dir.glob("*.jsonl"))) == 1


def test_relogin_on_401_saves_token(tmp_path):
    fake = FakeMatrix()
    fake.valid_tokens = set()  # env token "good" is now rejected
    fake.add("hi")
    bot, prompts = make_bot(tmp_path, fake, env={"MATRIX_BOT_PASSWORD": "pw-correct-horse"})
    bot.run()
    assert fake.logins == [(BOT, "pi-runpod-worker")]
    assert bot.volume.get_token() == "fresh"
    assert bot.volume.get_device_id() == "pi-runpod-worker"
    assert prompts == ["hi"]


def test_no_password_401_is_reported(tmp_path):
    fake = FakeMatrix()
    fake.valid_tokens = set()
    bot, _ = make_bot(tmp_path, fake)
    with pytest.raises(Unauthorized):
        bot.run()


def test_secrets_scrubbed_and_long_replies_split(tmp_path):
    fake = FakeMatrix()
    fake.add("leak")
    secret = "sk-or-v1-abcdef123456"

    def turn(vol, prompt):
        return PiResult(True, f"key is {secret}\n\n" + "y" * 40, 0, "", False, 0.1)

    bot, _ = make_bot(tmp_path, fake, env={"OPENROUTER_API_KEY": secret}, pi_turn=turn, reply_limit=30)
    bot.run()
    bodies = [b for _, b, _ in fake.sent]
    assert all(secret not in b for b in bodies)
    assert "[redacted]" in bodies[0]
    assert len(bodies) > 1 and bodies[0].endswith(f"(1/{len(bodies)})")
    txns = [t for *_, t in fake.sent]
    assert txns == [f"$e0-{i}" for i in range(len(bodies))]


def test_pi_error_is_posted_and_marked_handled(tmp_path):
    fake = FakeMatrix()
    fake.add("hi")

    def turn(vol, prompt):
        return PiResult(False, "", 1, "401 from provider", False, 0.1)

    bot, _ = make_bot(tmp_path, fake, pi_turn=turn)
    result = bot.run()
    assert fake.sent[0][1].startswith("⚠️ Pi error")
    assert result["errors"] and "$e0" in bot.volume.get_handled_ids()


def test_busy_lock_returns_without_syncing(tmp_path):
    fake = FakeMatrix()
    bot, _ = make_bot(tmp_path, fake)
    bot.volume.ensure_layout()
    bot.volume.lock_file.write_text(json.dumps({"started": time.time(), "job": "other"}))
    assert bot.run()["status"] == "busy"
    assert bot.stats["syncs"] == 0


def test_ensure_pusher_registers_once(tmp_path):
    fake = FakeMatrix()
    env = {"PUSH_SECRET": "s3cret-value"}
    bot, _ = make_bot(tmp_path, fake, env=env, relay_push_url="https://relay.example/_matrix/push/v1/notify")
    bot.run()
    bot.run()
    assert len(fake.pushers) == 1
    p = fake.pushers[0]
    assert p["data"] == {
        "url": "https://relay.example/_matrix/push/v1/notify",
        "format": "event_id_only",
        "secret": "s3cret-value",
    }


def test_identity_settings_are_required():
    from core.app import ConfigError, run_job

    with pytest.raises(ConfigError) as e:
        Settings.from_env({"MATRIX_ROOM_ID": ROOM})
    assert "MATRIX_HUMAN_USERS" in str(e.value) and "MATRIX_BOT_USER" in str(e.value)
    out = run_job({"id": "j", "input": {}}, env={})
    assert out["status"] == "error" and "MATRIX_ROOM_ID" in out["error"]
    s = Settings.from_env({"MATRIX_ROOM_ID": ROOM, "MATRIX_HUMAN_USERS": f"{HUMAN}, @bob:example.org", "MATRIX_BOT_USER": BOT})
    assert s.human_users == (HUMAN, "@bob:example.org") and s.bot_user == BOT
