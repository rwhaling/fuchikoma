#!/usr/bin/env python3
"""Local terminal REPL for testing `worker/core/chat_runner.py` presets & character cards
directly against OpenRouter (zero Runpod / Matrix cost).

Usage:
  export OPENROUTER_API_KEY="$(pi auth print-api-key --provider openrouter)"
  python3 scripts/local_chat.py --work-dir ./local-chat --model google/gemini-2.5-pro

Put presets in `<work-dir>/presets/*.json` and character cards in `<work-dir>/characters/*.{json,png}`.
Supports: !preset, !char, !model, !new, !regen, !undo, !html (toggle HTML preview), !quit
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "worker"))

from core.chat_runner import (  # noqa: E402
    ChatError,
    ChatState,
    format_chat_reply,
    list_assets,
    load_character,
    load_chat_history,
    load_preset,
    resolve_asset_name,
    run_chat_turn,
    save_chat_history,
)
from core.formatting import markdown_to_html  # noqa: E402
from core.state import Volume  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="Local REPL for fuchikoma chat_runner")
    ap.add_argument("--work-dir", default="/tmp/fuchikoma-local-chat", help="Volume root containing work/main/{presets,characters}")
    ap.add_argument("--model", default=os.environ.get("PI_MODEL", ""), help="Default OpenRouter model ID")
    ap.add_argument("--preset", default="", help="Initial preset name/index/substring")
    ap.add_argument("--char", default="", help="Initial character name/index/substring")
    args = ap.parse_args()

    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        sys.exit("OPENROUTER_API_KEY is not set. Run: export OPENROUTER_API_KEY=$(pi auth print-api-key --provider openrouter)")

    vol = Volume(Path(args.work_dir))
    vol.ensure_layout()
    presets_dir = vol.work_dir / "presets"
    chars_dir = vol.work_dir / "characters"
    presets_dir.mkdir(parents=True, exist_ok=True)
    chars_dir.mkdir(parents=True, exist_ok=True)

    state_path = vol.sessions_dir / "chat_state.json"
    hist_path = vol.sessions_dir / "chat.jsonl"
    st = ChatState.load(state_path)
    st.mode = "chat"
    if args.preset:
        st.preset = resolve_asset_name(presets_dir, args.preset, (".json",), boundary=vol.work_dir)
    if args.char:
        st.character = resolve_asset_name(chars_dir, args.char, (".json", ".png"), check_char_name=True, boundary=vol.work_dir)
    st.save(state_path)

    show_html = False
    print(f"Local chat ready. Presets: {presets_dir} | Characters: {chars_dir}")
    print(f"Active: preset={st.preset or 'none'} char={st.character or 'none'} model={st.model or args.model or 'unset'}")
    print("Commands: !preset [q|clear], !char [q|clear], !model [id|clear], !new, !regen, !undo, !html, !quit\n")

    while True:
        try:
            line = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line:
            continue
        if line in ("!quit", "!exit"):
            return 0
        if line == "!html":
            show_html = not show_html
            print(f"[HTML preview: {'on' if show_html else 'off'}]")
            continue
        if line.startswith("!preset"):
            q = line[len("!preset") :].strip()
            if not q:
                avail = list_assets(presets_dir, (".json",), boundary=vol.work_dir)
                print("\n".join(f"  {i}. {n}" for i, n in enumerate(avail, 1)) or "  (none)")
                continue
            if q.lower() in ("clear", "none", "off"):
                st.preset = None
                st.save(state_path)
                print("[preset cleared]")
                continue
            try:
                st.preset = resolve_asset_name(presets_dir, q, (".json",), boundary=vol.work_dir)
                st.save(state_path)
                print(f"[preset = {st.preset}]")
            except ChatError as e:
                print(f"[error: {e}]")
            continue
        if line.startswith("!char"):
            q = line[len("!char") :].strip()
            if not q:
                avail = list_assets(chars_dir, (".json", ".png"), boundary=vol.work_dir)
                print("\n".join(f"  {i}. {n}" for i, n in enumerate(avail, 1)) or "  (none)")
                continue
            if q.lower() in ("clear", "none", "off"):
                st.character = None
                st.save(state_path)
                print("[character cleared]")
                continue
            try:
                st.character = resolve_asset_name(chars_dir, q, (".json", ".png"), check_char_name=True, boundary=vol.work_dir)
                c = load_character(chars_dir, st.character, boundary=vol.work_dir)
                st.save(state_path)
                print(f"[character = {c.name} ({st.character})]")
            except ChatError as e:
                print(f"[error: {e}]")
            continue
        if line.startswith("!model"):
            q = line[len("!model") :].strip()
            st.model = None if q.lower() in ("clear", "none", "default") else (q or st.model)
            st.save(state_path)
            print(f"[model = {st.model or args.model or 'unset'}]")
            continue
        if line == "!new":
            save_chat_history(hist_path, [])
            print("[new session]")
            if st.character:
                try:
                    c = load_character(chars_dir, st.character, boundary=vol.work_dir)
                    if c.first_mes:
                        g = c.first_mes.replace("{{char}}", c.name).replace("{{user}}", st.user_name)
                        save_chat_history(hist_path, [{"role": "assistant", "content": g}])
                        print(f"\n{c.name}> {g}\n")
                except ChatError:
                    pass
            continue
        if line == "!undo":
            h = load_chat_history(hist_path)
            if h and h[-1]["role"] == "assistant":
                h.pop()
            if h and h[-1]["role"] == "user":
                h.pop()
            save_chat_history(hist_path, h)
            print(f"[undid last turn; {len(h)} messages left]")
            continue
        if line == "!regen":
            orig = load_chat_history(hist_path)
            h = list(orig)
            if h and h[-1]["role"] == "assistant":
                h.pop()
            if not h or h[-1]["role"] != "user":
                print("[nothing to regen]")
                continue
            last_u = h.pop()["content"]
            save_chat_history(hist_path, h)
            res = run_chat_turn(vol, last_u, st, args.model, api_key, history_path=hist_path)
            if not res.ok:
                save_chat_history(hist_path, orig)
            out = format_chat_reply(res)
            print(f"\nbot> {out}\n")
            if show_html and (hb := markdown_to_html(out)):
                print(f"[HTML]\n{hb}\n")
            continue

        res = run_chat_turn(vol, line, st, args.model, api_key, history_path=hist_path)
        out = format_chat_reply(res)
        print(f"\nbot> {out}\n")
        if show_html and (hb := markdown_to_html(out)):
            print(f"[HTML]\n{hb}\n")


if __name__ == "__main__":
    raise SystemExit(main())
