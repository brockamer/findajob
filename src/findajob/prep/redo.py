"""What a job's prep folder holds, for the choice between redoing the research and redoing the drafts (#1584).

A Redo on a job without drafts researches again and deletes nothing. A Redo on a job with drafts deletes
the folder first. So a folder that cannot be read must never look like one without drafts.
``findajob.actions`` imports this module, so it must not import ``actions``.
"""

from __future__ import annotations

import os
import re
from typing import Literal

from findajob.paths import resolve_prep_folder
from findajob.prep.briefing import _state_of_a_gone_folder

_APPLIED_SNAPSHOT_RE = re.compile(r"\.applied-\d{4}-\d{2}-\d{2}\.md$")

# Parts of file names. The first two lists follow ``materials._GROUP_RULES``, and the podcast its own hiding
# rule; tests/test_redo_research.py compares them.
DRAFT_MARKERS = (
    " Resume - ",
    " Resume Changes - ",
    " Cover - ",
    " Critique - ",
    " Outreach to ",
    "Review Checklist - ",
)
INTERVIEW_MARKERS = (" Interview Prep - ", " Study Guide - ", " Flashcards - ", "interview_prep_podcast_")

FolderContents = Literal["sent", "drafts", "interview", "none", "gone", "unknown"]


def folder_contents(stored: str | None, companies_root: str | os.PathLike[str]) -> FolderContents:
    """What the folder of ``jobs.prep_folder_path`` holds. The first match wins. Never raises.

    ``sent``: drafts that were sent (an ``.applied-DATE.md`` snapshot). ``drafts``: a drafts file, a backup
    or one left by a run that stopped included. ``interview``: interview notes, a study guide, flashcards
    or a podcast. The briefing and the saved posting are neither, whatever their names hold. ``none``: the
    folder was listed and has none of these. ``gone``: no path, or the folder
    is provably not there. ``unknown``: anything else.

    The folder is listed with ``os.scandir``, because ``isdir`` and ``glob`` hide a permission error.
    """
    if not stored:
        return "gone"
    try:
        folder = resolve_prep_folder(stored, companies_root) or stored
        try:
            with os.scandir(folder) as listing:
                names = [entry.name for entry in listing]
        except FileNotFoundError:
            state = _state_of_a_gone_folder(folder, os.fspath(companies_root))
            return "gone" if state == "missing" else "unknown"
    except (OSError, ValueError):  # ValueError: not UTF-8 text, or a NUL byte in the path
        return "unknown"
    if any(_APPLIED_SNAPSHOT_RE.search(name) for name in names):
        return "sent"
    kinds = {_kind(name) for name in names}
    if "drafts" in kinds:
        return "drafts"
    return "interview" if "interview" in kinds else "none"


def _kind(name: str) -> Literal["drafts", "interview", "none"]:
    """What one file is, from the first marker in its name (``prep_naming.build_prep_filenames``).

    The company and the title stand in every name and can hold a marker, as in "Outreach to Veterans
    Coordinator". The kind stands before them, so the first marker is the file's own. The briefing and the
    saved posting are ``none``.
    """
    if name.startswith("JD - ") and name.endswith(".txt"):
        return "none"
    kinds: dict[str, Literal["drafts", "interview", "none"]] = {
        " Briefing - ": "none",
        **dict.fromkeys(DRAFT_MARKERS, "drafts"),
        **dict.fromkeys(INTERVIEW_MARKERS, "interview"),
    }
    found = [(name.find(marker), kind) for marker, kind in kinds.items() if marker in name]
    return min(found)[1] if found else "none"
