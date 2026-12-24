"""Behaviour of readers when ``jobs.prep_folder_path`` carries a stale base prefix (#1388).

A backup restored into a different layout keeps the old absolute prefix on
every row while the folders sit under the current ``companies/``. Each test
stores a path under a prefix that does not exist (inside ``tmp_path``) and puts
the real folder under the test's companies root.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import audit
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from tests.test_prep_phase_split import (  # noqa: F401  # fixtures are used by name
    COMPANY,
    JOB_ID,
    TITLE,
    URL,
    _seed_job,
    isolate_event_log,
    isolated_base,
    mocked_orchestrator,
)

FOLDER_NAME = "Acme_Eng_2026-05-13_120000"


def _stale(tmp_path: Path, *tail: str) -> str:
    """A stored path under a layout that is not on disk: ``<tmp>/oldlayout/state/companies/<tail>``."""
    return str(tmp_path / "oldlayout" / "state" / "companies" / Path(*tail))


def _build_db(db_path: Path) -> None:
    from findajob.db.migrate import apply_pending

    conn = sqlite3.connect(db_path)
    try:
        apply_pending(conn)
    finally:
        conn.close()


@pytest.fixture()
def stale_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from findajob import actions

    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))

    companies = tmp_path / "companies"
    folder = companies / FOLDER_NAME
    folder.mkdir(parents=True)
    (folder / "Candidate Resume - Acme - Sr Ops - 20260513-120000.md").write_text("R")
    (folder / "resume.pdf").touch()

    db_path = tmp_path / "pipeline.db"
    _build_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score, prep_folder_path) "
        "VALUES ('jid', 'fp', 'https://x.test', 'Sr Ops', 'Acme', 'test', 'materials_drafted', 8, ?)",
        (_stale(tmp_path, FOLDER_NAME),),
    )
    conn.commit()
    conn.close()

    mark_complete(tmp_path)
    app = create_app(companies_root=companies, db_path=db_path, base_root=tmp_path)
    client = TestClient(app, headers={"HX-Request": "true"})
    client._db_path = db_path  # type: ignore[attr-defined]
    return client


def _stored_path(client: TestClient) -> str:
    conn = sqlite3.connect(client._db_path)  # type: ignore[attr-defined]
    try:
        return conn.execute("SELECT prep_folder_path FROM jobs WHERE fingerprint='fp'").fetchone()[0]
    finally:
        conn.close()


@pytest.mark.classic_pages
def test_materials_page_opens_for_stale_prefix_row(stale_client: TestClient) -> None:
    resp = stale_client.get("/materials/fp")
    assert resp.status_code == 200
    assert "Candidate Resume - Acme - Sr Ops" in resp.text


def test_reject_moves_the_real_folder_and_stores_the_current_path(stale_client: TestClient, tmp_path: Path) -> None:
    real = tmp_path / "companies" / FOLDER_NAME
    resp = stale_client.post("/board/jobs/fp/reject", data={"reason": "Low Fit Score"})
    assert resp.status_code == 200

    new_path = _stored_path(stale_client)
    assert new_path == str(tmp_path / "companies" / "_rejected" / FOLDER_NAME)
    assert os.path.isdir(new_path)
    assert not real.exists()
    assert [f for f in os.listdir(new_path) if f.startswith("REJECTED_")]
    assert not (tmp_path / "oldlayout").exists()


@pytest.mark.usefixtures("isolated_base", "mocked_orchestrator", "isolate_event_log")
def test_phase_b_writes_into_the_resolved_folder() -> None:
    import findajob.prep.orchestrator as orch
    from findajob.prep.orchestrator import _run_prep_phase_b

    base = Path(orch.BASE)

    folder = base / "companies" / "prep-folder"
    folder.mkdir()
    (folder / "briefing.md").write_text("# Briefing\n\nContext.\n\n## Overall Recommendation\n\nApply.\n")
    stale = _stale(base, "prep-folder")

    db_path = str(base / "data" / "pipeline.db")
    _seed_job(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE jobs SET prep_folder_path=?, fit_score=80, probability_score=60 WHERE id=?", (stale, JOB_ID))
    conn.commit()
    conn.close()

    _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    written = {p.name for p in folder.glob("*.md")}
    assert any("Resume" in n for n in written), f"Phase B wrote nothing into the real folder: {written}"
    assert any("Cover" in n for n in written)
    assert not os.path.exists(stale)
    assert not (base / "oldlayout").exists(), "Phase B created the stale path"


def _health_body(monkeypatch: pytest.MonkeyPatch, base: Path, rows: list[tuple[str, str, str]]) -> str:
    """Run the health check over (company, stage, prep_folder_path) rows; return the notification body."""
    from findajob.notifications import health_check

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE jobs (id INTEGER PRIMARY KEY, title TEXT, company TEXT, stage TEXT, "
        "relevance_score INTEGER, created_at TEXT, stage_updated TEXT, prep_folder_path TEXT, dupe_of TEXT, "
        "speculative_briefing_folder TEXT, archived_at TEXT, scored_by TEXT, llm_relevance_score INTEGER)"
    )
    conn.execute("CREATE TABLE speculative_requests (briefing_folder TEXT, status TEXT)")
    for company, stage, path in rows:
        conn.execute(
            "INSERT INTO jobs (title, company, stage, prep_folder_path) VALUES ('T', ?, ?, ?)", (company, stage, path)
        )
    sent: list[str] = []
    monkeypatch.setattr(health_check, "recent_log_events", lambda hours=25: [{"event": "watchdog_run"}])
    monkeypatch.setattr(health_check, "db_connect", lambda: conn)
    monkeypatch.setattr(health_check, "BASE", str(base))
    monkeypatch.setattr(health_check, "send", lambda title, body, **kw: sent.append(body))
    health_check.cmd_health_check()
    return sent[0] if sent else ""


def test_health_check_does_not_count_a_remappable_row_as_orphaned(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "companies" / "Here_Eng").mkdir(parents=True)
    body = _health_body(monkeypatch, tmp_path, [("Here", "materials_drafted", _stale(tmp_path, "Here_Eng"))])
    assert "pointing to missing dir" not in body


def test_health_check_still_counts_a_truly_missing_folder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "companies" / "Here_Eng").mkdir(parents=True)
    body = _health_body(
        monkeypatch,
        tmp_path,
        [
            ("Here", "materials_drafted", _stale(tmp_path, "Here_Eng")),
            ("Gone", "materials_drafted", _stale(tmp_path, "Gone_Eng")),
        ],
    )
    assert "1 job(s) have prep_folder_path pointing to missing dir" in body
    assert "Gone" in body
    assert "Here:" not in body


def test_resolve_folder_rebases_a_stale_path_and_keeps_the_traversal_guard(tmp_path: Path) -> None:
    from findajob.web.folder_resolver import resolve_folder

    root = tmp_path / "companies"
    (root / "_applied" / "X").mkdir(parents=True)
    (tmp_path / "secret").mkdir()
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE jobs (fingerprint TEXT PRIMARY KEY, prep_folder_path TEXT)")
    conn.execute("INSERT INTO jobs VALUES ('stale', ?)", (_stale(tmp_path, "_applied", "X"),))
    conn.execute("INSERT INTO jobs VALUES ('escape', ?)", (_stale(tmp_path, "..", "..", "secret"),))
    conn.execute("INSERT INTO jobs VALUES ('outside', ?)", (str(tmp_path / "secret"),))

    assert resolve_folder("stale", conn, root) == (root / "_applied" / "X").resolve()
    assert resolve_folder("escape", conn, root) is None
    assert resolve_folder("outside", conn, root) is None


def test_find_briefing_resolves_a_stale_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from findajob import paths
    from findajob.prep.briefing import briefing_age_days, find_briefing

    folder = tmp_path / "companies" / "X"
    folder.mkdir(parents=True)
    (folder / "briefing.md").write_text("b")
    monkeypatch.setattr(paths, "BASE", str(tmp_path))
    stale = _stale(tmp_path, "X")
    assert find_briefing(stale) == folder / "briefing.md"
    assert briefing_age_days(stale) == 0


def test_interview_prep_runs_in_the_resolved_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Interview prep for a stale-prefix row generates into the real folder, never the stale path."""
    from findajob.interview import orchestrator as interview

    real = tmp_path / "companies" / FOLDER_NAME
    real.mkdir(parents=True)
    (real / "briefing.md").write_text("b")  # without research, the run stops before this (#1585)
    db_path = tmp_path / "pipeline.db"
    _build_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, raw_jd_text) "
        "VALUES ('jid', 'fp', 'https://x.test', 'Sr Ops', 'Acme', 'test', 'interview', ?, ?)",
        # A real posting: a short one is refused before generation (#1570).
        (_stale(tmp_path, FOLDER_NAME), "We run the operations team and need a senior lead for it. " * 2),
    )
    conn.commit()
    conn.close()

    seen: list[str] = []
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(interview, "DB_PATH", str(db_path))
    monkeypatch.setattr(interview, "BASE", str(tmp_path))
    monkeypatch.setattr(interview, "positional_argv", lambda: ["Acme", "Sr Ops", "jid"])
    monkeypatch.setattr(interview, "ntfy_send", lambda *a, **k: None)
    monkeypatch.setattr(interview, "_generate", lambda folder, *a, **k: seen.append(folder))

    interview._run_interview_prep()

    assert seen == [str(real)]
    assert not (tmp_path / "oldlayout").exists()
