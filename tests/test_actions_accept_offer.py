"""#1468: accepting an offer. The mark, what clears it, and the applications the flow would withdraw.

"Accepted" is not a stage. It is the newest ``offer_accepted`` audit row of a job that is at Offer.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions, audit, outcomes
from findajob.list_digest import list_digest
from tests.conftest import init_test_db


@pytest.fixture(scope="module")
def migrated_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("accept") / "pipeline.db"
    init_test_db(path)
    return path


@pytest.fixture()
def popen_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    class _FakePopen:
        pid = 99999

        def __init__(self, args, **_kw):
            calls.append(args)

    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
    return calls


@pytest.fixture()
def notices(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(actions, "notify_waitlist_resurface", lambda db, company: calls.append(company))
    return calls


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, popen_calls, notices) -> Path:
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    monkeypatch.setattr(actions, "_spend_refusal", lambda db: None)
    monkeypatch.setattr(actions, "_free_refusal", lambda kind: None)
    (tmp_path / "companies").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / ".onboarding-complete").touch()
    return tmp_path


def _connect(root: Path, timeout: float = 5.0) -> sqlite3.Connection:
    conn = sqlite3.connect(root / "pipeline.db", timeout=timeout, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


@pytest.fixture()
def db(root: Path, migrated_db: Path) -> sqlite3.Connection:
    shutil.copy(migrated_db, root / "pipeline.db")
    conn = _connect(root, timeout=0.2)
    yield conn
    conn.close()


def _job(
    db: sqlite3.Connection,
    stage: str,
    *,
    fp: str,
    company: str = "Acme",
    title: str = "Sr Ops",
    dupe_of: str | None = None,
    archived_at: str | None = None,
    created_at: str = "2026-01-02 03:04:05",
) -> str:
    db.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, "
        "relevance_score, reject_reason, stage_updated, updated_at, created_at, dupe_of, archived_at, raw_jd_text) "
        "VALUES (?, ?, 'https://x.test', ?, ?, 'test', ?, NULL, 7, '', ?, ?, ?, ?, ?, ?)",
        (f"id_{fp}", fp, title, company, stage, created_at, created_at, created_at, dupe_of, archived_at, "x" * 400),
    )
    db.commit()
    return f"id_{fp}"


def _events(root: Path, name: str) -> list[dict]:
    path = root / "events.jsonl"
    if not path.exists():
        return []
    return [e for e in (json.loads(line) for line in path.read_text().splitlines()) if e["event"] == name]


def _marks(db: sqlite3.Connection, job_id: str) -> list[tuple]:
    return [
        tuple(r)
        for r in db.execute(
            "SELECT old_value, new_value, changed_by FROM audit_log "
            "WHERE job_id=? AND field_changed='offer_accepted' ORDER BY id",
            (job_id,),
        )
    ]


def _dump(db: sqlite3.Connection) -> dict[str, list[tuple]]:
    return {
        table: [tuple(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY rowid")]
        for table in ("jobs", "audit_log", "feedback_log", "background_tasks")
    }


def _offered(db: sqlite3.Connection, fp: str = "win") -> str:
    """A job that reached Offer through the real gate, so its undos have history to walk."""
    job_id = _job(db, "applied", fp=fp)
    assert actions.request_offer(db, fp).outcome == "done"
    return job_id


def _accepted(db: sqlite3.Connection, fp: str = "win") -> str:
    job_id = _offered(db, fp)
    assert actions._write_accept_mark(db, job_id).outcome == "done"
    return job_id


# ── the mark ─────────────────────────────────────────────────────────────────


def test_marking_writes_one_audit_row_and_nothing_else(db: sqlite3.Connection) -> None:
    job_id = _offered(db)
    before = _dump(db)
    assert actions.offer_accepted(db, job_id) is False
    assert actions._write_accept_mark(db, job_id).outcome == "done"
    after = _dump(db)
    assert after["jobs"] == before["jobs"]
    assert after["feedback_log"] == before["feedback_log"]
    assert len(after["audit_log"]) == len(before["audit_log"]) + 1
    assert _marks(db, job_id) == [("0", "1", "user")]
    assert actions.offer_accepted(db, job_id) is True
    assert not db.in_transaction


def test_the_sql_reads_the_same_as_the_helper(db: sqlite3.Connection) -> None:
    _accepted(db)
    _job(db, "offer", fp="plain")
    rows = db.execute(f"SELECT fingerprint, {actions.OFFER_ACCEPTED_SQL} FROM jobs ORDER BY fingerprint").fetchall()
    assert [tuple(r) for r in rows] == [("plain", 0), ("win", 1)]


def test_marking_twice_is_already(db: sqlite3.Connection) -> None:
    job_id = _accepted(db)
    before = _dump(db)
    assert actions._write_accept_mark(db, job_id).outcome == "already"
    assert _dump(db) == before


@pytest.mark.parametrize(
    "shape",
    [
        {"stage": "applied"},
        {"stage": "offer", "archived_at": "2026-02-01T00:00:00"},
        {"stage": "offer", "dupe_of": "x"},
    ],
    ids=["not-at-offer", "archived", "duplicate"],
)
def test_marking_refuses_a_job_that_cannot_be_accepted(db: sqlite3.Connection, shape: dict) -> None:
    job_id = _job(db, shape.pop("stage"), fp="a", **shape)
    before = _dump(db)
    assert actions._write_accept_mark(db, job_id).outcome == "wrong_stage"
    assert _dump(db) == before
    assert not db.in_transaction


def test_marking_an_unknown_job_is_not_found(db: sqlite3.Connection) -> None:
    assert actions._write_accept_mark(db, "nope").outcome == "not_found"


@pytest.mark.parametrize("call", ["mark", "unaccept"])
def test_a_locked_database_is_busy_and_writes_nothing(root: Path, db: sqlite3.Connection, call: str) -> None:
    job_id = _offered(db) if call == "mark" else _accepted(db)
    before = _dump(db)
    other = _connect(root)
    try:
        other.execute("BEGIN IMMEDIATE")
        if call == "mark":
            result = actions._write_accept_mark(db, job_id)
        else:
            result = actions.request_unaccept_offer(db, "win")
    finally:
        other.rollback()
        other.close()
    assert result.outcome == "busy"
    assert _dump(db) == before
    assert not db.in_transaction


def test_taking_it_back_clears_it_and_accepting_again_works(db: sqlite3.Connection) -> None:
    job_id = _accepted(db)
    assert actions.request_unaccept_offer(db, "win").outcome == "done"
    assert actions.offer_accepted(db, job_id) is False
    assert actions._write_accept_mark(db, job_id).outcome == "done"
    assert actions.offer_accepted(db, job_id) is True
    assert [m[:2] for m in _marks(db, job_id)] == [("0", "1"), ("1", "0"), ("0", "1")]


def test_taking_back_what_is_not_there_writes_nothing(db: sqlite3.Connection) -> None:
    _offered(db)
    _job(db, "applied", fp="other")
    before = _dump(db)
    assert actions.request_unaccept_offer(db, "win").outcome == "already"
    assert actions.request_unaccept_offer(db, "other").outcome == "wrong_stage"
    assert actions.request_unaccept_offer(db, "nope").outcome == "not_found"
    assert _dump(db) == before


# ── when the badge shows (plan 3.1) ──────────────────────────────────────────

_PASSED = (
    lambda db: actions.request_not_selected(db, "win", "no"),
    lambda db: actions.request_un_not_selected(db, "win"),
)
_WITHDREW = (lambda db: actions.request_withdraw(db, "win"), lambda db: actions.request_un_withdraw(db, "win"))
_BACKUP = (
    lambda db: actions.request_withdraw_as_fallback(db, "win"),
    lambda db: actions.request_promote_from_fallback(db, "win"),
)
_INTERVIEW = (lambda db: actions.request_interview(db, "win"), lambda db: actions.request_un_interview(db, "win"))


@pytest.mark.parametrize(
    ("leave", "undo"),
    [_PASSED, _WITHDREW, _BACKUP, _INTERVIEW],
    ids=["they-passed", "i-withdrew", "keep-as-backup", "interview-scheduled"],
)
def test_leaving_offer_hides_the_badge(db: sqlite3.Connection, leave, undo) -> None:
    job_id = _accepted(db)
    assert leave(db).outcome == "done"
    assert actions.offer_accepted(db, job_id) is False
    assert undo(db).outcome == "done"
    stage = db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
    assert actions.offer_accepted(db, job_id) is (stage == "offer")


@pytest.mark.parametrize(
    ("leave", "undo"), [_PASSED, _WITHDREW, _INTERVIEW], ids=["they-passed", "i-withdrew", "interview-scheduled"]
)
def test_an_undo_back_to_offer_restores_the_badge(db: sqlite3.Connection, leave, undo) -> None:
    job_id = _accepted(db)
    leave(db)
    assert undo(db).stage == "offer"
    assert actions.offer_accepted(db, job_id) is True


@pytest.mark.parametrize("choose_other", [False, True], ids=["confirmed-email", "moved-rejection"])
def test_a_rejection_email_hides_the_badge(db: sqlite3.Connection, choose_other: bool) -> None:
    job_id = _accepted(db)
    matched = _job(db, "applied", fp="other") if choose_other else job_id
    db.execute(
        "INSERT INTO rejection_suggestions (gmail_message_id, received_at, sender, subject, body_excerpt, "
        "matched_job_id, match_status, confidence, suggested_reason) "
        "VALUES ('m1', '2026-01-01', 'a@x.test', 's', 'b', ?, 'matched', 'high', 'Company passed')",
        (matched,),
    )
    db.commit()
    result = actions.request_record_rejection_email(db, 1, job_id=job_id if choose_other else None)
    assert result.outcome == "done"
    assert actions.offer_accepted(db, job_id) is False


def test_a_rejection_moved_away_shows_the_badge_again(db: sqlite3.Connection) -> None:
    job_id = _accepted(db)
    _job(db, "applied", fp="other")
    actions.request_not_selected(db, "win", "no")
    assert actions.request_reattribute(db, "win", "other", "wrong job").outcome == "done"
    assert actions.offer_accepted(db, job_id) is True


def test_an_archived_job_keeps_its_mark_and_bring_back_keeps_it(db: sqlite3.Connection) -> None:
    job_id = _accepted(db)
    actions.request_archive(db, "win")
    actions.request_unarchive(db, "win")
    assert actions.offer_accepted(db, job_id) is True


def test_the_mark_changes_no_outcome(db: sqlite3.Connection) -> None:
    job_id = _offered(db)
    before = outcomes.job_outcomes(db)
    actions._write_accept_mark(db, job_id)
    assert outcomes.job_outcomes(db) == before
    actions.request_unaccept_offer(db, "win")
    assert outcomes.job_outcomes(db) == before


# ── a new offer clears an old mark ───────────────────────────────────────────


def test_a_new_offer_clears_an_old_mark(db: sqlite3.Connection) -> None:
    job_id = _accepted(db)
    actions.request_interview(db, "win")
    assert actions.request_offer(db, "win").outcome == "done"
    assert actions.offer_accepted(db, job_id) is False
    assert [m[:2] for m in _marks(db, job_id)] == [("0", "1"), ("1", "0")]
    assert actions._write_accept_mark(db, job_id).outcome == "done"


def test_offer_on_a_job_already_at_offer_clears_nothing(db: sqlite3.Connection) -> None:
    job_id = _accepted(db)
    before = _dump(db)
    assert actions.request_offer(db, "win").outcome == "done"
    assert _dump(db) == before
    assert actions.offer_accepted(db, job_id) is True


def test_a_first_offer_writes_no_mark_row(db: sqlite3.Connection) -> None:
    job_id = _offered(db)
    assert _marks(db, job_id) == []


def test_a_refused_offer_clears_nothing(db: sqlite3.Connection) -> None:
    job_id = _accepted(db)
    actions.request_withdraw(db, "win")
    assert actions.request_offer(db, "win").outcome == "wrong_stage"
    assert [m[:2] for m in _marks(db, job_id)] == [("0", "1")]


def test_a_failed_clear_still_records_the_offer(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = _accepted(db)
    actions.request_interview(db, "win")
    real = actions.write_audit

    def locked(conn, jid, field, *args, **kwargs):
        if field == "offer_accepted":
            raise sqlite3.OperationalError("database is locked")
        return real(conn, jid, field, *args, **kwargs)

    monkeypatch.setattr(actions, "write_audit", locked)
    assert actions.request_offer(db, "win").outcome == "done"
    assert db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()[0] == "offer"
    assert not db.in_transaction
    [event] = _events(root, "offer_accept_step_incomplete")
    assert (event["step"], event["reason"]) == ("clear_mark", "locked")
    assert not {"error", "exception", "failed"} & event.keys()


@pytest.mark.parametrize(
    ("path", "headers"),
    [("/board/jobs/win/offer", {"HX-Request": "true"}), ("/jobs/win/offer", {})],
    ids=["board", "job-page"],
)
def test_both_offer_routes_clear_an_old_mark(root: Path, db: sqlite3.Connection, path: str, headers: dict) -> None:
    from findajob.web.app import create_app

    job_id = _accepted(db)
    actions.request_interview(db, "win")
    app = create_app(companies_root=root / "companies", db_path=root / "pipeline.db", base_root=root)
    response = TestClient(app, follow_redirects=False).post(path, headers=headers)
    assert response.status_code in (200, 303)
    assert db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()[0] == "offer"
    assert actions.offer_accepted(db, job_id) is False


# ── the other open applications ──────────────────────────────────────────────


def test_open_applications_picks_only_the_other_open_ones(db: sqlite3.Connection) -> None:
    win = _job(db, "offer", fp="win")
    for fp, stage in [("a", "applied"), ("r", "response_received"), ("i", "interview"), ("o", "offer")]:
        _job(db, stage, fp=fp)
    for stage in ["scored", "waitlisted", "withdrawn", "withdrawn_fallback", "not_selected", "rejected"]:
        _job(db, stage, fp=f"no_{stage}")
    _job(db, "applied", fp="arch", archived_at="2026-02-01T00:00:00")
    _job(db, "applied", fp="dupe", dupe_of="x")
    rows = actions.open_applications(db, win)
    assert sorted(r["fingerprint"] for r in rows) == ["a", "i", "o", "r"]
    assert {"id", "title", "company", "stage"} <= set(rows[0].keys())


def test_the_digest_follows_additions_archives_and_moves(db: sqlite3.Connection) -> None:
    win = _job(db, "offer", fp="win")
    _job(db, "applied", fp="a")

    def digest() -> str:
        return actions.applications_digest(actions.open_applications(db, win))

    seen = [digest()]
    assert seen[0] == list_digest(["a:applied"])
    _job(db, "applied", fp="b")
    seen.append(digest())
    db.execute("UPDATE jobs SET stage='interview' WHERE fingerprint='b'")
    db.commit()
    seen.append(digest())
    db.execute("UPDATE jobs SET archived_at='2026-02-01' WHERE fingerprint='a'")
    db.commit()
    seen.append(digest())
    assert len(set(seen)) == 4


def test_accept_result_starts_empty() -> None:
    result = actions.AcceptResult("done")
    assert (result.pause, result.sweep, result.sweep_failed, result.still_working) == ("off", None, False, 0)
    assert result.withdrew == actions.BulkResult()
    assert result.withdraw_error is False
