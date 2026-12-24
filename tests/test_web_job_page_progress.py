"""The job page reloads itself when research finishes (#1406, #1138): GET /jobs/{fp}/progress."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob import actions
from tests.job_page_seed import client_for, make_base, make_folder, seed_job

TRIGGER = (
    "every 10s [document.visibilityState === 'visible' && !document.querySelector('dialog[open]')"
    " && !(window.jobPage && window.jobPage.unsaved && window.jobPage.unsaved())]"
)
HX = {"HX-Request": "true"}


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


def _task(base: Path, job_id: str, kind: str, status: str = "running") -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute("INSERT INTO background_tasks (kind, job_id, status) VALUES (?, ?, ?)", (kind, job_id, status))
        conn.commit()
    finally:
        conn.close()


def _enqueue(base: Path, job_id: str, hold: str | None = None) -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute("INSERT INTO prep_queue (job_id, action, hold_reason) VALUES (?, 'research', ?)", (job_id, hold))
        conn.commit()
    finally:
        conn.close()


def _sql(base: Path, sql: str) -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(sql)
        conn.commit()
    finally:
        conn.close()


def test_without_htmx_it_redirects_to_the_job_page(base: Path) -> None:
    seed_job(base)
    r = client_for(base).get("/jobs/fp/progress", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/jobs/fp/"
    assert "hx-refresh" not in r.headers


def test_unknown_fingerprint_is_404(base: Path) -> None:
    client = client_for(base)
    assert client.get("/jobs/nope/progress", headers=HX).status_code == 404
    assert client.get("/jobs/nope/progress").status_code == 404


@pytest.mark.parametrize("kind", ["prep", "prep_phase_b"])
def test_running_prep_task_answers_204(base: Path, kind: str) -> None:
    job_id = seed_job(base, stage="briefing_ready")
    _task(base, job_id, kind)
    r = client_for(base).get("/jobs/fp/progress", headers=HX)
    assert r.status_code == 204
    assert "hx-refresh" not in r.headers


def test_prep_in_progress_stage_answers_204(base: Path) -> None:
    seed_job(base, stage="prep_in_progress")
    r = client_for(base).get("/jobs/fp/progress", headers=HX)
    assert r.status_code == 204
    assert "hx-refresh" not in r.headers


def test_running_interview_notes_task_answers_204(base: Path) -> None:
    job_id = seed_job(base, stage="interview")
    _task(base, job_id, "interview_prep")
    r = client_for(base).get("/jobs/fp/progress", headers=HX)
    assert r.status_code == 204
    assert "hx-refresh" not in r.headers


def test_nothing_running_refreshes_the_page(base: Path) -> None:
    job_id = seed_job(base, stage="briefing_ready")
    _task(base, job_id, "prep", status="succeeded")
    r = client_for(base).get("/jobs/fp/progress", headers=HX)
    assert r.status_code == 200
    assert r.text == ""
    assert r.headers["HX-Refresh"] == "true"


def test_another_jobs_task_does_not_hold_this_one(base: Path) -> None:
    seed_job(base, fingerprint="fp", stage="briefing_ready")
    other = seed_job(base, fingerprint="other", stage="prep_in_progress")
    _task(base, other, "prep")
    r = client_for(base).get("/jobs/fp/progress", headers=HX)
    assert r.status_code == 200
    assert r.headers["HX-Refresh"] == "true"


def test_poller_is_on_the_page_only_while_something_runs(base: Path) -> None:
    job_id = seed_job(base, stage="briefing_ready")
    client = client_for(base)
    idle = client.get("/jobs/fp/")
    assert idle.status_code == 200
    assert "/jobs/fp/progress" not in idle.text

    _task(base, job_id, "prep_phase_b")
    busy = client.get("/jobs/fp/")
    assert 'hx-get="/jobs/fp/progress"' in busy.text
    assert f'hx-trigger="{TRIGGER}"' in busy.text
    assert 'hx-swap="none"' in busy.text


def test_poller_while_interview_notes_are_written(base: Path) -> None:
    job_id = seed_job(base, stage="interview")
    client = client_for(base)
    assert "/jobs/fp/progress" not in client.get("/jobs/fp/").text
    _task(base, job_id, "interview_prep")
    assert 'hx-get="/jobs/fp/progress"' in client.get("/jobs/fp/").text


def test_the_page_and_the_route_agree(base: Path) -> None:
    """A poller on the page means the route answers 204, and no poller means it refreshes."""
    job_id = seed_job(base, stage="briefing_ready")
    client = client_for(base)
    for kind in (None, "prep", "interview_prep"):
        if kind:
            _task(base, job_id, kind)
        on_page = "/jobs/fp/progress" in client.get("/jobs/fp/").text
        answer = client.get("/jobs/fp/progress", headers=HX).status_code
        assert (answer == 204) == on_page
        conn = sqlite3.connect(base / "pipeline.db")
        try:
            conn.execute("UPDATE background_tasks SET status='succeeded'")
            conn.commit()
        finally:
            conn.close()


# ── a job that waits to be prepped (#1523) ─────────────────────────────────────

QUEUED = "/jobs/fp/progress?queued=1"


def test_a_job_in_line_answers_204_and_a_change_of_place_does_not_reload(base: Path) -> None:
    _enqueue(base, seed_job(base, fingerprint="first"))
    _enqueue(base, seed_job(base))
    client = client_for(base)
    assert client.get(QUEUED, headers=HX).status_code == 204
    _sql(base, "DELETE FROM prep_queue WHERE job_id='id-first'")
    assert client.get(QUEUED, headers=HX).status_code == 204


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE jobs SET stage='prep_in_progress' WHERE id='id-fp'",
        "UPDATE prep_queue SET hold_reason='budget'",
        "DELETE FROM prep_queue",
    ],
    ids=["started", "held", "left"],
)
def test_the_queued_page_reloads_once_the_job_is_no_longer_in_line(base: Path, change: str) -> None:
    _enqueue(base, seed_job(base))
    _sql(base, change)
    r = client_for(base).get(QUEUED, headers=HX)
    assert (r.status_code, r.headers.get("HX-Refresh")) == (200, "true")


def test_the_queued_poll_without_htmx_redirects_and_an_unknown_job_is_404(base: Path) -> None:
    _enqueue(base, seed_job(base))
    client = client_for(base)
    r = client.get(QUEUED, follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/jobs/fp/")
    assert client.get("/jobs/nope/progress?queued=1", headers=HX).status_code == 404


def test_the_page_polls_for_a_job_in_line_and_not_for_a_held_one(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(actions, "waiting_block", lambda db: None)
    _enqueue(base, seed_job(base))
    client = client_for(base)
    assert f'hx-get="{QUEUED}"' in client.get("/jobs/fp/").text
    _sql(base, "UPDATE prep_queue SET hold_reason='budget'")
    assert "/jobs/fp/progress" not in client.get("/jobs/fp/").text


def test_a_running_job_is_polled_as_running(base: Path) -> None:
    """Prep of a job in line can only be running when something outside the queue started it."""
    job_id = seed_job(base, stage="briefing_ready")
    _enqueue(base, job_id)
    _task(base, job_id, "prep")
    text = client_for(base).get("/jobs/fp/").text
    assert 'hx-get="/jobs/fp/progress"' in text and "queued=1" not in text


# ── never reload over unsaved text (#1523) ─────────────────────────────────────


@pytest.mark.parametrize("queued", [True, False], ids=["in-line", "in-flight"])
def test_neither_poll_reloads_over_unsaved_text(base: Path, queued: bool) -> None:
    """The filter asks ``jobPage.unsaved`` and does not throw without it: htmx stops asking on an error."""
    if queued:
        _enqueue(base, seed_job(base))
    else:
        _task(base, seed_job(base, stage="prep_in_progress"), "prep")
    html = client_for(base).get("/jobs/fp/").text
    assert f'hx-trigger="{TRIGGER}"' in html
    assert ("?queued=1" in html) == queued
    assert html.index('src="/static/job_page.js"') < html.index(TRIGGER)
    # htmx rewrites every bare name in a filter, so a function written there would break.
    assert "=>" not in TRIGGER and "function" not in TRIGGER


def test_the_page_script_compares_every_text_box_with_what_the_page_sent(base: Path) -> None:
    js = client_for(base).get("/static/job_page.js").text
    helper = js[js.index("unsaved: function") :].split("\n  },", 1)[0]
    assert "querySelectorAll('textarea')" in helper and "box.value !== box.defaultValue" in helper


def test_an_open_editor_holds_the_reload_until_cancel(base: Path) -> None:
    """So "Saved. findajob took this job out of the queue..." stays readable. The box is sent empty and
    filled by ``x-model``, so its text differs from its default, after a save too; Cancel empties it."""
    name = "Pat Doe Resume - Lakeside - Coordinator - 20260312.md"
    folder = make_folder(base, "lakeside", {name: "## Summary\nx"})
    _enqueue(base, seed_job(base, stage="materials_drafted", prep_folder_path=str(folder)))
    html = client_for(base).get("/jobs/fp/").text
    assert '<textarea name="content" x-model="content" rows="20" spellcheck="false"></textarea>' in html
    assert "@click=\"editing = false; content = ''\"" in html
