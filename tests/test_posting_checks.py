"""When a posting counts as closed (#1485). Unsure always means: count nothing."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from findajob import posting_checks
from findajob.cleaning import fingerprint
from findajob.fetchers.adapters.base import BoardReport
from findajob.posting_checks import (
    BOARD_SOURCES,
    PostingCheck,
    RunCounts,
    load,
    posting_key,
    record_run,
)
from tests.conftest import init_test_db

TZ = "America/Chicago"
BOARD = "lever_json/northwind"
UUID = "0b9c2f4e-1d3a-4e8b-9c7d-5a6f7e8d9c0b"


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "pipeline.db"
    init_test_db(path)
    connection = sqlite3.connect(path)
    yield connection
    connection.close()


def url(n: int | str) -> str:
    return f"https://jobs.lever.co/northwind/{n}"


def add_job(
    conn: sqlite3.Connection,
    job_id: str,
    job_url: str | None = None,
    *,
    title: str | None = None,
    location: str = "Remote",
    source: str = "lever_json",
    stage: str = "scored",
) -> None:
    title = title or f"Planner {job_id}"
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, location, source, stage)"
        " VALUES (?, ?, ?, ?, 'Northwind', ?, ?, ?)",
        (job_id, fingerprint(title, "Northwind", location), job_url or url(job_id), title, location, source, stage),
    )
    conn.commit()


def report(*ids: int | str, board: str = BOARD, complete: bool = True) -> BoardReport:
    return BoardReport(board, frozenset(url(i) for i in ids), complete)


def at(day: int, hour: int = 0, minute: int = 0, month: int = 6) -> datetime:
    """A local time in ``TZ``, as the aware UTC instant a run starts at."""
    return datetime(2027, month, day, hour, minute, tzinfo=ZoneInfo(TZ)).astimezone(UTC)


def run(conn: sqlite3.Connection, when: datetime, *reports: BoardReport, rows: tuple[dict, ...] = ()) -> RunCounts:
    return record_run(conn, list(reports), list(rows), run_at=when, tz=TZ)


def stamp(when: datetime) -> str:
    return when.strftime("%Y-%m-%d %H:%M:%S")


def marks(conn: sqlite3.Connection, job_id: str) -> tuple[bool, bool]:
    """(has a miss, is closed) for a job that has a row."""
    row = load(conn, job_id)
    assert row is not None
    return row.missed_at is not None, row.closed_at is not None


def test_board_sources_are_the_four_reporting_adapters() -> None:
    assert BOARD_SOURCES == {"greenhouse_json", "lever_json", "ashby_json", "gem_graphql"}


@pytest.mark.parametrize(
    ("job_url", "key"),
    [
        ("https://boards.greenhouse.io/northwind/jobs/4001", "greenhouse:4001"),
        ("https://job-boards.eu.greenhouse.io/northwind/jobs/4001?src=x", "greenhouse:4001"),
        ("https://careers.northwind.example/open?gh_jid=4001&utm=a", "greenhouse:4001"),
        ("https://careers.northwind.example/jobs/4001", "https://careers.northwind.example/jobs/4001"),
        ("https://notgreenhouse.io/northwind/jobs/4001", "https://notgreenhouse.io/northwind/jobs/4001"),
        ("https://boards.greenhouse.io/northwind", "https://boards.greenhouse.io/northwind"),
        ("https://[half", "https://[half"),
        ("", ""),
        (f"https://jobs.lever.co/northwind/{UUID}", f"posting:{UUID}"),
        (f"https://jobs.lever.co/northwind/{UUID.upper()}/apply?src=x", f"posting:{UUID}"),
        (f"https://careers.northwind.example/open/{UUID}/", f"posting:{UUID}"),
        (f"https://boards.greenhouse.io/northwind/jobs/4001/{UUID}", "greenhouse:4001"),
        (f"https://jobs.ashbyhq.com/{UUID}/{UUID}", f"https://jobs.ashbyhq.com/{UUID}/{UUID}"),
        (f"https://careers.northwind.example/open?id={UUID}", f"https://careers.northwind.example/open?id={UUID}"),
        (f"https://careers.northwind.example/open/x-{UUID}", f"https://careers.northwind.example/open/x-{UUID}"),
    ],
)
def test_posting_key(job_url: str, key: str) -> None:
    assert posting_key(job_url) == key


def test_closed_only_after_a_miss_on_two_days(conn: sqlite3.Connection) -> None:
    add_job(conn, "a")

    assert run(conn, at(1), report("a")).seen == 1
    assert load(conn, "a") == PostingCheck("a", BOARD, stamp(at(1)), None, None, stamp(at(1)))

    assert run(conn, at(2), report("other")).missed == 1
    assert load(conn, "a") == PostingCheck("a", BOARD, stamp(at(1)), stamp(at(2)), None, stamp(at(1)))

    assert run(conn, at(3), report("other")).closed == 1
    assert load(conn, "a") == PostingCheck("a", BOARD, stamp(at(1)), stamp(at(2)), stamp(at(3)), stamp(at(1)))

    assert run(conn, at(4), report("other")) == RunCounts()
    assert load(conn, "a") == PostingCheck("a", BOARD, stamp(at(1)), stamp(at(2)), stamp(at(3)), stamp(at(1)))


def test_a_job_never_seen_on_a_board_gets_no_row(conn: sqlite3.Connection) -> None:
    add_job(conn, "a")

    for day in range(1, 11):
        run(conn, at(day), report("other"))

    assert load(conn, "a") is None


@pytest.mark.parametrize(
    "reports",
    [
        (),
        (report(complete=False),),
        (report("other", complete=False),),
        (report("other", board="lever_json/contoso"),),
        (report("other"), report("another", complete=False)),
    ],
    ids=["no-report", "empty", "incomplete", "board-removed", "one-of-two-reports-incomplete"],
)
def test_no_miss_without_a_complete_list_of_the_jobs_board(
    conn: sqlite3.Connection, reports: tuple[BoardReport, ...]
) -> None:
    add_job(conn, "a")
    run(conn, at(1), report("a"))
    run(conn, at(2), report("other"))

    run(conn, at(3), *reports)

    assert marks(conn, "a") == (True, False)


def test_a_miss_then_a_failed_week_then_a_second_miss_closes(conn: sqlite3.Connection) -> None:
    add_job(conn, "a")
    run(conn, at(1), report("a"))
    run(conn, at(2), report("other"))
    for day in range(3, 10):
        run(conn, at(day))

    run(conn, at(10), report("other"))

    assert marks(conn, "a") == (True, True)


@pytest.mark.parametrize(
    ("first", "second", "closed"),
    [
        (at(2, 23, 50), at(3, 0, 0), False),
        (at(2, 0, 0), at(2, 19, 0), False),
        (at(2, 0, 0), at(3, 0, 0), True),
        (at(14, month=3), at(15, month=3), True),
    ],
    ids=["ten-minutes-over-midnight", "same-day", "next-midnight", "23-hour-day"],
)
def test_the_second_miss_needs_a_later_day_and_18_hours(
    conn: sqlite3.Connection, first: datetime, second: datetime, closed: bool
) -> None:
    add_job(conn, "a")
    run(conn, at(1, month=3), report("a"))
    run(conn, first, report("other"))

    run(conn, second, report("other"))

    assert marks(conn, "a") == (True, closed)
    row = load(conn, "a")
    assert row is not None and row.missed_at == stamp(first)


@pytest.mark.parametrize("misses", [1, 2], ids=["after-one-miss", "after-closed"])
@pytest.mark.parametrize("complete", [True, False], ids=["complete-list", "incomplete-list"])
def test_seen_again_clears_both_marks(conn: sqlite3.Connection, misses: int, complete: bool) -> None:
    add_job(conn, "a")
    run(conn, at(1), report("a"))
    for day in range(2, 2 + misses):
        run(conn, at(day), report("other"))

    run(conn, at(9), report("a", complete=complete))

    assert load(conn, "a") == PostingCheck("a", BOARD, stamp(at(9)), None, None, stamp(at(9)))


def test_the_same_url_on_two_boards_is_seen_if_either_lists_it(conn: sqlite3.Connection) -> None:
    add_job(conn, "a")
    run(conn, at(1), report("a"))

    run(conn, at(2), report("other"), report("a", board="lever_json/contoso"))

    row = load(conn, "a")
    assert row is not None
    assert (row.board, row.missed_at, row.first_seen_at) == ("lever_json/contoso", None, stamp(at(2)))


def test_the_stored_board_is_kept_while_it_lists_the_job(conn: sqlite3.Connection) -> None:
    add_job(conn, "a")
    run(conn, at(1), report("a"))

    run(conn, at(2), report("a", board="lever_json/contoso"), report("a"))

    row = load(conn, "a")
    assert row is not None and row.board == BOARD


def test_a_row_from_another_source_changes_nothing(conn: sqlite3.Connection) -> None:
    add_job(conn, "a")
    add_job(conn, "never-sighted")
    run(conn, at(1), report("a"))
    before = load(conn, "a")
    other = {"title": "Planner a", "company": "Northwind", "location": "Remote", "source": "jobsapi_linkedin"}
    rows = ({**other, "url": url("a")}, {**other, "url": url("never-sighted")})

    run(conn, at(2), report("x", board="lever_json/contoso"), rows=rows)

    assert load(conn, "a") == before
    assert load(conn, "never-sighted") is None


def _listed(source: str, title: str = "Planner a") -> dict:
    return {"title": title, "company": "Northwind", "location": "Remote", "source": source, "url": url("new")}


def test_same_role_under_a_new_address_is_no_miss_and_clears_a_closed_mark(conn: sqlite3.Connection) -> None:
    add_job(conn, "a")
    run(conn, at(1), report("a"))
    run(conn, at(2), report("other"))
    run(conn, at(3), report("other"))
    assert marks(conn, "a") == (True, True)

    counts = run(conn, at(4), report("new"), rows=(_listed("lever_json"),))

    assert counts.held == 1
    assert marks(conn, "a") == (False, False)


@pytest.mark.parametrize("source", sorted(BOARD_SOURCES))
def test_same_role_on_any_company_board_holds_back_a_miss(conn: sqlite3.Connection, source: str) -> None:
    add_job(conn, "a")
    run(conn, at(1), report("a"))

    counts = run(conn, at(2), report("other"), rows=(_listed(source),))

    assert (counts.missed, counts.held) == (0, 1)


@pytest.mark.parametrize("own", [(), (report("other", complete=False),)], ids=("no-list", "partial-list"))
def test_same_role_elsewhere_clears_the_marks_without_a_list_of_the_own_board(
    conn: sqlite3.Connection, own: tuple[BoardReport, ...]
) -> None:
    add_job(conn, "a")
    run(conn, at(1), report("a"))
    run(conn, at(2), report("other"))
    run(conn, at(3), report("other"))
    assert marks(conn, "a") == (True, True)

    counts = run(conn, at(4), *own, report("new", board="ashby_json/northwind"), rows=(_listed("ashby_json"),))

    assert counts.held == 1
    assert marks(conn, "a") == (False, False)


def test_a_list_that_names_one_posting_twice_shows_no_absence(conn: sqlite3.Connection) -> None:
    base = "https://boards.greenhouse.io/northwind/jobs/"
    add_job(conn, "a", base + "1")
    add_job(conn, "b", base + "2")
    board = "greenhouse_json/northwind"
    run(conn, at(1), BoardReport(board, frozenset({base + "1", base + "2"}), True))
    twice = BoardReport(board, frozenset({base + "1?src=x", base + "1?src=y"}), True)

    for day in (2, 3):
        counts = run(conn, at(day), twice)
        assert (counts.seen, counts.missed, counts.closed) == (1, 0, 0)
    assert marks(conn, "b") == (False, False)


def test_same_role_from_a_search_result_does_not_hold_back_a_miss(conn: sqlite3.Connection) -> None:
    add_job(conn, "a")
    run(conn, at(1), report("a"))

    counts = run(conn, at(2), report("other"), rows=(_listed("jobsapi_linkedin"),))

    assert (counts.missed, counts.held) == (1, 0)


def test_the_same_role_rule_applies_to_a_job_from_any_source(conn: sqlite3.Connection) -> None:
    add_job(conn, "a", source="jobsapi_linkedin")
    run(conn, at(1), report("a"))

    counts = run(conn, at(2), report("new"), rows=(_listed("lever_json"),))

    assert (counts.missed, counts.held) == (0, 1)


def test_rows_without_title_company_or_location_are_tolerated(conn: sqlite3.Connection) -> None:
    add_job(conn, "a")
    run(conn, at(1), report("a"))
    rows = ({"source": "lever_json"}, {"source": "lever_json", "title": "X", "company": None, "location": None})

    assert run(conn, at(2), report("other"), rows=rows).missed == 1


@pytest.mark.parametrize(
    ("tracked", "gone", "ignored"),
    [(6, 4, True), (6, 3, False), (6, 2, False), (5, 3, True), (3, 3, False)],
)
def test_more_than_half_of_five_or_more_gone_at_once_counts_nothing(
    conn: sqlite3.Connection, tracked: int, gone: int, ignored: bool
) -> None:
    ids = [f"j{n}" for n in range(tracked)]
    for job_id in ids:
        add_job(conn, job_id)
    run(conn, at(1), report(*ids))

    counts = run(conn, at(2), report("other", *ids[gone:]))

    assert counts.boards_ignored == ([BOARD] if ignored else [])
    assert counts.missed == (0 if ignored else gone)
    assert sum(marks(conn, job_id)[0] for job_id in ids) == (0 if ignored else gone)


def test_closed_jobs_do_not_count_toward_a_big_drop(conn: sqlite3.Connection) -> None:
    ids = [f"j{n}" for n in range(8)]
    for job_id in ids:
        add_job(conn, job_id)
    run(conn, at(1), report(*ids))
    run(conn, at(2), report(*ids[3:]))
    run(conn, at(3), report(*ids[3:]))

    # five are still open and two go: 2 of 5 counts, where 5 of 8 would not
    counts = run(conn, at(4), report(*ids[5:]))

    assert (counts.boards_ignored, counts.missed) == ([], 2)


def test_held_jobs_count_as_absent_and_are_still_cleared_on_an_ignored_board(conn: sqlite3.Connection) -> None:
    ids = [f"j{n}" for n in range(6)]
    for job_id in ids:
        add_job(conn, job_id)
    run(conn, at(1), report(*ids))
    run(conn, at(2), report(*ids[1:]))

    counts = run(conn, at(3), report(*ids[4:]), rows=(_listed("lever_json", "Planner j0"),))

    assert (counts.boards_ignored, counts.held, counts.missed) == ([BOARD], 1, 0)
    assert marks(conn, "j0") == (False, False)
    assert [marks(conn, i)[0] for i in ids[1:4]] == [False, False, False]


def test_a_greenhouse_address_style_change_is_still_seen(conn: sqlite3.Connection) -> None:
    board = "greenhouse_json/northwind"
    add_job(conn, "a", "https://boards.greenhouse.io/northwind/jobs/4001", source="greenhouse_json")
    run(conn, at(1), BoardReport(board, frozenset({"https://boards.greenhouse.io/northwind/jobs/4001"}), True))

    moved = BoardReport(board, frozenset({"https://careers.northwind.example/open?gh_jid=4001"}), True)
    counts = run(conn, at(2), moved)

    assert (counts.seen, counts.missed) == (1, 0)


def test_synthetic_jobs_never_get_a_row_and_every_other_stage_does(conn: sqlite3.Connection) -> None:
    add_job(conn, "speculative", url("s"), source="web_speculative")
    stages = ["rejected", "applied", "waitlisted", "not_selected"]
    for stage in stages:
        add_job(conn, stage, stage=stage)
    add_job(conn, "archived")
    conn.execute("UPDATE jobs SET archived_at = '2027-01-01 00:00:00' WHERE id = 'archived'")
    add_job(conn, "duplicate", stage="rejected")
    conn.execute("UPDATE jobs SET dupe_of = 'applied' WHERE id = 'duplicate'")
    conn.commit()
    ids = [*stages, "archived", "duplicate"]

    counts = run(conn, at(1), report("s", *ids))

    assert counts.seen == len(ids)
    assert load(conn, "speculative") is None
    assert all(load(conn, job_id) is not None for job_id in ids)


@pytest.mark.parametrize("listed", [True, False], ids=["listed", "absent"])
def test_an_older_run_that_finishes_late_changes_nothing(conn: sqlite3.Connection, listed: bool) -> None:
    add_job(conn, "a")
    add_job(conn, "b")
    run(conn, at(1), report("a", "b"))
    run(conn, at(5), report("a"))
    before = (load(conn, "a"), load(conn, "b"))

    run(conn, at(3), report("a" if listed else "other", "b" if listed else "other"))
    run(conn, at(5), report("a" if listed else "other", "b" if listed else "other"))

    assert (load(conn, "a"), load(conn, "b")) == before


def _dump(conn: sqlite3.Connection) -> list[list[tuple]]:
    return [conn.execute(f"SELECT * FROM {t}").fetchall() for t in ("jobs", "audit_log", "feedback_log")]


def test_jobs_and_the_logs_are_never_written(conn: sqlite3.Connection) -> None:
    add_job(conn, "a")
    conn.execute("INSERT INTO audit_log (job_id, field_changed, new_value) VALUES ('a', 'stage', 'scored')")
    conn.commit()
    before = _dump(conn)

    run(conn, at(1), report("a"))
    run(conn, at(2), report("other"))
    run(conn, at(3), report("other"))
    run(conn, at(4), report("a"))

    assert _dump(conn) == before


def test_a_failure_during_the_write_leaves_the_table_as_it_was(conn: sqlite3.Connection) -> None:
    add_job(conn, "a")
    add_job(conn, "b")
    run(conn, at(1), report("a", "b"))
    before = (load(conn, "a"), load(conn, "b"))
    conn.execute(
        "CREATE TRIGGER boom BEFORE UPDATE ON posting_checks WHEN NEW.job_id = 'b'"
        " BEGIN SELECT RAISE(ABORT, 'boom'); END"
    )
    conn.commit()

    with pytest.raises(sqlite3.IntegrityError):
        run(conn, at(2), report("other"))

    assert not conn.in_transaction
    assert (load(conn, "a"), load(conn, "b")) == before


def test_no_reports_touches_nothing(conn: sqlite3.Connection) -> None:
    statements: list[str] = []
    conn.set_trace_callback(statements.append)

    assert run(conn, at(1)) == RunCounts()
    assert statements == []


def test_the_number_of_selects_does_not_grow_with_jobs_or_urls(conn: sqlite3.Connection) -> None:
    conn.executemany(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage)"
        " VALUES (?, ?, ?, 'Planner', 'Northwind', 'lever_json', 'scored')",
        [(f"j{n}", f"f{n}", url(n)) for n in range(20_000)],
    )
    conn.commit()
    reports = [report(*range(b * 2000, (b + 1) * 2000), board=f"lever_json/board{b}") for b in range(20)]
    statements: list[str] = []
    conn.set_trace_callback(statements.append)

    counts = run(conn, at(1), *reports)

    assert counts.seen == 20_000
    assert len([s for s in statements if s.lstrip().upper().startswith("SELECT")]) == 2


def test_an_edited_title_and_a_new_company_address_are_still_seen(conn: sqlite3.Connection) -> None:
    board = "ashby_json/northwind"
    add_job(conn, "a", f"https://jobs.ashbyhq.com/northwind/{UUID}", title="Old title", source="ashby_json")
    run(conn, at(1), BoardReport(board, frozenset({f"https://jobs.ashbyhq.com/northwind/{UUID}"}), True))

    moved = BoardReport(board, frozenset({f"https://careers.northwind.example/roles/{UUID}"}), True)
    counts = run(conn, at(2), moved)

    assert (counts.seen, counts.missed) == (1, 0)


def test_an_earlier_pending_write_survives_a_failed_run(conn: sqlite3.Connection, monkeypatch) -> None:
    add_job(conn, "a")
    conn.execute("UPDATE jobs SET company = 'Contoso' WHERE id = 'a'")

    def _boom(*_a: object) -> str:
        raise ValueError("boom")

    monkeypatch.setattr(posting_checks, "fingerprint", _boom)
    with pytest.raises(ValueError):
        run(conn, at(1), report("a"), rows=(_listed("lever_json"),))
    conn.rollback()

    assert conn.execute("SELECT company FROM jobs WHERE id = 'a'").fetchone() == ("Contoso",)


def _add_all(conn: sqlite3.Connection, prefix: str, count: int) -> list[str]:
    ids = [f"{prefix}{n}" for n in range(count)]
    for job_id in ids:
        add_job(conn, job_id)
    return ids


def test_a_wrong_list_after_half_the_jobs_closed_never_closes_the_rest(conn: sqlite3.Connection) -> None:
    ids = _add_all(conn, "j", 6)
    run(conn, at(1), report(*ids))
    run(conn, at(2), report(*ids[3:]))
    wrong = _add_all(conn, "x", 6)

    for day in range(3, 13):
        assert run(conn, at(day), report(*wrong)).closed == 0

    assert [marks(conn, i) for i in ids] == [(True, False)] * 3 + [(False, False)] * 3


def test_jobs_that_move_onto_a_board_do_not_dilute_its_own(conn: sqlite3.Connection) -> None:
    own, moving = _add_all(conn, "a", 6), _add_all(conn, "c", 6)
    run(conn, at(1), report(*own), report(*moving, board="lever_json/contoso"))

    for day in range(2, 10):
        run(conn, at(day), report(*moving))

    assert [marks(conn, i) for i in own] == [(False, False)] * 6


@pytest.mark.parametrize("unrelated", [6, 30])
def test_a_wrong_list_stored_as_jobs_never_closes_the_tracked_ones(conn: sqlite3.Connection, unrelated: int) -> None:
    ids = _add_all(conn, "j", 6)
    run(conn, at(1), report(*ids))
    wrong = _add_all(conn, "x", unrelated)

    for day in range(2, 12):
        assert run(conn, at(day), report(*wrong)).closed == 0

    assert [marks(conn, i) for i in ids] == [(False, False)] * 6


def test_one_real_closure_still_closes_beside_long_absent_jobs(conn: sqlite3.Connection) -> None:
    ids = _add_all(conn, "j", 6)
    run(conn, at(1), report(*ids))
    newer = _add_all(conn, "x", 30)
    run(conn, at(2), report(*newer))
    run(conn, at(3), report(*newer[1:]))

    assert run(conn, at(4), report(*newer[1:])).closed == 1

    assert marks(conn, newer[0]) == (True, True)
    assert [marks(conn, i) for i in ids] == [(False, False)] * 6


def test_single_closures_still_close_on_a_board_that_gains_jobs_daily(conn: sqlite3.Connection) -> None:
    listed = _add_all(conn, "j", 6)
    run(conn, at(1), report(*listed))
    gone: list[str] = []
    for day in range(2, 8):
        gone.append(listed.pop(0))
        listed += _add_all(conn, f"d{day}-", 2)
        run(conn, at(day), report(*listed))
    run(conn, at(8), report(*listed))

    assert [marks(conn, i) for i in gone] == [(True, True)] * len(gone)
