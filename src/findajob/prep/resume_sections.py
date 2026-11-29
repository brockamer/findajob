"""Post-checks on tailored-resume sections (#1224).

Rule 6 of ``config/roles/resume_tailor.md`` says a master resume without an
Education section gets none in the tailored resume, and no ``[MISSING: ...]``
flag for one. A JD that requires a degree can still make the model add one
(seen on a real prep: ``## Education`` with only a ``[MISSING: ...]`` flag).
A prompt instruction cannot be relied on for this, so
``drop_invented_education`` removes such a section in code.

Removing a real degree from a resume is the worst outcome, so only a section
that holds nothing at all is removed: every non-blank line of its body is a
``[MISSING: ...]`` or ``[VERIFY: ...]`` flag. A section with any other text is
kept, even one the tailor may have made up. Comparing that text with the master
resume was tried and deleted real degrees written in a different form
("B.S. EE" against "Bachelor of Science"), so it is not done.
"""

from __future__ import annotations

import re

from findajob.prep.resume_markers import _heading_levels

# Characters stripped from a heading line before its text is compared.
_LABEL_STRIP = "#*_: \t"
# A tailored-resume heading that names an Education section.
_EDU_HEADING_RE = re.compile(r"^(?:educat\w*|academic\w*)(?:\s+(?:background|history|and\s+training))?$")
_FLAG_RE = re.compile(r"\[(?:MISSING|VERIFY):[^\]]*\]", re.IGNORECASE)
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s*")


def _heading_text(line: str) -> str:
    text = line.strip().strip(_LABEL_STRIP).replace("*", "").replace("_", "").strip()
    return " ".join(text.casefold().split())


def _is_education_heading(line: str) -> bool:
    return bool(_EDU_HEADING_RE.match(_heading_text(line)))


def _body_is_flags_only(body: list[str]) -> bool:
    """True when the body has at least one flag and no other text. A
    sub-heading is text: a degree may be written as one."""
    for line in body:
        if _BULLET_RE.sub("", _FLAG_RE.sub("", line)).strip():
            return False
    return any(_FLAG_RE.search(line) for line in body)


def drop_invented_education(resume_md: str) -> tuple[str, bool]:
    """Remove each Education section of ``resume_md`` whose body is flags only
    (see the module docstring). Returns the text and whether anything went.

    A section ends at the next heading at or above its own level. An H1
    Education heading ends at the level the other sections use, so a heading
    written one level too high does not swallow the sections after it."""
    lines = resume_md.splitlines(keepends=True)
    levels = _heading_levels(lines)
    heading_idx = [i for i, lv in enumerate(levels) if lv]

    keep: list[str] = []
    removed = False
    i = 0
    while i < len(lines):
        level = levels[i]
        if not (level and _is_education_heading(lines[i])):
            keep.append(lines[i])
            i += 1
            continue
        stop_level = level
        if level == 1:
            # An H1 Education among H2 sections: end at the next sibling.
            others = [levels[j] for j in heading_idx if j not in (i, heading_idx[0])]
            stop_level = min(others) if others else level
        end = i + 1
        while end < len(lines) and not (levels[end] and levels[end] <= stop_level):
            end += 1
        if _body_is_flags_only(lines[i + 1 : end]):
            removed = True
        else:
            keep.extend(lines[i:end])
        i = end

    if not removed:
        return resume_md, False
    # A removed final section leaves its leading blank line behind; trim only
    # the end of the text, never blank lines elsewhere.
    text = "".join(keep).rstrip("\n")
    return (text + "\n" if resume_md.endswith("\n") else text), True
