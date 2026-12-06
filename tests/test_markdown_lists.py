"""List indentation in LLM-written Markdown (#1494).

LLM output nests lists with 2 or 3 spaces. Python-Markdown nests only at 4,
so those lists flattened in the materials viewer, and a numbered list with
2-space ``- `` sub-lines ran on as one numbered list. ``normalize_list_indent``
re-indents list lines to 4 spaces per level before either renderer sees them.
All examples are synthetic.
"""

from __future__ import annotations

import re
import shutil
import subprocess

import pytest

from findajob.markdown_lists import normalize_list_indent
from findajob.web.markdown import render_markdown

STORIES = """## Stories

1. **"Tell me about a process you fixed."**
  - Story: Rebuilt the parts intake process.
  - Why it fits: The role owns inbound logistics.
2. **"How do you handle vendors?"**
  - Story: Moved two suppliers in one quarter.
"""

PANEL = """## Who you'll likely meet

- **Likely panel:**
  - Hiring manager
  - A peer from finance
- **Expected process:**
  - Phone screen
"""


def _squash(html: str) -> str:
    return re.sub(r"\s+", "", html)


def test_numbered_items_with_two_space_sub_bullets_nest() -> None:
    out = _squash(render_markdown(STORIES))
    assert out.count("<ol>") == 1
    assert out.count("<li>") == 5
    assert out.count("<ul>") == 2
    assert '"</strong><ul><li>Story:Rebuiltthepartsintakeprocess.</li><li>Whyitfits:' in out
    # The ordered list holds exactly two items; sub-lines are not numbered.
    ol = out[out.index("<ol>") : out.index("</ol>")]
    assert len(re.findall(r"<li><strong>", ol)) == 2


def test_two_space_nested_bullets_nest() -> None:
    out = _squash(render_markdown(PANEL))
    assert "<li><strong>Likelypanel:</strong><ul><li>Hiringmanager</li><li>Apeerfromfinance</li></ul></li>" in out
    assert "<li><strong>Expectedprocess:</strong><ul><li>Phonescreen</li></ul></li>" in out


def test_four_space_nesting_is_unchanged() -> None:
    text = "- a\n    - b\n        - c\n- d\n"
    assert normalize_list_indent(text) == text
    assert "<li>a<ul><li>b<ul><li>c</li></ul></li></ul></li><li>d</li>" in _squash(render_markdown(text))


def test_three_space_nesting_under_numbered_item() -> None:
    out = _squash(render_markdown("1. **T**\n   - s\n   - t\n2. U\n"))
    assert "<li><strong>T</strong><ul><li>s</li><li>t</li></ul></li><li>U</li>" in out


def test_loose_numbered_item_keeps_its_three_space_paragraph() -> None:
    out = _squash(render_markdown("1. **Title**\n\n   Story: x.\n\n2. **Two**\n\n   Story: y.\n"))
    assert out.count("<ol>") == 1
    assert "<li><p><strong>Title</strong></p><p>Story:x.</p></li>" in out


def test_ordered_and_bullet_lists_stay_separate() -> None:
    out = _squash(render_markdown("1. First\n2. Second\n\n- a\n- b\n"))
    assert "<ol><li>First</li><li>Second</li></ol><ul><li>a</li><li>b</li></ul>" in out


def test_fenced_code_is_not_reindented() -> None:
    text = "- item\n\n```\n  - not a list\n   1. nor this\n```\n"
    normalized = normalize_list_indent(text)
    assert "```\n  - not a list\n   1. nor this\n```" in normalized


def test_text_outside_lists_is_not_reindented() -> None:
    text = "Intro line.\n\n  indented two spaces\n"
    assert normalize_list_indent(text) == text
    assert "<pre>" not in render_markdown(text)


def test_docs_rendering_does_not_normalize() -> None:
    # Docs pages are hand-written with 4-space nesting; their rendering stays as it was.
    text = "- a\n  - b\n"
    assert "<ul><li>a</li><li>b</li></ul>" in _squash(render_markdown(text, source="guide/page.md"))


@pytest.mark.skipif(shutil.which("pandoc") is None, reason="pandoc not installed")
@pytest.mark.parametrize("text", [STORIES, PANEL])
def test_pandoc_nests_the_normalized_text(text: str) -> None:
    html = subprocess.run(
        ["pandoc", "-f", "markdown", "-t", "html"],
        input=normalize_list_indent(text),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    out = _squash(html)
    assert out.count("<ul>") >= 1
    assert re.search(r"</strong>(<p>)?(</p>)?<ul>", out), out


def test_drop_repeated_title_only_for_a_leading_heading_naming_the_job() -> None:
    from findajob.web.markdown import drop_repeated_title

    html = "<h1>Company Briefing | Lakeside &amp; Co | Ops Lead</h1>\n<p>Body</p>"
    assert drop_repeated_title(html, "Lakeside & Co", "Ops Lead") == "<p>Body</p>"
    assert drop_repeated_title("<h1>Pat Tester</h1><p>x</p>", "Lakeside & Co", "Ops Lead").startswith("<h1>")
    not_leading = "<p>x</p><h1>Lakeside &amp; Co</h1>"
    assert drop_repeated_title(not_leading, "Lakeside & Co") == not_leading
    assert drop_repeated_title("<h1>Anything</h1>", "", "") == "<h1>Anything</h1>"


# ── cases from the #1494 review ──────────────────────────────────────────


def test_indented_list_after_a_blank_line_keeps_its_nesting() -> None:
    out = _squash(render_markdown("**Strengths**\n\n  - a\n    - a1\n  - b\n"))
    assert "<ul><li>a<ul><li>a1</li></ul></li><li>b</li></ul>" in out


def test_top_level_indented_code_block_is_left_alone() -> None:
    text = "Para\n\n    - this is code\n    - code2\n"
    assert normalize_list_indent(text) == text


def test_flush_left_bullets_after_a_numbered_item_are_not_glued_on() -> None:
    out = _squash(render_markdown("1. **X**\n- d1\n- d2\n2. **Y**\n- d3\n"))
    assert "-d1" not in out
    assert "<li>d1</li><li>d2</li>" in out
    assert "<li>d3</li>" in out


def test_a_longer_fence_is_not_closed_by_a_shorter_one() -> None:
    text = "- x\n  ````\n  ```\n  y\n  ````\n- z\n"
    assert normalize_list_indent(text).endswith("````\n- z\n")


def test_drop_repeated_title_matches_whole_words_only() -> None:
    from findajob.web.markdown import drop_repeated_title

    assert drop_repeated_title("<h1>Jane Marsden</h1>", "Mars").startswith("<h1>")
    assert drop_repeated_title("<h1>Cover Letter</h1>", "Co").startswith("<h1>")
    assert drop_repeated_title("<h1>Briefing | Mars | Lead</h1><p>x</p>", "Mars") == "<p>x</p>"


def test_type_change_inside_a_nested_list_keeps_the_parent_items_in_place() -> None:
    out = _squash(render_markdown("1. A\n  - x\n  1. y\n2. B\n"))
    # B stays a top-level item; nothing is pulled into an inner list.
    assert out.endswith("<li>B</li></ol>")
    assert "\n\n" not in normalize_list_indent("1. A\n  - x\n  1. y\n2. B\n")


def test_a_reply_that_starts_with_an_indented_list_is_a_list() -> None:
    out = _squash(render_markdown("    - a\n    - b\nText\n"))
    assert "<pre>" not in out
    assert "<li>a</li><li>b" in out
