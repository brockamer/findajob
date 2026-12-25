"""The rows in flight on All jobs update by themselves (#1138): one poll for all of them, changed rows only.

Every job is fictional. The browser half (scroll, ticks, focus, a hidden tab) lives in ``static/all_jobs.js``;
these tests hold what the server sends and what the page asks for.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import config_loader
from findajob.web import all_jobs, job_story
from findajob.web.app import create_app
from findajob.web.queue_words import Waiting
from findajob.web.routes import all_jobs as routes
from findajob.web.routes import materials
from tests.job_page_seed import client_for, make_base, seed_job

HX = {"HX-Request": "true"}
LIVE = "/jobs/live-rows"
STATIC = Path(all_jobs.__file__).parent / "static"


@pytest.fixture(autouse=True)
def _fixed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr(job_story, "today_local", lambda tz=None, now=None: date(2026, 3, 12))
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", tmp_path / "config" / "reject_reasons.yaml")


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def client(base: Path) -> TestClient:
    return client_for(base)


def _sql(base: Path, sql: str, *params: object) -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _run(base: Path, fp: str, kind: str = "prep", **cols: object) -> None:
    job_id = seed_job(base, fingerprint=fp, title=f"{fp} role", stage="prep_in_progress", **cols)
    _sql(base, "INSERT INTO background_tasks (job_id, kind, status) VALUES (?, ?, 'running')", job_id, kind)


def _queue(base: Path, fp: str, hold: str | None = None) -> None:
    job_id = seed_job(base, fingerprint=fp, title=f"{fp} role", company=f"{fp} Co")
    _sql(base, "INSERT INTO prep_queue (job_id, action, hold_reason) VALUES (?, 'research', ?)", job_id, hold)


def _marks(html: str) -> dict[str, str]:
    return dict(re.findall(r'id="jr-([^"]+)" data-live="([^"]+)"', html))


def _poll(client: TestClient, live: str, state: str = "view=researching"):  # noqa: ANN202
    return client.get(f"{LIVE}?{state}&live={live}", headers=HX)


def _items(html: str) -> dict[str, str]:
    """Each top-level item of a poll's answer by its job, whole."""
    return {m.group(1): m.group(0) for m in re.finditer(r'<li [^>]*id="jr-([^"]+)".*?</li>', html, re.S)}


# ── which rows are in flight ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("stage", "archived", "drafting", "running", "waiting", "mark"),
    [
        ("prep_in_progress", False, False, True, None, "research"),
        ("prep_in_progress", False, False, False, None, "research"),  # claimed, its task not written yet
        ("prep_in_progress", False, True, True, None, "drafts"),
        ("prep_in_progress", False, False, True, Waiting(None, 2), "research"),  # started after the queue was read
        ("prep_in_progress", True, False, True, None, ""),
        ("briefing_ready", False, False, True, None, "drafts"),  # the second half of a full Redo
        ("materials_drafted", False, False, True, None, ""),  # the drafts are there; the task closes a moment later
        ("scored", False, False, False, Waiting(None, 0), "line-0"),
        ("briefing_ready", False, False, False, Waiting(None, 3), "line-3"),
        ("scored", False, False, False, Waiting("budget", 0), ""),
        ("scored", True, False, False, Waiting(None, 0), ""),
        ("scored", False, False, False, None, ""),
        ("briefing_ready", False, False, False, None, ""),
        ("materials_drafted", False, False, False, None, ""),
        ("interview", False, False, False, None, ""),
    ],
)
def test_the_mark_of_each_state(
    stage: str, archived: bool, drafting: bool, running: bool, waiting: Waiting | None, mark: str
) -> None:
    got = all_jobs.live_mark(stage, archived=archived, drafting=drafting, prep_running=running, waiting=waiting)
    assert got == mark


@pytest.mark.parametrize("url", ["/jobs/?view=all", "/jobs/?view=all&rows=compact"], ids=("full", "compact"))
def test_only_rows_in_flight_carry_a_mark(base: Path, client: TestClient, url: str) -> None:
    _run(base, "run")
    _run(base, "write", "prep_phase_b")
    _queue(base, "first")
    _queue(base, "second")
    _queue(base, "held", hold="credit")
    seed_job(base, fingerprint="idle")
    html = client.get(url).text
    assert _marks(html) == {"run": "research", "write": "drafts", "first": "line-0", "second": "line-1"}
    assert "hx-swap-oob" not in html


def test_show_more_rows_carry_the_mark_too(base: Path, client: TestClient) -> None:
    _run(base, "run")
    assert _marks(client.get("/jobs/rows?view=researching&offset=0", headers=HX).text) == {"run": "research"}


# ── what the page asks for ───────────────────────────────────────────────────


def test_the_page_has_one_poll_for_all_rows_with_its_conditions(base: Path, client: TestClient) -> None:
    for n in range(4):
        _run(base, f"run-{n}")
    html = client.get("/jobs/?view=researching&sort=company&q=role&show=pay").text
    polls = re.findall(r"<div[^>]*data-live-poll[^>]*>", html)
    assert len(polls) == 1 and html.count("every 10s") == 1
    assert 'hx-get="/jobs/live-rows?view=researching&amp;q=role&amp;sort=company&amp;show=pay"' in polls[0]
    assert 'hx-swap="none"' in polls[0]
    for condition in (
        "document.visibilityState === 'visible'",
        "!document.querySelector('dialog[open], details.menu[open]')",
        "document.querySelector('.jrow[data-live]')",
    ):
        assert condition in polls[0]
    assert "hx-push-url" not in html


def test_the_script_sends_no_more_rows_than_the_server_reads() -> None:
    js = (STATIC / "all_jobs.js").read_text(encoding="utf-8")
    assert f"LIVE_LIMIT = {routes.MAX_LIVE_ROWS};" in js
    assert "[data-live-poll]" in js


# ── the answer ───────────────────────────────────────────────────────────────


def test_nothing_changed_is_an_empty_204(base: Path, client: TestClient) -> None:
    _run(base, "run")
    _queue(base, "first")
    resp = _poll(client, "run~research,first~line-0")
    assert (resp.status_code, resp.text) == (204, "")


def test_a_finished_job_comes_back_in_its_new_state_and_no_longer_polls(base: Path, client: TestClient) -> None:
    _run(base, "done")
    _run(base, "still")
    _sql(base, "UPDATE background_tasks SET status = 'succeeded' WHERE job_id = 'id-done'")
    _sql(base, "UPDATE jobs SET stage = 'briefing_ready' WHERE fingerprint = 'done'")

    resp = _poll(client, "done~research,still~research")

    assert resp.status_code == 200
    items = _items(resp.text)
    assert list(items) == ["done"]  # it has left the Researching chip, and still gets its row
    assert 'hx-swap-oob="outerHTML"' in items["done"] and "data-live" not in items["done"]
    assert "Briefing ready" in items["done"]
    assert "from=jobs" in items["done"] and "view=researching" in items["done"]  # its page still links back here


def test_research_turning_into_drafts_and_a_move_in_the_queue_come_back(base: Path, client: TestClient) -> None:
    _run(base, "write", "prep_phase_b")
    _queue(base, "next")
    resp = _poll(client, "write~research,next~line-1")
    assert _marks(resp.text) == {"write": "drafts", "next": "line-0"}
    assert "Starts next." in _items(resp.text)["next"]


def test_a_run_that_does_both_parts_keeps_polling_until_the_drafts_are_there(base: Path, client: TestClient) -> None:
    """A full Redo is one task: its row is at ``briefing_ready`` while the drafts are written."""
    _run(base, "redo")
    _sql(base, "UPDATE jobs SET stage = 'briefing_ready' WHERE fingerprint = 'redo'")
    assert _marks(_poll(client, "redo~research").text) == {"redo": "drafts"}
    assert _marks(client.get("/jobs/?view=all").text) == {"redo": "drafts"}
    assert _poll(client, "redo~drafts").status_code == 204

    _sql(base, "UPDATE background_tasks SET status = 'succeeded' WHERE job_id = 'id-redo'")
    _sql(base, "UPDATE jobs SET stage = 'materials_drafted' WHERE fingerprint = 'redo'")
    item = _items(_poll(client, "redo~drafts").text)["redo"]
    assert "data-live" not in item and "Drafts written" in item


def test_a_job_that_is_now_held_stops_polling(base: Path, client: TestClient) -> None:
    _queue(base, "money", hold="budget")
    item = _items(_poll(client, "money~line-0").text)["money"]
    assert "Waiting" in item and "data-live" not in item


def test_the_row_choices_and_the_tick_box_stay(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="done", stage="materials_drafted", comp_estimate="$90k")
    full = _items(_poll(client, "done~drafts", "view=all&show=pay").text)["done"]
    assert "$90k" in full and 'class="jtick"' in full and 'class="story"' in full
    compact = _items(_poll(client, "done~drafts", "view=researching&rows=compact").text)["done"]
    assert "compact" in compact and 'class="jtick"' not in compact and 'class="story"' not in compact


def test_a_job_that_is_gone_leaves_the_list(base: Path, client: TestClient) -> None:
    _run(base, "run")
    resp = _poll(client, "run~research,ghost~research")
    assert _items(resp.text) == {"ghost": '<li id="jr-ghost" hx-swap-oob="delete"></li>'}


def test_a_title_is_escaped(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="odd", title="<img src=x onerror=alert(1)>", stage="briefing_ready")
    text = _poll(client, "odd~research").text
    assert "&lt;img" in text and "<img" not in text


@pytest.mark.parametrize("live", ["", ",,", "~research", "../x~research", '"><script>~research'])
def test_bad_input_asks_for_nothing_and_is_not_echoed(base: Path, client: TestClient, live: str) -> None:
    resp = client.get(LIVE, params={"view": "researching", "live": live}, headers=HX)
    assert (resp.status_code, resp.text) == (204, "")


def test_a_strange_mark_only_means_changed(base: Path, client: TestClient) -> None:
    _run(base, "run")
    resp = client.get(LIVE, params={"view": "researching", "live": 'run~"><b>'}, headers=HX)
    assert _marks(resp.text) == {"run": "research"} and "<b>" not in resp.text


def test_one_poll_reads_at_most_the_limit(base: Path, client: TestClient) -> None:
    ghosts = ",".join(f"g{n}~research" for n in range(routes.MAX_LIVE_ROWS + 10))
    assert len(_items(_poll(client, ghosts).text)) == routes.MAX_LIVE_ROWS


def test_without_htmx_it_goes_to_the_page(base: Path, client: TestClient) -> None:
    resp = client.get(f"{LIVE}?view=researching&live=run~research", follow_redirects=False)
    assert (resp.status_code, resp.headers["location"]) == (303, "/jobs/?view=researching")


def test_a_quiet_poll_is_a_few_reads_however_long_the_line(base: Path) -> None:
    """One read of the jobs, one of the queue and one task lookup for the running job; no folder is opened."""
    _run(base, "run")
    for n in range(40):
        _queue(base, f"q{n}")
    seen: list[str] = []
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)

    def traced():  # noqa: ANN202
        conn = sqlite3.connect(base / "pipeline.db", check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.set_trace_callback(seen.append)
        try:
            yield conn
        finally:
            conn.close()

    app.dependency_overrides[materials.get_db] = traced
    live = ",".join(["run~research", *(f"q{n}~line-{n}" for n in range(40))])
    resp = TestClient(app).get(LIVE, params={"view": "researching", "live": live}, headers=HX)
    assert resp.status_code == 204
    assert len(seen) == 3, seen


def test_the_row_is_the_same_row_the_list_shows(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="one", stage="briefing_ready", other_locations="Paris, France")
    page = client.get("/jobs/?view=all&show=place").text
    row = re.search(r'<li class="jrow.*?</li>', page, re.S)
    assert row is not None
    polled = _items(_poll(client, "one~research", "view=all&show=place").text)["one"]
    assert polled.replace(' id="jr-one" hx-swap-oob="outerHTML"', "") == row.group(0)
