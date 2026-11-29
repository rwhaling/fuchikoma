"""Tests for fire-and-forget async batch submission (`run --async` / `job-status`)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.images import ImageBroker, ImageSettings, RunpodEndpoint, UsageLedger

FLOW = {"1": {"class_type": "SaveImage", "inputs": {}}}


class FakeAsyncEndpoint:
    def __init__(self):
        self.submitted = []
        self.status_calls = []
        self.next_status = {
            "status": "IN_PROGRESS",
            "executionTime": 12000,
            "delayTime": 500,
        }

    def submit(self, job_input: dict) -> str:
        self.submitted.append(job_input)
        return f"job-async-{len(self.submitted)}"

    def status(self, job_id: str) -> dict:
        self.status_calls.append(job_id)
        return dict(self.next_status)


def _broker(tmp_path: Path, **kwargs) -> tuple[ImageBroker, FakeAsyncEndpoint]:
    ep = FakeAsyncEndpoint()
    settings = ImageSettings(endpoint_id="ep-1", api_key="k-secret", **kwargs)
    ledger = UsageLedger(tmp_path / "usage.json", lambda: 1700000000.0)
    return ImageBroker(settings, ep, ledger, "fk-test"), ep


def test_submit_queues_without_polling_and_tracks_caps(tmp_path: Path):
    broker, ep = _broker(tmp_path, max_jobs_per_request=40, max_jobs_per_turn=40, max_jobs_per_day=50)
    jobs = [{"id": f"img_{i:02d}", "workflow": FLOW} for i in range(30)]

    reply = broker.handle({"action": "submit", "jobs": jobs})
    assert reply["ok"] is True
    assert reply["job_id"] == "job-async-1"
    assert reply["run_id"] == "fk-test-1"
    assert reply["count"] == 30
    assert reply["status"] == "IN_QUEUE"
    assert reply["jobs_left_today"] == 20
    assert len(ep.submitted) == 1
    assert ep.submitted[0]["action"] == "run_batch"
    assert ep.submitted[0]["return_previews"] is False
    assert ep.submitted[0]["contact_sheet"] is False
    assert broker.ledger.get()["jobs"] == 30
    assert broker.summary() == "🖼 30 queued async"

    # Submitting another 25 exceeds the 50/day cap (and 40/turn cap)
    over = broker.handle({"action": "submit", "jobs": [{"id": "x", "workflow": FLOW}] * 25})
    assert over["ok"] is False
    assert "left" in over["error"]
    assert len(ep.submitted) == 1


def test_job_status_validates_id_and_returns_progress(tmp_path: Path):
    broker, ep = _broker(tmp_path)

    bad = broker.handle({"action": "job_status", "job_id": "../etc/passwd"})
    assert bad["ok"] is False
    assert ep.status_calls == []

    st = broker.handle({"action": "job_status", "job_id": "job-async-1"})
    assert st["ok"] is True
    assert st["status"] == "IN_PROGRESS"
    assert st["execution_ms"] == 12000
    assert st["delay_ms"] == 500

    ep.next_status = {
        "status": "COMPLETED",
        "executionTime": 45000,
        "delayTime": 1000,
        "output": {"status": "ok", "run_id": "fk-test-1", "count": 30, "partial": False, "errors": [], "skipped": []},
    }
    done = broker.handle({"action": "job_status", "job_id": "job-async-1"})
    assert done["ok"] is True
    assert done["status"] == "COMPLETED"
    assert done["run_id"] == "fk-test-1"
    assert done["count"] == 30
    assert done["partial"] is False


def test_runpod_endpoint_submit_and_status_http():
    calls = []

    class FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class FakeSession:
        def request(self, method, url, json=None, headers=None, timeout=None):
            calls.append((method, url, json))
            if method == "POST":
                return FakeResp(200, {"id": "rp-123", "status": "IN_QUEUE"})
            return FakeResp(200, {"id": "rp-123", "status": "IN_PROGRESS", "executionTime": 5000})

    ep = RunpodEndpoint("ep-1", "secret-key", http=FakeSession(), base="https://api.example/v2")
    jid = ep.submit({"action": "run_batch", "jobs": []})
    assert jid == "rp-123"
    st = ep.status("rp-123")
    assert st["status"] == "IN_PROGRESS"
    assert calls[0][0] == "POST" and calls[0][1].endswith("/ep-1/run")
    assert calls[1][0] == "GET" and calls[1][1].endswith("/ep-1/status/rp-123")
