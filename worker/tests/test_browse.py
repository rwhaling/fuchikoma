"""Browsing saved outputs: `list` and `fetch_batch` through the broker, the
`ls` / `fetch-batch` commands, and paced posting. Offline: the image endpoint
is FakeEndpoint, answering with contracts/image-worker/ examples."""

from __future__ import annotations

import json

import pytest

from core.images import SOCKET_ENV, ImageSocket, JobResult
from core.pi_runner import PiResult

from test_images import FakeEndpoint, broker_for, cli, contract, image_bot
from test_matrix_and_bot import FakeMatrix

FILES = ["run-a/img_01_v2.png", "run-a/img_02_v2.png"]


# --- list ---------------------------------------------------------------------------


def test_list_runs_and_files(tmp_path):
    ep = FakeEndpoint()
    b = broker_for(tmp_path, ep)
    runs = b.handle({"action": "list"})
    assert runs["ok"] and runs["mode"] == "runs" and runs["runs"][0]["name"] == "run-b"
    files = b.handle({"action": "list", "prefix": "run-", "glob": "*_v2.png", "offset": 0, "limit": 2})
    assert files["mode"] == "files" and files["total"] == 3 and [f["path"] for f in files["files"]] == FILES
    # What the broker sent has every field of the contract's request.
    for sent, example in zip(ep.inputs, ("list_outputs.runs", "list_outputs.files")):
        assert set(contract(f"{example}.request.json")["input"]) <= set(sent)
    assert ep.inputs[1] == {"action": "list_outputs", "prefix": "run-", "glob": "*_v2.png", "offset": 0, "limit": 2}
    assert b.ledger.get()["jobs"] == 0  # browsing isn't a workflow


@pytest.mark.parametrize("req", [
    {"prefix": "../x"}, {"prefix": "/abs"}, {"prefix": "a/../../b"}, {"prefix": 3},
    {"glob": "run-a/*.png"}, {"offset": -1}, {"offset": "2"}, {"limit": 0}, {"limit": 201}, {"limit": True},
])
def test_list_refusals_never_reach_the_gpu(tmp_path, req):
    ep = FakeEndpoint()
    reply = broker_for(tmp_path, ep).handle({"action": "list", **req})
    assert reply["ok"] is False and ep.inputs == []


# --- fetch_batch ----------------------------------------------------------------------


def test_fetch_batch_queues_images_in_order_with_delays(tmp_path):
    ep = FakeEndpoint()
    b = broker_for(tmp_path, ep)
    reply = b.handle({"action": "fetch_batch", "files": FILES + ["run-a/missing.png"], "delay": 5})
    assert reply["ok"] and reply["count"] == 2 and reply["partial"] is True
    assert reply["errors"] == [{"file": "run-a/missing.png", "error": "not found"}]
    assert [i["file"] for i in reply["images"]] == FILES and reply["delay"] == 5
    sent = ep.inputs[0]
    assert set(contract("fetch_batch.request.json")["input"]) <= set(sent) and sent["max_side"] == 1280
    assert [(p.name, p.delay_before) for p in b.to_post] == [("img_01_v2.jpg", 0.0), ("img_02_v2.jpg", 5.0)]
    assert b.drip_seconds == 5 and b.browse_images == 2 and b.ledger.get()["jobs"] == 0
    assert b.summary().startswith("🖼 2 saved images, image GPU ≈")

    # A second page in the same turn waits before its first image too.
    b.handle({"action": "fetch_batch", "files": FILES, "delay": 3})
    assert [p.delay_before for p in b.to_post] == [0.0, 5.0, 3.0, 3.0] and b.drip_seconds == 11


def test_fetch_batch_without_posting(tmp_path):
    b = broker_for(tmp_path)
    reply = b.handle({"action": "fetch_batch", "files": FILES, "delay": 10, "post": False})
    assert reply["ok"] and reply["images"] and reply["posted"] is False and reply["delay"] == 0
    assert b.to_post == [] and b.drip_seconds == 0


@pytest.mark.parametrize("req", [
    {"files": []}, {"files": "run-a/x.png"}, {"files": ["../x.png"]}, {"files": ["/etc/passwd"]},
    {"files": ["a/../../x.png"]}, {"files": [f"r/{i}.png" for i in range(11)]},
    {"files": FILES, "delay": 16}, {"files": FILES, "delay": -1}, {"files": FILES, "delay": True},
    {"files": FILES, "delay": "5"}, {"files": FILES, "max_side": 100}, {"files": FILES, "max_side": 9999},
])
def test_fetch_batch_refusals_never_reach_the_gpu(tmp_path, req):
    ep = FakeEndpoint()
    reply = broker_for(tmp_path, ep).handle({"action": "fetch_batch", **req})
    assert reply["ok"] is False and ep.inputs == []


def test_browse_image_cap_counts_fetch_and_fetch_batch(tmp_path):
    ep = FakeEndpoint()
    b = broker_for(tmp_path, ep, max_browse_images_per_turn=3)
    assert b.handle({"action": "fetch", "file": "fk-example-1/cat.png"})["ok"]
    assert b.handle({"action": "fetch_batch", "files": FILES})["ok"]
    reply = b.handle({"action": "fetch_batch", "files": FILES[:1]})
    assert reply == {"ok": False, "error": "this turn can fetch 0 more images (asked for 1)"}
    assert len(ep.inputs) == 2


class EveryFile(FakeEndpoint):
    """fetch_batch returns an image for every requested file."""

    def run(self, job_input, cancel=None):
        if job_input["action"] != "fetch_batch":
            return super().run(job_input, cancel)
        self.inputs.append(job_input)
        data = contract("fetch_batch.response.json")["images"][0]["data_b64"]
        images = [{"file": f, "mime": "image/jpeg", "data_b64": data} for f in job_input["files"]]
        out = {"status": "ok", "count": len(images), "partial": False, "images": images, "errors": [], "skipped": []}
        return JobResult("job-2", out, 500, 0)


def test_drip_budget_is_checked_before_the_gpu(tmp_path):
    ep = EveryFile()
    b = broker_for(tmp_path, ep, max_drip_seconds=20)
    files = [f"run-a/{i}.png" for i in range(6)]
    reply = b.handle({"action": "fetch_batch", "files": files, "delay": 5})  # 5 gaps x 5 s = 25 s
    assert reply["ok"] is False and "20 s posting budget" in reply["error"] and ep.inputs == []
    assert b.handle({"action": "fetch_batch", "files": files[:5], "delay": 5})["ok"]  # 4 gaps = 20 s
    assert b.drip_seconds == 20 and len(ep.inputs) == 1
    assert b.handle({"action": "fetch_batch", "files": files[:1], "delay": 1})["ok"] is False  # 21 s
    assert b.handle({"action": "fetch_batch", "files": files[:1], "delay": 0})["ok"]  # no wait: fits


def test_status_lists_browse_limits(tmp_path):
    limits = broker_for(tmp_path).handle({"action": "status"})["limits"]
    assert limits["browse_images_per_turn"] == 10 and limits["fetch_batch_files"] == 10
    assert limits["post_delay_seconds"] == 15 and limits["drip_seconds_per_turn"] == 120


# --- the commands, end to end ---------------------------------------------------------


def test_cli_ls_and_fetch_batch(tmp_path):
    b = broker_for(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    with ImageSocket(b, None, tmp_root=str(tmp_path)) as sock:
        runs = cli(sock.path, "ls", cwd=work)
        files = cli(sock.path, "ls", "--prefix", "run-", "--glob", "*_v2.png", "--limit", "2", cwd=work)
        batch = cli(sock.path, "fetch-batch", "--delay", "4", *FILES, cwd=work)
    assert runs.returncode == 0 and json.loads(runs.stdout)["mode"] == "runs"
    assert files.returncode == 0 and json.loads(files.stdout)["total"] == 3
    assert batch.returncode == 0, batch.stderr
    summary = json.loads(batch.stdout)
    assert "data_b64" not in batch.stdout  # no base64 dumped into Pi's context
    assert summary["saved"] == ["images/browse/run-a/img_01_v2.jpg", "images/browse/run-a/img_02_v2.jpg"]
    assert summary["count"] == 2 and summary["seconds_between_images"] == 4 and summary["posted_to_chat_after_reply"]
    assert (work / "images" / "browse" / "run-a" / "img_02_v2.jpg").read_bytes()[:2] == b"\xff\xd8"
    assert [p.delay_before for p in b.to_post] == [0.0, 4.0]


def test_cli_refusal_is_readable(tmp_path):
    with ImageSocket(broker_for(tmp_path), None, tmp_root=str(tmp_path)) as sock:
        r = cli(sock.path, "fetch-batch", "--delay", "30", *FILES, cwd=tmp_path)
    assert r.returncode == 1 and "delay must be from 0 to 15" in r.stderr


# --- paced posting in the Bot ------------------------------------------------------------


def paced_bot(tmp_path, fake, delay, files):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    slept = []

    def turn(vol, prompt):
        r = cli(bot.turn_env[SOCKET_ENV], "fetch-batch", "--delay", str(delay), *files, cwd=work)
        assert r.returncode == 0, r.stderr
        return PiResult(True, f"Showing 1–{len(files)} — reply 'next' for more", 0, "", False, 1.0)

    bot, endpoint = image_bot(tmp_path, fake, turn)
    bot.sleep = slept.append
    return bot, slept


def test_images_are_posted_individually_and_paced(tmp_path):
    fake = FakeMatrix()
    fake.add("show me 2, 5 seconds apart")
    bot, slept = paced_bot(tmp_path, fake, 5, FILES)
    result = bot.run()
    assert result["images_posted"] == 2 and slept == [5.0]  # between images, not before or after
    assert fake.sent[0][1].startswith("Showing 1–2") and "🖼 2 saved images" in fake.sent[0][1]
    assert [c["body"] for _, c, _ in fake.messages] == ["img_01_v2.jpg", "img_02_v2.jpg"]
    assert all(c["msgtype"] == "m.image" for _, c, _ in fake.messages)
    assert bot.image_ledger.get()["jobs"] == 0


def test_no_delay_means_no_sleep(tmp_path):
    fake = FakeMatrix()
    fake.add("show me 2")
    bot, slept = paced_bot(tmp_path, fake, 0, FILES)
    bot.run()
    assert slept == [] and len(fake.messages) == 2


def test_failed_upload_mid_batch_keeps_going(tmp_path):
    fake = FakeMatrix()
    fake.add("show me 2, 3 seconds apart")
    calls = {"n": 0}
    real_upload = fake.upload

    def flaky_upload(data, content_type, filename):
        calls["n"] += 1
        if calls["n"] == 1:
            from adapters.matrix_plain import MatrixError

            raise MatrixError(500, "M_UNKNOWN", "media store hiccup")
        return real_upload(data, content_type, filename)

    fake.upload = flaky_upload
    bot, slept = paced_bot(tmp_path, fake, 3, FILES)
    assert bot.run()["status"] == "ok"
    assert slept == [3.0] and [c["body"] for _, c, _ in fake.messages] == ["img_02_v2.jpg"]
    assert any(b.startswith("⚠️ Couldn't post img_01_v2.jpg") for _, b, _ in fake.sent)
