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
import time
from pathlib import Path

from findajob.paths import resolve_prep_folder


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
