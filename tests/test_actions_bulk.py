"""``actions.request_bulk``: one batch over the existing per-job gates (#1463).

The batch holds no stage logic, so most tests replace a gate with a recorder and
check what the batch asked of it; a few run the real gates on a migrated database.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from findajob import actions, audit
from findajob.actions import ActionResult, BulkResult
from tests.conftest import init_test_db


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
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, popen_calls) -> Path:
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    (tmp_path / "companies").mkdir()
    return tmp_path


@pytest.fixture()
def db(root: Path) -> sqlite3.Connection:
    path = root / "pipeline.db"
    init_test_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    # Seed jobs a, b, c in stage "scored"; tests reseed through _job for other shapes.
    for fp in "abc":
        _job(conn, "scored", fp=fp)
    yield conn
    conn.close()


def _job(
    db: sqlite3.Connection,
    stage: str,
    *,
    fp: str,
    synthetic: int = 0,
    company: str = "Acme",
) -> str:
    db.execute("DELETE FROM jobs WHERE fingerprint=?", (fp,))
    db.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, "
        "synthetic, relevance_score, reject_reason) "
        "VALUES (?, ?, 'https://x.test', 'Sr Ops', ?, 'test', ?, NULL, ?, 7, '')",
        (f"id_{fp}", fp, company, stage, synthetic),
    )
    db.commit()
    return f"id_{fp}"


def _stage(db: sqlite3.Connection, fp: str) -> str:
    return db.execute("SELECT stage FROM jobs WHERE fingerprint=?", (fp,)).fetchone()[0]


def recorder(monkeypatch: pytest.MonkeyPatch, name: str, outcome: str = "done") -> list[tuple]:
    calls: list[tuple] = []

    def fake(db, fingerprint, *args, **kwargs):
        calls.append((fingerprint, args, kwargs))
        return ActionResult(outcome)

    monkeypatch.setattr(actions, name, fake)
    return calls


@pytest.mark.parametrize(
    ("action", "gate"),
    [
        ("later", "request_waitlist"),
        ("pass", "request_reject"),
        ("withdrew", "request_withdraw"),
        ("archive", "request_archive"),
        ("unarchive", "request_unarchive"),
        ("applied", "request_apply"),
    ],
)
def test_each_action_calls_its_own_gate_once_per_job(monkeypatch, db, action, gate):
    monkeypatch.setattr(actions, "notify_waitlist_resurface", lambda conn, co: None)
    calls = recorder(monkeypatch, gate)
    result = actions.request_bulk(db, action, ["a", "b"], reason="Not relevant" if action == "pass" else None)
    assert [c[0] for c in calls] == ["a", "b"]
    assert result.changed == ("a", "b")
    if action == "pass":
        assert calls[0][1] == ("Not relevant",) and calls[0][2] == {"notify": False}
    if action == "withdrew":
        assert calls[0][1] == () and calls[0][2] == {"notify": False}


def test_a_mixed_batch_changes_the_rest_and_skips_the_refused_job(db):
    _job(db, "applied", fp="b")
    assert actions.request_bulk(db, "later", ["a", "b", "c"]) == BulkResult(changed=("a", "c"), skipped=("b",))
    assert [_stage(db, f) for f in "abc"] == ["waitlisted", "applied", "waitlisted"]


def test_already_counts_as_neither_changed_nor_skipped(db):
    _job(db, "waitlisted", fp="a")
    assert actions.request_bulk(db, "later", ["a", "b"]) == BulkResult(changed=("b",), already=("a",))


def test_an_unknown_job_is_skipped_not_raised(db):
    assert actions.request_bulk(db, "archive", ["nope", "a"]) == BulkResult(changed=("a",), skipped=("nope",))


def test_a_job_findajob_is_researching_is_archived_but_not_moved_to_later(db):
    _job(db, "prep_in_progress", fp="a")
    db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES ('id_a', 'prep_phase_b', 'running')")
    db.commit()
    assert actions.request_bulk(db, "later", ["a"]).skipped == ("a",)
    assert actions.request_bulk(db, "archive", ["a"]).changed == ("a",)


def test_duplicates_are_tried_once(monkeypatch, db):
    calls = recorder(monkeypatch, "request_archive")
    actions.request_bulk(db, "archive", ["a", "a", "b"])
    assert [c[0] for c in calls] == ["a", "b"]


def test_more_than_the_cap_raises_and_tries_nothing(monkeypatch, db):
    calls = recorder(monkeypatch, "request_archive", "not_found")
    with pytest.raises(ValueError):
        actions.request_bulk(db, "archive", [f"f{i}" for i in range(501)])
    assert calls == []
    assert len(actions.request_bulk(db, "archive", [f"f{i}" for i in range(500)]).skipped) == 500


def test_bad_calls_are_refused(db):
    with pytest.raises(ValueError):
        actions.request_bulk(db, "delete", ["a"])
    with pytest.raises(TypeError):
        actions.request_bulk(db, "archive", "abc")
    for blank in (None, "", "   "):
        with pytest.raises(ValueError):
            actions.request_bulk(db, "pass", ["a"], reason=blank)
    db.execute("BEGIN")
    with pytest.raises(RuntimeError):
        actions.request_bulk(db, "archive", ["a"])


def test_a_bulk_pass_writes_feedback_log_for_each_job_exactly_as_a_single_pass(db):
    _job(db, "scored", fp="s")
    _job(db, "scored", fp="c", synthetic=1)
    actions.request_reject(db, "s", "Not relevant")
    result = actions.request_bulk(db, "pass", ["a", "b", "c"], reason="Not relevant")
    assert result.changed == ("a", "b", "c")
    cols = "title, company, relevance_score, reject_reason, jd_excerpt"

    def row(fp):
        return [tuple(r) for r in db.execute(f"SELECT {cols} FROM feedback_log WHERE job_id=?", (f"id_{fp}",))]

    assert row("a") == row("b") == row("s") and len(row("a")) == 1 and row("c") == []


def test_notices_go_once_per_company_after_the_batch(monkeypatch, db):
    _job(db, "scored", fp="c", company="Birch Lane")
    _job(db, "scored", fp="d", company="")
    sent: list[str] = []
    monkeypatch.setattr(actions, "notify_waitlist_resurface", lambda conn, co: sent.append(co))
    actions.request_bulk(db, "pass", ["a", "b", "c", "d"], reason="Not relevant")
    assert sent == ["Acme", "Birch Lane"]


def test_a_waitlisted_job_passed_in_the_same_batch_is_not_in_the_notice(db, popen_calls):
    _job(db, "waitlisted", fp="w")
    actions.request_bulk(db, "pass", ["a", "w"], reason="Not relevant")
    assert [c for c in popen_calls if any("notify.py" in x for x in c)] == []


@pytest.mark.parametrize("action", ["later", "archive", "unarchive"])
def test_actions_without_a_notice_send_none(monkeypatch, db, action):
    sent: list[str] = []
    monkeypatch.setattr(actions, "notify_waitlist_resurface", lambda conn, co: sent.append(co))
    actions.request_bulk(db, action, ["a", "b"])
    assert sent == []


def test_a_locked_database_stops_the_batch_rolls_back_and_reports_the_rest(monkeypatch, db, root):
    real = actions.request_waitlist

    def gate(conn, fp):
        if fp == "b":
            conn.execute("UPDATE jobs SET title='half' WHERE fingerprint='b'")
            raise sqlite3.OperationalError("database is locked")
        return real(conn, fp)

    monkeypatch.setattr(actions, "request_waitlist", gate)
    assert actions.request_bulk(db, "later", ["a", "b", "c"]) == BulkResult(changed=("a",), not_tried=("b", "c"))
    assert not db.in_transaction
    other = sqlite3.connect(root / "pipeline.db")
    try:
        assert other.execute("SELECT title, stage FROM jobs WHERE fingerprint='b'").fetchone() == ("Sr Ops", "scored")
    finally:
        other.close()


def test_another_error_rolls_back_sends_notices_for_jobs_already_changed_and_is_raised(monkeypatch, db, root):
    _job(db, "scored", fp="b", company="Birch Lane")
    sent: list[str] = []
    monkeypatch.setattr(actions, "notify_waitlist_resurface", lambda conn, co: sent.append(co))
    real = actions.request_reject

    def gate(conn, fp, reason, *, notify=True):
        if fp == "b":
            conn.execute("UPDATE jobs SET title='half' WHERE fingerprint='b'")
            raise sqlite3.OperationalError("disk I/O error")
        return real(conn, fp, reason, notify=notify)

    monkeypatch.setattr(actions, "request_reject", gate)
    with pytest.raises(sqlite3.OperationalError):
        actions.request_bulk(db, "pass", ["a", "b"], reason="Not relevant")
    assert sent == ["Acme"]
    assert not db.in_transaction
    other = sqlite3.connect(root / "pipeline.db")
    try:
        assert other.execute("SELECT title FROM jobs WHERE fingerprint='b'").fetchone() == ("Sr Ops",)
    finally:
        other.close()


def test_one_event_logs_the_counts(db, root):
    _job(db, "applied", fp="b")
    actions.request_bulk(db, "later", ["a", "b"])
    ev = [json.loads(line) for line in (root / "events.jsonl").read_text().splitlines() if '"bulk_action"' in line]
    assert len(ev) == 1
    assert {k: ev[0][k] for k in ("action", "changed", "already", "skipped", "not_tried")} == {
        "action": "later",
        "changed": 1,
        "already": 0,
        "skipped": 1,
        "not_tried": 0,
    }


def test_a_failing_notice_never_hides_the_changed_jobs(monkeypatch, db, root):
    def boom(conn, company):
        raise RuntimeError("notify down")

    monkeypatch.setattr(actions, "notify_waitlist_resurface", boom)
    result = actions.request_bulk(db, "pass", ["a", "b"], reason="Not relevant")
    assert result.changed == ("a", "b")
    assert '"bulk_notice_failed"' in (root / "events.jsonl").read_text()


def test_a_notice_lookup_failure_is_logged_with_the_error_type_only(root):
    actions._bulk_notices(object(), ["a"])  # type: ignore[arg-type]
    line = [x for x in (root / "events.jsonl").read_text().splitlines() if "bulk_notice_failed" in x]
    assert len(line) == 1 and json.loads(line[0])["error"] == "AttributeError" and "company" not in line[0]


def test_the_listed_actions_are_exactly_the_gate_map():
    assert actions.BULK_ACTIONS == ("later", "pass", "withdrew", "archive", "unarchive", "applied")
    assert set(actions.BULK_ACTIONS) == set(actions._BULK_GATES)


def test_a_bulk_applied_marks_the_eligible_jobs_and_skips_the_refused_one(db):
    """#1560: each job goes through ``request_apply``; a stage it refuses is skipped, the rest go through."""
    _job(db, "materials_drafted", fp="a")
    _job(db, "interview", fp="b")
    _job(db, "applied", fp="c")
    result = actions.request_bulk(db, "applied", ["a", "b", "c"])
    assert result == BulkResult(changed=("a",), already=("c",), skipped=("b",))
    assert [_stage(db, f) for f in "abc"] == ["applied", "interview", "applied"]
    row = db.execute(
        "SELECT changed_by, date(changed_at) = date('now') FROM audit_log "
        "WHERE job_id='id_a' AND field_changed='stage' AND new_value='applied'"
    ).fetchone()
    assert row is not None and row[0] == "user" and row[1] == 1


def test_notices_false_sends_none_and_the_default_still_sends_one_per_company(monkeypatch, db):
    sent: list[str] = []
    monkeypatch.setattr(actions, "notify_waitlist_resurface", lambda conn, company: sent.append(company))
    for fp, company in [("d", "Acme"), ("e", "Globex"), ("f", "Initech")]:
        _job(db, "applied", fp=fp, company=company)
    assert actions.request_bulk(db, "withdrew", ["d", "e", "f"], notices=False).changed == ("d", "e", "f")
    assert sent == []

    for fp, company in [("d", "Acme"), ("e", "Globex"), ("f", "Initech")]:
        _job(db, "applied", fp=fp, company=company)
    actions.request_bulk(db, "withdrew", ["d", "e", "f"])
    assert sent == ["Acme", "Globex", "Initech"]


def test_a_given_gate_replaces_the_actions_own_gate_for_that_call_only(monkeypatch, db):
    own = recorder(monkeypatch, "request_withdraw")
    answers = {"d": "done", "e": "wrong_stage"}
    result = actions.request_bulk(
        db, "withdrew", ["d", "e"], notices=False, gate=lambda conn, fp, reason: ActionResult(answers[fp])
    )
    assert (result.changed, result.skipped, own) == (("d",), ("e",), [])
    actions.request_bulk(db, "withdrew", ["d"], notices=False)
    assert len(own) == 1
