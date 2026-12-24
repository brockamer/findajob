"""The job page's action routes (#1401, Task 6).

One plain form post per action, each answering 303 to the job page with an optional
``?done=`` or ``?action_error=`` and an ``#actions`` anchor. The routes add no gate of
their own: every refusal below comes out of a ``findajob.actions.request_*`` function.
``undo-applied`` is the one HTMX route. ``subprocess.Popen`` is faked everywhere.
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import re
import sqlite3
import typing
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from findajob import actions, config_loader, prep_queue_worker
from findajob.config_loader import title_pattern_matches
from findajob.llm import free_mode
from findajob.spend_ceiling import LaunchGateRefusal
from findajob.web import job_actions
from findajob.web.routes import jobs as jobs_routes
from tests.job_page_seed import add_stage, make_base, make_folder, seed_job
from tests.plain_copy import assert_plain, visible_text


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    return make_base(tmp_path, monkeypatch)


@pytest.fixture(autouse=True)
def _default_reasons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No reject_reasons.yaml: the page reads the built-in reasons, never a file on this machine."""
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", tmp_path / "config" / "reject_reasons.yaml")


@pytest.fixture(autouse=True)
def _config_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The rules file and the profile are tmp paths, so no test reads or writes the checkout's own."""
    monkeypatch.setattr(config_loader, "_RULES_PATH", tmp_path / "config" / "prefilter_rules.yaml")
    monkeypatch.setattr(config_loader, "_PROFILE_PATH", tmp_path / "candidate_context" / "profile.md")
    config_loader._reset_cache()


@pytest.fixture()
def popen_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    class _FakePopen:
        pid = 99999

        def __init__(self, args, **_kw):
            calls.append(args)

    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
    return calls


@pytest.fixture()
def client(base: Path, popen_calls: list[list[str]]) -> TestClient:
    from findajob.web.app import create_app

    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, follow_redirects=False)


def _q(base: Path, sql: str, *args: object) -> list[sqlite3.Row]:
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def _stage(base: Path, fp: str = "fp") -> str:
    return str(_q(base, "SELECT stage FROM jobs WHERE fingerprint=?", fp)[0]["stage"])


def _feedback_rows(base: Path) -> int:
    return len(_q(base, "SELECT 1 FROM feedback_log"))


def _events(base: Path) -> list[str]:
    path = base / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line).get("event", "") for line in path.read_text().splitlines() if line.strip()]


def _post(client: TestClient, route: str, fp: str = "fp", **data: str):
    return client.post(f"/jobs/{fp}/{route}", data=data)


BACK = "/jobs/fp/#actions"


def _seed_task(base: Path, job_id: str, kind: str = "prep", status: str = "running") -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES (?, ?, ?)", (job_id, kind, status))
        conn.commit()
    finally:
        conn.close()


def _research(base: Path) -> str:
    """A folder with the company research, which interview prep needs to start (#1585)."""
    return str(make_folder(base, "Lakeside_Ops", {"briefing.md": "Notes."}))


# ── the prep-launching routes ──────────────────────────────────────────────────


def test_research_starts_phase_a(client: TestClient, base: Path, popen_calls: list[list[str]]) -> None:
    seed_job(base, stage="scored")
    r = _post(client, "research")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "prep_in_progress"
    assert len(popen_calls) == 1 and "--phase=a" in popen_calls[0]
    assert "job_page_prep_dispatched" in _events(base)


def test_research_still_starts_while_the_search_is_paused(
    client: TestClient, base: Path, popen_calls: list[list[str]]
) -> None:
    """#1467: the pause stops scheduled work only. On-demand research is untouched."""
    (base / "config").mkdir(exist_ok=True)
    (base / "config" / "search_pause.json").write_text('{"paused_since": "2026-12-01T00:00:00+00:00"}\n')
    seed_job(base, stage="scored")
    r = _post(client, "research")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "prep_in_progress"
    assert len(popen_calls) == 1 and "--phase=a" in popen_calls[0]


def test_research_on_a_job_already_researching_changes_nothing(
    client: TestClient, base: Path, popen_calls: list[list[str]]
) -> None:
    seed_job(base, stage="prep_in_progress")
    r = _post(client, "research")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert popen_calls == []


def test_research_resurfaces_a_kept_briefing_without_a_launch(
    client: TestClient, base: Path, popen_calls: list[list[str]]
) -> None:
    folder = make_folder(base, "Lakeside_Supply_Operations_Coordinator", {"briefing.md": "# Briefing\nx\n" * 20})
    seed_job(base, stage="scored", prep_folder_path=str(folder))
    r = _post(client, "research")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "briefing_ready"
    assert popen_calls == []


def test_write_starts_phase_b(client: TestClient, base: Path, popen_calls: list[list[str]]) -> None:
    seed_job(base, stage="briefing_ready")
    r = _post(client, "write")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "prep_in_progress"
    assert len(popen_calls) == 1 and "--phase=b" in popen_calls[0]
    assert "job_page_continue_prep_dispatched" in _events(base)


def test_write_resurfaces_a_kept_briefing_and_goes_on(
    client: TestClient, base: Path, popen_calls: list[list[str]]
) -> None:
    folder = make_folder(base, "Lakeside_Supply_Operations_Coordinator", {"briefing.md": "# Briefing\nx\n" * 20})
    seed_job(base, stage="scored", prep_folder_path=str(folder))
    r = _post(client, "write")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "prep_in_progress"
    assert len(popen_calls) == 1 and "--phase=b" in popen_calls[0]


def test_write_on_a_new_job_is_stale(client: TestClient, base: Path, popen_calls: list[list[str]]) -> None:
    seed_job(base, stage="scored")
    r = _post(client, "write")
    assert r.headers["location"] == "/jobs/fp/?action_error=stale#actions"
    assert _stage(base) == "scored" and popen_calls == []


def test_applied_on_a_waitlisted_job_is_stale(client: TestClient, base: Path) -> None:
    seed_job(base, stage="waitlisted")
    r = _post(client, "applied")
    assert (r.status_code, r.headers["location"]) == (303, "/jobs/fp/?action_error=stale#actions")
    assert _stage(base) == "waitlisted"


def test_redo_drafts_runs_prep_again(client: TestClient, base: Path, popen_calls: list[list[str]]) -> None:
    seed_job(base, stage="materials_drafted")
    r = _post(client, "redo-drafts")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "prep_in_progress"
    assert len(popen_calls) == 1
    assert "job_page_regen_dispatched" in _events(base)


def test_bring_back_and_research(client: TestClient, base: Path, popen_calls: list[list[str]]) -> None:
    seed_job(base, stage="waitlisted")
    r = _post(client, "bring-back-research")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "prep_in_progress"
    assert len(popen_calls) == 1
    assert "job_page_reactivate_and_prep_dispatched" in _events(base)


def test_interview_moves_the_job_and_starts_the_notes(
    client: TestClient, base: Path, popen_calls: list[list[str]]
) -> None:
    seed_job(base, stage="applied", prep_folder_path=_research(base))
    r = _post(client, "interview")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "interview"
    assert len(popen_calls) == 1 and popen_calls[0][1].endswith("interview_prep.py")


def test_interview_while_notes_are_being_written_has_no_notice(
    client: TestClient, base: Path, popen_calls: list[list[str]]
) -> None:
    job_id = seed_job(base, stage="interview")
    _seed_task(base, job_id, kind="interview_prep")
    r = _post(client, "interview")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert popen_calls == []


def test_redo_at_interview_launches_the_notes_again_and_comes_back_to_the_page(
    client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_job(base, stage="interview", prep_folder_path=_research(base))
    launched: list[str] = []

    def fake_launch(_db: sqlite3.Connection, job: sqlite3.Row) -> int:
        launched.append(job["fingerprint"])
        return 7

    monkeypatch.setattr(actions, "_launch_interview_prep_subprocess", fake_launch)
    r = _post(client, "interview")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert launched == ["fp"]
    assert _stage(base) == "interview"


def test_redo_at_interview_stops_at_the_spend_ceiling(
    client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_job(base, stage="interview", prep_folder_path=_research(base))
    launched: list[str] = []
    monkeypatch.setattr(actions, "_launch_interview_prep_subprocess", lambda _db, job: launched.append("x"))
    _spend_refuses(monkeypatch)
    r = _post(client, "interview")
    assert r.headers["location"] == "/jobs/fp/?action_error=spend_ceiling#actions"
    assert launched == [] and _stage(base) == "interview"


# ── the plain transitions ──────────────────────────────────────────────────────


def test_later_waitlists(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored")
    r = _post(client, "later")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "waitlisted"


def test_pass_rejects_and_writes_feedback(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored")
    r = _post(client, "pass", reason="Not a good fit")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "rejected"
    assert _q(base, "SELECT reject_reason FROM jobs WHERE fingerprint='fp'")[0][0] == "Not a good fit"
    assert _feedback_rows(base) == 1


def test_pass_with_no_reason_is_other(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored")
    _post(client, "pass")
    assert _q(base, "SELECT reject_reason FROM jobs WHERE fingerprint='fp'")[0][0] == "Other"


def test_applied_shows_the_toast(client: TestClient, base: Path) -> None:
    seed_job(base, stage="materials_drafted")
    r = _post(client, "applied")
    assert (r.status_code, r.headers["location"]) == (303, "/jobs/fp/?done=applied#actions")
    assert _stage(base) == "applied"


def test_applied_twice_is_a_quiet_no_op(client: TestClient, base: Path) -> None:
    seed_job(base, stage="applied")
    r = _post(client, "applied")
    assert (r.status_code, r.headers["location"]) == (303, BACK)


def test_offer(client: TestClient, base: Path) -> None:
    seed_job(base, stage="interview")
    r = _post(client, "offer")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "offer"


def test_they_passed_never_writes_feedback(client: TestClient, base: Path) -> None:
    seed_job(base, stage="applied")
    r = _post(client, "they-passed", reason="Position filled")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "not_selected"
    assert _q(base, "SELECT reject_reason FROM jobs WHERE fingerprint='fp'")[0][0] == "Position filled"
    assert _feedback_rows(base) == 0


def test_they_passed_from_a_new_job_is_stale(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored")
    r = _post(client, "they-passed")
    assert r.headers["location"] == "/jobs/fp/?action_error=stale#actions"
    assert _stage(base) == "scored"


def test_withdrew(client: TestClient, base: Path) -> None:
    seed_job(base, stage="applied")
    r = _post(client, "withdrew")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "withdrawn"


def test_withdrew_and_keep_as_backup(client: TestClient, base: Path) -> None:
    seed_job(base, stage="offer")
    r = _post(client, "withdrew-backup")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "withdrawn_fallback"


def test_undo_interview(client: TestClient, base: Path) -> None:
    job_id = seed_job(base, stage="interview")
    add_stage(base, job_id, "applied", old="materials_drafted")
    add_stage(base, job_id, "interview", old="applied", at="2026-03-13 15:00:00")
    r = _post(client, "undo-interview")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "applied"


def test_bring_back(client: TestClient, base: Path) -> None:
    seed_job(base, stage="waitlisted")
    r = _post(client, "bring-back")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "scored"


def test_back_in_play(client: TestClient, base: Path) -> None:
    job_id = seed_job(base, stage="withdrawn_fallback")
    add_stage(base, job_id, "applied", old="materials_drafted")
    add_stage(base, job_id, "withdrawn_fallback", old="applied", at="2026-03-13 15:00:00")
    r = _post(client, "back-in-play")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) != "withdrawn_fallback"


def test_undo_pass_forgets_the_reason(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored")
    _post(client, "pass", reason="Other")
    assert _feedback_rows(base) == 1
    r = _post(client, "undo-pass")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "scored"
    assert _feedback_rows(base) == 0


def test_pass_reason_changes_the_reason_and_feedback(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored")
    _post(client, "pass", reason="Other")
    r = _post(client, "pass-reason", reason="Not a good fit")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _q(base, "SELECT reject_reason FROM jobs WHERE fingerprint='fp'")[0][0] == "Not a good fit"
    assert _feedback_rows(base) == 1


def test_undo_they_passed(client: TestClient, base: Path) -> None:
    job_id = seed_job(base, stage="applied")
    add_stage(base, job_id, "applied", old="materials_drafted")
    _post(client, "they-passed")
    assert _stage(base) == "not_selected"
    r = _post(client, "undo-they-passed")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "applied"


def test_they_passed_reason(client: TestClient, base: Path) -> None:
    seed_job(base, stage="applied")
    _post(client, "they-passed", reason="Position filled")
    r = _post(client, "they-passed-reason", reason="Went with someone else")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _q(base, "SELECT reject_reason FROM jobs WHERE fingerprint='fp'")[0][0] == "Went with someone else"
    assert _feedback_rows(base) == 0


def test_different_job_moves_the_rejection(client: TestClient, base: Path) -> None:
    seed_job(base, stage="applied")
    seed_job(base, fingerprint="other", stage="applied", title="Dock Supervisor")
    _post(client, "they-passed")
    r = _post(client, "different-job", target_fingerprint="other", reason="Position filled")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base, "fp") == "applied"
    assert _stage(base, "other") == "not_selected"
    assert _feedback_rows(base) == 0


def _reason(base: Path, fp: str) -> str | None:
    return _q(base, "SELECT reject_reason FROM jobs WHERE fingerprint = ?", fp)[0][0]


def test_different_job_carries_the_source_reason_to_the_target(client: TestClient, base: Path) -> None:
    seed_job(base, stage="applied")
    seed_job(base, fingerprint="other", stage="applied", title="Dock Supervisor")
    _post(client, "they-passed", reason="Went with someone else")
    # A reason in the form is not trusted: the stored one is carried.
    r = _post(client, "different-job", target_fingerprint="other", reason="Forged by the client")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base, "other") == "not_selected"
    assert _reason(base, "other") == "Went with someone else"


def test_different_job_falls_back_to_company_passed_when_the_source_has_no_reason(
    client: TestClient, base: Path
) -> None:
    seed_job(base, stage="not_selected", reject_reason=None)
    seed_job(base, fingerprint="other", stage="applied", title="Dock Supervisor")
    _post(client, "different-job", target_fingerprint="other")
    assert _stage(base, "other") == "not_selected"
    assert _reason(base, "other") == "Company passed"


def test_different_job_never_carries_reattributed_forward(client: TestClient, base: Path) -> None:
    seed_job(base, stage="not_selected", reject_reason="Reattributed")
    seed_job(base, fingerprint="other", stage="applied", title="Dock Supervisor")
    _post(client, "different-job", target_fingerprint="other")
    assert _reason(base, "other") == "Company passed"


def test_a_target_the_board_reattributed_reads_company_passed_on_the_job_page(client: TestClient, base: Path) -> None:
    seed_job(base, stage="not_selected", reject_reason="Reattributed")
    html = _page(client)
    block = _actions_block(html)
    assert "Reattributed" not in html
    on = re.findall(r'<button class="chip on"[^>]*>([^<]*)</button>', block)
    assert [t.strip() for t in on] == ["Company passed"]
    assert re.search(r"Company passed", visible_text(html))
    assert _reason(base, "fp") == "Reattributed"  # the stored row is not rewritten


def test_undo_withdrew(client: TestClient, base: Path) -> None:
    job_id = seed_job(base, stage="applied")
    add_stage(base, job_id, "applied", old="materials_drafted")
    _post(client, "withdrew")
    r = _post(client, "undo-withdrew")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "applied"


def test_keep_as_backup(client: TestClient, base: Path) -> None:
    seed_job(base, stage="applied")
    _post(client, "withdrew")
    r = _post(client, "keep-as-backup")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "withdrawn_fallback"


def test_keep_promotes_a_check_this_one_job(client: TestClient, base: Path) -> None:
    seed_job(base, stage="manual_review", relevance_score=None)
    r = _post(client, "keep")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "scored"


@pytest.mark.parametrize(("route", "stage"), [("undo-pass", "rejected"), ("keep", "manual_review")])
def test_a_prep_claim_after_the_read_is_refused_as_prep_running(
    client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch, route: str, stage: str
) -> None:
    """#1424: Undo pass and Keep refuse a job a prep claim took after their read, with the existing notice."""
    from findajob import actions

    job_id = seed_job(base, stage=stage)
    real = actions._transition_job

    def _read_then_claim(db, fp):
        row = real(db, fp)
        db.execute("UPDATE jobs SET stage='prep_in_progress' WHERE fingerprint=?", (fp,))
        db.commit()
        _seed_task(base, job_id)
        return row

    monkeypatch.setattr(actions, "_transition_job", _read_then_claim)

    r = _post(client, route)

    assert (r.status_code, r.headers["location"]) == (303, "/jobs/fp/?action_error=prep_running#actions")
    assert _stage(base) == "prep_in_progress"


# ── undo-applied: the one HTMX route ───────────────────────────────────────────


def _applied_just_now(base: Path) -> str:
    job_id = seed_job(base, stage="applied")
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(
            "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at, changed_by) "
            "VALUES (?, 'stage', 'materials_drafted', 'applied', datetime('now'), 'user')",
            (job_id,),
        )
        conn.commit()
    finally:
        conn.close()
    return job_id


def test_undo_applied_without_the_htmx_header_is_refused(client: TestClient, base: Path) -> None:
    _applied_just_now(base)
    r = _post(client, "undo-applied")
    assert r.status_code == 403
    assert _stage(base) == "applied"


def test_undo_applied_inside_the_window(client: TestClient, base: Path) -> None:
    _applied_just_now(base)
    r = client.post("/jobs/fp/undo-applied", headers={"HX-Request": "true"})
    assert r.status_code == 200
    assert r.text == ""
    assert r.headers["hx-redirect"] == BACK
    assert _stage(base) == "materials_drafted"


def test_undo_applied_after_the_window(client: TestClient, base: Path) -> None:
    job_id = seed_job(base, stage="applied")
    add_stage(base, job_id, "applied", old="materials_drafted", at="2026-03-12 15:00:00")
    r = client.post("/jobs/fp/undo-applied", headers={"HX-Request": "true"})
    assert r.status_code == 200
    assert r.text == ""
    assert r.headers["hx-redirect"] == "/jobs/fp/?action_error=undo_expired#actions"
    assert _stage(base) == "applied"


def test_undo_applied_on_a_job_that_is_not_applied_is_stale(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored")
    r = client.post("/jobs/fp/undo-applied", headers={"HX-Request": "true"})
    assert r.status_code == 200
    assert r.headers["hx-redirect"] == "/jobs/fp/?action_error=stale#actions"


def test_undo_applied_unknown_job_is_404(client: TestClient) -> None:
    r = client.post("/jobs/nope/undo-applied", headers={"HX-Request": "true"})
    assert r.status_code == 404


# ── refusals land in the Location ──────────────────────────────────────────────

PLAIN_ROUTES = [
    "research",
    "later",
    "pass",
    "write",
    "applied",
    "redo-drafts",
    "redo-research",
    "interview",
    "interview-research",
    "offer",
    "they-passed",
    "withdrew",
    "withdrew-backup",
    "undo-interview",
    "bring-back",
    "bring-back-research",
    "back-in-play",
    "undo-pass",
    "pass-reason",
    "undo-they-passed",
    "they-passed-reason",
    "different-job",
    "undo-withdrew",
    "keep-as-backup",
    "keep",
    "hide-like-this",
]


@pytest.mark.parametrize("route", PLAIN_ROUTES)
def test_unknown_fingerprint_is_404(client: TestClient, route: str) -> None:
    r = _post(client, route, fp="nope", target_fingerprint="x")
    assert r.status_code == 404


def _spend_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "findajob.spend_ceiling.check_launch_gate",
        lambda _db: LaunchGateRefusal(ceiling_usd=50.0, current_sum_usd=51.0),
    )


def _free_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "findajob.llm.free_mode.launch_refusal",
        lambda _kind, **_kw: "The free limit is used up.",
    )


@pytest.mark.parametrize(
    ("route", "stage"),
    [
        ("research", "scored"),
        ("write", "briefing_ready"),
        ("redo-drafts", "materials_drafted"),
        ("bring-back-research", "waitlisted"),
        ("interview-research", "interview"),
    ],
)
def test_spend_ceiling_refusal(
    client: TestClient,
    base: Path,
    popen_calls: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    stage: str,
) -> None:
    seed_job(base, stage=stage)
    _spend_refuses(monkeypatch)
    r = _post(client, route)
    assert r.headers["location"] == "/jobs/fp/?action_error=spend_ceiling#actions"
    assert _stage(base) == stage and popen_calls == []


@pytest.mark.parametrize(
    ("route", "stage", "code"),
    [
        ("research", "scored", "free_prep"),
        ("write", "briefing_ready", "free_drafts"),
        ("redo-drafts", "materials_drafted", "free_prep"),
        ("bring-back-research", "waitlisted", "free_prep"),
        ("interview-research", "interview", "free_interview_research"),
    ],
)
def test_free_mode_refusal(
    client: TestClient,
    base: Path,
    popen_calls: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    stage: str,
    code: str,
) -> None:
    seed_job(base, stage=stage)
    _free_refuses(monkeypatch)
    r = _post(client, route)
    assert r.headers["location"] == f"/jobs/fp/?action_error={code}#actions"
    assert _stage(base) == stage and popen_calls == []


def test_free_mode_refusal_on_interview_moves_the_job_but_not_the_notes(
    client: TestClient, base: Path, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_job(base, stage="applied", prep_folder_path=_research(base))
    _free_refuses(monkeypatch)
    r = _post(client, "interview")
    assert r.headers["location"] == "/jobs/fp/?action_error=free_interview#actions"
    assert _stage(base) == "interview" and popen_calls == []


_NO_NOTES = "We couldn't make your interview notes because the saved job description is missing or too short."


@pytest.mark.parametrize(("stage", "moved"), [("applied", True), ("interview", False)])
def test_interview_with_a_stand_in_posting_says_so_and_launches_nothing(
    client: TestClient, base: Path, popen_calls: list[list[str]], stage: str, moved: bool
) -> None:
    seed_job(base, stage=stage, raw_jd_text="[ERROR fetching JD: URL not allowed]", prep_folder_path=_research(base))
    r = _post(client, "interview")
    code = "interview_paste_posting_moved" if moved else "interview_paste_posting"
    assert r.headers["location"] == f"/jobs/fp/?action_error={code}#actions"
    assert _stage(base) == "interview" and popen_calls == []
    page = client.get(r.headers["location"]).text
    text = visible_text(page)
    assert _NO_NOTES in text
    assert "Paste the job description on the job's page, then try again." in text
    assert ("Marked as interviewing. " + _NO_NOTES in text) is moved
    assert "free limit" not in text


def test_interview_with_a_real_posting_has_no_missing_posting_notice(
    client: TestClient, base: Path, popen_calls: list[list[str]]
) -> None:
    seed_job(base, stage="applied", prep_folder_path=_research(base))
    r = _post(client, "interview")
    assert "action_error" not in r.headers["location"]
    assert len(popen_calls) == 1
    assert _NO_NOTES not in visible_text(client.get(r.headers["location"]).text)


@pytest.fixture()
def wakes(monkeypatch: pytest.MonkeyPatch) -> list[None]:
    """One entry per call of the queue worker's ``wake``."""
    calls: list[None] = []
    monkeypatch.setattr(prep_queue_worker, "wake", lambda: calls.append(None))
    return calls


def _queue(base: Path) -> list[tuple[str, str, str | None]]:
    return [tuple(r) for r in _q(base, "SELECT job_id, action, hold_reason FROM prep_queue ORDER BY id")]


def _enqueue(base: Path, job_id: str, action: str, *, hold: str | None = None, agreed: str | None = None) -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(
            "INSERT INTO prep_queue (job_id, action, hold_reason, agreed) VALUES (?, ?, ?, ?)",
            (job_id, action, hold, agreed),
        )
        conn.commit()
    finally:
        conn.close()


_QUEUE_ACTION = {"research": "research", "write": "write", "redo-drafts": "redo", "bring-back-research": "bring_back"}


@pytest.mark.parametrize("route", ["research", "write", "redo-drafts", "bring-back-research"])
def test_a_full_cap_queues_with_no_error(
    client: TestClient, base: Path, popen_calls: list[list[str]], wakes: list[None], route: str
) -> None:
    stage = {"research": "scored", "write": "briefing_ready", "redo-drafts": "materials_drafted"}.get(
        route, "waitlisted"
    )
    seed_job(base, stage=stage)
    for i in range(actions.MAX_CONCURRENT_PREPS):
        seed_job(base, fingerprint=f"busy{i}", stage="prep_in_progress")
    r = _post(client, route)
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == stage and popen_calls == []
    assert _queue(base) == [("id-fp", _QUEUE_ACTION[route], None)]
    assert len(wakes) == 1


def test_a_start_wakes_nothing(client: TestClient, base: Path, wakes: list[None]) -> None:
    seed_job(base, stage="scored")
    _post(client, "research")
    assert _stage(base) == "prep_in_progress" and wakes == []


def test_redo_without_a_posting_says_so_and_keeps_the_drafts(
    client: TestClient, base: Path, popen_calls: list[list[str]], wakes: list[None]
) -> None:
    folder = make_folder(base, "Lakeside_Supply_Operations_Coordinator", {"Pat Doe Resume - Lakeside.md": "Kept."})
    seed_job(base, stage="materials_drafted", prep_folder_path=str(folder), raw_jd_text=None)
    r = _post(client, "redo-drafts")
    assert r.headers["location"] == "/jobs/fp/?action_error=redo_no_posting#actions"
    assert (folder / "Pat Doe Resume - Lakeside.md").read_text() == "Kept."
    assert _stage(base) == "materials_drafted" and popen_calls == [] and _queue(base) == [] and wakes == []
    assert (
        "findajob can't redo these drafts because the saved job description is missing or too short. "
        "Your drafts are unchanged."
    ) in visible_text(client.get(r.headers["location"]).text)


@pytest.mark.parametrize(
    ("route", "stage"), [("applied", "briefing_ready"), ("later", "briefing_ready"), ("pass", "briefing_ready")]
)
def test_prep_running_refusal(client: TestClient, base: Path, route: str, stage: str) -> None:
    job_id = seed_job(base, stage=stage)
    _seed_task(base, job_id, kind="prep_phase_b")
    r = _post(client, route)
    assert r.headers["location"] == "/jobs/fp/?action_error=prep_running#actions"
    assert _stage(base) == stage and _feedback_rows(base) == 0


def test_a_lost_claim_race_has_no_notice(
    client: TestClient, base: Path, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_job(base, stage="scored")
    monkeypatch.setattr(actions, "claim_prep_slot", lambda *_a, **_k: "invalid_stage")
    r = _post(client, "research")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert popen_calls == []


def test_different_job_with_no_choice(client: TestClient, base: Path) -> None:
    seed_job(base, stage="applied")
    _post(client, "they-passed")
    r = _post(client, "different-job", target_fingerprint="")
    assert r.headers["location"] == "/jobs/fp/?action_error=pick_job#actions"
    assert _stage(base) == "not_selected"


def test_different_job_with_a_target_that_is_gone(client: TestClient, base: Path) -> None:
    seed_job(base, stage="applied")
    _post(client, "they-passed")
    r = _post(client, "different-job", target_fingerprint="vanished")
    assert r.headers["location"] == "/jobs/fp/?action_error=missing_target#actions"
    assert _stage(base) == "not_selected"


# ── the other-jobs search ──────────────────────────────────────────────────────


def test_other_jobs_lists_radio_inputs_with_plain_status(client: TestClient, base: Path) -> None:
    seed_job(base, fingerprint="a", stage="not_selected", title="Dock Supervisor")
    seed_job(base, fingerprint="b", stage="applied", title="Dock Lead <b>x</b>")
    seed_job(base, fingerprint="fp", stage="not_selected", title="Dock Source")
    r = client.get("/jobs/fp/other-jobs", params={"q": "Dock"})
    assert r.status_code == 200
    html = r.text
    assert html.count('type="radio"') == 2
    assert 'name="target_fingerprint"' in html
    assert 'value="a"' in html and 'value="b"' in html and 'value="fp"' not in html
    assert "They passed" in html and "Applied" in html
    assert "not_selected" not in html
    assert "<b>x</b>" not in html
    assert "class=" not in html
    assert_plain(html)


def test_other_jobs_with_nothing_typed_or_found(client: TestClient, base: Path) -> None:
    seed_job(base, fingerprint="a", stage="applied")
    assert 'type="radio"' not in client.get("/jobs/fp/other-jobs").text
    r = client.get("/jobs/fp/other-jobs", params={"q": "zzzz"})
    assert "No jobs match." in r.text and 'type="radio"' not in r.text


# ── the action panel on the page (#1401, Task 7) ───────────────────────────────


def _page(client: TestClient, query: str = "", fp: str = "fp") -> str:
    r = client.get(f"/jobs/{fp}/{query}")
    assert r.status_code == 200, r.text[:300]
    return html_lib.unescape(r.text)


def _actions_block(html: str) -> str:
    start = html.index('id="actions"')
    return html[start : html.index("</section>", start)]


def _form_button(html: str, route: str, label: str, fp: str = "fp") -> bool:
    """True when the page has a one-button form to ``/jobs/{fp}/{route}`` whose button says ``label``."""
    pattern = (
        rf'<form[^>]*method="post"[^>]*action="/jobs/{re.escape(fp)}/{re.escape(route)}\?from=jobs"[^>]*>'
        rf"\s*<button[^>]*>{re.escape(label)}</button>"
    )
    return re.search(pattern, html) is not None


def _drafts_job(base: Path, stage: str = "materials_drafted", **cols: object) -> str:
    return seed_job(base, stage=stage, **cols)


@pytest.mark.parametrize(
    ("stage", "buttons"),
    [
        ("scored", [("research", "Research it"), ("later", "Later")]),
        ("briefing_ready", [("write", "Write my application"), ("applied", "I applied"), ("later", "Later")]),
        ("materials_drafted", [("applied", "I applied"), ("later", "Later")]),
        ("manual_review", [("keep", "Looks fine — keep it"), ("research", "Research it"), ("later", "Later")]),
        ("waitlisted", [("bring-back", "Bring back"), ("bring-back-research", "Bring back and research")]),
        (
            "applied",
            [
                ("interview", "Interview scheduled"),
                ("offer", "Got an offer"),
                ("they-passed", "They passed"),
                ("withdrew", "I withdrew"),
                ("withdrew-backup", "I withdrew — keep as a backup"),
            ],
        ),
        (
            "interview",
            [("offer", "Got an offer"), ("they-passed", "They passed"), ("undo-interview", "Undo interview")],
        ),
        # "I accepted this offer" opens a sheet, so it is pinned in test_web_accept_offer.py.
        ("offer", [("interview", "Interview scheduled"), ("they-passed", "They passed")]),
        ("not_selected", [("undo-they-passed", "Undo — they didn't pass")]),
        ("withdrawn", [("undo-withdrew", "Undo withdraw"), ("keep-as-backup", "Keep as a backup")]),
        ("withdrawn_fallback", [("back-in-play", "Back in play")]),
    ],
)
def test_the_panel_shows_each_states_buttons_as_plain_forms(
    client: TestClient, base: Path, stage: str, buttons: list[tuple[str, str]]
) -> None:
    seed_job(base, stage=stage)
    html = _page(client)
    block = _actions_block(html)
    for route, label in buttons:
        assert _form_button(block, route, label), f"{label!r} -> {route} missing at {stage}"
    assert_plain(html)


def test_the_panel_sits_under_the_header(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored")
    html = _page(client)
    assert html.index("</header>") < html.index('id="actions"') < html.index('class="story"')


def test_a_job_being_researched_has_no_action_buttons(client: TestClient, base: Path) -> None:
    seed_job(base, stage="prep_in_progress")
    block = _actions_block(_page(client))
    assert "<form" not in block and "<button" not in block


def test_a_job_that_is_still_writing_offers_nothing_that_moves_its_folder(client: TestClient, base: Path) -> None:
    job_id = seed_job(base, stage="briefing_ready")
    _seed_task(base, job_id, kind="prep_phase_b")
    block = _actions_block(_page(client))
    for route in ("applied", "later", "pass", "write"):
        assert f"/jobs/fp/{route}" not in block


def test_a_weak_match_that_was_scored_offers_looks_fine(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored", relevance_score=4)
    assert _form_button(_actions_block(_page(client)), "keep", "Looks fine — keep it")


def test_a_strong_match_that_was_scored_does_not(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored", relevance_score=8)
    block = _actions_block(_page(client))
    assert "Looks fine" not in block and "/jobs/fp/keep" not in block


def test_a_synthetic_job_says_i_sent_it(client: TestClient, base: Path) -> None:
    seed_job(base, stage="briefing_ready", synthetic=1, title="[SPEC] Grant Writer")
    block = _actions_block(_page(client))
    assert _form_button(block, "applied", "I sent it") and "I applied" not in block


def test_check_this_one_says_why_only_when_the_posting_is_short(client: TestClient, base: Path) -> None:
    seed_job(base, stage="manual_review", raw_jd_text="Short.")
    seed_job(base, fingerprint="long", stage="manual_review", raw_jd_text="Coordinate deliveries. " * 40)
    short = _actions_block(_page(client))
    assert "Check this one" in short and "The posting was too short to judge." in short
    long = _actions_block(_page(client, fp="long"))
    assert "Check this one" in long and "too short" not in long


def test_an_interrupted_research_names_the_button_that_resumes_it(client: TestClient, base: Path) -> None:
    job_id = seed_job(base, stage="scored", stage_updated="2026-03-12T10:00:00+00:00")
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(
            "INSERT INTO background_tasks (job_id, kind, status, started_at, finished_at) "
            "VALUES (?, 'prep', 'failed', '2026-03-12 11:00:00', '2026-03-12 11:05:00')",
            (job_id,),
        )
        conn.commit()
    finally:
        conn.close()
    block = _actions_block(_page(client))
    assert "Research stopped before it finished." in block
    assert _form_button(block, "research", "Research it")


def test_an_interrupted_draft_names_finish_my_drafts(client: TestClient, base: Path) -> None:
    job_id = seed_job(base, stage="briefing_ready", stage_updated="2026-03-12T10:00:00+00:00")
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(
            "INSERT INTO background_tasks (job_id, kind, status, started_at, finished_at) "
            "VALUES (?, 'prep_phase_b', 'failed', '2026-03-12 11:00:00', '2026-03-12 11:05:00')",
            (job_id,),
        )
        conn.commit()
    finally:
        conn.close()
    block = _actions_block(_page(client))
    assert "Your drafts stopped before they finished." in block
    assert _form_button(block, "write", "Finish my drafts")


def test_pass_is_a_menu_of_reason_chips_with_not_relevant_first(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored")
    block = _actions_block(_page(client))
    assert '<details class="menu"' in block and "Pass ▾" in block
    chip_forms = re.findall(
        r'<form[^>]*action="/jobs/fp/pass\?from=jobs"[^>]*>\s*<input type="hidden" name="reason" value="([^"]*)">',
        block,
    )
    assert chip_forms[0] == "Not relevant"
    assert {"Skills Mismatch", "Other"} <= set(chip_forms)
    # No form that passes with no reason chosen.
    assert len(re.findall(r'action="/jobs/fp/pass\?from=jobs"', block)) == len(chip_forms)


def test_change_reason_marks_the_current_reason(client: TestClient, base: Path) -> None:
    seed_job(base, stage="rejected", reject_reason="Skills Mismatch")
    block = _actions_block(_page(client))
    assert "Change reason" in block
    on = re.findall(r'<button class="chip on"[^>]*>([^<]*)</button>', block)
    assert [t.strip() for t in on] == ["Skills Mismatch"]
    assert 'action="/jobs/fp/pass-reason?from=jobs"' in block


def test_change_reason_shows_a_renamed_label_in_its_new_words(client: TestClient, base: Path) -> None:
    seed_job(base, stage="rejected", reject_reason="Low Fit Score")
    block = _actions_block(_page(client))
    on = re.findall(r'<button class="chip on"[^>]*>([^<]*)</button>', block)
    assert [t.strip() for t in on] == ["Not a good fit"]
    assert "Low Fit" not in block


def test_change_reason_shows_an_unlisted_stored_reason_as_written(client: TestClient, base: Path) -> None:
    seed_job(base, stage="rejected", reject_reason="Too far to drive")
    block = _actions_block(_page(client))
    assert re.search(r'class="chip on"[^>]*>\s*Too far to drive', block)


def test_a_job_findajob_set_aside_offers_bring_it_back(client: TestClient, base: Path) -> None:
    job_id = seed_job(base, stage="rejected")
    add_stage(base, job_id, "rejected", old="discovered")
    block = _actions_block(_page(client))
    assert _form_button(block, "undo-pass", "Bring it back")
    assert "Change reason" not in block


def test_a_duplicate_has_no_buttons(client: TestClient, base: Path) -> None:
    seed_job(base, stage="rejected", dupe_of="other")
    block = _actions_block(_page(client))
    assert "<form" not in block


# ── confirm sheets ─────────────────────────────────────────────────────────────


def test_redo_drafts_is_a_confirm_sheet(client: TestClient, base: Path) -> None:
    seed_job(base, stage="materials_drafted")
    html = _page(client)
    assert 'data-sheet="redo-drafts"' in html and "Redo my drafts…" in html
    sheet = html[html.index('<dialog class="sheet" id="redo-drafts"') :]
    sheet = sheet[: sheet.index("</dialog>")]
    assert "findajob will delete these drafts and write new ones. Redo them?" in sheet
    assert _form_button(sheet, "redo-drafts", "Redo my drafts")
    assert "Cancel" in sheet
    # The trigger posts nothing: the only form to the route is inside the sheet.
    assert html.count('action="/jobs/fp/redo-drafts?from=jobs"') == 1


def test_undo_pass_is_a_confirm_sheet(client: TestClient, base: Path) -> None:
    seed_job(base, stage="rejected", reject_reason="Other")
    html = _page(client)
    assert 'data-sheet="undo-pass"' in html
    sheet = html[html.index('<dialog class="sheet" id="undo-pass"') :]
    sheet = sheet[: sheet.index("</dialog>")]
    assert "findajob will forget why you passed. Undo?" in sheet
    assert _form_button(sheet, "undo-pass", "Undo pass") and "Cancel" in sheet
    assert html.count('action="/jobs/fp/undo-pass?from=jobs"') == 1


def test_different_job_sheet_searches_into_the_form(client: TestClient, base: Path) -> None:
    seed_job(base, stage="not_selected")
    html = _page(client)
    assert 'data-sheet="different-job"' in html
    sheet = html[html.index('<dialog class="sheet" id="different-job"') :]
    sheet = sheet[: sheet.index("</dialog>")]
    form = sheet[sheet.index('<form method="post"') :]
    assert 'action="/jobs/fp/different-job?from=jobs"' in form
    assert 'hx-get="/jobs/fp/other-jobs"' in form and 'name="q"' in form
    assert "Search your jobs" in form and "Move it" in form
    assert "hx-push-url" not in html


def _hide_sheet(html: str) -> str:
    sheet = html[html.index('<dialog class="sheet" id="hide-like-this"') :]
    return sheet[: sheet.index("</dialog>")]


def test_the_search_blocks_enter_with_alpine_not_an_inline_handler(client: TestClient, base: Path) -> None:
    seed_job(base, stage="not_selected")
    html = _page(client)
    assert "onkeydown" not in html
    form = html[html.index('hx-get="/jobs/fp/other-jobs"') :]
    assert "@keydown.enter.prevent" in form[: form.index(">")]


def test_the_panel_menus_close_on_a_click_outside_and_on_escape(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored")
    block = _actions_block(_page(client))
    close = "$el.removeAttribute('open')"
    menu = f'<details class="menu" x-data @click.outside="{close}" @keydown.escape="{close}">'
    assert block.count(menu) == block.count("<details") == 1
    seed_job(base, fingerprint="gone", stage="rejected", reject_reason="Skills Mismatch")
    block = _actions_block(_page(client, fp="gone"))
    assert block.count(menu) == block.count("<details") >= 1


def test_the_hide_sheet_offers_the_matched_words_and_the_advanced_pattern(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored", title="Senior Operations Coordinator")
    html = _page(client)
    assert 'data-sheet="hide-like-this"' in html and "Hide jobs like this…" in html
    sheet = _hide_sheet(html)
    assert "Hide titles like 'operations coordinator'" in sheet
    assert "Describe what to avoid" in sheet
    assert "<details><summary>Advanced</summary>" in sheet
    advanced = sheet[sheet.index("<details>") : sheet.index("</details>")]
    assert r"\boperations[\s/&,-]+coordinator\b" in advanced
    assert "regex" not in visible_text(sheet).lower()
    assert 'action="/jobs/fp/hide-like-this?from=jobs"' in sheet
    assert_plain(html)


def test_each_hide_choice_is_its_own_form_so_a_typed_sentence_is_not_dropped(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored", title="Senior Operations Coordinator")
    sheet = _hide_sheet(_page(client))
    forms = [f for f in re.findall(r"<form[^>]*>.*?</form>", sheet, re.DOTALL) if "/jobs/fp/hide-like-this" in f]
    assert len(forms) == 2
    title_form, describe_form = forms
    assert 'value="title"' in title_form and 'name="pattern"' in title_form
    assert 'name="sentence"' not in title_form and 'value="describe"' not in title_form
    assert 'value="describe"' in describe_form and 'name="sentence"' in describe_form
    assert 'name="pattern"' not in describe_form and 'value="title"' not in describe_form
    assert "Hide titles like" in title_form and "Describe what to avoid" in describe_form


def test_the_describe_box_has_a_visible_label(client: TestClient, base: Path) -> None:
    """The sentence box is labelled by visible text above it, not only for screen readers."""
    seed_job(base, stage="scored", title="Senior Operations Coordinator")
    sheet = _hide_sheet(_page(client))
    label = re.search(r'<label for="hide-sentence"([^>]*)>([^<]*)</label>', sheet)
    assert label is not None and label.group(2) == "Describe what to avoid"
    assert "sr-only" not in label.group(1) and "visually-hidden" not in label.group(1)
    assert sheet.index('<label for="hide-sentence"') < sheet.index('id="hide-sentence"')
    assert re.search(r'<textarea id="hide-sentence" name="sentence"', sheet)


CANNOT_DRAFT = "findajob couldn't turn this title into a rule. Describe what to hide instead."


def test_the_hide_sheet_skips_the_title_choice_when_no_words_are_left(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored", title="Senior")
    html = _page(client)
    sheet = _hide_sheet(html)
    assert "Hide titles like" not in html and "Describe what to avoid" in html
    assert CANNOT_DRAFT in sheet and 'name="pattern"' not in sheet and 'value="title"' not in sheet
    assert 'name="sentence"' in sheet
    assert_plain(html)


@pytest.mark.parametrize(
    ("title", "phrase"),
    [
        ("Operations/Logistics Coordinator", "operations logistics coordinator"),
        ("Sales & Marketing Lead", "sales marketing"),
        ("Office Manager, East", "office manager east"),
    ],
)
def test_the_hide_sheet_offers_a_rule_that_matches_the_title_it_came_from(
    client: TestClient, base: Path, title: str, phrase: str
) -> None:
    seed_job(base, stage="scored", title=title)
    sheet = _hide_sheet(_page(client))
    assert f"Hide titles like '{phrase}'" in sheet
    assert CANNOT_DRAFT not in sheet
    advanced = html_lib.unescape(sheet[sheet.index("<textarea") : sheet.index("</textarea>")])
    pattern = advanced[advanced.index(">") + 1 :]
    assert title_pattern_matches(pattern, title)
    assert not title_pattern_matches(pattern, "Fictional Unrelated Welder")


@pytest.mark.parametrize("title", ["Operations Senior Coordinator", "Junior C++"])
def test_the_hide_sheet_offers_no_title_choice_when_the_draft_misses_its_own_title(
    client: TestClient, base: Path, title: str
) -> None:
    seed_job(base, stage="scored", title=title)
    html = _page(client)
    sheet = _hide_sheet(html)
    assert CANNOT_DRAFT in sheet
    assert "Hide titles like" not in html and 'name="pattern"' not in sheet
    assert "Advanced" not in sheet and 'name="sentence"' in sheet


def test_a_job_that_cannot_be_hidden_has_no_hide_sheet(client: TestClient, base: Path) -> None:
    seed_job(base, stage="applied")
    assert "Hide jobs like this" not in _page(client)


# ── notices ────────────────────────────────────────────────────────────────────


def test_an_error_code_shows_its_sentence_in_a_status_card(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored")
    block = _actions_block(_page(client, "?action_error=prep_running"))
    assert re.search(r'role="status"[^>]*>[^<]*findajob is still working on this job\.', block)


@pytest.mark.parametrize("value", ["bogus", "<b>x</b>", "free_mode_refused", "stage_code", ""])
def test_an_unknown_code_shows_nothing_and_is_never_echoed(client: TestClient, base: Path, value: str) -> None:
    seed_job(base, stage="scored")
    r = client.get("/jobs/fp/", params={"action_error": value, "done": value})
    assert r.status_code == 200
    block = _actions_block(html_lib.unescape(r.text))
    assert 'role="status"' not in block
    if value:
        assert value not in r.text


def test_a_free_mode_code_shows_the_live_sentence(
    client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_job(base, stage="scored")
    monkeypatch.setattr(
        "findajob.web.routes.materials.launch_refusal",
        lambda _kind, **_kw: "The free limit is used up.",
    )
    assert "The free limit is used up." in _actions_block(_page(client, "?action_error=free_prep"))
    monkeypatch.setattr("findajob.web.routes.materials.launch_refusal", lambda _kind, **_kw: None)
    assert 'role="status"' not in _actions_block(_page(client, "?action_error=free_prep"))


def test_done_hidden_shows_its_sentence(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored")
    block = _actions_block(_page(client, "?done=hidden"))
    assert "findajob will hide jobs like this from now on." in block


def test_every_code_a_route_can_send_has_a_sentence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "findajob.web.routes.materials.launch_refusal",
        lambda _kind, **_kw: "The free limit is used up.",
    )
    outcomes = typing.get_args(actions.ActionResult.__dataclass_fields__["outcome"].type)
    assert "free_refused" in outcomes and len(outcomes) >= 10
    codes: set[str] = set()
    for outcome in outcomes:
        for free in (None, "free_prep", "free_drafts", "free_interview"):
            for missing in (None, "target"):
                result = actions.ActionResult(outcome, missing=missing)
                try:
                    code = jobs_routes._error_code(result, free)
                except (HTTPException, RuntimeError):
                    continue  # a 404, or a free refusal from an action with no free-mode code
                if code:
                    codes.add(code)
    codes |= set(job_actions.FREE_KINDS)  # the interview route's own free code
    codes |= {"interview_no_posting", "interview_no_posting_moved"}  # the interview route's own codes
    codes |= {"interview_paste_posting", "interview_paste_posting_moved"}
    codes |= {"interview_over_budget", "interview_over_budget_notes_kept"}
    assert {"stale", "prep_running", "redo_no_posting", "spend_ceiling", "undo_expired", "pick_job"} <= codes
    codes |= {f"{code}_moved" for code in jobs_routes._MOVED_NOTICES} | {"interview_no_research"}
    assert {"missing_target", "free_prep", "free_drafts", "free_interview", "free_interview_research"} <= codes
    for code in sorted(codes):
        assert jobs_routes._action_notice(code), f"no sentence for {code!r}"
    for code in ("hide_empty", "hide_pattern", "hide_failed"):
        assert jobs_routes._action_notice(code), code
    assert jobs_routes._action_notice("<b>x</b>") == ""


# Outcomes ``_error_code`` gives no code, on purpose.
_SAYS_NOTHING = {
    "done",
    "already",
    "queued",
    "lost_race",
    "posting_missing",  # the Interviewing step says it (#1585)
    "queue_full",  # a full queue answers "queued" to a click; only the queue worker sees this
    "no_credit",  # request_start_waiting_preps only, which All jobs answers
}


def test_every_outcome_has_a_code_or_says_nothing_on_purpose() -> None:
    """``_error_code`` skips an outcome it does not know, so a new one must be sorted here (#1585)."""
    outcomes = set(typing.get_args(actions.ActionResult.__dataclass_fields__["outcome"].type))
    in_code = {"not_found", "free_refused"}  # a 404, and the caller's own free-mode code
    mapped = set(jobs_routes._OUTCOME_CODES)
    assert not mapped & _SAYS_NOTHING
    assert outcomes == mapped | in_code | _SAYS_NOTHING


def test_a_free_refusal_without_a_free_code_is_an_error_not_an_assert() -> None:
    with pytest.raises(RuntimeError):
        jobs_routes._error_code(actions.ActionResult("free_refused"))


# ── the toast ──────────────────────────────────────────────────────────────────


def test_marked_as_applied_toast_with_undo_inside_the_window(client: TestClient, base: Path) -> None:
    _applied_just_now(base)
    html = _page(client, "?done=applied")
    assert "Marked as applied" in html
    assert 'hx-post="/jobs/fp/undo-applied?from=jobs"' in html
    assert "hx-swap-oob" not in html
    assert_plain(html)


def test_no_toast_and_no_undo_after_the_window(client: TestClient, base: Path) -> None:
    job_id = seed_job(base, stage="applied")
    add_stage(base, job_id, "applied", old="materials_drafted", at="2026-03-12 15:00:00")
    html = _page(client, "?done=applied")
    assert "Marked as applied" not in html and "undo-applied" not in html


def test_no_toast_without_the_done_code(client: TestClient, base: Path) -> None:
    _applied_just_now(base)
    assert "Marked as applied" not in _page(client)


def test_an_outreach_job_gets_the_sent_toast(client: TestClient, base: Path) -> None:
    job_id = seed_job(base, stage="applied", synthetic=1, title="[SPEC] Grant Writer")
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(
            "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at, changed_by) "
            "VALUES (?, 'stage', 'briefing_ready', 'applied', datetime('now'), 'outreach_button')",
            (job_id,),
        )
        conn.commit()
    finally:
        conn.close()
    html = _page(client, "?done=applied")
    assert "Marked as sent." in html and "Marked as applied" not in html
    assert 'hx-post="/jobs/fp/undo-applied?from=jobs"' in html


def test_the_page_script_strips_done_from_the_address_bar(client: TestClient) -> None:
    js = client.get("/static/job_page.js").text
    assert "history.replaceState" in js and "'done'" in js
    assert "'action_error'" in js  # a reload must not repeat a refusal notice


# ── the editor's load failure ──────────────────────────────────────────────────


def test_the_editor_says_so_when_a_document_does_not_load(client: TestClient, base: Path) -> None:
    js = client.get("/static/job_page.js").text
    assert "This document didn't load. Reload the page to try again." in js
    folder = make_folder(base, "lakeside", {"Pat Doe Resume - Lakeside - Coordinator - 20260312.md": "## Summary\nx"})
    seed_job(base, stage="materials_drafted", prep_folder_path=str(folder))
    html = client.get("/jobs/fp/").text
    assert ".catch(() => { msg = jobPage.LOAD_FAILED })" in html
    assert ".catch(() => {})" not in html


# ── hide jobs like this ────────────────────────────────────────────────────────


@pytest.fixture()
def hide_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(config_loader, "add_prefilter_title_pattern", lambda p: calls.append(("title", p)))
    monkeypatch.setattr(config_loader, "append_profile_excluded_category", lambda s: calls.append(("describe", s)))
    return calls


def test_hide_by_title_writes_the_edited_pattern(
    client: TestClient, base: Path, hide_calls: list[tuple[str, str]]
) -> None:
    seed_job(base, stage="scored")
    r = _post(client, "hide-like-this", choice="title", pattern=r"\bops\s+coordinator\b", sentence="ignored")
    assert (r.status_code, r.headers["location"]) == (303, "/jobs/fp/?done=hidden#actions")
    assert hide_calls == [("title", r"\bops\s+coordinator\b")]
    assert _stage(base) == "scored"


def test_hide_by_description_writes_the_sentence(
    client: TestClient, base: Path, hide_calls: list[tuple[str, str]]
) -> None:
    seed_job(base, stage="scored")
    r = _post(client, "hide-like-this", choice="describe", pattern="ignored", sentence="Night shifts in a warehouse")
    assert (r.status_code, r.headers["location"]) == (303, "/jobs/fp/?done=hidden#actions")
    assert hide_calls == [("describe", "Night shifts in a warehouse")]


def test_hide_by_title_really_writes_the_rule(
    client: TestClient, base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rules = tmp_path / "config" / "prefilter_rules.yaml"
    rules.parent.mkdir(exist_ok=True)
    rules.write_text("hard_rejects:\n  operator_added: []\n")
    monkeypatch.setattr(config_loader, "_RULES_PATH", rules)
    seed_job(base, stage="scored")
    r = _post(client, "hide-like-this", choice="title", pattern=r"\bdock\s+supervisor\b")
    assert r.headers["location"] == "/jobs/fp/?done=hidden#actions"
    assert r"dock\s+supervisor" in rules.read_text()


def _real_rules(text: str = "hard_rejects:\n  operator_added: []\n") -> Path:
    rules = config_loader._RULES_PATH
    rules.parent.mkdir(parents=True, exist_ok=True)
    rules.write_text(text)
    return rules


def _real_profile(text: str = "## Target Role(s)\nOperations\n\n## Excluded Categories\nNone yet.\n") -> Path:
    profile = config_loader._PROFILE_PATH
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text(text)
    return profile


HIDDEN = "/jobs/fp/?done=hidden#actions"


def test_hiding_the_same_title_twice_is_a_success_and_the_rule_is_there_once(client: TestClient, base: Path) -> None:
    rules = _real_rules()
    seed_job(base, stage="scored")
    first = _post(client, "hide-like-this", choice="title", pattern=r"\bdock\s+supervisor\b")
    second = _post(client, "hide-like-this", choice="title", pattern=r"  \bdock\s+supervisor\b  ")
    assert first.headers["location"] == second.headers["location"] == HIDDEN
    assert rules.read_text().count(r"dock\s+supervisor") == 1


def test_hiding_the_same_sentence_twice_is_a_success_and_the_line_is_there_once(client: TestClient, base: Path) -> None:
    profile = _real_profile()
    seed_job(base, stage="scored")
    first = _post(client, "hide-like-this", choice="describe", sentence="Night shifts in a warehouse")
    second = _post(client, "hide-like-this", choice="describe", sentence="Night shifts in a warehouse")
    assert first.headers["location"] == second.headers["location"] == HIDDEN
    assert profile.read_text().count("Night shifts in a warehouse") == 1


def test_a_sentence_inside_an_existing_line_counts_as_already_there(client: TestClient, base: Path) -> None:
    profile = _real_profile("## Excluded Categories\nNo night shifts in a warehouse.\n")
    seed_job(base, stage="scored")
    before = profile.read_text()
    r = _post(client, "hide-like-this", choice="describe", sentence="night shifts in a warehouse")
    assert r.headers["location"] == HIDDEN
    assert profile.read_text() == before


def test_hide_by_description_really_writes_the_sentence(client: TestClient, base: Path) -> None:
    profile = _real_profile()
    seed_job(base, stage="scored")
    r = _post(client, "hide-like-this", choice="describe", sentence="Night shifts in a warehouse")
    assert r.headers["location"] == HIDDEN
    text = profile.read_text()
    assert "## Excluded Categories\nNone yet.\n\nNight shifts in a warehouse\n" in text
    assert "Operations" in text


def test_a_write_failure_says_so_and_never_shows_the_error_text(
    client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rules = _real_rules()
    before = rules.read_text()

    def boom(*_a: object, **_kw: object) -> typing.NoReturn:
        raise OSError("secret-path-xyz is read-only")

    monkeypatch.setattr("tempfile.mkstemp", boom)
    seed_job(base, stage="scored")
    with caplog.at_level(logging.DEBUG):
        r = _post(client, "hide-like-this", choice="title", pattern=r"\bdock\b")
    assert r.headers["location"] == "/jobs/fp/?action_error=hide_failed#actions"
    page = html_lib.unescape(client.get(r.headers["location"].split("#")[0]).text)
    assert "findajob couldn't save that. Try again." in page
    assert "secret-path-xyz" not in page and "secret-path-xyz" not in caplog.text
    assert rules.read_text() == before


@pytest.mark.parametrize("pattern", ["(?i)dock", "a|", "x*", r"\b\s*\b"])
def test_a_pattern_the_prefilter_could_not_use_is_hide_pattern_and_the_file_is_unchanged(
    client: TestClient, base: Path, pattern: str
) -> None:
    rules = _real_rules()
    before = rules.read_text()
    seed_job(base, stage="scored")
    r = _post(client, "hide-like-this", choice="title", pattern=pattern)
    assert r.headers["location"] == "/jobs/fp/?action_error=hide_pattern#actions"
    assert rules.read_text() == before
    page = html_lib.unescape(client.get("/jobs/fp/?action_error=hide_pattern").text)
    assert "findajob couldn't read that pattern." in page


@pytest.mark.parametrize("pattern", ["foo\r\nbar", "foo\n...\nbar", "foo\x0cbar"])
def test_a_multi_line_or_unprintable_advanced_pattern_is_hide_pattern_and_the_file_is_unchanged(
    client: TestClient, base: Path, pattern: str
) -> None:
    rules = _real_rules()
    before = rules.read_bytes()
    seed_job(base, stage="scored")
    r = _post(client, "hide-like-this", choice="title", pattern=pattern)
    assert r.headers["location"] == "/jobs/fp/?action_error=hide_pattern#actions"
    assert rules.read_bytes() == before


def test_a_multi_line_sentence_is_written_as_one_line_and_starts_no_heading(client: TestClient, base: Path) -> None:
    profile = _real_profile()
    seed_job(base, stage="scored")
    r = _post(client, "hide-like-this", choice="describe", sentence="Night shifts\r\n## Injected\n\nin a   warehouse")
    assert r.headers["location"] == HIDDEN
    text = profile.read_text()
    assert "\nNight shifts ## Injected in a warehouse\n" in text
    assert [ln for ln in text.split("\n") if ln.startswith("## ")] == ["## Target Role(s)", "## Excluded Categories"]
    # The same sentence again, with different line breaks, is the duplicate the check sees.
    again = _post(client, "hide-like-this", choice="describe", sentence="Night shifts ## Injected\nin a warehouse")
    assert again.headers["location"] == HIDDEN
    assert profile.read_text().count("Night shifts ## Injected in a warehouse") == 1


@pytest.mark.parametrize("profile_text", [None, "## Target Role(s)\nOperations\n"], ids=["no-profile", "no-section"])
def test_a_profile_with_nowhere_to_put_it_says_so_and_is_never_created_or_changed(
    client: TestClient, base: Path, profile_text: str | None
) -> None:
    profile = config_loader._PROFILE_PATH
    if profile_text is not None:
        _real_profile(profile_text)
    seed_job(base, stage="scored")
    r = _post(client, "hide-like-this", choice="describe", sentence="Night shifts")
    assert r.headers["location"] == "/jobs/fp/?action_error=hide_no_section#actions"
    if profile_text is None:
        assert not profile.exists()
    else:
        assert profile.read_text() == profile_text
    page = html_lib.unescape(client.get("/jobs/fp/?action_error=hide_no_section").text)
    assert "findajob couldn't save this to your profile. Add it in Setup instead." in page


@pytest.mark.parametrize(
    ("data", "code"),
    [
        ({"choice": "title", "pattern": "   "}, "hide_empty"),
        ({"choice": "title"}, "hide_empty"),
        ({"choice": "describe", "sentence": " "}, "hide_empty"),
        ({"choice": "title", "pattern": "(unclosed"}, "hide_pattern"),
        ({"choice": "nonsense", "pattern": "x", "sentence": "y"}, "hide_failed"),
    ],
)
def test_hide_refusals(
    client: TestClient, base: Path, hide_calls: list[tuple[str, str]], data: dict[str, str], code: str
) -> None:
    seed_job(base, stage="scored")
    r = _post(client, "hide-like-this", **data)
    assert r.headers["location"] == f"/jobs/fp/?action_error={code}#actions"
    assert hide_calls == []


def test_a_config_error_never_reaches_the_page(client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from findajob.config_loader import ConfigError

    def boom(_pattern: str) -> None:
        raise ConfigError("prefilter_rules.yaml: secret-file-contents-xyz")

    monkeypatch.setattr(config_loader, "add_prefilter_title_pattern", boom)
    seed_job(base, stage="scored")
    r = _post(client, "hide-like-this", choice="title", pattern=r"\bdock\b")
    assert r.headers["location"] == "/jobs/fp/?action_error=hide_failed#actions"
    page = html_lib.unescape(client.get(r.headers["location"].split("#")[0]).text)
    assert "findajob couldn't save that. Try again." in page
    assert "secret-file-contents-xyz" not in page


def test_hide_unknown_job_is_404(client: TestClient) -> None:
    assert _post(client, "hide-like-this", fp="nope", choice="title", pattern="x").status_code == 404


# ── the other-jobs search, in plain words ──────────────────────────────────────


def test_other_jobs_reads_an_outreach_row_plainly(client: TestClient, base: Path) -> None:
    seed_job(base, fingerprint="a", stage="applied", synthetic=1, title="[SPEC] Grant Writer", company="Northwind")
    seed_job(base, fingerprint="fp", stage="not_selected")
    html = client.get("/jobs/fp/other-jobs", params={"q": "Grant"}).text
    assert "Grant Writer at Northwind (Outreach)" in html
    assert "[SPEC]" not in html


# ── a broken reasons file does not take the page down ──────────────────────────


def test_a_malformed_reasons_file_still_renders_the_page_and_logs_a_warning(
    client: TestClient, base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    bad = tmp_path / "bad_reasons.yaml"
    bad.write_text("reasons: [unclosed\n  secret-marker-abc: {\n")
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", bad)
    seed_job(base, stage="scored")
    with caplog.at_level(logging.WARNING, logger="findajob.web.routes.jobs"):
        r = client.get("/jobs/fp/")
    assert r.status_code == 200
    assert any(rec.levelno == logging.WARNING for rec in caplog.records)
    assert "secret-marker-abc" not in caplog.text
    # The built-in reasons keep Pass working: its chips are in the actions block.
    block = _actions_block(html_lib.unescape(r.text))
    assert "Not relevant" in block and "Pass ▾" in block
    assert 'action="/jobs/fp/pass?from=jobs"' in block


# ── an outreach job through the routes ─────────────────────────────────────────


def test_passing_an_outreach_job_writes_no_feedback(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored", synthetic=1, title="[SPEC] Grant Writer")
    r = _post(client, "pass", reason="Not relevant")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "rejected"
    assert _feedback_rows(base) == 0


def test_marking_an_outreach_job_sent_records_the_outreach_button(client: TestClient, base: Path) -> None:
    seed_job(base, stage="materials_drafted", synthetic=1, title="[SPEC] Grant Writer")
    r = _post(client, "applied")
    assert r.headers["location"] == "/jobs/fp/?done=applied#actions"
    rows = _q(base, "SELECT changed_by FROM audit_log WHERE field_changed='stage' AND new_value='applied'")
    assert [row[0] for row in rows] == ["outreach_button"]


# ── the shared title drafting ──────────────────────────────────────────────────


def test_the_job_page_drafts_its_pattern_from_the_shared_module() -> None:
    from findajob.web import title_drafting
    from findajob.web.routes import exclusion_rule

    assert exclusion_rule._draft_title_pattern is title_drafting.draft_title_pattern
    assert jobs_routes.draft_title_pattern is title_drafting.draft_title_pattern
    assert not hasattr(jobs_routes, "_draft_title_pattern")
    assert title_drafting.draft_title_pattern("Senior Operations Coordinator") == r"\boperations[\s/&,-]+coordinator\b"
    assert title_drafting.draft_title_pattern("Senior") == ""


def test_the_public_default_reasons_are_the_fallback_names() -> None:
    assert jobs_routes.config_loader.DEFAULT_REJECT_REASONS is config_loader._DEFAULT_REJECT_REASONS
    assert "_DEFAULT_REJECT_REASONS" not in __import__("inspect").getsource(jobs_routes)


# ── the panel's copy passes the plain-language check in each state (#1401) ─────


def _fail_task(base: Path, job_id: str, kind: str) -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(
            "INSERT INTO background_tasks (job_id, kind, status, started_at, finished_at) "
            "VALUES (?, ?, 'failed', '2026-03-12 11:00:00', '2026-03-12 11:05:00')",
            (job_id, kind),
        )
        conn.commit()
    finally:
        conn.close()


def test_check_this_one_with_a_short_posting_is_plain(client: TestClient, base: Path) -> None:
    seed_job(base, stage="manual_review", raw_jd_text="Short.")
    html = _page(client)
    block = _actions_block(html)
    assert "Check this one" in block and "The posting was too short to judge." in block
    assert_plain(html)


def test_check_this_one_with_a_long_posting_is_plain(client: TestClient, base: Path) -> None:
    seed_job(base, stage="manual_review", raw_jd_text="Coordinate deliveries. " * 40)
    html = _page(client)
    block = _actions_block(html)
    assert "Check this one" in block and "too short" not in block
    assert_plain(html)


def test_a_job_findajob_set_aside_is_plain(client: TestClient, base: Path) -> None:
    job_id = seed_job(base, stage="rejected")
    add_stage(base, job_id, "rejected", old="discovered")
    html = _page(client)
    assert "Bring it back" in _actions_block(html)
    assert_plain(html)


def test_an_interrupted_research_is_plain(client: TestClient, base: Path) -> None:
    job_id = seed_job(base, stage="scored", stage_updated="2026-03-12T10:00:00+00:00")
    _fail_task(base, job_id, "prep")
    html = _page(client)
    assert "Research stopped before it finished." in _actions_block(html)
    assert_plain(html)


def test_interrupted_drafts_are_plain(client: TestClient, base: Path) -> None:
    job_id = seed_job(base, stage="briefing_ready", stage_updated="2026-03-12T10:00:00+00:00")
    _fail_task(base, job_id, "prep_phase_b")
    html = _page(client)
    assert "Your drafts stopped before they finished." in _actions_block(html)
    assert_plain(html)


_NOTICE_CODES = sorted({*job_actions.NOTICES, *job_actions.FREE_KINDS})


@pytest.mark.parametrize("code", _NOTICE_CODES)
def test_every_notice_renders_its_sentence_and_is_plain(
    client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    seed_job(base, stage="scored")
    monkeypatch.setattr(
        "findajob.web.routes.materials.launch_refusal",
        lambda _kind, **_kw: "The free limit is used up.",
    )
    html = _page(client, f"?action_error={code}")
    block = _actions_block(html)
    sentence = "The free limit is used up." if code in job_actions.FREE_KINDS else job_actions.NOTICES[code]
    assert re.search(r'role="status"[^>]*>[^<]*' + re.escape(sentence), block), code
    assert_plain(html)


# ── next=decide: the choice routes can answer back to the deck (#1402, Task 3) ──


def _loc(r) -> str:
    return r.headers["location"]


def _query(location: str) -> dict[str, list[str]]:
    from urllib.parse import parse_qs, urlsplit

    return parse_qs(urlsplit(location).query)


class TestDecideReturn:
    def test_research_moves_on_and_adds_one(self, client: TestClient, base: Path, popen_calls: list[list[str]]) -> None:
        seed_job(base, stage="scored")
        r = _post(client, "research", next="decide", n="0", skip="aa11")
        assert (r.status_code, _loc(r)) == (303, "/decide/?n=1&skip=aa11")
        assert _stage(base) == "prep_in_progress"
        assert len(popen_calls) == 1 and "--phase=a" in popen_calls[0]

    def test_without_next_the_answer_is_the_job_page(self, client: TestClient, base: Path) -> None:
        seed_job(base, stage="scored")
        r = _post(client, "research", n="0", skip="aa11")
        assert (r.status_code, _loc(r)) == (303, BACK)
        assert "decide" not in _loc(r)

    def test_later_waitlists_and_adds_one(self, client: TestClient, base: Path) -> None:
        seed_job(base, stage="scored")
        r = _post(client, "later", next="decide", n="0")
        assert (r.status_code, _loc(r)) == (303, "/decide/?n=1")
        assert _stage(base) == "waitlisted"

    def test_pass_rejects_writes_feedback_and_adds_one(self, client: TestClient, base: Path) -> None:
        seed_job(base, stage="scored")
        r = _post(client, "pass", reason="Not relevant", next="decide", n="4", skip="aa11")
        assert (r.status_code, _loc(r)) == (303, "/decide/?n=5&skip=aa11")
        assert _stage(base) == "rejected"
        assert _q(base, "SELECT reject_reason FROM jobs WHERE fingerprint='fp'")[0][0] == "Not relevant"
        assert _feedback_rows(base) == 1

    def test_already_adds_one(self, client: TestClient, base: Path, popen_calls: list[list[str]]) -> None:
        seed_job(base, stage="prep_in_progress")
        r = _post(client, "research", next="decide", n="2")
        assert _loc(r) == "/decide/?n=3"
        assert popen_calls == []

    def test_a_lost_claim_race_adds_one(
        self, client: TestClient, base: Path, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seed_job(base, stage="scored")
        monkeypatch.setattr(actions, "claim_prep_slot", lambda *_a, **_k: "invalid_stage")
        r = _post(client, "research", next="decide", n="2")
        assert _loc(r) == "/decide/?n=3"
        assert popen_calls == []

    def test_a_job_that_moved_is_moved_and_adds_one(self, client: TestClient, base: Path) -> None:
        seed_job(base, stage="applied")
        r = _post(client, "later", next="decide", n="1")
        assert _loc(r) == "/decide/?n=2&action_error=moved"
        assert "stale" not in _loc(r)
        assert _stage(base) == "applied"

    def test_a_refused_later_changes_nothing_and_the_deck_says_so(self, client: TestClient, base: Path) -> None:
        """Later on a job that has already been applied to is refused: no stage change, no audit row."""
        seed_job(base, stage="applied")
        seed_job(base, fingerprint="nxt", stage="scored", title="Dock Lead")
        audit_before = _q(base, "SELECT COUNT(*) FROM audit_log")[0][0]
        r = _post(client, "later", next="decide", n="1")
        assert (r.status_code, _loc(r)) == (303, "/decide/?n=2&action_error=moved")
        assert _stage(base) == "applied" and _stage(base, "nxt") == "scored"
        assert _q(base, "SELECT COUNT(*) FROM audit_log")[0][0] == audit_before
        deck = client.get(_loc(r))
        assert deck.status_code == 200
        assert "That job had changed, so findajob moved on to the next one." in deck.text
        assert "Here&#39;s where it is now" not in deck.text and "Here's where it is now" not in deck.text
        assert "waitlisted" not in deck.text

    def test_a_running_prep_is_moved_and_adds_one(self, client: TestClient, base: Path) -> None:
        job_id = seed_job(base, stage="scored")
        _seed_task(base, job_id, kind="prep")
        r = _post(client, "later", next="decide", n="0")
        assert _loc(r) == "/decide/?n=1&action_error=moved"
        assert "prep_running" not in _loc(r)
        assert _stage(base) == "scored"

    @pytest.mark.parametrize(
        ("route", "stage", "running_prep", "data"),
        [
            ("research", "scored", True, {}),  # a prep task is running: the deck moves on
            ("pass", "applied", False, {"reason": "Not relevant"}),  # outside REJECT_FROM
            ("pass", "scored", True, {"reason": "Not relevant"}),
        ],
    )
    def test_a_refusal_that_moves_on_adds_one(
        self,
        client: TestClient,
        base: Path,
        popen_calls: list[list[str]],
        route: str,
        stage: str,
        running_prep: bool,
        data: dict[str, str],
    ) -> None:
        job_id = seed_job(base, stage=stage)
        if running_prep:
            _seed_task(base, job_id, kind="prep")
        if route == "pass" and not running_prep:
            assert stage not in actions.REJECT_FROM  # the case is a stage the action refuses
        r = _post(client, route, next="decide", n="2", **data)
        loc = _loc(r)
        assert (r.status_code, loc) == (303, "/decide/?n=3&action_error=moved")
        assert "stale" not in loc and "prep_running" not in loc
        assert _stage(base) == stage and popen_calls == [] and _feedback_rows(base) == 0

    def test_a_queued_job_adds_one_and_says_queued(
        self, client: TestClient, base: Path, popen_calls: list[list[str]], wakes: list[None]
    ) -> None:
        seed_job(base, stage="scored")
        for i in range(actions.MAX_CONCURRENT_PREPS):
            seed_job(base, fingerprint=f"busy{i}", stage="prep_in_progress")
        r = _post(client, "research", next="decide", n="2", skip="aa11")
        assert _loc(r) == "/decide/?n=3&skip=aa11&done=queued"
        assert _stage(base) == "scored" and popen_calls == []
        assert _queue(base) == [("id-fp", "research", None)] and len(wakes) == 1

    def test_a_job_already_in_line_says_queued_again(self, client: TestClient, base: Path) -> None:
        _enqueue(base, seed_job(base, stage="scored"), "research")
        assert _loc(_post(client, "research", next="decide", n="2")) == "/decide/?n=3&done=queued"

    def test_a_held_job_adds_one_with_no_notice(
        self, client: TestClient, base: Path, popen_calls: list[list[str]]
    ) -> None:
        """It does not start by itself, so the deck must not say that it does."""
        _enqueue(base, seed_job(base, stage="scored"), "research", hold="budget")
        assert _loc(_post(client, "research", next="decide", n="2")) == "/decide/?n=3"
        assert _queue(base) == [("id-fp", "research", "budget")] and popen_calls == []

    def test_spend_ceiling_keeps_n(
        self, client: TestClient, base: Path, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seed_job(base, stage="scored")
        _spend_refuses(monkeypatch)
        r = _post(client, "research", next="decide", n="2")
        assert _loc(r) == "/decide/?n=2&action_error=spend_ceiling"
        assert _stage(base) == "scored" and popen_calls == []

    def test_free_mode_refusal_keeps_n(
        self, client: TestClient, base: Path, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seed_job(base, stage="scored")
        _free_refuses(monkeypatch)
        r = _post(client, "research", next="decide", n="2")
        assert _loc(r) == "/decide/?n=2&action_error=free_prep"
        assert _stage(base) == "scored" and popen_calls == []

    def test_hide_keeps_n_and_says_hidden(
        self, client: TestClient, base: Path, hide_calls: list[tuple[str, str]]
    ) -> None:
        seed_job(base, stage="scored")
        r = _post(client, "hide-like-this", choice="title", pattern=r"\bdock\b", next="decide", n="2", skip="aa11")
        assert (r.status_code, _loc(r)) == (303, "/decide/?n=2&skip=aa11&done=hidden")
        assert hide_calls == [("title", r"\bdock\b")]
        assert _stage(base) == "scored"

    @pytest.mark.parametrize(
        ("data", "code"),
        [
            ({"choice": "title", "pattern": "  "}, "hide_empty"),
            ({"choice": "describe", "sentence": "   "}, "hide_empty"),
            ({"choice": "title", "pattern": "("}, "hide_pattern"),
            ({"choice": "other"}, "hide_failed"),
        ],
    )
    def test_every_hide_refusal_keeps_n(self, client: TestClient, base: Path, data: dict[str, str], code: str) -> None:
        seed_job(base, stage="scored")
        r = _post(client, "hide-like-this", next="decide", n="2", **data)
        assert _loc(r) == f"/decide/?n=2&action_error={code}"

    def test_a_hide_write_failure_keeps_n_and_never_quotes_the_error(
        self, client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(*_a: object, **_kw: object) -> typing.NoReturn:
            raise config_loader.ConfigError("secret-path-xyz is read-only")

        monkeypatch.setattr(config_loader, "add_prefilter_title_pattern", boom)
        seed_job(base, stage="scored")
        r = _post(client, "hide-like-this", choice="title", pattern=r"\bdock\b", next="decide", n="2")
        assert _loc(r) == "/decide/?n=2&action_error=hide_failed"
        assert "secret-path-xyz" not in _loc(r)

    def test_a_hide_with_no_section_keeps_n(self, client: TestClient, base: Path, tmp_path: Path) -> None:
        profile = tmp_path / "candidate_context" / "profile.md"
        profile.parent.mkdir(exist_ok=True)
        profile.write_text("## Target Role(s)\nOperations\n")
        seed_job(base, stage="scored")
        r = _post(client, "hide-like-this", choice="describe", sentence="Night shifts", next="decide", n="2")
        assert _loc(r) == "/decide/?n=2&action_error=hide_no_section"

    @pytest.mark.parametrize("bad", ["9999", "x", "-1", "1.5", " 3", "3\n", ""])
    def test_a_bad_n_is_dropped(self, client: TestClient, base: Path, bad: str) -> None:
        seed_job(base, stage="scored")
        r = _post(client, "later", next="decide", n=bad)
        assert _loc(r) == "/decide/"

    def test_n_stays_in_range(self, client: TestClient, base: Path) -> None:
        seed_job(base, stage="scored")
        assert _loc(_post(client, "later", next="decide", n="999")) == "/decide/?n=1000"
        seed_job(base, fingerprint="fp2", stage="scored")
        assert _loc(_post(client, "later", fp="fp2", next="decide", n="1000")) == "/decide/"
        seed_job(base, fingerprint="fp3", stage="scored")
        r = _post(client, "hide-like-this", fp="fp3", choice="other", next="decide", n="1000")
        assert _loc(r) == "/decide/?n=1000&action_error=hide_failed"

    @pytest.mark.parametrize("bad", ["../evil", "a b", "a/b", "a&n=9", "", "x" * 65, "ok\n", "é"])
    def test_a_bad_skip_is_dropped(self, client: TestClient, base: Path, bad: str) -> None:
        seed_job(base, stage="scored")
        r = _post(client, "later", next="decide", n="0", skip=bad)
        assert _loc(r) == "/decide/?n=1"

    def test_good_and_bad_skips_are_filtered_one_by_one(self, client: TestClient, base: Path) -> None:
        seed_job(base, stage="scored")
        r = client.post(
            "/jobs/fp/later", data={"next": "decide", "n": "0", "skip": ["aa11", "../evil", "B_b-2", "x" * 64]}
        )
        assert _query(_loc(r))["skip"] == ["aa11", "B_b-2", "x" * 64]

    def test_more_than_200_skips_are_cut_to_200(self, client: TestClient, base: Path) -> None:
        seed_job(base, stage="scored")
        skips = [f"s{i}" for i in range(250)]
        r = client.post("/jobs/fp/later", data={"next": "decide", "n": "0", "skip": skips})
        assert _query(_loc(r))["skip"] == skips[-200:]

    @pytest.mark.parametrize(
        "value", ["https://evil.example/", "/decide/", "//evil.example", "job", "", "DECIDE", "decide "]
    )
    def test_any_other_next_is_the_job_page(self, client: TestClient, base: Path, value: str) -> None:
        seed_job(base, stage="scored")
        r = _post(client, "later", next=value, n="3", skip="aa11")
        assert (r.status_code, _loc(r)) == (303, BACK)

    @pytest.mark.parametrize("route", ["research", "later", "pass", "hide-like-this"])
    def test_the_location_never_leaves_the_app(self, client: TestClient, base: Path, route: str) -> None:
        seed_job(base, stage="scored")
        r = _post(
            client,
            route,
            next="decide",
            n="https://evil.example",
            skip="https://evil.example",
            choice="title",
            pattern="x",
            reason="r",
        )
        loc = _loc(r)
        assert loc == "/decide/" or loc.startswith(("/decide/?", "/jobs/"))
        assert "evil" not in loc

    @pytest.mark.parametrize("route", ["research", "later", "pass", "hide-like-this"])
    def test_an_unknown_fingerprint_is_404(self, client: TestClient, route: str) -> None:
        r = _post(client, route, fp="nope", next="decide", n="1", choice="title", pattern="x")
        assert r.status_code == 404

    def test_the_decide_answer_has_no_anchor_and_no_notice_for_a_plain_success(
        self, client: TestClient, base: Path
    ) -> None:
        seed_job(base, stage="scored")
        r = _post(client, "later", next="decide", n="0")
        assert "#" not in _loc(r) and "action_error" not in _loc(r) and "done" not in _loc(r)


def test_return_to_helpers() -> None:
    from findajob.web import return_to

    assert return_to.DECIDE == "decide"
    assert return_to.wants_decide("decide") is True
    assert not any(return_to.wants_decide(v) for v in (None, "", "job", "Decide", "decide ", "/decide/"))
    assert return_to.decide_url(n=None, skip=[]) == "/decide/"
    assert return_to.decide_url(n=0, skip=[]) == "/decide/?n=0"
    assert return_to.decide_url(n=3, skip=["a", "b"], done="hidden") == "/decide/?n=3&skip=a&skip=b&done=hidden"
    assert return_to.decide_url(n=3, skip=[], error="moved") == "/decide/?n=3&action_error=moved"
    assert return_to.decide_url(n=1001, skip=["../x"]) == "/decide/"
    assert return_to.decide_url(n=-1, skip=[]) == "/decide/"


# ── a job that waits to be prepped (#1523) ─────────────────────────────────────

TAKE_OUT = "Take out of the queue"
STALE = "This job changed since the page loaded. Here's where it is now."
OVER_BUDGET = "Your monthly budget is used up, so this job is waiting. You can start it when there is budget again."
BUDGET_BACK = "This job is waiting because your monthly budget ran out. There is budget again, so you can start it now."
NO_CREDIT = "Your OpenRouter credit is used up, so this job is waiting. You can start it when you have added credit."
CREDIT_ENDED = (
    "This job is waiting because your OpenRouter credit ran out. If you have added credit, you can start it now."
)
KEEPS_DRAFTS = "Your current drafts stay until it starts. Then findajob deletes them and writes new ones."
KEEPS_RESEARCH = "Your current research stays until it starts. Then findajob deletes it and does new research."
KEEPS_UNTIL_READY = "Your current research stays until the new research is ready."
NEEDS_POSTING = "This needs the job description, and the saved one is missing or too short."


@pytest.fixture()
def block(monkeypatch: pytest.MonkeyPatch) -> dict[str, typing.Any]:
    """``waiting_block`` faked: ``block["now"]`` is its answer and ``block["calls"]`` counts it."""
    state: dict[str, typing.Any] = {"now": None, "calls": 0}

    def _fake(db: sqlite3.Connection) -> object:
        assert not db.in_transaction
        state["calls"] += 1
        return state["now"]

    monkeypatch.setattr(actions, "waiting_block", _fake)
    return state


def _pill(html: str) -> str:
    found = re.search(r'<span class="pill[^"]*">([^<]*)</span>', html)
    assert found
    return found.group(1)


@pytest.mark.parametrize(
    ("ahead", "line"),
    [(0, "Queued: starts next."), (1, "Queued: starts after 1 other."), (3, "Queued: starts after 3 others.")],
)
def test_a_job_in_line_shows_its_place_and_asks_no_block(
    client: TestClient, base: Path, block: dict[str, typing.Any], ahead: int, line: str
) -> None:
    _enqueue(base, seed_job(base, fingerprint="held"), "research", hold="budget")
    for i in range(ahead):
        _enqueue(base, seed_job(base, fingerprint=f"a{i}"), "research")
    _enqueue(base, seed_job(base), "research")
    html = _page(client)
    assert _pill(html) == "Queued" and line in visible_text(_actions_block(html))
    assert _form_button(html, "leave-queue", TAKE_OUT)
    assert "/jobs/start-waiting" not in html
    assert block["calls"] == 0


@pytest.mark.parametrize(
    ("now", "hold", "line", "start"),
    [
        ("budget", "budget", OVER_BUDGET, False),
        ("budget", "credit", OVER_BUDGET, False),
        ("credit", "budget", NO_CREDIT, False),
        (None, "budget", BUDGET_BACK, True),
        (None, "credit", CREDIT_ENDED, True),
    ],
)
def test_a_held_job_says_why_and_offers_the_start_only_when_nothing_blocks(
    client: TestClient, base: Path, block: dict[str, typing.Any], now: str | None, hold: str, line: str, start: bool
) -> None:
    block["now"] = now
    _enqueue(base, seed_job(base), "research", hold=hold)
    html = _page(client)
    text = visible_text(_actions_block(html))
    assert _pill(html) == "Waiting" and line in text
    assert ("Start the waiting job" in text) == start == ('action="/jobs/start-waiting"' in html)
    assert ("See spending" in text) == (now == "budget")
    assert _form_button(html, "leave-queue", TAKE_OUT)
    assert block["calls"] == 1


def test_the_start_button_counts_every_held_job_and_names_this_one(
    client: TestClient, base: Path, block: dict[str, typing.Any]
) -> None:
    _enqueue(base, seed_job(base, fingerprint="line"), "research")
    _enqueue(base, seed_job(base, fingerprint="other"), "research", hold="credit")
    _enqueue(base, seed_job(base), "research", hold="budget")
    assert re.search(
        r'<form[^>]*action="/jobs/start-waiting"[^>]*><input type="hidden" name="job" value="fp">'
        r"<button[^>]*>Start all 2 waiting jobs</button>",
        _page(client),
    )


def test_a_budget_refusal_on_a_held_job_shows_one_spending_button(
    client: TestClient, base: Path, block: dict[str, typing.Any]
) -> None:
    block["now"] = "budget"
    _enqueue(base, seed_job(base), "research", hold="budget")
    html = _page(client, "?action_error=spend_ceiling")
    assert visible_text(_actions_block(html)).count("See spending") == 1


def test_an_unqueued_job_asks_no_block_while_others_are_held(
    client: TestClient, base: Path, block: dict[str, typing.Any]
) -> None:
    _enqueue(base, seed_job(base, fingerprint="other"), "research", hold="budget")
    seed_job(base)
    html = _page(client)
    assert _pill(html) == "New" and TAKE_OUT not in html and block["calls"] == 0


@pytest.mark.parametrize("hold", [None, "budget"], ids=["in-line", "held"])
def test_a_waiting_redo_says_what_happens_to_what_the_job_has(
    client: TestClient, base: Path, block: dict[str, typing.Any], hold: str | None
) -> None:
    drafts = make_folder(base, "drafts", {"Pat Doe Resume - Lakeside.md": "R", "Pat Doe Briefing - Lakeside.md": "B"})
    research = make_folder(base, "research", {"Pat Doe Briefing - Lakeside.md": "B"})
    for fp, stage, folder, action, agreed, synthetic in (
        ("d", "materials_drafted", drafts, "redo", "all", 0),
        ("r", "briefing_ready", research, "redo", "research", 0),
        ("o", "briefing_ready", research, "redo", "all", 1),
        ("w", "briefing_ready", research, "write", None, 0),
    ):
        job_id = seed_job(base, fingerprint=fp, stage=stage, prep_folder_path=str(folder), synthetic=synthetic)
        _enqueue(base, job_id, action, hold=hold, agreed=agreed)
    said = {}
    for fp in ("d", "r", "o", "w"):
        text = visible_text(_actions_block(_page(client, fp=fp)))
        said[fp] = [s for s in (KEEPS_DRAFTS, KEEPS_RESEARCH, KEEPS_UNTIL_READY) if s in text]
    # Without drafts a real job's Redo deletes nothing (#1584); an outreach job's still deletes the folder.
    assert said == {"d": [KEEPS_DRAFTS], "r": [KEEPS_UNTIL_READY], "o": [KEEPS_RESEARCH], "w": []}


@pytest.mark.parametrize(
    ("stage", "action", "gone", "kept"),
    [
        ("scored", "research", ["research"], ["later"]),
        ("manual_review", "research", ["research"], ["keep", "later"]),
        ("briefing_ready", "write", ["write"], ["applied", "later"]),
        ("materials_drafted", "redo", ["redo-drafts"], ["applied", "later"]),
        ("waitlisted", "bring_back", ["bring-back", "bring-back-research"], []),
    ],
)
def test_a_queued_page_drops_only_the_routes_that_start_prep(
    client: TestClient, base: Path, stage: str, action: str, gone: list[str], kept: list[str]
) -> None:
    _enqueue(base, seed_job(base, stage=stage), action)
    html = _page(client)
    posts = {a.split("?")[0].rsplit("/", 1)[1] for a in re.findall(r'<form[^>]*action="(/jobs/fp/[^"]*)"', html)}
    assert not posts & set(gone), posts
    assert {"leave-queue", "pass", *kept} <= posts, posts


@pytest.mark.parametrize("kind", ["prep", "prep_phase_b"])
def test_the_daily_limit_follows_the_place_while_it_holds_the_job(
    client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    asked: list[str] = []

    def _refuse(asked_kind: str, **_kw: object) -> str:
        asked.append(asked_kind)
        return "The free limit is used up."

    monkeypatch.setattr("findajob.web.routes.materials.launch_refusal", _refuse)
    monkeypatch.setattr(free_mode, "active_pause", lambda *_a, **_k: None)
    write = kind == "prep_phase_b"
    _enqueue(base, seed_job(base, stage="briefing_ready" if write else "scored"), "write" if write else "research")
    assert "The free limit" not in _page(client) and asked == []

    monkeypatch.setattr(free_mode, "active_pause", lambda *_a, **_k: object())
    assert "Queued: starts next. The free limit is used up." in visible_text(_actions_block(_page(client)))
    assert asked == [kind]

    monkeypatch.setattr("findajob.web.routes.materials.launch_refusal", lambda _k, **_kw: free_mode.D6_SENTENCE)
    assert free_mode.D6_SENTENCE not in _page(client)


def test_keep_on_a_queued_check_this_one_job_leaves_it_queued(client: TestClient, base: Path) -> None:
    _enqueue(base, seed_job(base, stage="manual_review"), "research")
    r = _post(client, "keep")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "scored" and _queue(base) == [("id-fp", "research", None)]


@pytest.mark.parametrize("hold", [None, "credit"], ids=["in-line", "held"])
def test_take_out_removes_the_row_wakes_the_worker_and_says_so(
    client: TestClient, base: Path, wakes: list[None], hold: str | None
) -> None:
    _enqueue(base, seed_job(base), "research", hold=hold)
    r = _post(client, "leave-queue")
    assert (r.status_code, r.headers["location"]) == (303, "/jobs/fp/?done=left_queue#actions")
    assert _queue(base) == [] and _stage(base) == "scored" and len(wakes) == 1
    html = _page(client, "?done=left_queue")
    assert "Taken out of the queue" in visible_text(_actions_block(html))
    assert _form_button(html, "research", "Research it")


def test_the_taken_out_notice_is_gone_once_the_job_is_queued_again(client: TestClient, base: Path) -> None:
    _enqueue(base, seed_job(base), "research")
    assert "Taken out of the queue" not in _page(client, "?done=left_queue")


def test_take_out_of_a_job_that_just_started_says_it_changed_and_the_run_goes_on(
    client: TestClient, base: Path, wakes: list[None]
) -> None:
    job_id = seed_job(base, stage="prep_in_progress")
    _seed_task(base, job_id)
    r = client.post("/jobs/fp/leave-queue?from=jobs&view=researching")
    assert r.headers["location"] == "/jobs/fp/?from=jobs&view=researching&action_error=stale#actions"
    assert _stage(base) == "prep_in_progress" and wakes == []
    assert [t["status"] for t in _q(base, "SELECT status FROM background_tasks")] == ["running"]
    assert STALE in visible_text(_page(client, "?action_error=stale"))


def test_take_out_with_a_locked_database_says_busy_and_keeps_the_row(
    client: TestClient, base: Path, wakes: list[None], monkeypatch: pytest.MonkeyPatch
) -> None:
    _enqueue(base, seed_job(base), "research")
    monkeypatch.setattr(actions, "request_leave_prep_queue", lambda db, fp: actions.ActionResult("busy"))
    r = _post(client, "leave-queue")
    assert r.headers["location"] == "/jobs/fp/?action_error=save_busy#actions"
    assert _queue(base) == [("id-fp", "research", None)] and wakes == []
    text = visible_text(_page(client, "?action_error=save_busy"))
    assert "findajob is busy right now. Try again in a minute." in text


def test_take_out_of_an_unknown_job_is_404(client: TestClient) -> None:
    assert _post(client, "leave-queue", fp="nope").status_code == 404


def test_the_page_says_when_prep_has_no_posting_to_work_from(client: TestClient, base: Path) -> None:
    seed_job(base, raw_jd_text=None)
    seed_job(base, fingerprint="good")
    seed_job(base, fingerprint="arch", raw_jd_text=None, archived_at="2026-03-11T10:00:00+00:00")
    assert NEEDS_POSTING in visible_text(_actions_block(_page(client)))
    assert NEEDS_POSTING not in _page(client, fp="good") and NEEDS_POSTING not in _page(client, fp="arch")
    # The refused Redo says the same in its own words, so the page says it once.
    assert NEEDS_POSTING not in _page(client, "?action_error=redo_no_posting")


def test_with_drafts_ready_the_posting_note_waits_for_a_redo(
    client: TestClient, base: Path, block: dict[str, typing.Any]
) -> None:
    for fp in ("plain", "queued", "failed", "ran"):
        seed_job(base, fingerprint=fp, stage="materials_drafted", raw_jd_text=None)
    _enqueue(base, "id-queued", "redo")
    _seed_task(base, "id-failed", status="failed")
    _seed_task(base, "id-ran", status="succeeded")
    shown = {fp for fp in ("plain", "queued", "failed", "ran") if NEEDS_POSTING in _page(client, fp=fp)}
    assert shown == {"queued", "failed"}


def test_check_this_one_says_once_that_the_posting_is_short(client: TestClient, base: Path) -> None:
    seed_job(base, stage="manual_review", raw_jd_text=None)
    html = _page(client)
    assert job_actions.LINE_TOO_SHORT in html and NEEDS_POSTING not in html
