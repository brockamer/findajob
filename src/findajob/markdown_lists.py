"""Normalize LLM-written Markdown before rendering (#1494, #1500).

``normalize_llm_markdown`` runs both passes below; the web view and pandoc
call it so the two renderers see the same text.

Centered blocks (#1500). The resume prompt asks for a pandoc fenced div,
``::: centered`` … ``:::``. Models write it with or without the space and
sometimes on one line, which pandoc does not read as a div and the web
renderer did not match. ``normalize_centered_blocks`` rewrites every shape to
the multi-line form with blank lines around it.

List indentation (#1494).

LLMs nest lists with 2 or 3 spaces. Python-Markdown nests a list only under a
4-space indent, so those lists flatten, and a numbered list with 2-space ``- ``
sub-lines runs on as one numbered list. Pandoc reads the same text by its own
rule (content aligns to the marker's text). Re-indenting every list line to 4
spaces per nesting level gives both renderers the structure the writer meant.

Nesting is decided by comparing a line's indent with the open list items'
marker indents, so 2-, 3- and 4-space nesting all map to the same output and
4-space input is returned unchanged. Fenced code blocks and text outside a
list are never touched.
"""

from __future__ import annotations

import re

_MARKER_RE = re.compile(r"^( *)((?:[-*+])|(?:\d{1,9}[.)]))( +)(.*)$")
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_STEP = 4


def normalize_list_indent(text: str) -> str:
    """Return ``text`` with list lines re-indented to 4 spaces per level."""
    out: list[str] = []
    # Open list items, outermost first: (marker indent in the input, output level).
    stack: list[tuple[int, int]] = []
    kind_at_level: dict[int, str] = {}  # "ul" or "ol": the last marker type seen at each level
    fence: str | None = None  # the opening fence run, e.g. "```" or "````"
    fence_shift = 0  # how far a fence inside a list item was moved; its body moves with it
    in_code = False  # inside a top-level indented (4-space) code block
    # False at the start: an LLM reply that begins with an indented list is a
    # list, not a code block.
    after_blank = False
    for line in text.split("\n"):
        if fence is not None:
            out.append(_shift(line, fence_shift))
            if _closes(line, fence):
                fence = None
            continue
        expanded = line.expandtabs(_STEP)
        indent = len(expanded) - len(expanded.lstrip(" "))
        blank = not expanded.strip()
        if in_code:
            if blank or indent >= _STEP:
                out.append(line)
                after_blank = blank
                continue
            in_code = False
        if blank:
            after_blank = True
            out.append(line)
            continue
        if not stack and indent >= _STEP and after_blank:
            # A top-level indented code block: leave it and its lines alone.
            in_code = True
            out.append(line)
            after_blank = False
            continue
        fence_match = _FENCE_RE.match(expanded)
        if fence_match and (not stack or indent == 0):
            stack.clear()
            kind_at_level.clear()
            fence, fence_shift = fence_match.group(1), 0
            out.append(line)
            after_blank = False
            continue
        if indent == 0 and expanded.startswith("#"):
            stack.clear()
            kind_at_level.clear()
            out.append(line)
            after_blank = False
            continue
        marker = _MARKER_RE.match(expanded)
        if marker:
            while stack and stack[-1][0] >= indent:
                stack.pop()
            level = len(stack)
            kind = "ul" if marker.group(2) in "-*+" else "ol"
            if level == 0 and not after_blank and kind_at_level.get(level, kind) != kind:
                # A bullet right after a numbered item (or the reverse) starts a
                # new list. A blank line makes both renderers agree; without it
                # sane_lists glues the line onto the item. Only at the top level:
                # inside a list item a blank line would pull the parent's next
                # item into the inner list in Python-Markdown.
                out.append("")
            kind_at_level[level] = kind
            for deeper in [k for k in kind_at_level if k > level]:
                del kind_at_level[deeper]
            stack.append((indent, level))
            out.append(" " * (_STEP * level) + expanded.lstrip(" "))
        elif stack and indent > 0:
            # Continuation of the deepest item that opened left of this line.
            while len(stack) > 1 and stack[-1][0] >= indent:
                stack.pop()
            level = stack[-1][1]
            new_indent = _STEP * (level + 1)
            fence_match = _FENCE_RE.match(expanded.lstrip(" "))
            if fence_match:
                fence, fence_shift = fence_match.group(1), new_indent - indent
            out.append(" " * new_indent + expanded.lstrip(" "))
        else:
            if after_blank or not stack:
                stack.clear()
                kind_at_level.clear()
            out.append(line)
        after_blank = False
    return "\n".join(out)


def _closes(line: str, fence: str) -> bool:
    """True when ``line`` closes ``fence``: the same character, at least as many, nothing after."""
    stripped = line.strip()
    return len(stripped) >= len(fence) and stripped == fence[0] * len(stripped)


def _shift(line: str, by: int) -> str:
    """Move ``line`` right by ``by`` spaces, or left by up to ``-by`` leading spaces."""
    if by >= 0 or not line.strip():
        return " " * by + line if line.strip() else line
    expanded = line.expandtabs(_STEP)
    lead = len(expanded) - len(expanded.lstrip(" "))
    return expanded[min(lead, -by) :]


_CENTER_OPEN_RE = re.compile(r"^ {0,3}:::\s*centered(?![\w-])\s*(.*?)\s*$")
_CENTER_INLINE_CLOSE_RE = re.compile(r"^(.*?)\s*:::\s*$")


def normalize_centered_blocks(text: str) -> str:
    """Rewrite every ``::: centered`` block to ``\\n\\n::: centered\\n…\\n:::\\n\\n``."""
    out: list[str] = []
    fence: str | None = None
    open_block = False
    # Where the open block starts in `out`, and the input lines it came from,
    # so a block that never closes can be put back as it was.
    open_at = 0
    open_source: list[str] = []
    for line in text.split("\n"):
        if open_block:
            open_source.append(line)
        if fence is not None:
            out.append(line)
            if _closes(line, fence):
                fence = None
            continue
        fence_match = _FENCE_RE.match(line.expandtabs(_STEP))
        if fence_match and not open_block:
            fence = fence_match.group(1)
            out.append(line)
            continue
        if not open_block:
            opener = _CENTER_OPEN_RE.match(line)
            if not opener:
                out.append(line)
                continue
            body = opener.group(1)
            closed = _CENTER_INLINE_CLOSE_RE.match(body) if body else None
            if closed and not closed.group(1):
                continue  # an empty one-line block: drop it
            open_at = len(out)
            if out and out[-1].strip():
                out.append("")
            out.append("::: centered")
            if closed:
                out.append(closed.group(1))
                out.append(":::")
                out.append("")
            else:
                if body:
                    out.append(body)
                open_block = True
                open_source = [line]
            continue
        closed = _CENTER_INLINE_CLOSE_RE.match(line)
        if closed:
            if closed.group(1).strip():
                out.append(closed.group(1).strip())
            out.append(":::")
            out.append("")
            open_block = False
        else:
            out.append(line)
    if open_block:
        # No closing ":::": put the original lines back rather than center
        # the rest of the document.
        out[open_at:] = open_source
    # A blank line added next to an existing one is harmless outside code, and
    # nothing inside a fenced block is touched, so no collapsing pass is needed.
    return "\n".join(out)


def normalize_llm_markdown(text: str) -> str:
    """Both passes, centered blocks first: what the web view and pandoc render."""
    return normalize_list_indent(normalize_centered_blocks(text))
