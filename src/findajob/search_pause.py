"""The search pause (#1467): one small state file the scheduled search obeys.

``config/search_pause.json`` present means the search is paused. Its body is
``{"paused_since": "<ISO 8601 UTC>"}``. Resume deletes it. A missing file means
the search runs.

A file that exists but cannot be read (bad JSON, not an object, bad or future
timestamp, non-UTF-8, not a regular file) counts as **paused**, with no date.
This is the spend switch and the file only exists because someone pressed Pause,
so a damaged file fails toward no spend. ``search_pause_unreadable`` is logged
once per file version.

Scheduled jobs that search, find companies or send reminders are listed in
``PAUSED_JOBS``; each entry script calls :func:`exit_if_paused` before it opens
its ``cron_event_span``. Jobs that keep running are in ``KEEPS_RUNNING``. On-demand
work (prep, research, interview prep) never reads the pause.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from findajob import paths
from findajob.audit import log_event
from findajob.env_file import write_private

PAUSE_RELPATH = "config/search_pause.json"

PAUSED_JOBS: frozenset[str] = frozenset({"triage", "discover", "notify-apply", "notify-stats", "notify-feedback"})

KEEPS_RUNNING: dict[str, str] = {
    "watchdog": "it frees stuck on-demand work",
    "detect-rejections": "rejection-email scanning keeps running (maintainer decision)",
    "notify-health": "it costs nothing and is the only alert for the jobs that keep running",
}


@dataclass(frozen=True)
class PauseState:
    paused: bool
    since: datetime | None
    unreadable: bool = False


@dataclass(frozen=True)
class ResumeResult:
    """What :func:`resume` did. ``outcome`` is ``"resumed"``, ``"not_paused"`` or ``"failed"``.

    ``since`` is the ``paused_since`` the file held (``None`` when it had no readable date),
    set only for ``"resumed"``.
    """

    outcome: Literal["resumed", "not_paused", "failed"]
    since: datetime | None = None


def _pause_path(base: Path | str | None) -> Path:
    return Path(base if base is not None else paths.BASE) / PAUSE_RELPATH


_reported: set[tuple[str, int]] = set()
_reported_lock = threading.Lock()


def _report_unreadable_once(path: Path, mtime_ns: int, reason: str) -> None:
    """Log ``search_pause_unreadable`` once per file version. Never raises.

    The key is remembered only after the event was written, so a log that
    could not be written is retried on the next read. The event carries
    ``reason``, not ``error``: the health check counts an ``error`` key as an error.
    """
    key = (str(path), mtime_ns)
    with _reported_lock:
        if key in _reported:
            return
    try:
        log_event("search_pause_unreadable", reason=reason)
    except Exception:  # noqa: BLE001 - the pause state must be readable even when logs are not
        return
    with _reported_lock:
        _reported.add(key)


def _reset_unreadable_state() -> None:
    """For tests: forget which unreadable files this process has reported."""
    with _reported_lock:
        _reported.clear()


def _parse_since(raw: object) -> datetime:
    if not isinstance(raw, str):
        raise ValueError("paused_since is not a string")
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def state(base: Path | str | None = None, *, now: datetime | None = None) -> PauseState:
    """Whether the search is paused, and since when. Never raises."""
    path = _pause_path(base)
    mtime_ns = 0
    try:
        lst = path.lstat()
        mtime_ns = lst.st_mtime_ns
        target = path.stat() if stat.S_ISLNK(lst.st_mode) else lst
        if not stat.S_ISREG(target.st_mode):
            raise OSError("not a regular file")  # directory, FIFO, socket: never opened
    except FileNotFoundError:
        if not os.path.lexists(path):
            return PauseState(False, None)
        # A dangling symlink: something is there, so fail closed.
        _report_unreadable_once(path, mtime_ns, "FileNotFoundError")
        return PauseState(True, None, unreadable=True)
    except Exception as exc:  # noqa: BLE001 - any other stat failure fails closed
        _report_unreadable_once(path, mtime_ns, type(exc).__name__)
        return PauseState(True, None, unreadable=True)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not an object")
        since = _parse_since(data.get("paused_since"))
        if since > (now if now is not None else datetime.now(UTC)):
            raise ValueError("paused_since is in the future")
    except Exception as exc:  # noqa: BLE001 - OSError, UnicodeDecodeError, JSON, ValueError, RecursionError
        if isinstance(exc, FileNotFoundError) and not os.path.lexists(path):
            return PauseState(False, None)  # a resume raced this read
        _report_unreadable_once(path, mtime_ns, type(exc).__name__)
        return PauseState(True, None, unreadable=True)
    return PauseState(True, since)


def is_paused(base: Path | str | None = None) -> bool:
    return state(base).paused


def pause(base: Path | str | None = None, *, now: datetime | None = None) -> PauseState:
    """Pause the search. Idempotent: a valid existing ``paused_since`` is kept and nothing is written."""
    current = state(base, now=now)
    if current.paused and not current.unreadable:
        return current
    since = (now if now is not None else datetime.now(UTC)).astimezone(UTC)
    path = _pause_path(base)
    if path.is_dir() and not path.is_symlink():
        raise IsADirectoryError(str(path))
    write_private(path, json.dumps({"paused_since": since.isoformat()}) + "\n")
    log_event("search_paused", paused_since=since.isoformat())
    return PauseState(True, since)


def resume(base: Path | str | None = None) -> ResumeResult:
    """Resume the search: delete the file. Never raises.

    - ``"resumed"``: the file is gone; ``since`` is the ``paused_since`` it held
      (``None`` for an unreadable file, which counts as paused). Logs ``search_resumed``.
    - ``"not_paused"``: there was no file. Logs nothing.
    - ``"failed"``: the file could not be removed. Logs ``search_pause_resume_failed``;
      the search stays paused.

    This is the seam for #1469: the Resume handler
    ``settings_search_pause.post_resume`` asks its skip-alerts question before
    calling this. The pause window is ``[result.since, now]``.
    """
    path = _pause_path(base)
    before = state(base)
    try:
        if path.is_dir() and not path.is_symlink():
            path.rmdir()
        else:
            path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        try:
            log_event("search_pause_resume_failed", reason=type(exc).__name__)
        except Exception:  # noqa: BLE001
            pass
        return ResumeResult("failed")
    with _reported_lock:
        _reported.clear()
    if not before.paused:
        return ResumeResult("not_paused")
    try:  # the search is already resumed: a failed log write (a full disk) must not turn that into an error
        log_event("search_resumed", paused_since=before.since.isoformat() if before.since else None)
    except Exception:  # noqa: BLE001
        pass
    return ResumeResult("resumed", before.since)


def skip_event(slug: str) -> str:
    return slug.replace("-", "_") + "_skipped_paused"


def exit_if_paused(slug: str, *, base: Path | str | None = None) -> None:
    """Exit 0 with a skip record when the search is paused; return otherwise.

    Call it before the script's ``cron_event_span`` is entered (the span would
    log a SystemExit as failed). Logs the skip event, then a ``cron_finished``
    with ``status="skipped_paused"`` so a ``cron_started`` logged ahead by
    ``dispatch_cron`` is closed.
    """
    if slug not in PAUSED_JOBS:
        raise ValueError(f"{slug!r} is not a pausable job; classify it in findajob.search_pause")
    current = state(base)
    if not current.paused:
        return
    print(f"{slug}: skipped, the search is paused")
    sys.stdout.flush()
    since = current.since.isoformat() if current.since else None
    log_event(skip_event(slug), paused_since=since)
    log_event("cron_finished", cron=slug, status="skipped_paused")
    raise SystemExit(0)
