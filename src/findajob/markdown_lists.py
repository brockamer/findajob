"""Normalize list indentation in LLM-written Markdown before rendering (#1494).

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
    fence: str | None = None
    fence_shift = 0  # how far a fence inside a list item was moved; its body moves with it
    after_blank = False
    for line in text.split("\n"):
        if fence is not None:
            out.append(_shift(line, fence_shift))
            if line.strip().startswith(fence):
                fence = None
            continue
        expanded = line.expandtabs(_STEP)
        indent = len(expanded) - len(expanded.lstrip(" "))
        fence_match = _FENCE_RE.match(expanded)
        if fence_match and (not stack or indent == 0):
            stack.clear()
            fence, fence_shift = fence_match.group(1)[:3], 0
            out.append(line)
            continue
        if indent == 0 and expanded.startswith("#"):
            stack.clear()
            out.append(line)
            after_blank = False
            continue
        if not expanded.strip():
            after_blank = True
            out.append(line)
            continue
        marker = _MARKER_RE.match(expanded)
        if marker:
            while stack and stack[-1][0] >= indent:
                stack.pop()
            if not stack and indent > 0 and after_blank:
                # An indented marker after a blank line with no open list is
                # an indented block, not a list item: leave it alone.
                out.append(line)
                after_blank = False
                continue
            level = len(stack)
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
                fence, fence_shift = fence_match.group(1)[:3], new_indent - indent
            out.append(" " * new_indent + expanded.lstrip(" "))
        else:
            if after_blank or not stack:
                stack.clear()
            out.append(line)
        after_blank = False
    return "\n".join(out)


def _shift(line: str, by: int) -> str:
    """Move ``line`` right by ``by`` spaces, or left by up to ``-by`` leading spaces."""
    if by >= 0 or not line.strip():
        return " " * by + line if line.strip() else line
    expanded = line.expandtabs(_STEP)
    lead = len(expanded) - len(expanded.lstrip(" "))
    return expanded[min(lead, -by) :]
