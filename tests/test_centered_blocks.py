"""Centered blocks in LLM-written Markdown (#1500).

The resume prompt asks for a pandoc fenced div, ``::: centered`` … ``:::``.
Models write it with or without the space, and sometimes on one line. Every
shape must center in the web view and in the .docx, and never print its
markers. All examples are synthetic.
"""

from __future__ import annotations

import re
import shutil
import subprocess

import pytest

from findajob.markdown_lists import normalize_centered_blocks
from findajob.web.markdown import render_markdown

TERMS = "Scheduling · Vendor Management · Inventory Control"
SHAPES = {
    "spaced, multi-line": f"## Core Competencies\n\n::: centered\n{TERMS}\n:::\n\n## Experience\n",
    "unspaced, multi-line": f"## Core Competencies\n\n:::centered\n{TERMS}\n:::\n\n## Experience\n",
    "spaced, one line": f"## Core Competencies\n\n::: centered {TERMS} :::\n\n## Experience\n",
    "unspaced, one line": f"## Core Competencies\n\n:::centered {TERMS}:::\n\n## Experience\n",
    "text on the opening line": f"## Core Competencies\n\n::: centered {TERMS}\n:::\n\n## Experience\n",
    "text on the closing line": f"## Core Competencies\n\n::: centered\n{TERMS} :::\n\n## Experience\n",
    "no blank lines around": f"## Core Competencies\n::: centered\n{TERMS}\n:::\n## Experience\n",
}


@pytest.mark.parametrize("text", SHAPES.values(), ids=SHAPES.keys())
def test_every_shape_normalizes_to_the_multi_line_fence(text: str) -> None:
    out = normalize_centered_blocks(text)
    assert f"\n\n::: centered\n{TERMS}\n:::\n\n" in out
    assert out.count(":::") == 2


@pytest.mark.parametrize("text", SHAPES.values(), ids=SHAPES.keys())
def test_web_view_centers_every_shape_without_markers(text: str) -> None:
    html = render_markdown(text)
    assert ":::" not in html
    assert re.search(r'<div class="text-center">\s*<p>' + re.escape(TERMS) + r"</p>\s*</div>", html), html
    assert "<h2>Experience</h2>" in html


@pytest.mark.skipif(shutil.which("pandoc") is None, reason="pandoc not installed")
@pytest.mark.parametrize("text", SHAPES.values(), ids=SHAPES.keys())
def test_pandoc_centers_every_shape(text: str) -> None:
    from findajob.paths import BASE

    native = subprocess.run(
        ["pandoc", "-f", "markdown", "-t", "native", "--lua-filter", f"{BASE}/config/strip-bookmarks.lua"],
        input=normalize_centered_blocks(text),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert '"custom-style" , "Centered"' in native
    assert ":::" not in native


def test_fenced_code_is_left_alone() -> None:
    text = "```\n::: centered A · B :::\n```\n"
    assert normalize_centered_blocks(text) == text


def test_other_fenced_divs_are_left_alone() -> None:
    text = "::: warning\nCareful.\n:::\n"
    assert normalize_centered_blocks(text) == text


def test_docs_style_unspaced_block_still_renders_on_docs_pages() -> None:
    html = render_markdown(":::centered\nHello\n:::\n", source="guide/page.md")
    assert '<div class="text-center">' in html
    assert ":::" not in html


def test_blank_lines_inside_fenced_code_are_kept() -> None:
    text = "::: centered A :::\n\n```\nline one\n\n\n\nline two\n```\n"
    assert "line one\n\n\n\nline two" in normalize_centered_blocks(text)


def test_the_read_view_styles_centered_blocks() -> None:
    # The sanitizer keeps class="text-center"; the redesigned pages have no
    # Tailwind, so ui.css must center it inside a document.
    from pathlib import Path

    css = (Path(__file__).resolve().parent.parent / "src/findajob/web/static/ui.css").read_text()
    assert re.search(r"\.doc-body \.text-center \{\s*text-align: center;", css)


def test_an_unclosed_block_is_left_as_written() -> None:
    text = "# N\n::: centered A · B\n\n## Experience\n- one\n\nPara.\n"
    assert normalize_centered_blocks(text) == text


def test_other_class_names_starting_with_centered_are_left_alone() -> None:
    text = "::: centered-left\nhello\n:::\n"
    assert normalize_centered_blocks(text) == text


def test_an_empty_one_line_block_is_dropped() -> None:
    assert ":::" not in normalize_centered_blocks("Intro\n\n:::centered:::\n\nAfter\n")
