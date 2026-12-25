"""The job page's story builder: stage labels, history replay, dates, wording (#1400)."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from findajob.fetchers.adapters.registry import REGISTERED_ADAPTERS
from findajob.web import job_story as js
from tests.conftest import init_test_db
from tests.plain_copy import plain_copy_problems

TODAY = date(2026, 3, 20)


def _at(day: int, hour: int = 12, month: int = 3, year: int = 2026) -> datetime:
    return datetime(year, month, day, hour, 0, 0, tzinfo=UTC)


def _hist(*rows: tuple[str, datetime | None]) -> list[js.StageChange]:
    return [js.StageChange(stage=s, at=a, changed_by="web") for s, a in rows]


def _milestones(history, current, stage_updated="2026-03-18 09:00:00", **docs):
    kw = {"has_briefing": False, "has_drafts": False, "has_interview_pack": False}
    kw.update(docs)
    return js.reached_milestones(history, current_stage=current, stage_updated=stage_updated, **kw)


# ── stages and pill ────────────────────────────────────────────────────────────


def test_stages_are_the_sixteen_check_values():
    assert len(js.STAGES) == 16
    assert len(set(js.STAGES)) == 16
    assert "briefing_ready" in js.STAGES and "withdrawn_fallback" in js.STAGES


def test_stages_match_the_jobs_table_check(tmp_path):
    import sqlite3

    init_test_db(tmp_path / "pipeline.db")
    conn = sqlite3.connect(str(tmp_path / "pipeline.db"))
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='jobs'").fetchone()[0]
    conn.close()
    for stage in js.STAGES:
        assert f"'{stage}'" in sql


@pytest.mark.parametrize("stage", js.STAGES)
@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"synthetic": True},
        {"dupe": True},
        {"has_briefing": True},
        {"drafting": True},
        {"set_aside": True},
    ],
)
def test_pill_is_plain_for_every_stage(stage, kwargs):
    label, tone = js.status_pill(stage, **kwargs)
    assert label and label != stage
    assert "_" not in label
    assert plain_copy_problems(label) == []
    assert tone in {"", "accent", "good", "violet", "warn"}


@pytest.mark.parametrize(
    ("stage", "kwargs", "expected"),
    [
        ("discovered", {}, ("New", "")),
        ("enriched", {}, ("New", "")),
        ("scored", {}, ("New", "")),
        ("manual_review", {}, ("New", "")),
        ("scored", {"has_briefing": True}, ("Briefing ready", "accent")),
        ("prep_in_progress", {}, ("Researching…", "accent")),
        ("prep_in_progress", {"drafting": True}, ("Writing drafts…", "accent")),
        ("briefing_ready", {"drafting": True}, ("Writing drafts…", "accent")),  # a full Redo
        ("briefing_ready", {}, ("Briefing ready", "accent")),
        ("materials_drafted", {}, ("Drafts ready", "accent")),
        ("applied", {}, ("Applied", "good")),
        ("response_received", {}, ("Applied", "good")),
        ("applied", {"synthetic": True}, ("Outreach", "good")),
        ("response_received", {"synthetic": True}, ("Outreach", "good")),
        ("interview", {}, ("Interviewing", "violet")),
        ("offer", {}, ("Offer", "good")),
        ("rejected", {}, ("You passed", "")),
        ("rejected", {"dupe": True}, ("Already listed", "")),
        ("rejected", {"set_aside": True}, ("findajob set this one aside", "")),
        ("rejected", {"set_aside": True, "dupe": True}, ("Already listed", "")),
        ("not_selected", {}, ("They passed", "")),
        ("withdrawn", {}, ("Withdrew", "")),
        ("waitlisted", {}, ("Later", "warn")),
        ("withdrawn_fallback", {}, ("Backup", "")),
        ("something_else", {}, ("New", "")),
    ],
)
def test_pill_exact_values(stage, kwargs, expected):
    assert js.status_pill(stage, **kwargs) == expected


@pytest.mark.parametrize("stage", js.STAGES)
@pytest.mark.parametrize("group", ["new", "check", "other"])
def test_a_queued_job_reads_queued_or_waiting_at_any_stage(stage, group):
    assert js.status_pill(stage, queue="in_line", match_group=group) == ("Queued", "accent")
    assert js.status_pill(stage, queue="held", match_group=group) == ("Waiting", "warn")


def test_an_archived_job_still_reads_archived_when_queued():
    assert js.status_pill("scored", queue="in_line", match_group="archived") == ("Archived", "")


def test_match_group_decides_the_scored_and_check_pills():
    # The job page passes no group and keeps "New" for a job it has no chip for.
    assert js.status_pill("scored") == ("New", "")
    assert js.status_pill("scored", match_group="new") == ("New", "")
    assert js.status_pill("scored", match_group="other") == ("", "")
    assert js.status_pill("manual_review", match_group="check") == ("Check this one", "")
    # A kept briefing is its own pill whatever the group says.
    assert js.status_pill("scored", has_briefing=True, match_group="other") == ("Briefing ready", "accent")


@pytest.mark.parametrize("stage", [s for s in js.STAGES if s != "scored"])
def test_match_group_other_changes_only_the_scored_pill(stage):
    assert js.status_pill(stage, match_group="other") == js.status_pill(stage)


@pytest.mark.parametrize("stage", [s for s in js.STAGES if s != "rejected"])
def test_set_aside_changes_only_the_rejected_pill(stage):
    assert js.status_pill(stage, set_aside=True) == js.status_pill(stage)


def test_end_step_names_a_job_findajob_set_aside():
    label, _when, _reason = js.end_step(
        [], "rejected", "2026-03-18 09:00:00", synthetic=False, dupe=False, reject_reason="", set_aside=True
    )
    assert label == "findajob set this one aside"
    assert plain_copy_problems(label) == []


def test_end_step_set_aside_is_off_by_default_and_a_duplicate_keeps_its_label():
    args = ([], "rejected", "2026-03-18 09:00:00")
    plain = js.end_step(*args, synthetic=False, dupe=False, reject_reason="")
    assert plain is not None and plain[0] == "You passed"
    dupe = js.end_step(*args, synthetic=False, dupe=True, reject_reason="", set_aside=True)
    assert dupe is not None and dupe[0] == "Already listed"
    open_stage = js.end_step([], "scored", None, synthetic=False, dupe=False, reject_reason="", set_aside=True)
    assert open_stage is None


# ── history from audit_log ─────────────────────────────────────────────────────


def test_load_stage_history_reads_both_timestamp_formats(tmp_path):
    init_test_db(tmp_path / "pipeline.db")
    conn = _conn(tmp_path / "pipeline.db")
    conn.executemany(
        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at, changed_by) "
        "VALUES (?,?,?,?,?,?)",
        [
            ("j1", "stage", "scored", "briefing_ready", "2026-03-10 14:00:00", "web"),
            ("j1", "stage", "briefing_ready", "materials_drafted", "2026-03-11T09:30:00+00:00", "system"),
            ("j1", "status", "active", "applied", "2026-03-12 10:00:00", "web"),
            ("j2", "stage", "scored", "applied", "2026-03-12 10:00:00", "web"),
        ],
    )
    conn.commit()
    got = js.load_stage_history(conn, "j1")
    assert [(c.stage, c.changed_by) for c in got] == [("briefing_ready", "web"), ("materials_drafted", "system")]
    assert got[0].at == datetime(2026, 3, 10, 14, 0, tzinfo=UTC)
    assert got[1].at == datetime(2026, 3, 11, 9, 30, tzinfo=UTC)
    assert js.load_stage_history(conn, "nobody") == []


def _conn(db):
    import sqlite3

    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    return conn


# ── replay ─────────────────────────────────────────────────────────────────────


def test_a_no_history_scored_has_no_milestones():
    assert _milestones([], "scored") == {}


def test_b_full_path_dates_are_the_row_times():
    hist = _hist(
        ("prep_in_progress", _at(10, 8)),
        ("briefing_ready", _at(10, 9)),
        ("materials_drafted", _at(11)),
        ("applied", _at(12)),
        ("interview", _at(15)),
        ("offer", _at(18)),
    )
    got = _milestones(hist, "offer", stage_updated="2026-03-18 12:00:00")
    assert list(got) == ["researched", "drafts", "applied", "interviewing", "offer"]
    assert got["researched"] == _at(10, 9)
    assert got["drafts"] == _at(11)
    assert got["applied"] == _at(12)
    assert got["interviewing"] == _at(15)
    assert got["offer"] == _at(18)


def test_c_apply_then_unapply_drops_applied():
    hist = _hist(
        ("briefing_ready", _at(10)),
        ("materials_drafted", _at(11)),
        ("applied", _at(12)),
        ("materials_drafted", _at(13)),
    )
    got = _milestones(hist, "materials_drafted", stage_updated="2026-03-13 12:00:00", has_drafts=True)
    assert "applied" not in got
    assert got["drafts"] == _at(11)  # a move back does not re-date the step it returns to
    assert got["researched"] == _at(10)


def test_d_apply_unapply_apply_latest_wins():
    hist = _hist(
        ("briefing_ready", _at(10)),
        ("materials_drafted", _at(11)),
        ("applied", _at(12)),
        ("materials_drafted", _at(13)),
        ("applied", _at(14)),
    )
    got = _milestones(hist, "applied", stage_updated="2026-03-14 12:00:00")
    assert got["applied"] == _at(14)


def test_e_applied_without_history_uses_documents_and_stage_updated():
    got = _milestones([], "applied", stage_updated="2026-03-18 09:00:00", has_briefing=True)
    assert list(got) == ["researched", "applied"]
    assert got["researched"] is None
    assert got["applied"] == datetime(2026, 3, 18, 9, 0, tzinfo=UTC)
    assert "drafts" not in got


def test_f_not_selected_without_history_adds_applied_and_end_step():
    got = _milestones([], "not_selected", stage_updated="2026-03-18T09:00:00+00:00")
    assert list(got) == ["applied"]
    assert got["applied"] is None
    end = js.end_step([], "not_selected", "2026-03-18T09:00:00+00:00", synthetic=False, dupe=False, reject_reason="")
    assert end is not None
    assert end[0] == "They passed"
    assert end[1] == datetime(2026, 3, 18, 9, 0, tzinfo=UTC)


def test_g_regenerate_drops_drafts():
    hist = _hist(
        ("briefing_ready", _at(10)),
        ("materials_drafted", _at(11)),
        ("prep_in_progress", _at(12, 8)),
        ("briefing_ready", _at(12, 9)),
    )
    got = _milestones(hist, "briefing_ready", stage_updated="2026-03-12 09:00:00")
    assert list(got) == ["researched"]
    assert got["researched"] == _at(10)  # a move back does not re-date the step it returns to


def test_h_unapplied_interview_with_pack_keeps_interviewing_undated():
    hist = _hist(
        ("briefing_ready", _at(10)),
        ("materials_drafted", _at(11)),
        ("applied", _at(12)),
        ("interview", _at(15)),
        ("applied", _at(16)),
    )
    got = _milestones(hist, "applied", stage_updated="2026-03-16 12:00:00", has_interview_pack=True)
    assert list(got) == ["researched", "drafts", "applied", "interviewing"]
    assert got["interviewing"] is None
    assert got["applied"] == _at(12)  # un-interview is a move back: Applied keeps its own date


def test_promote_from_backup_keeps_the_first_applied_date():
    hist = _hist(
        ("briefing_ready", _at(10)),
        ("materials_drafted", _at(11)),
        ("applied", _at(12)),
        ("withdrawn_fallback", _at(13)),
        ("applied", _at(14)),
    )
    got = _milestones(hist, "applied", stage_updated="2026-03-14 12:00:00")
    assert got["applied"] == _at(12)


def test_a_step_without_a_date_takes_the_date_of_a_move_back_to_it():
    # No row ever dated Applied (documents filled it in), so the later row dates it.
    hist = _hist(("interview", _at(15)), ("applied", _at(16)))
    got = _milestones(hist, "applied", stage_updated="2026-03-16 12:00:00")
    assert got["applied"] == _at(16)


def test_closed_stages_change_nothing_in_the_replay():
    hist = _hist(
        ("briefing_ready", _at(10)),
        ("materials_drafted", _at(11)),
        ("applied", _at(12)),
        ("rejected", _at(13)),
        ("waitlisted", _at(14)),
    )
    got = _milestones(hist, "waitlisted", stage_updated="2026-03-14 12:00:00")
    assert list(got) == ["researched", "drafts", "applied"]
    assert got["applied"] == _at(12)


def test_withdrawn_adds_applied_without_a_date():
    got = _milestones([], "withdrawn", stage_updated="2026-03-18 09:00:00")
    assert got == {"applied": None}
    got = _milestones([], "withdrawn_fallback", stage_updated="2026-03-18 09:00:00")
    assert got == {"applied": None}


def test_milestones_below_the_current_one_are_not_invented():
    got = _milestones([], "interview", stage_updated="2026-03-18 09:00:00")
    assert list(got) == ["interviewing"]


def test_documents_add_researched_and_drafts_without_dates():
    got = _milestones([], "scored", has_briefing=True, has_drafts=True)
    assert got == {"researched": None, "drafts": None}


# ── current step ───────────────────────────────────────────────────────────────


def _step_keys(**kw):
    return js.build_steps(
        created_at="2026-03-10T14:00:00+00:00",
        why="",
        milestones=kw.pop("milestones"),
        end=kw.pop("end", None),
        synthetic=False,
        sent_on=None,
        **kw,
    )


@pytest.mark.parametrize(
    ("stage", "key"),
    [
        ("scored", None),
        ("briefing_ready", "researched"),
        ("prep_in_progress", "researched"),
        ("materials_drafted", "drafts"),
        ("applied", "applied"),
        ("response_received", "applied"),
        ("interview", "interviewing"),
        ("offer", "offer"),
        ("rejected", "end"),
        ("not_selected", "end"),
        ("withdrawn", "end"),
        ("withdrawn_fallback", "end"),
        ("waitlisted", "end"),
    ],
)
def test_current_step_key(stage, key):
    assert js.current_step_key(stage) == key


def test_current_step_is_the_step_for_the_stage_not_the_last_one():
    steps = _step_keys(
        milestones={"researched": None, "drafts": None, "applied": None, "interviewing": None},
        current_key="applied",
    )
    assert [s.key for s in steps if s.current] == ["applied"]


def test_current_step_falls_back_to_the_last_step():
    steps = _step_keys(milestones={"researched": None, "drafts": None}, current_key="applied")
    assert [s.key for s in steps if s.current] == ["drafts"]
    steps = _step_keys(milestones={"researched": None})
    assert [s.key for s in steps if s.current] == ["researched"]


# ── end step ───────────────────────────────────────────────────────────────────


def test_end_step_none_for_open_stages():
    for stage in ("scored", "briefing_ready", "materials_drafted", "applied", "interview", "offer"):
        assert js.end_step([], stage, "2026-03-18 09:00:00", synthetic=False, dupe=False, reject_reason="") is None


def test_end_step_uses_latest_row_into_the_current_stage():
    hist = _hist(("rejected", _at(10)), ("scored", _at(11)), ("rejected", _at(14)))
    label, when, reason = js.end_step(
        hist, "rejected", "2026-03-18 09:00:00", synthetic=False, dupe=False, reject_reason="Geography"
    )  # type: ignore[misc]
    assert label == "You passed"
    assert when == _at(14)
    assert reason == "Geography"


def test_end_step_dupe_and_blank_reason():
    label, when, reason = js.end_step(
        [], "rejected", "2026-03-18 09:00:00", synthetic=False, dupe=True, reject_reason=""
    )  # type: ignore[misc]
    assert label == "Already listed"
    assert when == datetime(2026, 3, 18, 9, 0, tzinfo=UTC)
    assert reason == ""


def test_end_step_labels_for_every_closed_stage():
    wanted = {
        "rejected": "You passed",
        "not_selected": "They passed",
        "withdrawn": "Withdrew",
        "withdrawn_fallback": "Backup",
        "waitlisted": "Later",
    }
    for stage, label in wanted.items():
        got = js.end_step([], stage, None, synthetic=False, dupe=False, reject_reason="  ")
        assert got is not None and got[0] == label and got[1] is None and got[2] == ""


# ── dates ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("raw", ["2026-03-10T14:00:00+00:00", "2026-03-10 14:00:00"])
def test_both_stored_formats_read_as_mar_10(raw):
    from findajob.timeutil import parse_utc

    assert js.format_day(parse_utc(raw), tz="UTC", today=TODAY) == "Mar 10"


def test_day_is_in_the_local_zone():
    from findajob.timeutil import parse_utc

    dt = parse_utc("2026-03-10 03:30:00")
    assert js.format_day(dt, tz="America/Los_Angeles", today=TODAY) == "Mar 9"


def test_prior_year_shows_the_year():
    assert js.format_day(_at(10, year=2025), tz="UTC", today=TODAY) == "Mar 10, 2025"


def test_format_day_none_is_empty():
    assert js.format_day(None, tz="UTC", today=TODAY) == ""


def test_format_day_default_today_is_the_current_year():
    now = datetime.now(UTC)
    assert js.format_day(now, tz="UTC") == f"{now:%b} {now.day}"


# ── header wording ─────────────────────────────────────────────────────────────


def test_display_title_strips_spec_only_when_synthetic():
    assert js.display_title("[SPEC] Grant Writer", True) == "Grant Writer"
    assert js.display_title("[SPEC] Grant Writer", False) == "[SPEC] Grant Writer"
    assert js.display_title("Grant Writer", True) == "Grant Writer"
    assert js.display_title(None, True) == ""


def test_where_line():
    assert js.where_line("Lakeside Supply", "Springfield", "Hybrid") == "Lakeside Supply · Springfield · Hybrid"
    assert js.where_line("Lakeside Supply", "Springfield", "Remote") == "Lakeside Supply · Springfield · Remote"
    assert js.where_line("Lakeside Supply", "Springfield", "Onsite") == "Lakeside Supply · Springfield · On-site"
    assert js.where_line("Lakeside Supply", "", "Unknown") == "Lakeside Supply"
    assert js.where_line("Lakeside Supply", None, None) == "Lakeside Supply"
    assert js.where_line("", "  ", "") == ""
    assert js.where_line("", "Springfield", "Hybrid") == "Springfield · Hybrid"
    # The work arrangement is not repeated when the location already says it.
    assert js.where_line("Lakeside Supply", "Remote", "Remote") == "Lakeside Supply · Remote"
    assert js.where_line("Lakeside Supply", "Remote, US", "Remote") == "Lakeside Supply · Remote, US"
    hybrid_place = js.where_line("Lakeside Supply", "Springfield (Hybrid)", "Hybrid")
    assert hybrid_place == "Lakeside Supply · Springfield (Hybrid)"


@pytest.mark.parametrize(
    "text",
    [
        "Hard reject — title is outside candidate domain.",
        "Excluded employer — user opted out of this company.",
        "Location mismatch — the posting is outside the candidate's target locations.",
        "Title is directionally in-domain. JD unavailable — scored 5 per policy.",
        "LLM failed + title is outside candidate domain.",
    ],
)
def test_why_it_matched_drops_machine_text(text):
    assert js.why_it_matched(text, "", synthetic=False) == ""
    assert js.why_it_matched("", text, synthetic=True) == ""


def test_why_it_matched_picks_the_right_field():
    assert js.why_it_matched("Runs a warehouse team.", "note", synthetic=False) == "Runs a warehouse team."
    assert js.why_it_matched("ignored", "Reached out cold.", synthetic=True) == "Reached out cold."
    assert js.why_it_matched(None, None, synthetic=False) == ""


def test_found_on_covers_every_registered_adapter():
    for adapter in REGISTERED_ADAPTERS:
        assert js.found_on(adapter.source_label) != "A job site", adapter.source_label


def test_found_on_approved_names():
    assert js.found_on("jobsapi_linkedin") == "LinkedIn"
    assert js.found_on("gmail_linkedin") == "LinkedIn"
    assert js.found_on("jobsapi_indeed") == "Indeed"
    assert js.found_on("gmail_indeed") == "Indeed"
    assert js.found_on("jobsapi_bing") == "Bing"
    assert js.found_on("gmail_ziprecruiter") == "ZipRecruiter"
    assert js.found_on("gmail_google") == "Google Jobs"
    assert js.found_on("jsearch") == "Google Jobs"
    assert js.found_on("gmail_unknown") == "A job alert email"
    for label in ("greenhouse_json", "lever_json", "ashby_json", "workday_cxs", "gem_graphql"):
        assert js.found_on(label) == "The company's careers page"
    assert js.found_on("remotive_json") == "Remotive"
    assert js.found_on("remoteok_json") == "Remote OK"
    assert js.found_on("himalayas_json") == "Himalayas"
    assert js.found_on("jobicy_json") == "Jobicy"
    assert js.found_on("wwr_rss") == "We Work Remotely"
    assert js.found_on("hn_whoishiring") == "Hacker News"
    assert js.found_on("algora_bounties") == "Algora"
    assert js.found_on("web_manual") == "You added it"
    assert js.found_on("web_speculative") == "You found it through outreach"
    assert js.found_on("zzz") == "A job site"
    assert js.found_on(None) == "A job site"
    assert js.found_on("") == "A job site"


# ── steps ──────────────────────────────────────────────────────────────────────


def _steps(milestones, end=None, *, created="2026-03-09 08:00:00", why="Runs a warehouse team.", synthetic=False, **kw):
    return js.build_steps(
        created_at=created,
        why=why,
        milestones=milestones,
        end=end,
        synthetic=synthetic,
        sent_on=kw.pop("sent_on", None),
        tz="UTC",
        today=TODAY,
        **kw,
    )


def test_found_step_alone_is_current():
    steps = _steps({})
    assert [s.key for s in steps] == ["found"]
    assert steps[0].title == "Found Mar 9"
    assert steps[0].text == "Runs a warehouse team."
    assert steps[0].current is True


def test_found_without_a_date_drops_the_day():
    assert _steps({}, created=None)[0].title == "Found"


def test_found_accepts_a_datetime():
    assert _steps({}, created=_at(9))[0].title == "Found Mar 9"


def test_full_story_titles_and_current_flag():
    ms = {
        "researched": _at(10),
        "drafts": _at(11),
        "applied": _at(12),
        "interviewing": _at(15),
        "offer": _at(18),
    }
    steps = _steps(ms)
    assert [s.key for s in steps] == ["found", "researched", "drafts", "applied", "interviewing", "offer"]
    assert [s.title for s in steps] == [
        "Found Mar 9",
        "Researched Mar 10",
        "Drafts written Mar 11",
        "Applied Mar 12",
        "Interviewing Mar 15",
        "Offer Mar 18",
    ]
    assert [s.current for s in steps] == [False] * 5 + [True]


def test_outreach_title_when_synthetic():
    steps = _steps({"applied": _at(12)}, synthetic=True)
    assert steps[-1].title == "Outreach Mar 12"


def test_applied_text_uses_sent_on_else_the_applied_date():
    ms = {"applied": _at(12)}
    assert _steps(ms)[-1].text == "Sent on Mar 12. Edits here don't change what they received."
    assert (
        _steps(ms, sent_on=date(2026, 3, 11))[-1].text == "Sent on Mar 11. Edits here don't change what they received."
    )
    assert _steps({"applied": None})[-1].text == "Edits here don't change what they received."
    assert _steps({"applied": None})[-1].title == "Applied"


def test_end_step_is_last_and_current():
    end = ("They passed", _at(20), "")
    steps = _steps({"applied": _at(12)}, end)
    assert [s.key for s in steps][-1] == "end"
    assert steps[-1].title == "They passed Mar 20"
    assert steps[-1].current is True
    assert not any(s.current for s in steps[:-1])


def test_end_step_carries_the_reason_as_text_and_drops_a_missing_day():
    end = ("You passed", None, "Geography")
    last = _steps({}, end)[-1]
    assert last.title == "You passed"
    assert last.text == "Geography"


def test_documents_attach_to_their_step():
    docs = {"researched": ["briefing"], "drafts": ["resume"], "interviewing": ["pack"], "other": ["x"]}
    steps = _steps({"researched": _at(10), "drafts": _at(11), "interviewing": _at(15)}, docs_by_step=docs)
    by_key = {s.key: s for s in steps}
    assert by_key["researched"].documents == ["briefing"]
    assert by_key["drafts"].documents == ["resume"]
    assert by_key["interviewing"].documents == ["pack"]
    assert by_key["found"].documents == []
    assert by_key["found"].extra == {}


def test_every_scenario_step_is_plain_language():
    scenarios = [
        _steps({}),
        _steps({"researched": None, "drafts": None, "applied": None, "interviewing": None, "offer": None}),
        _steps({"applied": _at(12)}, ("Withdrew", _at(14), "Took another job")),
        _steps({"applied": _at(12)}, ("They passed", None, ""), synthetic=True),
        _steps({"applied": _at(12)}, ("Already listed", _at(13), "")),
        _steps({"researched": _at(10)}, ("Later", _at(11), ""), sent_on=date(2025, 12, 1)),
    ]
    for steps in scenarios:
        for step in steps:
            assert plain_copy_problems(step.title) == [], step.title
            assert plain_copy_problems(step.text) == [], step.text


def test_work_mode():
    assert js.work_mode("Remote", "Remote") == ""  # the place already says it
    assert js.work_mode("hybrid", "Springfield") == "Hybrid"
    assert js.work_mode("Onsite", "Springfield") == "On-site"
    assert js.work_mode("On-site", "Springfield") == "On-site"
    assert js.work_mode("Unknown", "Springfield") == ""
    assert js.work_mode(None, None) == ""
    assert js.work_mode("Remote", "Remote, US") == ""
    assert "Unknown" not in js.work_mode("Unknown", "Springfield")


@pytest.mark.parametrize(
    ("created_at", "want"),
    [
        ("2026-03-20T09:00:00+00:00", "Found today"),
        ("2026-03-19T09:00:00+00:00", "Found yesterday"),
        ("2026-03-18T09:00:00+00:00", "Found 2 days ago"),
        ("2026-03-10T09:00:00+00:00", "Found 10 days ago"),
        ("2026-03-25T09:00:00+00:00", "Found today"),  # a future stamp clamps to today
        (datetime(2026, 3, 19, 9, 0, tzinfo=UTC), "Found yesterday"),
        (None, ""),
        ("", ""),
        ("not a date", ""),
    ],
)
def test_found_ago(created_at, want, monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    assert js.found_ago(created_at, today=TODAY) == want


@pytest.mark.parametrize(
    ("moment", "want"),
    [
        ("2026-03-20T09:00:00+00:00", "today"),
        ("2026-03-19T23:59:00+00:00", "yesterday"),
        ("2026-03-08 09:00:00", "12 days ago"),  # the audit log's own format
        ("2026-03-25T09:00:00+00:00", "today"),  # a future stamp clamps to today
        (datetime(2026, 3, 18, 9, 0, tzinfo=UTC), "2 days ago"),
        (None, ""),
        ("", ""),
        ("not a date", ""),
    ],
)
def test_days_ago(moment, want, monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    assert js.days_ago(moment, today=TODAY) == want


def test_days_ago_counts_days_in_the_stacks_zone(monkeypatch):
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    assert js.days_ago("2026-03-20T02:00:00+00:00", today=TODAY) == "yesterday"
    assert js.days_ago("2026-03-20T02:00:00+00:00", today=TODAY, tz="UTC") == "today"


def test_found_ago_is_found_plus_days_ago(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    for moment in ("2026-03-20T09:00:00+00:00", "2026-03-19T09:00:00+00:00", "2026-03-08T09:00:00+00:00", "x"):
        ago = js.days_ago(moment, today=TODAY)
        assert js.found_ago(moment, today=TODAY) == (f"Found {ago}" if ago else "")


def test_found_ago_counts_days_in_the_stacks_zone(monkeypatch):
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    # 02:00 UTC on the 20th is the evening of the 19th in Los Angeles: yesterday, not today.
    assert js.found_ago("2026-03-20T02:00:00+00:00", today=TODAY) == "Found yesterday"
