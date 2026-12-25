"""When a job was posted (#1135): the date each source gives, what is stored, and what the pages say.

The mistake to avoid is an old job that looks fresh, or the reverse. So only a date that says when the
posting went up is read, never the date of its last change or of the day a draft was created.
"""

from __future__ import annotations

import html
import json
import re
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from findajob import posted
from findajob.db.migrate import apply_pending
from findajob.fetchers.adapters.algora_bounties import AlgoraBountiesAdapter
from findajob.fetchers.adapters.ashby import AshbyAdapter
from findajob.fetchers.adapters.greenhouse import GreenhouseAdapter
from findajob.fetchers.adapters.himalayas import HimalayasAdapter
from findajob.fetchers.adapters.hn_firebase import HNFirebaseAdapter
from findajob.fetchers.adapters.jobicy import JobicyAdapter
from findajob.fetchers.adapters.lever import LeverAdapter
from findajob.fetchers.adapters.remote_ok import RemoteOkAdapter
from findajob.fetchers.adapters.remotive import RemotiveAdapter
from findajob.fetchers.adapters.we_work_remotely import WeWorkRemotelyAdapter
from findajob.web import all_jobs, job_story
from tests.fixtures._historical_schema_shapes import _apply_files_through
from tests.job_page_seed import client_for, make_base, seed_job
from tests.plain_copy import visible_text
from tests.test_triage_title_rule_audit import GOOD, Harness

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
FIXTURES = Path(__file__).parent / "fixtures"
JD_WORDS = "You plan the work of the crew."


# ── reading a source's date ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "stored"),
    [
        ("2026-12-16T04:49:42-05:00", "2026-12-16 09:49:42"),  # Greenhouse
        ("2024-03-04T14:29:08.532+00:00", "2024-03-04 14:29:08"),  # Ashby
        ("2026-12-18T17:17:18", "2026-12-18 17:17:18"),  # Remotive names no zone: read as UTC
        ("Fri, 04 Dec 2026 18:31:55 +0000", "2026-12-04 18:31:55"),  # We Work Remotely
        (1796144823, "2026-12-01 17:07:03"),  # Hacker News
    ],
)
def test_each_form_a_source_sends_is_read(value: object, stored: str) -> None:
    assert posted.stamp(value, NOW) == stored


@pytest.mark.parametrize(
    "value",
    [
        None, "", "  ", "March 7", "3 days ago", "Posted 30+ Days Ago", "2026-12-16", "25:61:00", "a:b",
        True, 0, -1, 10**30, float("nan"), float("inf"), "0001-01-01T00:00:00+14:00", "1970-01-01T00:00:00Z",
        ["2026-12-16T04:49:42Z"], {"date": 1}, "Fri, 99 Dec 2026 18:31:55 +0000",
    ],
)  # fmt: skip
def test_an_unreadable_date_is_no_date(value: object) -> None:
    assert posted.stamp(value, NOW) is None


def test_a_date_up_to_a_day_ahead_counts_as_now_and_a_later_one_as_none() -> None:
    now = "2026-12-25 12:00:00"
    assert posted.stamp((NOW + timedelta(hours=9)).isoformat(), NOW) == now
    assert posted.stamp((NOW + timedelta(days=1)).isoformat(), NOW) == now
    assert posted.stamp((NOW + timedelta(days=1, seconds=1)).isoformat(), NOW) is None


# ── each adapter ───────────────────────────────────────────────────────────────


def _answer(payload: object = None, text: str = "") -> MagicMock:
    response = MagicMock(status_code=200, headers={}, text=text, content=text.encode(), history=[])
    response.json.return_value = payload
    return response


def _fetch(adapter: object, answer: MagicMock) -> list[dict]:
    module = type(adapter).__module__
    with patch(f"{module}.requests.get", return_value=answer):
        return adapter.fetch([])  # type: ignore[attr-defined]


@pytest.fixture()
def feeds(tmp_path: Path):
    def write(url: str) -> str:
        path = tmp_path / "feed_urls.txt"
        path.write_text(url + "\n")
        return str(path)

    return write


def test_greenhouse_gives_the_first_publishing_and_not_the_last_change(feeds) -> None:
    job = {
        "title": "Planner",
        "absolute_url": "https://example.com/1",
        "first_published": "2026-03-27T16:29:49-04:00",
        "updated_at": "2026-12-24T13:29:25-05:00",
    }
    adapter = GreenhouseAdapter(feeds("https://boards.greenhouse.io/example"))
    assert _fetch(adapter, _answer({"jobs": [job]}))[0]["posted_at"] == "2026-03-27T16:29:49-04:00"
    del job["first_published"]
    assert _fetch(adapter, _answer({"jobs": [job]}))[0]["posted_at"] is None


def test_ashby_gives_its_publishing_date(feeds) -> None:
    job = {"title": "Planner", "jobUrl": "https://example.com/1", "publishedAt": "2026-12-01T10:00:00.000+00:00"}
    rows = _fetch(AshbyAdapter(feeds("https://jobs.ashbyhq.com/example")), _answer({"jobs": [job]}))
    assert rows[0]["posted_at"] == "2026-12-01T10:00:00.000+00:00"


@pytest.mark.parametrize(
    ("adapter", "fixture"),
    [(JobicyAdapter, "jobicy"), (RemotiveAdapter, "remotive"), (RemoteOkAdapter, "remoteok")],
)
def test_a_remote_job_site_gives_a_date_for_every_job(adapter, fixture: str) -> None:
    payload = json.loads((FIXTURES / f"{fixture}_envelope.json").read_text())
    rows = _fetch(adapter(), _answer(payload))
    assert rows
    assert all(posted.stamp(r["posted_at"]) for r in rows), [r["posted_at"] for r in rows]


def test_we_work_remotely_gives_the_rss_date() -> None:
    text = (FIXTURES / "wwr_envelope.xml").read_text()
    rows = _fetch(WeWorkRemotelyAdapter(), _answer(text=text))
    assert rows
    assert all(posted.stamp(r["posted_at"]) for r in rows), [r["posted_at"] for r in rows]


def test_hacker_news_gives_the_time_of_the_comment(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = HNFirebaseAdapter()
    items = {
        1: {"kids": [2], "time": 1},
        2: {"text": "Example Corp | Planner | Remote", "time": 1796144823},
    }
    monkeypatch.setattr(adapter, "_get_item", items.get)
    monkeypatch.setattr(type(adapter), "_COMMENT_BATCH_DELAY", 0)
    assert [r["posted_at"] for r in adapter._parse_thread(1)] == [1796144823]


def test_a_source_whose_date_means_something_else_gives_none(feeds, tmp_path: Path) -> None:
    """Lever and Algora send the day of creation, and Himalayas a date that may be renewed."""
    lever = {"text": "Planner", "hostedUrl": "https://example.com/1", "createdAt": 1259971200000}
    rows = _fetch(LeverAdapter(feeds("https://jobs.lever.co/example")), _answer([lever]))
    himalayas = json.loads((FIXTURES / "himalayas_envelope.json").read_text())
    with patch("findajob.fetchers.adapters.himalayas.time.sleep"):
        rows += _fetch(HimalayasAdapter(), _answer(himalayas))
    with patch.object(AlgoraBountiesAdapter, "_read_orgs", return_value=["example"]):
        rows += _fetch(
            AlgoraBountiesAdapter(), _answer(json.loads((FIXTURES / "algora_bounties_envelope.json").read_text()))
        )
    assert {r["source"] for r in rows} == {
        LeverAdapter.source_label,
        HimalayasAdapter.source_label,
        AlgoraBountiesAdapter.source_label,
    }
    assert all("posted_at" not in r for r in rows)


# ── storing it ─────────────────────────────────────────────────────────────────


def _row(name: str, **extra: object) -> dict:
    return {
        "title": name,
        "company": f"{name} Corp",
        "location": "Remote",
        "url": f"https://example.com/{name}",
        "source": "greenhouse_json",
        "description": "A usable description of the work. " * 10,
        **extra,
    }


def test_a_search_stores_the_date_and_an_odd_one_loses_no_job(tmp_path: Path, monkeypatch) -> None:
    h = Harness(tmp_path, monkeypatch)
    conn = sqlite3.connect(h.db)
    conn.execute("DELETE FROM jobs")
    conn.commit()
    monkeypatch.setattr(h.orchestrator, "score_job", lambda *a, **kw: (dict(GOOD), 5, None))

    def run(rows: list[dict]) -> None:
        adapter = SimpleNamespace(name="fake", fetch=lambda queries: rows)
        monkeypatch.setattr(h.orchestrator, "iter_configured_adapters", lambda: iter([adapter]))
        h.run()

    run([_row("Planner", posted_at="2026-03-27T16:29:49-04:00"), _row("Cook", posted_at={"x": 1}), _row("Nurse")])
    stored = "SELECT title, posted_at FROM jobs"
    want = {"Planner": "2026-03-27 20:29:49", "Cook": None, "Nurse": None}
    assert dict(conn.execute(stored)) == want

    # Found again with a date, or with another one: the stored job stays as it is.
    run([_row("Planner", posted_at="2026-04-01T00:00:00Z"), _row("Nurse", posted_at="2026-04-01T00:00:00Z")])
    assert dict(conn.execute(stored)) == want
    conn.close()


def test_the_migration_leaves_stored_jobs_without_a_date(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "old.db")
    _apply_files_through(conn, 35)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, created_at) "
        "VALUES ('a', 'a', 'https://example.com/a', 'Planner', 'Example Corp', 'rss', 'scored', '2026-01-01')"
    )
    conn.commit()
    before = conn.execute("SELECT * FROM jobs").fetchall()
    apply_pending(conn)
    assert conn.execute("SELECT * FROM jobs").fetchall() == [(*before[0], None)]
    assert conn.execute("SELECT posted_at FROM jobs").fetchone() == (None,)
    conn.close()


# ── what the user sees ─────────────────────────────────────────────────────────


def test_the_words_give_the_day_in_the_users_zone() -> None:
    today = date(2026, 12, 25)
    late = "2026-12-17 03:30:00"
    assert job_story.posted_on(late, today=today, tz="America/Los_Angeles") == "Posted Dec 16"
    assert job_story.posted_on(late, today=today, tz="Asia/Tokyo") == "Posted Dec 17"
    assert job_story.posted_on("2024-03-04 14:29:08", today=today, tz="UTC") == "Posted Mar 4, 2024"
    assert job_story.posted_on(None, today=today, tz="UTC") == ""
    assert job_story.posted_on("nonsense", today=today, tz="UTC") == ""


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    return make_base(tmp_path, monkeypatch)


def _seed(base: Path, fp: str, posted_at: str | None, stage: str = "scored") -> None:
    seed_job(
        base,
        fingerprint=fp,
        title=f"Planner {fp}",
        company=f"Company {fp}",
        stage=stage,
        relevance_score=8,
        created_at=datetime.now(UTC).isoformat(),
        posted_at=posted_at,
        raw_jd_text=f"{JD_WORDS} " * 10,
    )


def _text(client, path: str) -> str:
    response = client.get(path)
    assert response.status_code == 200
    return " ".join(html.unescape(visible_text(response.text)).split())


def test_the_three_pages_show_posted_apart_from_found(base: Path) -> None:
    _seed(base, "one", "2024-03-05 03:30:00")
    client = client_for(base)
    assert "Found today · Posted Mar 4, 2024" in _text(client, "/jobs/?view=all")
    assert re.search(r"Found today\W+Posted Mar 4, 2024", _text(client, "/decide/"))
    page = client.get("/jobs/one/").text
    titles = re.findall(r'<li class="story-step"[^>]*>\s*<h2>([^<]*)</h2>', page)
    assert titles[0] == "Posted Mar 4, 2024" and titles[1].startswith("Found ")
    # The posting's text stays on the Found step, which is still the current one.
    steps = page.split('<li class="story-step"')
    assert JD_WORDS not in steps[1] and 'aria-current="step"' not in steps[1]
    assert JD_WORDS in steps[2] and 'aria-current="step"' in steps[2]


def test_a_job_without_a_date_says_nothing_about_it(base: Path) -> None:
    _seed(base, "one", None)
    client = client_for(base)
    for path in ("/jobs/?view=all", "/decide/", "/jobs/one/"):
        text = _text(client, path)
        assert "Found" in text and "Posted" not in text, path


def test_a_job_past_the_decision_keeps_its_line(base: Path) -> None:
    _seed(base, "one", "2024-03-05 03:30:00", stage="applied")
    text = _text(client_for(base), "/jobs/?view=all")
    assert "Applied" in text and "Posted Mar" not in text


def test_newest_posted_first_puts_jobs_without_a_date_last(base: Path) -> None:
    for fp, when in (("none", None), ("old", "2024-03-05 03:30:00"), ("new", "2026-12-01 00:00:00")):
        _seed(base, fp, when)
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    rows, _ = all_jobs.list_query(
        conn, all_jobs.ListState.parse({"view": "all", "sort": "posted"}), frozenset(), offset=0
    )
    assert [r["fingerprint"] for r in rows] == ["new", "old", "none"]
    conn.close()
    assert ">Newest posted first</a>" in client_for(base).get("/jobs/").text
