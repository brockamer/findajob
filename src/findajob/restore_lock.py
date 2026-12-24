"""Keep an in-app restore and the pipeline's other processes apart.

A restore swaps ``data/``, ``config/``, ``candidate_context/``, ``companies/``
and ``logs/`` wholesale.  A scheduled job or a prep run that reads or writes
state during that swap can see half-moved files, create an empty database
that the swap then overwrites, or write a fresh ``data/.env`` that keeps the
instance's own secrets from being copied back.

The coordination is an ``flock`` on ``data/.restore-lock``:

* the restore holds it **exclusively** for its whole run, and refuses to start
  while any job holds it (the upload route tries for about two seconds first);
* every state-touching entry script holds it **shared** while it runs, and
  skips its run when a restore holds it;
* the web process's learned re-rank worker (``learned_worker``) holds it
  **shared** through ``shared()`` while a pass runs, and waits and retries
  while a restore holds it;
* the prep queue's worker (``prep_queue_worker``) holds it **shared** for each
  short pass, and skips the pass while a restore holds it.

The kernel drops a lock when its process exits, however it exits, so a crashed
restore never leaves the scheduler stuck.  The restore leaves the lock file in
place during the swap, and a backup leaves it out.
"""

from __future__ import annotations

import fcntl
import os
import stat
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
    # Work relative to one handle on data/, so the open below and the owner
    # used for a chown are the same directory even if the path is swapped.
    dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        return _open_lock_in(dfd, path)
    finally:
        os.close(dfd)


def _open_lock_in(dfd: int, path: Path) -> int:
    # O_NOFOLLOW: data/ is writable by the app user, so a planted symlink must
    # not lead a run as root to open (and chown) some other file.  O_EXCL
    # never follows a link, dangling or not.
    flags = os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NOCTTY
    for _ in range(3):
        try:
            fd = os.open(LOCK_NAME, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dfd)
            created = True
            break
        except FileExistsError:
            try:
                fd = os.open(LOCK_NAME, flags, dir_fd=dfd)
                created = False
                break
            except FileNotFoundError:
                continue  # removed between the two opens: try again
            except OSError as exc:
                raise OSError(f"{path} is not a plain lock file ({exc.strerror}); remove it") from exc
    else:
        raise OSError(f"could not open {path}")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(f"{path} is not a plain lock file; remove it")
        if created and os.geteuid() == 0:
            # A manual run as root (docker exec) must not leave a root-owned
            # file the app user cannot open: hand the file it just created to
            # the owner of data/.  Only a file this call created, never an
            # existing one.
            owner = os.fstat(dfd)
            os.fchown(fd, owner.st_uid, owner.st_gid)
        if info.st_uid == os.geteuid() or os.geteuid() == 0:
            # Owner-only, whatever the umask or an older copy left: any user
            # who can open the file can hold the lock and so block restores.
            os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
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


@contextmanager
def shared(base: Path) -> Iterator[None]:
    """Hold the lock shared without printing or exiting.  Raises ``StateBusy`` while a restore runs."""
    with _locked(base, fcntl.LOCK_SH):
        yield
