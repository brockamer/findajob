"""Triage wiring for LinkedIn alert rows that arrive with no company (#1529).

Every test runs ``orchestrator.main()`` end to end against a real migrated database.
A blank-company ``gmail_linkedin`` row gets one LinkedIn get before anything is
stored: a company that comes back makes it a normal job (or duplicate); otherwise
the row waits in ``linkedin_company_waits`` and each later run retries it once.
"""

from __future__ import annotations

import sqlite3
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import requests

from findajob import fetchers
from findajob.cleaning import fingerprint, loose_fingerprint
from findajob.fetchers import rapidapi_quota
from findajob.fetchers.rapidapi_quota import RapidAPIQuotaPaused
from findajob.triage import company_waits
from findajob.web.job_actions import set_aside_by_findajob
from tests.conftest import init_test_db
from tests.test_triage_adapter_isolation import _run_triage, _WorkingAdapter

JD = "A usable job description. " * 10
TS_FMT = "%Y-%m-%d %H:%M:%S"


def _url(n: int) -> str:
    return f"https://www.linkedin.com/jobs/view/40000000{n:02d}/"


def _api_id(n: int) -> str:
    return f"40000000{n:02d}"


def _ago(days: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).strftime(TS_FMT)


def _seed(tmp_path: Path) -> sqlite3.Connection:
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    return sqlite3.connect(db)


def _seed_wait(conn, n: int, *, title="Senior Widget Engineer", tries=0, first_seen=None) -> None:
    conn.execute(
        "INSERT INTO linkedin_company_waits (url, title, location, api_id, first_seen_at, tries) VALUES (?,?,?,?,?,?)",
        (_url(n), title, "", _api_id(n), first_seen or _ago(1), tries),
    )
    conn.commit()


def _seed_job(conn, title: str, company: str, location: str, url: str, stage: str = "scored") -> None:
    now = datetime.now(UTC).isoformat()
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, loose_fingerprint, url, title, company, location, source, stage, "
        "stage_updated, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            "seeded-1",
            fingerprint(title, company, location),
            loose_fingerprint(title, company),
            url,
            title,
            company,
            location,
            "manual",
            stage,
            now,
            now,
        ),
    )
    conn.commit()


def _alert(n: int, *, title="Senior Widget Engineer", url=None, api_id=True) -> dict:
    row = {
        "title": title,
        "company": "",
        "location": "",
        "url": url or _url(n),
        "source": "gmail_linkedin",
    }
    if api_id:
        row["api_id"] = _api_id(n)
    return row


class _GmailAlerts:
    name = "gmail"

    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows

    def fetch(self, queries: list[str]) -> list[dict]:
        return [dict(r) for r in self.rows]


def _triage(tmp_path: Path, monkeypatch, adapters: list, fetch) -> list[tuple[str, dict]]:
    """Run triage with ``fetch`` as the LinkedIn get; return orchestrator and company_waits events."""
    from findajob.triage import orchestrator

    # A run with no fetched rows probes the network; answer "online" so no real request is sent.
    monkeypatch.setattr(orchestrator.subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout="200"))
    real_main = orchestrator.main

    def main_with_fetch() -> None:
        # _run_triage stubs fetch_jd just before it calls main(); put ours in its place.
        monkeypatch.setattr(orchestrator, "fetch_jd", fetch)
        monkeypatch.setattr(company_waits, "log_event", lambda name, **kw: orchestrator.log_event(name, **kw))
        real_main()

    monkeypatch.setattr(orchestrator, "main", main_with_fetch)
    return _run_triage(tmp_path, monkeypatch, adapters)


def _fake_fetch(calls: list[str], *, company=None, outcome=None, title=None):
    def fake(job: dict) -> str:
        calls.append(job["url"])
        job["_linkedin_outcome"] = outcome or ("ok" if company else "no_company")
        if company:
            job["_linkedin_company"] = company
        if title:
            job["_linkedin_title"] = title
        return JD

    return fake


def _real_fetch(monkeypatch):
    monkeypatch.setenv("RAPIDAPI_KEY", "test-key")
    monkeypatch.setattr(fetchers, "_LINKEDIN_GET_THROTTLE_SEC", 0)
    monkeypatch.setattr(fetchers, "time", MagicMock())
    return fetchers.fetch_jd


def _db(tmp_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    conn.row_factory = sqlite3.Row
    return conn


def _waits(conn) -> list[sqlite3.Row]:
    return conn.execute("SELECT url, title, tries, last_outcome FROM linkedin_company_waits ORDER BY url").fetchall()


def _named(events, name: str) -> list[dict]:
    return [kw for n, kw in events if n == name]


def _complete(events) -> dict:
    done = _named(events, "pipeline_complete")
    assert len(done) == 1
    return done[0]


# ── Real LinkedIn get: the outcome decides whether a try counts ─────────────────────────


def test_refused_get_waits_without_a_try(tmp_path: Path, monkeypatch) -> None:
    fetch = _real_fetch(monkeypatch)

    def refuse(*a, **kw):
        raise RapidAPIQuotaPaused(host="example.com", purpose="linkedin_get", reopens_on=None, success_this_period=True)

    monkeypatch.setattr(rapidapi_quota, "rapidapi_get", refuse)

    events = _triage(tmp_path, monkeypatch, [_GmailAlerts([_alert(1)])], fetch)

    conn = _db(tmp_path)
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0
    [row] = _waits(conn)
    assert (row["tries"], row["last_outcome"]) == (0, "refused")
    waiting = _named(events, "blank_company_waiting")
    assert len(waiting) == 1
    assert waiting[0]["outcome"] == "refused"
    assert _named(events, "blank_company_rejected") == []


def test_429_after_its_retry_waits_without_a_try(tmp_path: Path, monkeypatch) -> None:
    fetch = _real_fetch(monkeypatch)
    first = MagicMock(status_code=429, headers={"Retry-After": "1"})
    second = MagicMock(status_code=429, headers={"Retry-After": "1"})
    second.raise_for_status.side_effect = requests.HTTPError("HTTP 429")
    get = MagicMock(side_effect=[first, second])
    monkeypatch.setattr(requests, "get", get)

    _triage(tmp_path, monkeypatch, [_GmailAlerts([_alert(1)])], fetch)

    assert get.call_count == 2
    conn = _db(tmp_path)
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    [row] = _waits(conn)
    assert (row["tries"], row["last_outcome"]) == (0, "account_error")


def test_no_company_answer_counts_a_try(tmp_path: Path, monkeypatch) -> None:
    fetch = _real_fetch(monkeypatch)
    resp = MagicMock(status_code=200, headers={})
    resp.json.return_value = {"data": {"description": "A real job description, long enough.", "title": "X"}}
    monkeypatch.setattr(requests, "get", MagicMock(return_value=resp))

    _triage(tmp_path, monkeypatch, [_GmailAlerts([_alert(1)])], fetch)

    conn = _db(tmp_path)
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    [row] = _waits(conn)
    assert (row["tries"], row["last_outcome"]) == (1, "no_company")


# ── Retries of waiting rows ─────────────────────────────────────────────────────────────


def test_retry_resolves_to_a_duplicate(tmp_path: Path, monkeypatch) -> None:
    seed = _seed(tmp_path)
    _seed_job(seed, "Senior Widget Engineer", "Example Corp", "", "https://example.com/widget/1")
    _seed_wait(seed, 1)
    seed.close()
    calls: list[str] = []

    events = _triage(tmp_path, monkeypatch, [], _fake_fetch(calls, company="Example Corp"))

    conn = _db(tmp_path)
    assert _waits(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    groups = [tuple(r) for r in conn.execute("SELECT canonical_fingerprint, duplicate_job_id FROM duplicate_groups")]
    assert groups == [(fingerprint("Senior Widget Engineer", "Example Corp", ""), _url(1))]
    assert _complete(events)["dupes"] == 1
    assert _named(events, "dupe_after_enrichment") == []
    assert calls == [_url(1)]


def test_retry_resolves_to_a_new_job_that_is_scored(tmp_path: Path, monkeypatch) -> None:
    seed = _seed(tmp_path)
    _seed_wait(seed, 1, title="Senior Software Engineer")
    seed.close()
    calls: list[str] = []

    events = _triage(tmp_path, monkeypatch, [], _fake_fetch(calls, company="Example Corp"))

    conn = _db(tmp_path)
    [job] = conn.execute("SELECT company, raw_jd_text, stage, relevance_score FROM jobs").fetchall()
    assert job["company"] == "Example Corp"
    assert job["raw_jd_text"] == JD
    assert (job["stage"], job["relevance_score"]) == ("scored", 1)
    assert len(calls) == 1  # the JD came from the one get; no second get
    assert _waits(conn) == []
    assert _complete(events)["new"] == 1


def test_retry_insert_and_waits_delete_share_one_commit(tmp_path: Path, monkeypatch) -> None:
    """D5: the waits row leaves in the same commit as the jobs insert, so a crash can neither lose nor double it."""
    seed = _seed(tmp_path)
    _seed_wait(seed, 1, title="Senior Software Engineer")
    seed.close()
    seen: list[tuple] = []
    real_remove = company_waits.remove

    def spy(conn, url, *, commit=True):
        outside = sqlite3.connect(tmp_path / "pipeline.db")
        try:
            job_committed = outside.execute("SELECT COUNT(*) FROM jobs WHERE url=?", (url,)).fetchone()[0]
            wait_committed = outside.execute(
                "SELECT COUNT(*) FROM linkedin_company_waits WHERE url=?", (url,)
            ).fetchone()[0]
        finally:
            outside.close()
        job_pending = conn.execute("SELECT COUNT(*) FROM jobs WHERE url=?", (url,)).fetchone()[0]
        seen.append((url, commit, conn.in_transaction, job_pending, job_committed, wait_committed))
        real_remove(conn, url, commit=commit)

    monkeypatch.setattr(company_waits, "remove", spy)

    _triage(tmp_path, monkeypatch, [], _fake_fetch([], company="Example Corp"))

    # At the delete: the insert is in this connection's open transaction, not yet visible outside,
    # and the waits row is still committed. One commit then makes both changes at once.
    assert seen == [(_url(1), False, True, 1, 0, 1)]
    conn = _db(tmp_path)
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    assert _waits(conn) == []


def test_give_up_by_tries_through_triage(tmp_path: Path, monkeypatch) -> None:
    seed = _seed(tmp_path)
    _seed_wait(seed, 1, tries=2)
    seed.close()

    events = _triage(tmp_path, monkeypatch, [], _fake_fetch([], outcome="no_company"))

    conn = _db(tmp_path)
    [job] = conn.execute("SELECT id, stage, reject_reason, dupe_of FROM jobs").fetchall()
    assert (job["stage"], job["reject_reason"]) == ("rejected", "Other")
    assert set_aside_by_findajob(conn, job["id"], job["stage"], bool(job["dupe_of"])) is True
    assert conn.execute("SELECT COUNT(*) FROM feedback_log").fetchone()[0] == 0
    [rejected] = _named(events, "blank_company_rejected")
    assert rejected["give_up"] == "tries"
    assert _waits(conn) == []


def test_give_up_by_age_through_triage(tmp_path: Path, monkeypatch) -> None:
    seed = _seed(tmp_path)
    _seed_wait(seed, 1, tries=0, first_seen=_ago(46))
    seed.close()
    calls: list[str] = []

    events = _triage(tmp_path, monkeypatch, [], _fake_fetch(calls, outcome="refused"))

    assert calls == []  # no get at the age limit (F3)
    conn = _db(tmp_path)
    [job] = conn.execute("SELECT stage FROM jobs").fetchall()
    assert job["stage"] == "rejected"
    [rejected] = _named(events, "blank_company_rejected")
    assert rejected["give_up"] == "age"
    assert _waits(conn) == []


def test_repeat_email_for_a_waiting_url(tmp_path: Path, monkeypatch) -> None:
    seed = _seed(tmp_path)
    _seed_wait(seed, 1, tries=1)
    seed.close()
    calls: list[str] = []
    alerts = _GmailAlerts([_alert(1, title="Senior Widget Engineer II")])

    _triage(tmp_path, monkeypatch, [alerts], _fake_fetch(calls, outcome="no_company"))

    assert calls == [_url(1)]  # the retry's get only
    conn = _db(tmp_path)
    [row] = _waits(conn)
    assert (row["tries"], row["title"]) == (2, "Senior Widget Engineer II")
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_same_url_twice_in_one_batch_gets_once(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []

    _triage(tmp_path, monkeypatch, [_GmailAlerts([_alert(1), _alert(1)])], _fake_fetch(calls, outcome="no_company"))

    assert len(calls) == 1
    [row] = _waits(_db(tmp_path))
    assert row["tries"] == 1


def test_resolved_duplicate_seen_again_gets_once(tmp_path: Path, monkeypatch) -> None:
    """The second copy of a URL that resolved to a duplicate in this run is a duplicate with no get."""
    seed = _seed(tmp_path)
    _seed_job(seed, "Senior Widget Engineer", "Example Corp", "", "https://example.com/widget/1")
    seed.close()
    calls: list[str] = []
    alerts = _GmailAlerts([_alert(1), _alert(1)])

    events = _triage(tmp_path, monkeypatch, [alerts], _fake_fetch(calls, company="Example Corp"))

    assert len(calls) == 1
    assert _complete(events)["dupes"] == 2
    assert _waits(_db(tmp_path)) == []


def test_resolved_new_then_seen_again_is_a_url_duplicate(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []
    alerts = _GmailAlerts([_alert(1, title="Senior Software Engineer"), _alert(1, title="Senior Software Engineer")])

    events = _triage(tmp_path, monkeypatch, [alerts], _fake_fetch(calls, company="Example Corp"))

    assert len(calls) == 1
    assert _db(tmp_path).execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    assert _complete(events)["dupes"] == 1


def test_fresh_blank_alert_for_a_waiting_url_refreshes_then_the_retry_gets_once(tmp_path: Path, monkeypatch) -> None:
    """Fresh rows go first: the repeat alert refreshes the waiting row with no get, then the retry asks once."""
    seed = _seed(tmp_path)
    _seed_wait(seed, 1, title="Senior Software Engineer")
    seed.close()
    seen: list[tuple[str, str]] = []

    def fetch(job: dict) -> str:
        other = sqlite3.connect(tmp_path / "pipeline.db")
        try:
            [title] = other.execute("SELECT title FROM linkedin_company_waits WHERE url=?", (job["url"],)).fetchone()
        finally:
            other.close()
        seen.append((job["url"], title))
        job["_linkedin_outcome"] = "ok"
        job["_linkedin_company"] = "Example Corp"
        return JD

    alerts = _GmailAlerts([_alert(1, title="Senior Software Engineer II")])
    events = _triage(tmp_path, monkeypatch, [alerts], fetch)

    # One get, the retry's, and the refresh had already landed when it ran.
    assert seen == [(_url(1), "Senior Software Engineer II")]
    conn = _db(tmp_path)
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    assert _waits(conn) == []
    assert (_complete(events)["new"], _complete(events)["dupes"]) == (1, 0)


def test_no_api_id_rejected_at_once(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []
    alert = _alert(1, url="https://www.linkedin.com/jobs/search/?keywords=widget", api_id=False)

    events = _triage(tmp_path, monkeypatch, [_GmailAlerts([alert])], _fake_fetch(calls))

    assert calls == []
    conn = _db(tmp_path)
    [job] = conn.execute("SELECT id, stage, reject_reason, dupe_of FROM jobs").fetchall()
    assert (job["stage"], job["reject_reason"]) == ("rejected", "Other")
    assert set_aside_by_findajob(conn, job["id"], job["stage"], bool(job["dupe_of"])) is True
    assert _waits(conn) == []
    [rejected] = _named(events, "blank_company_rejected")
    assert rejected["give_up"] == "no_api_id"


# ── Bookkeeping: the owed count, jobs_fetched and the offline run ───────────────────────


def test_owed_count_includes_waiting_rows(tmp_path: Path, monkeypatch) -> None:
    seed = _seed(tmp_path)
    _seed_wait(seed, 1)
    _seed_wait(seed, 2)
    seed.close()
    seen: list[int] = []

    class _Probe(_WorkingAdapter):
        name = "probe"

        def fetch(self, queries: list[str]) -> list[dict]:
            seen.append(rapidapi_quota.owed_descriptions())
            return super().fetch(queries)

    _triage(tmp_path, monkeypatch, [_Probe()], _fake_fetch([], outcome="no_company"))

    assert seen == [2]


def test_offline_run_skips_retries_and_counts_owed_once(tmp_path: Path, monkeypatch) -> None:
    """F2 and D9: three fetch attempts see the waiting rows owed once, and an offline run sends no get."""
    from findajob.triage import orchestrator

    seed = _seed(tmp_path)
    _seed_wait(seed, 1, tries=1)
    _seed_wait(seed, 2)
    seed.close()
    seen: list[int] = []
    calls: list[str] = []

    class _EmptyProbe:
        name = "probe"

        def fetch(self, queries: list[str]) -> list[dict]:
            seen.append(rapidapi_quota.owed_descriptions())
            return []

    monkeypatch.setattr(orchestrator.time, "sleep", lambda _s: None)
    real_main = orchestrator.main

    def main_offline() -> None:
        # _triage answers the network probe "online"; inside main, answer "down" instead.
        monkeypatch.setattr(orchestrator.subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout="000"))
        real_main()

    monkeypatch.setattr(orchestrator, "main", main_offline)
    events = _triage(tmp_path, monkeypatch, [_EmptyProbe()], _fake_fetch(calls))

    assert seen == [2, 2, 2]
    assert calls == []
    assert len(_named(events, "fetch_retry")) == 2
    rows = [(r["url"], r["tries"], r["last_outcome"]) for r in _waits(_db(tmp_path))]
    assert rows == [(_url(1), 1, None), (_url(2), 0, None)]


def test_jobs_fetched_counts_only_fetched_rows(tmp_path: Path, monkeypatch) -> None:
    seed = _seed(tmp_path)
    _seed_wait(seed, 1)
    _seed_wait(seed, 2)
    seed.close()

    events = _triage(tmp_path, monkeypatch, [_WorkingAdapter()], _fake_fetch([], outcome="no_company"))

    [fetched] = _named(events, "jobs_fetched")
    assert fetched["count"] == 1
    assert fetched["adapters"] == {"working": 1}


# ── The #656 degenerate-title swap and the write lock ───────────────────────────────────


def test_degenerate_title_still_resolved(tmp_path: Path, monkeypatch) -> None:
    alert = _alert(1, title=_url(1))
    fake = _fake_fetch([], company="Example Corp", title="Senior Software Engineer")

    events = _triage(tmp_path, monkeypatch, [_GmailAlerts([alert])], fake)

    [job] = _db(tmp_path).execute("SELECT title, company FROM jobs").fetchall()
    assert (job["title"], job["company"]) == ("Senior Software Engineer", "Example Corp")
    assert len(_named(events, "linkedin_title_autofix")) == 1


def test_gets_run_with_no_write_lock_held(tmp_path: Path, monkeypatch) -> None:
    """Gets after a fresh insert and enrich, after a fresh row's wait is recorded, and at the retry."""
    seed = _seed(tmp_path)
    _seed_wait(seed, 1, title="Senior Software Engineer")
    seed.close()
    probed: list[str] = []

    def probe(job: dict) -> str:
        other = sqlite3.connect(tmp_path / "pipeline.db", timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")  # raises "database is locked" if triage holds a writer
            probed.append("free")
        finally:
            other.rollback()
            other.close()
        job["_linkedin_outcome"] = "ok" if job["url"] == _url(1) else "no_company"
        if job["url"] == _url(1):
            job["_linkedin_company"] = "Example Corp"
        return JD

    with_company = {**_alert(3, title="Senior Software Engineer"), "company": "Other Corp"}
    _triage(tmp_path, monkeypatch, [_GmailAlerts([with_company, _alert(2)])], probe)

    # n=3's description get (after its insert), n=2's get (after n=3's enrich), the retry's get for n=1.
    assert probed == ["free", "free", "free"]
    conn = _db(tmp_path)
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2
    assert [r["url"] for r in _waits(conn)] == [_url(2)]


# ── Review fixes: a waiting row is cleared on any insert, filter stop or first-dedup hit ─


def test_waiting_row_now_a_noise_title_is_dropped_without_a_get(tmp_path: Path, monkeypatch) -> None:
    seed = _seed(tmp_path)
    _seed_wait(seed, 1, title="Jobs similar to Senior Widget Engineer")
    seed.close()
    calls: list[str] = []

    events = _triage(tmp_path, monkeypatch, [], _fake_fetch(calls))

    assert calls == []
    assert _waits(_db(tmp_path)) == []
    assert [kw["reason"] for kw in _named(events, "ingest_skipped")] == ["jobs_similar_to"]
    assert _complete(events)["noise_skipped"] == 1


def test_waiting_url_arriving_with_a_company_clears_the_wait(tmp_path: Path, monkeypatch) -> None:
    seed = _seed(tmp_path)
    _seed_wait(seed, 1)
    seed.close()
    calls: list[str] = []
    alert = {**_alert(1, title="Senior Software Engineer"), "company": "Example Corp"}

    events = _triage(tmp_path, monkeypatch, [_GmailAlerts([alert])], _fake_fetch(calls, outcome="no_company"))

    # Only the fresh row's description get: its insert cleared the wait, so the retry is skipped.
    assert calls == [_url(1)]
    conn = _db(tmp_path)
    assert _waits(conn) == []
    [job] = conn.execute("SELECT company FROM jobs").fetchall()
    assert job["company"] == "Example Corp"
    assert (_complete(events)["new"], _complete(events)["dupes"]) == (1, 0)


def test_waiting_url_at_its_last_try_arriving_with_a_company_is_stored(tmp_path: Path, monkeypatch) -> None:
    """tries=2: retried first, the row would be rejected and the fresh alert absorbed as its duplicate."""
    seed = _seed(tmp_path)
    _seed_wait(seed, 1, tries=2)
    seed.close()
    calls: list[str] = []
    alert = {**_alert(1, title="Senior Software Engineer"), "company": "Example Corp"}

    events = _triage(tmp_path, monkeypatch, [_GmailAlerts([alert])], _fake_fetch(calls, outcome="no_company"))

    assert calls == [_url(1)]
    conn = _db(tmp_path)
    [job] = conn.execute("SELECT title, company, stage FROM jobs").fetchall()
    assert (job["title"], job["company"], job["stage"]) == ("Senior Software Engineer", "Example Corp", "scored")
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE company = ''").fetchone()[0] == 0
    assert _waits(conn) == []
    assert _named(events, "blank_company_rejected") == []


def test_fresh_alert_with_a_company_absorbed_at_first_dedup_ends_the_wait(tmp_path: Path, monkeypatch) -> None:
    """M-4: a fresh duplicate with a company clears its URL's waiting row, so the retry spends no get."""
    seed = _seed(tmp_path)
    _seed_job(seed, "Senior Software Engineer", "Example Corp", "", "https://example.com/widget/1")
    _seed_wait(seed, 1)
    seed.close()
    calls: list[str] = []
    alert = {**_alert(1, title="Senior Software Engineer"), "company": "Example Corp"}

    events = _triage(tmp_path, monkeypatch, [_GmailAlerts([alert])], _fake_fetch(calls, outcome="no_company"))

    assert calls == []
    assert _waits(_db(tmp_path)) == []
    assert _complete(events)["dupes"] == 1


def test_retry_absorbed_at_first_dedup_loses_its_waits_row(tmp_path: Path, monkeypatch) -> None:
    seed = _seed(tmp_path)
    _seed_job(seed, "Senior Widget Engineer", "Example Corp", "", _url(1))
    _seed_wait(seed, 1)
    seed.close()
    calls: list[str] = []

    events = _triage(tmp_path, monkeypatch, [], _fake_fetch(calls, company="Example Corp"))

    assert calls == []
    assert _waits(_db(tmp_path)) == []
    assert _complete(events)["dupes"] == 1


# ── The retry pass stops for the run on an account failure (I-1) ───────────────────────


def _seed_three_waits(tmp_path: Path, first_ages=(3, 2, 1)) -> None:
    seed = _seed(tmp_path)
    # Distinct titles: a give-up row's blank-company fingerprint must not absorb the next row.
    for n, age in enumerate(first_ages, start=1):
        _seed_wait(seed, n, title=f"Senior Widget Engineer {n}", first_seen=_ago(age))
    seed.close()


def _assert_account_failure_stops_the_pass(tmp_path: Path, monkeypatch, outcome: str) -> None:
    _seed_three_waits(tmp_path)
    calls: list[str] = []

    _triage(tmp_path, monkeypatch, [_WorkingAdapter()], _fake_fetch(calls, outcome=outcome))

    # The fresh row's description get, then one retry get; the account failure stops the rest.
    assert calls == ["https://example.com/job1", _url(1)]
    conn = _db(tmp_path)
    rows = [(r["url"], r["tries"], r["last_outcome"]) for r in _waits(conn)]
    assert rows == [(_url(1), 0, outcome), (_url(2), 0, None), (_url(3), 0, None)]
    stored = [tuple(r) for r in conn.execute("SELECT title, company FROM jobs")]
    assert stored == [("Software Engineer", "Acme")]


def test_account_error_stops_the_retry_pass(tmp_path: Path, monkeypatch) -> None:
    _assert_account_failure_stops_the_pass(tmp_path, monkeypatch, "account_error")


def test_refused_get_stops_the_retry_pass(tmp_path: Path, monkeypatch) -> None:
    _assert_account_failure_stops_the_pass(tmp_path, monkeypatch, "refused")


def test_aged_out_row_first_does_not_stop_the_retry_pass(tmp_path: Path, monkeypatch) -> None:
    """A row rejected before its get has no outcome; only a get that ran can stop the pass."""
    _seed_three_waits(tmp_path, first_ages=(46, 2, 1))
    calls: list[str] = []

    events = _triage(tmp_path, monkeypatch, [], _fake_fetch(calls, outcome="no_company"))

    assert calls == [_url(2), _url(3)]
    [rejected] = _named(events, "blank_company_rejected")
    assert rejected["give_up"] == "age"
    rows = [(r["url"], r["tries"]) for r in _waits(_db(tmp_path))]
    assert rows == [(_url(2), 1), (_url(3), 1)]
