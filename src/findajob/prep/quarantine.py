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

from findajob.audit import log_event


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
      ``.stale/<name>_xxxx`` variant.
    * ``"rebuilt_from_db"`` — a new folder was created and ``briefing.md``
      written, byte for byte, from ``speculative_requests.briefing_md``.
    * ``"unavailable"`` — neither source has the research.

    A live path is never overwritten, merged into or replaced. ``os.rename``
    onto an existing empty directory silently replaces it on Linux, so the
    destination is checked with ``lexists`` (which also sees a dangling
    symlink) immediately before the move, and the rebuild uses ``os.mkdir``
    rather than ``makedirs(exist_ok=True)``.
    """
    if not _is_safe_bare_name(folder_name):
        return "invalid_name"

    live = os.path.join(companies_dir, folder_name)
    if os.path.lexists(live):
        return "present"

    stale = os.path.join(companies_dir, ".stale", folder_name)
    if os.path.isdir(stale) and not os.path.islink(stale):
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

    try:
        data = row[0].encode("utf-8")
        os.makedirs(companies_dir, exist_ok=True)
        os.mkdir(live)
    except FileExistsError:
        return "present"
    except (OSError, UnicodeError) as e:
        log_event("speculative_folder_restore_failed", folder=folder_name, source="db", error=str(e))
        return "unavailable"
    briefing_path = os.path.join(live, "briefing.md")
    try:
        with open(briefing_path, "wb") as f:
            f.write(data)
    except OSError as e:
        log_event("speculative_folder_restore_failed", folder=folder_name, source="db", error=str(e))
        # Remove only what this call created, so a half-built folder is not left behind.
        for undo in (lambda: os.remove(briefing_path), lambda: os.rmdir(live)):
            try:
                undo()
            except OSError:
                pass
        return "unavailable"
    log_event("speculative_folder_restored", folder=folder_name, source="db")
    return "rebuilt_from_db"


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
