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

import fnmatch
import os
import re
import stat
import time
from pathlib import Path
from typing import Literal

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


ResearchState = Literal["ready", "missing", "unknown"]

# Where a job's folder is put away, below ``companies/``. "Pass" makes its ``_rejected`` beside the
# folder, so there is one below ``_applied`` and ``_waitlisted`` too.
HOLDING_FOLDERS = ("_applied", "_rejected", "_waitlisted", ".stale", "_applied/_rejected", "_waitlisted/_rejected")


def research_state(stored: str | None, companies_root: str | os.PathLike[str]) -> ResearchState:
    """Whether a job's research is there, is not there, or cannot be told (#1585).

    ``stored`` is ``jobs.prep_folder_path``. ``"missing"`` lets the user pay for the research, so
    it is the answer only when everything that had to be read was read. The folder is listed here
    and not through :func:`find_briefing`, because ``is_dir`` and ``glob`` make a folder that
    cannot be read look empty or absent. Never raises.
    """
    if not stored:
        return "missing"
    try:
        folder = resolve_prep_folder(stored, companies_root) or stored
        try:
            with os.scandir(folder) as listing:
                entries = list(listing)
        except FileNotFoundError:
            return _state_of_a_gone_folder(folder, os.fspath(companies_root))
        return _state_of_a_listing(entries)
    except (OSError, ValueError):  # ValueError: not UTF-8 text, or a NUL byte in the path
        return "unknown"


def _state_of_a_listing(entries: list[os.DirEntry[str]]) -> ResearchState:
    """:func:`research_state` for a folder that could be listed. The pick is :func:`find_briefing`'s."""
    title_cased: list[tuple[os.stat_result, str]] = []
    bare: list[tuple[os.stat_result, str]] = []
    for entry in entries:
        if fnmatch.fnmatchcase(entry.name, "*Briefing*.md"):
            found = title_cased
        elif entry.name == "briefing.md":
            found = bare
        else:
            continue
        try:
            info = entry.stat()
        except FileNotFoundError:  # a link to nothing
            continue
        if stat.S_ISREG(info.st_mode):
            found.append((info, entry.path))
    title_cased.sort(key=lambda candidate: candidate[0].st_mtime, reverse=True)
    candidates = title_cased + bare
    if not candidates:
        return "missing"
    with open(candidates[0][1], encoding="utf-8") as f:
        if f.read().strip():
            return "ready"
    # The readers would get the empty one, but research that another file holds is not bought again.
    return "unknown" if any(info.st_size for info, _ in candidates[1:]) else "missing"


def _state_of_a_gone_folder(folder: str, companies_root: str) -> ResearchState:
    """:func:`research_state` for a folder that is not where the job says.

    ``"missing"`` only when ``companies/`` can be listed and nothing in it or in a holding folder
    has the folder's name. A move that stopped half-way leaves it under one of them.
    """
    name = os.path.basename(folder.rstrip("/"))
    if name in ("", ".", "..") or name in os.listdir(companies_root):
        return "unknown"
    for holding in HOLDING_FOLDERS:
        try:
            names = os.listdir(os.path.join(companies_root, holding))
        except FileNotFoundError:
            continue
        if name in names:
            return "unknown"
    # Once more: a move back to the top level can pass between the listings above.
    return "unknown" if name in os.listdir(companies_root) else "missing"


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
