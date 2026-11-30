"""Routes tests for speculative ingest. FastAPI TestClient + in-memory DB."""

from __future__ import annotations

import json as _json
import sqlite3
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from findajob.web.app import create_app
from findajob.web.routes import speculative as spec_routes


def _make_app(db_path: Path) -> FastAPI:
    """Build the real app via ``create_app`` so the Jinja globals registered
    on ``app.state.templates`` (including #618's ``onboarding_complete``) are
    available to speculative status/review renders. Pre-#635 this fixture
    built a bare ``FastAPI()`` and included only the speculative router —
    fast, but it left ``base.html``'s ``{% if onboarding_complete(request) %}``
    pointing at an unregistered global, which trips ``UndefinedError`` on
    every full-page render (status + review)."""
    base_root = db_path.parent
    companies_root = base_root / "companies"
    companies_root.mkdir(exist_ok=True)
    app = create_app(
        companies_root=companies_root,
        db_path=db_path,
        base_root=base_root,
    )
    # The onboarding guard is orthogonal to speculative routing — keep the
    # tests scoped to speculative behavior, not sentinel state.
    app.state.onboarding_complete = True
    # Speculative still reads ``DB_PATH`` directly off the module; tests
    # override that pointer here. Eventually this should move to
    # ``app.state.db_path`` along with the rest of the router modules.
    spec_routes.DB_PATH = db_path
    return app


def _make_db(tmp_path: Path) -> Path:
    """Build a tmp pipeline.db via the production migration runner.

    Pre-M5/M6 this fixture maintained a hand-written subset of the schema
    that drifted whenever a column landed (#339 cumulative_cost_usd,
    M6 background_tasks). Using apply_pending eliminates the drift surface.
    """
    from findajob.db.migrate import apply_pending

    db = tmp_path / "p.db"
    conn = sqlite3.connect(str(db))
    try:
        apply_pending(conn)
    finally:
        conn.close()
    return db


# Approve path now uses the same fixture — apply_pending creates jobs +
# audit_log alongside speculative_requests, so the previous _make_db_with_jobs
# split is unnecessary.
_make_db_with_jobs = _make_db


# ── T21: POST /ingest/speculative ────────────────────────────────────────


def test_post_speculative_inserts_row_and_spawns_subprocess(tmp_path):
    db = _make_db(tmp_path)
    app = _make_app(db)
    client = TestClient(app)

    with patch("findajob.web.routes.speculative.subprocess.Popen") as mock_popen:
        # The launcher reads ``proc.pid`` to backfill background_tasks.pid;
        # the SQLite UPDATE binds it as INTEGER, so a MagicMock pid trips
        # ProgrammingError. A real int keeps the launcher happy.
        mock_popen.return_value.pid = 99999
        resp = client.post(
            "/ingest/speculative",
            data={"company": "PSIQuantum", "hint": "advanced computing", "personal_notes": ""},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/speculative/status/")
    assert mock_popen.call_count == 1
    args = mock_popen.call_args[0][0]
    assert any("run_speculative_research.py" in str(a) for a in args)

    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM speculative_requests").fetchone()
    assert row is not None
    assert row["company"] == "PSIQuantum"
    assert row["status"] == "researching"


def test_post_speculative_rejects_empty_company(tmp_path):
    db = _make_db(tmp_path)
    app = _make_app(db)
    client = TestClient(app)
    resp = client.post(
        "/ingest/speculative",
        data={"company": "", "hint": "", "personal_notes": ""},
        follow_redirects=False,
    )
    assert resp.status_code == 400


# ── T22: status page + poll fragment ─────────────────────────────────────


def test_get_status_renders_researching(tmp_path):
    db = _make_db(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute("INSERT INTO speculative_requests (company, status) VALUES ('PSI', 'researching')")
    conn.commit()
    conn.close()

    app = _make_app(db)
    client = TestClient(app)
    resp = client.get("/speculative/status/1")
    assert resp.status_code == 200
    assert "Researching" in resp.text


def test_poll_returns_fragment(tmp_path):
    db = _make_db(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO speculative_requests (company, status, error_message) VALUES ('PSI', 'failed', 'budget exceeded')"
    )
    conn.commit()
    conn.close()

    app = _make_app(db)
    client = TestClient(app)
    resp = client.get("/speculative/status/1/poll")
    assert resp.status_code == 200
    assert "Research failed" in resp.text
    assert "budget exceeded" in resp.text
    # The retry/trash forms on the failed-status fragment must opt out of
    # hx-boost so the 303 redirect navigates the browser (#319).
    assert 'hx-boost="false"' in resp.text


def test_researching_fragment_preserves_hx_trigger_across_swaps(tmp_path):
    """The fragment is swapped via outerHTML, so the rendered branch element
    itself must carry id="status" + hx-* attrs. Without this, the first swap
    drops the trigger and polling silently stops after one tick (#485)."""
    db = _make_db(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute("INSERT INTO speculative_requests (company, status) VALUES ('PSI', 'researching')")
    conn.commit()
    conn.close()

    app = _make_app(db)
    client = TestClient(app)
    # The poll endpoint returns just the fragment (what htmx swaps in).
    resp = client.get("/speculative/status/1/poll")
    assert resp.status_code == 200
    assert 'id="status"' in resp.text
    assert 'hx-trigger="every 5s"' in resp.text
    assert 'hx-get="/speculative/status/1/poll"' in resp.text
    assert 'hx-swap="outerHTML"' in resp.text


def test_status_page_renders_hx_trigger_inline(tmp_path):
    """The full status page must also render the hx-trigger directly so the
    initial page load arms the poll without depending on a wrapper. #485."""
    db = _make_db(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute("INSERT INTO speculative_requests (company, status) VALUES ('PSI', 'researching')")
    conn.commit()
    conn.close()

    app = _make_app(db)
    client = TestClient(app)
    resp = client.get("/speculative/status/1")
    assert resp.status_code == 200
    assert 'hx-trigger="every 5s"' in resp.text


# ── #561: status page enriched with background_tasks info ───────────────────


def test_status_page_surfaces_background_task_pid_and_started_at(tmp_path):
    """Researching status shows the latest background_tasks row's PID + started_at.

    The operator can confirm a subprocess is actually running rather than
    relying on the workflow-level ``researching`` status alone.
    """
    db = _make_db(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute("INSERT INTO speculative_requests (company, status) VALUES ('PSI', 'researching')")
    conn.execute(
        "INSERT INTO background_tasks (id, job_id, kind, started_at, status, pid) "
        "VALUES (10, '1', 'speculative_research', '2026-05-09 01:00:00', 'running', 12345)"
    )
    conn.commit()
    conn.close()

    app = _make_app(db)
    client = TestClient(app)
    resp = client.get("/speculative/status/1")
    assert resp.status_code == 200
    assert "Researching" in resp.text
    assert "Subprocess started at 2026-05-09 01:00:00" in resp.text
    assert "PID 12345" in resp.text


def test_status_page_uses_latest_background_task_when_multiple(tmp_path):
    """When a request has multiple background_tasks rows (regenerate path),
    the status page surfaces the latest by id — that's the current run.
    """
    db = _make_db(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute("INSERT INTO speculative_requests (company, status) VALUES ('PSI', 'researching')")
    # Earlier run (failed); newer run (still running)
    conn.execute(
        "INSERT INTO background_tasks (id, job_id, kind, started_at, status, pid, error_message) "
        "VALUES (5, '1', 'speculative_research', '2026-05-09 00:00:00', 'failed', 99, 'old failure')"
    )
    conn.execute(
        "INSERT INTO background_tasks (id, job_id, kind, started_at, status, pid) "
        "VALUES (10, '1', 'speculative_research', '2026-05-09 01:00:00', 'running', 12345)"
    )
    conn.commit()
    conn.close()

    app = _make_app(db)
    client = TestClient(app)
    resp = client.get("/speculative/status/1")
    assert "PID 12345" in resp.text
    assert "old failure" not in resp.text  # earlier row's error must not leak through


def test_failed_status_falls_back_to_background_task_error_when_main_empty(tmp_path):
    """When ``speculative_requests.error_message`` is empty but the
    background_tasks row has an error_message (e.g., Popen failure captured
    by ``record_failed``), the fragment shows the bg_task message.
    """
    db = _make_db(tmp_path)
    conn = sqlite3.connect(str(db))
    # speculative_requests.error_message is NULL — Popen failed before the
    # orchestrator's except-handler could write the workflow-level message.
    conn.execute("INSERT INTO speculative_requests (company, status) VALUES ('PSI', 'failed')")
    conn.execute(
        "INSERT INTO background_tasks (id, job_id, kind, started_at, finished_at, status, error_message) "
        "VALUES (10, '1', 'speculative_research', '2026-05-09 01:00:00', '2026-05-09 01:00:02', "
        "'failed', 'Popen failed: ENOENT')"
    )
    conn.commit()
    conn.close()

    app = _make_app(db)
    client = TestClient(app)
    resp = client.get("/speculative/status/1")
    assert "Popen failed: ENOENT" in resp.text


def test_status_page_handles_no_background_task_row(tmp_path):
    """Status page renders cleanly when no background_tasks row exists yet
    (race window between speculative_requests INSERT and background_tasks INSERT,
    or a pre-M6 row that predates the writeback contract).
    """
    db = _make_db(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute("INSERT INTO speculative_requests (company, status) VALUES ('PSI', 'researching')")
    # No background_tasks row.
    conn.commit()
    conn.close()

    app = _make_app(db)
    client = TestClient(app)
    resp = client.get("/speculative/status/1")
    assert resp.status_code == 200
    # The bg_task block is conditional on `if bg_task` — must not appear.
    assert "Subprocess started at" not in resp.text


# ── T23: review page ─────────────────────────────────────────────────────


def test_get_review_renders_briefing_and_cards(tmp_path):
    db = _make_db(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute(
        """INSERT INTO speculative_requests (company, status, briefing_md, role_cards_json)
           VALUES ('PSI', 'ready_for_review', '# Briefing\nbody', ?)""",
        (
            _json.dumps(
                [
                    {
                        "title": "Critical Infra Eng",
                        "description": "Own GPU cluster bring-up.",
                        "why_this_fits_candidate": "Resume bullet match.",
                        "likely_team_or_org": "SiteOps",
                        "suggested_contact_type": "hiring_manager",
                    }
                ]
            ),
        ),
    )
    conn.commit()
    conn.close()

    app = _make_app(db)
    client = TestClient(app)
    resp = client.get("/speculative/review/1")
    assert resp.status_code == 200
    assert "Critical Infra Eng" in resp.text
    assert "Own GPU cluster bring-up" in resp.text
    assert "SiteOps" in resp.text
    # All cards default-checked (keep on by default)
    assert 'value="0" checked' in resp.text
    # The form must opt out of hx-boost so the 303 redirect from approve/regenerate/trash
    # is followed by the browser, not swallowed by HTMX (#319).
    assert 'hx-boost="false"' in resp.text


def test_get_review_redirects_when_not_ready(tmp_path):
    db = _make_db(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute("INSERT INTO speculative_requests (company, status) VALUES ('PSI', 'researching')")
    conn.commit()
    conn.close()

    app = _make_app(db)
    client = TestClient(app)
    resp = client.get("/speculative/review/1", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/speculative/status/1"


# ── T24: approve / regenerate / trash ────────────────────────────────────


def test_approve_writes_jobs_and_redirects_to_board(tmp_path):
    db = _make_db_with_jobs(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute(
        """INSERT INTO speculative_requests (company, status, briefing_md, role_cards_json, briefing_folder)
           VALUES ('PSI', 'ready_for_review', '# b', ?, 'PSI_SPECULATIVE_2026-04-28_140000')""",
        (
            _json.dumps(
                [
                    {
                        "title": "Eng A",
                        "description": "D",
                        "why_this_fits_candidate": "W",
                        "likely_team_or_org": "T",
                        "suggested_contact_type": "recruiter",
                    },
                    {
                        "title": "Eng B",
                        "description": "D",
                        "why_this_fits_candidate": "W",
                        "likely_team_or_org": "T",
                        "suggested_contact_type": "recruiter",
                    },
                ]
            ),
        ),
    )
    conn.commit()
    conn.close()

    app = _make_app(db)
    client = TestClient(app)
    resp = client.post("/speculative/approve/1", data={"keep": ["1"]}, follow_redirects=False)
    assert resp.status_code == 303
    # /board/ is not a registered route; canonical landing is /board/dashboard
    # (#485). Without this, the 303 → GET /board/ 404s with the FastAPI
    # default JSON detail.
    assert resp.headers["location"] == "/board/dashboard"

    conn = sqlite3.connect(str(db))
    titles = [r[0] for r in conn.execute("SELECT title FROM jobs").fetchall()]
    assert titles == ["[SPEC] Eng B"]


def test_trash_marks_status_and_redirects_to_ingest(tmp_path):
    db = _make_db(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute("INSERT INTO speculative_requests (company, status) VALUES ('PSI', 'ready_for_review')")
    conn.commit()
    conn.close()

    app = _make_app(db)
    client = TestClient(app)
    resp = client.post("/speculative/trash/1", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/ingest/"
    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT status FROM speculative_requests").fetchone()[0] == "trashed"


def test_regenerate_409_when_research_already_in_flight(tmp_path):
    db = _make_db(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute("INSERT INTO speculative_requests (company, status) VALUES ('PSI', 'researching')")
    conn.commit()
    conn.close()

    app = _make_app(db)
    client = TestClient(app)
    with patch("findajob.web.routes.speculative.subprocess.Popen") as mock_popen:
        resp = client.post("/speculative/regenerate/1", follow_redirects=False)
    assert resp.status_code == 409
    assert mock_popen.call_count == 0


# ── #1355: a request the free-model limit stopped ───────────────────────────


def test_paused_fragment_shows_the_reason_and_the_retry_form_not_failure(tmp_path):
    db = _make_db(tmp_path)
    conn = sqlite3.connect(str(db))
    sentence = "Free models are busy right now, so nothing was lost. Try again in a few minutes."
    conn.execute(
        "INSERT INTO speculative_requests (company, status, error_message) VALUES ('PSI', 'paused', ?)", (sentence,)
    )
    conn.commit()
    conn.close()

    client = TestClient(_make_app(db))
    for url in ("/speculative/status/1/poll", "/speculative/status/1"):
        resp = client.get(url)
        assert resp.status_code == 200
        assert sentence in resp.text
        assert "Research failed" not in resp.text
        assert "Research paused" in resp.text
        assert 'action="/speculative/regenerate/1"' in resp.text
        assert 'hx-boost="false"' in resp.text
        assert 'id="status"' in resp.text
        # A paused request is not polled: nothing is running.
        assert "hx-trigger" not in resp.text.split('id="status"', 1)[1].split(">", 1)[0]


def test_paused_fragment_falls_back_to_the_background_task_message(tmp_path):
    db = _make_db(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute("INSERT INTO speculative_requests (company, status) VALUES ('PSI', 'paused')")
    conn.execute(
        "INSERT INTO background_tasks (id, job_id, kind, started_at, finished_at, status, error_message) "
        "VALUES (10, '1', 'speculative_research', '2026-05-09 01:00:00', '2026-05-09 01:00:02', "
        "'paused', 'from the task row')"
    )
    conn.commit()
    conn.close()
    resp = TestClient(_make_app(db)).get("/speculative/status/1/poll")
    assert "from the task row" in resp.text


def test_regenerate_accepts_a_paused_request(tmp_path):
    db = _make_db(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute("INSERT INTO speculative_requests (company, status) VALUES ('PSI', 'paused')")
    conn.commit()
    conn.close()
    client = TestClient(_make_app(db))
    with patch("findajob.web.routes.speculative.subprocess.Popen") as mock_popen:
        mock_popen.return_value.pid = 99999
        resp = client.post("/speculative/regenerate/1", follow_redirects=False)
    assert resp.status_code == 303
    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT status FROM speculative_requests WHERE id=1").fetchone()[0] == "researching"
    conn.close()


def test_paused_fragment_with_no_message_shows_no_invented_sentence(tmp_path):
    db = _make_db(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute("INSERT INTO speculative_requests (company, status) VALUES ('PSI', 'paused')")
    conn.commit()
    conn.close()
    resp = TestClient(_make_app(db)).get("/speculative/status/1/poll")
    assert "Research paused" in resp.text
    assert "Free models paused this research" not in resp.text
    assert "None" not in resp.text
