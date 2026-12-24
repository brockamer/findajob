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

# A heading, or a line of its own that starts with "Overall/Final Recommendation". ``rest`` is what
# follows on the same line. "Recommendations" and "Recommendation for the first call" are other sections.
_RECOMMENDATION_LINE_RE = re.compile(
    r"^ {0,3}(?:"
    r"(?P<hashes>#{1,6})[ \t](?:[^\n]*\boverall[ \t]+|[^\w\n]*(?:\d+[.)])?[^\w\n]*(?:(?:final|my)[ \t]+)?)"
    r"|[*_]*(?:overall|final)[ \t]+"
    r")recommendation(?P<rest>[ \t]*(?:[^\w\s][^\n]*)?)$",
    re.IGNORECASE | re.MULTILINE,
)
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]")
_SAYS_NOTHING = {"", "n/a", "na", "none", "tbd", "unknown"}


def _says_something(text: str) -> bool:
    return re.sub(r"^[^\w]+|[^\w]+$", "", text).lower() not in _SAYS_NOTHING


def split_recommendation(briefing: str) -> tuple[str, str]:
    """``(everything before the recommendation, the recommendation)`` of a briefing.

    Accepts a recommendation under a slightly different heading than the role prompt asks for,
    when a verdict or a text really follows it. With none, the second part is
    :data:`NO_RECOMMENDATION`, and an empty recommendation heading is left out of the first.
    """
    empty: list[re.Match[str]] = []
    for match in _RECOMMENDATION_LINE_RE.finditer(briefing):
        level = len(match["hashes"] or "") or 7  # any heading ends the text under a plain line
        found = _says_something(match["rest"])
        if not found:
            for line in briefing[match.end() :].splitlines():
                heading = _HEADING_RE.match(line)
                if heading and len(heading[1]) <= level:
                    break
                if _says_something(line):
                    found = True
                    break
        if found:
            return briefing[: match.start()].rstrip(), briefing[match.start() :]
        empty.append(match)
    for match in reversed(empty):
        briefing = briefing[: match.start()] + briefing[match.end() :]
    return briefing.rstrip(), NO_RECOMMENDATION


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
