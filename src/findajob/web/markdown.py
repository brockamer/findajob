"""Server-side Markdown → HTML rendering shared by the materials and docs viewers.

Everything rendered here is untrusted: scraped job titles and descriptions,
email bodies, LLM-written materials and briefings, and onboarding chat
replies. Templates emit the result with ``| safe``, so the final step of
every renderer is an allowlist sanitizer (nh3). Python-Markdown passes raw
HTML through, so the sanitizer is the only thing standing between that input
and script running in the operator's authenticated origin. Keep it last.
"""

from __future__ import annotations

import html as _html_stdlib
import re

import markdown as md_lib
import nh3

from findajob.markdown_lists import normalize_llm_markdown
from findajob.onboarding.parser import BLOCK_RE as _FILE_BLOCK_RE
from findajob.posting_format import Block, Heading, ListBlock, Para

_CENTERED_BLOCK_RE = re.compile(r":::[ \t]*centered[ \t]*\n([\s\S]*?)\n:::")
_LANG_CLASS_RE = re.compile(r'(<code[^>]*?) class="language-[^"]*"')
_ANCHOR_OPEN_RE = re.compile(r"<a\s+([^>]*?)>", re.IGNORECASE)
_HREF_ATTR_RE = re.compile(r'href="([^"]+)"', re.IGNORECASE)
_IMG_OPEN_RE = re.compile(r"<img\s+([^>]*?)>", re.IGNORECASE)
_SRC_ATTR_RE = re.compile(r'src="([^"]+)"', re.IGNORECASE)
_EXTERNAL_SCHEMES = ("http://", "https://", "mailto:")
_NON_RELATIVE_SRC_PREFIXES = ("http://", "https://", "data:", "//", "/", "#")

# Class tokens on the chat "captured file" badge. The badge is built here and
# then passes through the sanitizer, so the allowlist below is derived from
# this one tuple and the two cannot drift.
_BADGE_CLASSES = (
    "captured-file",
    "inline-flex",
    "items-center",
    "gap-1",
    "px-2",
    "py-0.5",
    "rounded",
    "bg-amber-50",
    "border",
    "border-amber-200",
    "text-amber-900",
    "text-xs",
    "font-mono",
)


def _build_cleaner(*, heading_ids: bool, images: bool) -> nh3.Cleaner:
    """Allowlist sanitizer for rendered Markdown.

    Tags: nh3's default set, which already excludes script, style, iframe,
    svg, math, object, embed, form, input, base, meta and link; ``img`` is
    kept only when ``images`` is true. Attributes:
    nh3's defaults (no event handlers, no ``style``, no ``class``) plus the few
    that findajob's own output needs. URLs: http, https, mailto and relative
    only, so ``javascript:`` and ``data:`` are dropped wherever they appear.
    Every link gets ``rel="noopener noreferrer"``, so input cannot pair
    ``target="_blank"`` with an opener.
    """
    tags = set(nh3.ALLOWED_TAGS)
    attributes = {tag: set(attrs) for tag, attrs in nh3.ALLOWED_ATTRIBUTES.items()}
    if not images:
        tags.discard("img")
        attributes.pop("img", None)
    # Python-Markdown's `tables` extension writes column alignment as inline
    # style; `filter_style_properties` keeps text-align and nothing else.
    attributes.setdefault("th", set()).add("style")
    attributes.setdefault("td", set()).add("style")
    attributes.setdefault("span", set()).add("title")
    if heading_ids:
        # Docs pages link to `#section` anchors that the `toc` extension
        # writes as heading ids. Content pages get no ids at all: an id from
        # a scraped page could shadow one the page's own scripts look up.
        for level in range(1, 7):
            attributes.setdefault(f"h{level}", set()).add("id")
    return nh3.Cleaner(
        tags=tags,
        attributes=attributes,
        url_schemes={"http", "https", "mailto"},
        link_rel="noopener noreferrer",
        tag_attribute_values={"a": {"target": {"_blank"}}},
        allowed_classes={"div": {"text-center"}, "span": set(_BADGE_CLASSES)},
        filter_style_properties={"text-align"},
    )


# Generated documents and the setup chat are shown without images. The docs
# pages show their own screenshots.
_CONTENT_CLEANER = _build_cleaner(heading_ids=False, images=False)
_DOCS_CLEANER = _build_cleaner(heading_ids=True, images=True)

# A job posting is scraped from the web and, after the clean-up, written by a model. Its
# renderers allow headings, paragraphs, lists and bold/italic, and nothing else: no links,
# images, tables, frames or attributes (``start`` on an ordered list is the one exception).
# An unknown tag is removed and its text kept, except script and style, whose content goes too.
_POSTING_CLEANER = nh3.Cleaner(
    tags={"h3", "h4", "h5", "p", "ul", "ol", "li", "strong", "em", "br"},
    attributes={"ol": {"start"}},
    url_schemes=set(),
    link_rel=None,
    clean_content_tags={"script", "style"},
)


_LEADING_H1_RE = re.compile(r"\A\s*<h1>(.*?)</h1>\s*", re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")


def drop_repeated_title(html: str, *names: str) -> str:
    """Remove a leading ``<h1>`` that names any of ``names`` (#1494).

    A document view already shows the document's name and the job above the
    card, so a briefing's own ``# Company Briefing | company | role`` heading
    repeats it at full size. An ``<h1>`` that names neither (a resume's
    candidate name) is kept.
    """
    match = _LEADING_H1_RE.match(html)
    if not match:
        return html
    heading = _html_stdlib.unescape(_TAG_RE.sub("", match.group(1))).casefold()
    if any(
        name.strip() and re.search(rf"(?<!\w){re.escape(name.strip().casefold())}(?!\w)", heading) for name in names
    ):
        return html[match.end() :]
    return html


def render_markdown(text: str, *, source: str = "") -> str:
    """Render Markdown to HTML with findajob-specific post-processing.

    Post-processing steps applied after Python-Markdown runs:
    - `::: centered` / `:::centered` fenced blocks → centered divs (pre-parse).
    - Language class attributes stripped from fenced code (``` blocks).
    - The result is sanitized last (see the module docstring): anything
      outside the allowlist, including every event handler and every
      `javascript:` / `data:` URL, is removed. Images are kept only for docs
      pages (``source`` set).
    - External links (http/https/mailto) get `target="_blank" rel="noopener noreferrer"`.
    - `.md` links are rewritten to `/docs/<slug>` when `source` is a
      docs-relative path (e.g., "setup/README.md"); when `source` is empty
      (the materials use case), `.md` links are left untouched.
    - Relative `<img src>` is rewritten to `/docs/<docs-relative-path>` under
      the same `source` gate, so embedded screenshots resolve through the
      viewer instead of against the page URL (#1053).
    """
    if not source:
        # Materials are LLM-written: centered blocks in any spelling (#1500),
        # 2-/3-space list nesting (#1494). Docs pages are hand-written and
        # keep their rendering.
        text = normalize_llm_markdown(text)
    text = _CENTERED_BLOCK_RE.sub(
        lambda m: f'<div class="text-center" markdown="1">\n{m.group(1)}\n</div>',
        text,
    )
    # `toc` adds `id=` attributes to headings so in-page `#section` anchors
    # resolve. Enable it only for docs (where `source` is set) to keep the
    # materials viewer's output byte-identical to its pre-refactor form.
    extensions = ["fenced_code", "tables", "md_in_html"]
    if source:
        extensions.append("toc")
    else:
        # Keep an ordered list from swallowing an adjacent bullet list (#1494).
        extensions.append("sane_lists")
    html = md_lib.markdown(text, extensions=extensions, output_format="html")
    html = _LANG_CLASS_RE.sub(r"\1", html)
    html = _ANCHOR_OPEN_RE.sub(lambda m: _rewrite_anchor(m, source=source), html)
    if source:
        html = _IMG_OPEN_RE.sub(lambda m: _rewrite_img(m, source=source), html)
    return (_DOCS_CLEANER if source else _CONTENT_CLEANER).clean(html)


def _rewrite_anchor(match: re.Match[str], *, source: str) -> str:
    attrs = match.group(1)
    href_match = _HREF_ATTR_RE.search(attrs)
    if not href_match:
        return match.group(0)
    href = href_match.group(1)
    new_href, is_external = _transform_href(href, source=source)
    new_attrs = attrs[: href_match.start()] + f'href="{new_href}"' + attrs[href_match.end() :]
    if is_external and "target=" not in new_attrs.lower():
        # The sanitizer adds rel="noopener noreferrer" to every link.
        new_attrs = new_attrs.rstrip() + ' target="_blank"'
    return f"<a {new_attrs}>"


def _rewrite_img(match: re.Match[str], *, source: str) -> str:
    attrs = match.group(1)
    src_match = _SRC_ATTR_RE.search(attrs)
    if not src_match:
        return match.group(0)
    src = src_match.group(1)
    if src.lower().startswith(_NON_RELATIVE_SRC_PREFIXES):
        return match.group(0)
    resolved = _resolve_against_source(src, source=source)
    if not resolved:
        return match.group(0)
    new_attrs = attrs[: src_match.start()] + f'src="/docs/{resolved}"' + attrs[src_match.end() :]
    return f"<img {new_attrs}>"


def _resolve_against_source(path_part: str, *, source: str) -> str:
    """Normalize a doc-relative path against `source`'s directory.

    `source` is the docs-relative path of the *file* being rendered, which is
    not always the slug's path ("getting-started" renders
    "getting-started/README.md"), so relative links must resolve against the
    file's directory.
    """
    source_dir = "/".join(source.split("/")[:-1])
    combined = f"{source_dir}/{path_part}" if source_dir else path_part
    parts: list[str] = []
    for seg in combined.split("/"):
        if seg == "..":
            if parts:
                parts.pop()
        elif seg and seg != ".":
            parts.append(seg)
    return "/".join(parts)


def _transform_href(href: str, *, source: str) -> tuple[str, bool]:
    if href.lower().startswith(_EXTERNAL_SCHEMES):
        return href, True
    if href.startswith("#") or not source:
        return href, False
    path_part, fragment = (href.split("#", 1) + [""])[:2]
    if not path_part.endswith(".md"):
        return href, False
    slug = _resolve_against_source(path_part, source=source)[: -len(".md")]
    if slug.endswith("/README"):
        slug = slug[: -len("/README")]
    elif slug == "README":
        slug = ""
    new_href = f"/docs/{slug}" if slug else "/docs/"
    return (f"{new_href}#{fragment}" if fragment else new_href), False


def render_chat_assistant_html(text: str) -> str:
    """Render an onboarding assistant chat turn to safe HTML.

    Two-step process:
    1. Replace ``<<<FILE: name>>> ... <<<END FILE: name>>>`` blocks with an
       inline badge span so the multi-KB emission blocks don't clog the chat.
       Uses the same regex compiled in :mod:`findajob.onboarding.parser`
       (``BLOCK_RE``) so the render-side and parse-side patterns can never
       drift. **Note:** badging is render-only — the parser reads the raw
       stored transcript from ``session.history``, not rendered HTML, so this
       does not affect emission detection.
    2. Pass the result through ``markdown.markdown`` with ``fenced_code``,
       ``tables``, and ``md_in_html`` extensions.

    The output passes through the same allowlist sanitizer as
    :func:`render_markdown`; the client inserts it as HTML (see
    ``static/onboarding-stream.js``), so this is the only place it is made
    safe. The docs-rewriting and external-link-rewriting paths are skipped —
    they don't apply to chat.
    """

    def _badge(match: re.Match[str]) -> str:
        name = match.group("name").strip()
        safe_name = _html_stdlib.escape(name)
        return (
            f'<span class="{" ".join(_BADGE_CLASSES)}" title="Captured for the parser">'
            f"\U0001f4c4 Captured: {safe_name}</span>"
        )

    text = _FILE_BLOCK_RE.sub(_badge, text)
    html = md_lib.markdown(text, extensions=["fenced_code", "tables", "md_in_html"], output_format="html")
    return _CONTENT_CLEANER.clean(html)


_POSTING_HEADING_LINE_RE = re.compile(r"#{1,6}\s+(\S.*)")
_POSTING_BULLET_LINE_RE = re.compile(r"[-*+]\s+(\S.*)")
_POSTING_NUMBER_LINE_RE = re.compile(r"(\d{1,3})[.)]\s+(\S.*)")


def parse_posting_markdown(md: str) -> list[Block]:
    """Read the small output a posting tidy may have: headings, lists and text, and nothing else.

    A line is a heading (``#`` to ``######`` and a space), a bullet (``-``, ``*`` or ``+`` and a
    space), a numbered item (up to three digits, ``.`` or ``)``, a space) or text. A blank line ends a
    block; consecutive text lines join with a space. No other Markdown is read: brackets, link
    definitions, emphasis marks, backticks and entities stay the literal text they are. One pass, so
    the time is linear in the length whatever the characters are.
    """
    blocks: list[Block] = []
    para: list[str] = []
    items: list[str] = []
    ordered = False
    start = 1

    def flush() -> None:
        if para:
            blocks.append(Para(" ".join(para)))
            para.clear()
        if items:
            blocks.append(ListBlock(ordered, tuple(items), start))
            items.clear()

    for raw in md.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip()
        if not line:
            flush()
            continue
        heading = _POSTING_HEADING_LINE_RE.fullmatch(line)
        bullet = _POSTING_BULLET_LINE_RE.fullmatch(line)
        number = _POSTING_NUMBER_LINE_RE.fullmatch(line)
        if heading:
            flush()
            blocks.append(Heading(" ".join(heading.group(1).split())))
        elif bullet or number:
            if para or (items and ordered != (number is not None)):
                flush()
            item = number or bullet
            assert item is not None
            if not items:
                ordered = number is not None
                start = int(item.group(1)) if number else 1
            items.append(" ".join(item.group(item.lastindex or 1).split()))
        else:
            if items:
                flush()
            para.append(" ".join(line.split()))
    flush()
    return blocks


def render_posting_markdown(md: str) -> str:
    """Render a tidied posting (text written by a model) to safe HTML.

    The text is read by :func:`parse_posting_markdown`, a line parser that knows only headings, lists
    and paragraphs, and drawn by :func:`render_posting_blocks`, which escapes every word and cleans
    the result last. It is not run through a Markdown library: a library's rules (reference
    definitions, nested brackets) are more than a model's output needs and can be made slow.
    """
    return render_posting_blocks(parse_posting_markdown(md))


def render_posting_blocks(blocks: list[Block]) -> str:
    """Render the deterministic layout (:func:`findajob.posting_format.format_plain`) to safe HTML.

    Every word is escaped and written straight into the tags, with no Markdown round trip, so text
    such as "1986. A good year" or "<5 years" cannot turn into markup. The cleaner still runs last.
    """
    parts: list[str] = []
    for block in blocks:
        if isinstance(block, Heading):
            parts.append(f"<h3>{_html_stdlib.escape(block.text)}</h3>")
        elif isinstance(block, Para):
            parts.append(f"<p>{_html_stdlib.escape(block.text)}</p>")
        elif isinstance(block, ListBlock):
            items = "".join(f"<li>{_html_stdlib.escape(item)}</li>" for item in block.items)
            if block.ordered:
                start = f' start="{block.start}"' if block.start != 1 else ""
                parts.append(f"<ol{start}>{items}</ol>")
            else:
                parts.append(f"<ul>{items}</ul>")
    return _POSTING_CLEANER.clean("".join(parts))
