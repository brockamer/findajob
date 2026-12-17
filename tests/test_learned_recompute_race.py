"""Two learning passes on two connections: the later commit never ranks from older history (#1391).

Made-up companies only.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from findajob import audit, scoring_loop
from findajob.actions import un_reject_job
from findajob.scoring_loop import recompute
from tests.conftest import init_test_db

SCOPES = {"Skills Mismatch": "role"}
PAUSE_S = 10.0  # how long pass A waits for B before it writes anyway


def _job(conn: sqlite3.Connection, jid: str, **cols: object) -> None:
    values: dict[str, object] = {
        "id": jid,
        "fingerprint": f"fp-{jid}",
        "url": f"https://example.com/{jid}",
        "title": "Grant Writer",
        "company": "Northwind Analytics",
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


def _reject(conn: sqlite3.Connection, jid: str, company: str) -> None:
    _job(conn, jid, company=company, stage="rejected", reject_reason="Skills Mismatch")
    conn.execute(
        "INSERT INTO feedback_log (job_id, title, company, reject_reason, created_at) VALUES (?, ?, ?, ?, ?)",
        (jid, "Grant Writer", company, "Skills Mismatch", "2026-12-10 10:00:00"),
    )


@pytest.mark.parametrize("journal_mode", ["wal", "delete"])
def test_a_pass_paused_after_its_history_read_never_undoes_an_un_reject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, journal_mode: str
) -> None:
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    seed = sqlite3.connect(db)
    seed.execute(f"PRAGMA journal_mode={journal_mode}")
    _reject(seed, "r1", "Riverbend Clinic")
    _reject(seed, "r2", "Copperline Utilities")
    _job(seed, "j1")  # AI score 8; two similar rejects would lower it, one would not
    seed.commit()
    seed.close()

    conn_a = sqlite3.connect(db, timeout=10, check_same_thread=False)
    conn_b = sqlite3.connect(db, timeout=10, check_same_thread=False)
    conn_b.row_factory = sqlite3.Row
    loaded, go = threading.Event(), threading.Event()
    errors: list[BaseException] = []
    a_loads: list[int] = []
    real_load = scoring_loop.load_history

    def paused_load(conn, **kw):  # type: ignore[no-untyped-def]
        history = real_load(conn, **kw)
        if conn is conn_a and not conn.in_transaction:  # A's ranking read, not its check under the lock
            loaded.set()
            go.wait(PAUSE_S)  # B un-rejects and recomputes here, if A lets it
        return history

    real_pass = scoring_loop.run_shadow_pass

    def counting_pass(conn, *a, **kw):  # type: ignore[no-untyped-def]
        if conn is conn_a:
            a_loads.append(1)
        return real_pass(conn, *a, **kw)

    monkeypatch.setattr(scoring_loop, "load_history", paused_load)
    monkeypatch.setattr(scoring_loop, "run_shadow_pass", counting_pass)

    def run(conn: sqlite3.Connection, at: str) -> None:
        recompute(conn, mode="on", profile_text="", scopes=SCOPES, now=datetime.now(UTC), at=at)

    def pass_a() -> None:
        try:
            run(conn_a, "end")
        except BaseException as exc:  # noqa: BLE001 - reported by the assert below
            errors.append(exc)

    def operator_b() -> None:
        try:
            r1 = conn_b.execute("SELECT * FROM jobs WHERE id='r1'").fetchone()
            un_reject_job(conn_b, r1, overwrite_fields={}, expect_stage="rejected")
            run(conn_b, "web")  # the web hook's recompute
        except BaseException as exc:  # noqa: BLE001 - reported by the assert below
            errors.append(exc)
        finally:
            go.set()

    a = threading.Thread(target=pass_a)
    a.start()
    assert loaded.wait(10)
    b = threading.Thread(target=operator_b)
    b.start()
    a.join(30)
    b.join(30)
    assert not a.is_alive() and not b.is_alive()
    assert errors == []

    check = sqlite3.connect(db)
    try:
        assert check.execute("SELECT COUNT(*) FROM feedback_log").fetchone()[0] == 1
        # One similar reject left: the job is back at (or never left) its AI score.
        assert check.execute("SELECT relevance_score FROM jobs WHERE id='j1'").fetchone()[0] == 8
        assert len(a_loads) == 2  # A saw B's un-reject, dropped its ranking and ranked again from fresh history
    finally:
        check.close()
        conn_a.close()
        conn_b.close()


def test_a_pass_overtaken_on_every_try_writes_no_score(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    log = tmp_path / "events.jsonl"
    monkeypatch.setattr(audit, "LOG_PATH", str(log))
    conn = sqlite3.connect(db)
    _reject(conn, "r1", "Riverbend Clinic")
    _reject(conn, "r2", "Copperline Utilities")
    _job(conn, "j1")
    conn.commit()
    other = sqlite3.connect(db)
    loads: list[int] = []
    real_load = scoring_loop.load_history

    def overtaken_load(c, **kw):  # type: ignore[no-untyped-def]
        history = real_load(c, **kw)
        if not c.in_transaction:  # a ranking read: another connection then adds a reject the ranking did not see
            loads.append(1)
            n = len(loads)
            _reject(other, f"x{n}", f"Lakeside Foods {n}")
            other.commit()
        return history

    monkeypatch.setattr(scoring_loop, "load_history", overtaken_load)
    summary = recompute(conn, mode="on", profile_text="", scopes=SCOPES, now=datetime.now(UTC), at="end")
    assert len(loads) == scoring_loop._FRESH_TRIES == 3
    assert (summary.score_writes, summary.evidence) == (0, False)
    assert conn.execute("SELECT relevance_score, shadow_evidence FROM jobs WHERE id='j1'").fetchone() == (8, None)
    assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE changed_by='scorer_loop'").fetchone()[0] == 0
    assert not conn.in_transaction
    events = [json.loads(x) for x in log.read_text().splitlines() if x.strip()]
    assert [e["tries"] for e in events if e["event"] == "learned_recompute_stale"] == [3]
    other.close()
    conn.close()


def test_a_quiet_pass_writes_once_and_leaves_no_transaction_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row  # as the web request and triage connections are
    _reject(conn, "r1", "Riverbend Clinic")
    _reject(conn, "r2", "Copperline Utilities")
    _job(conn, "j1")
    conn.commit()
    summary = recompute(conn, mode="on", profile_text="", scopes=SCOPES, now=datetime.now(UTC), at="web")
    assert summary.score_writes == 1
    assert conn.execute("SELECT relevance_score FROM jobs WHERE id='j1'").fetchone()[0] == 7
    assert not conn.in_transaction
    conn.close()


class _CountingConnection(sqlite3.Connection):
    commits = 0

    def commit(self) -> None:
        type(self).commits += 1
        super().commit()


def test_on_commits_its_writes_once_however_many_rows_move(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    conn = sqlite3.connect(db, factory=_CountingConnection)
    _reject(conn, "r1", "Riverbend Clinic")
    _reject(conn, "r2", "Copperline Utilities")
    for i in range(250):
        _job(conn, f"b{i}", company=f"Employer {i}")
    conn.commit()
    _CountingConnection.commits = 0
    summary = recompute(conn, mode="on", profile_text="", scopes=SCOPES, now=datetime.now(UTC), at="end")
    assert summary.score_writes == 250
    # one commit: a batch commit mid-pass would let another writer in before the last score lands
    assert _CountingConnection.commits == 1
    conn.close()


def test_a_retry_reads_the_scopes_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A reject-reasons save lands mid-pass: the retry ranks with the new scopes, not the ones read first."""
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    conn = sqlite3.connect(db)
    _reject(conn, "r1", "Riverbend Clinic")
    _reject(conn, "r2", "Copperline Utilities")
    _job(conn, "j1")
    conn.commit()
    other = sqlite3.connect(db)
    saved = {"scopes": dict(SCOPES)}
    real_load = scoring_loop.load_history

    def save_mid_pass(c, **kw):  # type: ignore[no-untyped-def]
        history = real_load(c, **kw)
        if saved["scopes"]["Skills Mismatch"] == "role":
            saved["scopes"] = {"Skills Mismatch": "none"}  # the operator stops this reason counting
            other.execute("UPDATE jobs SET title = title WHERE id = 'r1'")  # the save's hook commits
            other.commit()
        return history

    monkeypatch.setattr(scoring_loop, "load_history", save_mid_pass)
    recompute(conn, mode="on", profile_text="", scopes=lambda: saved["scopes"], now=datetime.now(UTC), at="end")
    assert conn.execute("SELECT relevance_score FROM jobs WHERE id='j1'").fetchone()[0] == 8
    other.close()
    conn.close()


def test_an_unrelated_commit_between_ranking_and_writing_never_re_ranks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    conn = sqlite3.connect(db)
    _reject(conn, "r1", "Riverbend Clinic")
    _reject(conn, "r2", "Copperline Utilities")
    _job(conn, "j1")
    conn.commit()
    other = sqlite3.connect(db)
    rankings: list[int] = []
    real_rank = scoring_loop.shadow_adjustment

    def ranking(*a, **kw):  # type: ignore[no-untyped-def]
        result = real_rank(*a, **kw)
        rankings.append(1)
        # a cost row from a prep run in another process lands while the pass ranks
        other.execute("INSERT INTO cost_log (job_id, operation, model, cost_usd) VALUES ('j9', 'prep', 'm', 0.01)")
        other.commit()
        return result

    monkeypatch.setattr(scoring_loop, "shadow_adjustment", ranking)
    summary = recompute(conn, mode="on", profile_text="", scopes=SCOPES, now=datetime.now(UTC), at="end")
    assert len(rankings) == 1  # one eligible job, ranked once: no re-rank
    assert summary.score_writes == 1
    assert conn.execute("SELECT relevance_score FROM jobs WHERE id='j1'").fetchone()[0] == 7
    other.close()
    conn.close()


def test_a_raise_under_the_lock_rolls_back_the_pass_own_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    conn = sqlite3.connect(db)
    _reject(conn, "r1", "Riverbend Clinic")
    _reject(conn, "r2", "Copperline Utilities")
    _job(conn, "j1")
    conn.commit()

    def boom(*a, **kw):  # type: ignore[no-untyped-def]
        raise RuntimeError("audit write failed")

    monkeypatch.setattr(scoring_loop, "write_audit", boom)
    history = scoring_loop.load_history(conn, now=datetime.now(UTC), scopes=SCOPES, profile_text="")
    with pytest.raises(RuntimeError, match="audit write failed"):
        scoring_loop.run_shadow_pass(conn, history, mode="on", still_fresh=lambda c: True)
    assert not conn.in_transaction  # the pass closed its own BEGIN IMMEDIATE
    assert conn.execute("SELECT relevance_score FROM jobs WHERE id='j1'").fetchone()[0] == 8
    conn.close()


def test_every_history_read_is_ordered() -> None:
    for sql in (scoring_loop._REJECTS_SQL, scoring_loop._ADVANCES_SQL, scoring_loop._CORPUS_SQL):
        assert "ORDER BY" in sql
