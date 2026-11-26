"""Runpod Serverless entry point.

Input (all optional): {"source": "matrix", "reason": "push"|"keepalive"|"manual", "event_id": "..."}
Every job does the same thing: catch up on the room. The event_id is only
logged; the sync decides what to answer.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.app import log, run_job  # noqa: E402


def handler(job):
    inp = job.get("input") or {}
    log(f"job {job.get('id')} reason={inp.get('reason')} event={inp.get('event_id')}")
    return run_job(job)


if __name__ == "__main__":
    import runpod

    runpod.serverless.start({"handler": handler})
