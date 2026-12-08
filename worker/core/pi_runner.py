"""Run one Pi turn as an unprivileged user with a minimal environment.

The session file is checked out from the root-only sessions/ dir into a
per-run temp dir that the pi user can write, Pi runs once in print mode
against it, and the result is checked back in atomically. Pi never sees
Matrix credentials, the push secret or the Runpod key: its environment is
built from scratch and contains only the model key and basic process vars.

Pi 1.4.0 CLI facts this relies on (from the package docs):
  * `--print` runs the prompt, writes the final assistant text to stdout and
    exits; an `error`/`aborted`/`length` stop reason gives a nonzero exit
    (for `length` the partial text is still printed).
  * `--session <path>` opens that file, or creates a new session at exactly
    that path when it does not exist (any arg containing "/" is a path).
  * `--model openrouter/<id>` selects the provider/model; OPENROUTER_API_KEY
    is read from the environment.
  * `--no-approve` ignores trust-gated project-local config in the work dir;
    AGENTS.md files still load (ours lives in the agent dir).
  * PI_CODING_AGENT_DIR sets the config dir (settings.json, AGENTS.md).
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .state import Volume, atomic_copy

DEFAULT_TIMEOUT = 20 * 60


@dataclass
class PiConfig:
    pi_bin: str = "pi"
    provider: str = "openrouter"
    model: str = ""
    thinking: str | None = None
    run_as: str | None = "pi"  # None/"" runs as the current user (tests, local dev)
    timeout: float = DEFAULT_TIMEOUT
    api_key_env: str = "OPENROUTER_API_KEY"
    extra_args: tuple[str, ...] = ()

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "PiConfig":
        env = dict(os.environ if env is None else env)
        extra = tuple(a for a in env.get("PI_EXTRA_ARGS", "").split() if a)
        return cls(
            pi_bin=env.get("PI_BIN", "pi"),
            provider=env.get("PI_PROVIDER", "openrouter"),
            model=env.get("PI_MODEL", ""),
            thinking=env.get("PI_THINKING") or None,
            run_as=env.get("PI_RUN_AS", "pi") or None,
            timeout=float(env.get("PI_TIMEOUT_SECONDS", DEFAULT_TIMEOUT)),
            api_key_env=env.get("PI_API_KEY_ENV", "OPENROUTER_API_KEY"),
            extra_args=extra,
        )

    @property
    def model_ref(self) -> str:
        if "/" in self.model and self.model.split("/", 1)[0] == self.provider:
            return self.model
        return f"{self.provider}/{self.model}"


@dataclass
class PiResult:
    ok: bool
    text: str
    exit_code: int | None
    stderr_tail: str
    timed_out: bool
    duration: float


def _lookup_user(name: str) -> tuple[int, int] | None:
    try:
        import pwd

        pw = pwd.getpwnam(name)
        return pw.pw_uid, pw.pw_gid
    except (KeyError, ImportError):
        return None


# Per-turn additions to Pi's environment. Only these names are accepted, and
# none of them may ever carry a secret: FUCHIKOMA_IMAGE_SOCKET is the path of
# the root handler's image socket for this turn (core/images.py).
TURN_ENV_ALLOWED = ("FUCHIKOMA_IMAGE_SOCKET",)


def build_env(
    volume: Volume, cfg: PiConfig, source_env: dict[str, str], turn_env: dict[str, str] | None = None
) -> dict[str, str]:
    """The *entire* environment Pi gets. Keep this list short."""
    env = {
        "HOME": str(volume.home_dir),
        "PATH": source_env.get("PI_PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "TERM": "dumb",
        "PI_CODING_AGENT_DIR": str(volume.pi_agent_dir),
        "PI_SKIP_VERSION_CHECK": "1",
        "PI_TELEMETRY": "0",
    }
    key = source_env.get(cfg.api_key_env)
    if key:
        env[cfg.api_key_env] = key
    for name, value in (turn_env or {}).items():
        if name not in TURN_ENV_ALLOWED:
            raise ValueError(f"{name} is not allowed in Pi's environment")
        env[name] = value
    return env


def build_command(cfg: PiConfig, session_path: Path, prompt: str, env: dict[str, str]) -> list[str]:
    pi_cmd = [
        cfg.pi_bin,
        "--print",
        "--no-approve",
        "--model",
        cfg.model_ref,
        "--session",
        str(session_path),
    ]
    if cfg.thinking:
        pi_cmd += ["--thinking", cfg.thinking]
    pi_cmd += list(cfg.extra_args)
    pi_cmd += ["--", prompt]
    if not cfg.run_as:
        return pi_cmd
    # runuser lives in /usr/sbin (not in Pi's minimal PATH) and may reset
    # HOME/PATH; `env` re-applies them explicitly. The model key travels
    # through the inherited environment, never argv.
    pinned = [f"{k}={env[k]}" for k in ("HOME", "PATH", "PI_CODING_AGENT_DIR", *TURN_ENV_ALLOWED) if k in env]
    return ["/usr/sbin/runuser", "-u", cfg.run_as, "--", "/usr/bin/env", *pinned, *pi_cmd]


def install_agents_md(volume: Volume, template: Path, uid_gid: tuple[int, int] | None) -> None:
    """Copy the image's AGENTS.md into Pi's agent dir on every run so image
    updates take effect. Personal notes belong in work/main/AGENTS.md."""
    if not template.exists():
        return
    dst = volume.pi_agent_dir / "AGENTS.md"
    atomic_copy(template, dst, mode=0o644)
    if uid_gid:
        try:
            os.chown(dst, *uid_gid)
        except OSError:
            pass


def run_turn(
    volume: Volume,
    prompt: str,
    cfg: PiConfig,
    source_env: dict[str, str] | None = None,
    tmp_root: str | None = None,
    turn_env: dict[str, str] | None = None,
    session_file: Path | None = None,
) -> PiResult:
    source_env = dict(os.environ if source_env is None else source_env)
    if not cfg.model:
        return PiResult(False, "", None, "PI_MODEL is not set on the endpoint", False, 0.0)

    uid_gid = _lookup_user(cfg.run_as) if cfg.run_as else None
    if cfg.run_as and uid_gid is None:
        return PiResult(False, "", None, f"user {cfg.run_as!r} does not exist", False, 0.0)

    target_session = session_file or volume.session_file
    checkout_dir = Path(tempfile.mkdtemp(prefix="fuchikoma-session-", dir=tmp_root))
    try:
        if uid_gid:
            os.chown(checkout_dir, *uid_gid)
        os.chmod(checkout_dir, 0o700)
        local = checkout_dir / "main.jsonl"
        if target_session.exists():
            shutil.copyfile(target_session, local)
            if uid_gid:
                os.chown(local, *uid_gid)
            os.chmod(local, 0o600)

        env = build_env(volume, cfg, source_env, turn_env)
        cmd = build_command(cfg, local, prompt, env)
        started = time.monotonic()
        timed_out = False
        proc = subprocess.Popen(
            cmd,
            cwd=str(volume.work_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            out, err = proc.communicate(timeout=cfg.timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_group(proc)
            out, err = proc.communicate()
        duration = time.monotonic() - started

        # Check the session back in even on failure: partial turns are kept.
        if local.exists() and local.stat().st_size > 0:
            atomic_copy(local, target_session, mode=0o600)

        text = out.decode("utf-8", "replace").strip()
        stderr_tail = err.decode("utf-8", "replace").strip()[-800:]
        ok = proc.returncode == 0 and not timed_out
        return PiResult(ok, text, proc.returncode, stderr_tail, timed_out, duration)
    finally:
        shutil.rmtree(checkout_dir, ignore_errors=True)


def _kill_group(proc: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=10)
            return
        except subprocess.TimeoutExpired:
            continue


def format_reply(result: PiResult, timeout: float) -> str:
    """Turn a PiResult into the text posted to the room."""
    if result.ok:
        return result.text or "(Pi returned an empty reply)"
    if result.timed_out:
        head = f"⚠️ Pi timed out after {timeout / 60:.0f} min."
        return f"{head}\n\n{result.text}" if result.text else head
    detail = result.stderr_tail or "no error output"
    if result.text:
        # e.g. `length` stop reason: partial text plus a warning.
        return f"{result.text}\n\n⚠️ Pi exited with status {result.exit_code}: {detail}"
    return f"⚠️ Pi error (exit {result.exit_code}): {detail}"
