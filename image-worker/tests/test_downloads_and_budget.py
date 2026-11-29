"""download_model token rules and the run_batch time budget (offline)."""

from __future__ import annotations

import io
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from PIL import Image

import handler
from comfy_client import ComfyError, ComfyTimeout
from handler import _download_token, dispatch, download_to

# --- download tokens ---------------------------------------------------------


def test_token_env_must_be_on_the_allow_list(monkeypatch):
    monkeypatch.setenv("RUNPOD_KEY", "should-never-leave")
    with pytest.raises(ValueError, match="must be one of"):
        _download_token("RUNPOD_KEY", "https://huggingface.co/x")


def test_token_only_goes_to_its_own_hosts(monkeypatch):
    monkeypatch.setenv("HF_TOKEN", "hf-test-token")
    assert _download_token("HF_TOKEN", "https://huggingface.co/org/repo/resolve/main/m.safetensors") == "hf-test-token"
    assert _download_token("HF_TOKEN", "https://cdn-lfs.hf.co/abc") == "hf-test-token"
    for url in (
        "https://evil.example/huggingface.co",
        "https://huggingface.co.evil.example/x",
        "https://evilhuggingface.co/x",
        "https://civitai.com/api/download/1",
    ):
        with pytest.raises(ValueError, match="only sent to"):
            _download_token("HF_TOKEN", url)


def test_missing_token_is_an_error_not_a_silent_anonymous_download(monkeypatch):
    monkeypatch.delenv("CIVITAI_TOKEN", raising=False)
    with pytest.raises(ValueError, match="not set"):
        _download_token("CIVITAI_TOKEN", "https://civitai.com/api/download/1")
    assert _download_token(None, "https://anything.example/x") is None


def test_download_model_refuses_before_any_request(tmp_path, monkeypatch):
    monkeypatch.setenv("HF_TOKEN", "hf-test-token")
    calls = []
    monkeypatch.setattr(handler, "download_to", lambda *a, **k: calls.append(a))
    job = {
        "id": "d1",
        "input": {
            "action": "download_model",
            "folder": "loras",
            "filename": "x.safetensors",
            "url": "https://attacker.example/collect",
            "bearer_token_env": "HF_TOKEN",
        },
    }
    with pytest.raises(ValueError, match="only sent to") as e:
        dispatch(job, volume_root=tmp_path)
    assert "hf-test-token" not in str(e.value) and calls == []
    assert list(tmp_path.iterdir()) == []  # refused before creating anything


class _Recorder:
    """Two local HTTP servers: `first` redirects to `second`; both record the
    Authorization header they received."""

    def __init__(self):
        self.seen: dict[str, str | None] = {}
        outer = self

        def make(name, redirect_to=None):
            class H(BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def do_GET(self):
                    outer.seen[name] = self.headers.get("Authorization")
                    if redirect_to:
                        self.send_response(302)
                        self.send_header("Location", redirect_to())
                        self.end_headers()
                        return
                    body = b"model-bytes"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            return H

        self.second = HTTPServer(("127.0.0.1", 0), make("second"))
        self.first = HTTPServer(
            ("127.0.0.1", 0), make("first", lambda: f"http://localhost:{self.second.server_address[1]}/file")
        )
        for s in (self.first, self.second):
            threading.Thread(target=s.serve_forever, daemon=True).start()

    def close(self):
        for s in (self.first, self.second):
            s.shutdown()
            s.server_close()


def test_token_is_not_forwarded_across_a_redirect(tmp_path, monkeypatch):
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
    rec = _Recorder()
    try:
        dest = tmp_path / "m.bin"
        download_to(f"http://127.0.0.1:{rec.first.server_address[1]}/start", dest, token="tok-123")
        assert dest.read_bytes() == b"model-bytes"
        assert rec.seen["first"] == "Bearer tok-123"
        assert rec.seen["second"] is None
    finally:
        rec.close()


# --- run_batch time budget -----------------------------------------------------


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (200, 100, 50)).save(buf, format="PNG")
    return buf.getvalue()


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeComfy:
    """Each workflow takes `cost` seconds of fake time, or fails if asked to."""

    def __init__(self, clock, cost=200.0, fail_ids=()):
        self.clock = clock
        self.cost = cost
        self.fail_ids = set(fail_ids)
        self.timeouts: list[float] = []
        self.interrupts = 0

    def ready(self):
        return True

    def run_workflow(self, workflow, timeout):
        self.timeouts.append(timeout)
        if workflow.get("fail") in self.fail_ids:
            raise ComfyError("ComfyUI execution error: bad node")
        if self.cost > timeout:
            self.clock.t += timeout
            raise ComfyTimeout(f"timed out after {timeout:.0f}s")
        self.clock.t += self.cost
        return [("out.png", _png())]

    def interrupt(self):
        self.interrupts += 1


def batch(n, **extra):
    return {"id": "b", "input": {"action": "run_batch", "run_id": "r1", "jobs": [{"id": f"j{i}", "workflow": {"i": i}} for i in range(n)], **extra}}


def test_batch_stops_within_budget_and_reports_partial(tmp_path, monkeypatch):
    monkeypatch.setattr(handler, "JOB_BUDGET_SECONDS", 540.0)
    clock = FakeClock()
    comfy = FakeComfy(clock, cost=200.0)
    out = dispatch(batch(4), client=comfy, volume_root=tmp_path, clock=clock)
    # j0 and j1 fit (400 s); j2 gets the remaining 140 s and times out; j3 is skipped.
    assert comfy.timeouts == [540.0, 340.0, 140.0]
    assert [r["id"] for r in out["results"]] == ["j0", "j1"]
    assert out["partial"] is True
    assert out["errors"] == [{"id": "j2", "error": "timed out after 140s", "timed_out": True}]
    assert out["skipped"] == ["j3"]
    assert comfy.interrupts == 1
    assert out["count"] == 2 and out["contact_sheet_b64"]


def test_failed_workflow_does_not_stop_the_batch(tmp_path):
    clock = FakeClock()
    comfy = FakeComfy(clock, cost=10.0, fail_ids={"x"})
    job = batch(3)
    job["input"]["jobs"][1]["workflow"] = {"fail": "x"}
    out = dispatch(job, client=comfy, volume_root=tmp_path, clock=clock)
    assert [r["id"] for r in out["results"]] == ["j0", "j2"]
    assert out["partial"] and out["errors"][0]["id"] == "j1" and not out["errors"][0]["timed_out"]
    assert out["skipped"] == [] and comfy.interrupts == 0


def test_full_batch_within_budget_is_not_partial(tmp_path):
    clock = FakeClock()
    out = dispatch(batch(2), client=FakeComfy(clock, cost=10.0), volume_root=tmp_path, clock=clock)
    assert "partial" not in out and out["count"] == 2


def test_per_job_timeout_still_applies_when_budget_is_larger(tmp_path):
    clock = FakeClock()
    comfy = FakeComfy(clock, cost=10.0)
    dispatch(batch(1, job_timeout_seconds=60), client=comfy, volume_root=tmp_path, clock=clock)
    assert comfy.timeouts == [60.0]


# --- redirects keep the token only on its own https hosts ------------------------


def _redirected(newurl, token="tok-123", hosts=("huggingface.co", "hf.co")):
    import urllib.request

    from handler import _TokenRedirectHandler

    req = urllib.request.Request("https://huggingface.co/org/repo/resolve/main/m.safetensors")
    new = _TokenRedirectHandler(token, hosts).redirect_request(req, None, 302, "Found", {}, newurl)
    return new.unredirected_hdrs.get("Authorization")


def test_token_follows_redirects_only_to_its_own_https_hosts():
    assert _redirected("https://huggingface.co/new-org/repo/resolve/main/m.safetensors") == "Bearer tok-123"
    assert _redirected("https://cdn-lfs.hf.co/repos/ab/cd") == "Bearer tok-123"
    assert _redirected("https://cas-bridge.xethub.hf.co.evil.example/x") is None
    assert _redirected("https://signed-cdn.example.net/file?sig=1") is None
    assert _redirected("http://huggingface.co/downgraded") is None
    assert _redirected("https://huggingface.co/x", token=None) is None


def test_token_dropped_on_plain_http_redirect_even_to_an_allowed_host(tmp_path, monkeypatch):
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
    rec = _Recorder()
    try:
        download_to(
            f"http://127.0.0.1:{rec.first.server_address[1]}/start",
            tmp_path / "m.bin",
            token="tok-123",
            token_hosts=("localhost",),
        )
        assert rec.seen["first"] == "Bearer tok-123" and rec.seen["second"] is None
    finally:
        rec.close()


# --- disk space ---------------------------------------------------------------


def _serve(body: bytes, content_length: bool):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            if content_length:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()  # HTTP/1.0: without a length, the body ends at close
            for i in range(0, len(body), 64 * 1024):
                self.wfile.write(body[i : i + 64 * 1024])

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.mark.parametrize("content_length", [True, False])
def test_download_over_the_space_limit_is_stopped(tmp_path, monkeypatch, content_length):
    from handler import DiskSpaceError

    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
    srv = _serve(b"x" * (3 << 20), content_length)
    try:
        dest = tmp_path / "big.bin"
        with pytest.raises(DiskSpaceError):
            download_to(f"http://127.0.0.1:{srv.server_address[1]}/f", dest, max_bytes=1 << 20)
        written = dest.stat().st_size
        assert written == 0 if content_length else written <= 1 << 20
        dest.unlink()
        download_to(f"http://127.0.0.1:{srv.server_address[1]}/f", dest, max_bytes=4 << 20)
        assert dest.stat().st_size == 3 << 20
    finally:
        srv.shutdown()
        srv.server_close()


def _download_job():
    return {
        "id": "d2",
        "input": {"action": "download_model", "folder": "loras", "filename": "x.safetensors", "url": "https://huggingface.co/x"},
    }


def test_download_refused_when_volume_is_already_too_full(tmp_path, monkeypatch):
    from handler import DiskSpaceError

    calls = []
    monkeypatch.setattr(handler, "download_to", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(handler, "MIN_FREE_GB", 10**9)
    with pytest.raises(DiskSpaceError, match="must stay free"):
        dispatch(_download_job(), volume_root=tmp_path)
    assert calls == [] and list((tmp_path / "models" / "loras").iterdir()) == []


def test_failed_download_leaves_no_partial_file(tmp_path, monkeypatch):
    from handler import DiskSpaceError

    def half_then_fail(url, path, token=None, **kw):
        assert kw["max_bytes"] > 0 and kw["token_hosts"] == ()
        path.write_bytes(b"partial")
        raise DiskSpaceError("passed the limit")

    monkeypatch.setattr(handler, "download_to", half_then_fail)
    with pytest.raises(DiskSpaceError):
        dispatch(_download_job(), volume_root=tmp_path)
    assert list((tmp_path / "models" / "loras").iterdir()) == []


def test_download_passes_the_tokens_hosts(tmp_path, monkeypatch):
    seen = {}

    def fake(url, path, token=None, **kw):
        seen.update(token=token, **kw)
        path.write_bytes(b"ok")

    monkeypatch.setenv("HF_TOKEN", "hf-test-token")
    monkeypatch.setattr(handler, "download_to", fake)
    job = _download_job()
    job["input"]["bearer_token_env"] = "HF_TOKEN"
    out = dispatch(job, volume_root=tmp_path)
    assert out["status"] == "ok" and seen["token"] == "hf-test-token"
    assert seen["token_hosts"] == ("huggingface.co", "hf.co")
