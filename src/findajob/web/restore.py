"""#841: Core restore logic — tarball validation, extraction, atomic swap.

Restore flow:
1. Validate: tarball has ``state/`` top-level, contains ``data/pipeline.db``
   and ``data/.onboarding-complete``.
2. Extract to a staging directory under BASE with path-traversal protection.
3. Atomic swap: rename existing state dirs to a rollback dir, move staging
   dirs into place.
4. Keep the target's own secrets files that the tarball does not supply, and fix
   permissions on secrets files.
5. Re-seed the image's shipped config over ``config/``, as the container
   entrypoint does at start, so a backup from an older version brings no stale
   role file or pricing file into the running image.
6. Write the onboarding sentinel.

On failure mid-swap, the rollback dir allows recovery.
"""

from __future__ import annotations

import gzip
import shutil
import stat
import tarfile
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import findajob.paths
from findajob import search_pause
from findajob.audit import log_event
from findajob.env_file import SECRET_STATE_FILES, write_private
from findajob.env_settings import settings_for_restore
from findajob.restore_lock import LOCK_NAME

MAX_UPLOAD_BYTES = 512 * 1024 * 1024  # 512 MB

# Bounds on what one archive may unpack to.  A gzip stream can expand far past
# its own size, so the upload cap alone bounds neither disk use nor memory.
# The limits sit well above anything backup.py produces from a working
# instance.
MAX_EXTRACTED_BYTES = 8 * 1024 * 1024 * 1024  # 8 GiB, sum of regular-file sizes
MAX_MEMBERS = 200_000
# Secrets files are small .env-style files; they are read into memory whole.
_MAX_SECRET_FILE_BYTES = 1024 * 1024  # 1 MiB
_COPY_CHUNK_BYTES = 1024 * 1024
# Largest single read tarfile may make from the decompressed stream.  Member
# data arrives in reads no larger than the callers' chunks (1 MiB); tarfile
# reads a long-name or pax header's payload in one read, so this caps those.
_MAX_SINGLE_READ_BYTES = 4 * 1024 * 1024
_ALLOWED_FILE_TYPES = (tarfile.REGTYPE, tarfile.AREGTYPE)
# NUL padding after the end-of-archive marker.  tarfile pads to a 10 KiB
# record; anything far past that is not padding.
_MAX_TRAILER_BYTES = 1024 * 1024
_NUL_BLOCK = b"\0" * tarfile.BLOCKSIZE
_DAMAGED = "Archive is damaged or incomplete. Restore from a complete backup."


class _ArchiveReadTooLarge(Exception):
    """tarfile asked for more decompressed bytes in one read than allowed."""


class _BoundedReads:
    """Pass reads and seeks through to a decompressed stream, refusing any
    single read larger than ``_MAX_SINGLE_READ_BYTES``."""

    def __init__(self, raw: gzip.GzipFile) -> None:
        self._raw = raw
        # The last read tarfile made: after iteration ends, the block where
        # it stopped (see trailer_error).
        self._last_read = b""

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0 or size > _MAX_SINGLE_READ_BYTES:
            raise _ArchiveReadTooLarge("Archive has an entry header that is too large.")
        data = self._raw.read(size)
        self._last_read = data
        return data

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._raw.seek(offset, whence)

    def tell(self) -> int:
        return self._raw.tell()

    def trailer_error(self, stop_offset: int) -> str | None:
        """Check how the archive ended, reading the stream to its end.

        tarfile stops at the first header it cannot parse past the start of an
        archive, or at the end of the data, and reports a clean end either
        way.  So a damaged header mid-backup, or a backup cut off between two
        entries (a download or a backup write that stopped early), would
        otherwise validate as a shorter, partial backup.

        A real archive stops at an end-of-archive marker: a whole block of NUL
        bytes at ``stop_offset``, followed by NUL padding only.  Reading to the
        end also makes gzip check its CRC and length, which catches damage
        tarfile never read.
        """
        if self.tell() != stop_offset + tarfile.BLOCKSIZE or self._last_read != _NUL_BLOCK:
            return _DAMAGED
        trailing = 0
        while chunk := self._raw.read(_COPY_CHUNK_BYTES):
            trailing += len(chunk)
            if trailing > _MAX_TRAILER_BYTES or chunk.strip(b"\0"):
                return _DAMAGED
        return None


@contextmanager
def _open_archive(fileobj: BinaryIO) -> Iterator[tuple[tarfile.TarFile, _BoundedReads]]:
    """Open a gzipped tar for streaming reads with the single-read bound.

    Yields the archive and the decompressed stream it reads from.
    """
    fileobj.seek(0)
    with gzip.GzipFile(fileobj=fileobj, mode="rb") as gz:
        stream = _BoundedReads(gz)
        with tarfile.open(fileobj=stream, mode="r:") as tar:  # type: ignore[call-overload]
            yield tar, stream


def _member_error(member: tarfile.TarInfo) -> str | None:
    """Refuse anything but a plain file or directory with a sane size.

    A backup of ordinary state holds nothing else (links are refused
    separately, with their own message).  Other types are refused rather than
    skipped: tarfile decompresses a skipped member's whole declared size, and
    sparse members can carry a size that defeats the unpacked-size count.
    """
    if member.isdir():
        return None
    if member.type in _ALLOWED_FILE_TYPES and member.sparse is None and member.size >= 0:
        return None
    return f"Unsupported entry in tarball: {member.name}. findajob backups hold only files and directories."


_TARBALL_PREFIX = "state/"

_REQUIRED_ENTRIES = frozenset(
    {
        "state/data/pipeline.db",
        "state/data/.onboarding-complete",
    }
)

_STATE_DIRS = ("data", "config", "candidate_context", "companies", "logs")

_SECRETS_FILES = SECRET_STATE_FILES
# Settings of the machine findajob runs on. A restore keeps this instance's own copy
# and never takes the backup's.
_MACHINE_FILES = ("config/paths.env", "data/.env.example")
_STAGING_PREFIX = ".restore-staging-"
_ROLLBACK_PREFIX = ".restore-rollback-"
# A rollback dir holds the instance's previous state, secrets included, until
# the restore finishes; backup.py leaves these dirs out of every backup.  The
# lock file (findajob.restore_lock) stays in data/ through the swap: the jobs
# that wait on it hold it open, and a backup leaves it out too.
RESTORE_WORKDIR_PREFIXES = (_STAGING_PREFIX, _ROLLBACK_PREFIX, LOCK_NAME)


@dataclass(frozen=True)
class RestoreResult:
    success: bool
    error: str | None = None
    pause_done: str | None = None  # `restore_paused` / `restore_resumed` when the restore changed the pause (#1467)


def _upload_size(fileobj: BinaryIO) -> int:
    fileobj.seek(0, 2)
    size = fileobj.tell()
    fileobj.seek(0)
    return size


def validate_tarball(fileobj: BinaryIO) -> str | None:
    """Check tarball structure without extracting. Returns error or None.

    Reads ``fileobj`` from the start and streams it; the archive is never held
    in memory whole.
    """
    size = _upload_size(fileobj)
    if size > MAX_UPLOAD_BYTES:
        return f"File too large ({size // (1024 * 1024)} MB). Maximum is {MAX_UPLOAD_BYTES // (1024 * 1024)} MB."

    file_names: set[str] = set()
    has_state_dir = False
    extracted = 0
    try:
        with _open_archive(fileobj) as (tar, stream):
            # Iterate rather than getmembers(): the member count is checked as
            # each header is read, before the list can grow without bound.
            for count, member in enumerate(tar, start=1):
                if count > MAX_MEMBERS:
                    return f"Archive has more than {MAX_MEMBERS:,} entries."
                error = _member_error(member)
                if error is not None:
                    return error
                if member.name == "state" or member.name.startswith(_TARBALL_PREFIX):
                    has_state_dir = True
                if member.isfile():
                    file_names.add(member.name)
                    extracted += member.size
                    if extracted > MAX_EXTRACTED_BYTES:
                        return _too_large_unpacked()
            trailer_error = stream.trailer_error(tar.offset)
            if trailer_error is not None:
                return trailer_error
    except _ArchiveReadTooLarge as exc:
        return str(exc)
    except (tarfile.TarError, EOFError, OSError, zlib.error):
        # zlib.error: tarfile seeks past member data outside its own error
        # handling, and a forward seek on a gzip stream decompresses it.
        return "Not a valid gzipped tar archive."
    finally:
        fileobj.seek(0)

    if not has_state_dir:
        return "Tarball must have a top-level state/ directory."

    missing = []
    for req in _REQUIRED_ENTRIES:
        if req not in file_names:
            missing.append(req.removeprefix(_TARBALL_PREFIX))
    if missing:
        return f"Tarball is missing required files: {', '.join(sorted(missing))}"

    return None


def _too_large_unpacked() -> str:
    return f"Archive unpacks to more than {MAX_EXTRACTED_BYTES // (1024 * 1024 * 1024)} GiB."


def _is_path_safe(name: str, extract_root: Path) -> bool:
    """Reject path-traversal attacks (../ sequences, absolute paths).

    Compares path components, not string prefixes: a prefix test accepts a
    sibling such as ``<root>-other/x`` for the root ``<root>``.
    """
    return (extract_root / name).resolve().is_relative_to(extract_root.resolve())


def restore_from_tarball(fileobj: BinaryIO, base: Path) -> RestoreResult:
    """Extract and atomically swap tarball contents into the state directory.

    Steps:
    1. Extract to staging dir with path-traversal protection and size bounds.
    2. Swap existing dirs to rollback, move staged dirs in.
    3. Fix permissions on secrets files.

    From the backup's ``data/.env`` only findajob's own settings are kept, and its
    ``config/paths.env`` is not used.

    Blocking: callers on an event loop run it in a worker thread.
    """
    from datetime import UTC, datetime

    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    # Use data/ as parent for staging dirs — BASE itself may be read-only
    # (e.g. /app/ in Docker where only bind-mounted subdirs are writable).
    work_root = base / "data"
    work_root.mkdir(parents=True, exist_ok=True)
    staging = work_root / f"{_STAGING_PREFIX}{ts}"
    rollback = work_root / f"{_ROLLBACK_PREFIX}{ts}"

    paused_before = search_pause.is_paused(base)
    try:
        staging.mkdir(parents=True, exist_ok=True)

        extracted = 0
        with _open_archive(fileobj) as (tar, _stream):
            for count, member in enumerate(tar, start=1):
                if count > MAX_MEMBERS:
                    return _refuse(staging, f"Archive has more than {MAX_MEMBERS:,} entries.")
                # findajob state holds no symlinks or hardlinks (backup.py
                # would only archive one if someone planted it under a state
                # dir), so any link member is anomalous. Reject the whole restore rather
                # than materialize it: an unvalidated symlink target can escape
                # the state root, and a planted symlink-to-dir enables a
                # write-through escape via a following file member. Refusing
                # outright is stronger than target validation — there is no link
                # to validate, so there is no bypass to find.
                if member.issym() or member.islnk():
                    return _refuse(
                        staging,
                        f"Unsafe link member in tarball: {member.name} -> "
                        f"{member.linkname}. findajob backups never contain links.",
                    )

                member_error = _member_error(member)
                if member_error is not None:
                    return _refuse(staging, member_error)

                # Count before the outside-state/ skip: a skipped member is
                # still decompressed.  tarfile reads exactly member.size bytes
                # for a plain (non-sparse) member, so the declared size bounds
                # what is written; _member_error has refused every other kind.
                if member.isfile():
                    extracted += member.size
                    if extracted > MAX_EXTRACTED_BYTES:
                        return _refuse(staging, _too_large_unpacked())

                if not member.name.startswith(_TARBALL_PREFIX) and member.name != "state":
                    continue

                stripped = member.name.removeprefix(_TARBALL_PREFIX)
                if not stripped:
                    continue

                if not _is_path_safe(stripped, staging):
                    return _refuse(staging, f"Unsafe path in tarball: {member.name}")

                if member.isdir():
                    (staging / stripped).mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    dest = staging / stripped
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    f = tar.extractfile(member)
                    if f is not None:
                        if stripped in _SECRETS_FILES:
                            if member.size > _MAX_SECRET_FILE_BYTES:
                                return _refuse(staging, f"File too large in tarball: {member.name}")
                            # 0600 from the first byte, not only after the final chmod below.
                            write_private(dest, f.read(_MAX_SECRET_FILE_BYTES))
                        else:
                            with dest.open("wb") as out:
                                shutil.copyfileobj(f, out, _COPY_CHUNK_BYTES)

        settings_error = _tidy_staged_settings(staging, base)
        if settings_error is not None:
            return _refuse(staging, settings_error)

        rollback.mkdir(parents=True, exist_ok=True)

        skip_names = {staging.name, rollback.name}
        swapped: set[str] = set()

        for dirname in _STATE_DIRS:
            staged = staging / dirname
            if not staged.exists():
                continue
            swapped.add(dirname)

            existing = base / dirname
            if existing.is_dir():
                rollback_dest = rollback / dirname
                rollback_dest.mkdir(parents=True, exist_ok=True)
                for child in existing.iterdir():
                    if _is_restore_workdir(child.name, skip_names):
                        continue
                    shutil.move(str(child), str(rollback_dest / child.name))
            else:
                existing.mkdir(parents=True, exist_ok=True)

            for child in staged.iterdir():
                if _is_restore_workdir(child.name, skip_names):
                    continue
                shutil.move(str(child), str(existing / child.name))

        # Backups leave secrets out (backup.py), so the swap above has just moved
        # this instance's own data/.env -- API keys and the Basic Auth pair -- into
        # the rollback dir, which is deleted on success. Keep every secret the
        # tarball does not supply. Copy rather than move: a later failure rolls back
        # from that dir and must still find the original there.
        for secret_rel in _SECRETS_FILES:
            kept = rollback / secret_rel
            target = base / secret_rel
            if kept.is_file() and not target.exists():
                write_private(target, kept.read_bytes())
        for machine_rel in _MACHINE_FILES:
            kept = rollback / machine_rel
            if kept.is_file():
                shutil.copy2(kept, base / machine_rel)

        for secret_rel in _SECRETS_FILES:
            secret_path = base / secret_rel
            if secret_path.is_file():
                secret_path.chmod(stat.S_IRUSR | stat.S_IWUSR)

        _reseed_bundled_config(base, rollback, config_swapped="config" in swapped)

        db_path = base / "data" / "pipeline.db"
        if db_path.is_file():
            migrate_error = _run_schema_migration(db_path)
            if migrate_error:
                # A returned (not raised) migration error must unwind the swap
                # exactly like the `except` branch below.  Without this the
                # destructive swap stands, `rollback` is orphaned, and a second
                # restore attempt sweeps it up and rmtree's it on success --
                # destroying the only copy of the pre-restore state.
                _attempt_rollback(base, rollback)
                _cleanup(staging)
                return RestoreResult(success=False, error=migrate_error)

        _cleanup(staging)
        _cleanup(rollback)

        paused_after = search_pause.is_paused(base)
        if paused_after == paused_before:
            return RestoreResult(success=True)
        try:  # best-effort: the restore is done, so a failed log write (a full disk) must not report it as failed
            log_event("restore_changed_search_pause", paused_before=paused_before, paused_after=paused_after)
        except Exception:  # noqa: BLE001
            pass
        return RestoreResult(success=True, pause_done="restore_paused" if paused_after else "restore_resumed")

    except Exception as exc:
        _attempt_rollback(base, rollback)
        _cleanup(staging)
        return RestoreResult(success=False, error=str(exc))


def _tidy_staged_settings(staging: Path, base: Path) -> str | None:
    """Keep only findajob's settings from the backup, before anything is swapped in.

    Settings about this instance (its addresses, its port, its files) stay as they are here.
    Returns an error when the backup's ``data/.env`` is not a text file.
    """
    for machine_rel in _MACHINE_FILES:
        staged = staging / machine_rel
        if staged.is_dir():
            shutil.rmtree(staged)
        else:
            staged.unlink(missing_ok=True)
    env_path = staging / "data" / ".env"
    if env_path.is_dir():
        return "The settings file data/.env in this backup is a folder."
    if env_path.is_file():
        if env_path.stat().st_size > _MAX_SECRET_FILE_BYTES:
            return "File too large in tarball: state/data/.env"
        try:
            text = env_path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            return "The settings file data/.env in this backup is not readable text."
        try:
            own = findajob.paths.parse_env_file(base / "data" / ".env")
        except FileNotFoundError:
            own = {}
        except (OSError, UnicodeDecodeError):
            return "This instance's own settings file data/.env cannot be read, so nothing was changed."
        write_private(env_path, settings_for_restore(text, own))
    return None


def _reseed_bundled_config(base: Path, rollback: Path, *, config_swapped: bool) -> None:
    """Copy the image's shipped config over ``base/config``, as ``ops/entrypoint.sh`` does at start.

    A backup carries the config of the version that made it, including role
    files and ``model_pricing.yaml``. Without this the restored copies stay
    until the next container restart. Files the bundle does not hold (operator
    overrides, yaml, credentials) are untouched. Does nothing when the bundled
    directory does not exist (a dev box, a test).

    Raises on a copy failure; the caller's ``except`` rolls the whole restore
    back. When the tarball held no ``config/`` (``config_swapped`` is false) the
    swap moved none into ``rollback``, so the existing config is copied there
    first: the rollback restores a directory from ``rollback`` only when it
    holds it.
    """
    bundled = Path(findajob.paths.BUNDLED_CONFIG_DIR)
    if not bundled.is_dir():
        return
    config = base / "config"
    saved = rollback / "config"
    if not config_swapped and config.is_dir():
        # Save under a name _attempt_rollback ignores and rename into place only
        # when the copy is whole: a partial rollback/config would make the
        # rollback replace the live config with that fragment. The 0700 parent
        # keeps config secrets private while they are being copied.
        scratch = rollback / ".config-saving"
        scratch.mkdir(mode=0o700)
        try:
            shutil.copytree(config, scratch / "config")
            (scratch / "config").replace(saved)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
    _copy_over(bundled, config)


def _copy_over(src: Path, dst: Path) -> None:
    """Copy the tree ``src`` over ``dst``, as ``cp -R`` (no ``-p``) does in ``ops/entrypoint.sh``.

    File contents are written over existing files; missing directories are
    created. An existing directory keeps its mode and times, and so does an
    existing file's mode: ``shutil.copytree`` would copy the bundled directory's
    mode onto an existing ``config/``, which the entrypoint never does.
    """
    dst.mkdir(parents=True, exist_ok=True)
    for entry in sorted(src.iterdir()):
        target = dst / entry.name
        if entry.is_dir():
            _copy_over(entry, target)
        else:
            shutil.copyfile(entry, target)


def _run_schema_migration(db_path: Path) -> str | None:
    """Run pending schema migrations on the restored DB. Returns error or None.

    Also clears stored API keys, cancels every outstanding Gmail setup link and empties
    the prep queue, still inside the restore gate; a failure of any rolls the restore back.
    """
    from findajob import gmail_credential_links, prep_queue
    from findajob.db import connect as db_connect
    from findajob.db.migrate import apply_pending
    from findajob.onboarding.session_store import clear_stored_keys

    conn = db_connect(db_path)
    try:
        apply_pending(conn)
        # An older backup's DB carries the source instance's API keys.
        clear_stored_keys(conn)
        # A backup can carry an unused Gmail setup link, and the restore can change the
        # sign-in pair: no link from before the restore may keep working. A failure here
        # returns the error below, so the caller rolls the whole restore back.
        gmail_credential_links.revoke_outstanding(conn, reason="restore")
        # A backup can hold preps that were waiting when it was made; an old backup must not
        # start paid work (#1523).
        prep_queue.clear(conn)
        conn.commit()
        return None
    except RuntimeError as exc:
        # The runner's own refusals (needs_info rows, a foreign_keys switch that
        # did not take) say what to fix; "older version" advice would mislead.
        return f"Schema migration refused after restore: {exc}"
    except Exception as exc:
        return (
            f"Schema migration failed after restore: {exc}. "
            "The backup may be from an incompatible older version. "
            "Pull a newer image and retry."
        )
    finally:
        conn.close()


def _is_restore_workdir(name: str, skip_names: set[str]) -> bool:
    """True for this attempt's work dirs and for any prior attempt's leftovers.

    Matching only ``skip_names`` (this attempt's two exact names) let a
    ``.restore-rollback-<older-ts>/`` orphaned by a previous failed restore be
    treated as ordinary content: swept into the current attempt's rollback dir
    and then ``rmtree``'d on success, destroying the last copy of the operator's
    pre-restore state.  Match the prefixes instead.
    """
    return name in skip_names or name.startswith(RESTORE_WORKDIR_PREFIXES)


def _attempt_rollback(base: Path, rollback: Path) -> None:
    """Best-effort reversal of a partial swap.

    The work dirs live under ``base/data`` (BASE itself may be read-only), so
    ``rollback`` is a child of one of the very directories this function
    clears.  Without the ``_is_restore_workdir`` guard below the clearing loop
    deletes the rollback tree it is about to read from: ``rb.iterdir()`` then
    raises ``FileNotFoundError`` and ``base/data`` is left empty -- the restored
    copy removed and the original destroyed.  Skip the work dirs.
    """
    if not rollback.exists():
        return
    for dirname in _STATE_DIRS:
        rb = rollback / dirname
        if not rb.exists():
            continue
        target = base / dirname
        if target.is_dir():
            for child in target.iterdir():
                if _is_restore_workdir(child.name, set()):
                    continue
                try:
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        child.unlink(missing_ok=True)
                except OSError:
                    pass
        else:
            target.mkdir(parents=True, exist_ok=True)
        for child in rb.iterdir():
            try:
                shutil.move(str(child), str(target / child.name))
            except OSError:
                pass

    # Remove the rollback tree only when every file made it back.  If anything
    # remains it is the last copy of that file, so leave it on disk for the
    # operator rather than deleting it.
    if not any(p.is_file() for p in rollback.rglob("*")):
        _cleanup(rollback)


def _refuse(staging: Path, error: str) -> RestoreResult:
    """Fail before the swap: nothing outside ``staging`` has been touched yet."""
    _cleanup(staging)
    return RestoreResult(success=False, error=error)


def _cleanup(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
