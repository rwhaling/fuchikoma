import json
import os
import stat
import sys
import textwrap

from core.pi_runner import PiConfig, PiResult, build_command, build_env, format_reply, run_turn
from core.state import Volume

FAKE_PI = textwrap.dedent(
    """\
    #!{python}
    # Stand-in for `pi --print`: appends the prompt to the session file and
    # echoes it, so tests can check argv, env, cwd and session check-in.
    import json, os, sys, time
    args = sys.argv[1:]
    session = args[args.index("--session") + 1]
    prompt = args[args.index("--") + 1]
    with open(session, "a") as f:
        f.write(json.dumps({{"prompt": prompt}}) + "\\n")
    if prompt == "sleep":
        time.sleep(30)
    if prompt == "fail":
        print("partial", end="")
        print("boom", file=sys.stderr)
        sys.exit(3)
    info = {{
        "prompt": prompt,
        "cwd": os.getcwd(),
        "env": sorted(os.environ),
        "model": args[args.index("--model") + 1],
    }}
    print(json.dumps(info))
    """
)


def make_fake_pi(tmp_path):
    p = tmp_path / "fake-pi"
    p.write_text(FAKE_PI.format(python=sys.executable))
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


def setup(tmp_path, **cfg):
    vol = Volume(tmp_path / "vol")
    vol.ensure_layout()
    config = PiConfig(pi_bin=make_fake_pi(tmp_path), model="some/model", run_as=None, **cfg)
    return vol, config


SECRET_ENV = {
    "OPENROUTER_API_KEY": "sk-or-test-123456",
    "MATRIX_ACCESS_TOKEN": "syt_secret_token",
    "MATRIX_BOT_PASSWORD": "hunter2hunter2",
    "PUSH_SECRET": "pushpushpush",
    "RUNPOD_KEY": "rpa_xxxxxxxx",
}


def test_env_is_minimal():
    vol = Volume(__import__("pathlib").Path("/v"))
    env = build_env(vol, PiConfig(model="m"), {**SECRET_ENV, "PATH": "/x"})
    assert env["OPENROUTER_API_KEY"] == "sk-or-test-123456"
    for name in ("MATRIX_ACCESS_TOKEN", "MATRIX_BOT_PASSWORD", "PUSH_SECRET", "RUNPOD_KEY"):
        assert name not in env
    assert env["HOME"] == "/v/home"
    assert env["PI_CODING_AGENT_DIR"] == "/v/home/.pi/agent"


def test_command_runuser_and_no_secret_in_argv(tmp_path):
    cfg = PiConfig(model="anthropic/claude-x", run_as="pi", thinking="low")
    env = build_env(Volume(tmp_path), cfg, SECRET_ENV)
    cmd = build_command(cfg, tmp_path / "s.jsonl", "-starts with dash", env)
    assert cmd[:4] == ["/usr/sbin/runuser", "-u", "pi", "--"]
    assert "--print" in cmd and "--no-approve" in cmd
    assert cmd[cmd.index("--model") + 1] == "openrouter/anthropic/claude-x"
    assert cmd[-2:] == ["--", "-starts with dash"]
    assert cmd[cmd.index("--thinking") + 1] == "low"
    assert not any("sk-or-test" in a for a in cmd)


def test_model_ref_not_doubled():
    assert PiConfig(model="openrouter/x/y").model_ref == "openrouter/x/y"
    assert PiConfig(model="x/y").model_ref == "openrouter/x/y"


def test_run_turn_checks_session_in(tmp_path):
    vol, cfg = setup(tmp_path)
    r1 = run_turn(vol, "hello", cfg, SECRET_ENV, tmp_root=str(tmp_path))
    assert r1.ok, r1.stderr_tail
    info = json.loads(r1.text)
    assert info["prompt"] == "hello"
    assert info["cwd"] == str(vol.work_dir)
    assert "MATRIX_ACCESS_TOKEN" not in info["env"]
    assert "OPENROUTER_API_KEY" in info["env"]
    r2 = run_turn(vol, "again", cfg, SECRET_ENV, tmp_root=str(tmp_path))
    assert r2.ok
    lines = vol.session_file.read_text().splitlines()
    assert [json.loads(l)["prompt"] for l in lines] == ["hello", "again"]
    # checkout dirs cleaned up
    assert not list(tmp_path.glob("fuchikoma-session-*"))


def test_run_turn_failure_keeps_partial_session(tmp_path):
    vol, cfg = setup(tmp_path)
    r = run_turn(vol, "fail", cfg, SECRET_ENV, tmp_root=str(tmp_path))
    assert not r.ok and r.exit_code == 3 and "boom" in r.stderr_tail
    assert vol.session_file.exists()
    reply = format_reply(r, cfg.timeout)
    assert reply.startswith("partial") and "status 3" in reply


def test_run_turn_timeout(tmp_path):
    vol, cfg = setup(tmp_path, timeout=1)
    r = run_turn(vol, "sleep", cfg, SECRET_ENV, tmp_root=str(tmp_path))
    assert r.timed_out and not r.ok
    assert "timed out" in format_reply(r, 60)


def test_missing_model(tmp_path):
    vol = Volume(tmp_path)
    r = run_turn(vol, "x", PiConfig(model="", run_as=None), {})
    assert not r.ok and "PI_MODEL" in r.stderr_tail


def test_format_reply_variants():
    assert format_reply(PiResult(True, "", 0, "", False, 1), 60) == "(Pi returned an empty reply)"
    assert format_reply(PiResult(False, "", 1, "bad key", False, 1), 60) == "⚠️ Pi error (exit 1): bad key"
