"""The job-alert floor (#1469): skip the alert emails that came in while the search was paused.

``config/gmail_alert_floor.json`` holds ``{"skip_before": "<ISO 8601 UTC>", "mailbox": "<hash>"}``.
Resume writes it (when the operator keeps the box ticked). The job-alert reader
(:func:`findajob.gmail_imap.fetch_new_messages`) drops every alert whose INTERNALDATE is
before ``skip_before`` without fetching its body, and moves its UID checkpoint past it
through its own single ``save_state``. Nothing outside the reader writes ``gmail_state.json``.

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
from datetime import UTC, datetime
from pathlib import Path

from findajob import paths
from findajob.audit import log_event
from findajob.env_file import write_private

FLOOR_RELPATH = "config/gmail_alert_floor.json"

_reported: set[tuple[str, int]] = set()
_reported_lock = threading.Lock()


def _floor_path(base: Path | str | None) -> Path:
    return Path(base if base is not None else paths.BASE) / FLOOR_RELPATH


def mailbox_hash(address: str) -> str:
    return hashlib.sha256(address.strip().lower().encode("utf-8")).hexdigest()


def write_floor(base: Path | str | None, *, now: datetime, address: str) -> None:
    """Write the floor for ``address``. Raises OSError on failure; the caller handles it."""
    skip_before = now.astimezone(UTC).isoformat()
    body = json.dumps({"skip_before": skip_before, "mailbox": mailbox_hash(address)}) + "\n"
    write_private(_floor_path(base), body)
    log_event("gmail_alert_floor_set", skip_before=skip_before)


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


def read_floor(base: Path | str | None, *, address: str, now: datetime | None = None) -> datetime | None:
    """The floor for this mailbox, or ``None``. Never raises."""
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
        raw = data.get("skip_before")
        if not isinstance(raw, str):
            raise ValueError("skip_before is not a string")
        floor = datetime.fromisoformat(raw)
        if floor.tzinfo is None:
            floor = floor.replace(tzinfo=UTC)
        floor = floor.astimezone(UTC)
        mailbox = data.get("mailbox")
        if not isinstance(mailbox, str):
            raise ValueError("mailbox is not a string")
        if floor > (now if now is not None else datetime.now(UTC)):
            raise ValueError("skip_before is in the future")
    except FileNotFoundError:
        if os.path.lexists(path):
            _report_unreadable_once(path, mtime_ns, "FileNotFoundError")
        return None
    except Exception as exc:  # noqa: BLE001 - OSError, UnicodeDecodeError, JSON, ValueError, RecursionError
        _report_unreadable_once(path, mtime_ns, type(exc).__name__)
        return None
    if mailbox != mailbox_hash(address):
        return None
    return floor
