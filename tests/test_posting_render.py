"""#1512: the strict renderer for posting text.

Posting text is scraped from the web and, after the clean-up, written by a model. It is
shown inside the operator's signed-in page, so the renderers allow headings, paragraphs,
lists and bold/italic, and nothing else: no links, images, tables, frames or attributes.
"""

from __future__ import annotations

import re
import time
from html.parser import HTMLParser

import pytest

from findajob.posting_format import Heading, ListBlock, Para, tokens
from findajob.web.markdown import _POSTING_CLEANER, render_posting_blocks, render_posting_markdown
from tests.plain_copy import visible_text
from tests.test_posting_fixtures import NAMES, read

ALLOWED_TAGS = {"h3", "h4", "h5", "p", "ul", "ol", "li", "strong", "em", "br"}

HOSTILE = [
    "<script>alert(1)</script>Real words after the script.",
    "<style>body { display: none }</style>Real words after the style.",
    '<p onclick="steal()">Click handler text</p>',
    '<a href="javascript:alert(1)">A bad link</a> and more words.',
    "[a bad link](javascript:alert(1)) and more words.",
    "![an image](data:text/html;base64,PHNjcmlwdD4=) and more words.",
    '<iframe src="https://example.test/x"></iframe> and more words.',
    '<img src=x onerror="alert(1)"> and more words.',
    '<svg onload="alert(1)"></svg> and more words.',
    "<!-- a comment --> and more words.",
    "| a | b |\n|---|---|\n| 1 | 2 |\n\nand more words.",
    "> a quote\n\nand more words.",
    "```\ncode\n```\n\nand more words.",
    "<table><tr><td>cell</td></tr></table> and more words.",
    "<https://example.test/auto> and more words.",
]


class _Structure(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, list[tuple[str, str | None]]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, attrs))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, attrs))


def structure(html: str) -> list[tuple[str, list[tuple[str, str | None]]]]:
    p = _Structure()
    p.feed(html)
    p.close()
    return p.tags


def assert_only_allowed_markup(html: str) -> None:
    for tag, attrs in structure(html):
        assert tag in ALLOWED_TAGS, (tag, html)
        assert attrs == [] or (tag == "ol" and [a for a, _ in attrs] == ["start"]), (tag, attrs, html)
    for needle in (
        "<script",
        "<style",
        "<a ",
        "<a>",
        "<img",
        "<iframe",
        "<svg",
        "<table",
        "<!--",
        "<blockquote",
        "<pre",
        "<code",
    ):
        assert needle not in html.lower(), (needle, html)


@pytest.mark.parametrize("hostile", HOSTILE)
def test_markdown_renderer_keeps_only_allowed_markup(hostile: str) -> None:
    out = render_posting_markdown(hostile)
    assert_only_allowed_markup(out)


@pytest.mark.parametrize("hostile", HOSTILE)
def test_block_renderer_keeps_only_allowed_markup(hostile: str) -> None:
    out = render_posting_blocks([Heading(hostile), Para(hostile), ListBlock(False, (hostile, hostile))])
    assert_only_allowed_markup(out)


def test_hostile_tags_in_posting_text_show_as_text_and_never_become_tags() -> None:
    # Both renderers escape ``<`` first, so a pasted tag is shown as the words it is, not run.
    out = render_posting_markdown("<script>alert(1)</script>Real words")
    assert "<script" not in out
    assert "&lt;script&gt;" in out
    assert "Real words" in visible_text(out)


def test_the_cleaner_drops_script_and_style_content_as_a_second_layer() -> None:
    assert _POSTING_CLEANER.clean("<script>alert(1)</script><style>p {}</style><p onclick='x'>ok</p>") == "<p>ok</p>"
    assert _POSTING_CLEANER.clean('<a href="https://example.test">link words</a><img src=x>') == "link words"


def test_link_syntax_is_shown_as_plain_text_and_never_a_link() -> None:
    src = "[Read the guide](https://example.test/guide) before you apply."
    out = render_posting_markdown(src)
    assert visible_text(out) == src
    assert "<a" not in out


@pytest.mark.parametrize("render", [render_posting_markdown, lambda t: render_posting_blocks([Para(t)])])
def test_angle_brackets_and_ampersands_show_as_text(render) -> None:
    src = "Requires <5 years & 2+ certs"
    out = render(src)
    assert tokens(visible_text(out)) == tokens(src)
    assert "<5" not in out  # it is escaped, not left for a browser to read as a tag


def test_a_four_digit_number_at_the_start_of_a_line_is_not_swallowed_as_a_list_number() -> None:
    src = "2024. Revenue grew and so did the team."
    out = render_posting_markdown(src)
    assert tokens(visible_text(out)) == tokens(src)
    assert "<ol" not in out


def test_headings_render_as_page_level_three_headings() -> None:
    out = render_posting_markdown("# One\n\n## Two\n\n### Three\n\nText")
    assert out.count("<h3>") == 3
    assert "<h3>One</h3>" in out and "<h3>Three</h3>" in out
    assert not re.search(r"<h[12]\b", out)


def test_lists_render_and_other_markdown_stays_text() -> None:
    out = render_posting_markdown("- one\n- two\n\n1. first\n2. second\n\nA **bold** and *italic* word.")
    assert out.count("<li>") == 4
    assert "<ul>" in out
    assert "<ol>" in out
    assert "<strong" not in out and "<em" not in out
    assert "A **bold** and *italic* word." in out


def test_an_ordered_list_keeps_its_first_number_and_bullets_switch_lists() -> None:
    out = render_posting_markdown("3) third\n4) fourth\n* bullet\n+ plus\n\nA line\nwrapped on\n\n- item")
    assert '<ol start="3"><li>third</li><li>fourth</li></ol>' in out
    assert "<ul><li>bullet</li><li>plus</li></ul>" in out
    assert "<p>A line wrapped on</p>" in out
    assert out.endswith("<ul><li>item</li></ul>")


def test_brackets_definitions_backticks_and_entities_stay_literal() -> None:
    src = "[This role does not sponsor visas]: today.\n\nSee [x] and `code` and &amp; here."
    out = render_posting_markdown(src)
    assert "[This role does not sponsor visas]: today." in out
    assert "<p>See [x] and `code` and &amp;amp; here.</p>" in out
    assert "<code" not in out


def test_thousands_of_open_brackets_render_fast() -> None:
    started = time.perf_counter()
    out = render_posting_markdown("[" * 4000 + "\n\n" + "[a " * 4000)
    assert time.perf_counter() - started < 0.5
    assert out.count("[") == 4000 + 4000


def test_block_renderer_shapes() -> None:
    out = render_posting_blocks(
        [Heading("Duties:"), Para("A & B"), ListBlock(False, ("x", "y")), ListBlock(True, ("c", "d"), start=3)]
    )
    assert "<h3>Duties:</h3>" in out
    assert "<p>A &amp; B</p>" in out
    assert "<ul><li>x</li><li>y</li></ul>" in out
    assert '<ol start="3"><li>c</li><li>d</li></ol>' in out
    assert render_posting_blocks([]) == ""


@pytest.mark.parametrize("name", NAMES)
def test_every_fixture_tidy_copy_renders_only_allowed_tags(name: str) -> None:
    md = read(name, ".tidy.md")
    out = render_posting_markdown(md)
    assert_only_allowed_markup(out)
    assert tokens(visible_text(out)) == tokens(md, strip_headings=True)


def test_a_render_failure_falls_back_to_the_plain_layout_and_logs_no_text(monkeypatch: pytest.MonkeyPatch) -> None:
    from findajob import posting_format
    from findajob.web import posting_view

    raw = "Plan the weekly stock counts for four warehouses and keep the dock moving.\n" * 8
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(posting_view, "log_event", lambda name, **kw: events.append((name, kw)))

    def boom(_md: str) -> str:
        raise RecursionError("secret posting words")

    monkeypatch.setattr(posting_view, "render_posting_markdown", boom)
    view = posting_view.build(raw, "A tidied copy.", posting_format.cache_key(raw), False)
    assert not view.tidied
    assert "Plan the weekly stock counts" in view.html
    assert events == [("posting_view_render_failed", {"error": "RecursionError"})]
