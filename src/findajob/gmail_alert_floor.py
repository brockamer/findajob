"""The job-alert floor (#1469): skip the alert emails that came in while the search was paused.

``config/gmail_alert_floor.json`` holds
``{"windows": [{"skip_from": "<ISO 8601 UTC>", "skip_before": "<ISO 8601 UTC>"}], "mailbox": "<hash>"}``:
the pause windows (newest 20). ``skip_from`` is when the pause began, ``skip_before`` is when Resume ran.
Resume writes it (when the operator keeps the box ticked). The job-alert reader
(:func:`findajob.gmail_imap.fetch_new_messages`) drops every alert whose INTERNALDATE is in
``[skip_from, skip_before)`` without fetching its body, and still moves its UID checkpoint past
it through its own single ``save_state``. Nothing outside the reader writes ``gmail_state.json``.
Alerts from before the pause are not in any window, so the reader still reads them. An email
moved back into the inbox keeps its old date, so it is skipped if that date falls inside a window.
Both edges are rounded to whole seconds toward reading (INTERNALDATE has no fractions).

``mailbox`` is the SHA-256 of the stripped, lower-cased address, so a floor written for one
mailbox never applies to another and the file holds no plain address.

A bad floor fails toward reading the alerts, never toward hiding them: a missing,
unreadable or invalid file, a future time, or a floor for another mailbox all read as no floor.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from findajob import paths
from findajob.audit import log_event
from findajob.env_file import write_private

FLOOR_RELPATH = "config/gmail_alert_floor.json"

_reported: set[tuple[str, int]] = set()
_reported_lock = threading.Lock()


@dataclass(frozen=True)
class AlertFloor:
    """The pause window: alerts dated ``skip_from <= date < skip_before`` are skipped."""

    skip_from: datetime
    skip_before: datetime

    def covers(self, when: datetime) -> bool:
        return self.skip_from <= when < self.skip_before


def _floor_path(base: Path | str | None) -> Path:
    return Path(base if base is not None else paths.BASE) / FLOOR_RELPATH


def mailbox_hash(address: str) -> str:
    return hashlib.sha256(address.strip().lower().encode("utf-8")).hexdigest()


MAX_WINDOWS = 20


def _window_json(w: AlertFloor) -> dict[str, str]:
    return {"skip_from": w.skip_from.isoformat(), "skip_before": w.skip_before.isoformat()}


def write_floor(base: Path | str | None, *, now: datetime, address: str, paused_since: datetime) -> None:
    """Append the pause window ``[paused_since, now)`` for ``address``. Raises OSError on failure.

    The file keeps a list of windows (the newest ``MAX_WINDOWS``), so two ticked resumes with
    no search between them both stay skipped. A file for another mailbox, or one that cannot
    be read, starts a new list. Only the web writes this file; the search never writes or
    deletes a window. Raises ValueError when ``now`` or ``paused_since`` has no time zone.
    """
    if now.tzinfo is None or paused_since.tzinfo is None:
        raise ValueError("write_floor needs timezone-aware datetimes")
    # INTERNALDATE has whole-second resolution: round both edges toward reading, the start up
    # and the end down, so an alert in the same second as Pause or Resume is never hidden.
    start = paused_since.astimezone(UTC)
    if start.microsecond:
        start = start.replace(microsecond=0) + timedelta(seconds=1)
    new = AlertFloor(skip_from=start, skip_before=now.astimezone(UTC).replace(microsecond=0))
    if new.skip_from >= new.skip_before:
        return  # the rounded edges meet (a pause under two seconds): nothing to skip
    windows = list(read_floor(base, address=address, now=datetime.max.replace(tzinfo=UTC)))
    windows.append(new)
    windows = windows[-MAX_WINDOWS:]
    body = json.dumps({"windows": [_window_json(w) for w in windows], "mailbox": mailbox_hash(address)}) + "\n"
    write_private(_floor_path(base), body)
    try:
        log_event("gmail_alert_floor_set", skip_from=new.skip_from.isoformat(), skip_before=new.skip_before.isoformat())
    except Exception:  # noqa: BLE001 - the window is written; a log that fails must not report it as not written
        pass


def _report_unreadable_once(path: Path, mtime_ns: int, reason: str) -> None:
    """Log ``gmail_alert_floor_unreadable`` once per file version. Never raises.

    Carries ``reason``, not ``error``: the health check counts an ``error`` key as an error.
    """
    key = (str(path), mtime_ns)
    with _reported_lock:
        if key in _reported:
            return
    try:
        log_event("gmail_alert_floor_unreadable", reason=reason)
    except Exception:  # noqa: BLE001 - reading the floor must not depend on the log
        return
    with _reported_lock:
        _reported.add(key)


def _reset_unreadable_state() -> None:
    """For tests: forget which unreadable files this process has reported."""
    with _reported_lock:
        _reported.clear()


def _parse_utc(raw: object, name: str) -> datetime:
    if not isinstance(raw, str):
        raise ValueError(f"{name} is not a string")
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def read_floor(base: Path | str | None, *, address: str, now: datetime | None = None) -> tuple[AlertFloor, ...]:
    """The valid pause windows for this mailbox. Never raises; empty means no windows.

    A missing or unreadable file, or another mailbox's file, gives ``()``. An entry with a bad
    or missing time, ``skip_from`` after ``skip_before``, or ``skip_before`` in the future is
    skipped (and logged with ``reason=``); the valid entries still count. An email moved back
    into the inbox keeps its old date and is skipped if that date falls inside a window.
    """
    path = _floor_path(base)
    mtime_ns = 0
    try:
        lst = path.lstat()
        mtime_ns = lst.st_mtime_ns
        target = path.stat() if stat.S_ISLNK(lst.st_mode) else lst
        if not stat.S_ISREG(target.st_mode):
            raise OSError("not a regular file")
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not an object")
        mailbox = data.get("mailbox")
        if not isinstance(mailbox, str):
            raise ValueError("mailbox is not a string")
        entries = data.get("windows")
        if not isinstance(entries, list):
            raise ValueError("windows is not a list")
    except FileNotFoundError:
        if os.path.lexists(path):
            _report_unreadable_once(path, mtime_ns, "FileNotFoundError")
        return ()
    except Exception as exc:  # noqa: BLE001 - OSError, UnicodeDecodeError, JSON, ValueError, RecursionError
        _report_unreadable_once(path, mtime_ns, type(exc).__name__)
        return ()
    if mailbox != mailbox_hash(address):
        return ()
    limit = now if now is not None else datetime.now(UTC)
    out: list[AlertFloor] = []
    for entry in entries:
        try:
            if not isinstance(entry, dict):
                raise ValueError("window is not an object")
            start = _parse_utc(entry.get("skip_from"), "skip_from")
            end = _parse_utc(entry.get("skip_before"), "skip_before")
            if start > end:
                raise ValueError("skip_from is after skip_before")
            if end > limit:
                raise ValueError("skip_before is in the future")
        except Exception as exc:  # noqa: BLE001 - one bad entry must not drop the others
            _report_unreadable_once(path, mtime_ns, type(exc).__name__)
            continue
        out.append(AlertFloor(skip_from=start, skip_before=end))
    return tuple(out)
