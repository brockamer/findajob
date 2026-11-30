"""Atomic, owner-only writes for files that hold secrets (``data/.env``, ``config/gmail.json``).

Every writer of a secret-bearing file goes through :func:`write_private`, and every
``data/.env`` read-modify-write goes through :func:`set_vars`. The rules they enforce:

- **Owner-only from the first byte.** The temp file comes from :func:`tempfile.mkstemp`,
  which creates it 0600 regardless of the process umask, and ``os.replace`` carries that
  mode onto the destination. A secret is never on disk at the umask mode (0644 in the
  image), not even briefly. :func:`write_private` always leaves the file 0600.
- **set_vars keeps group read, capped at 0640.** When it replaces an existing file that
  grants its group read, the result is 0640 with the same group, so a group that Docker
  Compose reads ``data/.env`` through keeps working after an in-app save, and a
  world-readable file is narrowed. Any other existing file, and a new one, is 0600. If
  the group cannot be set, or the old file carries a POSIX ACL, the file is 0600 and one
  ``env_file_group_not_kept`` event is logged.
- **Atomic.** Readers see the old file or the new one, never a partial write. A failure
  removes the temp file and leaves the destination untouched.
- **One line per value.** A value that contains a line break would inject a second
  ``KEY=value`` line, so :func:`set_vars` rejects it before touching the file.
- **Exact keys.** A line is replaced only when it defines the key, parsed the way
  :func:`findajob.paths.load_env` parses it. Comments that mention a key are left alone.
"""

from __future__ import annotations

import errno
import os
import re
import stat
import tempfile
from collections.abc import Mapping
from pathlib import Path

from findajob.audit import log_event

# The mode set_vars gives an env file whose old copy granted its group read: owner
# read-write, group read. Compose can read data/.env through a shared group (#1393);
# nothing wider survives a save, and the owner (the app, after the rename) can always
# read and write its own file.
_KEPT_GROUP_MODE = 0o640

_NO_ACL_ERRNOS = frozenset({errno.ENODATA, errno.ENOTSUP, errno.EOPNOTSUPP})

_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# State-relative paths of every file that holds a credential: API keys and the Basic
# Auth pair (data/.env), the Gmail app password (config/gmail.json). The web backup
# leaves them out, and restore keeps the target's own copies when a tarball has none.
# gmail_token.json, gsheets_creds.json and ntfy_topic.txt are no longer written, but
# an older state directory can still hold them (ntfy reads the topic file first).
SECRET_STATE_FILES = (
    "data/.env",
    "config/gmail.json",
    "config/gmail_token.json",
    "config/gsheets_creds.json",
    "config/ntfy_topic.txt",
)

# Every character str.splitlines() splits on, plus NUL. The readers of data/.env
# split lines with both ``for line in f`` (\n only) and ``.splitlines()`` (all of
# these), so any one of them can end a value early and start an injected line.
_FORBIDDEN_CHARS = frozenset("\n\r\v\f\x1c\x1d\x1e\x85  \x00")


def write_private(path: Path | str, content: str | bytes) -> None:
    """Atomically replace ``path`` with ``content``, mode 0600 throughout."""
    _write_atomic(Path(path), content, keep=None)


def _write_atomic(dest: Path, content: str | bytes, *, keep: os.stat_result | None) -> None:
    """Stage ``content`` in a 0600 temp file and rename it onto ``dest``.

    With ``keep`` (the stat of the file being replaced), when that file grants its group
    read, the staged file gets the same group and then mode 0640, before the rename. The
    group is set first, while the file is still 0600, so the secret is never readable by
    a group that could not read the old file. The result stays 0600, and one event names
    the path after the rename, when the group cannot be set or the old file carries a
    POSIX ACL (its group bits are then the ACL mask, not the group's own permission).
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8") if isinstance(content, str) else content
    fd, tmp_name = tempfile.mkstemp(prefix=dest.name + ".", suffix=".tmp", dir=str(dest.parent))
    not_kept: dict[str, object] | None = None
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
            if keep is not None:
                not_kept = _apply_kept_mode(fh.fileno(), dest, keep)
        os.replace(tmp_name, dest)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    if not_kept is not None:
        # The save has succeeded; a logging failure must not turn it into an error.
        try:
            log_event("env_file_group_not_kept", path=str(dest), **not_kept)
        except OSError:
            pass


def _has_posix_acl(target: Path | int) -> bool:
    """True when ``target`` (a path or an open fd) carries an access ACL, or the check fails.

    Only "no such attribute" and "no xattr support" mean no ACL; any other error is
    treated as an ACL, so the caller falls back to 0600.
    """
    getxattr = getattr(os, "getxattr", None)
    if getxattr is None:
        return False
    try:
        getxattr(target, "system.posix_acl_access")
    except OSError as exc:
        return exc.errno not in _NO_ACL_ERRNOS
    return True


def _apply_kept_mode(fd: int, dest: Path, keep: os.stat_result) -> dict[str, object] | None:
    """Give the staged file the kept group and mode; return event fields when it stays 0600."""
    if not stat.S_IMODE(keep.st_mode) & stat.S_IRGRP:
        return None
    # The old file's ACL makes its group bits the ACL mask; the temp file's own ACL
    # (inherited from a default ACL on the directory) would let fchmod widen the mask.
    if _has_posix_acl(dest) or _has_posix_acl(fd):
        return {"gid": keep.st_gid, "reason": "acl"}
    try:
        os.fchown(fd, -1, keep.st_gid)
    except OSError as exc:
        return {"gid": keep.st_gid, "reason": "chown", "errno": exc.errno}
    os.fchmod(fd, _KEPT_GROUP_MODE)
    return None


def check_value(key: str, value: str) -> None:
    """Raise ValueError unless ``key=value`` is exactly one well-formed env line."""
    if not _KEY_RE.fullmatch(key):
        raise ValueError(f"invalid env var name: {key!r}")
    if any(ch in _FORBIDDEN_CHARS for ch in value):
        raise ValueError(f"value for {key} must not contain line breaks or NUL characters")


def _line_key(line: str) -> str | None:
    """The key a line defines, or None for blanks and comments (mirrors paths.load_env)."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return None
    return stripped.partition("=")[0].strip()


def set_vars(path: Path | str, updates: Mapping[str, str | None]) -> None:
    """Set (or, for a ``None`` value, remove) keys in an env file, atomically.

    A new file is 0600. An existing file that grants its group read stays readable by that
    group at 0640; any other existing file is 0600.

    Other lines, comments and blank lines are kept as they are. An existing
    definition is replaced in place; a later duplicate of it is dropped. A key the
    file does not define yet is appended. All values are validated before the file
    is read, so a rejected value leaves the file untouched.
    """
    for key, value in updates.items():
        check_value(key, value or "")

    env_path = Path(path)
    lines: list[str] = []
    keep: os.stat_result | None = None
    if env_path.is_file():
        keep = env_path.stat()
        text = env_path.read_text(encoding="utf-8")
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()

    out: list[str] = []
    written: set[str] = set()
    for line in lines:
        line_key = _line_key(line)
        if line_key is None or line_key not in updates:
            out.append(line)
            continue
        new_value = updates[line_key]
        if new_value is not None and line_key not in written:
            out.append(f"{line_key}={new_value}")
        written.add(line_key)
    for key, value in updates.items():
        if value is not None and key not in written:
            out.append(f"{key}={value}")

    _write_atomic(env_path, "".join(line + "\n" for line in out), keep=keep)
