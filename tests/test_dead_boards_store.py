"""#1473: the ``dead_boards`` store, the only SQL for the table."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from findajob.fetchers import dead_boards_store as store
from tests.conftest import init_test_db

T0 = "2026-12-09 00:00:00"
T1 = "2026-12-10 00:00:00"


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "pipeline.db"
    init_test_db(path)
    c = sqlite3.connect(str(path))
    try:
        yield c
    finally:
        c.close()


def _row(conn: sqlite3.Connection, address: str) -> store.DeadBoard:
    (found,) = [r for r in store.all_rows(conn) if r.address == address]
    return found


def test_store_now_is_naive_utc() -> None:
    assert store.store_now(datetime(2026, 12, 9, 7, 8, 9, tzinfo=UTC)) == "2026-12-09 07:08:09"
    assert len(store.store_now()) == len(T0)


def test_record_dead_inserts_then_touches_last_dead_at_and_company(conn: sqlite3.Connection) -> None:
    store.record_dead(conn, "https://jobs.lever.co/acme", "lever", "Acme", T0)
    first = _row(conn, "https://jobs.lever.co/acme")
    assert first.first_dead_at == first.last_dead_at == T0
    assert first.company == "Acme"
    assert first.resolve_outcome is None

    # The operator corrected the line's comment: the row follows the current line (ruling R5).
    store.record_dead(conn, "https://jobs.lever.co/acme", "lever", "Acme Bank", T1)
    second = _row(conn, "https://jobs.lever.co/acme")
    assert second == store.DeadBoard(
        address="https://jobs.lever.co/acme",
        kind="lever",
        company="Acme Bank",
        first_dead_at=T0,
        last_dead_at=T1,
        last_resolve_at=None,
        resolve_outcome=None,
        alerted_at=None,
        repaired_to=None,
        repaired_at=None,
    )


def test_record_dead_keeps_a_repaired_rows_company(conn: sqlite3.Connection) -> None:
    """A repaired row waits for its NOTE, which names the company recorded with the move."""
    addr = "https://jobs.lever.co/acme"
    store.record_dead(conn, addr, "lever", None, T0)
    store.mark_repaired(conn, addr, "https://jobs.ashbyhq.com/acme", "Acme Robotics", T0)
    store.record_dead(conn, addr, "lever", None, T1)
    row = _row(conn, addr)
    assert (row.company, row.last_dead_at) == ("Acme Robotics", T1)


def test_record_dead_keeps_resolve_state_on_a_repeat(conn: sqlite3.Connection) -> None:
    addr = "https://jobs.lever.co/acme"
    store.record_dead(conn, addr, "lever", "Acme", T0)
    store.set_resolved(conn, addr, "none_found", T0)
    store.record_dead(conn, addr, "lever", "Acme", T1)
    row = _row(conn, addr)
    assert (row.resolve_outcome, row.last_resolve_at, row.last_dead_at) == ("none_found", T0, T1)


@pytest.mark.parametrize("kind", ["workday", "gem"])
def test_workday_and_gem_rows_start_unsupported(conn: sqlite3.Connection, kind: str) -> None:
    store.record_dead(conn, f"https://example.com/{kind}", kind, None, T0)
    assert _row(conn, f"https://example.com/{kind}").resolve_outcome == "unsupported"


def test_constants() -> None:
    assert store.RESOLVABLE_KINDS == frozenset({"greenhouse", "lever", "ashby"})
    assert store.ALERTABLE_OUTCOMES == ("none_found", "unverified", "ambiguous", "unsupported")


def test_all_rows_ordered_by_address(conn: sqlite3.Connection) -> None:
    for a in ("https://b.example/x", "https://a.example/x", "https://c.example/x"):
        store.record_dead(conn, a, "lever", None, T0)
    assert [r.address for r in store.all_rows(conn)] == [
        "https://a.example/x",
        "https://b.example/x",
        "https://c.example/x",
    ]


def test_prune_deletes_answered_and_unlisted_but_keeps_waiting_repairs(conn: sqlite3.Connection) -> None:
    for a in ("A", "B", "C", "D"):
        store.record_dead(conn, a, "lever", None, T0)
    store.mark_repaired(conn, "D", "https://jobs.lever.co/new", "Acme", T1)
    store.prune(conn, answered={"A"}, listed={"A", "C"})
    assert [r.address for r in store.all_rows(conn)] == ["C", "D"]
    assert conn.in_transaction is False


def test_prune_never_deletes_a_repaired_row_even_when_answered(conn: sqlite3.Connection) -> None:
    store.record_dead(conn, "D", "lever", None, T0)
    store.mark_repaired(conn, "D", "https://jobs.lever.co/new", "Acme", T1)
    store.prune(conn, answered={"D"}, listed=set())
    assert [r.address for r in store.all_rows(conn)] == ["D"]


def test_pick_to_resolve_untried_first_then_oldest(conn: sqlite3.Connection) -> None:
    store.record_dead(conn, "https://jobs.lever.co/untried-b", "lever", None, "2026-11-02 00:00:00")
    store.record_dead(conn, "https://jobs.lever.co/untried-a", "lever", None, "2026-11-01 00:00:00")
    # Found dead before, but not by this run: never picked, though it was never tried (#1535).
    store.record_dead(conn, "https://jobs.lever.co/not-this-run", "lever", None, "2026-09-01 00:00:00")
    for day in (4, 2, 1, 3):
        addr = f"https://jobs.lever.co/tried-0{day}"
        store.record_dead(conn, addr, "lever", None, "2026-10-01 00:00:00")
        store.touch_resolved(conn, addr, f"2026-12-0{day} 00:00:00")
    store.record_dead(conn, "https://acme.wd1.myworkdayjobs.com/x", "workday", None, T0)
    store.record_dead(conn, "https://jobs.lever.co/repaired", "lever", None, T0)
    store.mark_repaired(conn, "https://jobs.lever.co/repaired", "https://jobs.lever.co/new", "Acme", T1)

    for r in store.all_rows(conn):
        if not r.address.endswith("not-this-run"):
            store.record_dead(conn, r.address, r.kind, r.company, T1)

    picked = [r.address for r in store.pick_to_resolve(conn, T1)]
    assert picked == [
        "https://jobs.lever.co/untried-a",
        "https://jobs.lever.co/untried-b",
        "https://jobs.lever.co/tried-01",
        "https://jobs.lever.co/tried-02",
        "https://jobs.lever.co/tried-03",
    ]
    assert len(store.pick_to_resolve(conn, T1, limit=2)) == 2
    assert store.pick_to_resolve(conn, "2026-12-11 00:00:00") == []


@pytest.mark.parametrize(
    ("last_dead_at", "fresh"),
    [
        ("2026-12-08 12:00:00", True),  # exactly two days
        ("2026-12-08 11:59:59", False),
        ("2026-12-10 11:00:00", True),
        ("", False),
        ("2026-12-10T11:00:00+00:00", False),  # not a store string
    ],
)
def test_recently_confirmed_is_two_days(conn: sqlite3.Connection, last_dead_at: str, fresh: bool) -> None:
    store.record_dead(conn, "A", "lever", None, last_dead_at)
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    assert store.CONFIRMED_WITHIN == timedelta(days=2)
    assert store.recently_confirmed(_row(conn, "A"), now) is fresh


def test_set_resolved_and_touch_resolved(conn: sqlite3.Connection) -> None:
    store.record_dead(conn, "A", "lever", None, T0)
    store.touch_resolved(conn, "A", T1)
    row = _row(conn, "A")
    assert (row.last_resolve_at, row.resolve_outcome) == (T1, None)
    store.set_resolved(conn, "A", "ambiguous", T0)
    row = _row(conn, "A")
    assert (row.last_resolve_at, row.resolve_outcome) == (T0, "ambiguous")


def test_mark_repaired_sets_the_three_columns(conn: sqlite3.Connection) -> None:
    store.record_dead(conn, "A", "lever", None, T0)
    store.mark_repaired(conn, "A", "https://jobs.lever.co/new", "Acme", T1)
    row = _row(conn, "A")
    assert (row.repaired_to, row.repaired_at, row.company) == ("https://jobs.lever.co/new", T1, "Acme")


def test_mark_alerted_only_touches_unalerted_unrepaired_rows(conn: sqlite3.Connection) -> None:
    for a in ("fresh", "already", "repaired", "other"):
        store.record_dead(conn, a, "lever", None, T0)
    store.mark_alerted(conn, ["already"], T0)
    store.mark_repaired(conn, "repaired", "https://jobs.lever.co/new", "Acme", T0)
    store.mark_alerted(conn, ["fresh", "already", "repaired"], T1)
    assert _row(conn, "fresh").alerted_at == T1
    assert _row(conn, "already").alerted_at == T0
    assert _row(conn, "repaired").alerted_at is None
    assert _row(conn, "other").alerted_at is None
    store.mark_alerted(conn, [], T1)


def test_delete_repaired_needs_matching_repaired_to(conn: sqlite3.Connection) -> None:
    store.record_dead(conn, "A", "lever", None, T0)
    store.record_dead(conn, "B", "lever", None, T0)
    store.mark_repaired(conn, "A", "https://jobs.lever.co/new-a", "Acme", T1)
    store.mark_repaired(conn, "B", "https://jobs.lever.co/new-b", "Widget Co", T1)
    store.delete_repaired(conn, [("A", "https://jobs.lever.co/WRONG")])
    assert [r.address for r in store.all_rows(conn)] == ["A", "B"]
    store.delete_repaired(conn, [("A", "https://jobs.lever.co/new-a"), ("B", "https://jobs.lever.co/WRONG")])
    assert [r.address for r in store.all_rows(conn)] == ["B"]


def test_every_writer_commits(conn: sqlite3.Connection) -> None:
    store.record_dead(conn, "A", "lever", None, T0)
    assert conn.in_transaction is False
    store.set_resolved(conn, "A", "none_found", T0)
    assert conn.in_transaction is False
    store.touch_resolved(conn, "A", T1)
    assert conn.in_transaction is False
    store.mark_alerted(conn, ["A"], T1)
    assert conn.in_transaction is False
    store.mark_repaired(conn, "A", "https://jobs.lever.co/new", "Acme", T1)
    assert conn.in_transaction is False
    store.delete_repaired(conn, [("A", "https://jobs.lever.co/new")])
    assert conn.in_transaction is False
    store.record_dead(conn, "B", "lever", None, T0)
    store.prune(conn, answered=set(), listed={"B"})
    assert conn.in_transaction is False
    # readers do not leave a transaction open either
    store.all_rows(conn)
    store.pick_to_resolve(conn, T0)
    assert conn.in_transaction is False
