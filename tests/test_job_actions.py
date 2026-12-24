"""The job page's action model: buttons per state, interrupted prep, set aside, notices (#1401)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from findajob import actions, classification
from findajob.web import decide, new_matches
from findajob.web import job_actions as ja
from findajob.web.queue_words import Waiting
from tests.fetch_stand_ins import FETCH_STAND_INS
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
        "weak_match": False,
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
KEEP = ("Looks fine — keep it", "keep")
WRITE = ("Write my application", "write")
REDO_RESEARCH = ("Redo the research…", "redo-research")

# (stage, build_panel kwargs, buttons in order, hide sheet, different-job sheet)
STATE_PANELS: list[tuple[str, dict[str, Any], list[tuple[str, str]], bool, bool]] = [
    ("scored", {}, [("Research it", "research"), LATER, PASS], True, False),
    ("briefing_ready", {}, [("Write my application", "write"), APPLIED, LATER, PASS], True, False),
    ("scored", {"has_briefing": True}, [("Write my application", "write"), APPLIED, LATER, PASS], True, False),
    ("scored", {"weak_match": True}, [("Research it", "research"), KEEP, LATER, PASS], True, False),
    (
        "scored",
        {"has_briefing": True, "weak_match": True},
        [("Write my application", "write"), APPLIED, KEEP, LATER, PASS],
        True,
        False,
    ),
    (
        "materials_drafted",
        {},
        [APPLIED, ("Redo my drafts…", "redo-drafts"), LATER, PASS],
        True,
        False,
    ),
    # A real job with research and no drafts (#1584).
    ("briefing_ready", {"redo_research": True}, [WRITE, APPLIED, REDO_RESEARCH, LATER, PASS], True, False),
    (
        "scored",
        {"has_briefing": True, "weak_match": True, "redo_research": True},
        [WRITE, APPLIED, REDO_RESEARCH, KEEP, LATER, PASS],
        True,
        False,
    ),
    ("materials_drafted", {"redo_research": True}, [APPLIED, REDO_RESEARCH, LATER, PASS], True, False),
    ("materials_drafted", {"redo_drafts": False}, [APPLIED, LATER, PASS], True, False),
    (
        "manual_review",
        {},
        [("Looks fine — keep it", "keep"), ("Research it", "research"), LATER, PASS],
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
        ],
        False,
        False,
    ),
    (
        "interview",
        {},
        [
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
            ("I accepted this offer", "accepted"),
            ("Interview scheduled", "interview"),
            ("They passed", "they-passed"),
            ("I withdrew", "withdrew"),
            ("I withdrew — keep as a backup", "withdrew-backup"),
        ],
        False,
        False,
    ),
    (
        "offer",
        {"accepted": True},
        [
            ("Interview scheduled", "interview"),
            ("They passed", "they-passed"),
            ("I withdrew", "withdrew"),
            ("I withdrew — keep as a backup", "withdrew-backup"),
            ("I didn't accept this offer", "not-accepted"),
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


def test_redo_the_research_asks_first():
    redo = next(b for b in _panel("briefing_ready", redo_research=True).buttons if b.route == "redo-research")
    assert redo.confirm == "findajob will research this company again and replace the research you have. Redo it?"
    assert redo.sheet == ja.SHEET_REDO_RESEARCH


@pytest.mark.parametrize("stage", ["scored", "briefing_ready", "materials_drafted"])
def test_drafts_ready_without_research_redoes_it_through_the_drafts_route(stage):
    """Only that stage has a Redo for a folder that holds neither drafts nor research."""
    redo = [b for b in _panel(stage, redo_scope_research=True).buttons if b.route.startswith("redo")]
    if stage != "materials_drafted":
        assert redo == []
        return
    [button] = redo
    assert (button.label, button.route, button.agreed) == (ja.REDO_RESEARCH_LABEL, "redo-drafts", "research")
    assert (button.confirm, button.sheet) == (ja.CONFIRM_REDO_RESEARCH, ja.SHEET_REDO_RESEARCH)
    [offered] = [
        b for b in _panel(stage, redo_research=True, redo_scope_research=True).buttons if b.route.startswith("redo")
    ]
    assert (offered.route, offered.agreed) == ("redo-research", None)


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


@pytest.mark.parametrize(
    ("kw", "buttons"),
    [
        ({}, [("Research it", "research"), ("I sent it", "applied"), LATER, PASS]),
        ({"weak_match": True}, [("Research it", "research"), ("I sent it", "applied"), KEEP, LATER, PASS]),
    ],
)
def test_an_outreach_job_with_no_kept_briefing_is_researched_and_can_still_be_sent(kw, buttons):
    panel = _panel("scored", synthetic=True, **kw)
    assert _buttons(panel) == buttons
    assert [b.kind for b in panel.buttons if b.kind == "primary"] == ["primary"]
    assert panel.buttons[0].kind == "primary"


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


@pytest.mark.parametrize("stand_in", FETCH_STAND_INS)
def test_a_fetch_stand_in_is_a_short_posting(stand_in):
    """#1517: a stand-in line is no posting, however long its error text is."""
    assert ja.is_short_posting(stand_in) is True
    assert classification.jd_is_usable(stand_in) is False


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
        for redo_research in (False, True):
            panel = _panel(stage, has_briefing=has_briefing, prep_running=True, redo_research=redo_research)
            assert not {b.route for b in panel.buttons} & {
                "research",
                "write",
                "applied",
                "later",
                "pass",
                "redo-drafts",
                "redo-research",
            }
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
    assert _panel("applied", interrupted="drafts").line is None


@pytest.mark.parametrize(
    ("stage", "kw"), [("briefing_ready", {}), ("scored", {"has_briefing": True}), ("materials_drafted", {})]
)
def test_a_stopped_research_redo_shows_its_line_and_the_usual_buttons(stage, kw):
    """#1584: the job still has its earlier research, so nothing about its drafts stopped."""
    panel = _panel(stage, interrupted="research", redo_research=True, **kw)
    assert panel.line == "Research stopped before it finished."
    assert _buttons(panel) == _buttons(_panel(stage, redo_research=True, **kw))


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


def _audit_stage(base: Path, job_id: str, at: str, old: str, new: str) -> None:
    conn = _db(base)
    try:
        conn.execute(
            "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at) VALUES (?,?,?,?,?)",
            (job_id, "stage", old, new, at),
        )
        conn.commit()
    finally:
        conn.close()


def _seed_failed_phase_a(base: Path) -> str:
    """A job whose Phase A failed on 2026-03-12 and was reset to scored then (stage_updated = the reset)."""
    jid = seed_job(base, stage="scored", stage_updated="2026-03-12T15:05:00.500000+00:00")
    _task(base, jid, "failed", started="2026-03-12 15:00:00", finished="2026-03-12 15:05:00")
    assert _interrupted(base, jid, "scored") == "research"  # the setup is a real interruption
    return jid


def test_pass_then_undo_pass_is_a_stage_change_since_the_failure(base):
    """un_reject_job and handle_rejection do not stamp stage_updated; the audit log still has both moves."""
    jid = _seed_failed_phase_a(base)
    conn = _db(base)
    try:
        assert actions.request_reject(conn, "fp", "Other").outcome == "done"
        assert actions.request_un_reject(conn, "fp").outcome == "done"
        stage = conn.execute("SELECT stage FROM jobs WHERE id=?", (jid,)).fetchone()[0]
        assert stage == "scored"
        assert ja.interrupted_prep(conn, jid, stage, False) is None
    finally:
        conn.close()


def test_later_then_bring_back_is_a_stage_change_since_the_failure(base):
    jid = _seed_failed_phase_a(base)
    conn = _db(base)
    try:
        assert actions.request_waitlist(conn, "fp").outcome == "done"
        assert actions.request_reactivate(conn, "fp").outcome == "done"
        stage = conn.execute("SELECT stage FROM jobs WHERE id=?", (jid,)).fetchone()[0]
        assert stage == "scored"
        assert ja.interrupted_prep(conn, jid, stage, False) is None
    finally:
        conn.close()


def test_a_failure_newer_than_every_stage_change_still_shows(base):
    """The positive case: the stage moves are older than the failure, so the line stays."""
    jid = seed_job(base, stage="scored", stage_updated="2026-03-10T09:00:00+00:00")
    _audit_stage(base, jid, "2026-03-11 09:00:00", "scored", "rejected")
    _audit_stage(base, jid, "2026-03-11 10:00:00", "rejected", "scored")
    _task(base, jid, "failed", started="2026-03-12 15:00:00", finished="2026-03-12 15:05:00")
    assert _interrupted(base, jid, "scored") == "research"


def test_the_audit_row_of_the_reset_itself_does_not_hide_the_failure(base):
    """The reset writes its audit row to the second, a moment after the task finished."""
    jid = seed_job(base, stage="scored", stage_updated="2026-03-10T09:00:00+00:00")
    _audit_stage(base, jid, "2026-03-12 15:05:01", "prep_in_progress", "scored")
    _task(base, jid, "failed", started="2026-03-12 15:00:00", finished="2026-03-12 15:05:00")
    assert _interrupted(base, jid, "scored") == "research"


def test_an_audit_row_newer_than_the_failure_hides_it_even_with_an_old_stage_updated(base):
    jid = seed_job(base, stage="scored", stage_updated="2026-03-10T09:00:00+00:00")
    _task(base, jid, "failed", started="2026-03-12 15:00:00", finished="2026-03-12 15:05:00")
    _audit_stage(base, jid, "2026-03-14 08:00:00", "scored", "waitlisted")
    assert _interrupted(base, jid, "scored") is None


def test_the_audit_times_are_compared_as_dates_and_only_for_stage_rows_of_this_job(base):
    jid = seed_job(base, fingerprint="a", stage="scored", stage_updated="2026-03-10T09:00:00+00:00")
    other = seed_job(base, fingerprint="b", stage="scored", stage_updated="2026-03-10T09:00:00+00:00")
    _task(base, jid, "failed", started="2026-03-12 15:00:00", finished="2026-03-12 15:05:00")
    _audit_stage(base, other, "2026-03-14 08:00:00", "scored", "waitlisted")  # another job
    conn = _db(base)
    try:
        conn.execute(
            "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at) VALUES (?,?,?,?,?)",
            (jid, "relevance_score", "6", "7", "2026-03-14 08:00:00"),  # not a stage row
        )
        conn.commit()
    finally:
        conn.close()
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
    "save_busy",
    "posting_too_short",
    "posting_exists",
    "spend_ceiling",
    "sent_kept",
    "redo_no_posting",
    "redo_research_no_posting",
    "redo_unreadable",
    "redo_interview_files",
    "prep_running",
    "interview_running",
    "undo_expired",
    "stale",
    "pick_job",
    "missing_target",
    "hide_empty",
    "hide_pattern",
    "hide_failed",
    "hide_no_section",
    "interview_no_posting",
    "interview_no_posting_moved",
    "interview_paste_posting",
    "interview_paste_posting_moved",
    "interview_no_research",
    "interview_no_research_moved",
    "interview_over_budget",
    "interview_over_budget_notes_kept",
    "folder_unreadable",
    "folder_unreadable_moved",
}


def test_the_notice_codes_are_the_fixed_list():
    assert set(ja.NOTICES) == EXPECTED_CODES
    assert set(ja.FREE_KINDS) == {"free_prep", "free_drafts", "free_interview", "free_interview_research"}
    assert not set(ja.NOTICES) & set(ja.FREE_KINDS)


def test_the_approved_sentences_are_used_as_written():
    assert ja.notice("spend_ceiling") == "Your monthly budget is used up."
    assert ja.notice("interview_over_budget") == (
        "Marked as interviewing. Your monthly budget is used up, so findajob hasn't started your interview notes. "
        "You can start them next month, or sooner if you raise the budget."
    )
    assert ja.notice("interview_over_budget_notes_kept") == (
        "Marked as interviewing. Your monthly budget is used up, so findajob didn't update your interview notes. "
        "The ones you have are still here."
    )
    assert ja.notice("redo_no_posting") == (
        "findajob can't redo these drafts because the saved job description is missing or too short. "
        "Your drafts are unchanged."
    )
    assert ja.notice("prep_running") == "findajob is still working on this job. Try again when it finishes."
    assert ja.notice("undo_expired") == "It's too late to undo that here."
    assert ja.notice("stale") == "This job changed since the page loaded. Here's where it is now."
    assert ja.notice("pick_job") == "Choose the job this rejection was for."
    assert ja.notice("missing_target") == "Choose the job this rejection was for."
    assert ja.notice("hide_empty") == "Write what to hide first."
    assert ja.notice("hide_pattern") == "findajob couldn't read that pattern."
    assert ja.notice("hide_failed") == "findajob couldn't save that. Try again."
    assert ja.notice("hide_no_section") == "findajob couldn't save this to your profile. Add it in Setup instead."
    assert ja.done_notice("hidden") == "findajob will hide jobs like this from now on."
    assert ja.done_notice("posting_saved") == "Job description saved. You can now make your interview notes."
    assert ja.done_notice("posting_saved_only") == "Job description saved."
    assert ja.notice("posting_exists") == "This job already has a description, so nothing was changed."
    assert ja.notice("posting_too_short") == (
        "That's too short to be the full job description, so nothing was saved. Paste the whole posting."
    )


def test_free_kinds_name_the_task_kinds_of_each_refusal():
    assert ja.FREE_KINDS == {
        "free_prep": ("prep",),
        "free_drafts": ("prep_phase_b",),
        "free_interview": ("interview_prep",),
        "free_interview_research": ("interview_research",),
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
        {"weak_match": True},
        {"weak_match": True, "has_briefing": True},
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
        ja.REDO_RESEARCH_LABEL,
        ja.CONFIRM_REDO_RESEARCH,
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
    "accepted",
    "not-accepted",
    "research",
    "later",
    "pass",
    "write",
    "applied",
    "redo-drafts",
    "redo-research",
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
    "leave-queue",
}


def test_every_route_a_panel_names_is_in_the_inventory():
    used: set[str] = set()
    for stage, kw, _b, _h, _d in STATE_PANELS:
        panel = _panel(stage, **kw)
        used |= {b.route for b in panel.buttons}
        if panel.change_route:
            used.add(panel.change_route)
    assert used <= INVENTORY_ROUTES


# ── the buttons the panel offers must be ones the handler accepts ─────────────

POST_APPLICATION = set(actions.POST_APPLICATION_STAGES)


def test_they_passed_and_withdrew_backup_are_offered_only_where_the_handler_accepts_them():
    from findajob.web.job_story import STAGES

    for stage in STAGES:
        routes = {b.route for b in _panel(stage).buttons}
        if stage in POST_APPLICATION:
            assert {"they-passed", "withdrew-backup"} <= routes, stage
        else:
            assert not routes & {"they-passed", "withdrew-backup"}, stage


# route -> the gate function behind it, for every route whose gate refuses on the stage alone.
# The routes not listed here have no stage gate (``applied``, ``later``, ``pass``, ``interview``,
# ``offer``, ``withdrew``: #1413 owns their preconditions) or start prep (``research``, ``write``,
# ``redo-drafts``, ``redo-research``, ``bring-back-research``), which this test must not launch.
STAGE_GATES = {
    "accepted": lambda db, fp: actions.request_accept_offer(
        db, fp, pause_search=False, withdraw=False, seen="", archive_waiting=False
    ),
    "not-accepted": actions.request_unaccept_offer,
    "they-passed": lambda db, fp: actions.request_not_selected(db, fp, None),
    "withdrew-backup": actions.request_withdraw_as_fallback,
    "undo-interview": actions.request_un_interview,
    "undo-pass": actions.request_un_reject,
    "pass-reason": lambda db, fp: actions.request_change_reject_reason(db, fp, "Other"),
    "undo-they-passed": actions.request_un_not_selected,
    "they-passed-reason": lambda db, fp: actions.request_change_not_selected_reason(db, fp, "Company passed"),
    "undo-withdrew": actions.request_un_withdraw,
    "keep-as-backup": actions.request_mark_as_fallback,
    "back-in-play": actions.request_promote_from_fallback,
    "bring-back": actions.request_reactivate,
    "keep": actions.request_promote,
}
NO_STAGE_GATE = {"applied", "later", "pass", "interview", "offer", "withdrew"}
LAUNCHES_PREP = {"research", "write", "redo-drafts", "redo-research", "bring-back-research"}
PANEL_VARIANTS = [
    {},
    {"has_briefing": True},
    {"weak_match": True},
    {"has_briefing": True, "weak_match": True},
    {"set_aside": True},
    {"synthetic": True},
    {"accepted": True},
    {"has_briefing": True, "redo_research": True},
]


def _all_stages() -> list[str]:
    from findajob.web.job_story import STAGES

    return list(STAGES)


def test_every_route_the_panels_offer_is_classified():
    seen: set[str] = set()
    for stage in _all_stages():
        for kw in PANEL_VARIANTS:
            seen |= {b.route for b in _panel(stage, **kw).buttons}
    known = set(STAGE_GATES) | NO_STAGE_GATE | LAUNCHES_PREP
    assert seen <= known, seen - known


@pytest.mark.parametrize("stage", _all_stages())
def test_the_handler_accepts_the_stage_for_every_gated_button_the_panel_offers(base, stage):
    conn = _db(base)
    try:
        for n, kw in enumerate(PANEL_VARIANTS):
            for route in [b.route for b in _panel(stage, **kw).buttons if b.route in STAGE_GATES]:
                fp = f"fp-{n}-{route}"
                seed_job(base, fingerprint=fp, stage=stage)
                result = STAGE_GATES[route](conn, fp)
                assert result.outcome not in ("wrong_stage", "not_found"), (stage, route, result)
    finally:
        conn.close()


def test_the_gate_test_would_catch_a_refused_button(base):
    """Validate the instrument on a known case: the handler does refuse these."""
    conn = _db(base)
    try:
        seed_job(base, fingerprint="x1", stage="response_received")
        assert STAGE_GATES["withdrew-backup"](conn, "x1").outcome == "wrong_stage"
        seed_job(base, fingerprint="x2", stage="scored")
        assert STAGE_GATES["they-passed"](conn, "x2").outcome == "wrong_stage"
    finally:
        conn.close()


# ── folder routes ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("stage", "kw"),
    [
        ("waitlisted", {}),
        ("rejected", {}),
        ("rejected", {"set_aside": True}),
        ("withdrawn_fallback", {}),
    ],
)
def test_no_bring_back_undo_pass_or_back_in_play_while_prep_runs(stage, kw):
    """These move the job's folder too (out of _waitlisted/, _rejected/, back from the backup queue)."""
    panel = _panel(stage, prep_running=True, **kw)
    assert not {b.route for b in panel.buttons} & {
        "bring-back",
        "bring-back-research",
        "undo-pass",
        "back-in-play",
        "pass",
    }
    assert panel.pass_reasons == ()


def test_the_folder_route_list_names_every_route_that_moves_a_folder():
    assert {
        "research",
        "write",
        "applied",
        "later",
        "pass",
        "redo-drafts",
        "redo-research",
        "bring-back",
        "bring-back-research",
        "undo-pass",
        "back-in-play",
    } <= ja._FOLDER_ROUTES


# ── weak matches and the interview page ───────────────────────────────────────


def test_keep_is_offered_at_scored_only_for_a_weak_match():
    assert "keep" not in {b.route for b in _panel("scored").buttons}
    assert "keep" not in {b.route for b in _panel("scored", has_briefing=True).buttons}
    assert "keep" in {b.route for b in _panel("scored", weak_match=True).buttons}
    assert "keep" in {b.route for b in _panel("scored", has_briefing=True, weak_match=True).buttons}


@pytest.mark.parametrize(
    "stage", ["briefing_ready", "materials_drafted", "waitlisted", "applied", "rejected", "prep_in_progress"]
)
def test_a_weak_match_adds_keep_nowhere_else(stage):
    assert _buttons(_panel(stage, weak_match=True)) == _buttons(_panel(stage))


def test_a_keep_at_scored_is_never_the_primary_button():
    for kw in ({"weak_match": True}, {"weak_match": True, "has_briefing": True}):
        keep = next(b for b in _panel("scored", **kw).buttons if b.route == "keep")
        assert keep.kind == ""


def test_a_weak_scored_duplicate_still_gets_an_empty_panel():
    assert _panel("scored", dupe=True, weak_match=True).empty


def test_keep_does_not_move_a_folder_so_it_stays_while_prep_runs():
    panel = _panel("scored", weak_match=True, has_briefing=True, prep_running=True)
    assert _buttons(panel) == [("Looks fine — keep it", "keep")]


def test_check_this_one_offers_later_and_the_handler_takes_it(base):
    assert ("Later", "later") in _buttons(_panel("manual_review"))
    conn = _db(base)
    try:
        seed_job(base, fingerprint="mr", stage="manual_review")
        assert actions.request_waitlist(conn, "mr").outcome == "done"
    finally:
        conn.close()


def test_the_interview_page_does_not_offer_interview_scheduled_again():
    """It would silently re-run paid interview prep; the board hides it there too."""
    assert "interview" not in {b.route for b in _panel("interview").buttons}
    for stage in ("applied", "response_received", "offer"):
        assert "interview" in {b.route for b in _panel(stage).buttons}


# ── the weak-match rule is the board's ─────────────────────────────────────────


def test_the_weak_match_rule_is_the_dashboards_floor():
    from findajob.web.routes import board

    floor = actions.DASHBOARD_SCORE_MIN
    assert board._DASHBOARD_DEFAULT_SCORE_MIN == floor
    assert actions.is_weak_match(floor - 1) is True
    assert actions.is_weak_match(floor) is False
    assert actions.is_weak_match(10) is False
    assert actions.is_weak_match(None) is True  # the Dashboard's ">= floor" filter leaves a null score out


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


def test_job_actions_does_not_reach_into_a_route_module():
    import inspect

    assert "exclusion_rule" not in inspect.getsource(ja)


# ── every button is a stage its action accepts (#1413) ─────────────────────────

_BUTTON_ACTION_STAGES = {
    "research": actions.PREP_FROM,
    "applied": actions.APPLY_FROM,
    "later": actions.WAITLIST_FROM,
    "pass": actions.REJECT_FROM,
    "interview": actions.INTERVIEW_FROM,
    "offer": actions.OFFER_FROM,
    "withdrew": actions.WITHDRAW_FROM,
}
_ALL_STAGES = sorted(
    ja._PRE_APPLICATION | ja._APPLIED_GROUP | {"rejected", "not_selected", "withdrawn", "withdrawn_fallback"}
)


@pytest.mark.parametrize("has_briefing", [False, True])
@pytest.mark.parametrize("stage", _ALL_STAGES)
def test_every_job_page_button_is_a_stage_its_action_accepts(stage: str, has_briefing: bool) -> None:
    """A button the page shows must never lead to a ``wrong_stage`` refusal."""
    panel = _panel(stage, has_briefing=has_briefing, prep_running=False)
    for button in panel.buttons:
        if button.route in _BUTTON_ACTION_STAGES:
            assert stage in _BUTTON_ACTION_STAGES[button.route], (stage, button.route)


# The stages the decide deck's queue holds (new_matches.QUEUE_STAGES), checked against the
# same action map: a card button must never lead to a ``wrong_stage`` refusal (#1413).
_DECIDE_STAGES = ("scored", "manual_review")


@pytest.mark.parametrize("stage", _DECIDE_STAGES)
def test_every_decide_button_is_a_stage_its_action_accepts(stage: str) -> None:
    buttons = decide.card_buttons(_panel(stage, has_briefing=False, prep_running=False))
    assert buttons
    for b in buttons:
        assert stage in _BUTTON_ACTION_STAGES[b.route], (stage, b.route)


def test_the_decide_stages_are_the_queue_stages() -> None:
    assert set(_DECIDE_STAGES) == set(new_matches.QUEUE_STAGES)


# ── a job that waits to be prepped (#1523) ─────────────────────────────────────

TAKE_OUT = ("Take out of the queue", "leave-queue")
NEXT = Waiting(None, 0)
OVER_BUDGET = "Your monthly budget is used up, so this job is waiting. You can start it when there is budget again."
BUDGET_BACK = "This job is waiting because your monthly budget ran out. There is budget again, so you can start it now."
KEEPS_DRAFTS = "Your current drafts stay until it starts. Then findajob deletes them and writes new ones."
KEEPS_RESEARCH = "Your current research stays until it starts. Then findajob deletes it and does new research."


def _queued(panel: ja.ActionPanel, waiting: Waiting = NEXT, action: str = "research", **kw: Any) -> ja.ActionPanel:
    args: dict[str, Any] = {"has_drafts": False, "has_research": False}
    args.update(kw)
    return ja.queued_panel(panel, waiting, action, **args)


@pytest.mark.parametrize(
    ("stage", "kw", "action", "buttons"),
    [
        ("scored", {}, "research", [LATER, PASS]),
        ("scored", {"weak_match": True}, "research", [KEEP, LATER, PASS]),
        ("scored", {"synthetic": True}, "research", [("I sent it", "applied"), LATER, PASS]),
        ("scored", {"has_briefing": True}, "write", [APPLIED, LATER, PASS]),
        ("briefing_ready", {}, "write", [APPLIED, LATER, PASS]),
        ("briefing_ready", {"synthetic": True}, "write", [("I sent it", "applied"), LATER, PASS]),
        ("manual_review", {}, "research", [KEEP, LATER, PASS]),
        ("materials_drafted", {}, "redo", [APPLIED, LATER, PASS]),
        ("briefing_ready", {"redo_research": True}, "redo", [APPLIED, LATER, PASS]),
        ("materials_drafted", {"redo_research": True}, "redo", [APPLIED, LATER, PASS]),
        ("waitlisted", {}, "bring_back", [PASS]),
        ("rejected", {}, "redo", [("Undo pass", "undo-pass")]),
    ],
)
def test_a_queued_job_keeps_every_button_but_the_ones_that_start_prep(stage, kw, action, buttons):
    before = _panel(stage, **kw)
    panel = _queued(before, action=action)
    assert _buttons(panel) == [TAKE_OUT, *buttons]
    assert set(_buttons(before)) - set(_buttons(panel)) <= {
        (b.label, b.route)
        for b in before.buttons
        if b.route in {"research", "write", "redo-drafts", "redo-research", "bring-back", "bring-back-research"}
    }
    assert (panel.pass_reasons, panel.change_reasons, panel.hide_like_this) == (
        before.pass_reasons,
        before.change_reasons,
        before.hide_like_this,
    )


@pytest.mark.parametrize("interrupted", ["research", "drafts"])
def test_a_queued_job_drops_the_stopped_line(interrupted):
    before = _panel("scored", interrupted=interrupted, has_briefing=interrupted == "drafts")
    assert before.line and _queued(before).line is None


def test_a_queued_check_this_one_job_keeps_its_heading_and_line():
    panel = _queued(_panel("manual_review", short_posting=True))
    assert (panel.heading, panel.line) == (ja.HEADING_CHECK, ja.LINE_TOO_SHORT)


def test_a_job_in_line_says_its_place_then_the_daily_limit():
    assert _queued(_panel("scored")).queue_lines == ("Queued: starts next.",)
    panel = _queued(_panel("scored"), Waiting(None, 2), limit_line="Free work goes on tomorrow.")
    assert panel.queue_lines == ("Queued: starts after 2 others.", "Free work goes on tomorrow.")
    assert not panel.start_label and not panel.see_spending


@pytest.mark.parametrize(
    ("block", "reason", "line", "start", "spending"),
    [
        ("budget", "budget", OVER_BUDGET, "", True),
        ("budget", "credit", OVER_BUDGET, "", True),
        (
            "credit",
            "budget",
            "Your OpenRouter credit is used up, so this job is waiting. You can start it when you have added credit.",
            "",
            False,
        ),
        (None, "budget", BUDGET_BACK, "Start all 3 waiting jobs", False),
        (
            None,
            "credit",
            "This job is waiting because your OpenRouter credit ran out. "
            "If you have added credit, you can start it now.",
            "Start all 3 waiting jobs",
            False,
        ),
    ],
)
def test_a_held_job_says_what_blocks_it_and_starts_only_when_nothing_does(block, reason, line, start, spending):
    panel = _queued(_panel("scored"), Waiting(reason, 0), block=block, held_count=3)
    assert (panel.queue_lines, panel.start_label, panel.see_spending) == ((line,), start, spending)


@pytest.mark.parametrize("waiting", [NEXT, Waiting("budget", 0)], ids=["in-line", "held"])
def test_only_a_redo_says_what_it_will_delete(waiting):
    def last(action: str, **kw: Any) -> str:
        return _queued(_panel("materials_drafted"), waiting, action, held_count=1, **kw).queue_lines[-1]

    assert last("redo", has_drafts=True, has_research=True) == KEEPS_DRAFTS
    assert last("redo", has_research=True) == KEEPS_RESEARCH
    assert last("redo", research_only=True) == "Your current research stays until the new research is ready."
    for text in (last("redo"), last("write", has_drafts=True, has_research=True)):
        assert text not in (KEEPS_DRAFTS, KEEPS_RESEARCH)


def test_the_queue_words_on_the_panel_are_plain():
    """The credit words are left out: they are approved copy and name OpenRouter, which the check refuses."""
    texts = [ja.done_notice("left_queue"), ja.POSTING_NEEDED]
    for waiting, block in ((NEXT, None), (Waiting("budget", 0), "budget"), (Waiting("budget", 0), None)):
        panel = _queued(_panel("materials_drafted"), waiting, "redo", has_drafts=True, block=block, held_count=2)
        texts += [*panel.queue_lines, panel.start_label, *(b.label for b in panel.buttons)]
    for text in texts:
        assert plain_copy_problems(text) == [], text


SHORT = "x" * 49
NEEDED = "This needs the job description, and the saved one is missing or too short."


def _note(stage: str = "scored", posting: str | None = SHORT, **kw: Any) -> str:
    args: dict[str, Any] = {"synthetic": False, "dupe": False, "prep_running": False}
    args.update(kw)
    return ja.posting_note(stage=stage, posting=posting, **args)


@pytest.mark.parametrize("stage", ["scored", "manual_review", "briefing_ready", "materials_drafted", "waitlisted"])
def test_a_job_that_prep_cannot_start_without_a_posting_says_so(stage):
    for posting in (None, "", SHORT, *FETCH_STAND_INS):
        assert _note(stage, posting, redo_matters=True) == NEEDED, posting
    assert _note(stage, "x" * 50, redo_matters=True) == ""


def test_with_drafts_ready_the_posting_note_is_only_about_a_redo():
    assert _note("materials_drafted") == ""
    assert _note("scored") == _note("briefing_ready") == NEEDED


def test_the_posting_note_does_not_repeat_the_short_posting_line():
    assert _note("manual_review", line=ja.LINE_TOO_SHORT) == ""
    assert _note("scored", line=ja.LINE_RESEARCH_STOPPED) == NEEDED


def test_the_posting_note_is_only_for_a_job_that_needs_one():
    assert _note(synthetic=True) == _note(dupe=True) == _note(prep_running=True) == ""
    for stage in ("discovered", "prep_in_progress", "applied", "interview", "offer", "rejected", "withdrawn"):
        assert _note(stage, redo_matters=True) == "", stage
