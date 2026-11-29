"""Post-checks on tailored-resume sections (#1224).

Rule 6 of ``config/roles/resume_tailor.md`` says a master resume without an
Education section gets none in the tailored resume, and no ``[MISSING: ...]``
flag for one. A JD that requires a degree can still make the model add one
(seen on a real prep). A prompt instruction cannot be relied on for this, so
``drop_invented_education`` removes such a section in code.

The check is lopsided on purpose. ``master_has_education`` accepts any short
label line that starts with "Education" (heading, bold or plain), so a real
section written in any style is never removed. ``drop_invented_education``
removes only a Markdown heading whose whole text is "Education", so a combined
heading such as "Education & Certifications" is left alone.
"""

from __future__ import annotations

import re

from findajob.prep.resume_markers import _heading_levels

# Characters stripped from a line before its text is compared as a label.
_LABEL_STRIP = "#*_: \t"
# A master-resume label longer than this is prose, not a section label.
_MAX_LABEL_CHARS = 60
_EDU_START_RE = re.compile(r"education\b", re.IGNORECASE)


def _label(line: str) -> str:
    return line.strip().strip(_LABEL_STRIP).replace("*", "").replace("_", "").strip()


def master_has_education(master_text: str) -> bool:
    """True when some line of the master resume reads as an Education label:
    a heading, a bold line or a bare line that starts with "Education"."""
    for line in master_text.splitlines():
        stripped = line.strip()
        if not stripped or len(stripped) > _MAX_LABEL_CHARS or stripped.startswith(("-", "+")):
            continue
        if _EDU_START_RE.match(_label(stripped)):
            return True
    return False


def drop_invented_education(resume_md: str, master_text: str) -> tuple[str, bool]:
    """Remove every ``Education`` heading section from ``resume_md`` when the
    master resume has no Education section. A section runs to the next heading
    of the same or higher level. Returns the text and whether anything went."""
    if master_has_education(master_text):
        return resume_md, False

    lines = resume_md.splitlines(keepends=True)
    levels = _heading_levels(lines)
    keep: list[str] = []
    removed = False
    skip_level = 0
    for line, level in zip(lines, levels, strict=True):
        if skip_level:
            if level == 0 or level > skip_level:
                continue
            skip_level = 0
        if level and _label(line).casefold() == "education":
            skip_level = level
            removed = True
            continue
        keep.append(line)

    if not removed:
        return resume_md, False
    # Close the gap the section left: at most one blank line between sections,
    # and the text ends with one newline.
    text = re.sub(r"\n{3,}", "\n\n", "".join(keep)).rstrip("\n") + "\n"
    return text, True
