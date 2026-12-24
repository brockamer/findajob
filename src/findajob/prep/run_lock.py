"""A lock a run holds for its whole life, so that a dead run can be proven dead (#1586).

Prep runs and interview-prep runs take it (``background_tasks.LOCKED_TASK_KINDS``); "prep run" below
means either. A prep run holds an exclusive ``flock`` on ``<data>/.prep-runs/<task id>.lock``,
where ``<data>`` is the folder of the pipeline database. The kernel drops the
lock when the last process holding its descriptor ends, however it ends:

* the lock is refused: the run is alive, or may be;
* the file is there and its lock is free: the prep process has ended;
* no file: nothing is proven.

Under its real name the file is never unlocked while its run lives: it is
created and locked under a temporary name, then renamed. The run never deletes
it; the watchdog's ``reap_ended_prep`` does.

The file also records the run's process group, so that the watchdog can see a
program that outlived the prep, and which start of the machine and container
this is, so that it does not look for that group after a restart, when process
numbers begin again.

Every doubt is "not proven". The watchdog side raises ``OSError`` for anything
that is not a plain lock file, and the run side never raises: a run that cannot
take its lock goes on without one.

Files are opened the way :mod:`findajob.restore_lock` does it: no links
followed, readable by the owner only, handed to the owner of ``data/`` when run
as root.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import secrets
import stat
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from findajob.audit import log_event
from findajob.background_tasks import task_id_from_env
from findajob.db import connect

DIR_NAME = ".prep-runs"
_SUFFIX = ".lock"
_TMP_SUFFIX = ".tmp"
_MAX_RECORD_BYTES = 4096
TEMP_MAX_AGE_SECONDS = 600
"""A temporary file younger than this is never touched: its run may not have locked it yet."""

_held: list[int] = []
"""Descriptors this process keeps open, and so locked, until it ends. Nothing closes them."""


@dataclass(frozen=True)
class RunRecord:
    """What a run wrote into its lock file."""

    task_id: int
    job_id: str
    started_at: str
    claimed_at: str | None
    """The job's ``stage_updated`` at this run's own claim; ``None`` when the job was not at that claim.

    The watchdog reads it only for a prep run. An interview run claims nothing, so a value here is another run's."""
    pgid: int
    boot_id: str | None
    init_start: str | None


def lock_dir(db_path: str | os.PathLike[str]) -> Path:
    return Path(db_path).parent / DIR_NAME


def lock_name(task_id: int) -> str:
    return f"{task_id}{_SUFFIX}"


def task_id_of(name: str) -> int | None:
    """The task id a lock file's name carries, or ``None`` for any other name."""
    stem = name.removesuffix(_SUFFIX)
    if stem == name or not (stem.isascii() and stem.isdigit()):
        return None
    return int(stem) if name == lock_name(int(stem)) else None


# ── which start of the machine and container ─────────────────────────────


def _read_boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except (OSError, ValueError):
        return None


def _read_init_start() -> str | None:
    """Start time of process 1: field 22 of ``/proc/1/stat``, counted after the command name."""
    try:
        return Path("/proc/1/stat").read_text().rpartition(")")[2].split()[19]
    except (OSError, ValueError, IndexError):
        return None


def start_identity() -> tuple[str | None, str | None]:
    """``(boot_id, start time of process 1)``; ``None`` for a value that cannot be read."""
    return _read_boot_id(), _read_init_start()


def from_earlier_start(record: RunRecord) -> bool:
    """True only when a value is known on both sides and differs: the run's whole group has ended.

    A value that could not be read, then or now, proves nothing, so it counts as the same start.
    """
    pairs = zip((record.boot_id, record.init_start), start_identity(), strict=True)
    return any(then is not None and now is not None and then != now for then, now in pairs)


# ── opening ──────────────────────────────────────────────────────────────


def _hand_to_data_owner(fd: int, data_fd: int) -> None:
    """A run as root must not leave a file the app user cannot open."""
    if os.geteuid() == 0:
        owner = os.fstat(data_fd)
        os.fchown(fd, owner.st_uid, owner.st_gid)


def open_lock_dir(db_path: str | os.PathLike[str], *, create: bool = False) -> int:
    """A descriptor on the lock folder. Raises ``OSError`` for a missing folder or a link in its place."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    data_fd = os.open(Path(db_path).parent, flags)
    try:
        created = False
        if create:
            try:
                os.mkdir(DIR_NAME, 0o700, dir_fd=data_fd)
                created = True
            except FileExistsError:
                pass
        fd = os.open(DIR_NAME, flags, dir_fd=data_fd)
        if created:
            try:
                os.fchmod(fd, 0o700)
                _hand_to_data_owner(fd, data_fd)
            except BaseException:
                os.close(fd)
                raise
        return fd
    finally:
        os.close(data_fd)


def _open_plain(dir_fd: int, name: str) -> int:
    """Open an existing plain file. A link, a folder or anything else raises ``OSError``."""
    flags = os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NOCTTY | os.O_NONBLOCK
    fd = os.open(name, flags, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if info.st_nlink == 0:
            raise FileNotFoundError(errno.ENOENT, "removed while being opened", name)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(errno.EINVAL, "not a plain lock file", name)
    except BaseException:
        os.close(fd)
        raise
    return fd


# ── the run's side ───────────────────────────────────────────────────────


def _lock_refuses_a_second_open(dir_fd: int, name: str) -> bool:
    second = _open_plain(dir_fd, name)
    try:
        try:
            fcntl.flock(second, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(second)


def _publish(db_path: str, record: RunRecord) -> int:
    """Create, lock, fill, check and rename the lock file. Returns the locked descriptor."""
    dir_fd = open_lock_dir(db_path, create=True)
    try:
        tmp = f".{record.task_id}.{secrets.token_hex(4)}{_TMP_SUFFIX}"
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW
        fd = os.open(tmp, flags, 0o600, dir_fd=dir_fd)
        try:
            os.fchmod(fd, 0o600)
            data_fd = os.open(Path(db_path).parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                _hand_to_data_owner(fd, data_fd)
            finally:
                os.close(data_fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            content = json.dumps(asdict(record)).encode()
            if os.write(fd, content) != len(content):
                raise OSError("the lock file was not written in full")
            if not _lock_refuses_a_second_open(dir_fd, tmp):
                raise OSError("this storage does not enforce file locks")
            os.rename(tmp, lock_name(record.task_id), src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=dir_fd)
            except OSError:
                pass
            os.close(fd)
            raise
        return fd
    finally:
        os.close(dir_fd)


def _own_record(db_path: str, task_id: int) -> RunRecord:
    conn = connect(db_path, ro=True, timeout=5)
    try:
        # No newer claim can exist while the task is ``running``, so the stamp is this run's.
        row = conn.execute(
            "SELECT t.job_id, t.started_at, j.stage_updated FROM background_tasks AS t LEFT JOIN jobs AS j "
            "ON j.id=t.job_id AND j.stage='prep_in_progress' AND t.status='running' WHERE t.id=?",
            (task_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise LookupError("no task row for this run")
    pgid = os.getpgid(0)
    if pgid <= 1:
        raise OSError("this run has no process group of its own to record")
    boot_id, init_start = start_identity()
    return RunRecord(task_id, str(row[0]), str(row[1]), row[2], pgid, boot_id, init_start)


def hold(db_path: str) -> int | None:
    """Take this run's lock and keep it until the process ends. Never raises.

    Returns the descriptor, or ``None`` after logging ``prep_run_lock_unavailable``:
    the run then goes on without a lock, under the watchdog's age limits.
    """
    task_id = None
    try:
        task_id = task_id_from_env()
        if task_id is None:
            raise LookupError("no task id in the environment")
        fd = _publish(db_path, _own_record(db_path, task_id))
        _held.append(fd)
        return fd
    except Exception as exc:  # noqa: BLE001 - the lock is extra; the prep must run
        try:
            # ``reason``, not ``error``: the health check counts an ``error`` field as a failure.
            log_event("prep_run_lock_unavailable", task_id=task_id, reason=f"{type(exc).__name__}: {exc}")
        except Exception:  # noqa: BLE001
            pass
        return None


# ── the watchdog's side ──────────────────────────────────────────────────


def _still_named(dir_fd: int, name: str, fd: int) -> bool:
    locked = os.fstat(fd)
    named = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    return (locked.st_dev, locked.st_ino) == (named.st_dev, named.st_ino)


def delete_claimed(dir_fd: int, name: str, fd: int) -> None:
    """Delete the file ``fd`` holds, unless a new run with the same task number has replaced it."""
    try:
        if _still_named(dir_fd, name, fd):
            os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        pass


def claim_ended(dir_fd: int, name: str) -> int | None:
    """Lock an ended run's file and return the descriptor, which the caller closes.

    ``None`` means leave it: the run is alive, or the file is gone. Raises
    ``OSError`` for anything else, which proves nothing either.
    """
    try:
        fd = _open_plain(dir_fd, name)
    except FileNotFoundError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        if not _still_named(dir_fd, name, fd):
            raise OSError(errno.ESTALE, "the name no longer points at the locked file", name)
    except BaseException:
        os.close(fd)
        raise
    return fd


def read_record(fd: int) -> RunRecord | None:
    """The record in a lock file, or ``None`` when it is unreadable, half-written or not one."""
    try:
        data = json.loads(os.pread(fd, _MAX_RECORD_BYTES, 0))
        record = RunRecord(**data)
    except (OSError, ValueError, TypeError, RecursionError):
        return None
    valid = (
        type(record.task_id) is int
        and type(record.pgid) is int
        and record.pgid > 1
        and isinstance(record.job_id, str)
        and isinstance(record.started_at, str)
        and isinstance(record.claimed_at, str | None)
        and isinstance(record.boot_id, str | None)
        and isinstance(record.init_start, str | None)
    )
    return record if valid else None


def delete_old_temp(dir_fd: int, name: str) -> None:
    """Delete a temporary file that is old and that no process holds. Best-effort."""
    if not (name.startswith(".") and name.endswith(_TMP_SUFFIX)):
        return
    try:
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        if time.time() - info.st_mtime < TEMP_MAX_AGE_SECONDS:
            return
        fd = claim_ended(dir_fd, name)
        if fd is None:
            return
        try:
            os.unlink(name, dir_fd=dir_fd)
        finally:
            os.close(fd)
    except OSError:
        return
