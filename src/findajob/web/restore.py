"""#841: Core restore logic — tarball validation, extraction, atomic swap.

Restore flow:
1. Validate: tarball has ``state/`` top-level, contains ``data/pipeline.db``
   and ``data/.onboarding-complete``.
2. Extract to a staging directory under BASE with path-traversal protection.
3. Atomic swap: rename existing state dirs to a rollback dir, move staging
   dirs into place.
4. Keep the target's own secrets files that the tarball does not supply, and fix
   permissions on secrets files.
5. Write the onboarding sentinel.

On failure mid-swap, the rollback dir allows recovery.
"""

from __future__ import annotations

import shutil
import stat
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from findajob.env_file import SECRET_STATE_FILES, write_private

MAX_UPLOAD_BYTES = 512 * 1024 * 1024  # 512 MB

# Bounds on what one archive may unpack to.  A gzip stream can expand far past
# its own size, so the upload cap alone does not bound disk use or the member
# list tarfile keeps in memory.  Both limits sit well above anything
# backup.py produces from a working instance.
MAX_EXTRACTED_BYTES = 8 * 1024 * 1024 * 1024  # 8 GiB, sum of regular-file sizes
MAX_MEMBERS = 200_000
# Secrets files are small .env-style files; they are read into memory whole.
_MAX_SECRET_FILE_BYTES = 1024 * 1024  # 1 MiB
_COPY_CHUNK_BYTES = 1024 * 1024

_TARBALL_PREFIX = "state/"

_REQUIRED_ENTRIES = frozenset(
    {
        "state/data/pipeline.db",
        "state/data/.onboarding-complete",
    }
)

_STATE_DIRS = ("data", "config", "candidate_context", "companies", "logs")

_SECRETS_FILES = SECRET_STATE_FILES
_STAGING_PREFIX = ".restore-staging-"
_ROLLBACK_PREFIX = ".restore-rollback-"


@dataclass(frozen=True)
class RestoreResult:
    success: bool
    error: str | None = None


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

    names: set[str] = set()
    extracted = 0
    try:
        with tarfile.open(fileobj=fileobj, mode="r:gz") as tar:
            # Iterate rather than getmembers(): the member count is checked as
            # each header is read, before the list can grow without bound.
            for count, member in enumerate(tar, start=1):
                if count > MAX_MEMBERS:
                    return f"Archive has more than {MAX_MEMBERS:,} entries."
                names.add(member.name)
                if member.isfile():
                    extracted += member.size
                    if extracted > MAX_EXTRACTED_BYTES:
                        return _too_large_unpacked()
    except (tarfile.TarError, EOFError, OSError):
        return "Not a valid gzipped tar archive."
    finally:
        fileobj.seek(0)

    if not any(n.startswith(_TARBALL_PREFIX) or n == "state" for n in names):
        return "Tarball must have a top-level state/ directory."

    missing = []
    for req in _REQUIRED_ENTRIES:
        if req not in names:
            missing.append(req.removeprefix(_TARBALL_PREFIX))
    if missing:
        return f"Tarball is missing required files: {', '.join(sorted(missing))}"

    return None


def _too_large_unpacked() -> str:
    return f"Archive unpacks to more than {MAX_EXTRACTED_BYTES // (1024 * 1024 * 1024)} GB."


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

    try:
        staging.mkdir(parents=True, exist_ok=True)

        fileobj.seek(0)
        extracted = 0
        with tarfile.open(fileobj=fileobj, mode="r:gz") as tar:
            for count, member in enumerate(tar, start=1):
                if count > MAX_MEMBERS:
                    return _refuse(staging, f"Archive has more than {MAX_MEMBERS:,} entries.")
                if not member.name.startswith(_TARBALL_PREFIX) and member.name != "state":
                    continue

                stripped = member.name.removeprefix(_TARBALL_PREFIX)
                if not stripped:
                    continue

                # findajob backups never contain symlinks or hardlinks
                # (backup.py only ever tars regular files and directories), so
                # any link member is anomalous. Reject the whole restore rather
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

                if not _is_path_safe(stripped, staging):
                    return _refuse(staging, f"Unsafe path in tarball: {member.name}")

                if member.isdir():
                    (staging / stripped).mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    # tarfile reads exactly member.size bytes for a member, so
                    # checking the declared size bounds what is written.
                    extracted += member.size
                    if extracted > MAX_EXTRACTED_BYTES:
                        return _refuse(staging, _too_large_unpacked())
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

        rollback.mkdir(parents=True, exist_ok=True)

        skip_names = {staging.name, rollback.name}

        for dirname in _STATE_DIRS:
            staged = staging / dirname
            if not staged.exists():
                continue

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

        for secret_rel in _SECRETS_FILES:
            secret_path = base / secret_rel
            if secret_path.is_file():
                secret_path.chmod(stat.S_IRUSR | stat.S_IWUSR)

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

        return RestoreResult(success=True)

    except Exception as exc:
        _attempt_rollback(base, rollback)
        _cleanup(staging)
        return RestoreResult(success=False, error=str(exc))


def _run_schema_migration(db_path: Path) -> str | None:
    """Run pending schema migrations on the restored DB. Returns error or None."""
    from findajob.db import connect as db_connect
    from findajob.db.migrate import apply_pending
    from findajob.onboarding.session_store import clear_stored_keys

    conn = db_connect(db_path)
    try:
        apply_pending(conn)
        # An older backup's DB carries the source instance's API keys.
        clear_stored_keys(conn)
        return None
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
    return name in skip_names or name.startswith((_STAGING_PREFIX, _ROLLBACK_PREFIX))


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
