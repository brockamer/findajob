"""The free-mode launch gate and the D6 refusal (#1355).

``free_mode.launch_refusal(kind)`` answers "may this kind of work start?" before
anything is claimed. It refuses whole while a daily-cap pause is on and any role
of the kind would call a free model, and it refuses a kind with no vetted free
model when free mode is on and the account has no credit.

Model ids here are fake (``vendorx/...``); nothing calls OpenRouter.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from markupsafe import escape as html_escape

import findajob.paths
from findajob import audit, config_loader, openrouter_credits
from findajob.llm import free_mode, model_resolver
from findajob.llm.free_mode import D6_SENTENCE, KIND_ROLES, click_costs_money, launch_refusal
from findajob.onboarding import mark_complete
from findajob.web.app import create_app

FREE_ID = "vendorx/model-a:free"
PAID_ID = "vendorx/paid-model"

ALL_ROLES = sorted({role for roles in KIND_ROLES.values() for role in roles})
# Vetted for free mode in these tests: every prep and triage role, as the shipped list does.
VETTED = sorted(set(KIND_ROLES["prep"]) | set(KIND_ROLES["prep_phase_b"]) | set(KIND_ROLES["triage"]))


# ── fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch):
    """BASE -> tmp, a role file per role, no credit cache, no spend ceiling, no key."""
    monkeypatch.setattr(findajob.paths, "BASE", str(tmp_path))
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(config_loader, "_SPEND_CEILING_PATH", tmp_path / "no_ceiling.txt")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key")
    roles = tmp_path / "config" / "roles"
    roles.mkdir(parents=True)
    for role in ALL_ROLES:
        (roles / f"{role}.md").write_text(f"---\nmodel: openrouter:{PAID_ID}\n---\nBODY\n")
    free_mode._reset_credit_cache_for_tests()
    model_resolver._reset_event_memory()
    yield
    free_mode._reset_credit_cache_for_tests()


@pytest.fixture
def cfg(tmp_path: Path) -> Path:
    return tmp_path / "config"


def _vet(cfg: Path, roles=VETTED) -> None:
    lines = ["free_models:"] + [f"  {role}: {FREE_ID}" for role in roles]
    (cfg / "free_models.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _free_on(cfg: Path, roles=VETTED) -> None:
    _vet(cfg, roles)
    model_resolver.set_free_mode(True, config_dir=cfg)


def _pause(tmp_path: Path, *, hours: float = 3) -> datetime:
    resume = datetime.now(UTC) + timedelta(hours=hours)
    free_mode.record_pause(resume, "job_scorer", base=tmp_path)
    return resume


def _cap_sentence() -> str:
    pause = free_mode.active_pause()
    assert pause is not None
    return free_mode.message_for(pause)


def _credit(monkeypatch, *, no_credit: bool | None) -> MagicMock:
    """Stub the key check and the credit verdict; return the has_no_credit mock."""
    monkeypatch.setattr(
        openrouter_credits,
        "check_key",
        lambda key: openrouter_credits.KeyCheck(
            status="ok", info=openrouter_credits.KeyInfo(no_credit, None, None) if no_credit is not None else None
        ),
    )
    verdict = MagicMock(return_value=no_credit)
    monkeypatch.setattr(openrouter_credits, "has_no_credit", verdict)
    return verdict


# ── KIND_ROLES ────────────────────────────────────────────────────────────────


def test_required_roles_are_the_union_of_the_real_call_sites():
    derived = (
        set(KIND_ROLES["prep"])
        | set(KIND_ROLES["prep_phase_b"])
        | set(KIND_ROLES["triage"])
        | {"onboarding_interviewer", "voice_processor"}
    )
    assert derived == set(model_resolver.FREE_MODE_REQUIRED_ROLES)


def test_every_kind_the_brief_names_exists():
    assert set(KIND_ROLES) >= {
        "prep",
        "prep_phase_b",
        "interview_prep",
        "study_guide",
        "flashcards",
        "podcast",
        "speculative_research",
        "triage",
        "discover",
        "onboarding_interview",
    }
    assert KIND_ROLES["speculative_research"] == frozenset({"candidate_led_briefing", "speculative_roles_synth"})
    assert KIND_ROLES["discover"] == frozenset({"company_discoverer"})
    assert KIND_ROLES["triage"] == frozenset({"job_scorer"})
    assert KIND_ROLES["onboarding_interview"] == frozenset({"onboarding_interviewer"})
    assert "outreach_drafter" in KIND_ROLES["prep_phase_b"]
    assert KIND_ROLES["prep_phase_b"] < KIND_ROLES["prep"]


@pytest.mark.parametrize("free_role", ["company_researcher", "flashcard_generator"])
def test_interview_research_covers_both_halves(tmp_path, cfg, free_role):
    """A free role in the research or in the notes refuses the whole start while a pause is on (#1585)."""
    research = {"company_researcher", "briefing_writer", "fit_analyst"}
    assert KIND_ROLES["interview_research"] == research | KIND_ROLES["interview_prep"]
    _free_on(cfg, roles=[free_role])
    _pause(tmp_path)
    assert launch_refusal("interview_research") == _cap_sentence()


# ── click_costs_money (#1585) ─────────────────────────────────────────────────


def _no_web(monkeypatch) -> MagicMock:
    lookup = MagicMock(side_effect=AssertionError("a web request"))
    monkeypatch.setattr(openrouter_credits, "check_key", lookup)
    return lookup


@pytest.mark.parametrize("kind", ["interview_prep", "interview_research"])
def test_free_models_say_nothing_about_cost(cfg, monkeypatch, kind):
    lookup = _no_web(monkeypatch)
    assert click_costs_money(kind, podcast=False) is True  # free mode off
    _free_on(cfg, roles=ALL_ROLES)
    assert click_costs_money(kind, podcast=False) is False
    assert click_costs_money(kind, podcast=True) is True  # the voice is always paid
    _free_on(cfg, roles=[r for r in ALL_ROLES if r != "podcast_scriptwriter"])
    assert click_costs_money(kind, podcast=False) is False  # no podcast, so its script is not written
    _free_on(cfg, roles=[r for r in ALL_ROLES if r != "study_guide_generator"])
    assert click_costs_money(kind, podcast=False) is True
    lookup.assert_not_called()


def test_a_paid_podcast_or_an_unknown_model_says_it_costs_money(cfg, monkeypatch):
    _free_on(cfg, roles=ALL_ROLES)
    (cfg / "roles" / "fit_analyst.md").unlink()
    assert click_costs_money("interview_research", podcast=False) is True
    assert click_costs_money("interview_prep", podcast=False) is False
    assert click_costs_money("no_such_kind", podcast=False) is True

    def _boom(*_a, **_kw):
        raise OSError("no")

    monkeypatch.setattr(free_mode, "resolve", _boom)
    assert click_costs_money("interview_prep", podcast=False) is True


def test_unknown_kind_is_a_programming_error():
    with pytest.raises(ValueError):
        launch_refusal("no_such_kind")


# ── launch_refusal: the pause ─────────────────────────────────────────────────


def test_no_pause_free_mode_off_allows(cfg):
    assert launch_refusal("prep") is None


def test_pause_with_a_free_role_returns_the_cap_sentence(tmp_path, cfg):
    _free_on(cfg)
    _pause(tmp_path)
    got = launch_refusal("triage")
    assert got == _cap_sentence()
    assert got.startswith("findajob has used today's free requests and will continue ")
    assert "switch back to paid models now" in got


def test_mixed_work_is_refused_whole(tmp_path, cfg):
    # prep_phase_b: one role vetted (free), the rest still paid. The whole launch is refused.
    _free_on(cfg, roles=["resume_tailor"])
    _pause(tmp_path)
    assert launch_refusal("prep_phase_b") == _cap_sentence()


def test_a_pause_does_not_refuse_work_that_resolves_all_paid(tmp_path, cfg):
    _free_on(cfg, roles=["job_scorer"])
    _pause(tmp_path)
    assert launch_refusal("interview_prep") is None  # no free role in the kind, free mode on with credit
    assert launch_refusal("podcast") is None


def test_pause_with_free_mode_off_and_no_free_role_allows(tmp_path):
    _pause(tmp_path)
    assert launch_refusal("prep") is None


def test_operator_free_override_is_gated_by_a_pause_even_with_free_mode_off(tmp_path, cfg, real_override_file):
    (cfg / "model_overrides.yaml").write_text(f"overrides:\n  job_scorer: {FREE_ID}\n")
    _pause(tmp_path)
    assert launch_refusal("triage") == _cap_sentence()


def test_expired_pause_allows(tmp_path, cfg):
    _free_on(cfg)
    free_mode.record_pause(datetime.now(UTC) - timedelta(minutes=1), "job_scorer", base=tmp_path)
    assert launch_refusal("triage") is None


def test_switching_back_to_paid_models_opens_the_gate_at_once(tmp_path, cfg):
    _free_on(cfg)
    _pause(tmp_path)
    assert launch_refusal("prep") is not None
    model_resolver.set_free_mode(False, config_dir=cfg)
    free_mode.clear_pause()
    assert launch_refusal("prep") is None


def test_free_mode_off_never_reads_the_free_list(cfg):
    model_resolver._reset_event_memory()
    events: list[str] = []
    orig = model_resolver.log_event
    model_resolver.log_event = lambda name, **kw: events.append(name)  # type: ignore[assignment]
    try:
        assert launch_refusal("prep") is None  # config/free_models.yaml does not exist
    finally:
        model_resolver.log_event = orig  # type: ignore[assignment]
    assert "free_models_unreadable" not in events


# ── launch_refusal: D6 ────────────────────────────────────────────────────────


def test_d6_free_tier_account_without_a_vetted_model_is_refused(cfg, monkeypatch):
    _free_on(cfg)  # interview_prep roles are not in the vetted list
    _credit(monkeypatch, no_credit=True)
    assert launch_refusal("interview_prep") == "This step needs paid models. Add credit on OpenRouter to use it."
    assert launch_refusal("interview_prep") == D6_SENTENCE


def test_d6_paid_only_role_of_a_required_kind_is_refused(cfg, monkeypatch):
    # Phase B has paid-only roles in the shipped list; here: tailor vetted, the rest not.
    _free_on(cfg, roles=["resume_tailor"])
    _credit(monkeypatch, no_credit=True)
    assert launch_refusal("prep_phase_b") == D6_SENTENCE


def test_d6_account_with_credit_is_allowed(cfg, monkeypatch):
    _free_on(cfg)
    _credit(monkeypatch, no_credit=False)
    assert launch_refusal("interview_prep") is None


def test_d6_unknown_credit_is_allowed(cfg, monkeypatch):
    _free_on(cfg)
    _credit(monkeypatch, no_credit=None)
    assert launch_refusal("interview_prep") is None


def test_d6_kind_fully_vetted_is_allowed(cfg, monkeypatch):
    _free_on(cfg)
    verdict = _credit(monkeypatch, no_credit=True)
    assert launch_refusal("triage") is None
    verdict.assert_not_called()  # nothing needs paid models: no credit lookup


def test_d6_free_mode_off_is_never_refused(cfg, monkeypatch):
    _vet(cfg)
    verdict = _credit(monkeypatch, no_credit=True)
    assert launch_refusal("interview_prep") is None
    verdict.assert_not_called()


def test_d6_operator_free_override_on_an_unvetted_role_is_allowed(cfg, monkeypatch, real_override_file):
    _free_on(cfg)
    overrides = "overrides:\n" + "".join(f"  {r}: {FREE_ID}\n" for r in KIND_ROLES["podcast"])
    (cfg / "model_overrides.yaml").write_text(overrides)
    _credit(monkeypatch, no_credit=True)
    assert launch_refusal("podcast") is None


def test_d6_credit_lookup_is_cached_for_five_minutes(cfg, monkeypatch):
    _free_on(cfg)
    verdict = _credit(monkeypatch, no_credit=True)
    assert launch_refusal("interview_prep") == D6_SENTENCE
    assert launch_refusal("study_guide") == D6_SENTENCE
    assert verdict.call_count == 1
    # Past the TTL the lookup runs again.
    expires, key, value = free_mode._credit_cache  # type: ignore[misc]
    free_mode._credit_cache = (expires - 301, key, value)
    assert launch_refusal("interview_prep") == D6_SENTENCE
    assert verdict.call_count == 2


def test_d6_cache_follows_the_key(cfg, monkeypatch):
    _free_on(cfg)
    verdict = _credit(monkeypatch, no_credit=True)
    launch_refusal("interview_prep")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-other-key")
    launch_refusal("interview_prep")
    assert verdict.call_count == 2


def test_d6_without_a_key_is_allowed(cfg, monkeypatch):
    _free_on(cfg)
    monkeypatch.delenv("OPENROUTER_API_KEY")
    verdict = _credit(monkeypatch, no_credit=True)
    assert launch_refusal("interview_prep") is None
    verdict.assert_not_called()


def test_d6_a_failing_lookup_never_blocks(cfg, monkeypatch):
    _free_on(cfg)

    def boom(key):
        raise RuntimeError("network")

    monkeypatch.setattr(openrouter_credits, "check_key", boom)
    assert launch_refusal("interview_prep") is None


def test_the_credit_cache_never_holds_the_key(cfg, monkeypatch):
    _free_on(cfg)
    _credit(monkeypatch, no_credit=True)
    launch_refusal("interview_prep")
    assert "sk-or-test-key" not in repr(free_mode._credit_cache)


def test_d6_free_tier_key_info_reaches_the_real_verdict(cfg, monkeypatch):
    """check_key -> info -> the real has_no_credit: is_free_tier true is no credit."""
    _free_on(cfg)
    info = openrouter_credits.KeyInfo(is_free_tier=True, free_daily_remaining=50, free_daily_limit=50)
    monkeypatch.setattr(openrouter_credits, "check_key", lambda key: openrouter_credits.KeyCheck("ok", info))
    monkeypatch.setattr(openrouter_credits, "fetch_credit_balance", lambda key: None)
    assert launch_refusal("interview_prep") == D6_SENTENCE


def test_d6_paid_key_info_with_no_balance_answer_is_allowed(cfg, monkeypatch):
    _free_on(cfg)
    info = openrouter_credits.KeyInfo(is_free_tier=False, free_daily_remaining=None, free_daily_limit=None)
    monkeypatch.setattr(openrouter_credits, "check_key", lambda key: openrouter_credits.KeyCheck("ok", info))
    monkeypatch.setattr(openrouter_credits, "fetch_credit_balance", lambda key: None)
    assert launch_refusal("interview_prep") is None


def test_d6_no_answer_from_either_check_is_allowed(cfg, monkeypatch):
    _free_on(cfg)
    monkeypatch.setattr(openrouter_credits, "check_key", lambda key: openrouter_credits.KeyCheck("unknown", None))
    monkeypatch.setattr(openrouter_credits, "fetch_credit_balance", lambda key: None)
    assert launch_refusal("interview_prep") is None


# ── the sites: board ──────────────────────────────────────────────────────────


def _build_db(db_path: Path) -> None:
    from findajob.db.migrate import apply_pending

    conn = sqlite3.connect(str(db_path))
    try:
        apply_pending(conn)
    finally:
        conn.close()


def _insert_job(conn, fp: str, stage: str, *, folder: str | None = None) -> None:
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score, "
        "prep_folder_path, raw_jd_text) "
        "VALUES (?, ?, 'https://example.com/j', 'Senior Ops', 'Acme Corp', 'test', ?, 8, ?, ?)",
        (
            fp.replace("fp_", "id_"),
            fp,
            stage,
            folder,
            "Coordinate weekly deliveries across two warehouses and lead the team.",
        ),
    )


class _Popen:
    calls: list = []

    def __init__(self, *a, **kw):
        type(self).calls.append(a)
        self.pid = 4242


@pytest.fixture
def client(tmp_path: Path, monkeypatch) -> TestClient:
    import findajob.web.routes.speculative as spec_mod
    from findajob.web import cron_dispatch
    from findajob.web.routes import board_actions

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")  # the podcast section renders only with a key
    _Popen.calls = []
    for mod in (board_actions.subprocess, spec_mod.subprocess, cron_dispatch.subprocess):
        monkeypatch.setattr(mod, "Popen", _Popen)
    monkeypatch.setattr("findajob.actions.BASE", str(tmp_path))  # the moved prep code reads actions.BASE (#1401)

    db_path = tmp_path / "pipeline.db"
    _build_db(db_path)
    folder = tmp_path / "companies" / "Acme_prep"
    folder.mkdir(parents=True)
    # Interview prep starts only for a job with its research (#1585).
    researched = {}
    for fp in ("fp_applied", "fp_interview"):
        researched[fp] = tmp_path / "companies" / "_applied" / f"Acme_{fp}"
        researched[fp].mkdir(parents=True)
        (researched[fp] / "briefing.md").write_text("Notes.")
    conn = sqlite3.connect(str(db_path))
    _insert_job(conn, "fp_scored", "scored")
    _insert_job(conn, "fp_briefing", "briefing_ready", folder=str(folder))
    _insert_job(conn, "fp_wait", "waitlisted")
    _insert_job(conn, "fp_applied", "applied", folder=str(researched["fp_applied"]))
    _insert_job(conn, "fp_interview", "interview", folder=str(researched["fp_interview"]))
    conn.execute("INSERT INTO speculative_requests (id, company, status) VALUES (1, 'Acme Corp', 'ready_for_review')")
    conn.commit()
    conn.close()
    monkeypatch.setattr(spec_mod, "DB_PATH", db_path)

    mark_complete(tmp_path)
    app = create_app(companies_root=tmp_path / "companies", db_path=db_path, base_root=tmp_path)
    return TestClient(app, headers={"HX-Request": "true"}, follow_redirects=False)


def _stage(tmp_path: Path, fp: str) -> str:
    conn = sqlite3.connect(str(tmp_path / "pipeline.db"))
    try:
        return conn.execute("SELECT stage FROM jobs WHERE fingerprint=?", (fp,)).fetchone()[0]
    finally:
        conn.close()


def _pause_everything(tmp_path: Path, cfg: Path) -> str:
    """Free mode on with every role vetted, plus a pause; return the cap sentence."""
    _free_on(cfg, roles=ALL_ROLES)
    _pause(tmp_path)
    return _cap_sentence()


BOARD_ROUTES = [
    ("/board/jobs/fp_scored/prep", "fp_scored", "scored"),
    ("/board/jobs/fp_scored/regenerate", "fp_scored", "scored"),
    ("/board/jobs/fp_briefing/continue-prep", "fp_briefing", "briefing_ready"),
    ("/board/jobs/fp_wait/reactivate-and-prep", "fp_wait", "waitlisted"),
]


@pytest.mark.parametrize(("path", "fp", "stage"), BOARD_ROUTES)
def test_board_launches_are_refused_during_a_pause_and_claim_nothing(client, tmp_path, cfg, path, fp, stage):
    sentence = _pause_everything(tmp_path, cfg)
    resp = client.post(path)
    assert resp.status_code == 409
    assert resp.json()["detail"] == sentence
    assert _stage(tmp_path, fp) == stage  # nothing was claimed
    assert _Popen.calls == []  # nothing was launched


@pytest.mark.parametrize(("path", "fp", "stage"), BOARD_ROUTES)
def test_board_launches_pass_once_the_pause_is_cleared(client, tmp_path, cfg, path, fp, stage):
    _pause_everything(tmp_path, cfg)
    model_resolver.set_free_mode(False, config_dir=cfg)
    free_mode.clear_pause()
    resp = client.post(path)
    assert resp.status_code != 409
    assert resp.status_code < 400


def test_board_d6_refusal_is_a_409_with_the_sentence(client, tmp_path, cfg, monkeypatch):
    _free_on(cfg, roles=["job_scorer"])  # prep roles stay paid
    _credit(monkeypatch, no_credit=True)
    resp = client.post("/board/jobs/fp_scored/prep")
    assert resp.status_code == 409
    assert resp.json()["detail"] == "This step needs paid models. Add credit on OpenRouter to use it."
    assert _stage(tmp_path, "fp_scored") == "scored"
    assert _Popen.calls == []


def test_interview_click_during_a_pause_records_the_stage_and_says_why(client, tmp_path, cfg):
    sentence = _pause_everything(tmp_path, cfg)
    resp = client.post("/board/jobs/fp_applied/interview")
    assert resp.status_code == 200
    assert _stage(tmp_path, "fp_applied") == "interview"  # the record is kept
    assert _Popen.calls == []  # no interview prep ran
    assert html_escape(f"Stage changed to Interviewing. {sentence}") in resp.text


def test_interview_click_with_d6_records_the_stage_and_says_why(client, tmp_path, cfg, monkeypatch):
    _free_on(cfg)
    _credit(monkeypatch, no_credit=True)
    resp = client.post("/board/jobs/fp_applied/interview")
    assert resp.status_code == 200
    assert _stage(tmp_path, "fp_applied") == "interview"
    assert _Popen.calls == []
    assert html_escape(f"Stage changed to Interviewing. {D6_SENTENCE}") in resp.text


def test_interview_reclick_during_a_pause_shows_the_sentence_alone(client, tmp_path, cfg):
    sentence = _pause_everything(tmp_path, cfg)
    resp = client.post("/board/jobs/fp_interview/interview")
    assert resp.status_code == 200
    assert _stage(tmp_path, "fp_interview") == "interview"
    assert _Popen.calls == []
    assert html_escape(sentence) in resp.text
    assert "Stage changed to Interviewing" not in resp.text


def test_interview_click_still_launches_when_nothing_refuses(client, tmp_path):
    resp = client.post("/board/jobs/fp_applied/interview")
    assert resp.status_code == 200
    assert _stage(tmp_path, "fp_applied") == "interview"
    assert len(_Popen.calls) == 1  # interview prep launched


def test_free_mode_409_carries_the_toast_header(client, tmp_path, cfg):
    _pause_everything(tmp_path, cfg)
    for path in ("/board/jobs/fp_scored/prep", "/speculative/regenerate/1"):
        resp = client.post(path)
        assert resp.status_code == 409
        assert resp.headers["X-Findajob-Toast-Detail"] == "1"


def test_cron_free_mode_409_carries_the_toast_header(tmp_path, cfg, monkeypatch):
    from findajob.web import cron_dispatch
    from tests.conftest import init_test_db

    (tmp_path / "logs").mkdir()
    init_test_db(tmp_path / "pipeline.db")
    db = sqlite3.connect(tmp_path / "pipeline.db")
    monkeypatch.setattr(cron_dispatch, "is_currently_running", lambda slug, root: False)
    _pause_everything(tmp_path, cfg)
    with pytest.raises(HTTPException) as exc:
        cron_dispatch.dispatch_cron("triage", db, tmp_path)
    assert exc.value.headers == {"X-Findajob-Toast-Detail": "1"}


def test_an_unrelated_409_carries_no_toast_header(client):
    resp = client.post("/board/jobs/fp_scored/continue-prep")  # not at briefing_ready
    assert resp.status_code == 409
    assert "stage='briefing_ready'" in resp.json()["detail"]
    assert "X-Findajob-Toast-Detail" not in resp.headers


def test_the_toast_script_reads_the_same_header():
    from findajob.web.launch_refusal import TOAST_DETAIL_HEADER

    script = (Path(__file__).parent.parent / "src/findajob/web/static/htmx_errors.js").read_text()
    assert TOAST_DETAIL_HEADER in script


def test_board_d6_with_credit_passes(client, cfg, monkeypatch):
    _free_on(cfg)
    _credit(monkeypatch, no_credit=False)
    resp = client.post("/board/jobs/fp_applied/interview")
    assert resp.status_code < 400


# ── the sites: speculative ────────────────────────────────────────────────────


def test_speculative_launches_are_refused_during_a_pause(client, tmp_path, cfg):
    sentence = _pause_everything(tmp_path, cfg)
    resp = client.post("/ingest/speculative", data={"company": "Acme Corp"})
    assert resp.status_code == 409
    assert resp.json()["detail"] == sentence
    resp = client.post("/speculative/regenerate/1")
    assert resp.status_code == 409
    assert resp.json()["detail"] == sentence
    conn = sqlite3.connect(str(tmp_path / "pipeline.db"))
    try:
        assert conn.execute("SELECT count(*) FROM speculative_requests").fetchone()[0] == 1  # no row written
        assert conn.execute("SELECT status FROM speculative_requests WHERE id=1").fetchone()[0] == "ready_for_review"
    finally:
        conn.close()
    assert _Popen.calls == []


def test_speculative_pass_after_the_pause_is_cleared(client, tmp_path, cfg):
    _pause_everything(tmp_path, cfg)
    free_mode.clear_pause()
    model_resolver.set_free_mode(False, config_dir=cfg)
    assert client.post("/speculative/regenerate/1").status_code < 400


# ── the sites: cron ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("slug", ["triage", "discover"])
def test_cron_launches_are_refused_during_a_pause(tmp_path, cfg, monkeypatch, slug):
    from findajob.web import cron_dispatch
    from tests.conftest import init_test_db

    (tmp_path / "logs").mkdir()
    init_test_db(tmp_path / "pipeline.db")
    db = sqlite3.connect(tmp_path / "pipeline.db")
    monkeypatch.setattr(cron_dispatch, "is_currently_running", lambda slug, root: False)
    popen = MagicMock()
    monkeypatch.setattr(cron_dispatch.subprocess, "Popen", popen)
    sentence = _pause_everything(tmp_path, cfg)
    with pytest.raises(HTTPException) as exc:
        cron_dispatch.dispatch_cron(slug, db, tmp_path)
    assert exc.value.status_code == 409
    assert exc.value.detail == sentence
    popen.assert_not_called()


def test_cron_that_is_not_gated_ignores_a_pause(tmp_path, cfg, monkeypatch):
    from findajob.web import cron_dispatch
    from tests.conftest import init_test_db

    (tmp_path / "logs").mkdir()
    init_test_db(tmp_path / "pipeline.db")
    db = sqlite3.connect(tmp_path / "pipeline.db")
    monkeypatch.setattr(cron_dispatch, "is_currently_running", lambda slug, root: False)
    monkeypatch.setattr(cron_dispatch.subprocess, "Popen", MagicMock())
    _pause_everything(tmp_path, cfg)
    resp = cron_dispatch.dispatch_cron("watchdog", db, tmp_path)
    assert resp.status_code == 303


# ── the sites: materials ──────────────────────────────────────────────────────

MATERIALS_ROUTES = [
    # path, query parameter the folder page reads, stage that must stay unchanged
    ("/materials/fp_interview/podcast/deep_dive", "podcast_error", "interview"),
    ("/materials/fp_interview/study-guide", "study_materials_error", "interview"),
    ("/materials/fp_interview/flashcards", "study_materials_error", "interview"),
    ("/materials/fp_interview/rerun-interview-prep", "interview_rerun_error", "interview"),
    ("/materials/fp_briefing/continue-prep", "continue_prep_error", "briefing_ready"),
]


def _first_podcast_format() -> str:
    from findajob.llm.tts import PODCAST_FORMATS

    return next(iter(PODCAST_FORMATS))


@pytest.mark.classic_pages
@pytest.mark.parametrize(("path", "param", "stage"), MATERIALS_ROUTES)
def test_materials_launches_redirect_with_the_sentence_and_claim_nothing(client, tmp_path, cfg, path, param, stage):
    path = path.replace("deep_dive", _first_podcast_format())
    sentence = _pause_everything(tmp_path, cfg)
    resp = client.post(path)
    assert resp.status_code == 303
    location = resp.headers["location"]
    assert f"{param}=free_mode_refused" in location
    assert _Popen.calls == []
    fp = "fp_briefing" if "continue-prep" in path else "fp_interview"
    assert _stage(tmp_path, fp) == stage
    # The page the redirect lands on shows the sentence.
    page = client.get(location)
    assert page.status_code == 200
    assert html_escape(sentence) in page.text


@pytest.mark.classic_pages
def test_materials_d6_refusal_shows_the_sentence(client, tmp_path, cfg, monkeypatch):
    _free_on(cfg)
    _credit(monkeypatch, no_credit=True)
    resp = client.post("/materials/fp_interview/rerun-interview-prep")
    assert resp.status_code == 303
    page = client.get(resp.headers["location"])
    assert html_escape(D6_SENTENCE) in page.text


@pytest.mark.classic_pages
def test_materials_regenerate_is_refused_during_a_pause(client, tmp_path, cfg):
    sentence = _pause_everything(tmp_path, cfg)
    resp = client.post("/materials/fp_scored/regenerate")
    assert resp.status_code == 303
    assert "regen_error=free_mode_refused" in resp.headers["location"]
    assert _stage(tmp_path, "fp_scored") == "scored"
    assert _Popen.calls == []
    page = client.get(resp.headers["location"])
    assert html_escape(sentence) in page.text


def test_materials_launch_passes_once_the_pause_is_cleared(client, tmp_path, cfg):
    _pause_everything(tmp_path, cfg)
    free_mode.clear_pause()
    model_resolver.set_free_mode(False, config_dir=cfg)
    resp = client.post("/materials/fp_interview/rerun-interview-prep")
    assert resp.status_code == 303
    assert "free_mode_refused" not in resp.headers["location"]


def test_materials_continue_prep_refusal_runs_before_the_resurface(client, tmp_path, cfg):
    """A scored row whose folder holds a briefing would be moved to briefing_ready by the
    resurface step; a refused click must leave it scored."""
    folder = tmp_path / "companies" / "Acme_prep"
    (folder / "Acme - Briefing - 20260101.md").write_text("# briefing")
    conn = sqlite3.connect(str(tmp_path / "pipeline.db"))
    _insert_job(conn, "fp_scored_brief", "scored", folder=str(folder))
    conn.commit()
    conn.close()
    _pause_everything(tmp_path, cfg)
    resp = client.post("/materials/fp_scored_brief/continue-prep")
    assert resp.status_code == 303
    assert "continue_prep_error=free_mode_refused" in resp.headers["location"]
    assert _stage(tmp_path, "fp_scored_brief") == "scored"
    # Control: once the gate is open the same click does resurface the row (the test can fail).
    free_mode.clear_pause()
    model_resolver.set_free_mode(False, config_dir=cfg)
    client.post("/materials/fp_scored_brief/continue-prep")
    assert _stage(tmp_path, "fp_scored_brief") != "scored"


@pytest.mark.classic_pages
@pytest.mark.parametrize(
    "query",
    [
        "interview_rerun_error",
        "podcast_error",
        "study_materials_error",
        "continue_prep_error",
    ],
)
def test_a_lifted_refusal_shows_no_banner(client, query):
    """The gate lifted between the redirect and the render: the page is as if no error was sent."""
    plain = client.get("/materials/fp_interview")
    lifted = client.get(f"/materials/fp_interview?{query}=free_mode_refused")
    assert plain.status_code == lifted.status_code == 200
    assert plain.text == lifted.text
    index_plain = client.get("/materials/")
    index_lifted = client.get("/materials/?regen_error=free_mode_refused")
    assert index_plain.text == index_lifted.text
