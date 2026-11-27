"""Create (or check) the bot's cross-signing identity. Run once, on your own machine.

    cd worker && pip install -r requirements.txt
    python -m tools.e2ee_bootstrap                 # create; writes the recovery key file
    python -m tools.e2ee_bootstrap --check FILE    # compare a recovery key with the server

What `create` does:
  1. Logs in as the bot (MATRIX_BOT_USER) with a temporary device. The
     password comes from MATRIX_BOT_PASSWORD or a prompt.
  2. Refuses to continue if the bot already has cross-signing keys, unless
     --replace is given. Replacing them changes the bot's identity: Element
     will warn that it changed, and old signatures stop counting.
  3. Generates a master key and a self-signing key, writes the recovery key
     (MATRIX_BOT_RECOVERY_KEY) to a new 0600 file, then uploads the public
     keys. matrix.org may ask you to approve the upload in a browser.
  4. Checks the server now lists exactly these keys, and logs out the
     temporary device.

Nothing secret is printed: not the password, the token, or the recovery
key. Settings come from the environment or the repo's .env.local
(MATRIX_HOMESERVER, MATRIX_BOT_USER).

Free: Matrix API calls only.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

import requests

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "worker"))

from core.recovery_key import RecoveryKey, RecoveryKeyError  # noqa: E402

UA = "fuchikoma-e2ee-bootstrap/1.0"
BOOTSTRAP_DEVICE = "FUCHIKOMA_BOOTSTRAP"
CROSS_SIGNING_RESET = "org.matrix.cross_signing_reset"


class BootstrapError(Exception):
    pass


class Matrix:
    def __init__(self, homeserver: str, session: requests.Session | None = None):
        self.base = homeserver.rstrip("/")
        self.http = session or requests.Session()
        self.http.headers["User-Agent"] = UA
        self.token: str | None = None

    def request(self, method: str, path: str, body: dict | None = None, auth: bool = True) -> tuple[int, dict]:
        headers = {"Authorization": f"Bearer {self.token}"} if auth and self.token else {}
        resp = self.http.request(method, f"{self.base}/_matrix/client/v3{path}", json=body, headers=headers, timeout=30)
        try:
            data = resp.json()
        except ValueError:
            data = {}
        return resp.status_code, data if isinstance(data, dict) else {}

    def login(self, user: str, password: str) -> None:
        status, data = self.request(
            "POST",
            "/login",
            {
                "type": "m.login.password",
                "identifier": {"type": "m.id.user", "user": user},
                "password": password,
                "device_id": BOOTSTRAP_DEVICE,
                "initial_device_display_name": "fuchikoma bootstrap (temporary)",
            },
            auth=False,
        )
        if status != 200:
            raise BootstrapError(f"login failed: {status} {data.get('errcode')}")
        self.token = data["access_token"]

    def logout(self) -> None:
        if self.token:
            self.request("POST", "/logout", {})
            self.token = None

    def own_cross_signing_keys(self, user: str) -> tuple[str | None, str | None]:
        status, data = self.request("POST", "/keys/query", {"device_keys": {user: []}})
        if status != 200:
            raise BootstrapError(f"keys/query failed: {status} {data.get('errcode')}")

        def first_key(section: str) -> str | None:
            keys = (data.get(section, {}).get(user) or {}).get("keys") or {}
            return next(iter(keys.values()), None)

        return first_key("master_keys"), first_key("self_signing_keys")


def upload_with_uia(mx: Matrix, body: dict, user: str, password: str, wait_for_approval=input) -> None:
    """POST /keys/device_signing/upload, answering user-interactive auth.

    Synapse accepts a first upload without auth (MSC3967); a replacement
    needs the password. matrix.org's account service (MAS) instead asks you
    to approve an identity reset in the browser (stage
    org.matrix.cross_signing_reset); after that, the upload is retried.
    """
    path = "/keys/device_signing/upload"
    status, data = mx.request("POST", path, body)
    if status == 200:
        return
    if status != 401 or "flows" not in data:
        raise BootstrapError(f"upload failed: {status} {data.get('errcode')} {data.get('error', '')}")
    session = data.get("session")
    stages = {s for f in data.get("flows", []) for s in f.get("stages", [])}
    if "m.login.password" in stages:
        auth = {
            "type": "m.login.password",
            "identifier": {"type": "m.id.user", "user": user},
            "password": password,
            "session": session,
        }
        status, data = mx.request("POST", path, {**body, "auth": auth})
        if status == 200:
            return
        raise BootstrapError(f"upload failed after password auth: {status} {data.get('errcode')}")
    if CROSS_SIGNING_RESET in stages:
        url = (data.get("params", {}).get(CROSS_SIGNING_RESET) or {}).get("url")
        print("\nThe homeserver wants you to approve replacing the bot's identity.")
        print("Sign in AS THE BOT in a browser and approve the reset here:")
        print(f"  {url or '(no URL given: use the account management page of your homeserver)'}")
        wait_for_approval("Press Enter once you've approved it... ")
        for retry in (body, {**body, "auth": {"type": CROSS_SIGNING_RESET, "session": session}}):
            status, data = mx.request("POST", path, retry)
            if status == 200:
                return
        raise BootstrapError(f"upload still refused after approval: {status} {data.get('errcode')}")
    raise BootstrapError(f"upload needs an auth stage this tool doesn't support: {sorted(stages)}")


def write_secret_file(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text + "\n")


def create(mx: Matrix, user: str, password: str, out: Path, replace: bool, wait_for_approval=input) -> None:
    from nio.crypto.cross_signing import CrossSigningIdentity

    master, _ = mx.own_cross_signing_keys(user)
    if master and not replace:
        raise BootstrapError(
            "the bot already has cross-signing keys. Re-run with --replace to create a new identity "
            "(Element will show that the bot's identity changed), or use --check with an existing recovery key."
        )
    identity = CrossSigningIdentity.generate(user)
    key = RecoveryKey(identity.master_seed, identity.self_signing_seed)
    # Write the key before uploading: an uploaded identity whose key was lost
    # is useless, an unused key file is harmless.
    write_secret_file(out, key.encode())
    upload_with_uia(
        mx,
        {"master_key": identity.master_key_payload(), "self_signing_key": identity.self_signing_key_payload()},
        user,
        password,
        wait_for_approval,
    )
    if mx.own_cross_signing_keys(user) != key.public_keys():
        raise BootstrapError("the server lists different keys after the upload; check before using this recovery key")


def check(mx: Matrix, user: str, key: RecoveryKey) -> bool:
    return mx.own_cross_signing_keys(user) == key.public_keys()


def main(argv: list[str] | None = None) -> int:
    try:
        from envfile import load_env_local  # repo checkout: read .env.local

        load_env_local()
    except ImportError:
        pass  # running from the worker image: settings come from -e flags
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", type=Path, default=Path.home() / "fuchikoma-recovery-key.txt",
                    help="where to write the new recovery key (must not exist; default ~/fuchikoma-recovery-key.txt)")
    ap.add_argument("--replace", action="store_true", help="replace existing cross-signing keys")
    ap.add_argument("--check", type=Path, metavar="FILE", help="only compare the recovery key in FILE with the server")
    args = ap.parse_args(argv)

    hs = os.environ.get("MATRIX_HOMESERVER", "https://matrix-client.matrix.org")
    user = os.environ.get("MATRIX_BOT_USER", "").strip()
    if not user:
        print("MATRIX_BOT_USER is not set (environment or .env.local)", file=sys.stderr)
        return 2
    password = os.environ.get("MATRIX_BOT_PASSWORD") or getpass.getpass("Bot account password: ")

    mx = Matrix(hs)
    try:
        mx.login(user, password)
        if args.check:
            try:
                key = RecoveryKey.decode(args.check.read_text(encoding="utf-8"))
            except (OSError, RecoveryKeyError) as e:
                print(f"can't read recovery key: {e}", file=sys.stderr)
                return 2
            ok = check(mx, user, key)
            print("recovery key matches the server's cross-signing keys" if ok else "recovery key does NOT match the server")
            return 0 if ok else 1
        if args.out.exists():
            print(f"{args.out} already exists; choose another --out", file=sys.stderr)
            return 2
        create(mx, user, password, args.out, args.replace)
    except BootstrapError as e:
        print(f"error: {e}", file=sys.stderr)
        if not args.check and args.out.exists():
            print(f"{args.out} holds a key that was NOT uploaded; delete it before retrying.", file=sys.stderr)
        return 1
    finally:
        mx.logout()
    print(f"\nDone. The bot's cross-signing identity is on the server, and its recovery key is in {args.out}")
    print("Next:")
    print("  1. Copy the file's contents into your password manager.")
    print("  2. Add it to the Runpod endpoint as the secret MATRIX_BOT_RECOVERY_KEY.")
    print(f"  3. Delete {args.out}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
