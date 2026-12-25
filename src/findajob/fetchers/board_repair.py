"""The triage step that moves a dead company job board line to its new address (#1473).

``repair_dead_boards`` runs once per triage run, after the fetch loop:

1. It reads this run's fetch outcomes from ``pipeline.jsonl`` (``board_health.run_outcomes``).
2. It keeps the ``dead_boards`` table current: a row per dead board's first ``feed_urls.txt``
   line, and no row for a board that answered or an address that is no longer a board's first
   line (a repaired row waits for the health check). The company a resolve checks and a move
   records is the line's stated company now, never the one stored with the row.
3. It resolves at most ``MAX_RESOLVES_PER_RUN`` Greenhouse, Lever or Ashby rows that this run found
   dead, with ``board_resolver.resolve``. An older row waits until a run finds its board dead again
   (#1535). No write transaction is open during those network calls.
4. For a ``repaired`` outcome it rewrites exactly one line under the ``feed_urls.txt`` sidecar
   lock: it re-reads the file, replaces the line (keeping its own line ending and the file mode),
   writes a temp file and ``os.replace``s it. The lock is never held across a network call.
5. It records the change in ``config_changes`` with ``diff_summary`` set to the JSON
   ``{"old": <address>, "new": <url>}``, which ``undone_targets`` reads back: when the operator
   puts the old board back, in any spelling of its address, findajob never makes the same move again.

It never raises: each failure logs ``board_repair_failed`` with a ``phase`` and triage goes on.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Final, Literal

from findajob.audit import log_event
from findajob.fetchers import dead_boards_store as store
from findajob.fetchers.board_health import (
    BoardRef,
    FeedLine,
    events_since,
    feed_urls_lock,
    feed_urls_path,
    first_lines,
    parse_feed_lines,
    run_outcomes,
)
from findajob.fetchers.board_resolver import Resolution, resolve
from findajob.metrics.config_changes import record_lever

#: Dead boards resolved per triage run.
MAX_RESOLVES_PER_RUN: Final = 5

#: ``config_changes.changed_by`` for a repair.
REPAIRED_BY: Final = "board_repair"

_LEVER: Final = "feed_urls"
# Its own temp name, so it cannot interleave with another writer of the file.
_TMP_SUFFIX: Final = ".txt.repair.tmp"

_RewriteStatus = Literal["written", "gone", "failed"]


def _fail(phase: str, exc: BaseException) -> None:
    """Log ``board_repair_failed``; a failing log must not stop triage either."""
    try:
        log_event("board_repair_failed", phase=phase, error_type=type(exc).__name__, error=str(exc)[:500])
    except Exception:  # noqa: BLE001 - the repair step never raises into triage
        pass


def _rollback(conn: sqlite3.Connection) -> None:
    """End a failed write's implicit transaction, so none is open into the next network call."""
    try:
        conn.rollback()
    except Exception:  # noqa: BLE001 - the repair step never raises into triage
        pass


def _db_failed(conn: sqlite3.Connection, phase: str, exc: BaseException) -> None:
    _rollback(conn)
    _fail(phase, exc)


def _touch(conn: sqlite3.Connection, address: str) -> None:
    """Record that this board had its try, so it gives up its slot to the oldest try next run."""
    try:
        store.touch_resolved(conn, address, store.store_now())
    except Exception as exc:  # noqa: BLE001
        _db_failed(conn, "update", exc)


def _read_lines(path: Path) -> list[str]:
    """The file's lines with their own endings (``newline=""`` keeps CRLF as it is)."""
    with open(path, encoding="utf-8", newline="") as f:
        return f.read().splitlines(keepends=True)


def _board_key(board: BoardRef) -> tuple[str, str, str | None]:
    return board.kind, board.slug.lower(), board.site


def undone_targets(conn: sqlite3.Connection, board: BoardRef) -> frozenset[tuple[str, str]]:
    """The ``(kind, lowercased slug)`` of every earlier repair *from* ``board``.

    Reads the ``board_repair`` rows of the ``feed_urls`` lever and decodes their ``diff_summary``
    JSON ``{"old": address, "new": url}``. Both are mapped to boards with the feed-line parser, and
    a row counts when its old board is ``board`` (kind, slug in any case, site): an undo typed with
    a trailing slash, ``http://`` or another case is still the same board. A row whose
    ``diff_summary`` is missing or is not that JSON is skipped. The summary text is never parsed.
    """
    rows = conn.execute(
        "SELECT diff_summary FROM config_changes WHERE lever = ? AND changed_by = ? ORDER BY id",
        (_LEVER, REPAIRED_BY),
    ).fetchall()
    key = _board_key(board)
    found: set[tuple[str, str]] = set()
    for (raw,) in rows:
        if not isinstance(raw, str):
            continue
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if not isinstance(data, dict) or set(data) != {"old", "new"}:
            continue
        old, new = data["old"], data["new"]
        if not isinstance(old, str) or not isinstance(new, str):
            continue
        if not any(_board_key(fl.board) == key for fl in parse_feed_lines([old])):
            continue
        for fl in parse_feed_lines([new]):
            found.add((fl.board.kind, fl.board.slug.lower()))
    return frozenset(found)


def _new_line(raw: str, url: str, comment: str | None) -> str:
    """``<url>  # <comment>`` with ``raw``'s own line ending (none for a last line without one)."""
    body = raw.splitlines()[0] if raw else ""
    ending = raw[len(body) :]
    return (f"{url}  # {comment}" if comment else url) + ending


def _rewrite(
    path: Path,
    address: str,
    dead: BoardRef,
    company: str | None,
    new: BoardRef,
    url: str,
    name: str | None,
) -> _RewriteStatus:
    """Under the lock: re-read, rewrite the dead line to ``url``, write atomically.

    ``gone`` when no line with ``address`` maps to ``dead`` any more, or when that line's stated
    company is no longer ``company``, the name the resolver verified (an edit during the resolve).
    ``failed`` when the lock, the re-read or the write failed.
    """
    try:
        lock = feed_urls_lock(path)
        lock.__enter__()
    except OSError as exc:
        _fail("lock", exc)
        return "failed"
    try:
        # Re-read after the resolve (network calls): a save made meanwhile must not be lost.
        try:
            lines = _read_lines(path)
        except FileNotFoundError:
            return "gone"
        except (OSError, UnicodeDecodeError) as exc:
            _fail("read_feeds", exc)
            return "failed"
        parsed = parse_feed_lines(lines)
        target = next((fl for fl in parsed if fl.address == address and fl.board == dead), None)
        if target is None or target.company != company:
            return "gone"
        new_key = (new.kind, new.slug.lower())
        already_listed = any(
            (fl.board.kind, fl.board.slug.lower()) == new_key for fl in parsed if fl.index != target.index
        )
        # The adapters read only the first line per board, so later lines for the dead board go too.
        drop = {fl.index for fl in parsed if fl.board == dead and fl.index > target.index}
        if already_listed:
            drop.add(target.index)
        out: list[str] = []
        for index, raw in enumerate(lines):
            if index in drop:
                continue
            if index == target.index:
                out.append(_new_line(raw, url, target.comment or name))
            else:
                out.append(raw)

        tmp = path.with_suffix(_TMP_SUFFIX)
        replaced = False
        try:
            st = os.stat(path)
            with open(tmp, "w", encoding="utf-8", newline="") as f:
                f.write("".join(out))
            shutil.copymode(path, tmp)
            try:
                # Keep the owner too. Best effort: only root may give a file away.
                os.chown(tmp, st.st_uid, st.st_gid)
            except OSError:
                pass
            os.replace(tmp, path)
            replaced = True
        except OSError as exc:
            _fail("write", exc)
            return "failed"
        finally:
            # Any failure, not only OSError (a name that cannot be encoded), leaves no temp file.
            if not replaced:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
        return "written"
    finally:
        lock.__exit__(None, None, None)


def _record(conn: sqlite3.Connection, path: Path, row: store.DeadBoard, new: str, company: str) -> tuple[str, str]:
    """After a write, outside the lock: the ``config_changes`` row, the event and the store row."""
    old = row.address
    try:
        record_lever(
            conn,
            _LEVER,
            changed_by=REPAIRED_BY,
            change_summary=f"Moved {company}'s job board from {old} to {new}",
            base=path.parent.parent,
            diff_summary=json.dumps({"old": old, "new": new}),
        )
    except Exception as exc:  # noqa: BLE001 - the file already changed: still report it below
        _db_failed(conn, "record", exc)
    try:
        log_event("board_repaired", old=old, new=new, company=company)
    except Exception:  # noqa: BLE001 - a full disk must not stop the repair
        pass
    try:
        store.mark_repaired(conn, old, new, company, store.store_now())
    except Exception as exc:  # noqa: BLE001
        _db_failed(conn, "update", exc)
    return old, new


def _resolve_one(
    conn: sqlite3.Connection,
    path: Path,
    row: store.DeadBoard,
    line: FeedLine,
    resolver: Callable[..., Resolution],
) -> tuple[str, str] | None:
    """Resolve one row and apply a verified move.

    The name checked and recorded is the line's stated company NOW (``line`` is this run's parse),
    never the one stored when the row was first inserted: an operator may have corrected it (R5).
    """
    board = line.board
    try:
        exclude = undone_targets(conn, board)
    except Exception as exc:  # noqa: BLE001 - without it a resolve could repeat an undone move
        _db_failed(conn, "read_changes", exc)
        _touch(conn, row.address)
        return None
    try:
        res = resolver(line.company, board.kind, board.slug, exclude=exclude)
    except Exception as exc:  # noqa: BLE001 - one board's failure must not stop the others
        _fail("resolve", exc)
        _touch(conn, row.address)
        return None
    if res.outcome != "repaired" or res.kind is None or res.slug is None or res.url is None:
        # A "repaired" result without its address can only be a resolver bug: retry it later.
        outcome = res.outcome if res.outcome != "repaired" else "unreachable"
        try:
            store.set_resolved(conn, row.address, outcome, store.store_now())
        except Exception as exc:  # noqa: BLE001
            _db_failed(conn, "update", exc)
        return None
    try:
        status = _rewrite(path, row.address, board, line.company, BoardRef(res.kind, res.slug), res.url, res.name)
    except Exception as exc:  # noqa: BLE001 - e.g. a provider name the encoder refused
        _fail("write", exc)
        status = "failed"
    if status == "failed":
        # A rewrite that keeps failing (a read-only config dir) must not wait silently forever:
        # as ``unreachable`` it is retried, and alerted once the board has been dead 7 days (R4).
        try:
            store.set_resolved(conn, row.address, "unreachable", store.store_now())
        except Exception as exc:  # noqa: BLE001
            _db_failed(conn, "update", exc)
        return None
    if status != "written":
        _touch(conn, row.address)
        return None
    return _record(conn, path, row, res.url, line.company or res.name or res.slug)


def _repair(
    conn: sqlite3.Connection,
    run_started_at: str,
    base: Path | None,
    resolver: Callable[..., Resolution],
    log_path: str | None,
) -> list[tuple[str, str]]:
    try:
        dead, answered = run_outcomes(events_since(run_started_at, log_path))
    except Exception as exc:  # noqa: BLE001
        _fail("read_log", exc)
        return []

    path = feed_urls_path(base)
    try:
        lines = _read_lines(path)
    except FileNotFoundError:
        lines = []  # no file: every unrepaired row is cleared below
    except (OSError, UnicodeDecodeError) as exc:
        _fail("read_feeds", exc)
        return []

    first = first_lines(parse_feed_lines(lines))
    try:
        now = store.store_now()
        for board in sorted(dead, key=lambda b: (b.kind, b.slug, b.site or "")):
            line = first.get(board)
            if line is None:
                continue  # an adapter read a line this parser skips: nothing to rewrite
            store.record_dead(conn, line.address, board.kind, line.company, now)
        answered_addresses = {first[b].address for b in answered if b in first}
        # Rows exist only for a board's first line: a row whose address is no longer one goes.
        first_addresses = {line.address for line in first.values()}
        store.prune(conn, answered=answered_addresses, listed=first_addresses)
        picked = store.pick_to_resolve(conn, now, MAX_RESOLVES_PER_RUN)
    except Exception as exc:  # noqa: BLE001
        _db_failed(conn, "update", exc)
        return []

    by_address = {line.address: line for line in first.values()}
    written: list[tuple[str, str]] = []
    for row in picked:
        line = by_address.get(row.address)
        if line is None:
            continue
        try:
            pair = _resolve_one(conn, path, row, line, resolver)
        except Exception as exc:  # noqa: BLE001 - one board's unexpected failure: go on with the next board
            _db_failed(conn, "unexpected", exc)
            _touch(conn, row.address)
            continue
        if pair is not None:
            written.append(pair)
    return written


def repair_dead_boards(
    conn: sqlite3.Connection,
    run_started_at: str,
    *,
    base: Path | None = None,
    resolver: Callable[..., Resolution] = resolve,
    log_path: str | None = None,
) -> list[tuple[str, str]]:
    """Repair this run's dead job board lines; return the ``(old_address, new_url)`` pairs written.

    ``run_started_at`` is the run's start in ``log_event``'s ``ts`` format. ``base`` defaults to
    ``findajob.paths.BASE`` and ``log_path`` to ``audit.LOG_PATH``, both read at call time.
    ``resolver`` is called as ``resolver(company, kind, slug, exclude=...)``. Never raises.
    """
    try:
        return _repair(conn, run_started_at, base, resolver, log_path)
    except Exception as exc:  # noqa: BLE001 - the repair step never raises into triage
        _db_failed(conn, "unexpected", exc)
        return []
