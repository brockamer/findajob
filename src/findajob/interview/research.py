"""Company research for an interview on a job that was applied to without it (#1585).

:func:`interview_research` says whether a job has its research. This module does not import
``findajob.actions``, which calls that function.

:func:`save_briefing` puts a finished briefing into the job's folder. That folder can hold the
documents that were sent, so no file that is already there is replaced, changed or removed.

The folder can move at any moment. Most movers in ``findajob.actions`` commit the new path and move
the folder after that; ``_move_folder_to_applied`` moves it first. SQLite's write lock alone is
therefore not enough. The folder is opened once and every file operation goes through that handle,
which stays on the folder when it is renamed: a late step never makes the old folder again, and the
clean-up finds this run's files wherever they are.
"""

from __future__ import annotations

import fnmatch
import os
import sqlite3
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from time import sleep
from typing import Literal

from findajob.audit import log_event, write_audit
from findajob.paths import resolve_prep_folder
from findajob.prep.briefing import HOLDING_FOLDERS, research_state
from findajob.prep.docx_postprocess import _add_briefing_spacing
from findajob.prep.docx_render import render_md_to_docx
from findajob.prep.quarantine import _is_safe_bare_name, create_prep_folder
from findajob.prep_naming import build_prep_filenames, prep_folder_prefix
from findajob.profile import read_file_prefix

_TRIES = 5
_WAIT_SECONDS = 1.0
_NAME_MAX = 255  # bytes in one file name

_FileId = tuple[int, int]

InterviewResearch = Literal["ready", "missing", "unknown", "speculative"]


def interview_research(
    conn: sqlite3.Connection, job_id: str, *, companies_root: str | os.PathLike[str]
) -> tuple[InterviewResearch, str]:
    """Whether the job's research is there, is not there, or cannot be told, and the text to copy.

    The first three answers are :func:`findajob.prep.briefing.research_state`'s. ``"speculative"``
    is for an outreach job with no research of its own whose approved research is kept: that is paid
    for, and the second value is its text. The second value is ``""`` for every other answer.

    Reads only, and never raises for a file or a path. An unknown job is ``"unknown"``.
    """
    row = conn.execute(
        "SELECT prep_folder_path, synthetic, speculative_briefing_folder FROM jobs WHERE id=?", (job_id,)
    ).fetchone()
    if row is None:
        return "unknown", ""
    stored, synthetic, approved_folder = row
    state = research_state(stored, companies_root)
    if state != "missing" or not synthetic or not approved_folder:
        return state, ""
    try:
        text = _approved_research(conn, approved_folder, os.fspath(companies_root))
    except (OSError, ValueError):  # ValueError: not UTF-8 text
        return "unknown", ""
    return ("speculative", text) if text else ("missing", "")


def _approved_research(conn: sqlite3.Connection, folder_name: str, root: str) -> str:
    """The approved outreach research, or ``""`` when there is none. Raises when that cannot be told.

    Looks where :func:`findajob.prep.quarantine.restore_speculative_folder` does, but moves nothing.
    """
    if _is_safe_bare_name(folder_name):
        for parent in (root, os.path.join(root, ".stale")):
            try:
                with open(os.path.join(parent, folder_name, "briefing.md"), encoding="utf-8") as f:
                    text = f.read().strip()
            except FileNotFoundError:
                continue
            if text:
                return text
    row = conn.execute(
        "SELECT briefing_md FROM speculative_requests "
        "WHERE briefing_folder=? AND briefing_md IS NOT NULL AND briefing_md != '' LIMIT 1",
        (folder_name,),
    ).fetchone()
    if row is not None and row[0].strip():
        return row[0].strip()
    os.listdir(root)  # with ``companies/`` gone, the research may be in it
    return ""


def can_save(stored: str | None, companies_root: str | os.PathLike[str], *, company: str = "", title: str = "") -> bool:
    """Whether :func:`save_briefing` could write for this job now, asked before the research is paid for.

    ``stored`` is ``jobs.prep_folder_path`` of a job whose research is ``"missing"``. A file without a
    name is written, so nothing is left behind, and the names the save would use must not be too long:
    letters outside the Latin alphabet take several bytes each. Nor may they hold a slash. None should:
    ``prep_naming`` takes it out of the job's names and ``findajob.profile`` out of the user's. It is checked
    all the same, because the save comes after the research is paid for. Never raises for a file or a path.
    """
    root = os.fspath(companies_root)
    try:
        briefing = build_prep_filenames(company, title, "00000000-000000", read_file_prefix())["briefing_docx"]
        # The notes come next, are paid for too, and have the longer name.
        names = [briefing, briefing.replace(" Briefing - ", " Interview Prep - ", 1)]
        folder = resolve_prep_folder(stored, root)
        if not folder or not os.path.isdir(folder):
            names.append(f"{prep_folder_prefix(company, title)}0000-00-00_000000")
            _names_in_use(root)  # a new folder needs a name that is free in all of them
            folder = os.path.join(root, "_applied")
            if not os.path.isdir(folder):
                folder = root
        if any("/" in name or len(os.fsencode(name)) > _NAME_MAX for name in names):
            return False
        with tempfile.TemporaryFile(dir=folder, buffering=0) as f:
            f.write(b"x")
    except (OSError, ValueError):
        return False
    return True


@dataclass(frozen=True)
class SavedBriefing:
    """What :func:`save_briefing` did.

    ``outcome``:

    * ``"saved"``: the text is in ``folder`` and the job points at it.
    * ``"already"``: the job had a briefing with text. Nothing was written; use the one in ``folder``.
    * ``"new_prep"``: a prep has the job now. Nothing was written.
    * ``"failed"``: nothing was saved, and what this run made is removed.

    ``folder`` is set for the first two. It is where the folder was at the commit; a mover can take
    it away right after, so read the job's path again before a later step. ``briefing_name`` and
    ``docx_name`` are set for ``"saved"`` only. No file had the Word name when the text was saved.
    """

    outcome: Literal["saved", "already", "new_prep", "failed"]
    folder: str | None = None
    briefing_name: str | None = None
    docx_name: str | None = None


class _TryAgainError(OSError):
    """The folder is on the move or cannot be read now, so nothing can be decided."""


def save_briefing(
    conn: sqlite3.Connection,
    job_id: str,
    text: str,
    *,
    companies_root: str | os.PathLike[str],
    fit_score: float | None = None,
    probability_score: float | None = None,
    now: datetime | None = None,
) -> SavedBriefing:
    """Save ``text`` as the job's briefing without touching a file that is already there.

    Each try holds SQLite's write lock from the read of the job's path to the commit, and lets it go
    before a wait. A folder that is moving, a locked database and a disk error are tried again, up to
    ``_TRIES`` times, then the answer is ``"failed"``. Stage, dates and feedback are not written.
    ``now`` is the time for the names, local as in prep.
    """
    if conn.in_transaction:
        raise RuntimeError("save_briefing needs a connection with no open transaction")
    if not text.strip():
        raise ValueError("save_briefing needs a text")
    data = text.encode("utf-8", "replace")
    root = os.fspath(companies_root)
    prefix = read_file_prefix()
    error: Exception | None = None
    for attempt in range(_TRIES):
        if attempt:
            sleep(_WAIT_SECONDS)
        try:
            conn.execute("BEGIN IMMEDIATE")
            return _save_once(conn, job_id, data, root, prefix, (fit_score, probability_score), now or datetime.now())
        except (OSError, ValueError, sqlite3.Error) as exc:
            error = exc
        finally:
            if conn.in_transaction:
                conn.rollback()
    try:
        log_event("interview_research_save_failed", job_id=job_id, error=f"{type(error).__name__}: {error}")
    except OSError:
        pass  # the caller must still learn that nothing was saved
    return SavedBriefing("failed")


def _save_once(
    conn: sqlite3.Connection,
    job_id: str,
    data: bytes,
    root: str,
    prefix: str,
    scores: tuple[float | None, float | None],
    now: datetime,
) -> SavedBriefing:
    """One try, inside the caller's transaction. Commits on success; raises to be tried again."""
    row = conn.execute("SELECT stage, prep_folder_path, company, title FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        raise ValueError("the job is gone")
    stage, stored, company, title = row
    if stage == "prep_in_progress":
        return SavedBriefing("new_prep")

    # Opened before the state is read: a folder that leaves in between then reads as "unknown".
    folder = resolve_prep_folder(stored, root) if stored else None
    handle = _open_folder(folder) if folder else None
    made = False
    mine: dict[str, _FileId] = {}
    saved = False
    try:
        state = research_state(stored, root)
        if state == "ready" and handle is not None:
            return SavedBriefing("already", folder)
        if state != "missing":
            raise _TryAgainError("the job's folder is moving or cannot be read")
        if handle is None:
            names = _names_in_use(root)
            if stored and (
                os.path.basename(stored.rstrip("/")) in names or os.path.isdir(resolve_prep_folder(stored, root) or "")
            ):
                raise _TryAgainError("the job's folder is moving")
            folder, now = _make_folder(root, prep_folder_prefix(company or "", title or ""), names, now)
            made = True
            handle = _open_folder(folder)
        if folder is None or handle is None:
            raise _TryAgainError("the job's folder is gone")

        briefing_name, docx_name = _write_briefing(handle, data, mine, company or "", title or "", prefix, now)

        # The text must be where the job points and must be what the readers pick.
        path = folder if made else stored
        if research_state(path, root) != "ready" or not os.path.samestat(os.stat(folder), os.fstat(handle)):
            raise _TryAgainError("the job's folder moved during the save")
        cur = conn.execute(
            "UPDATE jobs SET prep_folder_path=?, fit_score=COALESCE(?, fit_score), "
            "probability_score=COALESCE(?, probability_score) "
            "WHERE id=? AND prep_folder_path IS ? AND stage != 'prep_in_progress'",
            (path, *scores, job_id, stored),
        )
        if cur.rowcount != 1:
            raise _TryAgainError("the job changed during the save")
        write_audit(conn, job_id, "company_research", None, os.path.basename(folder), changed_by="user", commit=False)
        conn.commit()
        saved = True
        return SavedBriefing("saved", folder, briefing_name, docx_name)
    finally:
        if handle is not None:
            if not saved:
                _remove_own_files(handle, mine)
            os.close(handle)
        if made and folder and not saved:
            _remove_empty_folder(folder)


def _open_folder(folder: str) -> int | None:
    """A handle on ``folder``, or None when nothing is there."""
    try:
        return os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        return None


def _names_in_use(root: str) -> set[str]:
    """Every name in ``companies/`` and its holding folders. Raises when one of them cannot be listed."""
    names = set(os.listdir(root))
    for holding in HOLDING_FOLDERS:
        try:
            names.update(os.listdir(os.path.join(root, holding)))
        except FileNotFoundError:
            continue
    return names


def _make_folder(root: str, folder_prefix: str, names: set[str], now: datetime) -> tuple[str, datetime]:
    """Make the job's folder in ``_applied/``, under a name that no holding folder has.

    A later move onto an existing name would put one folder inside the other.
    """
    while True:
        folder, now = create_prep_folder(os.path.join(root, "_applied"), folder_prefix, now)
        if os.path.basename(folder) not in names:
            return folder, now
        _remove_empty_folder(folder)
        now += timedelta(seconds=1)


def _write_briefing(
    handle: int, data: bytes, mine: dict[str, _FileId], company: str, title: str, prefix: str, now: datetime
) -> tuple[str, str]:
    """Put ``data`` into the open folder under a free name. Returns the briefing's and the Word file's name.

    ``mine`` collects what this run made, also when a step raises. The final name is reserved with an
    exclusive create, and the finished text then replaces only that empty file, so a reader never sees
    half a briefing.
    """
    opener = _opener(handle)
    while True:
        names = build_prep_filenames(company, title, f"{now:%Y%m%d-%H%M%S}", prefix)
        final, docx = names["briefing_md"], names["briefing_docx"]
        if docx not in os.listdir(handle):
            try:
                with open(final, "x", opener=opener) as f:
                    mine[final] = _file_id(os.fstat(f.fileno()))
                break
            except FileExistsError:
                pass
        now += timedelta(seconds=1)

    # Not "*.md": no reader may take the unfinished file for a briefing.
    temp = f".research-{os.urandom(8).hex()}.tmp"
    with open(temp, "xb", opener=opener) as f:
        mine[temp] = _file_id(os.fstat(f.fileno()))
        f.write(data)
        f.flush()
        # Readers take the newest briefing, and an empty one can carry a later time than now.
        newest = _newest_other_briefing(handle, final)
        if newest is not None and newest >= os.fstat(f.fileno()).st_mtime:
            os.utime(f.fileno(), (newest + 1, newest + 1))
        os.fsync(f.fileno())
    if _file_id(os.stat(final, dir_fd=handle, follow_symlinks=False)) != mine[final]:
        raise _TryAgainError("another file took the briefing's name")
    os.replace(temp, final, src_dir_fd=handle, dst_dir_fd=handle)
    mine[final] = mine.pop(temp)
    return final, docx


def _opener(handle: int) -> Callable[[str, int], int]:
    """For :func:`open`: names are looked up in the open folder. 0o666 is what a plain ``open`` asks for."""
    return lambda name, flags: os.open(name, flags, 0o666, dir_fd=handle)


def _file_id(info: os.stat_result) -> _FileId:
    return info.st_dev, info.st_ino


def _newest_other_briefing(handle: int, own: str) -> float | None:
    """The latest time of the briefings in the folder that this run did not write."""
    times = []
    for name in os.listdir(handle):
        if name != own and fnmatch.fnmatchcase(name, "*Briefing*.md"):
            try:
                times.append(os.stat(name, dir_fd=handle).st_mtime)
            except FileNotFoundError:  # a link to nothing
                continue
    return max(times, default=None)


def _remove_own_files(handle: int, mine: dict[str, _FileId]) -> None:
    """Remove the files this run made, and only while the name still means the same file."""
    for name, file_id in mine.items():
        try:
            if _file_id(os.stat(name, dir_fd=handle, follow_symlinks=False)) == file_id:
                os.unlink(name, dir_fd=handle)
        except OSError:
            continue


def _remove_empty_folder(folder: str) -> None:
    """``rmdir`` a folder this run made. It fails, as it must, when anything is in it."""
    try:
        os.rmdir(folder)
    except OSError:
        pass


def save_word_copy(folder: str, briefing_name: str, docx_name: str) -> None:
    """Make the Word file of a saved briefing. Raises when it cannot, also when the name is taken.

    It is made outside the job's folder, because the Word step writes over a file with its name.
    """
    with tempfile.TemporaryDirectory() as workdir:
        made = os.path.join(workdir, "briefing.docx")
        render_md_to_docx(os.path.join(folder, briefing_name), made, has_yaml_frontmatter=True)
        _add_briefing_spacing(made)
        data = Path(made).read_bytes()
    target = os.path.join(folder, docx_name)
    with open(target, "xb") as f:
        try:
            f.write(data)
            f.flush()
        except OSError:
            os.unlink(target)
            raise
