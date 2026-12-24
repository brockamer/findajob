"""Quarantine stale prep folders before a new prep run.

Each prep run mints a fresh ``{company}_{title}_{date}_{HHMMSS}`` folder
but only the latest is written to ``jobs.prep_folder_path``. Regenerate
clicks, concurrent prep races, or failed runs that never promoted to
``materials_drafted`` leave older folders orphaned on disk (#174).

This module is called at prep start, before the new folder is created.
Quarantined folders move to ``companies/.stale/`` rather than being
``rmtree``-d, so a concurrent prep that's still writing won't lose data.

Extracted from ``utils.py`` in M4.E2.I2 (#550). No logic changes.
Lives in ``findajob.prep`` (the package M3 created for prep
orchestration) rather than at the top level — folder maintenance is
prep-domain, not a cross-cutting utility.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from datetime import datetime, timedelta

from findajob.audit import log_event
from findajob.background_tasks import running_prep_sql
from findajob.prep_naming import prep_folder_prefix


def _is_safe_bare_name(value: object) -> bool:
    """True when ``value`` is a plain folder name that may sit at the top of companies/.

    Non-empty, no path separator, not ``.`` or ``..``, and not starting with
    ``.`` or ``_`` (the ``.stale`` directory and the ``_applied``-style stage
    holding directories). Guards values read from the database before they
    are used as a protected name or joined onto a path.
    """
    if not isinstance(value, str) or not value or value in (".", ".."):
        return False
    if value.startswith((".", "_")):
        return False
    return not any(sep in value for sep in ("/", "\\", os.sep, "\0"))


def tracked_top_level_folder_names(conn: sqlite3.Connection) -> set[str]:
    """Return the basenames of folders tracked at the top level of companies/.

    A ``jobs.prep_folder_path`` value counts only when its parent directory
    is literally named ``companies`` — this makes the match survive a stale
    base prefix (e.g. an install-directory move changed everything before
    ``companies/`` but the folder itself didn't move), while a row tracking
    a stage subfolder (``.../companies/_applied/<name>``) does not protect a
    top-level folder of the same name, since its parent is ``_applied``, not
    ``companies``.

    Speculative research folders are tracked too (#1483). They hold only
    ``briefing.md`` and are named by bare folder name, never by a path: every
    non-empty ``jobs.speculative_briefing_folder`` (any stage) and every
    ``speculative_requests.briefing_folder`` whose request is not trashed. The
    parent-directory rule above does not apply to these bare names; a value is
    kept only when :func:`_is_safe_bare_name` accepts it.
    """
    names: set[str] = set()
    for row in conn.execute(
        "SELECT prep_folder_path FROM jobs WHERE prep_folder_path IS NOT NULL AND prep_folder_path != ''"
    ).fetchall():
        path = row[0]
        if os.path.basename(os.path.dirname(path)) == "companies":
            names.add(os.path.basename(path))
    names |= referenced_speculative_folder_names(conn)
    return names


def referenced_speculative_folder_names(conn: sqlite3.Connection) -> set[str]:
    """Bare folder names the database names as speculative research folders (#1483).

    ``jobs.speculative_briefing_folder`` (any stage or status) plus
    ``speculative_requests.briefing_folder`` where the request is not trashed.
    Unsafe values are dropped (see :func:`_is_safe_bare_name`).
    """
    names: set[str] = set()
    for (value,) in conn.execute(
        "SELECT speculative_briefing_folder FROM jobs "
        "WHERE speculative_briefing_folder IS NOT NULL AND speculative_briefing_folder != ''"
    ).fetchall():
        if _is_safe_bare_name(value):
            names.add(value)
    for (value,) in conn.execute(
        "SELECT briefing_folder FROM speculative_requests "
        "WHERE briefing_folder IS NOT NULL AND briefing_folder != '' AND status != 'trashed'"
    ).fetchall():
        if _is_safe_bare_name(value):
            names.add(value)
    return names


def restore_speculative_folder(conn: sqlite3.Connection, companies_dir: str, folder_name: str) -> str:
    """Bring a speculative research folder back when it is missing (#1483).

    Returns one of:

    * ``"invalid_name"`` — not a safe bare folder name; nothing is touched.
    * ``"present"`` — ``companies_dir/<name>`` exists in any form (folder,
      file, symlink, even an empty or briefing-less folder); nothing is touched.
    * ``"restored_from_stale"`` — ``companies_dir/.stale/<name>`` was moved back
      with ``os.rename``. Only the exact name is restored, never a suffixed
      ``.stale/<name>_xxxx`` variant, and only when its ``briefing.md`` is a
      non-empty regular file (otherwise it stays in ``.stale/``).
    * ``"rebuilt_from_db"`` — ``briefing.md`` was written, byte for byte, from
      ``speculative_requests.briefing_md`` into a ``.restore-*`` temp folder that
      was then renamed into place.
    * ``"unavailable"`` — neither source has the research, ``companies_dir`` is
      not an existing directory (it is never created), or the write failed.

    A live path is never overwritten, merged into or replaced. ``os.rename``
    onto an existing empty directory silently replaces it on Linux, so the
    destination is checked with ``lexists`` (which also sees a dangling
    symlink) immediately before each move.

    A failed restore logs ``speculative_folder_restore_failed``. The watchdog
    calls this every run, so the event repeats on each run while the cause
    persists, and the health check counts it. No log-once state is kept.
    """
    if not _is_safe_bare_name(folder_name):
        return "invalid_name"

    if not os.path.isdir(companies_dir):
        return "unavailable"

    live = os.path.join(companies_dir, folder_name)
    if os.path.lexists(live):
        return "present"

    # A stale copy is restored only when it holds a usable briefing: a regular
    # file (not a symlink) that is not empty. Otherwise it stays where it is.
    stale = os.path.join(companies_dir, ".stale", folder_name)
    stale_briefing = os.path.join(stale, "briefing.md")
    if (
        os.path.isdir(stale)
        and not os.path.islink(stale)
        and os.path.isfile(stale_briefing)
        and not os.path.islink(stale_briefing)
        and os.path.getsize(stale_briefing) > 0
    ):
        try:
            if os.path.lexists(live):
                return "present"
            os.rename(stale, live)
        except OSError as e:
            log_event("speculative_folder_restore_failed", folder=folder_name, source="stale", error=str(e))
            if os.path.lexists(live):
                return "present"
        else:
            log_event("speculative_folder_restored", folder=folder_name, source="stale")
            return "restored_from_stale"

    row = conn.execute(
        "SELECT briefing_md FROM speculative_requests "
        "WHERE briefing_folder = ? AND briefing_md IS NOT NULL AND briefing_md != '' LIMIT 1",
        (folder_name,),
    ).fetchone()
    if row is None:
        return "unavailable"

    # Build in a dot-named temp folder (the sweep and the quarantine skip dot
    # names), then rename it into place, so a half-written folder never sits at
    # the live name.
    tmp = os.path.join(companies_dir, f".restore-{folder_name}-{os.urandom(4).hex()}")
    try:
        data = row[0].encode("utf-8")
        os.mkdir(tmp)
    except (OSError, UnicodeError) as e:
        log_event("speculative_folder_restore_failed", folder=folder_name, source="db", error=str(e))
        return "unavailable"
    try:
        with open(os.path.join(tmp, "briefing.md"), "xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except OSError as e:
        log_event("speculative_folder_restore_failed", folder=folder_name, source="db", error=str(e))
        _remove_own_temp_dir(tmp)
        return "unavailable"
    try:
        if os.path.lexists(live):
            _remove_own_temp_dir(tmp)
            return "present"
        os.rename(tmp, live)
    except OSError as e:
        log_event("speculative_folder_restore_failed", folder=folder_name, source="db", error=str(e))
        _remove_own_temp_dir(tmp)
        return "present" if os.path.lexists(live) else "unavailable"
    log_event("speculative_folder_restored", folder=folder_name, source="db")
    return "rebuilt_from_db"


def _remove_own_temp_dir(tmp: str) -> None:
    """Remove the ``.restore-*`` folder this module created: its ``briefing.md``, then the folder."""
    for undo in (lambda: os.remove(os.path.join(tmp, "briefing.md")), lambda: os.rmdir(tmp)):
        try:
            undo()
        except OSError:
            pass


def another_prep_shares_prefix(conn: sqlite3.Connection, job_id: str, folder_prefix: str) -> bool:
    """True when a prep of another job may be writing to a folder that starts with ``folder_prefix``.

    Two jobs can share a company and a short title, for example the same post in two cities, and
    the prefix of "Program Manager" is also the start of the folder of "Program Manager II". A
    run's folder is recorded on its job only when the research ends, so until then it looks
    abandoned to :func:`quarantine_stale_prep_folders`.
    """
    busy = conn.execute(
        "SELECT company, title FROM jobs "
        f"WHERE id != ? AND (stage = 'prep_in_progress' OR {running_prep_sql('jobs.id')})",
        (job_id,),
    )
    return any(prep_folder_prefix(company or "", title or "").startswith(folder_prefix) for company, title in busy)


def create_prep_folder(companies_dir: str, folder_prefix: str, now: datetime) -> tuple[str, datetime]:
    """Make a folder that no other run has, and return its path and the time in its name.

    The name holds whole seconds. When another run has already made that folder, take the next second.
    """
    while True:
        outdir = os.path.join(companies_dir, f"{folder_prefix}{now:%Y-%m-%d_%H%M%S}")
        try:
            os.makedirs(outdir)
        except FileExistsError:
            now += timedelta(seconds=1)
        else:
            return outdir, now


def quarantine_stale_prep_folders(
    conn: sqlite3.Connection,
    companies_dir: str,
    folder_prefix: str,
    current_folder_name: str,
) -> list[str]:
    """Move abandoned prep folders matching ``folder_prefix`` into ``companies_dir/.stale/``.

    Called at prep start, before the new folder is created. Only folders whose
    name starts with ``folder_prefix`` are considered. A folder is **kept** if:
      * its basename equals ``current_folder_name`` (this run's folder), or
      * its name is tracked at the top level of ``companies_dir`` per
        :func:`tracked_top_level_folder_names` (matched by folder name, not
        exact path — survives a stale base prefix on the stored path), or
      * its name starts with ``_`` (stage holding directories:
        ``_applied``, ``_rejected``, ``_waitlisted``), or
      * its name equals ``.stale``, or
      * it is a regular file, not a directory.

    Everything else is moved into ``companies_dir/.stale/``. Rather than
    ``rmtree`` — which would destroy data if a concurrent prep is still writing
    — quarantining is reversible. Name collisions inside ``.stale/`` are
    disambiguated with a short random suffix. Returns the list of moved
    basenames (empty if nothing matched).
    """
    try:
        entries = os.listdir(companies_dir)
    except FileNotFoundError:
        return []

    tracked = tracked_top_level_folder_names(conn)

    stale_dir = os.path.join(companies_dir, ".stale")
    moved: list[str] = []
    for entry in entries:
        if entry == current_folder_name or entry == ".stale" or entry.startswith("_"):
            continue
        if not entry.startswith(folder_prefix):
            continue
        src = os.path.join(companies_dir, entry)
        if not os.path.isdir(src):
            continue
        if entry in tracked:
            continue
        os.makedirs(stale_dir, exist_ok=True)
        dest = os.path.join(stale_dir, entry)
        if os.path.exists(dest):
            dest = os.path.join(stale_dir, f"{entry}_{os.urandom(2).hex()}")
        shutil.move(src, dest)
        moved.append(entry)

    if moved:
        log_event("stale_prep_folders_quarantined", folders=moved, kept=current_folder_name)
    return moved
