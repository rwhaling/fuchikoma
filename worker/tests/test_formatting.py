"""Tests for safe Markdown-to-HTML rendering for Matrix org.matrix.custom.html."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.formatting import markdown_to_html


def test_plain_single_line_returns_none():
    assert markdown_to_html("Hello there.") is None
    assert markdown_to_html("   ") is None
    assert markdown_to_html("") is None


def test_inline_emphasis_bold_code_and_html_escaping():
    raw = '*She smiled.* "**Hello**," she said, checking `a < b & c` and <script>alert(1)</script>.'
    out = markdown_to_html(raw)
    assert out is not None
    assert "<em>She smiled.</em>" in out
    assert "<strong>Hello</strong>" in out
    assert "<code>a &lt; b &amp; c</code>" in out
    assert "<script>" not in out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in out


def test_blocks_headings_quotes_lists_and_fences():
    md = "# Title\n\n> A quoted *line*\n\n- one\n- **two**\n\n```python\nx = 1 < 2\n```"
    out = markdown_to_html(md)
    assert out is not None
    assert "<h1>Title</h1>" in out
    assert "<blockquote><p>A quoted <em>line</em></p></blockquote>" in out
    assert "<ul><li>one</li><li><strong>two</strong></li></ul>" in out
    assert '<pre><code class="language-python">x = 1 &lt; 2</code></pre>' in out


def test_underscores_inside_identifiers_not_italicized():
    out = markdown_to_html("Use `foo_bar` or my_var_name and _italic words_.")
    assert out is not None
    assert "my_var_name" in out
    assert "<em>italic words</em>" in out


def test_spaced_asterisks_not_italicized():
    assert markdown_to_html("2 * 3 * 4 = 24") is None
