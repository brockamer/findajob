"""Apply a new time zone while findajob runs (#1134).

``ops/entrypoint.sh`` exports the zone in ``data/timezone`` as ``TZ`` before it starts the web app and
supercronic. :class:`LiveZone` does the same for a zone that is picked later:

- **The web app:** ``TZ`` in its environment plus ``time.tzset()``, so ``timeutil.local_tz()``, a plain
  ``datetime.now()`` and every program it starts use the new zone.
- **The scheduler:** the crontab gets a ``CRON_TZ`` line (the zone of the schedule) and a ``TZ`` line (the zone
  of the jobs), then SIGUSR2 makes supercronic read it again. supercronic is this process's parent: the
  entrypoint's shell starts uvicorn and then becomes supercronic, as the same user. It never stops a running
  job. It waits for the running ones and starts no other until they end, then reads the crontab.

When the scheduler cannot take the zone, its schedule keeps the old one until the next start. That goes to the
event log (``timezone_schedule_pending``) and not to the user, who cannot act on it.
"""

from __future__ import annotations

import logging
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from findajob.audit import log_event
from findajob.timeutil import local_tz, read_timezone_file

logger = logging.getLogger(__name__)

_ZONE_LINE_RE = re.compile(r"^\s*(?:CRON_TZ|TZ)\s*=")
_CHECK_SECONDS = 10


class _ScheduleError(Exception):
    """The scheduler was not told; the message is the log event's reason."""


def crontab_with_zone(crontab: str, zone: str) -> str:
    """``crontab`` with this zone for its schedule and its jobs, and nothing else changed."""
    lines = [line for line in crontab.splitlines(keepends=True) if not _ZONE_LINE_RE.match(line)]
    return f"CRON_TZ={zone}\nTZ={zone}\n" + "".join(lines)


def _scheduler() -> tuple[int, str, Path]:
    """The pid, program and crontab of the supercronic that is this process's parent."""
    pid = os.getppid()
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", "replace").rstrip("\0").split("\0")
    except OSError as exc:
        raise _ScheduleError("no_scheduler") from exc
    if len(argv) < 2 or Path(argv[0]).name != "supercronic" or not Path(argv[-1]).is_absolute():
        raise _ScheduleError("no_scheduler")
    return pid, argv[0], Path(argv[-1])


def _check(program: str, crontab: str) -> None:
    """Refuse a crontab that supercronic cannot read: a reload that meets one ends supercronic."""
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".crontab") as copy:
        copy.write(crontab)
        copy.flush()
        try:
            done = subprocess.run([program, "-test", copy.name], capture_output=True, timeout=_CHECK_SECONDS)
        except (OSError, subprocess.SubprocessError) as exc:
            raise _ScheduleError("check_failed") from exc
    if done.returncode != 0:
        raise _ScheduleError("crontab_refused")


class LiveZone:
    """The zone the web app and the scheduler use now. One per app, in ``app.state.live_zone``."""

    def __init__(self, base: Path | str) -> None:
        self._base = Path(base)
        self._lock = threading.Lock()
        self._seen: tuple[int, int, int] | None = None
        self._crontab: str | None = None  # as the entrypoint rendered it
        self._schedule_zone = local_tz()  # both processes start with the same TZ

    def _signature(self) -> tuple[int, int, int] | None:
        try:
            found = (self._base / "data" / "timezone").stat()
        except OSError:
            return None
        return found.st_mtime_ns, found.st_ino, found.st_size

    def changed(self) -> bool:
        """True when ``data/timezone`` is not the file :meth:`sync` last looked at. One ``stat``."""
        return self._signature() != self._seen

    def schedule_follows(self) -> bool:
        """True when the scheduler was told the zone the web app uses."""
        return self._schedule_zone == local_tz()

    def sync(self) -> None:
        """Apply the zone in ``data/timezone`` if the file changed. Never raises: a page must not fail on it.

        Each version of the file gets one attempt. A missing, unreadable or invalid file changes nothing.
        """
        with self._lock:
            signature = self._signature()
            if signature == self._seen:
                return
            self._seen = signature
            try:
                self._apply()
            except Exception as exc:  # noqa: BLE001 - see the docstring
                log_event("timezone_apply_failed", error=type(exc).__name__)

    def _apply(self) -> None:
        zone = read_timezone_file(self._base)
        if zone is None:
            return
        before = local_tz()
        if zone != before:
            os.environ["TZ"] = zone
            time.tzset()
            log_event("timezone_applied", zone=zone, before=before)
        if zone == self._schedule_zone:
            return
        try:
            self._tell_scheduler(zone)
        except _ScheduleError as exc:
            log_event("timezone_schedule_pending", zone=zone, still=self._schedule_zone, reason=str(exc))
            logger.warning(
                "The schedule keeps the time zone %s until findajob starts again (%s).", self._schedule_zone, exc
            )
            return
        self._schedule_zone = zone
        log_event("timezone_schedule_applied", zone=zone)

    def _tell_scheduler(self, zone: str) -> None:
        pid, program, path = _scheduler()
        try:
            if self._crontab is None:
                self._crontab = path.read_text(encoding="utf-8")
            text = crontab_with_zone(self._crontab, zone)
            _check(program, text)
            # In place: the app user owns the file, not its directory. One write, with blank lines
            # up to the old length, so supercronic never meets an empty file or the end of the old text
            # while an earlier reload still waits for a job.
            size = path.stat().st_size
            with path.open("r+b") as file:
                file.write(text.encode("utf-8").ljust(size, b"\n"))
        except (OSError, UnicodeError) as exc:
            raise _ScheduleError("crontab_not_written") from exc
        try:
            os.kill(pid, signal.SIGUSR2)
        except OSError as exc:
            raise _ScheduleError("not_signalled") from exc
