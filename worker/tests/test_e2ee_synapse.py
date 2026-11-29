"""E2EE integration tests against a real (throwaway) Synapse.

Skipped unless FUCHIKOMA_TEST_HOMESERVER and FUCHIKOMA_TEST_REGISTRATION_SECRET
are set; see tests/synapse/start_synapse.sh. Each test registers fresh users,
so tests don't share state on the server. The bot side is the real Bot.run()
with the real EncryptedRoomClient; Pi is a fake echo; the owner is a second
nio client standing in for Element.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import shutil
import time

import pytest
import requests

HS = os.environ.get("FUCHIKOMA_TEST_HOMESERVER")
SHARED_SECRET = os.environ.get("FUCHIKOMA_TEST_REGISTRATION_SECRET")

pytestmark = pytest.mark.skipif(not (HS and SHARED_SECRET), reason="no test homeserver configured")

if HS and SHARED_SECRET:
    from nio import AsyncClient, AsyncClientConfig, MegolmEvent, RoomMessageNotice, RoomMessageText

    from adapters.matrix_e2ee import E2EEError, LoopThread
    from adapters.matrix_plain import MatrixClient
    from core.app import UNDECRYPTABLE_NOTICE, Bot, Settings
    from core.pi_runner import PiConfig, PiResult
    from core.recovery_key import RecoveryKey
    from tools.e2ee_bootstrap import Matrix, check, create

NO_PROXY = {"http": None, "https": None}


@pytest.fixture(autouse=True)
def _no_proxy_for_localhost(monkeypatch):
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, ",".join(filter(None, [os.environ.get(name), "127.0.0.1", "localhost"])))


def register(user: str, password: str) -> str:
    url = f"{HS}/_synapse/admin/v1/register"
    nonce = requests.get(url, proxies=NO_PROXY, timeout=10).json()["nonce"]
    mac = hmac.new(SHARED_SECRET.encode(), digestmod=hashlib.sha1)
    mac.update(b"\x00".join([nonce.encode(), user.encode(), password.encode(), b"notadmin"]))
    r = requests.post(
        url,
        json={"nonce": nonce, "username": user, "password": password, "admin": False, "mac": mac.hexdigest()},
        proxies=NO_PROXY,
        timeout=10,
    )
    r.raise_for_status()
    return r.json()["user_id"]


def password_login(user_id: str, password: str, device_id: str) -> str:
    r = requests.post(
        f"{HS}/_matrix/client/v3/login",
        json={
            "type": "m.login.password",
            "identifier": {"type": "m.id.user", "user": user_id},
            "password": password,
            "device_id": device_id,
        },
        proxies=NO_PROXY,
        timeout=10,
    )
    r.raise_for_status()
    return r.json()["access_token"]


class Owner:
    """The human, as a nio client with its own store (stands in for Element)."""

    def __init__(self, user_id: str, password: str, device_id: str, store_dir):
        store_dir.mkdir(parents=True, exist_ok=True)
        self.user_id = user_id
        self.token = password_login(user_id, password, device_id)
        self.loop = LoopThread()
        self.loop.run(self._init(device_id, store_dir))
        self.sync()

    async def _init(self, device_id, store_dir):
        cfg = AsyncClientConfig(encryption_enabled=True, store_sync_tokens=False)
        self.c = AsyncClient(HS, self.user_id, device_id, store_path=str(store_dir), config=cfg)
        self.c.restore_login(self.user_id, device_id, self.token)

    async def _maintain(self):
        c = self.c
        if c.should_upload_keys:
            await c.keys_upload()
        if c.should_query_keys:
            await c.keys_query()
        if c.should_claim_keys:
            await c.keys_claim(c.get_users_for_key_claiming())
        await c.send_to_device_messages()

    async def _sync(self, rounds):
        events = []
        for _ in range(rounds):
            r = await self.c.sync(timeout=0, since=self.c.next_batch, full_state=self.c.next_batch is None)
            await self._maintain()
            for room in r.rooms.join.values():
                events += room.timeline.events
        return events

    def sync(self, rounds: int = 2) -> list:
        return self.loop.run(self._sync(rounds))

    def notices_from(self, sender: str, rounds: int = 2) -> tuple[list[str], int]:
        events = self.sync(rounds)
        bodies = [e.body for e in events if isinstance(e, RoomMessageNotice) and e.sender == sender]
        undecryptable = sum(isinstance(e, MegolmEvent) for e in events)
        return bodies, undecryptable

    def create_room(self, invite: str, encrypted: bool = True) -> str:
        state = [{"type": "m.room.encryption", "state_key": "", "content": {"algorithm": "m.megolm.v1.aes-sha2"}}]
        resp = self.loop.run(self.c.room_create(name="fuchikoma test", invite=[invite], initial_state=state if encrypted else []))
        self.sync()
        return resp.room_id

    def send(self, room_id: str, body: str) -> None:
        # Element syncs continuously, so it always knows the room's current
        # members and their devices before it sends; catch up the same way.
        async def go():
            await self._sync(1)
            await self.c.room_send(room_id, "m.room.message", {"msgtype": "m.text", "body": body}, ignore_unverified_devices=True)
            await self._maintain()

        self.loop.run(go())

    def close(self):
        self.loop.run(self.c.close())
        self.loop.stop()


class World:
    """Fresh owner + bot accounts, a bootstrapped bot identity, and a room."""

    def __init__(self, tmp_path, encrypted: bool = True):
        suffix = secrets.token_hex(3)
        self.tmp = tmp_path
        self.bot_pw = "bot-pw-" + suffix
        self.owner_pw = "owner-pw-" + suffix
        self.bot_id = register(f"bot{suffix}", self.bot_pw)
        self.owner_id = register(f"owner{suffix}", self.owner_pw)
        mx = Matrix(HS)
        mx.http.proxies = NO_PROXY
        mx.login(self.bot_id, self.bot_pw)
        key_file = tmp_path / "recovery-key.txt"
        create(mx, self.bot_id, self.bot_pw, key_file, replace=False)
        mx.logout()
        self.key = RecoveryKey.decode(key_file.read_text())
        self.owner = Owner(self.owner_id, self.owner_pw, "OWNERPHONE", tmp_path / "owner-phone")
        self.room_id = self.owner.create_room(self.bot_id, encrypted=encrypted)
        self.prompts: list[str] = []

    def bot(self, **env) -> "Bot":
        s = Settings(
            homeserver=HS,
            room_id=self.room_id,
            human_users=(self.owner_id,),
            bot_user=self.bot_id,
            volume_root=self.tmp / "vol",
            typing_refresh=0.05,
            e2ee=True,
            recovery_key=self.key,
            pi=PiConfig(model="x/y", run_as=None),
        )

        def turn(vol, prompt):
            self.prompts.append(prompt)
            return PiResult(True, f"echo: {prompt}", 0, "", False, 0.01)

        tmp_root = self.tmp / "tmp"
        tmp_root.mkdir(exist_ok=True)
        client = MatrixClient(HS, None)
        client.http.proxies = NO_PROXY
        return Bot(s, {"MATRIX_BOT_PASSWORD": self.bot_pw, **env}, client=client, pi_turn=turn, tmp_root=str(tmp_root))

    def run(self, **env) -> dict:
        bot = self.bot(**env)
        result = bot.run()
        assert result["status"] == "ok", result
        return result

    def device_id(self) -> str:
        return (self.tmp / "vol" / "matrix" / "e2ee" / "device_id").read_text().strip()

    def bot_device_cross_signed(self) -> bool:
        r = requests.post(
            f"{HS}/_matrix/client/v3/keys/query",
            json={"device_keys": {self.bot_id: []}},
            headers={"Authorization": f"Bearer {self.owner.token}"},
            proxies=NO_PROXY,
            timeout=10,
        ).json()
        ssk_id = next(iter(r["self_signing_keys"][self.bot_id]["keys"]))
        device = r["device_keys"][self.bot_id].get(self.device_id(), {})
        return ssk_id in device.get("signatures", {}).get(self.bot_id, {})

    def raw_message_types(self) -> set[str]:
        r = requests.get(
            f"{HS}/_matrix/client/v3/rooms/{self.room_id}/messages",
            params={"dir": "b", "limit": 100},
            headers={"Authorization": f"Bearer {self.owner.token}"},
            proxies=NO_PROXY,
            timeout=10,
        ).json()
        return {e["type"] for e in r["chunk"]} & {"m.room.message", "m.room.encrypted"}

    def close(self):
        self.owner.close()


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.close()


def e2ee_dir(w):
    return w.tmp / "vol" / "matrix" / "e2ee"


# --- tests ---------------------------------------------------------------


def test_join_cross_sign_and_answer_encrypted(world):
    first = world.run()  # accepts the invite, signs its device
    assert first["handled"] == 0
    assert world.bot_device_cross_signed()

    world.owner.send(world.room_id, "hello bot")
    world.run()
    assert world.prompts == ["hello bot"]
    bodies, undecryptable = world.owner.notices_from(world.bot_id)
    assert bodies == ["echo: hello bot"] and undecryptable == 0
    # The homeserver only ever saw ciphertext for messages.
    assert world.raw_message_types() == {"m.room.encrypted"}
    assert (e2ee_dir(world) / "store.fkcs").exists()


def test_status_reports_e2ee(world):
    world.run()
    world.owner.send(world.room_id, "!status")
    world.run()
    bodies, _ = world.owner.notices_from(world.bot_id)
    assert len(bodies) == 1
    assert "e2ee: on" in bodies[0] and "cross-signed: yes" in bodies[0]
    assert world.prompts == []


def test_cold_start_answers_messages_sent_while_asleep(world):
    world.run()
    world.owner.send(world.room_id, "msg A")
    world.owner.send(world.room_id, "msg B")
    world.run()
    assert world.prompts == ["msg A", "msg B"]
    bodies, _ = world.owner.notices_from(world.bot_id)
    assert bodies == ["echo: msg A", "echo: msg B"]


def test_backups_rotate_once_per_job(world):
    world.run()
    for i in range(4):
        world.owner.send(world.room_id, f"m{i}")
        world.run()
    names = sorted(p.name for p in e2ee_dir(world).glob("store.fkcs*"))
    assert names == ["store.fkcs", "store.fkcs.bak.1", "store.fkcs.bak.2", "store.fkcs.bak.3"]


def test_lost_store_new_device_resend_notice_then_recovers(world):
    world.run()
    world.owner.send(world.room_id, "before")
    world.run()
    old_device = world.device_id()
    world.owner.sync()

    for p in e2ee_dir(world).glob("store.fkcs*"):
        p.unlink()
    world.owner.send(world.room_id, "sent to the lost device")
    result = world.run()
    assert result.get("new_device") is True
    assert world.device_id() != old_device
    assert world.bot_device_cross_signed()  # signed with the recovery key, no password UIA
    bodies, _ = world.owner.notices_from(world.bot_id)
    assert bodies[-1] == UNDECRYPTABLE_NOTICE

    world.owner.send(world.room_id, "after recovery")
    world.run()
    assert world.prompts[-1] == "after recovery"
    bodies, _ = world.owner.notices_from(world.bot_id)
    assert bodies[-1] == "echo: after recovery"


def test_corrupt_store_falls_back_to_backup(world):
    world.run()
    world.owner.send(world.room_id, "one")
    world.run()
    world.owner.send(world.room_id, "two")
    world.run()
    (e2ee_dir(world) / "store.fkcs").write_bytes(b"FKCS0\nnot a tarball")
    world.owner.send(world.room_id, "three")
    result = world.run()
    assert result.get("store_restored_from") == "store.fkcs.bak.1"
    assert "new_device" not in result
    assert (e2ee_dir(world) / "store.fkcs.corrupt").exists()
    assert world.prompts[-1] == "three"


def test_store_sealed_with_passphrase(world):
    world.run(MATRIX_CRYPTO_STORE_PASSPHRASE="correct horse battery staple")
    blob = (e2ee_dir(world) / "store.fkcs").read_bytes()
    assert blob.startswith(b"FKCS1\n") and b"SQLite format" not in blob
    world.owner.send(world.room_id, "sealed hello")
    world.run(MATRIX_CRYPTO_STORE_PASSPHRASE="correct horse battery staple")
    assert world.prompts == ["sealed hello"]


def test_owner_new_device_can_read_replies(world):
    world.run()
    laptop = Owner(world.owner_id, world.owner_pw, "OWNERLAPTOP", world.tmp / "owner-laptop")
    try:
        world.owner.sync()  # the phone learns about the laptop
        world.owner.send(world.room_id, "from the phone")
        world.run()
        bodies, _ = laptop.notices_from(world.bot_id)
        assert bodies == ["echo: from the phone"]
    finally:
        laptop.close()


def test_refuses_to_reply_in_unencrypted_room(tmp_path):
    w = World(tmp_path, encrypted=False)
    try:
        w.run()  # join
        w.owner.send(w.room_id, "plain hello")
        bot = w.bot()
        with pytest.raises(E2EEError):
            bot.run()
        assert w.owner.notices_from(w.bot_id)[0] == []
    finally:
        w.close()


def test_ignores_invites_to_other_rooms(world):
    other = world.owner.create_room(world.bot_id)
    world.run()
    joined = requests.get(
        f"{HS}/_matrix/client/v3/joined_rooms",
        headers={"Authorization": f"Bearer {(e2ee_dir(world) / 'token').read_text().strip()}"},
        proxies=NO_PROXY,
        timeout=10,
    ).json()["joined_rooms"]
    assert world.room_id in joined and other not in joined


# --- bootstrap tool --------------------------------------------------------


def test_bootstrap_refuses_existing_identity_and_replaces_with_password(world):
    from tools.e2ee_bootstrap import BootstrapError

    mx = Matrix(HS)
    mx.http.proxies = NO_PROXY
    mx.login(world.bot_id, world.bot_pw)
    try:
        assert check(mx, world.bot_id, world.key)
        with pytest.raises(BootstrapError, match="already has cross-signing keys"):
            create(mx, world.bot_id, world.bot_pw, world.tmp / "k2.txt", replace=False)
        assert not (world.tmp / "k2.txt").exists()
        # A replacement needs user-interactive auth (password on Synapse).
        create(mx, world.bot_id, world.bot_pw, world.tmp / "k3.txt", replace=True)
        new_key = RecoveryKey.decode((world.tmp / "k3.txt").read_text())
        assert check(mx, world.bot_id, new_key) and not check(mx, world.bot_id, world.key)
        assert oct((world.tmp / "k3.txt").stat().st_mode & 0o777) == "0o600"
    finally:
        mx.logout()


# --- encrypted images ---------------------------------------------------------------


def test_bot_posts_an_encrypted_image_the_owner_can_decrypt(world, tmp_path):
    import base64
    import json
    import subprocess
    import sys
    from pathlib import Path

    from nio import RoomEncryptedImage
    from nio.crypto.attachments import decrypt_attachment

    from core.images import SOCKET_ENV, ImageSettings
    from test_images import FLOW, FakeEndpoint, contract

    world.run()  # join + cross-sign
    world.owner.send(world.room_id, "draw a cat")
    bot = world.bot(IMAGE_RUNPOD_KEY="rpa_test_key_0123456789")
    bot.s.images = ImageSettings(endpoint_id="img", api_key="rpa_test_key_0123456789")
    bot.image_endpoint_factory = lambda s: FakeEndpoint()
    work = tmp_path / "pi-work"
    work.mkdir()
    (work / "cat.json").write_text(json.dumps(FLOW))
    cli = Path(__file__).resolve().parents[1] / "tools" / "fuchikoma_image.py"

    def turn(vol, prompt):
        r = subprocess.run(
            [sys.executable, str(cli), "run", "cat.json"],
            cwd=work, env={"PATH": "/usr/bin:/bin", SOCKET_ENV: bot.turn_env[SOCKET_ENV]},
            capture_output=True, text=True, timeout=60,
        )
        assert r.returncode == 0, r.stderr
        return PiResult(True, "Here's your cat.", 0, "", False, 0.1)

    bot.pi_turn = turn
    assert bot.run()["images_posted"] == 1

    events = world.owner.sync()
    images = [e for e in events if isinstance(e, RoomEncryptedImage) and e.sender == world.bot_id]
    assert len(images) == 1, [type(e).__name__ for e in events]
    img = images[0]
    server, media_id = img.url[len("mxc://"):].split("/", 1)
    r = requests.get(
        f"{HS}/_matrix/client/v1/media/download/{server}/{media_id}",
        headers={"Authorization": f"Bearer {world.owner.token}"},
        proxies=NO_PROXY,
        timeout=10,
    )
    r.raise_for_status()
    expected = base64.b64decode(contract("run_batch.response.json")["previews"][0]["data_b64"])
    assert r.content != expected  # the homeserver only stores ciphertext
    plain = decrypt_attachment(r.content, img.key["k"], img.hashes["sha256"], img.iv)
    assert plain == expected
    assert world.raw_message_types() == {"m.room.encrypted"}


def test_paced_page_of_encrypted_images_decrypts_in_order(world, tmp_path):
    import base64
    import subprocess
    import sys
    from pathlib import Path

    from nio import RoomEncryptedImage
    from nio.crypto.attachments import decrypt_attachment

    from core.images import SOCKET_ENV, ImageSettings
    from test_images import FakeEndpoint, contract

    world.run()
    world.owner.send(world.room_id, "show me two, 2 seconds apart")
    bot = world.bot(IMAGE_RUNPOD_KEY="rpa_test_key_0123456789")
    bot.s.images = ImageSettings(endpoint_id="img", api_key="rpa_test_key_0123456789")
    bot.image_endpoint_factory = lambda s: FakeEndpoint()
    slept = []
    bot.sleep = slept.append
    work = tmp_path / "pi-work"
    work.mkdir()
    cli = Path(__file__).resolve().parents[1] / "tools" / "fuchikoma_image.py"

    def turn(vol, prompt):
        r = subprocess.run(
            [sys.executable, str(cli), "fetch-batch", "--delay", "2", "run-a/img_01_v2.png", "run-a/img_02_v2.png"],
            cwd=work, env={"PATH": "/usr/bin:/bin", SOCKET_ENV: bot.turn_env[SOCKET_ENV]},
            capture_output=True, text=True, timeout=60,
        )
        assert r.returncode == 0, r.stderr
        return PiResult(True, "Showing 1–2 of 3 — reply 'next' for more", 0, "", False, 0.1)

    bot.pi_turn = turn
    assert bot.run()["images_posted"] == 2 and slept == [2.0]

    images = [e for e in world.owner.sync() if isinstance(e, RoomEncryptedImage) and e.sender == world.bot_id]
    assert [e.body for e in images] == ["img_01_v2.jpg", "img_02_v2.jpg"]
    expected = [base64.b64decode(i["data_b64"]) for i in contract("fetch_batch.response.json")["images"]]
    for event, want in zip(images, expected):
        server, media_id = event.url[len("mxc://"):].split("/", 1)
        r = requests.get(
            f"{HS}/_matrix/client/v1/media/download/{server}/{media_id}",
            headers={"Authorization": f"Bearer {world.owner.token}"},
            proxies=NO_PROXY,
            timeout=10,
        )
        r.raise_for_status()
        assert decrypt_attachment(r.content, event.key["k"], event.hashes["sha256"], event.iv) == want
