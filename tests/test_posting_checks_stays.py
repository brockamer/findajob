"""A row's stay on a board restarts after an absence, so a return never dilutes the guard (#1485)."""

from __future__ import annotations

import sqlite3

import pytest

from tests.test_posting_checks import add_job, at, conn, load, marks, report, run, stamp

__all__ = ["conn"]

UNTOUCHED = (False, False)
CLOSED = (True, True)


def _jobs(conn: sqlite3.Connection, prefix: str, count: int) -> list[str]:
    ids = [f"{prefix}{n}" for n in range(count)]
    for job_id in ids:
        add_job(conn, job_id)
    return ids


def _all_marks(conn: sqlite3.Connection, ids: list[str]) -> list[tuple[bool, bool]]:
    return [marks(conn, job_id) for job_id in ids]


def _stay(conn: sqlite3.Connection, job_id: str) -> str:
    row = load(conn, job_id)
    assert row is not None
    return row.first_seen_at


def test_closed_rows_that_return_do_not_prop_up_a_stale_list(conn: sqlite3.Connection) -> None:
    old, open_now = _jobs(conn, "x", 6), _jobs(conn, "a", 6)
    run(conn, at(1), report(*old, *open_now))
    run(conn, at(2), report(*open_now))  # 6 of 12 gone: counted
    run(conn, at(3), report(*open_now))
    assert _all_marks(conn, old) == [CLOSED] * 6
    run(conn, at(10), report(*open_now))

    for day in range(11, 17):
        assert run(conn, at(day), report(*old)).closed == 0, f"day {day}"
        assert _all_marks(conn, open_now) == [UNTOUCHED] * 6, f"day {day}"


def test_two_lists_that_alternate_never_close_the_tracked_jobs(conn: sqlite3.Connection) -> None:
    own, wrong = _jobs(conn, "a", 6), _jobs(conn, "x", 30)

    for day, listed in enumerate([own, wrong, own, wrong, wrong, wrong, wrong, wrong], start=1):
        run(conn, at(day), report(*listed))
        assert [marks(conn, job_id)[1] for job_id in own] == [False] * 6, f"day {day}"
    assert _all_marks(conn, own) == [UNTOUCHED] * 6


def test_two_partial_lists_in_turn_do_not_shrink_the_board_under_the_minimum(conn: sqlite3.Connection) -> None:
    ids = _jobs(conn, "j", 6)
    others = [*ids[:2], *ids[4:]]
    run(conn, at(1), report(*ids))
    run(conn, at(2), report(*ids[:2]))

    for day in range(3, 9):
        run(conn, at(day), report(*ids[2:4]))
        assert _all_marks(conn, others) == [UNTOUCHED] * 4, f"day {day}"


def test_partial_lists_that_take_turns_beside_a_job_on_all_of_them(conn: sqlite3.Connection) -> None:
    """Restarted stays leave a small group; the whole board still shows the drop."""
    always, never = _jobs(conn, "k", 1), _jobs(conn, "n", 1)
    turns = [_jobs(conn, prefix, 2) for prefix in "bcd"]
    run(conn, at(1), report(*always, *never, *[job_id for pair in turns for job_id in pair]))

    for day in range(2, 11):
        run(conn, at(day), report(*always, *turns[(day - 2) % 3]))
        assert marks(conn, never[0]) == UNTOUCHED, f"day {day}"


def test_a_first_miss_is_not_confirmed_by_a_list_that_lost_the_newer_jobs(conn: sqlite3.Connection) -> None:
    kept, missing, newer = _jobs(conn, "k", 1), _jobs(conn, "n", 1), _jobs(conn, "b", 5)
    run(conn, at(1), report(*kept, *missing))
    run(conn, at(2), report(*kept, *newer))

    for day in range(3, 7):
        run(conn, at(day), report(*kept))
        assert not marks(conn, missing[0])[1], f"day {day}"


def test_cost_a_real_closure_beside_a_faulty_list_is_never_labelled(conn: sqlite3.Connection) -> None:
    ids, wrong = _jobs(conn, "j", 6), _jobs(conn, "x", 6)
    run(conn, at(1), report(*ids))
    run(conn, at(2), report(*wrong))  # ids[0] really closes today

    for day in range(3, 10):
        run(conn, at(day), report(*ids[1:]))

    assert marks(conn, ids[0]) == UNTOUCHED


def test_a_row_back_after_days_away_starts_a_new_stay(conn: sqlite3.Connection) -> None:
    """It was away, so its earlier stay says nothing about jobs that went while it was gone."""
    ids = _jobs(conn, "j", 8)
    run(conn, at(1), report(*ids))
    for day in range(2, 6):
        run(conn, at(day), report(*ids[1:]))
    assert marks(conn, ids[0]) == CLOSED

    run(conn, at(6), report(*ids))

    assert marks(conn, ids[0]) == UNTOUCHED
    assert (_stay(conn, ids[0]), _stay(conn, ids[1])) == (stamp(at(6)), stamp(at(1)))


def test_an_ignored_absence_restarts_the_stay_although_it_left_no_mark(conn: sqlite3.Connection) -> None:
    own, other = _jobs(conn, "a", 6), _jobs(conn, "x", 6)
    run(conn, at(1), report(*own, *other))
    assert run(conn, at(2), report(other[0])).boards_ignored

    run(conn, at(3), report(*own, *other))

    assert _stay(conn, other[0]) == stamp(at(1))
    assert [_stay(conn, job_id) for job_id in own] == [stamp(at(3))] * 6


def test_a_row_that_moves_counts_as_gone_from_its_old_board(conn: sqlite3.Connection) -> None:
    own, moving = _jobs(conn, "a", 6), _jobs(conn, "c", 6)
    run(conn, at(1), report(*own, *moving))

    counts = run(conn, at(2), report("other"), report(*moving, board="lever_json/contoso"))

    assert (counts.boards_ignored, counts.missed) == (["lever_json/northwind"], 0)
    for day in range(3, 8):
        run(conn, at(day), report("other"), report(*moving, board="lever_json/contoso"))
    assert _all_marks(conn, own) == [UNTOUCHED] * 6


@pytest.mark.parametrize("size", [4, 5, 31])
def test_one_real_closure_on_a_steady_board_closes_on_the_second_miss(conn: sqlite3.Connection, size: int) -> None:
    ids = _jobs(conn, "j", size)
    run(conn, at(1), report(*ids))

    assert run(conn, at(2), report(*ids[1:])).missed == 1
    assert run(conn, at(3), report(*ids[1:])).closed == 1

    assert _all_marks(conn, ids) == [CLOSED] + [UNTOUCHED] * (size - 1)


def test_a_job_that_closed_came_back_and_is_removed_closes_again(conn: sqlite3.Connection) -> None:
    ids = _jobs(conn, "j", 8)
    run(conn, at(1), report(*ids))
    run(conn, at(2), report(*ids[1:]))
    run(conn, at(3), report(*ids[1:]))
    run(conn, at(4), report(*ids))
    assert marks(conn, ids[0]) == UNTOUCHED

    run(conn, at(5), report(*ids[1:]))
    run(conn, at(6), report(*ids[1:]))

    assert marks(conn, ids[0]) == CLOSED
