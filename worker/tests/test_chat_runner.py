"""Tests for direct OpenRouter chat mode (presets, V2 character cards, commands, history)."""

from __future__ import annotations

import base64
import json
import struct
import sys
import zlib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.app import Bot, Settings
from core.chat_runner import (
    ChatError,
    ChatState,
    build_messages,
    load_character,
    load_chat_history,
    load_preset,
    resolve_asset_name,
    run_chat_turn,
)
from core.state import Volume
from tests.test_matrix_and_bot import HUMAN, FakeMatrix, ROOM


def _make_chara_png(card: dict) -> bytes:
    """Build a minimal valid PNG containing a SillyTavern V2 `chara` tEXt chunk."""
    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\x00\x00\x00")
    b64 = base64.b64encode(json.dumps(card).encode("utf-8"))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"tEXt", b"chara\x00" + b64)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )


def test_load_simple_and_sillytavern_presets(tmp_path: Path):
    pdir = tmp_path / "presets"
    pdir.mkdir()
    (pdir / "simple.json").write_text(json.dumps({
        "system_prompt": "Write vivid prose for {{char}}.",
        "post_history": "Stay in character.",
        "model": "google/gemini-2.5-pro",
        "temperature": 0.9,
        "max_tokens": 1024,
    }))
    p1 = load_preset(pdir, "simple")
    assert p1.system_prompt == "Write vivid prose for {{char}}."
    assert p1.post_history == "Stay in character."
    assert p1.model == "google/gemini-2.5-pro"
    assert p1.params == {"temperature": 0.9, "max_tokens": 1024}

    (pdir / "st.json").write_text(json.dumps({
        "temperature": 1.1,
        "top_p": 0.95,
        "openai_max_tokens": 800,
        "prompts": [
            {"identifier": "main", "content": "Main system prompt.", "enabled": True},
            {"identifier": "disabled_block", "content": "Should be skipped.", "enabled": False},
            {"identifier": "chatHistory", "marker": True},
            {"identifier": "jailbreak", "content": "Post-history guidance.", "enabled": True},
        ],
        "prompt_order": [{
            "character_id": 100001,
            "order": [
                {"identifier": "main", "enabled": True},
                {"identifier": "disabled_block", "enabled": False},
                {"identifier": "chatHistory", "enabled": True},
                {"identifier": "jailbreak", "enabled": True},
            ],
        }],
    }))
    p2 = load_preset(pdir, "st")
    assert p2.system_prompt == "Main system prompt."
    assert p2.post_history == "Post-history guidance."
    assert p2.params == {"temperature": 1.1, "top_p": 0.95, "max_tokens": 800}


def test_load_v2_json_and_png_character_cards_and_refuse_escapes(tmp_path: Path):
    cdir = tmp_path / "characters"
    cdir.mkdir()
    card = {
        "spec": "chara_card_v2",
        "data": {
            "name": "Aria",
            "description": "{{char}} is a curious archivist talking to {{user}}.",
            "personality": "Witty and calm",
            "scenario": "A quiet library at dusk",
            "first_mes": "*Aria looks up from her ledger.* Welcome, {{user}}.",
            "post_history_instructions": "Keep replies concise.",
        },
    }
    (cdir / "aria.json").write_text(json.dumps(card))
    (cdir / "aria_png.png").write_bytes(_make_chara_png(card))

    c_json = load_character(cdir, "aria")
    c_png = load_character(cdir, "aria_png")
    assert c_json.name == "Aria" and c_png.name == "Aria"
    assert c_png.first_mes == card["data"]["first_mes"]

    # Traversal and symlink escape refused
    outside = tmp_path / "secret.json"
    outside.write_text(json.dumps(card))
    (cdir / "escape.json").symlink_to(outside)
    with pytest.raises(ChatError):
        load_character(cdir, "../secret")
    with pytest.raises(ChatError):
        load_character(cdir, "escape")


def test_run_chat_turn_calls_openrouter_and_persists_history(tmp_path: Path):
    vol = Volume(tmp_path / "vol")
    vol.ensure_layout()
    (vol.work_dir / "presets").mkdir(parents=True)
    (vol.work_dir / "characters").mkdir(parents=True)
    (vol.work_dir / "presets" / "story.json").write_text(json.dumps({
        "system_prompt": "You are {{char}}.",
        "temperature": 0.85,
    }))
    (vol.work_dir / "characters" / "aria.json").write_text(json.dumps({
        "name": "Aria",
        "description": "An archivist.",
    }))

    captured = {}

    class FakeResp:
        status_code = 200
        text = ""

        def json(self):
            return {"choices": [{"message": {"content": "*Aria smiles.* Hello!"}}]}

    class FakeHttp:
        def post(self, url, json=None, headers=None, timeout=None):
            captured["url"] = url
            captured["payload"] = json
            captured["auth"] = headers["Authorization"]
            return FakeResp()

    st = ChatState(mode="chat", preset="story", character="aria", model="google/gemini-2.5-pro")
    res = run_chat_turn(vol, "Hi Aria!", st, "default/model", "sk-or-test-key", http=FakeHttp())
    assert res.ok is True
    assert res.text == "*Aria smiles.* Hello!"
    assert captured["payload"]["model"] == "google/gemini-2.5-pro"
    assert captured["payload"]["temperature"] == 0.85
    assert captured["auth"] == "Bearer sk-or-test-key"
    assert "Aria" in captured["payload"]["messages"][0]["content"]

    hist = load_chat_history(vol.sessions_dir / "chat.jsonl")
    assert hist == [
        {"role": "user", "content": "Hi Aria!"},
        {"role": "assistant", "content": "*Aria smiles.* Hello!"},
    ]


def test_bot_chat_mode_commands_markdown_html_undo_and_regen(tmp_path: Path):
    fake = FakeMatrix()
    fake.valid_tokens.add("good-token")
    env = {
        "MATRIX_ROOM_ID": ROOM,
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
    (vol.work_dir / "presets" / "my_preset.json").write_text(json.dumps({"system_prompt": "Test"}))
    (vol.work_dir / "characters" / "aria.json").write_text(json.dumps({
        "name": "Aria",
        "first_mes": "*Aria waves.* Ready!",
    }))

    calls = []

    def fake_chat_turn(v, prompt, st):
        from core.pi_runner import PiResult

        calls.append((prompt, st.preset, st.character, st.model))
        hist = load_chat_history(v.sessions_dir / "chat.jsonl")
        reply = f"*Reply #{len(calls)}* to {prompt}"
        hist.append({"role": "user", "content": prompt})
        hist.append({"role": "assistant", "content": reply})
        from core.chat_runner import save_chat_history

        save_chat_history(v.sessions_dir / "chat.jsonl", hist)
        return PiResult(True, reply, 0, "", False, 0.5)

    bot = Bot(Settings.from_env(env), env, client=fake, chat_turn=fake_chat_turn)

    fake.add("!preset my_preset")
    fake.add("!char aria")
    fake.add("!mode chat")
    fake.add("!new")
    fake.add("Hello there")
    fake.add("!regen")
    fake.add("!undo")
    fake.add("!status")
    fake.add("!mode pi")

    assert bot.run()["status"] == "ok"
    assert len(calls) == 2
    assert calls[0] == ("Hello there", "my_preset", "aria", None)
    assert calls[1] == ("Hello there", "my_preset", "aria", None)
    # Markdown replies were rendered to HTML via org.matrix.custom.html
    assert any("<em>Reply #1</em>" in html_b for _, _, html_b, _ in fake.formatted_sent)
    assert any("<em>Aria waves.</em>" in html_b for _, _, html_b, _ in fake.formatted_sent)
    assert any("mode: chat (preset: my_preset, char: aria" in b for _, b, _ in fake.sent)


def test_resolve_asset_name_supports_index_substring_and_card_name(tmp_path: Path):
    pdir = tmp_path / "presets"
    cdir = tmp_path / "characters"
    pdir.mkdir()
    cdir.mkdir()
    (pdir / "Alpha_Long_Preset_v1.json").write_text(json.dumps({"system_prompt": "A"}))
    (pdir / "Beta_Carbon_v2_FINAL.json").write_text(json.dumps({"system_prompt": "B"}))
    (cdir / "export_9912_final.json").write_text(json.dumps({"name": "Captain Aria"}))

    assert resolve_asset_name(pdir, "2", (".json",)) == "Beta_Carbon_v2_FINAL"
    assert resolve_asset_name(pdir, "carbon", (".json",)) == "Beta_Carbon_v2_FINAL"
    with pytest.raises(ChatError, match="multiple matches"):
        resolve_asset_name(pdir, "v", (".json",))
    with pytest.raises(ChatError, match="out of range"):
        resolve_asset_name(pdir, "9", (".json",))
    # Matches embedded character card `name` even when filename is unrelated
    assert resolve_asset_name(cdir, "aria", (".json", ".png"), check_char_name=True) == "export_9912_final"
