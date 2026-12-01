"""The job page's action routes (#1401, Task 6).

One plain form post per action, each answering 303 to the job page with an optional
``?done=`` or ``?action_error=`` and an ``#actions`` anchor. The routes add no gate of
their own: every refusal below comes out of a ``findajob.actions.request_*`` function.
``undo-applied`` is the one HTMX route. ``subprocess.Popen`` is faked everywhere.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions
from findajob.spend_ceiling import LaunchGateRefusal
from tests.job_page_seed import add_stage, make_base, make_folder, seed_job
from tests.plain_copy import assert_plain


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    return make_base(tmp_path, monkeypatch)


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
    monkeypatch.setattr("findajob.llm.free_mode.launch_refusal", lambda _kind, **_kw: "The free limit is used up.")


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
