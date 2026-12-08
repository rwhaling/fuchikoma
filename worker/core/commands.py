"""Chat commands handled by the worker itself (never sent to the model).

MVP commands:
    !new     archive the current Pi session and start fresh
    !status  report worker/session state without calling the model

Anything else, including unknown !commands, is passed to Pi as a prompt.
"""

from __future__ import annotations

from dataclasses import dataclass

KNOWN = {"new", "status", "mode", "preset", "char", "model", "regen", "undo", "rooms"}


@dataclass(frozen=True)
class Command:
    name: str
    args: str


def parse(body: str) -> Command | None:
    text = body.strip()
    if not text.startswith("!") or len(text) < 2:
        return None
    head, _, rest = text[1:].partition(" ")
    name = head.strip().lower()
    if name not in KNOWN:
        return None
    return Command(name=name, args=rest.strip())


def split_message(text: str, limit: int = 16000) -> list[str]:
    """Split a reply into parts no longer than `limit` characters.

    Prefers paragraph breaks, then line breaks, then spaces; falls back to a
    hard cut. Never returns an empty list.
    """
    text = text if text.strip() else "(empty reply)"
    parts: list[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        cut = -1
        for sep in ("\n\n", "\n", " "):
            idx = window.rfind(sep)
            if idx >= limit // 2:
                cut = idx + len(sep)
                break
        if cut <= 0:
            cut = limit
        parts.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip("\n")
    if rest.strip():
        parts.append(rest)
    return parts or ["(empty reply)"]
