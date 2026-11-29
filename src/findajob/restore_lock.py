"""Keep an in-app restore and the pipeline's other processes apart.

A restore swaps ``data/``, ``config/``, ``candidate_context/``, ``companies/``
and ``logs/`` wholesale.  A scheduled job or a prep run that reads or writes
state during that swap can see half-moved files, create an empty database
that the swap then overwrites, or write a fresh ``data/.env`` that keeps the
instance's own secrets from being copied back.

The coordination is an ``flock`` on ``data/.restore-lock``:

* the restore holds it **exclusively** for its whole run, and refuses to start
  while any job holds it;
* every state-touching entry script holds it **shared** while it runs, and
  skips its run when a restore holds it.

The kernel drops a lock when its process exits, however it exits, so a crashed
restore never leaves the scheduler stuck.  The restore leaves the lock file in
place during the swap, and a backup leaves it out.
"""

from __future__ import annotations

import fcntl
import os
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

LOCK_NAME = ".restore-lock"


class StateBusy(Exception):
    """The lock is held in a conflicting mode by another process."""


def lock_path(base: Path) -> Path:
    return base / "data" / LOCK_NAME


def _open_lock(base: Path) -> int:
    path = lock_path(base)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
    except PermissionError:
        # flock needs only an open descriptor, and a read-only one does: a
        # lock file another user created (a manual run as root) still works,
        # because the file is world-readable.
        return os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        # The file holds nothing; readable by all so any user can lock it.
        # fchmod rather than the open() mode, which the umask can narrow.
        os.fchmod(fd, 0o644)
    except PermissionError:
        pass  # another user's file: leave its mode alone
    return fd


@contextmanager
def _locked(base: Path, mode: int) -> Iterator[None]:
    fd = _open_lock(base)
    try:
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise StateBusy from exc
        yield
    finally:
        # Closing the descriptor releases the lock.
        os.close(fd)


@contextmanager
def restoring(base: Path) -> Iterator[None]:
    """Hold the lock exclusively for a restore.  Raises ``StateBusy`` while a job runs."""
    with _locked(base, fcntl.LOCK_EX):
        yield


@contextmanager
def state_job(name: str, base: Path | None = None) -> Iterator[None]:
    """Hold the lock shared for an entry script's run.

    While a restore runs, print one line to stdout and exit 0 instead: the
    run is skipped, not failed.  Nothing is written to ``logs/``, which the
    restore is swapping.
    """
    if base is None:
        from findajob.paths import BASE

        base = Path(BASE)
    with ExitStack() as stack:
        # Only the acquire is guarded: a StateBusy from the job's own body
        # must not turn into a silent skip.
        try:
            stack.enter_context(_locked(base, fcntl.LOCK_SH))
        except StateBusy:
            print(f"{name}: skipped, a restore from backup is in progress", flush=True)
            sys.exit(0)
        yield
