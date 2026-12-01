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

from findajob import actions, config_loader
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


# ── the prep-launching routes ──────────────────────────────────────────────────


def test_research_starts_phase_a(client: TestClient, base: Path, popen_calls: list[list[str]]) -> None:
    seed_job(base, stage="scored")
    r = _post(client, "research")
    assert (r.status_code, r.headers["location"]) == (303, BACK)
    assert _stage(base) == "prep_in_progress"
    assert len(popen_calls) == 1 and "--phase=a" in popen_calls[0]
    assert "job_page_prep_dispatched" in _events(base)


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
    seed_job(base, stage="applied")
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
    "interview",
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
        ("interview", "applied"),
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
    seed_job(base, stage="applied")
    _free_refuses(monkeypatch)
    r = _post(client, "interview")
    assert r.headers["location"] == "/jobs/fp/?action_error=free_interview#actions"
    assert _stage(base) == "interview" and popen_calls == []


@pytest.mark.parametrize("route", ["research", "write", "redo-drafts", "bring-back-research"])
def test_queue_full(client: TestClient, base: Path, popen_calls: list[list[str]], route: str) -> None:
    stage = {"research": "scored", "write": "briefing_ready", "redo-drafts": "materials_drafted"}.get(
        route, "waitlisted"
    )
    seed_job(base, stage=stage)
    for i in range(actions.MAX_CONCURRENT_PREPS):
        seed_job(base, fingerprint=f"busy{i}", stage="prep_in_progress")
    r = _post(client, route)
    assert r.headers["location"] == "/jobs/fp/?action_error=queue_full#actions"
    assert _stage(base) == stage and popen_calls == []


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
        rf'<form[^>]*method="post"[^>]*action="/jobs/{re.escape(fp)}/{re.escape(route)}"[^>]*>'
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
    assert '<details class="menu">' in block and "Pass ▾" in block
    chip_forms = re.findall(
        r'<form[^>]*action="/jobs/fp/pass"[^>]*>\s*<input type="hidden" name="reason" value="([^"]*)">', block
    )
    assert chip_forms[0] == "Not relevant"
    assert {"Skills Mismatch", "Other"} <= set(chip_forms)
    # No form that passes with no reason chosen.
    assert len(re.findall(r'action="/jobs/fp/pass"', block)) == len(chip_forms)


def test_change_reason_marks_the_current_reason(client: TestClient, base: Path) -> None:
    seed_job(base, stage="rejected", reject_reason="Skills Mismatch")
    block = _actions_block(_page(client))
    assert "Change reason" in block
    on = re.findall(r'<button class="chip on"[^>]*>([^<]*)</button>', block)
    assert [t.strip() for t in on] == ["Skills Mismatch"]
    assert 'action="/jobs/fp/pass-reason"' in block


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
    assert html.count('action="/jobs/fp/redo-drafts"') == 1


def test_undo_pass_is_a_confirm_sheet(client: TestClient, base: Path) -> None:
    seed_job(base, stage="rejected", reject_reason="Other")
    html = _page(client)
    assert 'data-sheet="undo-pass"' in html
    sheet = html[html.index('<dialog class="sheet" id="undo-pass"') :]
    sheet = sheet[: sheet.index("</dialog>")]
    assert "findajob will forget why you passed. Undo?" in sheet
    assert _form_button(sheet, "undo-pass", "Undo pass") and "Cancel" in sheet
    assert html.count('action="/jobs/fp/undo-pass"') == 1


def test_different_job_sheet_searches_into_the_form(client: TestClient, base: Path) -> None:
    seed_job(base, stage="not_selected")
    html = _page(client)
    assert 'data-sheet="different-job"' in html
    sheet = html[html.index('<dialog class="sheet" id="different-job"') :]
    sheet = sheet[: sheet.index("</dialog>")]
    form = sheet[sheet.index('<form method="post"') :]
    assert 'action="/jobs/fp/different-job"' in form
    assert 'hx-get="/jobs/fp/other-jobs"' in form and 'name="q"' in form
    assert "Search your jobs" in form and "Move it" in form
    assert "hx-push-url" not in html


def test_the_hide_sheet_offers_the_matched_words_and_the_advanced_pattern(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored", title="Senior Operations Coordinator")
    html = _page(client)
    assert 'data-sheet="hide-like-this"' in html and "Hide jobs like this…" in html
    sheet = html[html.index('<dialog class="sheet" id="hide-like-this"') :]
    sheet = sheet[: sheet.index("</dialog>")]
    assert "Hide titles like 'operations coordinator'" in sheet
    assert "Describe what to avoid" in sheet
    assert "<details><summary>Advanced</summary>" in sheet
    advanced = sheet[sheet.index("<details>") : sheet.index("</details>")]
    assert r"\boperations\s+coordinator\b" in advanced
    assert "regex" not in visible_text(sheet).lower()
    assert 'action="/jobs/fp/hide-like-this"' in sheet
    assert_plain(html)


def test_the_hide_sheet_skips_the_title_choice_when_no_words_are_left(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored", title="Senior")
    html = _page(client)
    assert "Hide titles like" not in html and "Describe what to avoid" in html


def test_a_job_that_cannot_be_hidden_has_no_hide_sheet(client: TestClient, base: Path) -> None:
    seed_job(base, stage="applied")
    assert "Hide jobs like this" not in _page(client)


# ── notices ────────────────────────────────────────────────────────────────────


def test_an_error_code_shows_its_sentence_in_a_status_card(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored")
    block = _actions_block(_page(client, "?action_error=queue_full"))
    assert re.search(r'role="status"[^>]*>[^<]*findajob is already working on other jobs\.', block)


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
    assert {"stale", "prep_running", "queue_full", "spend_ceiling", "undo_expired", "pick_job"} <= codes
    assert {"missing_target", "free_prep", "free_drafts", "free_interview"} <= codes
    for code in sorted(codes):
        assert jobs_routes._action_notice(code), f"no sentence for {code!r}"
    for code in ("hide_empty", "hide_pattern", "hide_failed"):
        assert jobs_routes._action_notice(code), code
    assert jobs_routes._action_notice("<b>x</b>") == ""


def test_a_free_refusal_without_a_free_code_is_an_error_not_an_assert() -> None:
    with pytest.raises(RuntimeError):
        jobs_routes._error_code(actions.ActionResult("free_refused"))


# ── the toast ──────────────────────────────────────────────────────────────────


def test_marked_as_applied_toast_with_undo_inside_the_window(client: TestClient, base: Path) -> None:
    _applied_just_now(base)
    html = _page(client, "?done=applied")
    assert "Marked as applied" in html
    assert 'hx-post="/jobs/fp/undo-applied"' in html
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
    assert 'hx-post="/jobs/fp/undo-applied"' in html


def test_the_page_script_strips_done_from_the_address_bar(client: TestClient) -> None:
    js = client.get("/static/job_page.js").text
    assert "history.replaceState" in js and "'done'" in js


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
