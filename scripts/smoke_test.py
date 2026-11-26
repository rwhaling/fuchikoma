#!/usr/bin/env python3
"""Smoke tests for a deployed fuchikoma. Standard library only.

    # 1. Relay only (FREE unless the secret is right; then it wakes Runpod):
    python3 scripts/smoke_test.py relay --bad-secret        # URL from RELAY_URL
    PUSH_SECRET=... python3 scripts/smoke_test.py relay

    # 2. Runpod job directly (COSTS a little: one cold start + sync, roughly
    #    10-60 s of CPU worker time, well under $0.01 on cpu3g at $0.10/hr):
    RUNPOD_KEY=... python3 scripts/smoke_test.py runpod   # endpoint from RUNPOD_ENDPOINT_ID

The runpod job does a normal catch-up: it answers any unanswered message
from you in the room. To test end to end, send a message in Element first.
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

from envfile import load_env_local

load_env_local()

# Cloudflare refuses Python's default "Python-urllib" User-Agent with a 403
# (error 1010), so every request sends an explicit one.
UA = {"User-Agent": "fuchikoma-smoke-test/1.0"}


def post(url, body, headers=None):
    req = urllib.request.Request(
        url,
        method="POST",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **UA, **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read() or b"{}"
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"body": raw[:200].decode(errors="replace")}


def get(url, headers):
    req = urllib.request.Request(url, headers={**UA, **headers})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def relay(args):
    if not args.url:
        sys.exit("pass the relay URL or set RELAY_URL in .env.local")
    secret = "definitely-wrong" if args.bad_secret else os.environ.get("PUSH_SECRET")
    if not secret:
        sys.exit("PUSH_SECRET is not set (or pass --bad-secret)")
    base = args.url.rstrip("/")
    try:
        with urllib.request.urlopen(urllib.request.Request(f"{base}/health", headers=UA), timeout=30) as r:
            print("health:", r.status, r.read().decode().strip())
    except urllib.error.HTTPError as e:
        sys.exit(f"health: {e.code} {e.read()[:200].decode(errors='replace')} (check RELAY_URL is just the base URL)")
    body = {
        "notification": {
            "event_id": "$smoke-test",
            "room_id": "!smoke:example.org",
            "devices": [{"app_id": "fuchikoma.relay", "pushkey": "fuchikoma-relay-1", "data": {"secret": secret}}],
        }
    }
    status, data = post(f"{base}/_matrix/push/v1/notify", body)
    print("notify:", status, data)
    expected = 401 if args.bad_secret else 200
    if status != expected:
        sys.exit(f"expected {expected}")
    if not args.bad_secret:
        print("relay accepted; it should have queued a Runpod job (check the endpoint's Requests tab)")


def runpod(args):
    key = os.environ.get("RUNPOD_KEY")
    ep = os.environ.get("RUNPOD_ENDPOINT_ID")
    if not key or not ep:
        sys.exit("RUNPOD_KEY and RUNPOD_ENDPOINT_ID must be set")
    headers = {"Authorization": f"Bearer {key}"}
    status, data = post(f"https://api.runpod.ai/v2/{ep}/run", {"input": {"source": "smoke", "reason": "manual"}}, headers)
    if status != 200:
        sys.exit(f"/run -> {status} {data}")
    job = data["id"]
    print("queued job", job)
    deadline = time.time() + args.wait
    while time.time() < deadline:
        st = get(f"https://api.runpod.ai/v2/{ep}/status/{job}", headers)
        print(" ", st.get("status"), f"delay={st.get('delayTime')}ms exec={st.get('executionTime')}ms")
        if st.get("status") in ("COMPLETED", "FAILED", "CANCELLED", "TIMED_OUT"):
            print(json.dumps(st.get("output") or st.get("error"), indent=2))
            sys.exit(0 if st["status"] == "COMPLETED" else 1)
        time.sleep(5)
    sys.exit(f"still running after {args.wait}s; job {job} continues on Runpod")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("relay")
    r.add_argument("url", nargs="?", default=os.environ.get("RELAY_URL"), help="relay base URL (default: RELAY_URL)")
    r.add_argument("--bad-secret", action="store_true", help="check that a wrong secret is refused (free)")
    p = sub.add_parser("runpod")
    p.add_argument("--wait", type=int, default=600)
    args = ap.parse_args()
    {"relay": relay, "runpod": runpod}[args.cmd](args)


if __name__ == "__main__":
    main()
