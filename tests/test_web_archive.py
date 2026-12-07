"""Bring back an archived job: the Archived chip's row button, ``POST /jobs/{fp}/unarchive``, the
one-line result on the list and the archived job's own page (#1465, Task 8).

Archiving is a flag. Bringing a job back clears it and nothing else: the stage, the folder, ``feedback_log``
and the stage history stay as they were. Every job here is fictional.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions, config_loader
from findajob.web import job_actions, job_story, return_to
from findajob.web.app import create_app
from tests.job_page_seed import make_base, make_folder, seed_job
from tests.plain_copy import assert_plain, visible_text

AT = "2026-03-11T10:00:00+00:00"
BROUGHT_BACK_NOTICE = "Brought back. This job is in your lists again."


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr(job_story, "today_local", lambda tz=None, now=None: date(2026, 3, 12))


@pytest.fixture(autouse=True)
def _default_reasons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", tmp_path / "config" / "reject_reasons.yaml")


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def client(base: Path) -> TestClient:
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, follow_redirects=False)


def _db(base: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    return conn


def _row(base: Path, fp: str) -> sqlite3.Row:
    conn = _db(base)
    try:
        return conn.execute("SELECT * FROM jobs WHERE fingerprint = ?", (fp,)).fetchone()
    finally:
        conn.close()


def _count(base: Path, sql: str, *params: object) -> int:
    conn = _db(base)
    try:
        return conn.execute(sql, params).fetchone()[0]
    finally:
        conn.close()


def _seed_archived(base: Path, fp: str = "arc", stage: str = "applied", **cols: object) -> str:
    cols.setdefault("title", "Pier Scheduler")
    cols.setdefault("stage_updated", "2026-03-04 09:00:00")
    return seed_job(base, fingerprint=fp, stage=stage, archived_at=AT, **cols)


class _Forms(HTMLParser):
    """Every post form's ``action`` and the label of the button inside it."""

    def __init__(self) -> None:
        super().__init__()
        self.forms: list[tuple[str, str]] = []
        self._action: str | None = None
        self._label = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "form" and a.get("method") == "post":
            self._action, self._label = a.get("action") or "", ""

    def handle_data(self, data: str) -> None:
        if self._action is not None:
            self._label += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "form" and self._action is not None:
            self.forms.append((self._action, self._label.strip()))
            self._action = None


def _forms(html: str) -> list[tuple[str, str]]:
    parser = _Forms()
    parser.feed(html)
    return parser.forms


def _get(client: TestClient, url: str, **kw: object) -> str:
    response = client.get(url, **kw)  # type: ignore[arg-type]
    assert response.status_code == 200, (url, response.status_code)
    assert_plain(response.text)
    return response.text


def _unarchive_forms(html: str) -> list[tuple[str, str]]:
    return [(a, label) for a, label in _forms(html) if "/unarchive" in a]


# ── the Archived chip's rows ───────────────────────────────────────────────────


def test_each_archived_row_has_a_bring_back_form_that_carries_the_list_state(base: Path, client: TestClient) -> None:
    _seed_archived(base, "arc")
    html = _get(client, "/jobs/?view=archived")
    assert _unarchive_forms(html) == [("/jobs/arc/unarchive?from=jobs&view=archived", "Bring back")]
    assert "Archived" in visible_text(html)


def test_no_other_chip_has_a_bring_back_row_form(base: Path, client: TestClient) -> None:
    _seed_archived(base, "arc")
    seed_job(base, fingerprint="live", title="Live Job", company="Other Co", relevance_score=9)
    seed_job(base, fingerprint="done", title="Done Job", company="Third Co", stage="applied")
    for view in ("all", "new", "applied", "later"):
        assert _unarchive_forms(_get(client, f"/jobs/?view={view}")) == [], view


def test_show_more_rows_of_the_archived_chip_have_the_form_too(base: Path, client: TestClient) -> None:
    for i in range(52):
        _seed_archived(base, f"a{i:02d}", title=f"Archived Job {i}", company=f"Archive Co {i}")
    first = _get(client, "/jobs/?view=archived&show=none")
    assert len(_unarchive_forms(first)) == 50
    more = client.get("/jobs/rows?view=archived&show=none&offset=50", headers={"HX-Request": "true"})
    assert more.status_code == 200
    assert len(_unarchive_forms(more.text)) == 2
    assert all(
        a.startswith("/jobs/a") and "/unarchive?from=jobs&view=archived" in a for a, _ in _unarchive_forms(more.text)
    )


# ── the post ───────────────────────────────────────────────────────────────────


def test_bring_back_from_the_chip_clears_only_the_flag_and_answers_the_list(base: Path, client: TestClient) -> None:
    folder = make_folder(base, "arc-folder", {"briefing.md": "# Briefing\n"})
    job_id = _seed_archived(base, "arc", prep_folder_path=str(folder))
    before = _row(base, "arc")
    response = client.post("/jobs/arc/unarchive?from=jobs&view=archived")
    assert response.status_code == 303
    assert response.headers["location"] == "/jobs/?view=archived&done=brought_back&job=arc"
    after = _row(base, "arc")
    assert after["archived_at"] is None and after["archive_batch"] is None
    for col in ("stage", "stage_updated", "updated_at", "prep_folder_path"):
        assert after[col] == before[col], col
    assert folder.is_dir()
    assert _count(base, "SELECT COUNT(*) FROM feedback_log") == 0
    assert _count(base, "SELECT COUNT(*) FROM audit_log WHERE job_id = ? AND field_changed = 'stage'", job_id) == 0
    conn = _db(base)
    try:
        audit = [
            tuple(r)
            for r in conn.execute(
                "SELECT field_changed, old_value, new_value, changed_by FROM audit_log "
                "WHERE job_id = ? AND field_changed = 'archived'",
                (job_id,),
            )
        ]
    finally:
        conn.close()
    assert audit == [("archived", "1", "0", "user")]


def test_the_list_says_brought_back_with_no_undo(base: Path, client: TestClient) -> None:
    _seed_archived(base, "arc")
    location = client.post("/jobs/arc/unarchive?from=jobs&view=archived").headers["location"]
    html = _get(client, location)
    text = visible_text(html)
    assert re.search(r"Brought back: Pier Scheduler ?\.", text), text[:400]
    line = html[html.index('class="job-notice"') : html.index("</div>", html.index('class="job-notice"'))]
    assert "<form" not in line and "Undo" not in line
    # The job is in its own chip again, no longer in Archived.
    assert "Pier Scheduler" in visible_text(_get(client, "/jobs/?view=applied"))


def test_the_result_line_is_shown_only_while_the_job_is_brought_back(base: Path, client: TestClient) -> None:
    """A stale link to a job that is archived again shows nothing."""
    _seed_archived(base, "arc")
    html = _get(client, "/jobs/?view=archived&done=brought_back&job=arc")
    assert "Brought back:" not in visible_text(html)
    conn = _db(base)
    try:
        assert (
            job_actions.list_result(
                conn, return_to.BROUGHT_BACK, "arc", return_to.Origin("jobs", (("view", "archived"),))
            )
            is None
        )
        conn.execute("UPDATE jobs SET archived_at = NULL WHERE fingerprint = 'arc'")
        conn.commit()
        line = job_actions.list_result(
            conn, return_to.BROUGHT_BACK, "arc", return_to.Origin("jobs", (("view", "archived"),))
        )
    finally:
        conn.close()
    assert line is not None and line.label == "Brought back" and line.undo_action == ""
    assert line.title == "Pier Scheduler"


def test_a_post_with_no_origin_stays_on_the_job_page_and_says_it_is_back(base: Path, client: TestClient) -> None:
    _seed_archived(base, "arc")
    response = client.post("/jobs/arc/unarchive")
    assert response.status_code == 303
    assert response.headers["location"] == "/jobs/arc/?done=brought_back#actions"
    assert _row(base, "arc")["archived_at"] is None
    html = _get(client, "/jobs/arc/?done=brought_back")
    assert BROUGHT_BACK_NOTICE in visible_text(html)
    # Back in its stage, its page offers its stage's actions again.
    assert "Bring back" not in visible_text(html)


def test_an_htmx_post_stays_on_the_job_page(base: Path, client: TestClient) -> None:
    _seed_archived(base, "arc")
    response = client.post("/jobs/arc/unarchive?from=jobs&view=archived", headers={"HX-Request": "true"})
    assert response.status_code == 303
    assert response.headers["location"].startswith("/jobs/arc/?from=jobs&view=archived&done=brought_back")


def test_an_unknown_job_is_a_404(client: TestClient) -> None:
    assert client.post("/jobs/nope/unarchive?from=jobs&view=archived").status_code == 404


def test_a_job_that_is_not_archived_answers_as_a_brought_back_job(base: Path, client: TestClient) -> None:
    """A second Bring back (outcome "already") is answered like the first, and writes nothing."""
    seed_job(base, fingerprint="live", stage="scored")
    response = client.post("/jobs/live/unarchive")
    assert response.status_code == 303
    assert response.headers["location"] == "/jobs/live/#actions"
    from_list = client.post("/jobs/live/unarchive?from=jobs&view=archived")
    assert from_list.status_code == 303
    assert from_list.headers["location"] == "/jobs/?view=archived&done=brought_back&job=live"
    assert _count(base, "SELECT COUNT(*) FROM audit_log WHERE field_changed = 'archived'") == 0


def test_a_cross_site_post_is_refused(base: Path, client: TestClient) -> None:
    _seed_archived(base, "arc")
    response = client.post("/jobs/arc/unarchive", headers={"Origin": "https://evil.example"})
    assert response.status_code == 403
    assert _row(base, "arc")["archived_at"] is not None


# ── the archived job's own page ────────────────────────────────────────────────


def test_an_archived_jobs_page_offers_only_bring_back(base: Path, client: TestClient) -> None:
    for fp, stage in (
        ("a1", "scored"),
        ("a2", "applied"),
        ("a3", "waitlisted"),
        ("a4", "rejected"),
        ("a5", "manual_review"),
    ):
        _seed_archived(base, fp, stage, company=f"Co {fp}", title=f"Job {fp}")
    for fp in ("a1", "a2", "a3", "a4", "a5"):
        html = _get(client, f"/jobs/{fp}/?from=jobs&view=archived")
        text = visible_text(html)
        assert job_actions.ARCHIVED_LINE in text, fp
        assert "You archived this job. It stays out of your lists until you bring it back." in text
        section = html[html.index('id="actions"') :]
        section = section[: section.index("</section>")]
        forms = _forms(section)
        assert forms == [(f"/jobs/{fp}/unarchive?from=jobs&view=archived", "Bring back")], (fp, forms)
        for word in ("Research", "I applied", "Later", "Pass", "Undo", "Keep"):
            assert word not in visible_text(section), (fp, word)


def test_an_archived_jobs_page_keeps_its_notes_and_story(base: Path, client: TestClient) -> None:
    _seed_archived(base, "arc", user_notes="Called the dock lead.")
    html = _get(client, "/jobs/arc/")
    assert "Called the dock lead." in visible_text(html)
    assert "/jobs/arc/notes" in html


def test_a_job_that_is_not_archived_keeps_its_own_panel(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="live", stage="scored")
    html = _get(client, "/jobs/live/")
    assert job_actions.ARCHIVED_LINE not in visible_text(html)
    assert not _unarchive_forms(html)


def test_an_archived_interview_job_offers_no_spend_control(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Study guide, flashcards, redo and podcast episodes spend money: none shows while archived (#1465)."""
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    folder = make_folder(
        base,
        "lakeside",
        {
            "JD - Lakeside Supply - Operations Coordinator.md": "posting",
            "Pat Doe Briefing - Lakeside Supply - Operations Coordinator - 20260312.md": "# Briefing\nText",
            "Pat Doe Interview Prep - Lakeside Supply - Operations Coordinator - 20260312.md": "# Notes\nAsk.",
            "Pat Doe Study Guide - Lakeside Supply - Operations Coordinator - 20260312.md": "# Guide\nThemes.",
        },
    )
    seed_job(
        base, fingerprint="pk", stage="interview", prep_folder_path=str(folder), stage_updated="2026-03-15 15:00:00"
    )

    live = _get(client, "/jobs/pk/")
    live_forms = {a.split("?")[0] for a, _ in _forms(live)}
    for spend in (
        "/materials/pk/study-guide",
        "/materials/pk/flashcards",
        "/jobs/pk/interview",
        "/materials/pk/podcast/brief",
    ):
        assert spend in live_forms, spend  # the control test: the same job unarchived does show them
    assert "Redo the prep pack" in visible_text(live)

    conn = _db(base)
    try:
        conn.execute("UPDATE jobs SET archived_at = ? WHERE fingerprint = 'pk'", (AT,))
        conn.commit()
    finally:
        conn.close()
    html = _get(client, "/jobs/pk/")
    text = visible_text(html)
    assert job_actions.ARCHIVED_LINE in text
    assert not any("/materials/" in a or a.split("?")[0].endswith("/interview") for a, _ in _forms(html)), _forms(html)
    for word in ("Redo the prep pack", "Write it again", "Make flashcards", "Make this episode", "Make it again"):
        assert word not in text, word
    assert "/podcast/" not in html
    # Reading what exists stays: the interview notes and the study guide.
    assert "Interview notes" in text and "Study guide" in text
