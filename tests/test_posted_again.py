"""#1485: a job archived because its posting closed comes back when a board lists it again."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from findajob import actions, audit, posting_checks
from findajob.actions import SweepResult
from findajob.ingest import ingest_manual_job
from findajob.list_digest import list_digest
from findajob.posting_checks import load
from findajob.web.posting_state import row_pill
from tests.conftest import init_test_db
from tests.test_posting_checks import TZ, add_job, at, report, run, stamp, url

OLD_TEXT = "The stored job description."
NEW_TEXT = "A newer job description, pasted by the user. " * 5


@pytest.fixture(autouse=True)
def _events_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))


@pytest.fixture()
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "pipeline.db"
    init_test_db(path)
    conn = sqlite3.connect(path, timeout=0)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


def _row(job_id: str, address: str, *, location: str = "Remote", source: str = "lever_json") -> dict:
    """A fetched row for the same role as the stored job ``job_id``."""
    return {
        "title": f"Planner {job_id}",
        "company": "Northwind",
        "location": location,
        "source": source,
        "url": address,
    }


def _close(db: sqlite3.Connection, *job_ids: str) -> None:
    """Sight the jobs, then miss them on two days."""
    for job_id in job_ids:
        add_job(db, job_id)
    run(db, at(1), report(*job_ids, "z"))
    run(db, at(2), report("z"))
    run(db, at(3), report("z"))
    assert actions.closed_job_ids(db) == sorted(job_ids)


def _closed_and_archived(db: sqlite3.Connection, *job_ids: str) -> str:
    """Close the jobs and archive them with "Archive them"; return the batch."""
    _close(db, *job_ids)
    result = actions.request_archive_closed(db, list_digest(actions.closed_job_ids(db)))
    assert result.count == len(job_ids) and result.batch
    return result.batch


def _job(db: sqlite3.Connection, job_id: str = "a") -> sqlite3.Row:
    return db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()


def _archived(db: sqlite3.Connection) -> set[str]:
    return {r[0] for r in db.execute("SELECT id FROM jobs WHERE archived_at IS NOT NULL")}


def _url_audit(db: sqlite3.Connection) -> list[tuple]:
    sql = "SELECT job_id, old_value, new_value, changed_by FROM audit_log WHERE field_changed='url'"
    return [tuple(r) for r in db.execute(sql)]


def _bring_back(db: sqlite3.Connection, listed: dict[str, str | None], day: int = 4) -> SweepResult:
    return actions.bring_back_posted_again(db, listed, at(day))


def _events(tmp_path: Path, name: str) -> list[dict]:
    lines = (tmp_path / "events.jsonl").read_text().splitlines()
    return [e for e in (json.loads(line) for line in lines) if e["event"] == name]


# ── what a run lists ─────────────────────────────────────────────────────────


def test_a_job_whose_own_posting_is_on_a_board_is_listed_with_no_address(db: sqlite3.Connection) -> None:
    add_job(db, "a")
    counts = run(db, at(1), report("a"), rows=(_row("a", url("new")),))
    assert counts.listed == {"a": None}


def test_a_row_with_the_jobs_own_posting_and_no_report_gives_no_address(db: sqlite3.Connection) -> None:
    add_job(db, "a")
    counts = run(db, at(1), report("z"), rows=(_row("a", url("a")), _row("a", url("new"))))
    assert counts.listed == {"a": None}


def test_the_same_role_at_other_addresses_gives_the_smallest(db: sqlite3.Connection) -> None:
    add_job(db, "a")
    rows = (_row("a", url("new9")), _row("a", url("new2")))
    assert run(db, at(1), report("new9", "new2"), rows=rows).listed == {"a": url("new2")}


def test_an_address_another_stored_job_has_is_not_a_new_one(db: sqlite3.Connection) -> None:
    """The board edits job k's posting until it reads like job a's role. It is still k's posting."""
    add_job(db, "a", location="Springfield")
    add_job(db, "k", location="Rivertown")
    row = _row("a", url("k"), location="Springfield")
    assert run(db, at(1), report("k"), rows=(row,)).listed == {"k": None}
    both = (row, _row("a", url("new"), location="Springfield"))
    assert run(db, at(2), report("k", "new"), rows=both).listed == {"k": None, "a": url("new")}


def test_the_same_title_in_another_location_does_not_list_the_job(db: sqlite3.Connection) -> None:
    add_job(db, "a", location="Springfield")
    rows = (_row("a", url("new"), location="Rivertown"),)
    assert run(db, at(1), report("new"), rows=rows).listed == {}


@pytest.mark.parametrize("address", ["", "javascript:alert(1)", "ftp://example.test/1", None])
def test_a_row_without_a_web_address_is_not_a_new_address(db: sqlite3.Connection, address: str | None) -> None:
    add_job(db, "a")
    rows = ({**_row("a", ""), "url": address},)
    assert run(db, at(1), report("z"), rows=rows).listed == {}


def test_a_row_from_a_source_that_is_no_company_board_lists_nothing(db: sqlite3.Connection) -> None:
    add_job(db, "a")
    rows = (_row("a", url("new"), source="workday"),)
    assert run(db, at(1), report("z"), rows=rows).listed == {}


def test_a_run_older_than_what_is_stored_lists_nothing(db: sqlite3.Connection) -> None:
    add_job(db, "a")
    run(db, at(5), report("a"))
    assert run(db, at(4), report("a")).listed == {}


# ── what comes back ──────────────────────────────────────────────────────────


def test_a_reopened_posting_brings_the_job_back(db: sqlite3.Connection, tmp_path: Path) -> None:
    _closed_and_archived(db, "a")
    db.execute(
        "UPDATE jobs SET relevance_score=7, stage_updated='2027-06-01', updated_at='2027-06-01', "
        "prep_folder_path='/some/folder', user_notes='keep me' WHERE id='a'"
    )
    db.commit()
    before = dict(_job(db))

    listed = run(db, at(4), report("a")).listed
    assert _bring_back(db, listed) == SweepResult("done", count=1)

    assert dict(_job(db)) == {**before, "archived_at": None, "archive_batch": None}
    check = load(db, "a")
    assert check is not None and check.closed_at is None
    assert check.posted_again_at == stamp(at(4)) and not check.text_is_older
    assert _url_audit(db) == []
    assert db.execute("SELECT COUNT(*) FROM feedback_log").fetchone()[0] == 0
    who = db.execute("SELECT changed_by FROM audit_log WHERE field_changed='archived' ORDER BY id DESC").fetchone()
    assert who[0] == "posted_again"
    assert [e["count"] for e in _events(tmp_path, "posted_again")] == [1]


@pytest.mark.parametrize("complete", [True, False], ids=("whole-list", "cut-short"))
def test_a_job_posted_at_a_new_address_takes_it(db: sqlite3.Connection, complete: bool) -> None:
    _closed_and_archived(db, "a")
    listed = run(db, at(4), report("new", complete=complete), rows=(_row("a", url("new")),)).listed

    assert _bring_back(db, listed).count == 1

    assert _job(db)["url"] == url("new")
    assert _url_audit(db) == [("a", url("a"), url("new"), "posted_again")]
    check = load(db, "a")
    assert check is not None and check.posted_again_at == stamp(at(4)) and check.text_is_older


def test_a_closed_job_that_is_not_archived_keeps_its_address(db: sqlite3.Connection) -> None:
    _close(db, "a")
    listed = run(db, at(4), report("new"), rows=(_row("a", url("new")),)).listed
    assert listed == {"a": url("new")}
    assert _bring_back(db, listed) == SweepResult("nothing")
    assert _job(db)["url"] == url("a")


def test_a_job_in_a_cut_short_list_comes_back(db: sqlite3.Connection) -> None:
    _closed_and_archived(db, "a")
    listed = run(db, at(4), report("a", complete=False)).listed
    assert _bring_back(db, listed).count == 1


@pytest.mark.parametrize("stage", actions.NOT_YET_APPLIED_STAGES)
def test_every_stage_not_yet_applied_comes_back_to_it(db: sqlite3.Connection, stage: str) -> None:
    _closed_and_archived(db, "a")
    db.execute("UPDATE jobs SET stage=? WHERE id='a'", (stage,))
    db.commit()
    assert _bring_back(db, {"a": None}).count == 1
    assert _job(db)["stage"] == stage


@pytest.mark.parametrize(
    "stage",
    [
        "applied",
        "response_received",
        "interview",
        "offer",
        "rejected",
        "not_selected",
        "withdrawn",
        "withdrawn_fallback",
    ],
)
def test_a_job_applied_to_or_passed_on_stays_archived(db: sqlite3.Connection, stage: str) -> None:
    _closed_and_archived(db, "a")
    db.execute("UPDATE jobs SET stage=? WHERE id='a'", (stage,))
    db.commit()
    assert _bring_back(db, {"a": url("new")}) == SweepResult("nothing")
    assert _archived(db) == {"a"}
    assert _job(db)["url"] == url("a")


@pytest.mark.parametrize("change", ["dupe_of='other'", "synthetic=1"], ids=("duplicate", "synthetic"))
def test_a_duplicate_or_synthetic_job_stays_archived(db: sqlite3.Connection, change: str) -> None:
    _closed_and_archived(db, "a")
    db.execute(f"UPDATE jobs SET {change} WHERE id='a'")
    db.commit()
    assert _bring_back(db, {"a": None}) == SweepResult("nothing")
    assert _archived(db) == {"a"}


@pytest.mark.parametrize("batch", [None, "sweep-" + "a" * 32, "closed-zzz"], ids=("by-hand", "sweep", "malformed"))
def test_a_job_archived_another_way_stays_archived(db: sqlite3.Connection, batch: str | None) -> None:
    _close(db, "a")
    actions.archive_jobs(db, ["a"], batch=batch)
    assert _bring_back(db, run(db, at(4), report("a")).listed) == SweepResult("nothing")
    assert _archived(db) == {"a"}


def test_a_job_brought_back_and_archived_again_by_hand_stays_archived(db: sqlite3.Connection) -> None:
    _closed_and_archived(db, "a")
    actions.unarchive_jobs(db, ["a"])
    actions.archive_jobs(db, ["a"])
    assert _bring_back(db, {"a": None}) == SweepResult("nothing")


def test_a_job_the_board_does_not_list_stays_archived(db: sqlite3.Connection) -> None:
    _closed_and_archived(db, "a", "b")
    assert _bring_back(db, run(db, at(4), report("a")).listed).count == 1
    assert _archived(db) == {"b"}


def test_undo_after_one_came_back_brings_back_only_the_rest(db: sqlite3.Connection) -> None:
    batch = _closed_and_archived(db, "a", "b")
    _bring_back(db, {"a": None})

    assert actions.request_undo_archive_closed(db, batch).count == 1

    assert _archived(db) == set()
    writes = db.execute("SELECT COUNT(*) FROM audit_log WHERE job_id='a' AND field_changed='archived'").fetchone()[0]
    assert writes == 2  # archived, then brought back once


def test_a_job_archived_during_the_search_comes_back_that_run(db: sqlite3.Connection) -> None:
    _close(db, "a")
    listed = run(db, at(4), report("a")).listed
    # The page was loaded before the run cleared the mark, so the user archives it now.
    actions.archive_jobs(db, ["a"], batch="closed-" + "b" * 32)
    assert _bring_back(db, listed).count == 1


def test_a_search_that_stopped_before_bringing_back_leaves_it_to_the_next(db: sqlite3.Connection) -> None:
    _closed_and_archived(db, "a")
    run(db, at(4), report("a"))
    assert _archived(db) == {"a"}

    assert _bring_back(db, run(db, at(5), report("a")).listed, day=5).count == 1


def test_a_job_with_no_board_row_comes_back_without_the_mark(db: sqlite3.Connection) -> None:
    _closed_and_archived(db, "a")
    db.execute("DELETE FROM posting_checks")
    db.commit()
    assert _bring_back(db, {"a": url("new")}).count == 1
    assert load(db, "a") is None
    assert _job(db)["url"] == url("new")


def test_closing_again_drops_the_mark_and_offers_the_job_for_archiving(db: sqlite3.Connection) -> None:
    _closed_and_archived(db, "a")
    _bring_back(db, run(db, at(4), report("new"), rows=(_row("a", url("new")),)).listed)

    run(db, at(5), report("z"))
    one_miss = load(db, "a")
    assert one_miss is not None and one_miss.posted_again_at  # one miss keeps the mark
    run(db, at(6), report("z"))

    check = load(db, "a")
    assert check is not None and check.closed_at and check.posted_again_at is None
    assert check.text_is_older  # the stored text is still the earlier posting's
    assert row_pill("scored", closed_at=check.closed_at, posted_again_at=check.posted_again_at, tz=TZ) == "Closed"
    assert actions.closed_job_ids(db) == ["a"]


def test_reopening_at_the_same_address_keeps_the_text_marked_older(db: sqlite3.Connection) -> None:
    _closed_and_archived(db, "a")
    _bring_back(db, {"a": url("new")})
    actions.archive_jobs(db, ["a"], batch="closed-" + "b" * 32)
    assert _bring_back(db, {"a": None}, day=6).count == 1
    check = load(db, "a")
    assert check is not None and check.text_is_older and check.posted_again_at == stamp(at(6))


# ── one transaction ──────────────────────────────────────────────────────────


def test_a_failure_brings_back_nothing(db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    _closed_and_archived(db, "a", "b")
    real = posting_checks.mark_posted_again

    def _second_fails(conn: sqlite3.Connection, job_id: str, *args: object, **kwargs: object) -> None:
        if job_id == "b":
            raise ValueError("boom")
        real(conn, job_id, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(posting_checks, "mark_posted_again", _second_fails)

    with pytest.raises(ValueError):
        _bring_back(db, {"a": url("new"), "b": None})

    assert not db.in_transaction
    assert _archived(db) == {"a", "b"}
    assert _job(db)["url"] == url("a")
    assert _url_audit(db) == []
    check = load(db, "a")
    assert check is not None and check.posted_again_at is None


def test_a_busy_database_brings_back_nothing(db: sqlite3.Connection, tmp_path: Path) -> None:
    _closed_and_archived(db, "a")
    other = sqlite3.connect(tmp_path / "pipeline.db")
    other.execute("BEGIN IMMEDIATE")
    try:
        assert _bring_back(db, {"a": None}) == SweepResult("busy")
    finally:
        other.rollback()
        other.close()
    assert not db.in_transaction
    assert _archived(db) == {"a"}


def test_an_open_transaction_is_refused(db: sqlite3.Connection) -> None:
    db.execute("BEGIN")
    with pytest.raises(RuntimeError):
        _bring_back(db, {"a": None})
    db.rollback()


def test_the_read_starts_from_the_batch_index(db: sqlite3.Connection) -> None:
    _closed_and_archived(db, "a")
    seen: list[str] = []
    db.set_trace_callback(lambda sql: seen.append(sql) if sql.startswith("SELECT jobs.id, jobs.url") else None)
    _bring_back(db, {"a": None})
    db.set_trace_callback(None)
    assert len(seen) == 1
    plan = [r[3] for r in db.execute(f"EXPLAIN QUERY PLAN {seen[0]}")]
    assert any("SEARCH jobs USING INDEX idx_jobs_archive_batch" in line for line in plan), plan


# ── the user replaces the stored text ────────────────────────────────────────


@pytest.mark.parametrize("stage", ["scored", "waitlisted", "rejected"])
@pytest.mark.parametrize(("text", "older"), [(NEW_TEXT, False), ("", True)], ids=("with-text", "without"))
def test_a_manual_submission_with_text_ends_the_older_text_mark(
    db: sqlite3.Connection, stage: str, text: str, older: bool
) -> None:
    _closed_and_archived(db, "a")
    _bring_back(db, {"a": url("new")})
    db.execute("UPDATE jobs SET stage=?, raw_jd_text=? WHERE id='a'", (stage, OLD_TEXT))
    db.commit()

    result = ingest_manual_job(
        db,
        company="Northwind",
        title="Planner a",
        url=url("new"),
        location="Remote",
        raw_jd_text=text,
        source="web_manual",
    )

    assert result.status == "resurfaced"
    check = load(db, "a")
    assert check is not None and check.text_is_older is older
