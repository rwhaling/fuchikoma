"""Offline tests for encrypted mode: recovery key, crypto store, Bot wiring.

The real nio client is covered by test_e2ee_synapse.py (needs a homeserver);
here a fake client with the same methods drives the Bot.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tarfile

import pytest

from adapters.matrix_plain import SyncBatch, Unauthorized
from core.app import UNDECRYPTABLE_NOTICE, Bot, ConfigError, Settings
from core.crypto_store import CryptoStoreArchive, StoreError, seal, unpack, unseal
from core.e2ee import E2EEJob
from core.pi_runner import PiConfig, PiResult, build_env
from core.recovery_key import RecoveryKey, RecoveryKeyError
from core.state import Volume

from test_matrix_and_bot import BOT, HUMAN, ROOM, FakeMatrix

KEY = RecoveryKey(bytes(range(32)), bytes(range(32, 64)))


# --- recovery key ----------------------------------------------------------


def test_recovery_key_round_trip_and_tolerant_input():
    text = KEY.encode()
    assert RecoveryKey.decode(text) == KEY
    assert RecoveryKey.decode(text.lower().replace(" ", "\n  ")) == KEY
    assert all(len(g) <= 4 for g in text.split())


def test_recovery_key_rejects_typos_and_junk():
    text = KEY.encode().replace(" ", "")
    typo = ("B" if text[10] != "B" else "C").join([text[:10], text[11:]])
    with pytest.raises(RecoveryKeyError, match="checksum"):
        RecoveryKey.decode(typo)
    with pytest.raises(RecoveryKeyError):
        RecoveryKey.decode(text[:-8])
    with pytest.raises(RecoveryKeyError):
        RecoveryKey.decode("not base32 !!")


def test_recovery_key_never_shows_seeds():
    assert "redacted" in repr(KEY) and str(bytes(range(32))) not in repr(KEY)
    s = Settings(e2ee=True, recovery_key=KEY)
    assert KEY.encode() not in repr(s)


def test_recovery_key_sidecar(tmp_path):
    p = tmp_path / "sidecar.json"
    payload = KEY.sidecar_payload(BOT)
    assert payload["uploaded"] is True and payload["signed_devices"] == []
    p.write_text(json.dumps(payload))
    assert KEY.matches_sidecar(p)
    other = RecoveryKey(bytes(32), bytes(32))
    assert not other.matches_sidecar(p)
    assert len(KEY.public_keys()) == 2


# --- crypto store archive ----------------------------------------------------


def make_store(d, marker="v1"):
    d.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(d / f"{BOT}_DEV.db") as c:
        c.execute("create table if not exists t (v text)")
        c.execute("insert into t values (?)", (marker,))
    c.close()
    (d / f"{BOT}_cross_signing.json").write_text(json.dumps({"marker": marker}))
    (d / f"{BOT}_DEV.db.ingest.lock").write_text("")


def markers(d):
    with sqlite3.connect(d / f"{BOT}_DEV.db") as c:
        rows = [r[0] for r in c.execute("select v from t")]
    c.close()
    return rows


def test_seal_unseal():
    assert unseal(seal(b"data", None), None) == b"data"
    sealed = seal(b"data", "pw")
    assert sealed.startswith(b"FKCS1\n") and b"data" not in sealed
    assert unseal(sealed, "pw") == b"data"
    with pytest.raises(StoreError, match="authentication"):
        unseal(sealed, "wrong")
    with pytest.raises(StoreError, match="PASSPHRASE"):
        unseal(sealed, None)
    with pytest.raises(StoreError):
        unseal(b"garbage", None)


def test_checkin_checkout_round_trip_skips_lock_files(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    make_store(src)
    CryptoStoreArchive(tmp_path / "vol", None).checkin(src)
    dst.mkdir()
    res = CryptoStoreArchive(tmp_path / "vol", None).checkout(dst)
    assert res.source == "store.fkcs" and res.problems == []
    assert markers(dst) == ["v1"]
    assert not list(dst.glob("*.lock"))
    assert oct((dst / f"{BOT}_DEV.db").stat().st_mode & 0o777) == "0o600"


def test_backups_rotate_once_per_job_and_keep_three(tmp_path):
    vol = tmp_path / "vol"
    for job in range(5):
        src = tmp_path / f"job{job}"
        make_store(src, f"job{job}")
        archive = CryptoStoreArchive(vol, None)
        archive.checkin(src)
        archive.checkin(src)  # a second check-in in the same job doesn't rotate
    assert sorted(p.name for p in vol.iterdir()) == ["store.fkcs", "store.fkcs.bak.1", "store.fkcs.bak.2", "store.fkcs.bak.3"]
    dst = tmp_path / "out"
    dst.mkdir()
    (vol / "store.fkcs").unlink()
    CryptoStoreArchive(vol, None).checkout(dst)
    assert markers(dst) == ["job3"]  # bak.1 is the previous job's store


def test_corrupt_primary_falls_back_and_is_set_aside(tmp_path):
    vol = tmp_path / "vol"
    for job in range(2):
        src = tmp_path / f"job{job}"
        make_store(src, f"job{job}")
        CryptoStoreArchive(vol, None).checkin(src)
    (vol / "store.fkcs").write_bytes(b"FKCS0\nnot a tarball")
    dst = tmp_path / "out"
    dst.mkdir()
    archive = CryptoStoreArchive(vol, None)
    res = archive.checkout(dst)
    assert res.source == "store.fkcs.bak.1" and "store.fkcs" in res.problems[0]
    assert markers(dst) == ["job0"]
    assert (vol / "store.fkcs.corrupt").exists()
    # The next check-in writes a new primary and does not rotate the backups.
    archive.checkin(dst)
    assert markers_from(vol / "store.fkcs", tmp_path / "chk") == ["job0"]
    assert (vol / "store.fkcs.bak.1").exists() and not (vol / "store.fkcs.bak.2").exists()


def markers_from(archive_path, dst):
    dst.mkdir()
    unpack(unseal(archive_path.read_bytes(), None), dst)
    return markers(dst)


def test_corrupt_database_inside_archive_is_detected(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / f"{BOT}_DEV.db").write_bytes(b"SQLite format 3\x00" + b"\xff" * 2000)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.add(src / f"{BOT}_DEV.db", arcname=f"{BOT}_DEV.db")
    vol = tmp_path / "vol"
    vol.mkdir()
    (vol / "store.fkcs").write_bytes(seal(buf.getvalue(), None))
    dst = tmp_path / "dst"
    dst.mkdir()
    res = CryptoStoreArchive(vol, None).checkout(dst)
    assert res.source is None and res.problems
    assert list(dst.iterdir()) == []


def test_archive_with_path_traversal_is_rejected(tmp_path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = b"x"
        info = tarfile.TarInfo("../evil")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    with pytest.raises(StoreError):
        unpack(buf.getvalue(), tmp_path)


def test_sealed_store_with_wrong_passphrase_is_unusable(tmp_path):
    src = tmp_path / "src"
    make_store(src)
    CryptoStoreArchive(tmp_path / "vol", "right").checkin(src)
    dst = tmp_path / "dst"
    dst.mkdir()
    res = CryptoStoreArchive(tmp_path / "vol", "wrong").checkout(dst)
    assert res.source is None and "authentication" in res.problems[0]


def test_job_never_checks_in_an_empty_store(tmp_path):
    vol = Volume(tmp_path / "vol")
    vol.ensure_layout()
    job = E2EEJob(vol, None, tmp_root=str(tmp_path))
    try:
        assert oct(job.dir.stat().st_mode & 0o777) == "0o700"
        job.check_in()
        assert not (vol.e2ee_dir / "store.fkcs").exists()
    finally:
        job.cleanup()
    assert not job.dir.exists()


# --- settings ---------------------------------------------------------------

BASE_ENV = {"MATRIX_ROOM_ID": ROOM, "MATRIX_HUMAN_USERS": HUMAN, "MATRIX_BOT_USER": BOT}


def test_e2ee_settings_validation():
    assert Settings.from_env(BASE_ENV).e2ee is False
    with pytest.raises(ConfigError, match="MATRIX_BOT_RECOVERY_KEY.*MATRIX_BOT_PASSWORD"):
        Settings.from_env({**BASE_ENV, "MATRIX_E2EE": "1"})
    with pytest.raises(ConfigError, match="MATRIX_BOT_RECOVERY_KEY: "):
        Settings.from_env({**BASE_ENV, "MATRIX_E2EE": "true", "MATRIX_BOT_RECOVERY_KEY": "AAAA", "MATRIX_BOT_PASSWORD": "pw"})
    s = Settings.from_env({**BASE_ENV, "MATRIX_E2EE": "on", "MATRIX_BOT_RECOVERY_KEY": KEY.encode(), "MATRIX_BOT_PASSWORD": "pw"})
    assert s.e2ee and s.recovery_key == KEY


def test_device_display_name_has_its_own_setting():
    s = Settings.from_env({**BASE_ENV, "MATRIX_DEVICE_ID": "dev1", "MATRIX_DEVICE_DISPLAY_NAME": "my worker"})
    assert s.device_id == "dev1" and s.device_display_name == "my worker"
    assert Settings.from_env({**BASE_ENV, "MATRIX_DEVICE_ID": "dev1"}).device_display_name == "pi-runpod-worker"


def test_pi_env_never_gets_e2ee_secrets(tmp_path):
    env = {
        "OPENROUTER_API_KEY": "sk-or-1234567890",
        "MATRIX_BOT_RECOVERY_KEY": KEY.encode(),
        "MATRIX_CRYPTO_STORE_PASSPHRASE": "passphrase-123",
        "MATRIX_BOT_PASSWORD": "pw-123456789",
    }
    pi_env = build_env(Volume(tmp_path), PiConfig(model="x/y"), env)
    assert set(pi_env.values()).isdisjoint({env["MATRIX_BOT_RECOVERY_KEY"], env["MATRIX_CRYPTO_STORE_PASSPHRASE"], env["MATRIX_BOT_PASSWORD"]})


# --- Bot in encrypted mode, with a fake client ---------------------------------


class FakeE2EEClient:
    """Same methods as EncryptedRoomClient, backed by FakeMatrix's timeline.

    Writes a tiny SQLite "store" into store_dir on open (like nio would), and
    records every sync into it so tests can see what was checked in.
    """

    instances: list["FakeE2EEClient"] = []

    def __init__(self, fake: FakeMatrix, encrypted_ids=(), **kw):
        self.fake = fake
        self.kw = kw
        self.store_dir = kw["store_dir"]
        self.token = kw["access_token"]
        self.undecryptable = set(encrypted_ids)
        self.tokens_seen = []
        FakeE2EEClient.instances.append(self)

    def open(self):
        with sqlite3.connect(self.store_dir / f"{self.kw['user_id']}_{self.kw['device_id']}.db") as c:
            c.execute("create table if not exists syncs (since text)")
        c.close()

    def sync(self, since):
        self.fake.token = self.token
        resp = self.fake.sync(since, None)
        with sqlite3.connect(next(self.store_dir.glob("*.db"))) as c:
            c.execute("insert into syncs values (?)", (since or "",))
        c.close()
        events = []
        for ev in resp["rooms"]["join"][ROOM]["timeline"]["events"]:
            if ev["event_id"] in self.undecryptable:
                ev = {**ev, "type": "m.room.encrypted", "content": {}, "fuchikoma_undecryptable": True}
            events.append(ev)
        return SyncBatch(events, resp["next_batch"], False)

    def send_notice(self, room_id, body, txn_id=None, formatted_body=None):
        self.fake.token = self.token
        return self.fake.send_notice(room_id, body, txn_id)

    def set_token(self, token):
        self.tokens_seen.append(token)
        self.token = token

    def close(self):
        pass

    def info(self):
        return {"device_id": self.kw["device_id"], "cross_signing": "already_signed"}


def make_e2ee_bot(tmp_path, fake, pi_turn=None, undecryptable=(), env=None):
    s = Settings(
        room_id=ROOM,
        human_users=(HUMAN,),
        bot_user=BOT,
        volume_root=tmp_path / "vol",
        typing_refresh=0.01,
        e2ee=True,
        recovery_key=KEY,
        pi=PiConfig(model="x/y", run_as=None),
    )
    prompts = []

    def turn(vol, prompt):
        prompts.append(prompt)
        return PiResult(True, f"echo: {prompt}", 0, "", False, 0.1)

    bot = Bot(
        s,
        {"MATRIX_ACCESS_TOKEN": "good", "MATRIX_BOT_PASSWORD": "pw-correct-horse", **(env or {})},
        client=fake,
        pi_turn=pi_turn or turn,
        e2ee_client_factory=lambda **kw: FakeE2EEClient(fake, undecryptable, **kw),
        tmp_root=str(tmp_path),
    )
    return bot, prompts


def test_first_e2ee_run_logs_in_a_new_device_not_the_plain_token(tmp_path):
    fake = FakeMatrix()
    fake.add("hello")
    bot, prompts = make_e2ee_bot(tmp_path, fake)
    assert bot.run()["status"] == "ok"
    (user, device), = fake.logins
    assert device.startswith("FKPI") and len(device) == 12
    auth = bot.volume.auth(e2ee=True)
    assert auth.get_device_id() == device and auth.get_token() == "fresh"
    assert auth.get_next_batch() == "1" and bot.volume.get_next_batch() is None
    assert prompts == ["hello"] and fake.sent[0][1] == "echo: hello"
    assert (bot.volume.e2ee_dir / "store.fkcs").exists()
    assert not list(tmp_path.glob("fuchikoma-crypto-*"))  # temp store removed


def test_second_run_reuses_device_and_store(tmp_path):
    fake = FakeMatrix()
    bot, _ = make_e2ee_bot(tmp_path, fake)
    bot.run()
    fake.add("again")
    bot, prompts = make_e2ee_bot(tmp_path, fake)
    result = bot.run()
    assert len(fake.logins) == 1 and "new_device" not in result
    assert prompts == ["again"]


def test_undecryptable_message_gets_resend_notice_and_is_handled(tmp_path):
    fake = FakeMatrix()
    eid = fake.add("secret words")
    bot, prompts = make_e2ee_bot(tmp_path, fake, undecryptable={eid})
    result = bot.run()
    assert prompts == [] and fake.sent[0][1] == UNDECRYPTABLE_NOTICE
    assert result["undecryptable"] == 1 and eid in bot.volume.get_handled_ids()


def test_undecryptable_from_someone_else_is_ignored(tmp_path):
    fake = FakeMatrix()
    eid = fake.add("x", sender="@mallory:example.org")
    bot, _ = make_e2ee_bot(tmp_path, fake, undecryptable={eid})
    bot.run()
    assert fake.sent == []


def test_lost_store_starts_a_new_device(tmp_path):
    fake = FakeMatrix()
    bot, _ = make_e2ee_bot(tmp_path, fake)
    bot.run()
    old = bot.volume.auth(e2ee=True).get_device_id()
    for p in bot.volume.e2ee_dir.glob("store.fkcs*"):
        p.unlink()
    fake.add("after loss")
    bot, prompts = make_e2ee_bot(tmp_path, fake)
    result = bot.run()
    new = bot.volume.auth(e2ee=True).get_device_id()
    assert result["new_device"] is True and new != old and len(fake.logins) == 2
    assert prompts == ["after loss"]  # next_batch was kept, so nothing is skipped


def test_store_is_checked_in_even_when_the_job_fails(tmp_path):
    fake = FakeMatrix()
    fake.add("boom")

    def crash(vol, prompt):
        raise RuntimeError("worker killed")

    bot, _ = make_e2ee_bot(tmp_path, fake, pi_turn=crash)
    with pytest.raises(RuntimeError):
        bot.run()
    dst = tmp_path / "check"
    dst.mkdir()
    assert CryptoStoreArchive(bot.volume.e2ee_dir, None).checkout(dst).source == "store.fkcs"
    with sqlite3.connect(next(dst.glob("*.db"))) as c:
        assert c.execute("select count(*) from syncs").fetchone()[0] == 1
    c.close()
    assert not bot.volume.lock_file.exists()


def test_relogin_updates_the_encrypted_client_token(tmp_path):
    fake = FakeMatrix()
    bot, _ = make_e2ee_bot(tmp_path, fake)
    bot.run()
    fake.valid_tokens = set()  # the saved token is now rejected
    fake.add("hi")
    bot, prompts = make_e2ee_bot(tmp_path, fake)
    bot.run()
    client = FakeE2EEClient.instances[-1]
    assert client.tokens_seen == ["fresh"] and prompts == ["hi"]
    assert fake.logins[-1][1] == bot.volume.auth(e2ee=True).get_device_id()  # same device


def test_status_mentions_e2ee(tmp_path):
    fake = FakeMatrix()
    fake.add("!status")
    bot, _ = make_e2ee_bot(tmp_path, fake, env={"MATRIX_CRYPTO_STORE_PASSPHRASE": "pw-for-store"})
    bot.run()
    status = fake.sent[0][1]
    assert "e2ee: on" in status and "cross-signed: yes" in status and "encrypted at rest" in status
    blob = (bot.volume.e2ee_dir / "store.fkcs").read_bytes()
    assert blob.startswith(b"FKCS1\n")


def test_plain_status_says_e2ee_off(tmp_path):
    from test_matrix_and_bot import make_bot

    fake = FakeMatrix()
    fake.add("!status")
    bot, _ = make_bot(tmp_path, fake)
    bot.run()
    assert "e2ee: off" in fake.sent[0][1]


def test_e2ee_dir_is_private(tmp_path):
    vol = Volume(tmp_path / "vol")
    vol.ensure_layout()
    assert oct(vol.e2ee_dir.stat().st_mode & 0o777) == "0o700"
    assert vol.permissions_ok()
    os.chmod(vol.e2ee_dir, 0o755)
    assert not vol.permissions_ok()


def test_unauthorized_from_transport_is_retried_once(tmp_path):
    fake = FakeMatrix()
    bot, _ = make_e2ee_bot(tmp_path, fake)
    calls = []

    def flaky(*a):
        calls.append(a)
        if len(calls) == 1:
            raise Unauthorized(401, "M_UNKNOWN_TOKEN", "x")
        return "ok"

    bot.client.token = "x"
    assert bot.call(flaky) == "ok" and len(fake.logins) == 1
