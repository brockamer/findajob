"""findajob.outcomes.job_outcomes: the replay of stage audit rows (#1338, spec 11.4)."""

from __future__ import annotations

import ast
import io
import json
import re
import sqlite3
import tokenize
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import audit
from findajob.onboarding import mark_complete
from findajob.outcomes import OutcomeRecord, job_outcomes
from findajob.scoring_loop import LoopParams, load_history, run_shadow_pass
from findajob.timeutil import parse_utc
from findajob.web.app import create_app
from tests.conftest import init_test_db


@pytest.fixture
def conn(tmp_path):
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    c = sqlite3.connect(db)
    yield c
    c.close()


def _job(conn, jid, stage, title="Widget Program Lead", company="Acme", **cols):
    values = {
        "id": jid,
        "fingerprint": f"fp-{jid}",
        "url": f"https://example.com/{jid}",
        "title": title,
        "company": company,
        "source": "manual",
        "stage": stage,
    }
    values.update(cols)
    names = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    conn.execute(f"INSERT INTO jobs ({names}) VALUES ({marks})", list(values.values()))
    conn.commit()


def _stage(conn, jid, old, new, at, by="system"):
    conn.execute(
        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at, changed_by) "
        "VALUES (?, 'stage', ?, ?, ?, ?)",
        (jid, old, new, at, by),
    )
    conn.commit()


def _d(day: int) -> datetime:
    return datetime(2026, 11, day, 9, 0, 0, tzinfo=UTC)


def _ts(day: int) -> str:
    return f"2026-11-{day:02d} 09:00:00"


def _triples(conn, jid="j1"):
    return [(r.kind, r.at, r.after_interview) for r in job_outcomes(conn) if r.job_id == jid]


def test_interview_stands(conn):
    _job(conn, "j1", "interview")
    _stage(conn, "j1", "applied", "interview", _ts(1))
    assert _triples(conn) == [("interview", _d(1), False)]


def test_un_interview_cancels(conn):
    _job(conn, "j1", "applied")
    _stage(conn, "j1", "applied", "interview", _ts(1))
    _stage(conn, "j1", "interview", "applied", _ts(2), by="user")
    assert _triples(conn) == []


def test_interview_cycle_keeps_latest_entry(conn):
    _job(conn, "j1", "interview")
    _stage(conn, "j1", "applied", "interview", _ts(1))
    _stage(conn, "j1", "interview", "applied", _ts(2), by="user")
    _stage(conn, "j1", "applied", "interview", _ts(3))
    assert _triples(conn) == [("interview", _d(3), False)]


def test_rejection_after_interview(conn):
    _job(conn, "j1", "not_selected")
    _stage(conn, "j1", "applied", "interview", _ts(1))
    _stage(conn, "j1", "interview", "not_selected", _ts(5), by="gmail_rejection_detector")
    assert _triples(conn) == [("employer_rejection", _d(5), True), ("interview", _d(1), False)]


def test_rejection_before_interview(conn):
    _job(conn, "j1", "not_selected")
    _stage(conn, "j1", "applied", "not_selected", _ts(4), by="system")
    assert _triples(conn) == [("employer_rejection", _d(4), False)]


def test_restore_into_interview_does_not_redate_and_undo_after_restore_keeps_interview(conn):
    _job(conn, "j1", "interview")
    _stage(conn, "j1", "applied", "interview", _ts(1))
    _stage(conn, "j1", "interview", "not_selected", _ts(2))
    _stage(conn, "j1", "not_selected", "interview", _ts(3), by="user")
    # After the restore alone: the interview keeps its first date, no rejection stands.
    assert _triples(conn) == [("interview", _d(1), False)]
    # Undo Interview restores the latest old_value, which is not_selected: the row reads
    # interview -> not_selected by 'user'. It reverses the restore and not the employer's
    # interview, so the interview stands and the rejection is recorded again (rules 9, 13).
    _stage(conn, "j1", "interview", "not_selected", _ts(4), by="user")
    conn.execute("UPDATE jobs SET stage='not_selected' WHERE id='j1'")
    conn.commit()
    assert _triples(conn) == [("employer_rejection", _d(4), True), ("interview", _d(1), False)]


def test_undo_interview_after_response_received_cancels_the_interview(conn):
    """#1409: applied -> response_received -> interview, then Undo Interview, which
    restores the latest old_value (response_received). The replay must cancel."""
    _job(conn, "j1", "response_received")
    _stage(conn, "j1", "applied", "response_received", _ts(1))
    _stage(conn, "j1", "response_received", "interview", _ts(2))
    assert _triples(conn) == [("interview", _d(2), False)]
    _stage(conn, "j1", "interview", "response_received", _ts(3), by="user")
    assert _triples(conn) == []


def test_offer_correction_back_to_interview(conn):
    _job(conn, "j1", "interview")
    _stage(conn, "j1", "applied", "offer", _ts(1))
    _stage(conn, "j1", "offer", "interview", _ts(2), by="system")  # what /interview writes
    assert _triples(conn) == [("interview", _d(2), False)]


def test_un_interview_is_decided_by_the_target_stage_not_changed_by(conn):
    # Same transition, either changed_by: an undo into a pre-interview stage cancels.
    for jid, by in (("u1", "user"), ("u2", "system")):
        _job(conn, jid, "applied")
        _stage(conn, jid, "applied", "interview", _ts(1))
        _stage(conn, jid, "interview", "applied", _ts(2), by=by)
        assert _triples(conn, jid) == []


def test_interview_to_prep_in_progress_cancels_nothing(conn):
    # Materials Regenerate claims a job from any stage; it is a rebuild, not an undo.
    _job(conn, "j1", "prep_in_progress")
    _stage(conn, "j1", "applied", "interview", _ts(1))
    _stage(conn, "j1", "interview", "prep_in_progress", _ts(2), by="system")
    assert _triples(conn) == [("interview", _d(1), False)]


def test_offer_to_prep_in_progress_cancels_nothing(conn):
    _job(conn, "j1", "prep_in_progress")
    _stage(conn, "j1", "applied", "offer", _ts(1))
    _stage(conn, "j1", "offer", "prep_in_progress", _ts(2), by="system")
    assert _triples(conn) == [("offer", _d(1), False)]


def test_undo_interview_back_to_offer_reenters_the_offer(conn):
    _job(conn, "j1", "offer")
    _stage(conn, "j1", "applied", "interview", _ts(1))
    _stage(conn, "j1", "interview", "offer", _ts(2))
    _stage(conn, "j1", "offer", "interview", _ts(3))
    _stage(conn, "j1", "interview", "offer", _ts(4), by="user")
    assert _triples(conn) == [("interview", _d(1), False), ("offer", _d(4), False)]


def test_offer_stands(conn):
    _job(conn, "j1", "offer")
    _stage(conn, "j1", "applied", "offer", _ts(1))
    assert _triples(conn) == [("offer", _d(1), False)]


def test_withdrawal_keeps_interview(conn):
    _job(conn, "j1", "withdrawn")
    _stage(conn, "j1", "applied", "interview", _ts(1))
    _stage(conn, "j1", "interview", "withdrawn", _ts(2))
    assert _triples(conn) == [("interview", _d(1), False)]


def test_same_second_tie_breaks_by_id(conn):
    _job(conn, "j1", "applied")
    _stage(conn, "j1", "applied", "interview", _ts(1))
    _stage(conn, "j1", "interview", "applied", _ts(1), by="user")
    assert _triples(conn) == []
    _job(conn, "j2", "interview")
    _stage(conn, "j2", "interview", "applied", _ts(1), by="user")
    _stage(conn, "j2", "applied", "interview", _ts(1))
    assert _triples(conn, "j2") == [("interview", _d(1), False)]


def test_no_audit_history_uses_stage(conn):
    _job(conn, "j1", "interview")
    _job(conn, "j2", "not_selected")
    _job(conn, "j3", "offer")
    _job(conn, "j4", "applied")
    assert _triples(conn, "j1") == [("interview", None, False)]
    assert _triples(conn, "j2") == [("employer_rejection", None, False)]
    assert _triples(conn, "j3") == [("offer", None, False)]
    assert _triples(conn, "j4") == []


def test_synthetic_and_dupe_jobs_are_never_read(conn):
    _job(conn, "s1", "interview", synthetic=1)
    _stage(conn, "s1", "applied", "interview", _ts(1))
    _job(conn, "d1", "interview", dupe_of="j9")
    _stage(conn, "d1", "applied", "interview", _ts(1))
    assert job_outcomes(conn) == ()


def test_sorted_one_record_per_kind(conn):
    _job(conn, "b", "not_selected", title="Gadget Analyst", company="Globex")
    _stage(conn, "b", "applied", "offer", _ts(1))
    _stage(conn, "b", "offer", "interview", _ts(2), by="system")
    _stage(conn, "b", "interview", "offer", _ts(3))
    _stage(conn, "b", "offer", "not_selected", _ts(4))
    _job(conn, "a", "interview")
    _stage(conn, "a", "applied", "interview", _ts(1))
    out = job_outcomes(conn)
    assert [(r.job_id, r.kind) for r in out] == [
        ("a", "interview"),
        ("b", "employer_rejection"),
        ("b", "interview"),
        ("b", "offer"),
    ]
    assert out[0] == OutcomeRecord("a", "Widget Program Lead", "Acme", "interview", _d(1))
    # b: rejected while an offer stood.
    assert out[1].after_interview is True
    assert out[1].title == "Gadget Analyst" and out[1].company == "Globex"


def test_changed_by_is_ignored_for_employer_rejections(conn):
    for i, by in enumerate(["system", "gmail_rejection_detector", "archive_reattribute"]):
        jid = f"n{i}"
        _job(conn, jid, "not_selected")
        _stage(conn, jid, "applied", "not_selected", _ts(3), by=by)
    assert [(r.job_id, r.kind, r.at) for r in job_outcomes(conn)] == [
        ("n0", "employer_rejection", _d(3)),
        ("n1", "employer_rejection", _d(3)),
        ("n2", "employer_rejection", _d(3)),
    ]


def test_archive_reattribute_rejection_after_withdrawn(conn):
    _job(conn, "j1", "not_selected")
    _stage(conn, "j1", "applied", "interview", _ts(1))
    _stage(conn, "j1", "interview", "withdrawn", _ts(2))
    _stage(conn, "j1", "withdrawn", "not_selected", _ts(3), by="archive_reattribute")
    assert _triples(conn) == [("employer_rejection", _d(3), True), ("interview", _d(1), False)]


def test_un_not_selected_cancels_rejection(conn):
    _job(conn, "j1", "applied")
    _stage(conn, "j1", "applied", "not_selected", _ts(1))
    _stage(conn, "j1", "not_selected", "applied", _ts(2), by="user")  # what un_not_selected_job writes
    assert _triples(conn) == []


def test_database_error_propagates(conn):
    conn.execute("DROP TABLE audit_log")
    with pytest.raises(sqlite3.Error):
        job_outcomes(conn)


# --- the real write paths (Task 3) -------------------------------------------


def _insert_route_job(conn, fingerprint, stage, *, synthetic=0):
    jid = fingerprint.replace("fp", "id")
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score, synthetic) "
        "VALUES (?, ?, ?, 'Widget Program Lead', 'Acme', 'test', ?, 8, ?)",
        (jid, fingerprint, f"https://example.com/{fingerprint}", stage, synthetic),
    )
    conn.commit()
    return jid


@pytest.fixture()
def client(tmp_path: Path, monkeypatch) -> TestClient:
    from findajob import actions
    from findajob.db.migrate import apply_pending
    from findajob.web.routes import board_actions

    class _FakePopen:
        pid = 99999

        def __init__(self, args, **_kw):
            pass

    monkeypatch.setattr(board_actions.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))

    db_path = tmp_path / "pipeline.db"
    c = sqlite3.connect(db_path)
    try:
        apply_pending(c)
        _insert_route_job(c, "fp_w", "applied")
        _insert_route_job(c, "fp_s", "applied", synthetic=1)
    finally:
        c.close()

    companies = tmp_path / "companies"
    companies.mkdir()
    mark_complete(tmp_path)
    app = create_app(companies_root=companies, db_path=db_path, base_root=tmp_path)
    tc = TestClient(app, headers={"HX-Request": "true"})
    tc._db_path = db_path  # type: ignore[attr-defined]
    return tc


def _outcomes(client):
    c = sqlite3.connect(client._db_path)
    try:
        return [(r.job_id, r.kind, r.after_interview) for r in job_outcomes(c)]
    finally:
        c.close()


def _post(client, path, **kw):
    resp = client.post(path, **kw)
    assert resp.status_code == 200, (path, resp.status_code, resp.text[:300])
    return resp


def test_route_interview_cycle_leaves_one_standing_interview(client):
    _post(client, "/board/jobs/fp_w/interview")
    _post(client, "/board/jobs/fp_w/un-interview")
    assert _outcomes(client) == []
    _post(client, "/board/jobs/fp_w/interview")
    assert _outcomes(client) == [("id_w", "interview", False)]


def test_route_not_selected_after_interview_then_undone(client):
    _post(client, "/board/jobs/fp_w/interview")
    _post(client, "/board/jobs/fp_w/not-selected")
    assert _outcomes(client) == [("id_w", "employer_rejection", True), ("id_w", "interview", False)]
    _post(client, "/board/jobs/fp_w/un-not-selected")
    assert _outcomes(client) == [("id_w", "interview", False)]


def _at(client, jid, kind):
    c = sqlite3.connect(client._db_path)
    try:
        return [r.at for r in job_outcomes(c) if r.job_id == jid and r.kind == kind][0]
    finally:
        c.close()


def _first_row_at(client, jid, new_value):
    c = sqlite3.connect(client._db_path)
    try:
        ts = c.execute(
            "SELECT changed_at FROM audit_log WHERE job_id=? AND field_changed='stage' AND new_value=? "
            "ORDER BY changed_at, id LIMIT 1",
            (jid, new_value),
        ).fetchone()[0]
    finally:
        c.close()
    return parse_utc(ts)


def test_route_undo_interview_after_un_withdraw_keeps_the_interview(client):
    _post(client, "/board/jobs/fp_w/interview")
    _post(client, "/board/jobs/fp_w/withdraw")
    _post(client, "/board/jobs/fp_w/un-withdraw")
    _post(client, "/board/jobs/fp_w/un-interview")  # restores withdrawn: reverses the restore
    assert _outcomes(client) == [("id_w", "interview", False)]
    assert _at(client, "id_w", "interview") == _first_row_at(client, "id_w", "interview")


def test_route_undo_interview_after_misclick_from_offer_reenters_the_offer(client):
    _post(client, "/board/jobs/fp_w/interview")
    _post(client, "/board/jobs/fp_w/offer")
    _post(client, "/board/jobs/fp_w/interview")  # misclick from offer: corrects the offer away
    _post(client, "/board/jobs/fp_w/un-interview")  # restores offer
    assert _outcomes(client) == [("id_w", "interview", False), ("id_w", "offer", False)]
    assert _at(client, "id_w", "interview") == _first_row_at(client, "id_w", "interview")
    offer_at = _at(client, "id_w", "offer")
    assert offer_at is not None
    c = sqlite3.connect(client._db_path)
    try:
        undo_at = c.execute(
            "SELECT changed_at FROM audit_log WHERE job_id='id_w' AND field_changed='stage' "
            "AND old_value='interview' AND new_value='offer' AND changed_by='user'"
        ).fetchone()[0]
    finally:
        c.close()
    assert offer_at == parse_utc(undo_at)


def test_route_undo_interview_after_un_not_selected_records_the_rejection(client):
    _post(client, "/board/jobs/fp_w/interview")
    _post(client, "/board/jobs/fp_w/not-selected")
    _post(client, "/board/jobs/fp_w/un-not-selected")
    _post(client, "/board/jobs/fp_w/un-interview")  # restores not_selected
    assert _outcomes(client) == [("id_w", "employer_rejection", True), ("id_w", "interview", False)]
    assert _at(client, "id_w", "interview") == _first_row_at(client, "id_w", "interview")


def test_route_regenerate_from_interview_is_refused_and_keeps_the_interview(client):
    """Redo refuses a job at or after applied (#1401): its folder holds the materials actually
    sent. The stage stays at interview and the interview outcome still counts."""
    _post(client, "/board/jobs/fp_w/interview")
    resp = client.post("/materials/fp_w/regenerate", follow_redirects=False)
    assert resp.status_code == 303, resp.text[:300]
    assert resp.headers["location"] == "/materials/fp_w"
    c = sqlite3.connect(client._db_path)
    try:
        assert c.execute("SELECT stage FROM jobs WHERE id='id_w'").fetchone()[0] == "interview"
    finally:
        c.close()
    assert _outcomes(client) == [("id_w", "interview", False)]


def test_route_offer_from_applied(client):
    _post(client, "/board/jobs/fp_w/offer")
    assert _outcomes(client) == [("id_w", "offer", False)]


def test_route_not_selected_from_applied_is_a_rejection_before_interview(client):
    _post(client, "/board/jobs/fp_w/not-selected")
    assert _outcomes(client) == [("id_w", "employer_rejection", False)]


def test_detector_confirm_route_reaches_job_outcomes(client):
    c = sqlite3.connect(client._db_path)
    try:
        c.execute(
            "INSERT INTO rejection_suggestions (gmail_message_id, received_at, sender, subject, body_excerpt, "
            "matched_job_id, match_status, confidence, suggested_reason) "
            "VALUES ('m1', '2026-11-20 10:00:00', 'jobs@acme.example', 'Your application', 'We will not proceed', "
            "'id_w', 'matched', 'high', 'Company passed')"
        )
        c.commit()
        sid = c.execute("SELECT id FROM rejection_suggestions").fetchone()[0]
    finally:
        c.close()
    _post(client, f"/board/rejections-review/{sid}/confirm")
    assert _outcomes(client) == [("id_w", "employer_rejection", False)]
    c = sqlite3.connect(client._db_path)
    try:
        by = c.execute("SELECT changed_by FROM audit_log WHERE job_id='id_w' AND new_value='not_selected'").fetchone()[
            0
        ]
    finally:
        c.close()
    assert by == "gmail_rejection_detector"


def test_synthetic_job_outcomes_are_never_read(client):
    _post(client, "/board/jobs/fp_s/interview")
    c = sqlite3.connect(client._db_path)
    try:
        assert c.execute("SELECT stage FROM jobs WHERE id='id_s'").fetchone()[0] == "interview"
        assert [r for r in job_outcomes(c) if r.job_id == "id_s"] == []
        history = load_history(c, now=datetime.now(UTC), scopes={}, profile_text="")
        assert [a for a in history.advances if a.job_id == "id_s"] == []
    finally:
        c.close()


# --- the writer guard --------------------------------------------------------

_REPO = Path(__file__).resolve().parent.parent


def _callers_of(name: str) -> set[str]:
    """Files under src/ and scripts/ whose code names ``name`` (its own ``def`` excluded).

    Matches real name tokens, so comments and docstrings never count, while an
    alias import (``from m import name as x``) or ``module.name`` still does.
    A ``getattr`` by string is not caught."""
    callers = set()
    for root in ("src", "scripts"):
        for path in (_REPO / root).rglob("*.py"):
            toks = list(tokenize.generate_tokens(io.StringIO(path.read_text(encoding="utf-8")).readline))
            for i, tok in enumerate(toks):
                if tok.type == tokenize.NAME and tok.string == name:
                    prev = toks[i - 1].string if i else ""
                    if prev != "def":
                        callers.add(path.relative_to(_REPO).as_posix())
                        break
    return callers


def _functions_calling(path: Path, name: str) -> set[str]:
    """Functions and methods in ``path`` that refer to ``name``, plus ``<module>`` for a module-level reference."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = set()
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            out |= {f"{node.name}.{m}" for m in _names_referencing(node.body, name)}
    out |= _names_referencing(tree.body, name)
    if _module_level_references(tree.body, name):
        out.add("<module>")
    return out


def _refers_to(sub: ast.AST, name: str) -> bool:
    return (isinstance(sub, ast.Name) and sub.id == name) or (isinstance(sub, ast.Attribute) and sub.attr == name)


def _names_referencing(body: list[ast.stmt], name: str) -> set[str]:
    out = set()
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name != name:
            if any(_refers_to(sub, name) for sub in ast.walk(node)):
                out.add(node.name)
    return out


def _module_level_references(body: list[ast.stmt], name: str) -> bool:
    return any(
        _refers_to(sub, name)
        for node in body
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom))
        for sub in ast.walk(node)
    )


def test_only_operator_routes_reach_handle_not_selected():
    """Every employer rejection is an operator click. The outcome reader ignores
    changed_by on that basis, so a new caller (an automatic one above all) must
    be seen and judged here first.

    Since #1401 the board routes reach ``handle_not_selected`` through one gate
    function per action in ``findajob.actions``, so the guard follows the chain:
    the primitive is called only by those gate functions, and the gate functions
    only by route modules. The job page (``routes/jobs.py``, #1401) is an operator
    route like the board: each of its posts is one click on a button the operator
    pressed. Since #1406 the rejections review reaches it the same way, through
    ``request_record_rejection_email``, which only that module calls."""
    assert _callers_of("handle_not_selected") == {"src/findajob/actions.py"}
    gates = _functions_calling(_REPO / "src/findajob/actions.py", "handle_not_selected")
    assert gates == {"request_not_selected", "request_reattribute", "request_record_rejection_email"}
    for gate in sorted(gates - {"request_record_rejection_email"}):
        assert _callers_of(gate) == {
            "src/findajob/web/routes/board_actions.py",
            "src/findajob/web/routes/jobs.py",
        }, gate
    assert _callers_of("request_record_rejection_email") == {"src/findajob/web/routes/rejections_review.py"}


_NOT_SELECTED_JOBS_UPDATE = re.compile(r"UPDATE\s+jobs\b[^;]*not_selected", re.IGNORECASE | re.DOTALL)
_NOT_SELECTED_AUDIT_CALL = re.compile(r"write_audit\((?:[^()]|\([^()]*\))*['\"]not_selected['\"]", re.DOTALL)


def test_not_selected_guard_patterns_match_a_positive_and_miss_a_negative():
    assert _NOT_SELECTED_JOBS_UPDATE.search("db.execute(\"UPDATE jobs SET stage='not_selected' WHERE id=?\")")
    assert _NOT_SELECTED_JOBS_UPDATE.search("UPDATE jobs\n   SET stage = 'not_selected'")
    assert not _NOT_SELECTED_JOBS_UPDATE.search("SELECT id FROM jobs WHERE stage IN ('not_selected', 'rejected')")
    assert _NOT_SELECTED_AUDIT_CALL.search('write_audit(conn, job["id"], "stage", old, "not_selected", changed_by=x)')
    assert _NOT_SELECTED_AUDIT_CALL.search(
        "write_audit(\n    conn,\n    jid,\n    'stage',\n    'applied',\n    'not_selected',\n)"
    )
    assert not _NOT_SELECTED_AUDIT_CALL.search('write_audit(conn, jid, "stage", "applied", "rejected")')
    assert not _NOT_SELECTED_AUDIT_CALL.search('log_event("x", stage="not_selected")')


def test_rejection_detector_never_writes_not_selected_to_jobs():
    paths = [
        *(_REPO / "src" / "findajob" / "rejection_detector").rglob("*.py"),
        _REPO / "scripts" / "detect_rejections.py",
    ]
    assert len(paths) > 1
    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert not _NOT_SELECTED_JOBS_UPDATE.search(text), path.name


def test_only_actions_writes_a_not_selected_audit_row():
    """``write_audit(... 'not_selected' ...)`` lives in ``findajob.actions`` only, so a new
    writer of an employer rejection cannot bypass the routes' judgement."""
    offenders = []
    for root in ("src", "scripts"):
        for path in (_REPO / root).rglob("*.py"):
            rel = path.relative_to(_REPO).as_posix()
            if rel == "src/findajob/actions.py":
                continue
            if _NOT_SELECTED_AUDIT_CALL.search(path.read_text(encoding="utf-8")):
                offenders.append(rel)
    assert offenders == []


# --- the acceptance test: an outcome changes a result through the real routes (Task 6) ----------


def _untouched_state(conn):
    """What a shadow pass must never change: every job's scores, stage and scorer, and the log row counts."""
    jobs = conn.execute(
        "SELECT id, relevance_score, llm_relevance_score, interview_likelihood, stage, scored_by FROM jobs ORDER BY id"
    ).fetchall()
    counts = {
        t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("audit_log", "feedback_log", "cost_log")
    }
    return {"jobs": jobs, "counts": counts}


def test_an_interview_through_the_routes_changes_the_shadow_result(client):
    v1 = LoopParams(w_interview=1, w_offer=1, w_interview_rejected=1, date_by_outcome=False)
    scopes = {"Skills Mismatch": "role"}
    now = datetime.now(UTC)
    fresh = now.strftime("%Y-%m-%d %H:%M:%S")
    c = sqlite3.connect(client._db_path)
    try:
        for i, company in enumerate(("Initech", "Vandelay", "Hooli", "Wonka")):
            c.execute(
                "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, reject_reason, synthetic) "
                "VALUES (?, ?, ?, 'Widget Program Lead', ?, 'test', 'rejected', 'Skills Mismatch', 0)",
                (f"id_r{i}", f"fp_r{i}", f"https://example.com/r{i}", company),
            )
            c.execute(
                "INSERT INTO feedback_log (job_id, title, company, reject_reason, created_at) "
                "VALUES (?, 'Widget Program Lead', ?, 'Skills Mismatch', ?)",
                (f"id_r{i}", company, fresh),
            )
        c.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, score_status, scored_by, "
            "relevance_score, llm_relevance_score, interview_likelihood, synthetic) "
            "VALUES ('id_j', 'fp_j', 'https://example.com/j', 'Widget Program Lead', 'Globex', 'test', 'scored', "
            "'scored', 'llm', 8, 8, 6, 0)"
        )
        c.commit()
    finally:
        c.close()

    _post(client, "/board/jobs/fp_w/interview")

    c = sqlite3.connect(client._db_path)
    try:
        # The click wrote a fresh audit row; age it a year so the dating matters.
        c.execute("UPDATE audit_log SET changed_at = datetime(changed_at, '-360 days') WHERE job_id = 'id_w'")
        c.commit()
        history = load_history(c, now=now, scopes=scopes, profile_text="")
        assert [(o.job_id, o.kind) for o in history.outcomes] == [("id_w", "interview")]

        def shadow():
            row = c.execute("SELECT shadow_adjustment, shadow_evidence FROM jobs WHERE id = 'id_j'").fetchone()
            return row[0], json.loads(row[1])

        untouched = _untouched_state(c)
        # Not vacuous: it covers the eligible job and the advanced job, and the eligible job has a likelihood.
        assert {r[0] for r in untouched["jobs"]} >= {"id_j", "id_w"}
        assert [r[3] for r in untouched["jobs"] if r[0] == "id_j"] == [6]

        before = run_shadow_pass(c, history, params=v1)
        assert before.written == 1
        delta, ev = shadow()
        assert (delta, ev["status"]) == (-1, "would_lower")

        after = run_shadow_pass(c, history)
        assert after.written == 1
        delta, ev = shadow()
        assert (delta, ev["status"]) == (0, "below_threshold")
        assert [nb["outcome"] for nb in ev["neighbors"] if nb["kind"] == "advance"] == ["interview"]
        events = [json.loads(line) for line in (Path(audit.LOG_PATH)).read_text().splitlines() if line.strip()]
        done = [e for e in events if e["event"] == "shadow_pass_complete"]
        assert [e["outcome_records"] for e in done] == [1, 1]
        # Two passes with an outcome in the history wrote no score, stage, audit, feedback or cost.
        assert _untouched_state(c) == untouched
    finally:
        c.close()


def test_a_pass_builds_the_outcome_levels_once(monkeypatch, tmp_path):
    """The levels depend on the history and params only, so a pass builds them once, not once per job."""
    from findajob import scoring_loop

    calls = []
    real = scoring_loop._outcome_levels

    def counting(outcomes, p):
        calls.append(1)
        return real(outcomes, p)

    monkeypatch.setattr(scoring_loop, "_outcome_levels", counting)
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    init_test_db(tmp_path / "pipeline.db")
    c = sqlite3.connect(tmp_path / "pipeline.db")
    try:
        for i in range(3):
            c.execute(
                "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, score_status, scored_by, "
                "relevance_score, llm_relevance_score, synthetic) "
                "VALUES (?, ?, ?, 'Widget Program Lead', 'Globex', 'test', 'scored', 'scored', 'llm', 8, 8, 0)",
                (f"id_{i}", f"fp_{i}", f"https://example.com/{i}"),
            )
        c.commit()
        history = load_history(c, now=datetime.now(UTC), scopes={}, profile_text="")
        assert run_shadow_pass(c, history).eligible == 3
    finally:
        c.close()
    assert len(calls) == 1
