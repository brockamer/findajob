"""The job page's action model: buttons per state, interrupted prep, set aside, notices (#1401)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from findajob import actions, classification
from findajob.web import job_actions as ja
from tests.job_page_seed import add_stage, make_base, seed_job
from tests.plain_copy import plain_copy_problems

REASONS = ("Skills Mismatch", "Not relevant", "Geography", "Not a good fit", "Other")


def _panel(stage: str, **kw: Any) -> ja.ActionPanel:
    args: dict[str, Any] = {
        "stage": stage,
        "synthetic": False,
        "dupe": False,
        "has_briefing": False,
        "interrupted": None,
        "set_aside": False,
        "prep_running": False,
        "reasons": REASONS,
    }
    args.update(kw)
    return ja.build_panel(**args)


def _buttons(panel: ja.ActionPanel) -> list[tuple[str, str]]:
    return [(b.label, b.route) for b in panel.buttons]


# ── one panel per state ────────────────────────────────────────────────────────

PASS = ("Pass ▾", "pass")
LATER = ("Later", "later")
APPLIED = ("I applied", "applied")

# (stage, build_panel kwargs, buttons in order, hide sheet, different-job sheet)
STATE_PANELS: list[tuple[str, dict[str, Any], list[tuple[str, str]], bool, bool]] = [
    ("scored", {}, [("Research it", "research"), LATER, PASS], True, False),
    ("briefing_ready", {}, [("Write my application", "write"), APPLIED, LATER, PASS], True, False),
    ("scored", {"has_briefing": True}, [("Write my application", "write"), APPLIED, LATER, PASS], True, False),
    (
        "materials_drafted",
        {},
        [APPLIED, ("Redo my drafts…", "redo-drafts"), LATER, PASS],
        True,
        False,
    ),
    (
        "manual_review",
        {},
        [("Looks fine — keep it", "keep"), ("Research it", "research"), PASS],
        True,
        False,
    ),
    (
        "waitlisted",
        {},
        [("Bring back", "bring-back"), ("Bring back and research", "bring-back-research"), PASS],
        True,
        False,
    ),
    ("withdrawn_fallback", {}, [("Back in play", "back-in-play"), PASS], False, False),
    (
        "applied",
        {},
        [
            ("Interview scheduled", "interview"),
            ("Got an offer", "offer"),
            ("They passed", "they-passed"),
            ("I withdrew", "withdrew"),
            ("I withdrew — keep as a backup", "withdrew-backup"),
        ],
        False,
        False,
    ),
    (
        "response_received",
        {},
        [
            ("Interview scheduled", "interview"),
            ("Got an offer", "offer"),
            ("I withdrew", "withdrew"),
            ("I withdrew — keep as a backup", "withdrew-backup"),
        ],
        False,
        False,
    ),
    (
        "interview",
        {},
        [
            ("Interview scheduled", "interview"),
            ("Got an offer", "offer"),
            ("They passed", "they-passed"),
            ("I withdrew", "withdrew"),
            ("I withdrew — keep as a backup", "withdrew-backup"),
            ("Undo interview", "undo-interview"),
        ],
        False,
        False,
    ),
    (
        "offer",
        {},
        [
            ("Interview scheduled", "interview"),
            ("They passed", "they-passed"),
            ("I withdrew", "withdrew"),
            ("I withdrew — keep as a backup", "withdrew-backup"),
        ],
        False,
        False,
    ),
    ("rejected", {}, [("Undo pass", "undo-pass")], True, False),
    ("rejected", {"set_aside": True}, [("Bring it back", "undo-pass")], False, False),
    ("not_selected", {}, [("Undo — they didn't pass", "undo-they-passed")], False, True),
    (
        "withdrawn",
        {},
        [("Undo withdraw", "undo-withdrew"), ("Keep as a backup", "keep-as-backup")],
        False,
        False,
    ),
]


@pytest.mark.parametrize(("stage", "kw", "buttons", "hide", "different"), STATE_PANELS)
def test_the_panel_for_each_state(stage, kw, buttons, hide, different):
    panel = _panel(stage, **kw)
    assert _buttons(panel) == buttons
    assert panel.hide_like_this is hide
    assert panel.different_job is different


@pytest.mark.parametrize(
    ("stage", "kw"),
    [
        ("discovered", {}),
        ("enriched", {}),
        ("prep_in_progress", {}),
        ("rejected", {"dupe": True}),
        ("rejected", {"dupe": True, "set_aside": True}),
        ("scored", {"dupe": True}),
        ("something_else", {}),
    ],
)
def test_these_states_get_an_empty_panel(stage, kw):
    panel = _panel(stage, **kw)
    assert panel.empty
    assert panel.buttons == [] and panel.pass_reasons == () and panel.change_reasons == ()
    assert panel.heading is None and panel.line is None
    assert not panel.hide_like_this and not panel.different_job


def test_every_stage_has_a_panel_decision():
    from findajob.web.job_story import STAGES

    for stage in STAGES:
        _panel(stage)  # never raises


def test_pass_reasons_ride_with_the_pass_button_only():
    chips = ("Not relevant", "Skills Mismatch", "Geography", "Not a good fit", "Other")
    for stage in ("scored", "briefing_ready", "materials_drafted", "manual_review", "waitlisted", "withdrawn_fallback"):
        panel = _panel(stage)
        assert panel.pass_reasons == chips
        assert PASS in _buttons(panel)
    for stage in ("applied", "interview", "offer", "rejected", "not_selected", "withdrawn"):
        panel = _panel(stage)
        assert panel.pass_reasons == ()
        assert PASS not in _buttons(panel)


def test_set_aside_has_one_button_and_nothing_else():
    panel = _panel("rejected", set_aside=True)
    assert _buttons(panel) == [("Bring it back", "undo-pass")]
    assert panel.buttons[0].sheet is None and panel.buttons[0].confirm is None
    assert not panel.change_reasons and panel.current_reason == ""


def test_a_user_pass_asks_before_it_forgets_why():
    panel = _panel("rejected", current_reason="Geography")
    (undo,) = panel.buttons
    assert undo.confirm == "findajob will forget why you passed. Undo?"
    assert undo.sheet == ja.SHEET_UNDO_PASS
    assert panel.change_route == "pass-reason"
    assert panel.current_reason == "Geography"
    assert panel.change_reasons == ja.pass_reason_chips(REASONS)


def test_they_passed_changes_its_reason_at_its_own_route_and_offers_the_other_job_sheet():
    panel = _panel("not_selected", current_reason="Company passed")
    assert panel.change_route == "they-passed-reason"
    assert panel.current_reason == "Company passed"
    assert panel.different_job and not panel.hide_like_this


def test_redo_drafts_asks_first():
    redo = next(b for b in _panel("materials_drafted").buttons if b.route == "redo-drafts")
    assert redo.confirm == "findajob will delete these drafts and write new ones. Redo them?"
    assert redo.sheet == ja.SHEET_REDO


def test_only_the_first_button_is_primary_and_no_two_routes_repeat():
    for stage, kw, _b, _h, _d in STATE_PANELS:
        panel = _panel(stage, **kw)
        routes = [b.route for b in panel.buttons]
        assert len(routes) == len(set(routes))
        assert sum(b.kind == "primary" for b in panel.buttons) <= 1


# ── Q8: outreach jobs ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("stage", "kw"), [("briefing_ready", {}), ("materials_drafted", {}), ("scored", {"has_briefing": True})]
)
def test_an_outreach_job_says_i_sent_it(stage, kw):
    panel = _panel(stage, synthetic=True, **kw)
    assert ("I sent it", "applied") in _buttons(panel)
    assert "I applied" not in [b.label for b in panel.buttons]


def test_a_normal_job_never_says_i_sent_it():
    for stage in ("briefing_ready", "materials_drafted"):
        assert "I sent it" not in [b.label for b in _panel(stage).buttons]


def test_the_toast_follows_the_job_kind():
    assert ja.applied_toast(False) == "Marked as applied"
    assert ja.applied_toast(True) == "Marked as sent."


# ── Q10: Check this one ────────────────────────────────────────────────────────


def test_check_this_one_says_the_posting_is_short_only_when_it_is():
    short = _panel("manual_review", short_posting=True)
    assert short.heading == "Check this one"
    assert short.line == "The posting was too short to judge."
    long = _panel("manual_review", short_posting=False)
    assert long.heading == "Check this one"
    assert long.line is None


@pytest.mark.parametrize(
    ("text", "short"),
    [
        (None, True),
        ("", True),
        ("   \n ", True),
        ("x" * (classification.MIN_USABLE_JD_CHARS - 1), True),
        ("  " + "x" * (classification.MIN_USABLE_JD_CHARS - 1) + "  ", True),
        ("x" * classification.MIN_USABLE_JD_CHARS, False),
        ("Coordinate weekly deliveries across two warehouses.", False),
    ],
)
def test_is_short_posting(text, short):
    assert ja.is_short_posting(text) is short


def test_the_short_floor_is_the_scorers_own():
    just_under = "x" * (classification.MIN_USABLE_JD_CHARS - 1)
    at_floor = "x" * classification.MIN_USABLE_JD_CHARS
    assert classification.jd_is_usable(just_under) is False and ja.is_short_posting(just_under)
    assert classification.jd_is_usable(at_floor) is True and not ja.is_short_posting(at_floor)


def test_only_check_this_one_uses_the_short_line():
    for stage in ("scored", "briefing_ready", "waitlisted", "applied"):
        assert _panel(stage, short_posting=True).line is None


# ── prep running ───────────────────────────────────────────────────────────────


def test_no_button_that_moves_the_folder_while_prep_runs():
    for stage, has_briefing in (
        ("briefing_ready", False),
        ("scored", True),
        ("scored", False),
        ("materials_drafted", False),
    ):
        panel = _panel(stage, has_briefing=has_briefing, prep_running=True)
        assert not {b.route for b in panel.buttons} & {"research", "write", "applied", "later", "pass", "redo-drafts"}
        assert panel.pass_reasons == ()


def test_prep_running_drops_the_interrupted_line():
    panel = _panel("briefing_ready", interrupted="drafts", prep_running=True)
    assert panel.line is None and panel.buttons == []


def test_prep_running_leaves_a_manual_review_check_and_its_keep_button():
    panel = _panel("manual_review", prep_running=True)
    assert _buttons(panel) == [("Looks fine — keep it", "keep")]
    assert panel.heading == "Check this one"


def test_prep_in_progress_is_empty_even_when_not_flagged_as_running():
    assert _panel("prep_in_progress", prep_running=False).empty


# ── interrupted prep: the panel ────────────────────────────────────────────────


def test_interrupted_research_shows_its_line_and_the_research_button():
    panel = _panel("scored", interrupted="research")
    assert panel.line == "Research stopped before it finished."
    assert ("Research it", "research") in _buttons(panel)
    assert panel.buttons[0].kind == "primary"


@pytest.mark.parametrize(("stage", "kw"), [("briefing_ready", {}), ("scored", {"has_briefing": True})])
def test_interrupted_drafts_swaps_in_finish_my_drafts(stage, kw):
    panel = _panel(stage, interrupted="drafts", **kw)
    assert panel.line == "Your drafts stopped before they finished."
    assert _buttons(panel)[0] == ("Finish my drafts", "write")
    assert "Write my application" not in [b.label for b in panel.buttons]


def test_no_interruption_no_line_and_the_usual_button():
    assert _panel("briefing_ready").line is None
    assert _panel("scored").line is None
    assert _buttons(_panel("briefing_ready"))[0] == ("Write my application", "write")


def test_an_interruption_that_does_not_fit_the_state_is_ignored():
    assert _panel("scored", interrupted="drafts").line is None
    assert _panel("briefing_ready", interrupted="research").line is None
    assert _panel("applied", interrupted="drafts").line is None


# ── reasons: chips and Q11 ─────────────────────────────────────────────────────


def test_pass_reason_chips_put_not_relevant_first_in_any_case():
    assert ja.pass_reason_chips(["Geography", "NOT RELEVANT", "Other"]) == ("NOT RELEVANT", "Geography", "Other")
    assert ja.pass_reason_chips(["Geography", "Other"]) == ("Geography", "Other")
    assert ja.pass_reason_chips([]) == ()
    assert ja.pass_reason_chips(["A", "", "  ", "B"]) == ("A", "B")


def test_a_renamed_label_in_a_stored_reason_shows_as_the_new_label():
    assert ja.display_reason("Low Fit Score", REASONS) == "Not a good fit"
    panel = _panel("rejected", current_reason="Low Fit Score")
    assert panel.current_reason == "Not a good fit"
    assert "Not a good fit" in panel.change_reasons
    assert "Low Fit Score" not in panel.change_reasons
    assert _panel("not_selected", current_reason="Low Fit Score").current_reason == "Not a good fit"


def test_the_old_label_is_in_no_visible_word_of_the_panel():
    for stage in ("rejected", "not_selected"):
        panel = _panel(stage, current_reason="Low Fit Score")
        assert "Low Fit" not in _everything(panel)


def test_other_stored_reasons_show_as_written():
    assert ja.display_reason("Geography", REASONS) == "Geography"
    assert ja.display_reason(" Some old custom reason ", REASONS) == "Some old custom reason"
    assert ja.display_reason(None, REASONS) == ""
    assert ja.display_reason("", REASONS) == ""


def test_the_old_label_is_not_mapped_when_the_user_lists_it_themselves():
    reasons = (*REASONS, "Low Fit Score")
    assert ja.display_reason("Low Fit Score", reasons) == "Low Fit Score"


def test_the_old_label_is_not_mapped_when_the_new_label_is_not_listed():
    reasons = ("Geography", "Other")
    assert ja.display_reason("Low Fit Score", reasons) == "Low Fit Score"


# ── Q12 and the set-aside rule need a database ─────────────────────────────────


@pytest.fixture
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


def _db(base: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    return conn


def _task(
    base: Path,
    job_id: str,
    status: str,
    *,
    kind: str = "prep",
    started: str = "2026-03-12 15:00:00",
    finished: str | None = "2026-03-12 15:05:00",
) -> None:
    conn = _db(base)
    try:
        conn.execute(
            "INSERT INTO background_tasks (job_id, kind, started_at, finished_at, status) VALUES (?,?,?,?,?)",
            (job_id, kind, started, finished, status),
        )
        conn.commit()
    finally:
        conn.close()


def _interrupted(base: Path, job_id: str, stage: str, has_briefing: bool = False) -> str | None:
    conn = _db(base)
    try:
        return ja.interrupted_prep(conn, job_id, stage, has_briefing)
    finally:
        conn.close()


# stage_updated is stored as ISO "T" with an offset; the tasks use "YYYY-MM-DD HH:MM:SS".
EARLIER = "2026-03-12T14:00:00+00:00"


def test_phase_a_failed_at_scored_with_no_briefing_is_research(base):
    jid = seed_job(base, stage="scored", stage_updated=EARLIER)
    _task(base, jid, "failed")
    assert _interrupted(base, jid, "scored") == "research"


def test_phase_b_failed_at_briefing_ready_is_drafts(base):
    jid = seed_job(base, stage="briefing_ready", stage_updated=EARLIER)
    _task(base, jid, "failed", kind="prep_phase_b")
    assert _interrupted(base, jid, "briefing_ready", has_briefing=True) == "drafts"


def test_phase_b_paused_is_drafts(base):
    jid = seed_job(base, stage="briefing_ready", stage_updated=EARLIER)
    _task(base, jid, "paused", kind="prep_phase_b")
    assert _interrupted(base, jid, "briefing_ready", has_briefing=True) == "drafts"


def test_a_kept_briefing_at_scored_with_a_failed_task_is_drafts(base):
    jid = seed_job(base, stage="scored", stage_updated=EARLIER)
    _task(base, jid, "failed", kind="prep_phase_b")
    assert _interrupted(base, jid, "scored", has_briefing=True) == "drafts"


def test_phase_a_paused_is_research(base):
    jid = seed_job(base, stage="scored", stage_updated=EARLIER)
    _task(base, jid, "paused")
    assert _interrupted(base, jid, "scored") == "research"


@pytest.mark.parametrize("status", ["succeeded", "running"])
def test_a_succeeded_or_running_newest_task_is_not_an_interruption(base, status):
    jid = seed_job(base, stage="briefing_ready", stage_updated=EARLIER)
    _task(base, jid, status, kind="prep_phase_b")
    assert _interrupted(base, jid, "briefing_ready", has_briefing=True) is None


def test_no_task_is_not_an_interruption(base):
    jid = seed_job(base, stage="scored", stage_updated=EARLIER)
    assert _interrupted(base, jid, "scored") is None


@pytest.mark.parametrize("stage", ["prep_in_progress", "materials_drafted", "applied", "manual_review", "rejected"])
def test_only_scored_and_briefing_ready_can_read_as_interrupted(base, stage):
    jid = seed_job(base, stage=stage, stage_updated=EARLIER)
    _task(base, jid, "failed")
    assert _interrupted(base, jid, stage, has_briefing=True) is None


def test_only_the_newest_prep_task_counts(base):
    old_failed = seed_job(base, fingerprint="a", stage="scored", stage_updated=EARLIER)
    _task(base, old_failed, "failed", started="2026-03-12 15:00:00", finished="2026-03-12 15:01:00")
    _task(base, old_failed, "succeeded", started="2026-03-12 15:02:00", finished="2026-03-12 15:03:00")
    assert _interrupted(base, old_failed, "scored") is None

    new_failed = seed_job(base, fingerprint="b", stage="scored", stage_updated=EARLIER)
    _task(base, new_failed, "succeeded", started="2026-03-12 15:00:00", finished="2026-03-12 15:01:00")
    _task(base, new_failed, "failed", started="2026-03-12 15:02:00", finished="2026-03-12 15:03:00")
    assert _interrupted(base, new_failed, "scored") == "research"


def test_other_task_kinds_and_other_jobs_are_ignored(base):
    jid = seed_job(base, fingerprint="a", stage="scored", stage_updated=EARLIER)
    other = seed_job(base, fingerprint="b", stage="scored", stage_updated=EARLIER)
    _task(base, jid, "failed", kind="interview_prep")
    _task(base, jid, "failed", kind="podcast")
    _task(base, other, "failed")
    assert _interrupted(base, jid, "scored") is None


def test_a_failure_older_than_the_last_stage_change_is_not_shown(base):
    """Q12: passed on and brought back since the failure, so the page has moved on."""
    jid = seed_job(base, stage="scored", stage_updated="2026-03-14T09:00:00+00:00")
    _task(base, jid, "failed", started="2026-03-12 15:00:00", finished="2026-03-12 15:05:00")
    assert _interrupted(base, jid, "scored") is None


def test_a_failure_newer_than_the_last_stage_change_is_shown(base):
    jid = seed_job(base, stage="scored", stage_updated="2026-03-12T09:00:00+00:00")
    _task(base, jid, "failed", started="2026-03-12 15:00:00", finished="2026-03-12 15:05:00")
    assert _interrupted(base, jid, "scored") == "research"


def test_the_times_are_compared_as_dates_not_text(base):
    """A space sorts before "T", so as text a same-day task always looks older than the job."""
    newer = seed_job(base, fingerprint="a", stage="scored", stage_updated="2026-03-12T14:00:00+00:00")
    _task(base, newer, "failed", started="2026-03-12 15:00:00", finished="2026-03-12 15:05:00")
    assert "2026-03-12 15:05:00" < "2026-03-12T14:00:00+00:00"  # the trap
    assert _interrupted(base, newer, "scored") == "research"

    older = seed_job(base, fingerprint="b", stage="scored", stage_updated="2026-03-12T16:00:00+00:00")
    _task(base, older, "failed", started="2026-03-12 15:00:00", finished="2026-03-12 15:05:00")
    assert _interrupted(base, older, "scored") is None


def test_an_offset_stage_time_is_read_in_utc(base):
    # 10:00 at -08:00 is 18:00 UTC, so a failure at 15:05 UTC is older.
    jid = seed_job(base, stage="scored", stage_updated="2026-03-12T10:00:00-08:00")
    _task(base, jid, "failed", started="2026-03-12 15:00:00", finished="2026-03-12 15:05:00")
    assert _interrupted(base, jid, "scored") is None


def test_the_reset_that_follows_a_real_failure_does_not_hide_it(base):
    """The reset stamps the stage to the microsecond; the task's finish time is cut to the second.

    A task finished at 15:05:00 (really 15:05:00.9) and a reset at 15:05:00.9 must still read as one failure.
    """
    jid = seed_job(base, stage="scored", stage_updated="2026-03-12T15:05:00.900000+00:00")
    _task(base, jid, "failed", started="2026-03-12 15:00:00", finished="2026-03-12 15:05:00")
    assert _interrupted(base, jid, "scored") == "research"


def test_a_failed_task_with_no_finish_time_falls_back_to_its_start(base):
    jid = seed_job(base, stage="scored", stage_updated=EARLIER)
    _task(base, jid, "failed", started="2026-03-12 15:00:00", finished=None)
    assert _interrupted(base, jid, "scored") == "research"
    old = seed_job(base, fingerprint="b", stage="scored", stage_updated="2026-03-13T09:00:00+00:00")
    _task(base, old, "failed", started="2026-03-12 15:00:00", finished=None)
    assert _interrupted(base, old, "scored") is None


def test_a_job_with_no_stage_time_still_shows_a_failure(base):
    jid = seed_job(base, stage="scored", stage_updated=None)
    _task(base, jid, "failed")
    assert _interrupted(base, jid, "scored") == "research"


# ── set aside by findajob ──────────────────────────────────────────────────────


def _aside(base: Path, job_id: str, stage: str = "rejected", dupe: bool = False) -> bool:
    conn = _db(base)
    try:
        return ja.set_aside_by_findajob(conn, job_id, stage, dupe)
    finally:
        conn.close()


@pytest.mark.parametrize("old", ["discovered", "enriched"])
def test_a_triage_reject_is_set_aside(base, old):
    """A blank-company reject: triage closes the row from discovered or enriched."""
    jid = seed_job(base, stage="rejected")
    add_stage(base, jid, "rejected", old=old)
    assert _aside(base, jid) is True


@pytest.mark.parametrize("old", ["scored", "briefing_ready", "materials_drafted", "manual_review", "waitlisted"])
def test_a_user_reject_is_not_set_aside(base, old):
    jid = seed_job(base, stage="rejected")
    add_stage(base, jid, "rejected", old=old)
    assert _aside(base, jid) is False


def test_a_synthetic_job_the_user_passed_on_is_not_set_aside(base):
    jid = seed_job(base, stage="rejected", synthetic=1)
    add_stage(base, jid, "rejected", old="scored")
    assert _aside(base, jid) is False


def test_a_duplicate_is_not_set_aside(base):
    jid = seed_job(base, stage="rejected", dupe_of="other-id")
    add_stage(base, jid, "rejected", old="discovered")
    assert _aside(base, jid, dupe=True) is False


def test_only_a_rejected_job_can_be_set_aside(base):
    jid = seed_job(base, stage="scored")
    add_stage(base, jid, "rejected", old="discovered")
    assert _aside(base, jid, stage="scored") is False


def test_a_job_with_no_stage_history_is_not_set_aside(base):
    jid = seed_job(base, stage="rejected")
    assert _aside(base, jid) is False


def test_the_newest_reject_decides(base):
    """Triage closed it, it was brought back, then the user passed: the user's pass is the latest."""
    jid = seed_job(base, stage="rejected")
    add_stage(base, jid, "rejected", at="2026-03-12 15:00:00", old="discovered")
    add_stage(base, jid, "scored", at="2026-03-13 15:00:00", old="rejected")
    add_stage(base, jid, "rejected", at="2026-03-14 15:00:00", old="scored")
    assert _aside(base, jid) is False

    other = seed_job(base, fingerprint="b", stage="rejected")
    add_stage(base, other, "rejected", at="2026-03-12 15:00:00", old="scored")
    add_stage(base, other, "scored", at="2026-03-13 15:00:00", old="rejected")
    add_stage(base, other, "rejected", at="2026-03-14 15:00:00", old="enriched")
    assert _aside(base, other) is True


def test_another_jobs_history_does_not_count(base):
    jid = seed_job(base, fingerprint="a", stage="rejected")
    other = seed_job(base, fingerprint="b", stage="rejected")
    add_stage(base, other, "rejected", old="discovered")
    assert _aside(base, jid) is False


# ── notices ────────────────────────────────────────────────────────────────────

EXPECTED_CODES = {
    "spend_ceiling",
    "queue_full",
    "prep_running",
    "undo_expired",
    "stale",
    "pick_job",
    "missing_target",
    "hide_empty",
    "hide_pattern",
    "hide_failed",
}


def test_the_notice_codes_are_the_fixed_list():
    assert set(ja.NOTICES) == EXPECTED_CODES
    assert set(ja.FREE_KINDS) == {"free_prep", "free_drafts", "free_interview"}
    assert not set(ja.NOTICES) & set(ja.FREE_KINDS)


def test_the_approved_sentences_are_used_as_written():
    assert ja.notice("spend_ceiling") == "Your monthly budget is used up."
    assert ja.notice("queue_full") == "findajob is already working on other jobs. Try again in a few minutes."
    assert ja.notice("prep_running") == "findajob is still working on this job. Try again when it finishes."
    assert ja.notice("undo_expired") == "It's too late to undo that here."
    assert ja.notice("stale") == "This job changed since the page loaded. Here's where it is now."
    assert ja.notice("pick_job") == "Choose the job this rejection was for."
    assert ja.notice("missing_target") == "Choose the job this rejection was for."
    assert ja.notice("hide_empty") == "Write what to hide first."
    assert ja.notice("hide_pattern") == "findajob couldn't read that pattern."
    assert ja.notice("hide_failed") == "findajob couldn't save that. Try again."
    assert ja.done_notice("hidden") == "findajob will hide jobs like this from now on."


def test_free_kinds_name_the_task_kinds_of_each_refusal():
    assert ja.FREE_KINDS == {
        "free_prep": ("prep",),
        "free_drafts": ("prep_phase_b",),
        "free_interview": ("interview_prep",),
    }


@pytest.mark.parametrize(
    "code", ["<b>x</b>", "", "unknown", "free_prep", "SPEND_CEILING", "stale ", "__class__", "hidden"]
)
def test_anything_else_shows_nothing(code):
    assert ja.notice(code) == ""


def test_a_done_code_other_than_hidden_shows_nothing():
    assert ja.done_notice("applied") == ""
    assert ja.done_notice("<b>x</b>") == ""
    assert ja.done_notice("") == ""


def test_every_notice_is_plain():
    for code, text in {**ja.NOTICES, **ja.DONE_NOTICES}.items():
        assert plain_copy_problems(text) == [], code
        assert code not in text


# ── plain copy over every visible string ───────────────────────────────────────


def _everything(panel: ja.ActionPanel) -> str:
    parts = [panel.heading or "", panel.line or "", panel.current_reason, *panel.pass_reasons, *panel.change_reasons]
    for b in panel.buttons:
        parts += [b.label, b.confirm or ""]
    if panel.hide_like_this:
        parts.append(ja.HIDE_LABEL)
    if panel.different_job:
        parts.append(ja.DIFFERENT_JOB_LABEL)
    return " ".join(parts)


def test_every_visible_string_in_every_state_is_plain():
    kinds: list[dict[str, Any]] = [
        {},
        {"synthetic": True},
        {"has_briefing": True},
        {"interrupted": "research"},
        {"interrupted": "drafts", "has_briefing": True},
        {"short_posting": True},
        {"set_aside": True},
        {"current_reason": "Low Fit Score"},
    ]
    from findajob.web.job_story import STAGES

    for stage in STAGES:
        for kw in kinds:
            text = _everything(_panel(stage, **kw))
            assert plain_copy_problems(text) == [], (stage, kw)
            assert "Low Fit" not in text


def test_the_fixed_labels_are_plain():
    for text in (
        ja.PASS_LABEL,
        ja.HIDE_LABEL,
        ja.DIFFERENT_JOB_LABEL,
        ja.HEADING_CHECK,
        ja.LINE_TOO_SHORT,
        ja.LINE_RESEARCH_STOPPED,
        ja.LINE_DRAFTS_STOPPED,
        ja.CONFIRM_REDO,
        ja.CONFIRM_UNDO_PASS,
        ja.TOAST_APPLIED,
        ja.TOAST_SENT,
    ):
        assert plain_copy_problems(text) == [], text


def test_no_label_is_a_stage_code():
    from findajob.web.job_story import STAGES

    for stage, kw, _b, _h, _d in STATE_PANELS:
        for b in _panel(stage, **kw).buttons:
            assert "_" not in b.label and b.label not in STAGES


# ── routes are the ones Task 6 builds ──────────────────────────────────────────

INVENTORY_ROUTES = {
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
}


def test_every_route_a_panel_names_is_in_the_inventory():
    used: set[str] = set()
    for stage, kw, _b, _h, _d in STATE_PANELS:
        panel = _panel(stage, **kw)
        used |= {b.route for b in panel.buttons}
        if panel.change_route:
            used.add(panel.change_route)
    assert used <= INVENTORY_ROUTES


def test_the_post_application_buttons_match_the_stages_the_handlers_accept():
    for stage in actions.POST_APPLICATION_STAGES:
        routes = {b.route for b in _panel(stage).buttons}
        assert {"they-passed", "withdrew-backup"} <= routes


# ── hide_phrase ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("title", "phrase"),
    [
        ("Senior Operations Coordinator", "operations coordinator"),
        ("Lead Data Analyst Remote", "data analyst"),
        ("Coordinator", "coordinator"),
        ("Supply Chain Planning Manager II Extra", "supply chain planning manager"),
        ("C++ Developer", "c++ developer"),
        ("Operations/Logistics Coordinator", "operations logistics coordinator"),
        ("Senior", ""),
        ("", ""),
    ],
)
def test_hide_phrase_is_the_words_the_drafted_rule_matches(title, phrase):
    assert ja.hide_phrase(title) == phrase


def test_hide_phrase_matches_the_drafted_pattern_word_for_word():
    import re

    from findajob.web.routes.exclusion_rule import _draft_title_pattern

    title = "Senior Operations Coordinator"
    phrase = ja.hide_phrase(title)
    assert re.search(_draft_title_pattern(title), phrase)
    assert re.search(_draft_title_pattern(title), title.lower())
