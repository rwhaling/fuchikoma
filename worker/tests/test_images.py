"""Images: settings, Runpod client, usage ledger, broker caps, the socket and
CLI end to end, Matrix m.image posting, and the Bot turn that ties them up.

All offline. The image endpoint is faked with the example payloads in
contracts/image-worker/, the same files the image worker's tests check its
real responses against (docs/image-api.md).
"""

from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from adapters.matrix_plain import MatrixClient, MatrixError, PlainTransport, image_info
from core.app import ConfigError, Settings
from core.images import (
    SOCKET_ENV,
    ImageBroker,
    ImageError,
    ImageSettings,
    ImageSocket,
    JobResult,
    RunpodEndpoint,
    UsageLedger,
    _Server,
)
from core.pi_runner import PiConfig, PiResult, build_command, build_env
from core.state import Volume

from test_matrix_and_bot import BOT, HUMAN, ROOM, FakeHTTP, FakeMatrix, FakeResp, make_bot

WORKER = Path(__file__).resolve().parents[1]
CONTRACTS = WORKER.parent / "contracts" / "image-worker"
CLI = WORKER / "tools" / "fuchikoma_image.py"
KEY = "rpa_test_image_key_0123456789"


def contract(name: str) -> dict:
    return json.loads((CONTRACTS / name).read_text(encoding="utf-8"))


def settings(**kw) -> ImageSettings:
    return ImageSettings(endpoint_id="img-endpoint", api_key=KEY, **kw)


class FakeEndpoint:
    """Stands in for RunpodEndpoint: answers each action with its contract example."""

    def __init__(self, outputs=None, exec_ms=4000, delay_ms=1000):
        self.inputs: list[dict] = []
        self.outputs = outputs or {}
        self.exec_ms = exec_ms
        self.delay_ms = delay_ms

    def run(self, job_input, cancel=None):
        self.inputs.append(job_input)
        action = job_input["action"]
        name = action
        if action == "list_outputs":  # two examples: runs, or files when filtered
            name = "list_outputs.files" if job_input.get("prefix") or job_input.get("glob") else "list_outputs.runs"
        out = self.outputs.get(action) or contract(f"{name}.response.json")
        if isinstance(out, Exception):
            raise out
        return JobResult("job-1", out, self.exec_ms, self.delay_ms)


def broker_for(tmp_path, endpoint=None, **kw) -> ImageBroker:
    ledger = UsageLedger(tmp_path / "usage.json", now=lambda: 1_800_000_000)
    return ImageBroker(settings(**kw), endpoint or FakeEndpoint(), ledger, "fk-test")


FLOW = {"9": {"class_type": "SaveImage", "inputs": {"filename_prefix": "x"}}}


# --- settings ---------------------------------------------------------------------


def test_images_off_unless_both_endpoint_and_key_are_set():
    assert ImageSettings.from_env({}) is None
    assert ImageSettings.from_env({"IMAGE_ENDPOINT_ID": "e"}) is None
    assert ImageSettings.from_env({"IMAGE_RUNPOD_KEY": KEY}) is None
    s = ImageSettings.from_env({"IMAGE_ENDPOINT_ID": "e", "IMAGE_RUNPOD_KEY": KEY, "IMAGE_MAX_JOBS_PER_DAY": "7",
                                "IMAGE_GPU_PRICE_PER_HOUR": "0.69"})
    assert s.max_jobs_per_day == 7 and s.gpu_price_per_hour == 0.69
    assert KEY not in repr(s)


def test_bad_image_settings_are_a_config_error():
    env = {"MATRIX_ROOM_ID": ROOM, "MATRIX_HUMAN_USERS": HUMAN, "MATRIX_BOT_USER": BOT,
           "IMAGE_ENDPOINT_ID": "e", "IMAGE_RUNPOD_KEY": KEY, "IMAGE_MAX_JOBS_PER_TURN": "-1"}
    with pytest.raises(ConfigError, match="image settings"):
        Settings.from_env(env)
    env["IMAGE_MAX_JOBS_PER_TURN"] = "3"
    assert Settings.from_env(env).images.max_jobs_per_turn == 3


# --- Runpod client ------------------------------------------------------------------


def endpoint_with(responses, clock=None):
    http = FakeHTTP(responses)
    slept = []
    ep = RunpodEndpoint("img-endpoint", KEY, timeout=60, poll=3, http=http, sleep=slept.append,
                        clock=clock or (lambda: 0.0), base="https://api.example/v2")
    return ep, http, slept


def test_runpod_run_polls_until_completed():
    ep, http, slept = endpoint_with([
        FakeResp(200, {"id": "j1", "status": "IN_QUEUE"}),
        FakeResp(200, {"id": "j1", "status": "IN_PROGRESS"}),
        FakeResp(200, {"id": "j1", "status": "COMPLETED", "output": {"status": "ok"}, "executionTime": 1500, "delayTime": 9000}),
    ])
    res = ep.run({"action": "list_models"})
    assert res.output == {"status": "ok"} and (res.execution_ms, res.delay_ms) == (1500, 9000)
    (m1, u1, k1), (m2, u2, _), (m3, u3, _) = http.calls
    assert (m1, u1) == ("POST", "https://api.example/v2/img-endpoint/run") and k1["json"] == {"input": {"action": "list_models"}}
    assert k1["headers"]["Authorization"] == f"Bearer {KEY}" and k1["headers"]["User-Agent"].startswith("fuchikoma")
    assert (m2, u2) == (m3, u3) == ("GET", "https://api.example/v2/img-endpoint/status/j1")
    assert slept == [3, 3]
    assert KEY not in repr(ep)


def test_runpod_rejected_key_is_explained_without_the_key():
    ep, _, _ = endpoint_with([FakeResp(401, {"error": "unauthorized"})])
    with pytest.raises(ImageError, match="rejected IMAGE_RUNPOD_KEY") as e:
        ep.run({"action": "list_models"})
    assert KEY not in str(e.value)


def test_runpod_timeout_cancels_the_job():
    t = {"now": 0.0}

    def clock():
        t["now"] += 25
        return t["now"]

    ep, http, _ = endpoint_with([
        FakeResp(200, {"id": "j9", "status": "IN_QUEUE"}),
        FakeResp(200, {"id": "j9", "status": "IN_PROGRESS"}),
        FakeResp(200, {"id": "j9", "status": "IN_PROGRESS"}),
        FakeResp(200, {"id": "j9", "status": "CANCELLED"}),
    ], clock=clock)
    with pytest.raises(ImageError, match="cancelled"):
        ep.run({"action": "run_batch"})
    assert http.calls[-1][:2] == ("POST", "https://api.example/v2/img-endpoint/cancel/j9")


def test_runpod_failed_job_reports_its_error():
    ep, _, _ = endpoint_with([FakeResp(200, {"id": "j2", "status": "FAILED", "error": "CUDA out of memory"})])
    with pytest.raises(ImageError, match="ended FAILED: CUDA out of memory"):
        ep.run({"action": "run_batch"})


# --- usage ledger ---------------------------------------------------------------------


def test_ledger_counts_per_utc_day(tmp_path):
    now = {"t": 1_800_000_000.0}
    ledger = UsageLedger(tmp_path / "u.json", now=lambda: now["t"])
    ledger.add(3, 40.0)
    ledger.add(1, 2.5)
    assert ledger.get()["jobs"] == 4 and ledger.get()["gpu_seconds"] == 42.5
    now["t"] += 86_400
    assert ledger.get()["jobs"] == 0
    (tmp_path / "u.json").write_text("not json")
    assert ledger.get()["jobs"] == 0


# --- broker -----------------------------------------------------------------------------


def test_run_sends_the_contract_request_and_queues_previews(tmp_path):
    ep = FakeEndpoint()
    b = broker_for(tmp_path, ep, gpu_price_per_hour=0.72)
    reply = b.handle({"action": "run", "jobs": [{"id": "cat", "workflow": FLOW}]})
    assert reply["ok"] and reply["run_id"] == "fk-example-1"
    sent = ep.inputs[0]
    example = contract("run_batch.request.json")["input"]
    assert set(example) <= set(sent) and sent["action"] == "run_batch" and sent["run_id"] == "fk-test-1"
    assert sent["jobs"] == [{"id": "cat", "workflow": FLOW}]
    assert [i.name for i in b.to_post] == ["cat.jpg"] and b.to_post[0].data[:2] == b"\xff\xd8"
    assert base64.b64decode(reply["images"][0]["data_b64"]) == b.to_post[0].data
    assert reply["posted"] is True and reply["jobs_left_today"] == 39
    # 4 s execution + 1 s delay + 30 s idle allowance
    assert b.turn_seconds == 35 and b.summary() == "🖼 1 workflow, image GPU ≈35 s (≈$0.01)"


def test_run_without_previews_posts_the_contact_sheet(tmp_path):
    out = contract("run_batch.response.json")
    del out["previews"]
    b = broker_for(tmp_path, FakeEndpoint({"run_batch": out}))
    reply = b.handle({"action": "run", "jobs": [{"workflow": FLOW}]})
    assert [i["name"] for i in reply["images"]] == ["contact_sheet.jpg"] and len(b.to_post) == 1


def test_no_post_saves_but_does_not_queue(tmp_path):
    b = broker_for(tmp_path)
    reply = b.handle({"action": "run", "jobs": [{"workflow": FLOW}], "post": False})
    assert reply["ok"] and reply["images"] and not reply["posted"] and b.to_post == []


def test_partial_batch_is_passed_through(tmp_path):
    b = broker_for(tmp_path, FakeEndpoint({"run_batch": contract("run_batch.partial.response.json")}))
    reply = b.handle({"action": "run", "jobs": [{"id": i, "workflow": FLOW} for i in "abc"]})
    assert reply["partial"] is True and reply["errors"][0]["timed_out"] and reply["skipped"] == ["c"]


def test_caps_per_request_turn_day_and_calls(tmp_path):
    b = broker_for(tmp_path, max_jobs_per_request=2, max_jobs_per_turn=3, max_jobs_per_day=4, max_calls_per_turn=3)
    job = {"workflow": FLOW}
    assert "at most 2" in b.handle({"action": "run", "jobs": [job] * 3})["error"]
    assert b.handle({"action": "run", "jobs": [job] * 2})["ok"]
    assert "1 workflows left" in b.handle({"action": "run", "jobs": [job] * 2})["error"]
    assert b.handle({"action": "run", "jobs": [job]})["ok"]

    b2 = broker_for(tmp_path, max_jobs_per_request=2, max_jobs_per_turn=3, max_jobs_per_day=4, max_calls_per_turn=3)
    assert "1 left" in b2.handle({"action": "run", "jobs": [job] * 2})["error"]  # the day already used 3
    for _ in range(3):
        b2.handle({"action": "models"})
    assert "3 image-endpoint calls" in b2.handle({"action": "models"})["error"]


def test_only_allowed_actions_and_inputs(tmp_path):
    ep = FakeEndpoint()
    b = broker_for(tmp_path, ep)
    for req in (
        {"action": "download_model", "url": "https://huggingface.co/x"},
        {"action": "inspect"},
        "not an object",
        {"action": "run", "jobs": []},
        {"action": "run", "jobs": [{"workflow": "not a dict"}]},
        {"action": "fetch", "file": "../../etc/passwd"},
        {"action": "fetch", "file": "/abs/path.png"},
        {"action": "fetch", "file": "r/x.png", "max_side": 99999},
    ):
        reply = b.handle(req)
        assert reply["ok"] is False and reply["error"], req
    assert ep.inputs == []  # nothing reached the GPU


def test_oversized_workflow_is_refused(tmp_path):
    b = broker_for(tmp_path, max_workflow_bytes=100)
    assert "larger than" in b.handle({"action": "run", "jobs": [{"workflow": {"x": "y" * 200}}]})["error"]


def test_fetch_is_always_a_preview_and_queued(tmp_path):
    ep = FakeEndpoint()
    b = broker_for(tmp_path, ep)
    reply = b.handle({"action": "fetch", "file": "fk-example-1/cat.png", "max_side": 1024})
    assert reply["ok"] and ep.inputs == [{"action": "fetch_image", "file": "fk-example-1/cat.png", "max_side": 1024}]
    assert "raw" not in ep.inputs[0] and [i.name for i in b.to_post] == ["cat.jpg"]


def test_worker_errors_and_endpoint_errors_reach_pi(tmp_path):
    b = broker_for(tmp_path, FakeEndpoint({"run_batch": contract("error.response.json")}))
    reply = b.handle({"action": "run", "jobs": [{"workflow": FLOW}]})
    assert reply == {"ok": False, "error": "image worker: ValueError: run_batch requires a non-empty 'jobs' list"}
    b2 = broker_for(tmp_path, FakeEndpoint({"list_models": ImageError("the image endpoint returned HTTP 500")}))
    assert b2.handle({"action": "models"}) == {"ok": False, "error": "the image endpoint returned HTTP 500"}


def test_status_is_free(tmp_path):
    ep = FakeEndpoint()
    reply = broker_for(tmp_path, ep).handle({"action": "status"})
    assert reply["ok"] and reply["limits"]["jobs_per_day"] == 40 and ep.inputs == []


# --- socket + CLI, end to end -------------------------------------------------------------


def cli(sock_path, *args, cwd):
    env = {"PATH": os.environ["PATH"], "HOME": str(cwd)}
    if sock_path:
        env[SOCKET_ENV] = sock_path
    return subprocess.run([sys.executable, str(CLI), *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=60)


def test_cli_run_saves_images_and_queues_them(tmp_path):
    b = broker_for(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    (work / "cat.json").write_text(json.dumps(FLOW))
    with ImageSocket(b, None, tmp_root=str(tmp_path)) as sock:
        assert oct(os.stat(sock.dir).st_mode & 0o777) == "0o700"
        status = cli(sock.path, "status", cwd=work)
        run = cli(sock.path, "run", "cat.json", cwd=work)
        sock_dir = sock.dir
    assert status.returncode == 0 and json.loads(status.stdout)["limits"]["jobs_per_turn"] == 8
    assert run.returncode == 0, run.stderr
    summary = json.loads(run.stdout)
    assert summary["saved"] == ["images/fk-example-1/cat.jpg"] and summary["posted_to_chat_after_reply"] is True
    assert (work / "images" / "fk-example-1" / "cat.jpg").read_bytes()[:2] == b"\xff\xd8"
    assert len(b.to_post) == 1
    assert not os.path.exists(sock_dir)  # the socket only lives for the turn


def test_cli_reports_refusals_and_missing_socket(tmp_path):
    b = broker_for(tmp_path)
    with ImageSocket(b, None, tmp_root=str(tmp_path)) as sock:
        bad = cli(sock.path, "fetch", "../secret.png", cwd=tmp_path)
    assert bad.returncode == 1 and "fetch needs 'file'" in bad.stderr
    off = cli(None, "status", cwd=tmp_path)
    assert off.returncode == 1 and "not available" in off.stderr


def test_socket_refuses_other_users(tmp_path):
    path = str(tmp_path / "s.sock")
    server = _Server(path, broker_for(tmp_path), allowed_uids={os.getuid() + 12345})
    import threading

    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.connect(path)
            s.sendall(b'{"action": "status"}\n')
            assert json.loads(s.makefile().readline()) == {"ok": False, "error": "not allowed"}
    finally:
        server.shutdown()
        server.server_close()


# --- Pi's environment ------------------------------------------------------------------------


def test_pi_env_gets_only_the_socket_path(tmp_path):
    vol = Volume(tmp_path)
    cfg = PiConfig(model="x/y")
    env = build_env(vol, cfg, {"OPENROUTER_API_KEY": "sk-or-1234567890", "IMAGE_RUNPOD_KEY": KEY},
                    {SOCKET_ENV: "/tmp/fuchikoma-img-x/image.sock"})
    assert env[SOCKET_ENV] == "/tmp/fuchikoma-img-x/image.sock" and KEY not in env.values()
    with pytest.raises(ValueError, match="not allowed"):
        build_env(vol, cfg, {}, {"IMAGE_RUNPOD_KEY": KEY})
    cmd = build_command(PiConfig(model="x/y", run_as="pi"), tmp_path / "s.jsonl", "hi", env)
    assert f"{SOCKET_ENV}=/tmp/fuchikoma-img-x/image.sock" in cmd  # survives runuser


# --- Matrix m.image --------------------------------------------------------------------------


def test_upload_and_image_message_on_the_wire():
    png = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + (64).to_bytes(4, "big") + (32).to_bytes(4, "big") + b"\x08\x02\x00\x00\x00"
    http = FakeHTTP([FakeResp(200, {"content_uri": "mxc://hs/abc"}), FakeResp(200, {"event_id": "$img"})])
    client = MatrixClient("https://hs", "tok", session=http)
    assert PlainTransport(client, ROOM).send_image(ROOM, png, "image/png", "cat.png", "t1") == "$img"
    (m1, u1, k1), (m2, u2, k2) = http.calls
    assert (m1, u1) == ("POST", "https://hs/_matrix/media/v3/upload")
    assert k1["params"] == {"filename": "cat.png"} and k1["data"] == png and k1["headers"]["Content-Type"] == "image/png"
    assert k1["headers"]["Authorization"] == "Bearer tok"
    assert (m2, u2) == ("PUT", "https://hs/_matrix/client/v3/rooms/%21room%3Aexample.org/send/m.room.message/t1")
    assert k2["json"] == {"msgtype": "m.image", "body": "cat.png", "url": "mxc://hs/abc",
                          "info": {"mimetype": "image/png", "size": len(png), "w": 64, "h": 32}}


def test_image_info_reads_jpeg_size():
    data = base64.b64decode(contract("fetch_image.response.json")["data_b64"])
    assert image_info(data, "image/jpeg") == {"mimetype": "image/jpeg", "size": len(data), "w": 16, "h": 16}


# --- the Bot turn ------------------------------------------------------------------------------


def image_bot(tmp_path, fake, turn, **endpoint_kw):
    bot, _ = make_bot(tmp_path, fake, pi_turn=turn, env={"IMAGE_RUNPOD_KEY": KEY})
    bot.s.images = settings(gpu_price_per_hour=0.72)
    endpoint = FakeEndpoint(**endpoint_kw)
    bot.image_endpoint_factory = lambda s: endpoint
    return bot, endpoint


def test_turn_with_images_posts_reply_then_images(tmp_path):
    fake = FakeMatrix()
    fake.add("draw a cat")
    work = tmp_path / "work"
    work.mkdir()
    (work / "cat.json").write_text(json.dumps(FLOW))
    seen_env = {}

    def turn(vol, prompt):
        seen_env.update(bot.turn_env)
        r = cli(bot.turn_env[SOCKET_ENV], "run", "cat.json", cwd=work)
        assert r.returncode == 0, r.stderr
        return PiResult(True, "Here's your cat.", 0, "", False, 1.0)

    bot, endpoint = image_bot(tmp_path, fake, turn)
    result = bot.run()
    assert result["status"] == "ok" and result["images_posted"] == 1 and result["image_jobs"] == 1
    assert set(seen_env) == {SOCKET_ENV} and bot.turn_env == {}
    reply = fake.sent[0][1]
    assert reply.startswith("Here's your cat.") and "🖼 1 workflow, image GPU ≈35 s (≈$0.01)" in reply
    (data, mime, name), = fake.uploads
    assert mime == "image/jpeg" and name == "cat.jpg" and data[:2] == b"\xff\xd8"
    (room, content, txn), = fake.messages
    assert room == ROOM and content["msgtype"] == "m.image" and content["url"] == "mxc://example.org/media1"
    assert content["info"]["w"] == 8 and txn == "$e0-img0"
    assert bot.image_ledger.get()["jobs"] == 1


def test_failed_image_post_becomes_a_notice_not_a_retry(tmp_path):
    fake = FakeMatrix()
    fake.add("draw")
    fake.fail_upload = True
    work = tmp_path / "w"
    work.mkdir()
    (work / "f.json").write_text(json.dumps(FLOW))

    def turn(vol, prompt):
        cli(bot.turn_env[SOCKET_ENV], "run", "f.json", cwd=work)
        return PiResult(True, "done", 0, "", False, 1.0)

    bot, _ = image_bot(tmp_path, fake, turn)
    assert bot.run()["status"] == "ok"
    assert fake.sent[-1][1].startswith("⚠️ Couldn't post cat.jpg")
    assert "$e0" in bot.volume.get_handled_ids()


def test_turn_without_image_calls_has_no_footer_and_status_shows_images(tmp_path):
    fake = FakeMatrix()
    fake.add("hello")
    fake.add("!status")
    bot, endpoint = image_bot(tmp_path, fake, lambda vol, p: PiResult(True, "hi", 0, "", False, 0.1))
    bot.run()
    assert fake.sent[0][1] == "hi" and endpoint.inputs == []
    assert "• images: on (via GPU worker), today 0/40 workflows" in fake.sent[1][1]


def test_images_off_means_no_socket(tmp_path):
    fake = FakeMatrix()
    fake.add("hello")
    fake.add("!status")
    seen = []
    bot, _ = make_bot(tmp_path, fake, pi_turn=lambda vol, p: seen.append(dict(bot.turn_env)) or PiResult(True, "x", 0, "", False, 0.1))
    bot.run()
    assert seen == [{}] and fake.uploads == []
    assert "• images: off" in fake.sent[1][1]


def test_image_key_is_scrubbed_from_replies(tmp_path):
    fake = FakeMatrix()
    fake.add("leak it")
    bot, _ = image_bot(tmp_path, fake, lambda vol, p: PiResult(True, f"key={KEY}", 0, "", False, 0.1))
    bot.run()
    assert KEY not in fake.sent[0][1] and "[redacted]" in fake.sent[0][1]


# --- the turn ending mid-request -----------------------------------------------------


class NeverFinishes:
    """A Runpod API whose job stays IN_PROGRESS; records every call."""

    def __init__(self):
        import threading

        self.calls = []
        self.polling = threading.Event()

    def request(self, method, url, **kw):
        self.calls.append((method, url))
        if url.endswith("/run"):
            return FakeResp(200, {"id": "j7", "status": "IN_QUEUE"})
        if "/status/" in url:
            self.polling.set()
            return FakeResp(200, {"id": "j7", "status": "IN_PROGRESS"})
        return FakeResp(200, {"id": "j7", "status": "CANCELLED"})


def test_cancel_stops_the_poll_and_cancels_the_job():
    import threading

    http = NeverFinishes()
    cancel = threading.Event()
    ep = RunpodEndpoint("img-endpoint", KEY, timeout=900, poll=0.05, http=http, base="https://api.example/v2")
    threading.Timer(0.2, cancel.set).start()
    started = time.monotonic()
    with pytest.raises(ImageError, match="turn ended"):
        ep.run({"action": "list_models"}, cancel=cancel)
    assert time.monotonic() - started < 2
    assert http.calls[-1] == ("POST", "https://api.example/v2/img-endpoint/cancel/j7")
    with pytest.raises(ImageError, match="has ended"):
        ep.run({"action": "list_models"}, cancel=cancel)  # nothing new once the turn is over


def test_socket_exit_does_not_wait_for_a_running_image_job(tmp_path):
    http = NeverFinishes()
    endpoint = RunpodEndpoint("img-endpoint", KEY, timeout=900, poll=0.05, http=http, base="https://api.example/v2")
    broker = ImageBroker(settings(), endpoint, UsageLedger(tmp_path / "u.json"), "fk-test")
    sock = ImageSocket(broker, None, tmp_root=str(tmp_path)).__enter__()
    env = {"PATH": os.environ["PATH"], SOCKET_ENV: sock.path}
    proc = subprocess.Popen([sys.executable, str(CLI), "models"], cwd=tmp_path, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert http.polling.wait(10), "the request never reached the poll loop"
        started = time.monotonic()
        sock.__exit__(None, None, None)  # what the Bot does when the Pi turn ends
        assert time.monotonic() - started < 3
        assert ("POST", "https://api.example/v2/img-endpoint/cancel/j7") in http.calls
        _, err = proc.communicate(timeout=10)
        assert proc.returncode == 1 and "turn ended" in err
    finally:
        if proc.poll() is None:
            proc.kill()
