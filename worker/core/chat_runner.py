"""Direct OpenRouter chat runner with SillyTavern-compatible presets and character cards.

Runs alongside `pi_runner.py` when the room is switched to `!mode chat`:
  - Presets live in `<work_dir>/presets/*.json` (readable/editable by Pi in `!mode pi`).
  - Character cards live in `<work_dir>/characters/*.{json,png}` (V2 JSON or PNG `chara` tEXt chunk).
  - Active mode/selection (`chat_state.json`) and conversation history (`chat.jsonl`)
    live in root-only `sessions/`.

No tools are exposed in chat mode; it calls OpenRouter's `/api/v1/chat/completions`
directly with `requests`, returning clean prose rendered via `org.matrix.custom.html`.
"""

from __future__ import annotations

import base64
import json
import struct
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests

from .pi_runner import PiResult
from .state import Volume, atomic_write_text, read_text

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
USER_AGENT = "fuchikoma-worker/1.0"
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_PNG_BYTES = 10 * 1024 * 1024
MAX_ZTXT_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_HISTORY = 60
DEFAULT_TIMEOUT = 120.0
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class ChatError(Exception):
    """Readable error for chat mode (never contains secrets)."""


@dataclass
class ChatState:
    mode: str = "pi"  # "pi" or "chat"
    preset: str | None = None
    character: str | None = None
    model: str | None = None
    user_name: str = "User"

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "preset": self.preset,
            "character": self.character,
            "model": self.model,
            "user_name": self.user_name,
        }

    @classmethod
    def load(cls, path: Path) -> "ChatState":
        raw = read_text(path)
        if not raw:
            return cls()
        try:
            data = json.loads(raw)
        except ValueError:
            return cls()
        if not isinstance(data, dict):
            return cls()
        mode = data.get("mode") if data.get("mode") in ("pi", "chat") else "pi"
        return cls(
            mode=mode,
            preset=data.get("preset") or None,
            character=data.get("character") or None,
            model=data.get("model") or None,
            user_name=str(data.get("user_name") or "User"),
        )

    def save(self, path: Path) -> None:
        atomic_write_text(path, json.dumps(self.to_dict(), indent=2))


@dataclass
class Preset:
    name: str
    system_prompt: str = ""
    post_history: str = ""
    prefill: str = ""
    model: str | None = None
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class Character:
    name: str
    description: str = ""
    personality: str = ""
    scenario: str = ""
    first_mes: str = ""
    mes_example: str = ""
    system_prompt: str = ""
    post_history: str = ""


def _check_asset_root(root: Path, boundary: Path | None = None) -> Path:
    """Refuse symlinked asset directories or roots escaping `boundary`."""
    if root.is_symlink():
        raise ChatError(f"symlinked directory is not allowed: {root.name}/")
    resolved = root.resolve()
    if boundary is not None:
        b = boundary.resolve()
        try:
            resolved.relative_to(b)
        except ValueError:
            raise ChatError(f"directory escapes workspace: {root.name}/") from None
    return resolved


def _safe_asset(root: Path, name: str, exts: tuple[str, ...], *, boundary: Path | None = None) -> Path:
    """Resolve `<name>` inside `root` without allowing traversal or symlinks escaping `root`."""
    cleaned = name.strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned or cleaned.startswith("."):
        raise ChatError(f"invalid name: {name!r}")
    base = _check_asset_root(root, boundary)
    candidates = [base / cleaned] if Path(cleaned).suffix.lower() in exts else [base / f"{cleaned}{e}" for e in exts]
    for cand in candidates:
        if cand.is_symlink():
            raise ChatError(f"symlinks are not allowed: {name!r}")
        resolved = cand.resolve()
        try:
            resolved.relative_to(base)
        except ValueError:
            raise ChatError(f"path escapes directory: {name!r}") from None
        if resolved.is_file():
            limit = MAX_PNG_BYTES if resolved.suffix.lower() == ".png" else MAX_JSON_BYTES
            if resolved.stat().st_size > limit:
                raise ChatError(f"{resolved.name} exceeds {limit // (1024 * 1024)} MiB limit")
            return resolved
    raise ChatError(f"not found in {root.name}/: {name!r}")


def list_assets(root: Path, exts: tuple[str, ...], *, boundary: Path | None = None) -> list[str]:
    if root.is_symlink() or not root.is_dir():
        return []
    try:
        base = _check_asset_root(root, boundary)
    except ChatError:
        return []
    seen: set[str] = set()
    names: list[str] = []
    for p in sorted(base.iterdir()):
        if not p.is_symlink() and p.is_file() and p.suffix.lower() in exts and not p.name.startswith("."):
            if p.stem not in seen:
                seen.add(p.stem)
                names.append(p.stem)
    return names


def resolve_asset_name(
    root: Path, query: str, exts: tuple[str, ...], *, check_char_name: bool = False, boundary: Path | None = None
) -> str:
    """Resolve a user query (1-based index, exact stem, or case-insensitive substring)
    to a single asset stem inside `root`."""
    q = query.strip()
    if not q or "/" in q or "\\" in q or ".." in q or q.startswith("."):
        raise ChatError(f"invalid name: {query!r}")
    _check_asset_root(root, boundary)
    avail = list_assets(root, exts, boundary=boundary)
    if not avail:
        raise ChatError(f"no files found in {root.name}/")
    # 1. 1-based numeric index from the numbered listing
    if q.isdigit():
        idx = int(q)
        if 1 <= idx <= len(avail):
            return avail[idx - 1]
        raise ChatError(f"index {idx} out of range (1..{len(avail)})")
    # 2. Exact stem match (case-insensitive)
    q_stem = Path(q).stem if Path(q).suffix.lower() in exts else q
    q_low = q_stem.lower()
    for name in avail:
        if name.lower() == q_low:
            return name
    # 3. Case-insensitive substring match on filename stem (and character card `name` if requested)
    matches = [name for name in avail if q_low in name.lower()]
    if check_char_name:
        for name in avail:
            if name in matches:
                continue
            try:
                c = load_character(root, name)
                if q_low in c.name.lower():
                    matches.append(name)
            except ChatError:
                pass
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        numbered = ", ".join(f"{avail.index(m) + 1}. {m}" for m in matches[:10])
        raise ChatError(f"multiple matches for {q!r}: {numbered} (pick by number)")
    raise ChatError(f"not found in {root.name}/: {query!r}")


def load_preset(presets_dir: Path, name: str, *, boundary: Path | None = None) -> Preset:
    """Load either a simple JSON preset or a SillyTavern Chat Completion preset JSON."""
    path = _safe_asset(presets_dir, name, (".json",), boundary=boundary)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        raise ChatError(f"invalid preset JSON ({path.name}): {e}") from None
    if not isinstance(data, dict):
        raise ChatError(f"preset {path.name} must be a JSON object")

    params: dict[str, Any] = {}
    for src_key, dst_key in (
        ("temperature", "temperature"),
        ("top_p", "top_p"),
        ("min_p", "min_p"),
        ("top_k", "top_k"),
        ("frequency_penalty", "frequency_penalty"),
        ("presence_penalty", "presence_penalty"),
        ("repetition_penalty", "repetition_penalty"),
        ("max_tokens", "max_tokens"),
        ("openai_max_tokens", "max_tokens"),
    ):
        val = data.get(src_key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and dst_key not in params:
            params[dst_key] = val

    # Simple format
    if "system_prompt" in data or "prompts" not in data:
        return Preset(
            name=path.stem,
            system_prompt=str(data.get("system_prompt") or "").strip(),
            post_history=str(data.get("post_history") or data.get("post_history_instructions") or "").strip(),
            prefill=str(data.get("prefill") or "").strip(),
            model=str(data["model"]).strip() if data.get("model") else None,
            params=params,
        )

    # SillyTavern Chat Completion preset format (`prompts` list + optional `prompt_order`)
    prompts_by_id = {
        str(p.get("identifier")): p for p in data.get("prompts", []) if isinstance(p, dict) and p.get("identifier")
    }
    ordered_ids: list[str] = []
    enabled_overrides: dict[str, bool] = {}
    for entry in data.get("prompt_order") or []:
        if isinstance(entry, dict) and isinstance(entry.get("order"), list):
            for item in entry["order"]:
                if isinstance(item, dict) and item.get("identifier"):
                    ident = str(item["identifier"])
                    ordered_ids.append(ident)
                    if "enabled" in item:
                        enabled_overrides[ident] = bool(item["enabled"])
            if ordered_ids:
                break
    if not ordered_ids:
        ordered_ids = list(prompts_by_id.keys())

    sys_parts: list[str] = []
    post_parts: list[str] = []
    seen_chat_history = False
    for ident in ordered_ids:
        if ident == "chatHistory":
            seen_chat_history = True
            continue
        p = prompts_by_id.get(ident)
        if not p or p.get("marker"):
            continue
        enabled = enabled_overrides.get(ident, p.get("enabled", True))
        if not enabled:
            continue
        content = str(p.get("content") or "").strip()
        if not content:
            continue
        if seen_chat_history or ident == "jailbreak":
            post_parts.append(content)
        else:
            sys_parts.append(content)

    return Preset(
        name=path.stem,
        system_prompt="\n\n".join(sys_parts),
        post_history="\n\n".join(post_parts),
        prefill=str(data.get("prefill") or "").strip(),
        model=str(data["model"]).strip() if data.get("model") else None,
        params=params,
    )


def _extract_png_chara(raw: bytes) -> dict[str, Any]:
    """Extract a SillyTavern V2/V3 `chara` base64 JSON chunk from PNG bytes (stdlib only)."""
    if not raw.startswith(PNG_SIGNATURE):
        raise ChatError("character file is not a valid PNG")
    pos = 8
    while pos + 8 <= len(raw):
        length, ctype = struct.unpack(">I4s", raw[pos : pos + 8])
        pos += 8
        chunk = raw[pos : pos + length]
        pos += length + 4  # skip CRC
        if ctype in (b"tEXt", b"zTXt"):
            sep = chunk.find(b"\x00")
            if sep <= 0:
                continue
            key = chunk[:sep].decode("latin-1", "replace").lower()
            if key not in ("chara", "ccv3"):
                continue
            payload = chunk[sep + 1 :]
            if ctype == b"zTXt":
                if not payload:
                    continue
                decomp = zlib.decompressobj()
                out = decomp.decompress(payload[1:], MAX_ZTXT_BYTES + 1)
                if len(out) > MAX_ZTXT_BYTES or decomp.unconsumed_tail:
                    raise ChatError("PNG character zTXt metadata exceeds size limit")
                payload = out
            decoded = base64.b64decode(payload)
            return json.loads(decoded.decode("utf-8"))
        if ctype == b"IEND":
            break
    raise ChatError("PNG character card has no embedded 'chara' metadata chunk")


def load_character(chars_dir: Path, name: str, *, boundary: Path | None = None) -> Character:
    """Load a SillyTavern V1/V2 JSON or PNG character card."""
    path = _safe_asset(chars_dir, name, (".json", ".png"), boundary=boundary)
    try:
        if path.suffix.lower() == ".png":
            raw_obj = _extract_png_chara(path.read_bytes())
        else:
            raw_obj = json.loads(path.read_text(encoding="utf-8"))
    except ChatError:
        raise
    except Exception as e:
        raise ChatError(f"could not read character {path.name}: {type(e).__name__}") from None
    if not isinstance(raw_obj, dict):
        raise ChatError(f"character {path.name} must be a JSON object")
    card = raw_obj.get("data") if isinstance(raw_obj.get("data"), dict) else raw_obj
    return Character(
        name=str(card.get("name") or path.stem).strip(),
        description=str(card.get("description") or "").strip(),
        personality=str(card.get("personality") or "").strip(),
        scenario=str(card.get("scenario") or "").strip(),
        first_mes=str(card.get("first_mes") or "").strip(),
        mes_example=str(card.get("mes_example") or "").strip(),
        system_prompt=str(card.get("system_prompt") or "").strip(),
        post_history=str(card.get("post_history_instructions") or "").strip(),
    )


def _subst(text: str, char_name: str, user_name: str) -> str:
    return (
        text.replace("{{char}}", char_name)
        .replace("{{CHAR}}", char_name)
        .replace("{{user}}", user_name)
        .replace("{{USER}}", user_name)
    )


def build_messages(
    preset: Preset | None,
    character: Character | None,
    history: list[dict[str, str]],
    user_prompt: str,
    user_name: str = "User",
    max_history: int = DEFAULT_MAX_HISTORY,
) -> list[dict[str, str]]:
    """Assemble the OpenRouter chat-completions message stack."""
    char_name = character.name if character else "Assistant"
    sys_blocks: list[str] = []
    if preset and preset.system_prompt:
        sys_blocks.append(_subst(preset.system_prompt, char_name, user_name))
    if character:
        if character.system_prompt:
            sys_blocks.append(_subst(character.system_prompt, char_name, user_name))
        card_bits = [f"Character: {character.name}"]
        if character.description:
            card_bits.append(f"Description:\n{character.description}")
        if character.personality:
            card_bits.append(f"Personality:\n{character.personality}")
        if character.scenario:
            card_bits.append(f"Scenario:\n{character.scenario}")
        if character.mes_example:
            card_bits.append(f"Example dialogue:\n{character.mes_example}")
        sys_blocks.append(_subst("\n\n".join(card_bits), char_name, user_name))

    messages: list[dict[str, str]] = []
    if sys_blocks:
        messages.append({"role": "system", "content": "\n\n".join(sys_blocks)})
    for msg in history[-max_history:]:
        if msg.get("role") in ("user", "assistant") and isinstance(msg.get("content"), str):
            messages.append({"role": msg["role"], "content": msg["content"]})
    messages.append({"role": "user", "content": user_prompt})

    post_blocks: list[str] = []
    if character and character.post_history:
        post_blocks.append(_subst(character.post_history, char_name, user_name))
    if preset and preset.post_history:
        post_blocks.append(_subst(preset.post_history, char_name, user_name))
    if post_blocks:
        messages.append({"role": "system", "content": "\n\n".join(post_blocks)})
    if preset and preset.prefill:
        messages.append({"role": "assistant", "content": _subst(preset.prefill, char_name, user_name)})
    return messages


def load_chat_history(path: Path) -> list[dict[str, str]]:
    raw = read_text(path)
    if not raw:
        return []
    out: list[dict[str, str]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("role") in ("user", "assistant") and isinstance(obj.get("content"), str):
            out.append({"role": obj["role"], "content": obj["content"]})
    return out


def save_chat_history(path: Path, history: list[dict[str, str]]) -> None:
    text = "\n".join(json.dumps(m, ensure_ascii=False) for m in history) + ("\n" if history else "")
    atomic_write_text(path, text)


def run_chat_turn(
    volume: Volume,
    prompt: str,
    state: ChatState,
    default_model: str,
    api_key: str,
    *,
    http: requests.Session | None = None,
    url: str = OPENROUTER_URL,
    timeout: float = DEFAULT_TIMEOUT,
    max_history: int = DEFAULT_MAX_HISTORY,
    history_path: Path | None = None,
) -> PiResult:
    """Execute one direct OpenRouter chat-mode turn and persist history."""
    if not api_key:
        return PiResult(False, "", 1, "OPENROUTER_API_KEY is not set", False, 0.0)
    presets_dir = volume.work_dir / "presets"
    chars_dir = volume.work_dir / "characters"
    try:
        preset = load_preset(presets_dir, state.preset, boundary=volume.work_dir) if state.preset else None
        character = load_character(chars_dir, state.character, boundary=volume.work_dir) if state.character else None
    except ChatError as e:
        return PiResult(False, "", 1, str(e), False, 0.0)

    model = state.model or (preset.model if preset and preset.model else None) or default_model
    if not model:
        return PiResult(False, "", 1, "No model configured (set PI_MODEL, preset.model, or !model)", False, 0.0)
    if model.startswith("openrouter/"):
        model = model[len("openrouter/") :]

    history_path = history_path or (volume.sessions_dir / "chat.jsonl")
    history = load_chat_history(history_path)
    messages = build_messages(preset, character, history, prompt, state.user_name, max_history=max_history)

    payload: dict[str, Any] = {"model": model, "messages": messages}
    if preset:
        payload.update(preset.params)

    started = time.monotonic()
    owns_session = http is None
    sess = http or requests.Session()
    try:
        try:
            resp = sess.post(
                url,
                json=payload,
                headers={"Authorization": f"Bearer {api_key}", "User-Agent": USER_AGENT},
                timeout=timeout,
            )
        except requests.Timeout:
            return PiResult(False, "", None, "OpenRouter request timed out", True, time.monotonic() - started)
        except requests.RequestException as e:
            return PiResult(False, "", 1, f"OpenRouter request failed: {type(e).__name__}", False, time.monotonic() - started)
    finally:
        if owns_session:
            sess.close()
    duration = time.monotonic() - started

    if resp.status_code >= 400:
        return PiResult(False, "", 1, f"OpenRouter HTTP {resp.status_code}: {resp.text[:300]}", False, duration)
    try:
        data = resp.json()
        raw_reply = str(data["choices"][0]["message"]["content"] or "")
    except Exception as e:
        return PiResult(False, "", 1, f"unexpected OpenRouter response: {type(e).__name__}", False, duration)

    if preset and preset.prefill:
        prefill = _subst(preset.prefill, character.name if character else "Assistant", state.user_name)
        reply_text = raw_reply.rstrip()
        if not reply_text.startswith(prefill):
            reply_text = prefill + reply_text
    else:
        reply_text = raw_reply.strip()

    history.append({"role": "user", "content": prompt})
    history.append({"role": "assistant", "content": reply_text})
    save_chat_history(history_path, history)
    return PiResult(True, reply_text, 0, "", False, duration)


def format_chat_reply(result: PiResult, timeout: float = DEFAULT_TIMEOUT) -> str:
    if result.timed_out:
        return f"⚠️ OpenRouter request timed out after {int(timeout)} s."
    if not result.ok:
        detail = result.stderr_tail or "unknown error"
        return f"⚠️ Chat error: {detail}"
    return result.text or "(empty reply)"
