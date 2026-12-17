"""Web recompute hooks for the learning trial (#1391 Task 7). Made-up companies only."""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from findajob import actions, config_loader, ingest, learned_worker
from findajob import scoring_loop as sl
from tests.conftest import init_test_db

SCOPES = {"Skills Mismatch": "role", "Company Not a Fit": "company"}
COMPANIES = ["Riverbend Clinic", "Copperline Utilities", "Maple Grove Schools"]


@pytest.fixture
def conn(tmp_path, monkeypatch):
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    (tmp_path / "candidate_context").mkdir()
    (tmp_path / "candidate_context" / "profile.md").write_text("Grant writer.\n")
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    monkeypatch.setattr(sl, "load_scorer_scopes", lambda: dict(SCOPES), raising=False)
    monkeypatch.setattr(config_loader, "load_scorer_scopes", lambda: dict(SCOPES))
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "on")
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def _job(conn, jid, company, **cols):
    values = {
        "id": jid,
        "fingerprint": f"fp-{jid}",
        "url": f"https://example.com/{jid}",
        "title": "Grant Writer",
        "company": company,
        "source": "manual",
        "stage": "scored",
        "score_status": "scored",
        "scored_by": "llm",
        "relevance_score": 8,
        "llm_relevance_score": 8,
    }
    values.update(cols)
    conn.execute(
        f"INSERT INTO jobs ({', '.join(values)}) VALUES ({', '.join('?' for _ in values)})", list(values.values())
    )
    conn.commit()


def _reject(conn, jid, company, reason="Skills Mismatch"):
    _job(conn, jid, company, stage="rejected", reject_reason=reason, scored_by="operator")
    conn.execute(
        "INSERT INTO feedback_log (job_id, title, company, reject_reason, created_at) "
        "VALUES (?, 'Grant Writer', ?, ?, ?)",
        (jid, company, reason, datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")),
    )
    conn.commit()


def _recompute_on(conn):
    sl.recompute(
        conn,
        mode="on",
        profile_text="Grant writer.\n",
        scopes=SCOPES,
        now=datetime.now(UTC),
        at="start",
    )


def _score(conn, jid):
    return conn.execute("SELECT relevance_score FROM jobs WHERE id=?", (jid,)).fetchone()[0]


def _lowered_setup(conn):
    for i, c in enumerate(COMPANIES):
        _reject(conn, f"r{i}", c)
    _job(conn, "n1", "Harbor Freight Co")
    _recompute_on(conn)
    assert _score(conn, "n1") < 8  # the setup really lowers the neighbour


def test_un_reject_restores_neighbour_in_same_request(conn):
    _lowered_setup(conn)
    for i in range(len(COMPANIES)):
        res = actions.request_un_reject(conn, f"fp-r{i}")
        assert res.outcome == "done"
    assert learned_worker.wait_idle(10)
    assert _score(conn, "n1") == 8


def test_reason_edit_to_none_scope_restores(conn, monkeypatch):
    _lowered_setup(conn)
    monkeypatch.setitem(SCOPES, "Other Reason", "none")
    for i in range(len(COMPANIES)):
        assert actions.request_change_reject_reason(conn, f"fp-r{i}", "Other Reason").outcome == "done"
    assert learned_worker.wait_idle(10)
    assert _score(conn, "n1") == 8


def test_noop_reason_change_does_not_recompute(conn, monkeypatch):
    _lowered_setup(conn)
    requests = []
    monkeypatch.setattr(learned_worker, "request", lambda *a, **k: requests.append(a))
    actions.request_change_reject_reason(conn, "fp-r0", "Skills Mismatch")
    assert requests == []


def test_scope_edit_restores(conn, monkeypatch):
    _lowered_setup(conn)
    monkeypatch.setitem(SCOPES, "Skills Mismatch", "none")
    actions.recompute_learned_scores(conn)
    assert learned_worker.wait_idle(10)
    assert _score(conn, "n1") == 8


@pytest.mark.parametrize("mode", ["shadow", "off"])
def test_non_on_modes_do_not_recompute(conn, monkeypatch, mode):
    _lowered_setup(conn)
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", mode)
    calls, events = [], []
    monkeypatch.setattr(sl, "recompute", lambda *a, **k: calls.append(1))
    monkeypatch.setattr(actions, "log_event", lambda name, **kw: events.append(name))
    before = _score(conn, "n1")
    for i in range(len(COMPANIES)):
        assert actions.request_un_reject(conn, f"fp-r{i}").outcome == "done"
    assert learned_worker.wait_idle(10)
    assert _score(conn, "n1") == before
    assert calls == []
    assert "learned_recompute_failed" not in events


def test_raising_recompute_still_done_and_logs(conn, monkeypatch):
    _lowered_setup(conn)
    events = []
    monkeypatch.setattr(learned_worker, "log_event", lambda name, **kw: events.append((name, kw)))

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(sl, "recompute", boom)
    assert actions.request_un_reject(conn, "fp-r0").outcome == "done"
    assert learned_worker.wait_idle(10)
    assert any(n == "learned_recompute_failed" and kw["at"] == "web" and "boom" in kw["error"] for n, kw in events)


def test_missing_profile_logs_and_never_raises(conn, monkeypatch):
    _lowered_setup(conn)
    events = []
    monkeypatch.setattr(learned_worker, "log_event", lambda name, **kw: events.append(name))
    (Path(actions.BASE) / "candidate_context" / "profile.md").unlink()
    assert actions.request_un_reject(conn, "fp-r0").outcome == "done"
    assert learned_worker.wait_idle(10)
    assert "learned_recompute_failed" in events


def test_keep_learned_score_triggers_recompute(conn, monkeypatch):
    _lowered_setup(conn)
    calls = []
    monkeypatch.setattr(actions, "recompute_learned_scores", lambda db: calls.append(1))
    assert actions.request_keep_learned_score(conn, "fp-n1").outcome == "done"
    assert calls == [1]


def test_ingest_unreject_restores_neighbour(conn):
    _lowered_setup(conn)
    r = conn.execute("SELECT title, company, location, url FROM jobs WHERE id='r0'").fetchone()
    for i, c in enumerate(COMPANIES):
        res = ingest.ingest_manual_job(
            conn, company=c, title="Grant Writer", url=f"https://example.com/r{i}", source="manual"
        )
        assert res.status == "resurfaced", (res, r)
    assert learned_worker.wait_idle(10)
    assert _score(conn, "n1") == 8


def test_keep_learned_score_survives_its_own_recompute(conn):
    _lowered_setup(conn)
    ai = conn.execute("SELECT llm_relevance_score FROM jobs WHERE id='n1'").fetchone()[0]
    assert actions.request_keep_learned_score(conn, "fp-n1").outcome == "done"  # hands the real recompute to the worker
    assert learned_worker.wait_idle(10)
    row = conn.execute("SELECT relevance_score, scored_by FROM jobs WHERE id='n1'").fetchone()
    assert (row[0], row[1]) == (ai, "operator")


def test_hook_rereads_the_scopes_under_the_lock(conn, monkeypatch):
    """A scope save lands while the hook ranks: the hook must not write the ranking from the old scopes."""
    _lowered_setup(conn)
    current = {"scopes": dict(SCOPES)}
    monkeypatch.setattr(config_loader, "load_scorer_scopes", lambda: dict(current["scopes"]))
    real_load = sl.load_history

    def save_mid_pass(c, **kw):
        history = real_load(c, **kw)
        if not c.in_transaction and current["scopes"]["Skills Mismatch"] == "role":
            current["scopes"] = {**SCOPES, "Skills Mismatch": "none"}  # the file now says this reason does not count
        return history

    monkeypatch.setattr(sl, "load_history", save_mid_pass)
    actions.recompute_learned_scores(conn)
    assert learned_worker.wait_idle(10)
    assert _score(conn, "n1") == 8


def test_hand_off_returns_before_the_pass(conn, monkeypatch):
    _lowered_setup(conn)
    started, release = threading.Event(), threading.Event()

    def blocked(db_path, base):
        started.set()
        release.wait(10)

    monkeypatch.setattr(learned_worker, "_run_pass", blocked)
    try:
        res = actions.request_un_reject(conn, "fp-r0")
        assert res.outcome == "done"
        assert started.wait(5)
        assert learned_worker.wait_idle(0.2) is False  # the pass is still blocked
    finally:
        release.set()
    assert learned_worker.wait_idle(10)


def test_non_on_mode_requests_no_pass(conn, monkeypatch):
    _lowered_setup(conn)
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "shadow")
    requests = []
    monkeypatch.setattr(learned_worker, "request", lambda *a, **k: requests.append(a))
    assert actions.request_un_reject(conn, "fp-r0").outcome == "done"
    assert requests == []
