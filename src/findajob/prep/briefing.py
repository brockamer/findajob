"""Canonical briefing resolver for a prep folder.

Single source of truth for "where is the briefing in this prep folder", routed
through by every briefing reader (podcast, study/flashcards, interview-prep, and
the Phase-B resume tailorer). Consolidating these mirrors the ``company_match()``
discipline: before this helper, three readers used a case-sensitive
``re.search(r"Briefing.*\\.md$")`` that could not see the bare ``briefing.md``
that speculative jobs copy in, and the fourth (canonical) reader globbed both
names but selected ``[0]`` with no newest-wins ordering.

Resolution order:
1. The prep-generated Title-Cased ``{Prefix} Briefing - ....md`` — newest by
   mtime when several drafts exist (e.g. a regenerated job).
2. Fall back to the bare ``briefing.md`` that ``speculative.storage`` writes and
   prep copies into the folder.
3. ``None`` / ``""`` when neither is present.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

from findajob.paths import resolve_prep_folder

# What a cold-outreach briefing says in the job's own copy when its research gave no
# recommendation (#1582). The wording was agreed before it was built.
NO_RECOMMENDATION = (
    "## No recommendation\n\n"
    "This briefing did not say whether to pursue this company. "
    "Read the fit analysis above and decide for yourself.\n"
)

# The heading that the role prompts ask for. Prep needs it in a briefing written in the same run.
RECOMMENDATION_HEADING_RE = re.compile(r"^##[^\n]*Overall Recommendation\s*:", re.MULTILINE)

# The start of a line that gives the recommendation in other words, after any marks and emoji.
# "Recommendations" and "Recommendation for the first call" are about something else.
_OTHER_WORDS_RE = re.compile(
    r"(?:\d+[.)]\W*)?(?:(?:the|my)\s+)?(?P<whole>(?:overall|final)\s+)?(?:recommendation|verdict)\b"
    r"(?P<rest>\s*(?:$|[^\w\s].*|(?:pursue|apply|pass)\b.*))",
    re.IGNORECASE,
)
_REFERENCES_RE = re.compile(r"\W*(?:references|sources|citations)\W*", re.IGNORECASE)
_LINK_RE = re.compile(r"\[\d+\]|<?https?://\S+")
_SAYS_NOTHING = {"", "n a", "na", "none", "tbd", "unknown", "not available", "not given", "not provided"}


def _says_something(text: str) -> bool:
    return " ".join(re.findall(r"\w+", _LINK_RE.sub(" ", text))).lower() not in _SAYS_NOTHING


def _heading_level(line: str) -> int:
    """1 to 6 for a Markdown heading, 7 for any other line."""
    marks = len(line) - len(line.lstrip("#"))
    return marks if 1 <= marks <= 6 else 7


def _given_below(lines: list[str], level: int) -> bool:
    """Whether a text follows, before the next heading of the same level or a list of references."""
    for line in lines:
        if _heading_level(line) <= min(level, 6) or _REFERENCES_RE.fullmatch(line):
            return False
        if _says_something(line):
            return True
    return False


def split_recommendation(briefing: str) -> tuple[str, str]:
    """``(everything before the recommendation, the recommendation)`` of a briefing.

    The heading that the role prompt asks for wins. Without it, a recommendation in slightly
    different words is accepted: first a heading, then a line of its own. A verdict or a text must
    really follow. With none, the second part is :data:`NO_RECOMMENDATION`, and the empty headings
    are left out of the first.
    """
    lines = briefing.split("\n")
    asked_for: list[tuple[int, str]] = []
    headings: list[tuple[int, str]] = []
    plain: list[tuple[int, str]] = []
    for i, line in enumerate(lines):
        if match := RECOMMENDATION_HEADING_RE.match(line):
            asked_for.append((i, line[match.end() :]))
            continue
        marks = re.match(r"[\W_]*", line)
        other = _OTHER_WORDS_RE.fullmatch(line, marks.end() if marks else 0)
        if other and _heading_level(line) <= 6:
            headings.append((i, other["rest"]))
        elif other and other["whole"]:
            plain.append((i, other["rest"]))
    for i, rest in asked_for + headings + plain:
        if _says_something(rest) or _given_below(lines[i + 1 :], _heading_level(lines[i])):
            return "\n".join(lines[:i]).rstrip(), "\n".join(lines[i:])
    empty = {i for i, _ in asked_for + headings + plain}
    return "\n".join(line for i, line in enumerate(lines) if i not in empty).rstrip(), NO_RECOMMENDATION


def find_briefing(prep_folder: str | os.PathLike[str]) -> Path | None:
    """Return the path of the briefing markdown in ``prep_folder``, or None.

    Prefers the newest Title-Cased ``*Briefing*.md``; falls back to the bare
    ``briefing.md``.
    """
    folder = Path(resolve_prep_folder(os.fspath(prep_folder)) or prep_folder)
    if not folder.is_dir():
        return None
    title_cased = sorted(
        (p for p in folder.glob("*Briefing*.md") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if title_cased:
        return title_cased[0]
    bare = folder / "briefing.md"
    if bare.is_file():
        return bare
    return None


def has_kept_briefing(prep_folder_path: str | None) -> bool:
    """True when a job's own prep folder holds a briefing the drafts can be written from.

    ``prep_folder_path`` is ``jobs.prep_folder_path``. ``actions.resurface_briefing`` and the job
    page's buttons both ask this, so the page offers no drafts button the action refuses (#1548).
    A speculative briefing outside that folder, or a briefing with no markdown file, does not count.
    """
    if not prep_folder_path:
        return False
    return find_briefing(prep_folder_path) is not None


def briefing_age_days(prep_folder: str | os.PathLike[str] | None) -> int | None:
    """Whole days since the folder's briefing was last written, or None when
    there is no briefing.

    The dashboard's "Briefing ready (N days)" label (#1222). The age comes
    from the briefing file, not ``jobs.stage_updated``: the decision-window
    reset rewrites ``stage_updated``, so it would show the reset's age.
    """
    if not prep_folder:
        return None
    path = find_briefing(prep_folder)
    if path is None:
        return None
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    return max(0, int((time.time() - mtime) // 86400))


def read_briefing(prep_folder: str | os.PathLike[str]) -> str:
    """Return the text of the resolved briefing, or ``""`` when none is found.

    The empty-string sentinel matches the ``if not briefing`` checks every reader
    already guards with.
    """
    path = find_briefing(prep_folder)
    if path is None:
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""
