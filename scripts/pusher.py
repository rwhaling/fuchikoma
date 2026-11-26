#!/usr/bin/env python3
"""List, register or delete the bot's HTTP pusher on matrix.org.

The worker also registers the pusher itself on every run when RELAY_PUSH_URL
and PUSH_SECRET are set, so this script is for inspection and manual setup.
Standard library only. Secrets come from the environment and are never printed.

    export MATRIX_ACCESS_TOKEN=...   # the BOT's token
    python3 scripts/pusher.py list
    PUSH_SECRET=... python3 scripts/pusher.py set https://fuchikoma-relay.<you>.workers.dev/_matrix/push/v1/notify
    python3 scripts/pusher.py delete

Free: these are Matrix API calls, no Runpod or Cloudflare charges.
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

from envfile import load_env_local

load_env_local()

HS = os.environ.get("MATRIX_HOMESERVER", "https://matrix-client.matrix.org")
APP_ID = "fuchikoma.relay"
PUSHKEY = "fuchikoma-relay-1"


def call(method, path, body=None):
    token = os.environ.get("MATRIX_ACCESS_TOKEN")
    if not token:
        sys.exit("MATRIX_ACCESS_TOKEN (the bot's token) is not set")
    req = urllib.request.Request(
        f"{HS}/_matrix/client/v3{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "fuchikoma-pusher/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        sys.exit(f"{method} {path} -> {e.code} {e.read()[:300].decode(errors='replace')}")


def redact(pusher):
    p = json.loads(json.dumps(pusher))
    if "secret" in p.get("data", {}):
        p["data"]["secret"] = "[set]"
    return p


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    s = sub.add_parser("set")
    s.add_argument("url", help="relay notify URL ending in /_matrix/push/v1/notify")
    sub.add_parser("delete")
    sub.add_parser("whoami")
    args = ap.parse_args()

    if args.cmd == "whoami":
        print(json.dumps(call("GET", "/account/whoami"), indent=2))
    elif args.cmd == "list":
        pushers = call("GET", "/pushers").get("pushers", [])
        print(json.dumps([redact(p) for p in pushers], indent=2) if pushers else "no pushers")
    elif args.cmd == "set":
        secret = os.environ.get("PUSH_SECRET")
        if not secret:
            sys.exit("PUSH_SECRET is not set")
        call(
            "POST",
            "/pushers/set",
            {
                "kind": "http",
                "app_id": APP_ID,
                "pushkey": PUSHKEY,
                "app_display_name": "Pi relay",
                "device_display_name": "runpod",
                "lang": "en",
                "data": {"url": args.url, "format": "event_id_only", "secret": secret},
            },
        )
        print("pusher set")
    elif args.cmd == "delete":
        call("POST", "/pushers/set", {"kind": None, "app_id": APP_ID, "pushkey": PUSHKEY})
        print("pusher deleted")


if __name__ == "__main__":
    main()
