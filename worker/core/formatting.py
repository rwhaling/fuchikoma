"""Safe Markdown-to-HTML rendering for Matrix `org.matrix.custom.html` replies.

Standard library only. All raw input is HTML-escaped first so untrusted model
output can never inject raw tags or attributes into Element. Returns None when
the text contains no Markdown formatting so plain one-line notices stay plain.
"""

from __future__ import annotations

import html
import re

_FENCE_RE = re.compile(r"^```([a-zA-Z0-9_+-]*)\s*$")
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.*)$")
_LIST_RE = re.compile(r"^[-*]\s+(.*)$")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_RE = re.compile(r"\*\*([^\n*](?:[^\n]*?[^\n*])?)\*\*")
_STRIKE_RE = re.compile(r"~~([^\n~](?:[^\n]*?[^\n~])?)~~")
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*(?!\s)([^\n*](?:[^\n]*?[^\n*\s])?)\*(?!\*)")
_ITALIC_UNDER_RE = re.compile(r"(?<![A-Za-z0-9_])_(?!\s)([^\n_](?:[^\n]*?[^\n_\s])?)_(?![A-Za-z0-9_])")


def _format_inline(escaped: str) -> str:
    """Apply inline Markdown formatting to already HTML-escaped text."""
    # Protect inline code spans from emphasis matching.
    code_slots: list[str] = []

    def _stash_code(m: re.Match[str]) -> str:
        code_slots.append(f"<code>{m.group(1)}</code>")
        return f"\x00CODE{len(code_slots) - 1}\x00"

    s = _INLINE_CODE_RE.sub(_stash_code, escaped)
    s = _BOLD_RE.sub(r"<strong>\1</strong>", s)
    s = _STRIKE_RE.sub(r"<del>\1</del>", s)
    s = _ITALIC_STAR_RE.sub(r"<em>\1</em>", s)
    s = _ITALIC_UNDER_RE.sub(r"<em>\1</em>", s)
    for idx, snippet in enumerate(code_slots):
        s = s.replace(f"\x00CODE{idx}\x00", snippet)
    return s


def markdown_to_html(text: str) -> str | None:
    """Convert common Markdown into Matrix-safe HTML, or None if plain text."""
    if not text or not text.strip():
        return None
    lines = text.splitlines()
    blocks: list[str] = []
    i = 0
    n = len(lines)
    saw_markup = False

    while i < n:
        line = lines[i]
        # Fenced code block
        fm = _FENCE_RE.match(line)
        if fm:
            saw_markup = True
            lang = fm.group(1)
            i += 1
            code_lines = []
            while i < n and not _FENCE_RE.match(lines[i]):
                code_lines.append(html.escape(lines[i]))
                i += 1
            if i < n:
                i += 1  # consume closing fence
            cls = f' class="language-{html.escape(lang)}"' if lang else ""
            blocks.append(f"<pre><code{cls}>" + "\n".join(code_lines) + "</code></pre>")
            continue

        # Blank line
        if not line.strip():
            i += 1
            continue

        # Heading (#, ##, ###)
        hm = _HEADING_RE.match(line)
        if hm:
            saw_markup = True
            level = len(hm.group(1))
            blocks.append(f"<h{level}>{_format_inline(html.escape(hm.group(2)))}</h{level}>")
            i += 1
            continue

        # Blockquote (> ...)
        if line.startswith("> ") or line == ">":
            saw_markup = True
            q_lines = []
            while i < n and (lines[i].startswith("> ") or lines[i] == ">"):
                q_lines.append(_format_inline(html.escape(lines[i][2:] if lines[i].startswith("> ") else "")))
                i += 1
            blocks.append("<blockquote><p>" + "<br>".join(q_lines) + "</p></blockquote>")
            continue

        # Unordered list (- or *)
        if _LIST_RE.match(line):
            saw_markup = True
            items = []
            while i < n and (lm := _LIST_RE.match(lines[i])):
                items.append(f"<li>{_format_inline(html.escape(lm.group(1)))}</li>")
                i += 1
            blocks.append("<ul>" + "".join(items) + "</ul>")
            continue

        # Paragraph (consecutive non-blank, non-block lines)
        p_lines = []
        while i < n and lines[i].strip():
            cur = lines[i]
            if _FENCE_RE.match(cur) or _HEADING_RE.match(cur) or cur.startswith("> ") or cur == ">" or _LIST_RE.match(cur):
                break
            esc = html.escape(cur)
            fmt = _format_inline(esc)
            if fmt != esc:
                saw_markup = True
            p_lines.append(fmt)
            i += 1
        blocks.append("<p>" + "<br>".join(p_lines) + "</p>")

    if not saw_markup and len(blocks) <= 1 and "<br>" not in (blocks[0] if blocks else ""):
        return None
    return "\n".join(blocks)
