"""Route tests for on-demand podcast generation (POST /materials/{fp}/podcast/{fmt}).

Covers the missing-artifacts path (#1029): when the briefing or interview-prep
markdown is not yet on disk — e.g. the operator clicks a podcast Generate button
while interview-prep is still generating those artifacts — the route must
redirect gracefully with ``?podcast_error=missing_artifacts`` rather than raise a
raw 409. The page is ``hx-boost``ed, so a raw 409 surfaces as a "Request failed"
toast and leaves the Alpine button stuck on "Generating…"; a 303 lets HTMX follow
the redirect, swap the page, and render a readable banner.

Per the test-real-codepath discipline (#610/#611): ``record_start`` is NOT mocked,
so the ``background_tasks.kind`` CHECK constraint is exercised by the happy path.
"""

from __future__ import annotations

import html
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from findajob import audit, prep_queue, prep_queue_worker
from findajob.onboarding import mark_complete
from findajob.web import queue_words
from findajob.web.app import create_app
from tests.conftest import init_test_db
from tests.fetch_stand_ins import FETCH_STAND_INS

GOOD_JD = "Run the operations floor and own the plan for the site. " * 3


@pytest.fixture()
def folder_client(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))

    def _make(
        *,
        stage: str = "interview",
        with_briefing: bool = True,
        with_interview_prep: bool = True,
        jd: str | None = GOOD_JD,
        synthetic: int = 0,
    ) -> TestClient:
        companies = tmp_path / "companies"
        companies.mkdir(exist_ok=True)
        folder = companies / "Acme_Eng_2026-05-20_120000"
        folder.mkdir(exist_ok=True)
        (folder / "JD - Acme - Sr Ops.txt").write_text("JD body.")
        if with_briefing:
            (folder / "Tester Briefing - Acme - Sr Ops - 20260520-120000.md").write_text("# Briefing")
        if with_interview_prep:
            (folder / "Tester Interview Prep - Acme - Sr Ops - 20260520-120000.md").write_text("# Notes")

        db_path = tmp_path / "pipeline.db"
        if not db_path.exists():
            init_test_db(db_path)
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, "
            "raw_jd_text, synthetic) "
            "VALUES ('jid', 'fp', 'https://x.test', 'Sr Ops', 'Acme', 'test', ?, ?, ?, ?)",
            (stage, str(folder), jd, synthetic),
        )
        conn.commit()
        conn.close()

        mark_complete(tmp_path)
        app = create_app(companies_root=companies, db_path=db_path, base_root=tmp_path)
        return TestClient(app)

    return _make


# ── Missing artifacts (#1029) ────────────────────────────────────────────


def test_podcast_post_missing_interview_prep_redirects(folder_client):
    """The reported bug: briefing present, interview-prep not yet written."""
    client = folder_client(with_briefing=True, with_interview_prep=False)
    resp = client.post("/materials/fp/podcast/brief", follow_redirects=False)
    assert resp.status_code == 303
    assert "podcast_error=missing_artifacts" in resp.headers["location"]


def test_podcast_post_missing_briefing_redirects(folder_client):
    client = folder_client(with_briefing=False, with_interview_prep=True)
    resp = client.post("/materials/fp/podcast/brief", follow_redirects=False)
    assert resp.status_code == 303
    assert "podcast_error=missing_artifacts" in resp.headers["location"]


# ── Happy path (route had no prior coverage) ─────────────────────────────


@patch("findajob.interview.orchestrator.generate_podcast_for_job")
def test_podcast_post_triggers_and_redirects(mock_gen, folder_client):
    client = folder_client(with_briefing=True, with_interview_prep=True)
    resp = client.post("/materials/fp/podcast/brief", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/materials/fp")
    assert "podcast_error" not in resp.headers["location"]
    mock_gen.assert_called_once()


def test_podcast_post_with_an_unusable_key_says_podcasts_are_unavailable(folder_client, monkeypatch):
    """A stale page can still POST: the key check stops it before any spend, with the plain sentence."""
    from findajob.interview import orchestrator

    monkeypatch.setenv("GEMINI_API_KEY", "test key")
    monkeypatch.setattr("findajob.llm.model_resolver.direct_model", lambda *_a, **_k: None)
    client = folder_client(with_briefing=True, with_interview_prep=True)
    with patch.object(orchestrator, "run_role") as run_role:
        resp = client.post("/materials/fp/podcast/brief", follow_redirects=False)
    run_role.assert_not_called()
    assert resp.status_code == 303
    assert "podcast_error=podcasts_unavailable" in resp.headers["location"]


@patch("findajob.interview.orchestrator.generate_podcast_for_job")
def test_podcast_post_unknown_format_is_refused(mock_gen, folder_client):
    """#1169: the format is checked against PODCAST_FORMATS, not a prompt dict."""
    client = folder_client(with_briefing=True, with_interview_prep=True)
    resp = client.post("/materials/fp/podcast/not_a_format", follow_redirects=False)
    assert resp.status_code == 400
    assert "Unknown podcast format" in resp.text
    mock_gen.assert_not_called()


# ── Banner render ────────────────────────────────────────────────────────


@pytest.mark.classic_pages
def test_podcast_missing_artifacts_banner_renders(folder_client, monkeypatch):
    """The 303 lands here; the folder page must render a readable banner
    (the podcast section requires GEMINI_API_KEY to be configured)."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    client = folder_client()
    resp = client.get("/materials/fp?podcast_error=missing_artifacts")
    assert resp.status_code == 200
    assert "aren't ready yet" in resp.text
    assert "Request failed" not in resp.text


@pytest.mark.classic_pages
def test_an_unusable_key_keeps_existing_podcasts_and_hides_the_make_buttons(folder_client, tmp_path, monkeypatch):
    """Playing a podcast already made needs no key; making one needs a key findajob can send."""
    monkeypatch.setenv("GEMINI_API_KEY", "test key")
    client = folder_client()
    (tmp_path / "companies" / "Acme_Eng_2026-05-20_120000" / "interview_prep_podcast_brief.mp3").write_bytes(b"ID3")
    resp = client.get("/materials/fp")
    assert resp.status_code == 200
    assert "interview_prep_podcast_brief.mp3" in resp.text
    assert "<audio" in resp.text
    assert "/materials/fp/podcast/" not in resp.text
    text = " ".join(resp.text.replace("&#39;", "'").split())
    assert "New podcasts can't be made: the Gemini key in settings can't be used." in text


@pytest.mark.classic_pages
def test_a_usable_key_shows_the_make_buttons(folder_client, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    resp = folder_client().get("/materials/fp")
    assert "/materials/fp/podcast/brief" in resp.text
    assert "can't be used" not in resp.text.replace("&#39;", "'")


# ── An unusable TTS entry in config/model_pricing.yaml (#1169) ────────────

PODCASTS_UNAVAILABLE = "Podcasts aren't available right now."


@patch("findajob.interview.orchestrator.generate_podcast_for_job")
def test_podcast_post_with_an_unusable_tts_entry_redirects_with_its_own_code(mock_gen, folder_client):
    from findajob.llm.model_resolver import DirectModelUnavailable

    mock_gen.side_effect = DirectModelUnavailable("model_pricing.yaml has no direct_models mapping")
    client = folder_client(with_briefing=True, with_interview_prep=True)
    resp = client.post("/materials/fp/podcast/brief", follow_redirects=False)
    assert resp.status_code == 303
    assert "podcast_error=podcasts_unavailable" in resp.headers["location"]


@patch("findajob.interview.orchestrator.generate_podcast_for_job")
def test_podcast_post_with_any_other_failure_keeps_generation_failed(mock_gen, folder_client):
    mock_gen.side_effect = RuntimeError("boom")
    client = folder_client(with_briefing=True, with_interview_prep=True)
    resp = client.post("/materials/fp/podcast/brief", follow_redirects=False)
    assert resp.status_code == 303
    assert "podcast_error=generation_failed" in resp.headers["location"]


@pytest.mark.classic_pages
def test_podcasts_unavailable_banner_says_the_approved_sentence(folder_client, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    client = folder_client()
    resp = client.get("/materials/fp?podcast_error=podcasts_unavailable")
    assert resp.status_code == 200
    assert PODCASTS_UNAVAILABLE.replace("'", "&#39;") in resp.text or PODCASTS_UNAVAILABLE in resp.text
    assert "Podcast generation failed" not in resp.text


def test_an_unusable_tts_entry_stops_before_the_scriptwriter_runs(tmp_path, monkeypatch):
    """The scriptwriter costs money: a missing TTS entry must fail first."""
    from findajob.interview import orchestrator
    from findajob.llm import model_resolver
    from findajob.llm.model_resolver import DirectModelUnavailable

    def unusable(key, *, config_dir=None):
        raise DirectModelUnavailable("model_pricing.yaml is missing")

    monkeypatch.setattr(model_resolver, "direct_model", unusable)
    with patch.object(orchestrator, "run_role") as run_role:
        with pytest.raises(DirectModelUnavailable):
            orchestrator.generate_podcast_for_job(
                prep_folder=str(tmp_path),
                company="Acme",
                title="Sr Ops",
                job_id="jid",
                jd_text="JD",
                briefing="B",
                resume="R",
                cover="",
                critique="",
                interview_prep="P",
                cached_prefix="",
                podcast_format="brief",
            )
    run_role.assert_not_called()


# ── the auto-generate path: the ntfy body for an unusable TTS entry (#1169) ──


def _run_auto_path(exc: Exception):
    from findajob.interview import orchestrator

    events: list[tuple[str, dict]] = []
    sent: list[tuple[tuple, dict]] = []
    with (
        patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}),
        patch.object(orchestrator, "generate_podcast_for_job", side_effect=exc),
        patch.object(orchestrator, "log_event", side_effect=lambda name, **kw: events.append((name, kw))),
        patch.object(orchestrator, "ntfy_send", side_effect=lambda *a, **kw: sent.append((a, kw))),
    ):
        orchestrator._generate_podcast_if_configured(
            prep_folder="/x",
            company="Acme",
            title="Sr Ops",
            job_id="jid",
            jd_text="",
            briefing="",
            resume="",
            cover="",
            critique="",
            interview_prep="",
            cached_prefix="",
            conn=None,
        )
    return events, sent


def test_auto_path_ntfy_for_an_unusable_tts_entry_is_the_approved_sentence_only():
    from findajob.llm.model_resolver import DirectModelUnavailable

    internal = "model_pricing.yaml has no direct_models mapping"
    events, sent = _run_auto_path(DirectModelUnavailable(internal))
    assert len(sent) == 1
    (title, body), kw = sent[0]
    assert body == PODCASTS_UNAVAILABLE
    assert title == "Podcast failed: Acme — Sr Ops"
    assert kw == {"kind": "podcast_failed"}
    assert internal not in title + body
    assert "DirectModelUnavailable" not in title + body
    # the type and message go to the log
    logged = [kw for name, kw in events if name == "podcast_error"]
    assert len(logged) == 1
    assert "DirectModelUnavailable" in logged[0]["reason"] and internal in logged[0]["reason"]


def test_auto_path_ntfy_for_any_other_failure_keeps_todays_text():
    events, sent = _run_auto_path(RuntimeError("boom"))
    (title, body), kw = sent[0]
    assert title == "Podcast failed: Acme — Sr Ops"
    assert body == "RuntimeError: boom"
    assert kw == {"kind": "podcast_failed"}


def test_auto_path_ntfy_for_a_missing_format_file_is_the_approved_sentence_only():
    from findajob.interview.podcast_formats import PodcastFormatUnavailable

    internal = "Podcast format file for 'deep_dive' is unreadable at /some/config/roles/podcast_formats/deep_dive.md"
    events, sent = _run_auto_path(PodcastFormatUnavailable(internal))
    ((title, body), _kw) = sent[0]
    assert body == PODCASTS_UNAVAILABLE
    assert "/some/config" not in title + body
    logged = [kw for name, kw in events if name == "podcast_error"]
    assert internal in logged[0]["reason"]


@patch("findajob.interview.orchestrator.generate_podcast_for_job")
def test_podcast_post_with_a_missing_format_file_redirects_with_podcasts_unavailable(mock_gen, folder_client):
    from findajob.interview.podcast_formats import PodcastFormatUnavailable

    mock_gen.side_effect = PodcastFormatUnavailable("Podcast format file for 'brief' is empty: /x/brief.md")
    client = folder_client(with_briefing=True, with_interview_prep=True)
    resp = client.post("/materials/fp/podcast/brief", follow_redirects=False)
    assert resp.status_code == 303
    assert "podcast_error=podcasts_unavailable" in resp.headers["location"]


# ── a free-mode pause is not a failed generation (#1355) ─────────────────


def _task_rows(tmp_path: Path) -> list[tuple[str, str, str | None]]:
    db = sqlite3.connect(tmp_path / "pipeline.db")
    try:
        return db.execute("SELECT kind, status, error_message FROM background_tasks").fetchall()
    finally:
        db.close()


def _logged_events(tmp_path: Path) -> list[str]:
    import json

    path = tmp_path / "events.jsonl"
    return [json.loads(line)["event"] for line in path.read_text().splitlines()] if path.exists() else []


@pytest.mark.classic_pages
@pytest.mark.parametrize("reason", ["daily_cap", "model_unavailable", "busy", "no_credit"])
@patch("findajob.interview.orchestrator.generate_podcast_for_job")
def test_a_podcast_pause_records_paused_and_says_why_not_failed(mock_gen, reason, folder_client, tmp_path, monkeypatch):
    from findajob.llm import free_mode
    from findajob.llm.openrouter import FreeModelsPaused

    exc = FreeModelsPaused(reason=reason, role="podcast_scriptwriter")
    mock_gen.side_effect = exc
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    client = folder_client(with_briefing=True, with_interview_prep=True)
    resp = client.post("/materials/fp/podcast/brief", follow_redirects=False)

    assert resp.status_code == 303
    assert "generation_failed" not in resp.headers["location"]
    assert _task_rows(tmp_path) == [("podcast", "paused", free_mode.message_for(exc))]
    assert not [e for e in _logged_events(tmp_path) if "error" in e or "fail" in e]
    page = client.get(resp.headers["location"])
    assert page.status_code == 200
    assert free_mode.message_for(exc).replace("'", "&#39;") in page.text or free_mode.message_for(exc) in page.text
    assert "Podcast generation failed" not in page.text


# ── A missing posting (#1570) ────────────────────────────────────────────

_POSTING_SENTENCE = "This needs the job description, and the saved one is missing or too short."


def _task_count(tmp_path: Path) -> int:
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    try:
        return conn.execute("SELECT COUNT(*) FROM background_tasks").fetchone()[0]
    finally:
        conn.close()


@pytest.mark.parametrize("jd", [*FETCH_STAND_INS, "too short", None])
@patch("findajob.interview.orchestrator.generate_podcast_for_job")
def test_podcast_with_a_missing_posting_is_refused_and_records_nothing(mock_gen, folder_client, tmp_path, jd):
    client = folder_client(jd=jd)
    resp = client.post("/materials/fp/podcast/brief", follow_redirects=False)
    assert resp.status_code == 303
    assert "podcast_error=posting_missing" in resp.headers["location"]
    mock_gen.assert_not_called()
    assert _task_count(tmp_path) == 0


@patch("findajob.interview.orchestrator.generate_podcast_for_job")
def test_podcast_with_a_missing_posting_for_an_unknown_job_still_404s(mock_gen, folder_client):
    """The posting check comes after the not-found check, so a missing job still 404s."""
    client = folder_client(jd="short")
    assert client.post("/materials/nope/podcast/brief", follow_redirects=False).status_code == 404
    mock_gen.assert_not_called()


@patch("findajob.interview.orchestrator.generate_podcast_for_job")
def test_podcast_for_a_synthetic_job_with_a_short_posting_still_generates(mock_gen, folder_client):
    client = folder_client(jd="short", synthetic=1)
    resp = client.post("/materials/fp/podcast/brief", follow_redirects=False)
    assert "podcast_error" not in resp.headers["location"]
    mock_gen.assert_called_once()


@pytest.mark.classic_pages
def test_podcast_posting_missing_banner_renders(folder_client, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    client = folder_client()
    resp = client.get("/materials/fp?podcast_error=posting_missing")
    assert _POSTING_SENTENCE in resp.text
    assert "aren't ready yet" not in resp.text


def _refusing_gate():
    from findajob.spend_ceiling import LaunchGateRefusal

    return LaunchGateRefusal(current_sum_usd=50.0, ceiling_usd=50.0)


@patch("findajob.interview.orchestrator.generate_podcast_for_job")
def test_podcast_missing_posting_is_named_before_the_spend_ceiling(mock_gen, folder_client):
    client = folder_client(jd="short")
    with patch("findajob.spend_ceiling.check_launch_gate", return_value=_refusing_gate()):
        resp = client.post("/materials/fp/podcast/brief", follow_redirects=False)
    assert "podcast_error=posting_missing" in resp.headers["location"]
    assert "spend_ceiling" not in resp.headers["location"]
    mock_gen.assert_not_called()


# ── a Redo that waits in the prep queue (#1523) ──────────────────────────


def _sql(tmp_path: Path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    try:
        rows = conn.execute(sql).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def _enqueue(tmp_path: Path, action: str = "redo", hold: str = "NULL") -> None:
    _sql(tmp_path, f"INSERT INTO prep_queue (job_id, action, hold_reason) VALUES ('jid', '{action}', {hold})")


@pytest.fixture()
def wakes(monkeypatch) -> list[None]:
    calls: list[None] = []
    monkeypatch.setattr(prep_queue_worker, "wake", lambda: calls.append(None))
    return calls


@pytest.mark.parametrize("hold", ["NULL", "'budget'"], ids=["in-line", "held"])
@pytest.mark.parametrize(
    ("next_name", "where"),
    [("", "/materials/fp?podcast_note=took_out#podcasts"), ("job", "/jobs/fp/?podcast_note=took_out#listen")],
)
def test_making_an_episode_first_takes_a_waiting_redo_out(folder_client, tmp_path, wakes, next_name, where, hold):
    client = folder_client(stage="materials_drafted")
    _enqueue(tmp_path, hold=hold)
    seen: list[tuple] = []

    def _generate(**_kw):
        seen.append((_sql(tmp_path, "SELECT * FROM prep_queue"), _sql(tmp_path, "SELECT status FROM background_tasks")))

    with patch("findajob.interview.orchestrator.generate_podcast_for_job", side_effect=_generate):
        resp = client.post("/materials/fp/podcast/brief", data={"next": next_name}, follow_redirects=False)

    assert (resp.status_code, resp.headers["location"]) == (303, where)
    assert seen == [([], [("running",)])]  # gone before the paid work, which a new Redo click sees running
    assert len(wakes) == 1


@patch("findajob.interview.orchestrator.generate_podcast_for_job", side_effect=RuntimeError("boom"))
def test_a_failed_episode_still_says_the_job_left_the_queue(_gen, folder_client, tmp_path, wakes):
    client = folder_client(stage="materials_drafted")
    _enqueue(tmp_path)
    resp = client.post("/materials/fp/podcast/brief", data={"next": "job"}, follow_redirects=False)
    want = "/jobs/fp/?podcast_error=generation_failed&podcast_note=took_out#listen"
    assert resp.headers["location"] == want


@patch("findajob.interview.orchestrator.generate_podcast_for_job")
def test_a_refused_episode_or_another_queued_action_keeps_the_row(mock_gen, folder_client, tmp_path, wakes):
    client = folder_client(stage="materials_drafted", with_interview_prep=False)
    _enqueue(tmp_path)
    client.post("/materials/fp/podcast/brief", follow_redirects=False)
    mock_gen.assert_not_called()
    assert _sql(tmp_path, "SELECT action FROM prep_queue") == [("redo",)]

    _sql(tmp_path, "UPDATE prep_queue SET action='write'")
    (tmp_path / "companies" / "Acme_Eng_2026-05-20_120000" / "T Interview Prep - Acme.md").write_text("# Notes")
    resp = client.post("/materials/fp/podcast/brief", follow_redirects=False)
    mock_gen.assert_called_once()
    assert "podcast_note" not in resp.headers["location"]
    assert _sql(tmp_path, "SELECT action FROM prep_queue") == [("write",)] and wakes == []


@patch("findajob.interview.orchestrator.generate_podcast_for_job")
def test_a_redo_that_claims_first_stops_the_episode_before_any_spend(
    mock_gen, folder_client, tmp_path, wakes, monkeypatch
):
    client = folder_client(stage="materials_drafted")
    _enqueue(tmp_path)
    real = prep_queue.remove

    def _claimed_first(db, job_id, **kw):
        _sql(tmp_path, "UPDATE jobs SET stage='prep_in_progress'")
        return real(db, job_id, **kw)

    monkeypatch.setattr(prep_queue, "remove", _claimed_first)
    resp = client.post("/materials/fp/podcast/brief", follow_redirects=False)

    mock_gen.assert_not_called()
    assert resp.headers["location"] == "/materials/fp?podcast_error=missing_artifacts"
    assert _sql(tmp_path, "SELECT kind, status FROM background_tasks") == [("podcast", "failed")]


@patch("findajob.interview.orchestrator.generate_podcast_for_job")
def test_a_locked_queue_makes_no_episode_and_keeps_the_row(mock_gen, folder_client, tmp_path, wakes, monkeypatch):
    client = folder_client(stage="materials_drafted")
    _enqueue(tmp_path)

    def _locked(*_a, **_kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(prep_queue, "remove", _locked)
    resp = client.post("/materials/fp/podcast/brief", follow_redirects=False)

    mock_gen.assert_not_called()
    assert resp.headers["location"] == "/materials/fp?podcast_error=generation_failed"
    assert _sql(tmp_path, "SELECT action FROM prep_queue") == [("redo",)]
    assert _sql(tmp_path, "SELECT kind, status FROM background_tasks") == [("podcast", "failed")]


@patch("findajob.interview.orchestrator.generate_podcast_for_job")
def test_the_episode_is_recorded_before_the_redo_leaves(_gen, folder_client, tmp_path, wakes, monkeypatch):
    """The other order leaves a moment in which a new Redo could be queued unseen."""
    client = folder_client(stage="materials_drafted")
    _enqueue(tmp_path)
    seen: list[list[tuple]] = []
    real = prep_queue.remove

    def _remove(db, job_id, **kw):
        seen.append(_sql(tmp_path, "SELECT kind, status FROM background_tasks"))
        return real(db, job_id, **kw)

    monkeypatch.setattr(prep_queue, "remove", _remove)
    client.post("/materials/fp/podcast/brief", follow_redirects=False)

    assert seen == [[("podcast", "running")]]


@pytest.mark.classic_pages
@pytest.mark.parametrize(
    ("drafts", "synthetic", "research_only"),
    [(False, 0, True), (True, 0, False), (False, 1, False)],
    ids=["research only", "drafts", "outreach"],
)
def test_both_pages_say_the_job_left_the_queue_only_while_it_is_out(
    folder_client, tmp_path, monkeypatch, drafts, synthetic, research_only
):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    client = folder_client(stage="materials_drafted", synthetic=synthetic)
    if drafts:
        folder = tmp_path / "companies" / "Acme_Eng_2026-05-20_120000"
        (folder / "Tester Resume - Acme - Sr Ops - 20260520-120000.md").write_text("draft")
    deletes = (queue_words.EPISODE_TOOK_OUT_CLASSIC, queue_words.EPISODE_TOOK_OUT)
    refused = (queue_words.EPISODE_TOOK_OUT_RESEARCH_CLASSIC, queue_words.EPISODE_TOOK_OUT_RESEARCH)
    shown, hidden = (refused, deletes) if research_only else (deletes, refused)
    pages = tuple(zip(("/materials/fp", "/jobs/fp/"), shown, strict=True))
    for (url, _), words in zip(pages, hidden, strict=True):
        assert words not in html.unescape(client.get(f"{url}?podcast_note=took_out").text)

    def _page(url: str, note: str) -> str:
        return html.unescape(client.get(f"{url}?podcast_note={note}").text)

    for url, words in pages:
        assert words in _page(url, "took_out")
        assert words not in _page(url, "other")
    _enqueue(tmp_path)
    for url, words in pages:
        assert words not in _page(url, "took_out")


@pytest.mark.parametrize("path", ["study-guide", "flashcards"])
def test_the_study_buttons_are_refused_at_every_stage_a_redo_can_wait_at(folder_client, tmp_path, path):
    client = folder_client(stage="materials_drafted")
    for stage in ("scored", "briefing_ready", "materials_drafted", "waitlisted", "rejected"):
        _sql(tmp_path, f"UPDATE jobs SET stage='{stage}'")
        assert client.post(f"/materials/fp/{path}", follow_redirects=False).status_code == 409
