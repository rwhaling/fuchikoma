"""Tests for multi-room sessions (`MATRIX_ROOM_IDS`, per-room state/history, `!rooms`)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.app import Bot, Settings
from core.chat_runner import load_chat_history, save_chat_history
from core.pi_runner import PiResult
from core.state import Volume
from tests.test_matrix_and_bot import HUMAN, FakeMatrix, ROOM

ROOM_B = "!room_b:matrix.org"
ROOM_C = "!room_c:matrix.org"


class MultiRoomFakeMatrix(FakeMatrix):
    def __init__(self):
        super().__init__()
        self.timelines: dict[str, list[dict]] = {ROOM: [], ROOM_B: [], ROOM_C: []}

    def add_in(self, room_id: str, body: str, sender: str = HUMAN):
        ev_id = f"$e{sum(len(v) for v in self.timelines.values())}"
        ts = 1_700_000_000_000 + sum(len(v) for v in self.timelines.values()) * 1000
        self.timelines.setdefault(room_id, []).append({
            "type": "m.room.message",
            "event_id": ev_id,
            "sender": sender,
            "origin_server_ts": ts,
            "content": {"msgtype": "m.text", "body": body},
        })

    def sync(self, since, filt, timeout_ms=0):
        self._auth()
        start = int(since) if since else 0
        rooms_join = {}
        total = 0
        for rid in filt.get("room", {}).get("rooms", []):
            evs = self.timelines.get(rid, [])
            total += len(evs)
            rooms_join[rid] = {"timeline": {"events": evs[start:] if since else evs[-50:], "limited": False}}
        return {"next_batch": str(total), "rooms": {"join": rooms_join}}


def test_multi_room_isolates_pi_and_chat_sessions_and_lists_rooms(tmp_path: Path):
    fake = MultiRoomFakeMatrix()
    fake.valid_tokens.add("good-token")
    env = {
        "MATRIX_ROOM_ID": ROOM,
        "MATRIX_ROOM_IDS": f"{ROOM_B}, {ROOM_C}",
        "MATRIX_HUMAN_USERS": HUMAN,
        "MATRIX_BOT_USER": "@bot:example.org",
        "MATRIX_ACCESS_TOKEN": "good-token",
        "OPENROUTER_API_KEY": "sk-or-test-123456",
        "PI_MODEL": "default/model",
        "VOLUME_ROOT": str(tmp_path / "vol"),
        "PI_RUN_AS": "",
    }
    vol = Volume(tmp_path / "vol")
    vol.ensure_layout()
    (vol.work_dir / "presets").mkdir(parents=True)
    (vol.work_dir / "characters").mkdir(parents=True)
    (vol.work_dir / "presets" / "story.json").write_text(json.dumps({"system_prompt": "Story"}))
    (vol.work_dir / "characters" / "aria.json").write_text(json.dumps({"name": "Aria"}))
    (vol.work_dir / "characters" / "rex.json").write_text(json.dumps({"name": "Rex"}))

    pi_calls = []
    chat_calls = []

    def fake_pi(v, prompt, session_file=None):
        pi_calls.append((prompt, session_file))
        return PiResult(True, f"pi:{prompt}", 0, "", False, 0.1)

    def fake_chat(v, prompt, st, history_path=None):
        chat_calls.append((prompt, st.character, st.preset, history_path))
        hist = load_chat_history(history_path)
        hist.append({"role": "user", "content": prompt})
        hist.append({"role": "assistant", "content": f"{st.character}:{prompt}"})
        save_chat_history(history_path, hist)
        return PiResult(True, f"{st.character}:{prompt}", 0, "", False, 0.1)

    bot = Bot(Settings.from_env(env), env, client=fake, pi_turn=fake_pi, chat_turn=fake_chat, now=lambda: 1_700_000_020.0)

    # Primary room defaults to Pi; Room B & Room C default to chat with isolated states
    fake.add_in(ROOM, "fix the bug")
    fake.add_in(ROOM_B, "!preset story")
    fake.add_in(ROOM_B, "!char aria")
    fake.add_in(ROOM_B, "hello aria")
    fake.add_in(ROOM_C, "!char rex")
    fake.add_in(ROOM_C, "hello rex")
    fake.add_in(ROOM, "!rooms")

    assert bot.run()["status"] == "ok"

    # Primary room ran Pi on root sessions/main.jsonl
    assert len(pi_calls) == 1
    assert pi_calls[0][0] == "fix the bug"
    assert pi_calls[0][1] == vol.session_file

    # Room B and Room C each ran chat mode with separate characters & separate chat.jsonl files
    assert len(chat_calls) == 2
    assert chat_calls[0][:3] == ("hello aria", "aria", "story")
    assert chat_calls[1][:3] == ("hello rex", "rex", None)
    assert chat_calls[0][3] != chat_calls[1][3]

    # Replies were routed to the right rooms
    by_room = {}
    for rid, body, _ in fake.sent:
        by_room.setdefault(rid, []).append(body)
    assert any("pi:fix the bug" in b for b in by_room[ROOM])
    assert any("aria:hello aria" in b for b in by_room[ROOM_B])
    assert any("rex:hello rex" in b for b in by_room[ROOM_C])

    # !rooms in control room lists all 3 rooms with their isolated state
    rooms_msg = [b for b in by_room[ROOM] if "Configured rooms" in b][0]
    assert ROOM in rooms_msg and ROOM_B in rooms_msg and ROOM_C in rooms_msg
    assert "aria" in rooms_msg and "rex" in rooms_msg
