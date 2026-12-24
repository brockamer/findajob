"""#1468: accepting an offer. The mark, what clears it, and the applications the flow would withdraw.

"Accepted" is not a stage. It is the newest ``offer_accepted`` audit row of a job that is at Offer.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions, audit, outcomes, prep_queue, search_pause
from findajob.list_digest import list_digest
from findajob.llm import free_mode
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
    ("leave", "undo"),
    [_PASSED, _WITHDREW, _BACKUP, _INTERVIEW],
    ids=["they-passed", "i-withdrew", "keep-as-backup", "interview-scheduled"],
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


def test_an_error_after_the_offer_landed_leaves_no_old_mark(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = _accepted(db)
    actions.request_interview(db, "win")

    def boom(event, **kwargs):
        raise OSError("log full")

    with monkeypatch.context() as patched:
        patched.setattr(actions, "log_event", boom)
        with pytest.raises(OSError):
            actions.request_offer(db, "win")
    assert not db.in_transaction
    assert _stages(db)["win"] == "offer"
    assert actions.offer_accepted(db, job_id) is False
    assert actions.request_offer(db, "win").outcome == "done"  # the retry answers early
    assert [m[:2] for m in _marks(db, job_id)] == [("0", "1"), ("1", "0")]


def test_an_offer_that_does_not_land_keeps_the_old_mark(db: sqlite3.Connection) -> None:
    job_id = _accepted(db)
    actions.request_interview(db, "win")
    _run_task(db, job_id)
    assert actions.request_offer(db, "win").outcome == "prep_running"
    assert [m[:2] for m in _marks(db, job_id)] == [("0", "1")]


def test_an_offer_whose_commit_fails_keeps_the_old_mark(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The offer and the clearing are one transaction: neither lands without the other."""
    job_id = _accepted(db)
    actions.request_interview(db, "win")
    real = actions.write_audit

    def no_stage_row(conn, jid, field, *args, **kwargs):
        if field == "stage":
            raise sqlite3.OperationalError("disk I/O error")
        return real(conn, jid, field, *args, **kwargs)

    monkeypatch.setattr(actions, "write_audit", no_stage_row)
    with pytest.raises(sqlite3.OperationalError):
        actions.request_offer(db, "win")
    db.rollback()
    assert _stages(db)["win"] == "interview"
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


# ── the gate ─────────────────────────────────────────────────────────────────


def _board(db: sqlite3.Connection) -> None:
    """An offer to accept, two other open applications (one that reached interview) and two waiting jobs."""
    _job(db, "offer", fp="win")
    _job(db, "applied", fp="a1", company="Globex", title="Secret Title")
    _job(db, "applied", fp="a2", company="Initech")
    actions._transition_stage(db, actions._transition_job(db, "a2"), "interview", event_name="seed")
    _job(db, "scored", fp="w1")
    _job(db, "briefing_ready", fp="w2", created_at=datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S"))


def _seen(db: sqlite3.Connection) -> str:
    return actions.applications_digest(actions.open_applications(db, "id_win"))


def _accept(
    db: sqlite3.Connection,
    root: Path,
    *,
    pause_search: bool = True,
    withdraw: bool = True,
    archive_waiting: bool = True,
    seen: str | None = None,
    fingerprint: str = "win",
) -> actions.AcceptResult:
    return actions.request_accept_offer(
        db,
        fingerprint,
        pause_search=pause_search,
        withdraw=withdraw,
        seen=_seen(db) if seen is None else seen,
        archive_waiting=archive_waiting,
        base=root,
    )


def _stages(db: sqlite3.Connection) -> dict[str, str]:
    return {r[0]: r[1] for r in db.execute("SELECT fingerprint, stage FROM jobs")}


def _archived(db: sqlite3.Connection) -> set[str]:
    return {r[0] for r in db.execute("SELECT fingerprint FROM jobs WHERE archived_at IS NOT NULL")}


def _run_task(db: sqlite3.Connection, job_id: str) -> None:
    db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES (?, 'prep', 'running')", (job_id,))
    db.commit()


def test_everything_ticked_does_each_step_and_marks(root: Path, db: sqlite3.Connection, popen_calls, notices) -> None:
    _board(db)
    result = _accept(db, root)
    assert (result.outcome, result.pause, result.withdraw_error, result.sweep_failed) == ("done", "done", False, False)
    assert sorted(result.withdrew.changed) == ["a1", "a2"]
    assert result.withdrew.skipped == result.withdrew.not_tried == result.withdrew.already == ()
    assert result.sweep is not None and (result.sweep.outcome, result.sweep.count) == ("done", 2)
    assert result.still_working == 0
    assert _stages(db) == {"win": "offer", "a1": "withdrawn", "a2": "withdrawn", "w1": "scored", "w2": "briefing_ready"}
    assert _archived(db) == {"w1", "w2"}
    assert search_pause.state(root).paused
    assert actions.offer_accepted(db, "id_win")
    assert notices == [] and popen_calls == []
    assert not db.in_transaction
    [event] = _events(root, "offer_accepted")
    assert (event["withdrew"], event["archived"]) == (2, 2)
    assert not {"title", "company", "error", "exception", "failed"} & event.keys()


@pytest.mark.parametrize("step", ["pause_search", "withdraw", "archive_waiting", None])
def test_each_step_runs_alone_and_none_ticked_writes_only_the_mark(
    root: Path, db: sqlite3.Connection, step: str | None
) -> None:
    _board(db)
    before = _dump(db)
    ticked = {name: name == step for name in ("pause_search", "withdraw", "archive_waiting")}
    assert _accept(db, root, **ticked).outcome == "done"
    assert search_pause.state(root).paused is (step == "pause_search")
    assert (_stages(db)["a1"] == "withdrawn") is (step == "withdraw")
    assert _archived(db) == ({"w1", "w2"} if step == "archive_waiting" else set())
    assert actions.offer_accepted(db, "id_win")
    if step is None:
        after = _dump(db)
        assert after["jobs"] == before["jobs"]
        assert len(after["audit_log"]) == len(before["audit_log"]) + 1


def test_the_steps_run_in_order_and_the_mark_is_last(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _board(db)
    calls: list[str] = []

    def spy(owner, name: str) -> None:
        real = getattr(owner, name)

        def wrapped(*args, **kwargs):
            calls.append(name)
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, wrapped)

    spy(actions, "open_applications")
    spy(search_pause, "pause")
    spy(actions, "request_bulk")
    spy(actions, "request_archive_sweep")
    spy(actions, "_write_accept_mark")
    seen = _seen(db)
    calls.clear()
    _accept(db, root, seen=seen)
    assert calls == ["open_applications", "pause", "request_bulk", "request_archive_sweep", "_write_accept_mark"]


def _nothing_done(root: Path, db: sqlite3.Connection, before: dict) -> None:
    assert _dump(db) == before
    assert not search_pause.state(root).paused
    assert _events(root, "bulk_action") == [] and _events(root, "archive_sweep") == []
    assert not db.in_transaction


@pytest.mark.parametrize("case", ["already", "wrong_stage", "not_found", "changed", "busy"])
def test_a_refusal_before_the_steps_writes_nothing(root: Path, db: sqlite3.Connection, case: str) -> None:
    _board(db)
    seen = _seen(db)
    fingerprint = "win"
    if case == "already":
        actions._write_accept_mark(db, "id_win")
    elif case == "wrong_stage":
        fingerprint = "a1"
    elif case == "not_found":
        fingerprint = "nope"
    elif case == "changed":
        seen = "0" * 16
    before = _dump(db)
    other = _connect(root)
    try:
        if case == "busy":
            other.execute("BEGIN IMMEDIATE")
        result = _accept(db, root, seen=seen, fingerprint=fingerprint)
    finally:
        other.rollback()
        other.close()
    assert result == actions.AcceptResult(case)  # type: ignore[arg-type]
    _nothing_done(root, db, before)


@pytest.mark.parametrize(
    "move",
    [
        "UPDATE jobs SET archived_at='2026-02-01' WHERE fingerprint='a1'",
        "UPDATE jobs SET stage='interview' WHERE fingerprint='a1'",
        None,
    ],
    ids=["archived", "moved", "added"],
)
def test_a_list_that_moved_since_the_page_loaded_is_changed(
    root: Path, db: sqlite3.Connection, move: str | None
) -> None:
    _board(db)
    seen = _seen(db)
    if move is None:
        _job(db, "applied", fp="late")
    else:
        db.execute(move)
        db.commit()
    before = _dump(db)
    assert _accept(db, root, seen=seen).outcome == "changed"
    _nothing_done(root, db, before)


def test_with_withdrew_unticked_any_seen_proceeds(root: Path, db: sqlite3.Connection) -> None:
    _board(db)
    result = _accept(db, root, withdraw=False, seen="garbage")
    assert result.outcome == "done" and result.withdrew == actions.BulkResult()
    assert (_stages(db)["a1"], _stages(db)["a2"]) == ("applied", "interview")


def test_an_application_added_while_the_flow_runs_is_not_withdrawn(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _board(db)
    real = search_pause.pause

    def pause_and_add(base):
        _job(db, "applied", fp="late")
        return real(base)

    monkeypatch.setattr(search_pause, "pause", pause_and_add)
    assert sorted(_accept(db, root).withdrew.changed) == ["a1", "a2"]
    assert _stages(db)["late"] == "applied"


def test_a_refused_withdrew_is_skipped_and_the_rest_go_on(root: Path, db: sqlite3.Connection) -> None:
    _board(db)
    _run_task(db, "id_a1")
    result = _accept(db, root)
    assert (result.withdrew.skipped, result.withdrew.changed) == (("a1",), ("a2",))
    assert result.outcome == "done" and _stages(db)["a1"] == "applied"


def test_one_that_passed_after_the_pre_check_is_skipped(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _board(db)
    real = search_pause.pause

    def pause_and_pass(base):
        actions.request_not_selected(db, "a1", "no")
        return real(base)

    monkeypatch.setattr(search_pause, "pause", pause_and_pass)
    assert _accept(db, root).withdrew.skipped == ("a1",)
    assert _stages(db)["a1"] == "not_selected"


@pytest.mark.parametrize(
    "move",
    ["UPDATE jobs SET stage='interview' WHERE id='id_a1'", "UPDATE jobs SET archived_at='2026-02-01' WHERE id='id_a1'"],
    ids=["moved-on", "archived"],
)
@pytest.mark.parametrize("when", ["after-the-pre-check", "just-before-the-write"])
def test_one_that_is_not_as_the_page_showed_it_is_skipped(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, move: str, when: str
) -> None:
    _board(db)
    _change_during_the_run(monkeypatch, root, move, when, "id_a1")
    result = _accept(db, root)
    assert (result.withdrew.skipped, result.withdrew.changed) == (("a1",), ("a2",))
    assert _stages(db)["a1"] != "withdrawn"
    assert (result.outcome, result.withdraw_error) == ("done", False)


def _change_during_the_run(monkeypatch: pytest.MonkeyPatch, root: Path, sql: str, when: str, target_id: str) -> None:
    """Run ``sql`` on another connection: in the pause step, or between the read and the write of one withdrawal."""

    def change() -> None:
        other = _connect(root)
        try:
            other.execute(sql)
            other.commit()
        finally:
            other.close()

    if when == "after-the-pre-check":
        real_pause = search_pause.pause

        def pause(base):
            change()
            return real_pause(base)

        monkeypatch.setattr(search_pause, "pause", pause)
    else:
        real_transition = actions._transition_stage

        def transition(conn, job, *args, **kwargs):
            if job["id"] == target_id:
                change()
            return real_transition(conn, job, *args, **kwargs)

        monkeypatch.setattr(actions, "_transition_stage", transition)


@pytest.mark.parametrize(
    "move",
    [
        "UPDATE jobs SET stage='interview' WHERE id='id_win'",
        "UPDATE jobs SET archived_at='2026-02-01' WHERE id='id_win'",
    ],
    ids=["left-offer", "archived"],
)
def test_nothing_more_is_withdrawn_or_archived_once_the_accepted_job_is_not_an_open_offer(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, move: str
) -> None:
    _board(db)  # a1 is withdrawn first; the job goes just before the write of a2
    order = [r["fingerprint"] for r in actions.open_applications(db, "id_win")]
    assert order == ["a1", "a2"]
    _change_during_the_run(monkeypatch, root, move, "just-before-the-write", "id_a2")
    result = _accept(db, root)
    assert (result.withdrew.changed, result.withdrew.skipped) == (("a1",), ("a2",))
    assert _stages(db)["a2"] == "interview"
    assert result.sweep is None and result.sweep_failed is False
    assert not {"w1", "w2"} & _archived(db)
    assert result.outcome == "wrong_stage" and _marks(db, "id_win") == []


def test_two_offers_accepted_at_once_do_not_withdraw_each_other(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _board(db)
    _job(db, "offer", fp="win2")
    seen = {fp: actions.applications_digest(actions.open_applications(db, f"id_{fp}")) for fp in ("win", "win2")}
    both_past_the_pre_check = threading.Barrier(2, timeout=60)
    real = actions.request_bulk

    def together(*args, **kwargs):
        both_past_the_pre_check.wait()
        return real(*args, **kwargs)

    monkeypatch.setattr(actions, "request_bulk", together)

    def post(fp: str) -> actions.AcceptResult:
        conn = _connect(root, timeout=60)
        try:
            return _accept(conn, root, seen=seen[fp], fingerprint=fp)
        finally:
            conn.close()

    with ThreadPoolExecutor(2) as pool:
        results = dict(zip(seen, pool.map(post, seen), strict=True))

    stages = _stages(db)
    [kept] = [fp for fp in seen if stages[fp] == "offer"]
    [lost] = set(seen) - {kept}
    assert stages[lost] == "withdrawn"
    assert (results[kept].outcome, results[lost].outcome) == ("done", "wrong_stage")
    assert kept in results[lost].withdrew.skipped
    assert actions.offer_accepted(db, f"id_{kept}") and _marks(db, f"id_{lost}") == []


def test_one_withdrawn_by_someone_else_counts_as_changed(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _board(db)
    real = search_pause.pause

    def pause_and_withdraw(base):
        actions.request_withdraw(db, "a1", notify=False)
        return real(base)

    monkeypatch.setattr(search_pause, "pause", pause_and_withdraw)
    withdrew = _accept(db, root).withdrew
    assert sorted(withdrew.changed) == ["a1", "a2"] and withdrew.already == ()


def test_running_prep_is_left_and_counted(root: Path, db: sqlite3.Connection) -> None:
    _board(db)
    _run_task(db, "id_w1")
    _job(db, "prep_in_progress", fp="p")
    result = _accept(db, root)
    assert result.sweep is not None and result.sweep.count == 1
    assert result.still_working == 2
    assert _archived(db) == {"w2"}


def test_more_than_one_chunk_is_withdrawn(root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    _board(db)
    for i in range(3):
        _job(db, "applied", fp=f"x{i}")
    monkeypatch.setattr(actions, "BULK_CAP", 2)
    result = _accept(db, root)
    assert len(result.withdrew.changed) == 5 and result.withdrew.not_tried == ()
    assert len(_events(root, "bulk_action")) == 3


@pytest.mark.parametrize(
    ("error", "is_error", "reason"),
    [(sqlite3.OperationalError("database is locked"), False, "locked"), (RuntimeError("boom"), True, "RuntimeError")],
    ids=["locked", "other"],
)
def test_a_failure_part_way_through_withdrawing_leaves_the_other_steps_done(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, error: Exception, is_error: bool, reason: str
) -> None:
    _board(db)
    for i in range(3):
        _job(db, "applied", fp=f"x{i}")
    monkeypatch.setattr(actions, "BULK_CAP", 2)
    real = actions.request_withdraw
    seen_calls: list[str] = []

    def fail_third(conn, fp, **kwargs):
        seen_calls.append(fp)
        if len(seen_calls) == 4:
            raise error
        return real(conn, fp, **kwargs)

    monkeypatch.setattr(actions, "request_withdraw", fail_third)
    result = _accept(db, root)
    assert len(seen_calls) == 4  # no later chunk is tried
    assert sorted(result.withdrew.changed) == sorted(seen_calls[:3])
    assert len(result.withdrew.not_tried) == 2 and not set(result.withdrew.not_tried) & set(seen_calls[:3])
    assert result.withdraw_error is is_error
    assert (result.outcome, result.pause) == ("done", "done")
    assert _archived(db) == {"w1", "w2"} and actions.offer_accepted(db, "id_win")
    [event] = _events(root, "offer_accept_step_incomplete")
    assert (event["step"], event["reason"]) == ("withdraw", reason)
    assert not {"error", "exception", "failed"} & event.keys()


def test_a_job_refused_before_an_error_in_the_same_chunk_is_skipped_not_untried(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _board(db)
    _job(db, "applied", fp="a3", company="Umbrella")
    _run_task(db, "id_a1")
    real = actions.request_withdraw

    def fail_on_a2(conn, fp, **kwargs):
        if fp == "a2":
            raise RuntimeError("boom")
        return real(conn, fp, **kwargs)

    monkeypatch.setattr(actions, "request_withdraw", fail_on_a2)
    result = _accept(db, root)
    assert (result.withdrew.skipped, result.withdrew.not_tried) == (("a1",), ("a2", "a3"))
    assert result.withdrew.changed == () and result.withdraw_error is True


def test_a_pause_that_cannot_be_written_leaves_the_other_steps_done(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _board(db)

    def boom(base):
        raise OSError("disk full")

    monkeypatch.setattr(search_pause, "pause", boom)
    result = _accept(db, root)
    assert (result.outcome, result.pause) == ("done", "failed")
    assert len(result.withdrew.changed) == 2 and _archived(db) == {"w1", "w2"}
    assert _events(root, "offer_accept_step_incomplete")[0]["step"] == "pause"


def test_a_pause_that_raises_after_writing_is_not_reported_failed(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _board(db)
    real = search_pause.pause

    def write_then_boom(base):
        real(base)
        raise OSError("log full")

    monkeypatch.setattr(search_pause, "pause", write_then_boom)
    assert _accept(db, root).pause == "done"


def test_an_already_paused_search_is_already(root: Path, db: sqlite3.Connection) -> None:
    _board(db)
    since = search_pause.pause(root).since
    assert _accept(db, root).pause == "already"
    assert search_pause.state(root).since == since


@pytest.mark.parametrize("how", ["raises", "locked"])
def test_a_sweep_that_does_not_land_leaves_the_other_steps_done(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    _board(db)

    def fake(*args, **kwargs):
        if how == "raises":
            raise RuntimeError("boom")
        return actions.SweepResult("busy")

    monkeypatch.setattr(actions, "request_archive_sweep", fake)
    result = _accept(db, root)
    assert result.outcome == "done" and actions.offer_accepted(db, "id_win")
    assert len(result.withdrew.changed) == 2 and result.pause == "done"
    assert result.sweep_failed is (how == "raises")
    assert (result.sweep is None) is (how == "raises")
    assert _events(root, "offer_accept_step_incomplete")[0]["step"] == "archive"


def test_two_posts_at_once_make_one_mark_and_one_batch(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _board(db)
    seen = _seen(db)
    both_past_the_pre_check = threading.Barrier(2, timeout=60)
    real = actions.request_bulk

    def together(*args, **kwargs):
        both_past_the_pre_check.wait()
        return real(*args, **kwargs)

    monkeypatch.setattr(actions, "request_bulk", together)

    def post(_: int) -> actions.AcceptResult:
        conn = _connect(root, timeout=60)
        try:
            return _accept(conn, root, seen=seen)
        finally:
            conn.close()

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(post, range(2)))

    assert [r.outcome for r in results] == ["done", "done"]
    assert [m[:2] for m in _marks(db, "id_win")] == [("0", "1")]
    batches = db.execute("SELECT DISTINCT archive_batch FROM jobs WHERE archive_batch IS NOT NULL").fetchall()
    assert len(batches) == 1
    for job_id in ("id_a1", "id_a2"):
        [n] = db.execute(
            "SELECT COUNT(*) FROM audit_log WHERE job_id=? AND field_changed='stage' AND new_value='withdrawn'",
            (job_id,),
        ).fetchone()
        assert n == 1


def test_a_crash_before_the_mark_is_completed_by_a_second_run(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _board(db)
    old_seen = _seen(db)

    def crash(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(actions, "request_archive_sweep", crash)
        with pytest.raises(KeyboardInterrupt):
            _accept(db, root)
    assert not actions.offer_accepted(db, "id_win")
    assert _stages(db)["a1"] == "withdrawn" and _archived(db) == set()
    assert _accept(db, root, seen=old_seen).outcome == "changed"  # the old form: the list has moved
    result = _accept(db, root)  # the reloaded page
    assert result.outcome == "done" and result.withdrew.changed == ()
    assert _archived(db) == {"w1", "w2"} and actions.offer_accepted(db, "id_win")


def test_a_locked_mark_is_busy_and_a_retry_completes(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _board(db)
    other = _connect(root)
    real = actions.request_archive_sweep

    def sweep_then_lock(*args, **kwargs):
        result = real(*args, **kwargs)
        other.execute("BEGIN IMMEDIATE")
        return result

    try:
        with monkeypatch.context() as patched:
            patched.setattr(actions, "request_archive_sweep", sweep_then_lock)
            result = _accept(db, root)
    finally:
        other.rollback()
        other.close()
    assert result.outcome == "busy" and not actions.offer_accepted(db, "id_win")
    assert len(result.withdrew.changed) == 2 and result.sweep is not None and result.sweep.count == 2
    assert _events(root, "offer_accept_step_incomplete")[0]["step"] == "mark"
    assert _events(root, "offer_accepted") == []
    assert _accept(db, root).outcome == "done"
    assert actions.offer_accepted(db, "id_win")


def test_a_job_that_left_offer_during_the_steps_gets_no_mark(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _board(db)
    real = search_pause.pause

    def pause_and_leave(base):
        actions.request_not_selected(db, "win", "no")
        return real(base)

    monkeypatch.setattr(search_pause, "pause", pause_and_leave)
    result = _accept(db, root)
    assert result.outcome == "wrong_stage" and _marks(db, "id_win") == []
    assert result.withdrew.changed == () and sorted(result.withdrew.skipped) == ["a1", "a2"]
    assert result.sweep is None and _archived(db) == set()
    assert [e["step"] for e in _events(root, "offer_accept_step_incomplete")] == ["archive", "mark"]


def test_the_pre_check_and_the_mark_each_hold_the_write_lock_while_they_look(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the lock another request could move the job between the look and what follows it."""
    _board(db)
    seen = _seen(db)
    other = _connect(root, timeout=0)
    others_write: list[str] = []
    real = actions._accept_refusal

    def look(conn, job_id):
        answer = real(conn, job_id)
        try:
            other.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            others_write.append(str(exc))
        else:
            other.rollback()
            others_write.append("got the lock")
        return answer

    monkeypatch.setattr(actions, "_accept_refusal", look)
    try:
        assert _accept(db, root, seen=seen).outcome == "done"
    finally:
        other.close()
    assert others_write == ["database is locked"] * 2


def test_only_the_listed_applications_and_the_default_lists_change(root: Path, db: sqlite3.Connection) -> None:
    _board(db)
    archived, dupe = {"archived_at": "2026-02-01T00:00:00"}, {"dupe_of": "id_x"}
    _job(db, "applied", fp="open_archived", **archived)
    _job(db, "applied", fp="open_dupe", **dupe)
    _job(db, "scored", fp="waiting_archived", **archived)
    _job(db, "scored", fp="waiting_dupe", **dupe)
    _job(db, "withdrawn_fallback", fp="backup")
    _job(db, "waitlisted", fp="later")
    _job(db, "not_selected", fp="passed")
    _job(db, "rejected", fp="rejected")

    def rows() -> dict[str, tuple]:
        return {r["fingerprint"]: tuple(r) for r in db.execute("SELECT * FROM jobs")}

    before, history = rows(), len(_dump(db)["audit_log"])
    result = _accept(db, root)
    after = rows()
    assert result.outcome == "done"
    assert sorted(result.withdrew.changed) == ["a1", "a2"] and result.withdrew.skipped == ()
    assert result.sweep is not None and result.sweep.count == 2
    assert {fp for fp in before if before[fp] != after[fp]} == {"a1", "a2", "w1", "w2"}
    assert (_stages(db)["a1"], _stages(db)["a2"]) == ("withdrawn", "withdrawn")
    assert _archived(db) == {"open_archived", "waiting_archived", "w1", "w2"}
    changed_ids = {r[0] for r in db.execute("SELECT job_id FROM audit_log ORDER BY id LIMIT -1 OFFSET ?", (history,))}
    assert changed_ids == {"id_a1", "id_a2", "id_w1", "id_w2", "id_win"}


def test_an_old_tab_cannot_pause_a_resumed_search(root: Path, db: sqlite3.Connection) -> None:
    _board(db)
    seen = _seen(db)
    _accept(db, root)
    search_pause.resume(root)
    assert _accept(db, root, seen=seen).outcome == "already"
    assert not search_pause.state(root).paused


def test_accepting_changes_no_feedback_and_no_outcome(root: Path, db: sqlite3.Connection) -> None:
    _board(db)
    feedback = _dump(db)["feedback_log"]
    before = outcomes.job_outcomes(db)
    _accept(db, root)
    assert _dump(db)["feedback_log"] == feedback
    assert outcomes.job_outcomes(db) == before


def test_an_open_transaction_is_refused(root: Path, db: sqlite3.Connection) -> None:
    _board(db)
    seen = _seen(db)
    db.execute("BEGIN")
    with pytest.raises(RuntimeError):
        _accept(db, root, seen=seen)
    db.rollback()


# ── the prep queue (#1523) ───────────────────────────────────────────────────


def _queue(db: sqlite3.Connection, fp: str, action: str = "research", hold: str | None = None) -> None:
    db.execute("INSERT INTO prep_queue (job_id, action, hold_reason) VALUES (?, ?, ?)", (f"id_{fp}", action, hold))
    db.commit()


def _queue_rows(db: sqlite3.Connection) -> list[tuple]:
    return [(r.job_id, r.action, r.hold_reason) for r in prep_queue.rows(db)]


def _waiting_preps(db: sqlite3.Connection) -> None:
    """One job in line, one held, and one set aside whose "Bring back and research" waits."""
    _job(db, "offer", fp="win")
    _job(db, "scored", fp="line")
    _job(db, "briefing_ready", fp="held")
    _job(db, "waitlisted", fp="later")
    _queue(db, "line")
    _queue(db, "held", "write", "budget")
    _queue(db, "later", "bring_back")


def test_accepting_with_nothing_ticked_empties_the_queue_and_changes_no_job(
    root: Path, db: sqlite3.Connection, popen_calls
) -> None:
    _waiting_preps(db)
    before = _stages(db)

    result = _accept(db, root, pause_search=False, withdraw=False, archive_waiting=False)

    assert result.outcome == "done"
    assert _queue_rows(db) == []
    assert _stages(db) == before and _archived(db) == set()
    assert popen_calls == []
    [event] = _events(root, "offer_accepted")
    assert event["queue_cleared"] == 3


def test_the_queue_is_empty_before_the_first_step_runs(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _waiting_preps(db)
    seen: list[list[tuple]] = []
    real = actions._accept_pause

    def pause(*args: object) -> object:
        other = _connect(root)
        try:
            seen.append(_queue_rows(other))
        finally:
            other.close()
        return real(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(actions, "_accept_pause", pause)
    assert _accept(db, root).outcome == "done"
    assert seen == [[]]  # committed: another connection already sees an empty queue


def test_the_cleared_queue_is_logged_even_when_the_mark_then_fails(
    root: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _waiting_preps(db)
    monkeypatch.setattr(actions, "_write_accept_mark", lambda *_: actions.ActionResult("busy"))

    assert _accept(db, root).outcome == "busy"

    [event] = _events(root, "offer_accept_queue_cleared")
    assert (event["job_id"], event["count"]) == ("id_win", 3)


def test_an_empty_queue_logs_no_clearing(root: Path, db: sqlite3.Connection) -> None:
    _job(db, "offer", fp="win")
    assert _accept(db, root).outcome == "done"
    assert _events(root, "offer_accept_queue_cleared") == []


@pytest.mark.parametrize("case", ["already", "wrong_stage", "not_found", "changed", "busy"])
def test_a_refused_accept_keeps_the_queue(root: Path, db: sqlite3.Connection, case: str) -> None:
    _board(db)
    _job(db, "scored", fp="line")
    _queue(db, "line")
    seen = _seen(db)
    fingerprint = "win"
    if case == "already":
        actions._write_accept_mark(db, "id_win")
    elif case == "wrong_stage":
        fingerprint = "a1"
    elif case == "not_found":
        fingerprint = "nope"
    elif case == "changed":
        seen = "0" * 16
    other = _connect(root)
    try:
        if case == "busy":
            other.execute("BEGIN IMMEDIATE")
        result = _accept(db, root, seen=seen, fingerprint=fingerprint)
    finally:
        other.rollback()
        other.close()
    assert result == actions.AcceptResult(case)  # type: ignore[arg-type]
    assert _queue_rows(db) == [("id_line", "research", None)]
    assert not db.in_transaction


@pytest.mark.parametrize("accept", [False, True], ids=["control", "accepted"])
def test_no_waiting_job_starts_after_an_accept(
    root: Path, db: sqlite3.Connection, popen_calls, monkeypatch: pytest.MonkeyPatch, accept: bool
) -> None:
    """The control shows the same row does start when the offer is not accepted."""
    monkeypatch.setattr(free_mode, "credit_used_up", lambda _kinds: False)
    _job(db, "offer", fp="win")
    _job(db, "scored", fp="line")
    _queue(db, "line")
    queue_id = prep_queue.rows(db)[0].id

    if accept:
        assert _accept(db, root, pause_search=False, withdraw=False, archive_waiting=False).outcome == "done"
        # A pass that read the row before the accept cannot claim from it either.
        assert actions.request_prep(db, "line", queue_id=queue_id).outcome == "lost_race"
    passed = actions.start_queued_preps(db)

    assert passed.started == (() if accept else ("id_line",))
    assert len(popen_calls) == (0 if accept else 1)
