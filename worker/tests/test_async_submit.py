"""Tests for async batch submission (`run --async`), `job-status`, and `job-cancel`."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.images import ImageBroker, ImageError, ImageSettings, JobNotFound, RunpodEndpoint, UsageLedger

FLOW = {"1": {"class_type": "SaveImage", "inputs": {}}}


class FakeAsyncEndpoint:
    def __init__(self):
        self.submitted = []
        self.status_calls = []
        self.cancel_calls = []
        self.statuses: dict[str, dict] = {}
        self.raise_404: set[str] = set()

    def submit(self, job_input: dict) -> str:
        self.submitted.append(job_input)
        jid = f"job-async-{len(self.submitted)}"
        self.statuses[jid] = {"status": "IN_PROGRESS", "executionTime": 12000, "delayTime": 500}
        return jid

    def status(self, job_id: str) -> dict:
        self.status_calls.append(job_id)
        if job_id in self.raise_404:
            raise JobNotFound("the image endpoint returned HTTP 404")
        return dict(self.statuses[job_id])

    def cancel(self, job_id: str) -> dict:
        self.cancel_calls.append(job_id)
        self.statuses[job_id] = {"status": "CANCELLED", "executionTime": 0, "delayTime": 0}
        return {"status": "CANCELLED"}


def _broker(tmp_path: Path, **kwargs) -> tuple[ImageBroker, FakeAsyncEndpoint]:
    ep = FakeAsyncEndpoint()
    settings = ImageSettings(endpoint_id="ep-1", api_key="k-secret", **kwargs)
    ledger = UsageLedger(tmp_path / "usage.json", lambda: 1700000000.0)
    return ImageBroker(settings, ep, ledger, "fk-test"), ep


def test_status_reports_browse_mode_and_async_limits(tmp_path: Path):
    out = tmp_path / "outputs"
    out.mkdir()
    b_local, _ = _broker(tmp_path, outputs_dir=out)
    b_gpu, _ = _broker(tmp_path, outputs_dir=None)

    st_local = b_local.handle({"action": "status"})
    assert st_local["browse"] == "local"
    assert st_local["limits"]["async_jobs_per_request"] == 24
    assert st_local["limits"]["async_chunk_size"] == 8

    st_gpu = b_gpu.handle({"action": "status"})
    assert st_gpu["browse"] == "gpu"


def test_default_async_caps_accept_large_batch_and_chunk_into_budget_safe_jobs(tmp_path: Path):
    # Default ImageSettings (sync cap=4, async cap=24, chunk=8, daily=40)
    broker, ep = _broker(tmp_path)
    jobs = [{"id": f"img_{i:02d}", "workflow": FLOW} for i in range(20)]

    reply = broker.handle({"action": "submit", "jobs": jobs})
    assert reply["ok"] is True
    assert reply["run_id"] == "fk-test-1"
    assert reply["count"] == 20
    assert reply["chunks"] == 3
    assert reply["job_ids"] == ["job-async-1", "job-async-2", "job-async-3"]
    assert reply["jobs_left_today"] == 20
    # Chunk sizes: 8, 8, 4 — all writing into the same run_id
    assert [len(s["jobs"]) for s in ep.submitted] == [8, 8, 4]
    assert all(s["run_id"] == "fk-test-1" for s in ep.submitted)
    assert all(s["return_previews"] is False and s["contact_sheet"] is False for s in ep.submitted)
    assert broker.ledger.get()["jobs"] == 20
    assert broker.summary() == "🖼 20 queued async"

    # Submitting 10 more exceeds async_jobs_per_turn (24)
    over = broker.handle({"action": "submit", "jobs": [{"id": "x", "workflow": FLOW}] * 10})
    assert over["ok"] is False
    assert "4 workflows left" in over["error"]


def test_job_status_checks_ownership_caps_404_and_records_gpu_time_once(tmp_path: Path):
    broker, ep = _broker(tmp_path, gpu_price_per_hour=1.34, idle_seconds=30, max_status_checks_per_turn=3)

    # Unknown / foreign job IDs are refused
    foreign = broker.handle({"action": "job_status", "job_id": "some-other-job"})
    assert foreign["ok"] is False
    assert "unknown job" in foreign["error"]
    assert ep.status_calls == []

    # Submit a 10-image batch -> 2 chunks (8 + 2)
    sub = broker.handle({"action": "submit", "jobs": [{"id": f"j{i}", "workflow": FLOW} for i in range(10)]})
    run_id = sub["run_id"]
    j1, j2 = sub["job_ids"]

    # Mark both chunks COMPLETED and poll by run_id
    ep.statuses[j1] = {
        "status": "COMPLETED",
        "executionTime": 60000,
        "delayTime": 2000,
        "output": {"status": "ok", "run_id": run_id, "count": 8, "partial": False, "errors": [], "skipped": []},
    }
    ep.statuses[j2] = {
        "status": "COMPLETED",
        "executionTime": 20000,
        "delayTime": 1000,
        "output": {"status": "ok", "run_id": run_id, "count": 2, "partial": False, "errors": [], "skipped": []},
    }

    st1 = broker.handle({"action": "job_status", "job_id": run_id})
    assert st1["ok"] is True
    assert st1["status"] == "COMPLETED"
    assert st1["count"] == 10
    # GPU time recorded: chunk1 (60+2) + chunk2 (20, no queue delay) + 1x batch idle (30) = 112.0 s
    assert broker.ledger.get()["gpu_seconds"] == 112.0
    assert "image GPU ≈112 s" in broker.summary()

    # Polling a second time does NOT double-count GPU seconds
    st2 = broker.handle({"action": "job_status", "job_id": run_id})
    assert st2["ok"] is True
    assert broker.ledger.get()["gpu_seconds"] == 112.0

    # Expired job (404) gives a helpful hint pointing to ls --prefix <run_id>
    ep.raise_404.add(j1)
    st3 = broker.handle({"action": "job_status", "job_id": j1})
    assert st3["ok"] is False
    assert f"ls --prefix {run_id}" in st3["error"]

    # 4th check in the same turn hits max_status_checks_per_turn (3)
    st4 = broker.handle({"action": "job_status", "job_id": run_id})
    assert st4["ok"] is False
    assert "3 job-status checks" in st4["error"]


def test_job_cancel_only_cancels_submitted_jobs(tmp_path: Path):
    broker, ep = _broker(tmp_path)

    bad = broker.handle({"action": "job_cancel", "job_id": "foreign-id"})
    assert bad["ok"] is False
    assert ep.cancel_calls == []

    sub = broker.handle({"action": "submit", "jobs": [{"id": f"j{i}", "workflow": FLOW} for i in range(10)]})
    res = broker.handle({"action": "job_cancel", "job_id": sub["run_id"]})
    assert res["ok"] is True
    assert res["cancelled"] == sub["job_ids"]
    assert ep.cancel_calls == sub["job_ids"]


def test_runpod_endpoint_submit_status_404_and_cancel_http():
    calls = []

    class FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class FakeSession:
        def request(self, method, url, json=None, headers=None, timeout=None):
            calls.append((method, url))
            if method == "POST" and url.endswith("/run"):
                return FakeResp(200, {"id": "rp-123", "status": "IN_QUEUE"})
            if method == "GET" and url.endswith("/status/rp-404"):
                return FakeResp(404, {"error": "not found"})
            if method == "GET":
                return FakeResp(200, {"id": "rp-123", "status": "IN_PROGRESS", "executionTime": 5000})
            if method == "POST" and "/cancel/" in url:
                return FakeResp(200, {"status": "CANCELLED"})
            raise AssertionError(f"unexpected {method} {url}")

    ep = RunpodEndpoint("ep-1", "secret-key", http=FakeSession(), base="https://api.example/v2")
    assert ep.submit({"action": "run_batch", "jobs": []}) == "rp-123"
    assert ep.status("rp-123")["status"] == "IN_PROGRESS"
    with pytest.raises(JobNotFound):
        ep.status("rp-404")
    assert ep.cancel("rp-123")["status"] == "CANCELLED"


def test_failed_second_chunk_keeps_first_chunk_tracked_charged_and_cancellable(tmp_path: Path):
    broker, ep = _broker(tmp_path)
    orig_submit = ep.submit

    def flaky_submit(job_input: dict) -> str:
        if len(ep.submitted) == 1:
            raise ImageError("the image endpoint returned HTTP 500")
        return orig_submit(job_input)

    ep.submit = flaky_submit  # type: ignore[method-assign]
    reply = broker.handle({"action": "submit", "jobs": [{"id": f"j{i}", "workflow": FLOW} for i in range(20)]})
    assert reply["ok"] is False
    assert "queued 1 of 3 chunks (8 workflows) as fk-test-1" in reply["error"]
    assert "HTTP 500" in reply["error"]
    # First chunk IS charged to the daily ledger, tracked in AsyncJobStore, and cancellable!
    assert broker.ledger.get()["jobs"] == 8
    assert broker.turn_jobs == 8
    cancel = broker.handle({"action": "job_cancel", "job_id": "fk-test-1"})
    assert cancel["ok"] is True
    assert cancel["cancelled"] == ["job-async-1"]


def test_mixed_outcomes_report_partial_and_accurate_gpu_time(tmp_path: Path):
    """Regression test for:
    - deterministic PARTIAL status on (COMPLETED, COMPLETED, CANCELLED)
    - accurate 3-chunk GPU-time accounting (~460 s, not ~1,150 s).
    """
    broker, ep = _broker(tmp_path, idle_seconds=30)
    sub = broker.handle({"action": "submit", "jobs": [{"id": f"j{i}", "workflow": FLOW} for i in range(20)]})
    run_id = sub["run_id"]
    j1, j2, j3 = sub["job_ids"]

    ep.statuses[j1] = {
        "status": "COMPLETED",
        "executionTime": 200_000,
        "delayTime": 30_000,
        "output": {"status": "ok", "run_id": run_id, "count": 8, "partial": False, "errors": [], "skipped": []},
    }
    ep.statuses[j2] = {
        "status": "COMPLETED",
        "executionTime": 200_000,
        "delayTime": 230_000,  # queue wait behind chunk 1 — must NOT be double-counted
        "output": {"status": "ok", "run_id": run_id, "count": 8, "partial": False, "errors": [], "skipped": []},
    }
    ep.statuses[j3] = {
        "status": "CANCELLED",
        "executionTime": 0,  # cancelled before running — must contribute 0 s
        "delayTime": 400_000,
    }

    st = broker.handle({"action": "job_status", "job_id": run_id})
    assert st["ok"] is True
    assert st["status"] == "PARTIAL"
    assert st["partial"] is True
    assert st["chunk_counts"] == {"CANCELLED": 1, "COMPLETED": 2}
    # 200s (c1 exec) + 30s (c1 cold delay) + 200s (c2 exec) + 0s (c3 cancelled) + 30s (1x idle) = 460.0s
    assert broker.ledger.get()["gpu_seconds"] == 460.0

