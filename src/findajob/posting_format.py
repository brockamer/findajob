"""Lay out the stored text of a job posting (#1512).

``jobs.raw_jd_text`` is whatever a source gave findajob: pandoc's 72-column plain text, one
sentence per line from an API, a paste, or, when pandoc failed, raw HTML. This module turns
it into headings, paragraphs and lists without a model, and holds the guard that decides
whether a model's tidier version may replace that layout.

* :func:`source_text` is the text both the model and the guard see.
* :func:`format_plain` is the free, instant layout. It never drops, adds or changes a word:
  the tests pin that its token sequence equals the source's.
* :func:`tokens` is the one way words are counted, for the layout and the guard alike.

Nothing here reads a database, calls a model or produces user-facing text.
"""

from __future__ import annotations

import bisect
import hashlib
import html
import re
import unicodedata
from dataclasses import dataclass

import nh3

from findajob.classification import MIN_USABLE_JD_CHARS

# Bump when the role prompt or the guard changes, in a release: every posting then misses its cache
# and may be tidied once more. The role file is deliberately not hashed. It is editable, and a
# hash of it would quietly re-bill every posting after an edit.
FORMAT_VERSION = 1


def cache_key(raw: str | None) -> str:
    """The key a tidied copy is stored under: the format version and a hash of the stored text.

    It is checked when the copy is read, so no writer of ``jobs.raw_jd_text`` has to know about the
    cache: a posting whose text changed misses by itself.
    """
    digest = hashlib.sha256((raw or "").strip().encode("utf-8")).hexdigest()[:32]
    return f"{FORMAT_VERSION}:{digest}"


# --------------------------------------------------------------------------- tokens

# A leading list marker: a bullet sign, or a number with "." or ")". Dropped on both sides of a
# comparison, so "1." to "-" is a layout change and not a word change.
_MARKER_RE = re.compile(r"^\s*(?:[-*+•·▪◦●‣–—]|\(?\d{1,3}[.)])\s+")
_HEADING_MARK_RE = re.compile(r"^\s*#{1,6}\s+")
_WORD_RE = re.compile(r"[^\W_]+(?:['’][^\W_]+)*")


def _lines(text: str) -> list[str]:
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def line_tokens(line: str, *, strip_headings: bool = False) -> list[str]:
    """The words of one line: NFKC, casefolded, backslashes removed, a leading marker dropped.

    ``strip_headings`` also drops a leading ``#`` run, for a model's Markdown output.
    """
    line = unicodedata.normalize("NFKC", line)
    if strip_headings:
        line = _HEADING_MARK_RE.sub("", line, count=1)
    line = _MARKER_RE.sub("", line, count=1)
    return _WORD_RE.findall(line.casefold().replace("\\", ""))


def tokens(text: str, *, strip_headings: bool = False) -> list[str]:
    """Every word of ``text`` in order. Layout (blank lines, markers, case) does not count."""
    out: list[str] = []
    for line in _lines(text):
        out.extend(line_tokens(line, strip_headings=strip_headings))
    return out


# --------------------------------------------------------------------------- source text

_BLOCK_TAG_RE = re.compile(r"<(?:p|div|li|ul|ol|br|h[1-6])\b", re.IGNORECASE)
# The attribute part of a tag is bounded and stops at the next "<", so a text of unclosed tags is linear.
_BLOCK_TAG_SUB_RE = re.compile(r"</?(?:p|div|li|ul|ol|br|h[1-6])\b[^<>]{0,500}>", re.IGNORECASE)
_LIST_ITEM_TAG_RE = re.compile(r"<li\b[^<>]{0,500}>", re.IGNORECASE)
_LOOKS_LIKE_HTML_MIN = 3
_PLACEHOLDER_RE = re.compile(
    r"^\[(?:No description available|No URL available|ERROR fetching JD|LinkedIn JD unavailable)", re.IGNORECASE
)
_PLACEHOLDER_MAX_CHARS = 300


def is_placeholder(text: str | None) -> bool:
    """True for the bracketed stand-ins findajob stores when it had no posting to save."""
    stripped = (text or "").strip()
    return bool(_PLACEHOLDER_RE.match(stripped)) and stripped.endswith("]") and len(stripped) <= _PLACEHOLDER_MAX_CHARS


def _strip_html(text: str) -> str:
    """Raw HTML (stored when pandoc failed) to plain lines. Scripts and styles lose their content."""
    text = _LIST_ITEM_TAG_RE.sub("\n- ", text)
    text = _BLOCK_TAG_SUB_RE.sub("\n", text)
    text = nh3.clean(text, tags=set(), attributes={}, link_rel=None, clean_content_tags={"script", "style"})
    text = html.unescape(text)
    lines = [line.strip() for line in _lines(text)]
    joined = re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
    # Items the page separated with whitespace are still one list.
    return re.sub(r"(?m)^(- .*)\n\n+(?=- )", r"\1\n", joined)


def source_text(raw: str | None) -> str:
    """The posting text a model and the guard both see.

    Line ends are normalised. A text that looks like HTML (the pandoc-failure fallback) has its
    block tags turned into line breaks and every other tag removed.
    """
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n")
    if len(_BLOCK_TAG_RE.findall(text)) >= _LOOKS_LIKE_HTML_MIN:
        text = _strip_html(text)
    return text.strip()


# --------------------------------------------------------------------------- blocks


@dataclass(frozen=True)
class Heading:
    text: str


@dataclass(frozen=True)
class Para:
    text: str


@dataclass(frozen=True)
class ListBlock:
    ordered: bool
    items: tuple[str, ...]
    start: int = 1


Block = Heading | Para | ListBlock

_ORDERED_RE = re.compile(r"^\s*\(?(\d{1,3})[.)]\s+")
_HEADING_MAX_CHARS = 60
_HEADING_MAX_WORDS = 8
_WRAP_MAX_LINE = 80
_WRAP_MIN_LINE = 40


def _clean_line(line: str) -> str:
    return line.replace("\xa0", " ").expandtabs(4).rstrip()


def _squash(text: str) -> str:
    return " ".join(text.split())


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_label(line: str) -> bool:
    """A short line ending in a colon: ``Duties:``, which introduces what follows."""
    s = line.strip()
    return 0 < len(s) <= _HEADING_MAX_CHARS and s.endswith(":")


def _shape_of_heading(line: str) -> bool:
    """A short line with no sentence ending that could be a heading, judged on its own."""
    s = line.strip()
    if not s or len(s) > _HEADING_MAX_CHARS or len(s.split()) > _HEADING_MAX_WORDS:
        return False
    if s[-1] in ".,;!?":
        return False
    if "," in s or "|" in s:
        return False
    # "Location: Denver" is a label with a value, not a heading; "Duties:" is a heading.
    return not re.search(r":\s+\S", s)


def _hard_wrapped(lines: list[str]) -> bool:
    """Pandoc's shape: at least two lines, all at most 80 characters, all but the last at least 40.

    A greedy wrap also leaves a tell-tale gap: no line has room for the first word of the next one
    inside the longest line's width. Sentence-per-line text of similar length does not have it.
    """
    if len(lines) < 2:
        return False
    stripped = [line.strip() for line in lines]
    if any(len(s) > _WRAP_MAX_LINE for s in stripped):
        return False
    if not all(len(s) >= _WRAP_MIN_LINE for s in stripped[:-1]):
        return False
    width = max(len(s) for s in stripped)
    return all(len(a) + 1 + len(b.split()[0]) > width for a, b in zip(stripped, stripped[1:], strict=False))


def _paragraphs(lines: list[str]) -> list[Para]:
    lines = [line.strip() for line in lines if line.strip()]
    if not lines:
        return []
    if _hard_wrapped(lines):
        return [Para(_squash(" ".join(lines)))]
    return [Para(_squash(line)) for line in lines]


@dataclass
class _Item:
    ordered: bool
    start: int
    parts: list[str]


def _continues_item(line: str) -> bool:
    """Whether a non-marker line that follows a list item is the rest of that item.

    An indented line is (pandoc indents the wrapped part of an item). A line at the margin is
    only when it does not start a new sentence: it is not a ``Label:`` line and does not begin
    with a capital letter.
    """
    if _indent(line) > 0:
        return True
    return not _is_label(line) and not line.lstrip()[:1].isupper()


def _split_block(lines: list[str]) -> list[tuple[str, list]]:
    """Cut one blank-line-free block into runs of text lines and runs of list items."""
    runs: list[tuple[str, list]] = []
    for line in lines:
        marker = _MARKER_RE.match(line)
        if marker:
            ordered = _ORDERED_RE.match(line)
            item = _Item(bool(ordered), int(ordered.group(1)) if ordered else 1, [line[marker.end() :].strip()])
            if runs and runs[-1][0] == "items":
                runs[-1][1].append(item)
            else:
                runs.append(("items", [item]))
        elif runs and runs[-1][0] == "items" and _continues_item(line):
            runs[-1][1][-1].parts.append(line.strip())
        elif runs and runs[-1][0] == "text":
            runs[-1][1].append(line)
        else:
            runs.append(("text", [line]))
    return runs


def _list_blocks(items: list[_Item]) -> list[ListBlock]:
    out: list[ListBlock] = []
    group: list[_Item] = []
    for item in items:
        if group and group[0].ordered != item.ordered:
            out.append(ListBlock(group[0].ordered, tuple(_squash(" ".join(i.parts)) for i in group), group[0].start))
            group = []
        group.append(item)
    if group:
        out.append(ListBlock(group[0].ordered, tuple(_squash(" ".join(i.parts)) for i in group), group[0].start))
    return out


def _block_blocks(lines: list[str]) -> list[Block]:
    out: list[Block] = []
    runs = _split_block(lines)
    for n, (kind, content) in enumerate(runs):
        if kind == "items":
            out.extend(_list_blocks(content))
            continue
        text_lines = list(content)
        followed_by_items = n + 1 < len(runs) and runs[n + 1][0] == "items"
        label: str | None = None
        if followed_by_items and _is_label(text_lines[-1]):
            label = text_lines.pop().strip()
        out.extend(_paragraphs(text_lines))
        if label is not None:
            out.append(Heading(_squash(label)))
    return out


def format_plain(source: str | None) -> list[Block]:
    """A posting's text as headings, paragraphs and lists. No word is dropped, added or changed.

    ``source`` is the output of :func:`source_text`. Placeholders and empty text give ``[]``.
    """
    if not source or not source.strip() or is_placeholder(source):
        return []
    raw_blocks: list[list[str]] = []
    current: list[str] = []
    for line in (_clean_line(x) for x in _lines(source)):
        if line.strip():
            current.append(line)
        elif current:
            raw_blocks.append(current)
            current = []
    if current:
        raw_blocks.append(current)

    blocks: list[Block] = []
    for i, lines in enumerate(raw_blocks):
        if len(lines) == 1 and not _MARKER_RE.match(lines[0]) and _is_heading_line(lines[0], raw_blocks, i):
            blocks.append(Heading(_squash(lines[0])))
        else:
            blocks.extend(_block_blocks(lines))
    return blocks


def _is_heading_line(line: str, raw_blocks: list[list[str]], i: int) -> bool:
    """A one-line block that reads as a heading: all caps, ends with a colon, or leads into body text."""
    s = line.strip()
    if not _shape_of_heading_or_label(s):
        return False
    if _is_label(s) or (s.isupper() and any(c.isalpha() for c in s)):
        return True
    if i + 1 >= len(raw_blocks):
        return False
    nxt = raw_blocks[i + 1]
    if _MARKER_RE.match(nxt[0]):
        return True
    # Followed by body text; a following one-line heading-shaped block is not body text.
    return not (len(nxt) == 1 and _shape_of_heading(nxt[0]))


def _shape_of_heading_or_label(s: str) -> bool:
    if _is_label(s):
        return len(s.split()) <= _HEADING_MAX_WORDS and "|" not in s
    return _shape_of_heading(s)


# --------------------------------------------------------------------------- the guard

# A tidied posting is shown in place of the plain layout only if it keeps at least this share
# of the source's words. A site menu and a footer are a small part of a page; half the posting
# gone is a model that cut real content.
MIN_KEPT_SHARE = 0.6
# A line the model dropped from between the first and last line it kept may have at most this many
# words ("Apply now", "Share this job"). A longer one is a sentence of the posting.
MAX_MIDDLE_DROP_TOKENS = 6
# Cost caps for the line walk. ``_MAX_LINES`` bounds the lines of either side; ``_MAX_WALK_STEPS`` bounds
# the source lines the walk looks at in all. A real posting uses a few hundred steps.
_MAX_LINES = 5000
_MAX_WALK_STEPS = 300_000
# Candidates checked for the "this line is a cut-short copy of a source line" reason, per output line.
_PARTIAL_PROBES = 50

_MARKUP_RES = (
    re.compile(r"<[A-Za-z/!]"),
    re.compile(r"\]\("),
    re.compile(r"!\["),
    re.compile(r"(?m)^[ \t]*```"),
    re.compile(r"(?m)^[ \t]*\|.*\|[ \t]*$"),
    re.compile(r"(?m)^[ \t]*>"),
)


@dataclass(frozen=True)
class TidyCheck:
    """The guard's verdict. ``reason`` is empty when ``ok``; ``kept_share`` is 0.0 until words are aligned."""

    ok: bool
    reason: str
    kept_share: float = 0.0


def _reject(reason: str, kept_share: float = 0.0) -> TidyCheck:
    return TidyCheck(False, reason, kept_share)


_BULLET_RE = re.compile(r"^\s*[-*+•·▪◦●‣–—]\s+")
_NUMBER_RE = re.compile(r"^\s*\(?\d{1,3}[.)]\s+")
# A bare dash or bullet sign between words is a list marker a flattened page left inline
# ("What you will do - Answer ..."). It is not a word on either side of the comparison.
_BARE_MARKS = frozenset("-•·▪◦●‣–—")


@dataclass(frozen=True)
class _Line:
    """One line, normalised: NFKC, its leading list marker and bare dashes removed, split on whitespace."""

    words: tuple[str, ...]
    marked: bool  # it began with a list marker
    numbered: bool  # ... a number marker
    alnum: int  # the words that count for the kept share


def _norm_line(line: str, *, output: bool) -> _Line:
    line = unicodedata.normalize("NFKC", line)
    if output:
        line = _HEADING_MARK_RE.sub("", line, count=1)
    numbered = _NUMBER_RE.match(line) is not None
    marked = numbered or _BULLET_RE.match(line) is not None
    if marked:
        line = (_NUMBER_RE if numbered else _BULLET_RE).sub("", line, count=1)
    words = tuple(w for w in line.split() if w not in _BARE_MARKS)
    return _Line(words, marked, numbered, len(_WORD_RE.findall(" ".join(words).casefold())))


def check_tidy(source: str, md: str) -> TidyCheck:
    """Decide whether ``md`` is ``source`` with its layout changed and nothing else.

    ``source`` is :func:`source_text` of the stored posting; ``md`` is a model's output. Both are cut
    into lines and normalised: NFKC, the leading list marker removed (on the output a heading ``#``
    run too), bare dashes and bullet signs removed, whitespace split. The output's words must then
    be the words of some of the source's lines, whole, in order, character for character and case
    included. Where the output breaks its lines is layout and is free: a line may be joined to the
    next or cut at a word. Source lines left out before the first kept line and after the last are
    page chrome. A line left out between kept lines must be short and stand alone in the source (a
    button, not the tail of a wrapped paragraph). A number marker the output puts on text that did
    not start a numbered source line is a changed word. The walk looks at each source line a bounded
    number of times, so the time does not depend on the text. A rejection reason is one of
    ``empty_source``, ``empty``, ``too_short``, ``markup``, ``too_complex``, ``added_or_moved``,
    ``partial_line``, ``long_middle_deletion`` and ``too_much_removed``.
    """
    raw_lines = _lines(source)
    src: list[_Line] = []
    src_raw: list[int] = []
    for n, raw in enumerate(raw_lines):
        line = _norm_line(raw, output=False)
        if line.words:
            src.append(line)
            src_raw.append(n)
    total_words = sum(line.alnum for line in src)
    if not total_words:
        return _reject("empty_source")
    out_words = tokens(md, strip_headings=True)
    if not out_words:
        return _reject("empty")
    if len(md.strip()) < MIN_USABLE_JD_CHARS:
        return _reject("too_short")
    if any(rx.search(md) for rx in _MARKUP_RES):
        return _reject("markup")
    out_lines = _lines(md)
    if len(src) > _MAX_LINES or len(out_lines) > _MAX_LINES:
        return _reject("too_complex")
    flat: list[str] = []
    number_marks: list[int] = []  # where in ``flat`` an output line began with a number marker
    for raw in out_lines:
        line = _norm_line(raw, output=True)
        if line.numbered and line.words:
            number_marks.append(len(flat))
        flat.extend(line.words)
    if not flat:
        return _reject("empty")

    by_first: dict[str, list[int]] = {}
    for i, line in enumerate(src):
        by_first.setdefault(line.words[0], []).append(i)

    steps = 0
    kept = [False] * len(src)
    starts: dict[int, bool] = {}  # output word index where a source line starts -> that line had a marker
    pointer = 0
    q = 0
    while q < len(flat):
        candidates = by_first.get(flat[q], [])
        found = -1
        for c in range(bisect.bisect_left(candidates, pointer), len(candidates)):
            line = src[candidates[c]]
            steps += len(line.words)
            if steps > _MAX_WALK_STEPS:
                return _reject("too_complex")
            if tuple(flat[q : q + len(line.words)]) == line.words:
                found = candidates[c]
                break
        if found < 0:
            reason = _why_unmatched(src, candidates, pointer, flat[q:])
            return _reject(reason, _kept_share(src, kept, total_words))
        kept[found] = True
        starts[q] = src[found].marked
        pointer = found + 1
        q += len(src[found].words)

    kept_share = _kept_share(src, kept, total_words)
    if any(not starts.get(at, False) for at in number_marks):
        return _reject("added_or_moved", kept_share)
    kept_at = [k for k, flag in enumerate(kept) if flag]
    for k in range(kept_at[0] + 1, kept_at[-1]):
        if not kept[k] and (src[k].alnum > MAX_MIDDLE_DROP_TOKENS or not _stands_alone(raw_lines, src_raw[k])):
            return _reject("long_middle_deletion", kept_share)
    if kept_share < MIN_KEPT_SHARE:
        return _reject("too_much_removed", kept_share)
    return TidyCheck(True, "", kept_share)


def _kept_share(src: list[_Line], kept: list[bool], total_words: int) -> float:
    return sum(line.alnum for line, flag in zip(src, kept, strict=True) if flag) / total_words


def _stands_alone(raw_lines: list[str], n: int) -> bool:
    """Whether source line ``n`` is a block of one line: blank (or no) lines on both sides."""
    before = n == 0 or not raw_lines[n - 1].strip()
    after = n + 1 >= len(raw_lines) or not raw_lines[n + 1].strip()
    return before and after


def _why_unmatched(src: list[_Line], candidates: list[int], pointer: int, rest: list[str]) -> str:
    """``partial_line`` when the output ends part way through a source line, otherwise ``added_or_moved``."""
    start = bisect.bisect_left(candidates, pointer)
    for i in candidates[start : start + _PARTIAL_PROBES]:
        words = src[i].words
        if len(words) > len(rest) and words[: len(rest)] == tuple(rest):
            return "partial_line"
    return "added_or_moved"
