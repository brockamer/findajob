"""Tests for findajob.triage.company_waits (#1529).

Every scenario uses a real migrated database and a fake LinkedIn get. The fake
proves, on a second connection, that no write transaction is open while a get
runs (#1236), which is the contract the module's docstring states.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from findajob.cleaning import fingerprint, loose_fingerprint
from findajob.timeutil import parse_utc
from findajob.triage import company_waits
from findajob.web.job_actions import set_aside_by_findajob
from tests.conftest import init_test_db

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
FORBIDDEN_KEYS = {"error", "exception", "failed"}


def _url(n: int) -> str:
    return f"https://www.linkedin.com/jobs/view/{4000000000 + n}/"


def _job(url_n=1, title="Senior Widget Engineer", api_id=True, retry=False, location=""):
    job = {
        "title": title,
        "company": "",
        "url": _url(url_n),
        "location": location,
        "source": "gmail_linkedin",
    }
    if api_id:
        job["api_id"] = str(4000000000 + url_n)
    if retry:
        job["_wait_retry"] = True
    return job


def _seed_wait(conn, url, tries=0, first_seen="2026-12-01 00:00:00", title="Senior Widget Engineer"):
    conn.execute(
        "INSERT INTO linkedin_company_waits (url, title, location, api_id, first_seen_at, tries) VALUES (?,?,?,?,?,?)",
        (url, title, "", url.rstrip("/").rsplit("/", 1)[-1], first_seen, tries),
    )
    conn.commit()


def _wait_row(conn, url):
    return conn.execute(
        "SELECT title, location, tries, first_seen_at, last_outcome FROM linkedin_company_waits WHERE url=?",
        (url,),
    ).fetchone()


def _fetch(conn, *, company=None, outcome="no_company", calls):
    path = conn.execute("PRAGMA database_list").fetchone()[2]

    def fake(job):
        calls.append(job["url"])
        other = sqlite3.connect(path, timeout=0, isolation_level=None)
        try:
            other.execute("BEGIN IMMEDIATE")  # raises if a write is open on conn
            other.execute("ROLLBACK")
        finally:
            other.close()
        job["_linkedin_outcome"] = "ok" if company else outcome
        if company:
            job["_linkedin_company"] = company
        return "A usable job description. " * 10

    return fake


def _bare_fetch(job):
    return ""  # sets no _linkedin_outcome


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = Path(tmp_path) / "pipeline.db"
    init_test_db(db)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(company_waits, "log_event", lambda name, **kw: events.append((name, kw)))
    monkeypatch.setattr(company_waits, "_now", lambda: NOW)
    yield conn, events
    conn.close()


def _assert_rejected_shape(conn, job_id):
    row = conn.execute(
        "SELECT stage, status, reject_reason, company, source, fingerprint, loose_fingerprint, "
        "stage_updated, created_at, updated_at FROM jobs WHERE id=?",
        (job_id,),
    ).fetchone()
    assert tuple(row)[:5] == ("rejected", "rejected", "Other", "", "gmail_linkedin")
    assert row["fingerprint"] == fingerprint("Senior Widget Engineer", "", "")
    assert row["loose_fingerprint"] == loose_fingerprint("Senior Widget Engineer", "")
    for column in ("stage_updated", "created_at", "updated_at"):
        assert row[column], column
        assert parse_utc(row[column]) == NOW, column
    audit = [
        (r[0], r[1])
        for r in conn.execute(
            "SELECT old_value, new_value FROM audit_log WHERE job_id=? ORDER BY id", (job_id,)
        ).fetchall()
    ]
    assert audit == [(None, "discovered"), ("discovered", "rejected")]
    assert set_aside_by_findajob(conn, job_id, "rejected", False) is True
    assert conn.execute("SELECT COUNT(*) FROM feedback_log").fetchone()[0] == 0


def _only_job_id(conn):
    rows = conn.execute("SELECT id FROM jobs").fetchall()
    assert len(rows) == 1
    return rows[0][0]


def test_give_up_reason_rules():
    give_up = company_waits.give_up_reason
    assert give_up(2, "2026-12-01 00:00:00", NOW) is None
    assert give_up(3, "2026-12-01 00:00:00", NOW) == "tries"
    assert give_up(0, "2026-10-25 12:00:00", NOW) == "age"
    assert give_up(0, "2026-10-25 12:00:01", NOW) is None
    assert give_up(0, None, NOW) == "age"
    assert give_up(0, "garbage", NOW) == "age"
    assert give_up(5, "2026-01-01 00:00:00", NOW) == "tries"


@pytest.mark.parametrize("outcome", ["refused", "account_error"])
def test_account_wide_failure_waits_without_a_try(env, outcome):
    conn, events = env
    calls: list[str] = []
    job = _job()
    assert company_waits.settle(conn, job, _fetch(conn, outcome=outcome, calls=calls)) == "waiting"
    row = _wait_row(conn, job["url"])
    assert row["tries"] == 0
    assert row["last_outcome"] == outcome
    assert row["first_seen_at"] == "2026-12-09 12:00:00"
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0
    assert len(events) == 1
    name, kw = events[0]
    assert name == "blank_company_waiting"
    assert kw["outcome"] == outcome
    assert kw["tries"] == 0
    assert kw["retry"] is False


def test_missing_outcome_counts_no_try(env):
    conn, events = env
    job = _job()
    assert company_waits.settle(conn, job, _bare_fetch) == "waiting"
    row = _wait_row(conn, job["url"])
    assert row["tries"] == 0
    assert row["last_outcome"] == "account_error"


@pytest.mark.parametrize("outcome", ["no_company", "row_error"])
def test_answer_about_the_row_counts_a_try(env, outcome):
    conn, events = env
    job = _job()
    assert company_waits.settle(conn, job, _fetch(conn, outcome=outcome, calls=[])) == "waiting"
    assert _wait_row(conn, job["url"])["tries"] == 1
    assert _wait_row(conn, job["url"])["last_outcome"] == outcome


def test_retry_adds_to_tries_and_keeps_first_seen(env):
    conn, events = env
    _seed_wait(conn, _url(1), tries=1)
    assert company_waits.settle(conn, _job(retry=True), _fetch(conn, calls=[])) == "waiting"
    row = _wait_row(conn, _url(1))
    assert row["tries"] == 2
    assert row["first_seen_at"] == "2026-12-01 00:00:00"
    assert events[0][0] == "blank_company_waiting"
    assert events[0][1]["retry"] is True


def test_resolved_sets_company_and_jd_and_keeps_the_waits_row(env):
    conn, events = env
    _seed_wait(conn, _url(1), tries=1)
    job = _job(retry=True)
    calls: list[str] = []
    assert company_waits.settle(conn, job, _fetch(conn, company="Example Corp", calls=calls)) == "resolved"
    assert job["company"] == "Example Corp"
    assert job["_prefetched_jd"].startswith("A usable job description.")
    assert _wait_row(conn, _url(1)) is not None  # D5: the caller removes it with its insert
    assert events == []


def test_repeat_url_refreshes_without_a_get(env):
    conn, events = env
    _seed_wait(conn, _url(1), tries=1)
    calls: list[str] = []
    job = _job(title="Senior Widget Engineer II", location="Remote")
    assert company_waits.settle(conn, job, _fetch(conn, company="Example Corp", calls=calls)) == "waiting"
    assert calls == []
    row = _wait_row(conn, _url(1))
    assert (row["title"], row["location"]) == ("Senior Widget Engineer II", "Remote")
    assert row["tries"] == 1
    assert row["first_seen_at"] == "2026-12-01 00:00:00"
    assert conn.in_transaction is False
    assert events == []


def test_same_job_id_under_another_link_refreshes_without_a_get(env):
    """M-2: a fresh alert whose link differs (tracking parameters) but whose LinkedIn job id matches."""
    conn, events = env
    _seed_wait(conn, _url(1), tries=1)
    calls: list[str] = []
    job = _job(title="Senior Widget Engineer II")
    job["url"] = _url(1) + "?refId=abc123"
    assert company_waits.settle(conn, job, _fetch(conn, company="Example Corp", calls=calls)) == "waiting"
    assert calls == []
    assert conn.execute("SELECT COUNT(*) FROM linkedin_company_waits").fetchone()[0] == 1
    row = _wait_row(conn, _url(1))
    assert (row["title"], row["tries"]) == ("Senior Widget Engineer II", 1)
    assert conn.in_transaction is False
    assert events == []


def test_give_up_by_tries(env):
    conn, events = env
    _seed_wait(conn, _url(1), tries=2)
    assert company_waits.settle(conn, _job(retry=True), _fetch(conn, calls=[])) == "rejected"
    job_id = _only_job_id(conn)
    _assert_rejected_shape(conn, job_id)
    assert _wait_row(conn, _url(1)) is None
    assert len(events) == 1
    name, kw = events[0]
    assert name == "blank_company_rejected"
    assert kw["give_up"] == "tries"
    assert kw["tries"] == 3
    assert kw["job_id"] == job_id
    assert kw["source"] == "gmail_linkedin"


def test_give_up_by_age_without_a_get(env):
    conn, events = env
    _seed_wait(conn, _url(1), tries=0, first_seen="2026-10-20 00:00:00")
    calls: list[str] = []
    assert company_waits.settle(conn, _job(retry=True), _fetch(conn, company="Example Corp", calls=calls)) == "rejected"
    assert calls == []
    job_id = _only_job_id(conn)
    _assert_rejected_shape(conn, job_id)
    assert _wait_row(conn, _url(1)) is None
    assert events[0][1]["give_up"] == "age"
    assert events[0][1]["job_id"] == job_id


def test_give_up_by_tries_without_a_get(env):
    conn, events = env
    _seed_wait(conn, _url(1), tries=3)
    calls: list[str] = []
    assert company_waits.settle(conn, _job(retry=True), _fetch(conn, company="Example Corp", calls=calls)) == "rejected"
    assert calls == []
    _assert_rejected_shape(conn, _only_job_id(conn))
    assert events[0][1]["give_up"] == "tries"
    assert events[0][1]["tries"] == 3


def test_retry_row_already_removed_makes_no_get_and_writes_nothing(env):
    conn, events = env
    calls: list[str] = []
    assert company_waits.settle(conn, _job(retry=True), _fetch(conn, company="Example Corp", calls=calls)) == "waiting"
    assert calls == []
    assert conn.execute("SELECT COUNT(*) FROM linkedin_company_waits").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    assert events == []
    assert conn.in_transaction is False


def test_row_inside_the_age_limit_still_gets_its_get(env):
    conn, events = env
    _seed_wait(conn, _url(1), tries=0, first_seen="2026-10-25 12:00:01")
    calls: list[str] = []
    assert company_waits.settle(conn, _job(retry=True), _fetch(conn, company="Example Corp", calls=calls)) == "resolved"
    assert calls == [_url(1)]


def test_no_api_id_rejected_at_once(env):
    conn, events = env
    calls: list[str] = []
    assert company_waits.settle(conn, _job(api_id=False), _fetch(conn, calls=calls)) == "rejected"
    assert calls == []
    assert conn.execute("SELECT COUNT(*) FROM linkedin_company_waits").fetchone()[0] == 0
    job_id = _only_job_id(conn)
    _assert_rejected_shape(conn, job_id)
    assert events[0][1]["give_up"] == "no_api_id"
    assert events[0][1]["tries"] == 0


def test_give_up_with_existing_fingerprint_writes_no_second_row(env):
    conn, events = env
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, loose_fingerprint, url, title, company, location, source, stage) "
        "VALUES ('seeded-1', ?, 'lfp', 'https://example.test/other', 'Senior Widget Engineer', '', '', "
        "'gmail_linkedin', 'discovered')",
        (fingerprint("Senior Widget Engineer", "", ""),),
    )
    conn.commit()
    _seed_wait(conn, _url(2), tries=2)
    assert company_waits.settle(conn, _job(url_n=2, retry=True), _fetch(conn, calls=[])) == "rejected"
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0
    assert _wait_row(conn, _url(2)) is None
    assert len(events) == 1
    name, kw = events[0]
    assert name == "blank_company_rejected"
    assert kw["dupe_of"] == "seeded-1"
    assert "job_id" not in kw
    assert conn.in_transaction is False


def test_count_and_waiting_jobs(env):
    conn, events = env
    _seed_wait(conn, _url(2), first_seen="2026-12-02 00:00:00", title="Second")
    _seed_wait(conn, _url(1), first_seen="2026-12-01 00:00:00", title="First")
    assert company_waits.count_waiting(conn) == 2
    jobs = company_waits.waiting_jobs(conn)
    assert [j["title"] for j in jobs] == ["First", "Second"]
    assert set(jobs[0]) == {"title", "company", "url", "location", "source", "api_id", "_wait_retry"}
    assert jobs[0]["company"] == ""
    assert jobs[0]["source"] == "gmail_linkedin"
    assert jobs[0]["_wait_retry"] is True
    assert jobs[0]["url"] == _url(1)
    assert jobs[0]["api_id"] == "4000000001"


def test_remove_without_commit_joins_the_callers_transaction(env):
    conn, events = env
    _seed_wait(conn, _url(1))
    company_waits.remove(conn, _url(1), commit=False)
    assert conn.in_transaction is True
    conn.rollback()
    assert _wait_row(conn, _url(1)) is not None
    company_waits.remove(conn, _url(1))
    assert _wait_row(conn, _url(1)) is None
    assert conn.in_transaction is False


def test_no_helper_leaves_a_transaction_open(env):
    conn, events = env
    # waiting (new row), waiting (repeat URL), resolved, rejected by tries, rejected without api_id
    assert company_waits.settle(conn, _job(1), _fetch(conn, calls=[])) == "waiting"
    assert conn.in_transaction is False
    assert company_waits.settle(conn, _job(1), _fetch(conn, calls=[])) == "waiting"
    assert conn.in_transaction is False
    _seed_wait(conn, _url(2), tries=1)
    assert company_waits.settle(conn, _job(2, retry=True), _fetch(conn, company="Example Corp", calls=[])) == "resolved"
    assert conn.in_transaction is False
    _seed_wait(conn, _url(3), tries=2)
    assert company_waits.settle(conn, _job(3, retry=True), _fetch(conn, calls=[])) == "rejected"
    assert conn.in_transaction is False
    assert company_waits.settle(conn, _job(4, api_id=False), _fetch(conn, calls=[])) == "rejected"
    assert conn.in_transaction is False
    company_waits.remove(conn, _url(2))
    assert conn.in_transaction is False
    company_waits._refresh(conn, _job(1, title="Renamed"))
    assert conn.in_transaction is False


def test_events_have_no_error_shaped_keys(env):
    conn, events = env
    company_waits.settle(conn, _job(1), _fetch(conn, outcome="row_error", calls=[]))  # waiting, outcome row_error
    _seed_wait(conn, _url(2), tries=2)
    company_waits.settle(conn, _job(2, retry=True), _fetch(conn, calls=[]))  # rejected by tries
    company_waits.settle(conn, _job(3, api_id=False), _fetch(conn, calls=[]))  # rejected, no api id
    _seed_wait(conn, _url(4), tries=0, first_seen="2026-10-20 00:00:00")
    company_waits.settle(conn, _job(4, retry=True), _fetch(conn, calls=[]))  # rejected by age
    # the rows above already wrote this fingerprint, so the next give-up hits the D8 guard
    _seed_wait(conn, _url(5), tries=2)
    company_waits.settle(conn, _job(5, retry=True), _fetch(conn, calls=[]))  # D8 duplicate fingerprint
    assert [n for n, _ in events] == ["blank_company_waiting"] + ["blank_company_rejected"] * 4
    assert [kw.get("give_up") for n, kw in events[1:]] == ["tries", "no_api_id", "age", "tries"]
    assert "dupe_of" in events[-1][1]
    for name, kw in events:
        assert "error" not in name
        assert not (set(kw) & FORBIDDEN_KEYS)
