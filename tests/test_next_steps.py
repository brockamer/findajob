"""The Next steps job rules (#1404, Task 2): decide, research done, drafts, researching, interviewing, no reply.

Every job here is fictional. The rules are plain functions over a connection, so these tests seed
rows with ``tests/job_page_seed`` and read the cards back, and pin each count to the All jobs chip it
must agree with (``all_jobs.counts``).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from datetime import date, timedelta
from pathlib import Path

import pytest

from findajob.web import all_jobs, job_documents, new_matches, next_steps, return_to
from tests.job_page_seed import add_stage, make_base, make_folder, seed_job

TODAY = date(2026, 3, 30)
BRIEFING = "Pat Doe Briefing - Lakeside Supply - Operations Coordinator - 20260310.md"
PREP_PACK = "Pat Doe Lakeside Supply Interview Prep - 20260310.md"


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def db(base: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


def _task(base: Path, job_id: str, kind: str, status: str = "running") -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES (?, ?, ?)", (job_id, kind, status))
        conn.commit()
    finally:
        conn.close()


def _kept(db: sqlite3.Connection) -> frozenset[str]:
    return new_matches.kept_briefing_fingerprints(db)


def _applied(base: Path, fingerprint: str, days_ago: int, **cols: object) -> str:
    """An ``applied`` job whose newest applied audit row is ``days_ago`` days before TODAY."""
    at = f"{(TODAY - timedelta(days=days_ago)).isoformat()} 12:00:00"
    job_id = seed_job(base, fingerprint=fingerprint, stage="applied", stage_updated=at, **cols)
    add_stage(base, job_id, "applied", at=at, old="materials_drafted")
    return job_id


def _keys(steps: Sequence[next_steps.Step]) -> list[str]:
    return [s.key for s in steps]


# ── Decide (D5) ───────────────────────────────────────────────────────────────


def test_decide_step_counts_strong_good_and_check_and_equals_the_new_chip(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="s9", relevance_score=9)
    seed_job(base, fingerprint="s8", relevance_score=8)
    seed_job(base, fingerprint="g7", relevance_score=7)
    seed_job(base, fingerprint="f6", relevance_score=6)  # fair: not a new match
    seed_job(base, fingerprint="mr", stage="manual_review", relevance_score=None)
    # Three scored 9s that are NOT new matches: a duplicate, a kept briefing, a running prep task.
    seed_job(base, fingerprint="d9", relevance_score=9, dupe_of="s9")
    kept_folder = make_folder(base, "kept", {BRIEFING: "# Briefing\nText"})
    seed_job(base, fingerprint="k9", relevance_score=9, prep_folder_path=str(kept_folder))
    running = seed_job(base, fingerprint="r9", relevance_score=9)
    _task(base, running, "prep")
    kept = _kept(db)

    step = next_steps.decide_step(db, kept)

    assert step is not None
    # Expected N from the seeds: s9, s8 (strong) and g7 (good) = 3. f6 is fair, mr is a check card,
    # and d9, k9 and r9 are each excluded by one rule.
    assert step.title == "Decide on 3 new matches"
    assert step.line == "2 strong, 1 good. 1 more needs a look."
    assert "fair" not in step.line
    assert step.kind == next_steps.DECIDE
    assert step.actions == (next_steps.Action("Start deciding", return_to.DECIDE_PATH, "primary"),)
    # One rule with the chip: N is the New chip's count, and the check group never changes it.
    assert all_jobs.counts(db, kept=kept)["new"] == 3
    assert len([i for i in new_matches.load_queue(db) if i.group == "match"]) == 3
    assert "Decide on 6 new matches" not in step.title
    assert "Decide on 4 new matches" not in step.title


def test_decide_step_wording_for_one_match_and_for_check_only(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="g7", relevance_score=7)
    one = next_steps.decide_step(db, _kept(db))
    assert one is not None
    assert one.title == "Decide on 1 new match"
    assert one.line == "1 good."
    assert "more need" not in one.line

    seed_job(base, fingerprint="m1", stage="manual_review", relevance_score=None)
    seed_job(base, fingerprint="m2", stage="manual_review", relevance_score=None)
    many = next_steps.decide_step(db, _kept(db))
    assert many is not None
    assert many.line == "1 good. 2 more need a look."
    assert "needs" not in many.line


def test_decide_step_with_only_check_cards(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="m1", stage="manual_review", relevance_score=None)
    one = next_steps.decide_step(db, _kept(db))
    assert one is not None
    assert one.title == "Have a look at 1 job"
    assert one.line == "findajob wasn't sure about this one."
    assert "Decide on" not in one.title

    seed_job(base, fingerprint="m2", stage="manual_review", relevance_score=None)
    two = next_steps.decide_step(db, _kept(db))
    assert two is not None
    assert two.title == "Have a look at 2 jobs"
    assert two.line == "findajob wasn't sure about these."
    assert "this one" not in two.line


def test_decide_step_is_none_with_nothing_in_the_queue(base: Path, db: sqlite3.Connection) -> None:
    assert next_steps.decide_step(db, _kept(db)) is None
    seed_job(base, fingerprint="f6", relevance_score=6)
    seed_job(base, fingerprint="rj", stage="rejected", relevance_score=9)
    assert next_steps.decide_step(db, _kept(db)) is None


def test_decide_step_drops_a_zero_part(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="s9", relevance_score=9)
    step = next_steps.decide_step(db, _kept(db))
    assert step is not None
    assert step.line == "1 strong."
    assert "good" not in step.line


# ── Ready split (D7) ──────────────────────────────────────────────────────────


def _seed_ready_split(base: Path) -> dict[str, str]:
    ids = {
        "rd": seed_job(base, fingerprint="rd", stage="briefing_ready", stage_updated="2026-03-10 09:00:00"),
        "dr": seed_job(base, fingerprint="dr", stage="materials_drafted", stage_updated="2026-03-11 09:00:00"),
    }
    folder = make_folder(base, "kept", {BRIEFING: "# Briefing\nText"})
    ids["sc"] = seed_job(
        base,
        fingerprint="sc",
        stage="scored",
        relevance_score=8,
        prep_folder_path=str(folder),
        stage_updated="2026-03-12 09:00:00",
    )
    ids["wr"] = seed_job(base, fingerprint="wr", stage="briefing_ready", stage_updated="2026-03-13 09:00:00")
    _task(base, ids["wr"], "prep")  # a --phase=all run: Phase B still running at briefing_ready
    ids["dup"] = seed_job(base, fingerprint="dup", stage="briefing_ready", dupe_of="rd")
    return ids


def test_ready_split_sums_to_the_ready_chip(base: Path, db: sqlite3.Connection) -> None:
    _seed_ready_split(base)
    kept = _kept(db)

    ready = next_steps.ready_steps(db, kept)
    writing = ready.writing

    assert _keys(ready.research_done) == ["rd", "sc"]
    assert _keys(ready.drafts) == ["dr"]
    assert _keys(writing) == ["wr"]
    assert writing[0].title == "Writing drafts for Lakeside Supply"
    assert _keys(next_steps.researching_steps(db, kept, writing)) == ["wr"]
    assert len(ready.research_done) + len(ready.drafts) + len(writing) == all_jobs.counts(db, kept=kept)["ready"]
    # A duplicate is in no card, and a card is in one kind only.
    every = _keys(ready.research_done) + _keys(ready.drafts) + _keys(writing)
    assert "dup" not in every
    assert len(every) == len(set(every))
    assert "wr" not in _keys(ready.research_done)


def test_ready_cards_wording_and_buttons(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="rd", stage="briefing_ready")
    seed_job(base, fingerprint="dr", stage="materials_drafted")
    ready = next_steps.ready_steps(db, _kept(db))

    done = ready.research_done[0]
    assert done.kind == next_steps.RESEARCH_DONE
    assert done.title == "Research done: Lakeside Supply"
    assert done.line == "Operations Coordinator. Read the briefing, then decide whether to write the application."
    assert done.actions == (next_steps.Action("Read briefing", return_to.job_page_url("rd"), "primary"),)

    drafts = ready.drafts[0]
    assert drafts.kind == next_steps.DRAFTS
    assert drafts.title == "Drafts ready for Lakeside Supply"
    assert drafts.line == (
        "Operations Coordinator. Review the resume and cover letter, send them, then mark it applied."
    )
    assert drafts.actions == (next_steps.Action("Review and send", return_to.job_page_url("dr"), "primary"),)
    assert "Read briefing" not in [a.label for a in drafts.actions]


def test_ready_cards_are_ordered_oldest_waiting_first_then_by_id(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="new", stage="materials_drafted", stage_updated="2026-03-20 09:00:00")
    seed_job(base, fingerprint="old", stage="materials_drafted", stage_updated="2026-03-10 09:00:00")
    seed_job(base, fingerprint="mid", stage="materials_drafted", stage_updated="2026-03-15 09:00:00")
    ready = next_steps.ready_steps(db, _kept(db))
    assert _keys(ready.drafts) == ["old", "mid", "new"]
    assert _keys(ready.drafts) != ["new", "mid", "old"]


def test_more_than_three_of_a_kind_become_one_summary_card(base: Path, db: sqlite3.Connection) -> None:
    for n in range(4):
        seed_job(base, fingerprint=f"d{n}", stage="materials_drafted", stage_updated=f"2026-03-1{n} 09:00:00")
    ready = next_steps.ready_steps(db, _kept(db))
    assert len(ready.drafts) == 1
    summary = ready.drafts[0]
    assert summary.title == "Drafts ready for 4 jobs"
    assert summary.actions == (next_steps.Action("See them", all_jobs.view_url("ready"), "primary"),)
    assert "Lakeside Supply" not in summary.title

    # Exactly three stay per-job cards.
    conn = sqlite3.connect(base / "pipeline.db")
    conn.execute("DELETE FROM jobs WHERE fingerprint = 'd3'")
    conn.commit()
    conn.close()
    three = next_steps.ready_steps(db, _kept(db))
    assert _keys(three.drafts) == ["d0", "d1", "d2"]
    assert all(a.href == return_to.job_page_url(s.key) for s in three.drafts for a in s.actions)


def test_research_done_summary(base: Path, db: sqlite3.Connection) -> None:
    for n in range(5):
        seed_job(base, fingerprint=f"r{n}", stage="briefing_ready")
    ready = next_steps.ready_steps(db, _kept(db))
    assert [s.title for s in ready.research_done] == ["Research done for 5 jobs"]
    assert ready.research_done[0].actions == (next_steps.Action("See them", all_jobs.view_url("ready"), "primary"),)
    assert ready.drafts == ()


# ── Researching (D7) ──────────────────────────────────────────────────────────


def test_researching_cards_say_researching_or_writing_drafts(base: Path, db: sqlite3.Connection) -> None:
    plain = seed_job(base, fingerprint="p1", stage="prep_in_progress", stage_updated="2026-03-10 09:00:00")
    phase_b = seed_job(base, fingerprint="p2", stage="prep_in_progress", stage_updated="2026-03-11 09:00:00")
    _task(base, plain, "prep")
    _task(base, phase_b, "prep_phase_b")
    kept = _kept(db)

    cards = next_steps.researching_steps(db, kept)

    assert [(s.key, s.title) for s in cards] == [
        ("p1", "Researching Lakeside Supply"),
        ("p2", "Writing drafts for Lakeside Supply"),
    ]
    assert cards[0].line == "Operations Coordinator. This page updates when it's done."
    assert cards[0].kind == next_steps.RESEARCHING
    assert [a.label for a in cards[0].actions] == ["Open"]
    assert cards[0].actions[0].kind != "primary"  # nothing is asked of the user
    assert len(cards) == all_jobs.counts(db, kept=kept)["researching"]
    assert "Writing drafts for" not in cards[0].title


def test_researching_with_no_task_still_reads_researching(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="p1", stage="prep_in_progress")
    _task(base, "id-p1", "prep_phase_b", status="succeeded")  # a finished task is not "writing drafts"
    (card,) = next_steps.researching_steps(db, _kept(db))
    assert card.title == "Researching Lakeside Supply"
    assert "Writing" not in card.title


def test_researching_summary_over_three(base: Path, db: sqlite3.Connection) -> None:
    for n in range(4):
        seed_job(base, fingerprint=f"p{n}", stage="prep_in_progress")
    (summary,) = next_steps.researching_steps(db, _kept(db))
    assert summary.title == "Researching 4 jobs"
    assert summary.actions == (next_steps.Action("See them", all_jobs.view_url("researching"), "ghost"),)
    assert "Lakeside Supply" not in summary.title


# ── Interviewing (D8) ─────────────────────────────────────────────────────────


def _interview_job(base: Path, fingerprint: str, files: dict[str, str] | None, **cols: object) -> str:
    folder = make_folder(base, f"co-{fingerprint}", files) if files is not None else None
    return seed_job(
        base,
        fingerprint=fingerprint,
        stage="interview",
        prep_folder_path=str(folder) if folder else None,
        stage_updated="2026-03-20 09:00:00",
        **cols,
    )


def test_interviewing_with_a_prep_pack(base: Path, db: sqlite3.Connection) -> None:
    _interview_job(base, "ip", {PREP_PACK: "Questions to expect."})
    kept = _kept(db)

    (card,) = next_steps.interviewing_steps(db, kept, base / "companies")

    assert card.kind == next_steps.INTERVIEWING
    assert card.title == "Interviewing at Lakeside Supply"
    assert card.line == "Operations Coordinator. Your prep pack is ready."
    assert card.actions == (next_steps.Action("Open prep pack", return_to.job_page_url("ip"), "primary"),)
    assert (
        len([c for c in next_steps.interviewing_steps(db, kept, base / "companies")])
        == (all_jobs.counts(db, kept=kept)["interviewing"])
    )


def test_interviewing_while_the_notes_are_being_written(base: Path, db: sqlite3.Connection) -> None:
    job_id = _interview_job(base, "iw", {BRIEFING: "# Briefing"})
    _task(base, job_id, "interview_prep")

    (card,) = next_steps.interviewing_steps(db, _kept(db), base / "companies")

    assert card.line == "Operations Coordinator. findajob is writing your interview notes."
    assert card.actions == (next_steps.Action("Open", return_to.job_page_url("iw"), "primary"),)
    assert "prep pack" not in card.line


def test_interviewing_with_neither(base: Path, db: sqlite3.Connection) -> None:
    _interview_job(base, "in", None)
    (card,) = next_steps.interviewing_steps(db, _kept(db), base / "companies")
    assert card.line == "Operations Coordinator."
    assert [a.label for a in card.actions] == ["Open"]
    assert "ready" not in card.line


def test_interviewing_with_an_unreadable_folder_is_not_an_error(
    base: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _interview_job(base, "iu", {PREP_PACK: "Questions."})

    def _boom(folder: Path) -> list[tuple[str, float]]:
        raise OSError("unreadable")

    monkeypatch.setattr(job_documents, "list_folder", _boom)
    (card,) = next_steps.interviewing_steps(db, _kept(db), base / "companies")
    assert card.line == "Operations Coordinator."
    assert "prep pack" not in card.line


def test_interviewing_is_newest_first_and_summarises_over_three(base: Path, db: sqlite3.Connection) -> None:
    for n in range(3):
        _interview_job(base, f"i{n}", None)
        conn = sqlite3.connect(base / "pipeline.db")
        conn.execute("UPDATE jobs SET stage_updated = ? WHERE fingerprint = ?", (f"2026-03-1{n} 09:00:00", f"i{n}"))
        conn.commit()
        conn.close()
    three = next_steps.interviewing_steps(db, _kept(db), base / "companies")
    assert _keys(three) == ["i2", "i1", "i0"]

    _interview_job(base, "i3", None)
    (summary,) = next_steps.interviewing_steps(db, _kept(db), base / "companies")
    assert summary.title == "Interviewing at 4 companies"
    assert summary.actions == (next_steps.Action("See them", all_jobs.view_url("interviewing"), "primary"),)
    assert "Lakeside Supply" not in summary.title


# ── No reply (D6) ─────────────────────────────────────────────────────────────


def test_no_reply_only_inside_the_window(base: Path, db: sqlite3.Connection) -> None:
    for days in (13, 14, 21, 22):
        _applied(base, f"a{days}", days)
    cards = next_steps.no_reply_steps(db, _kept(db), TODAY)
    assert sorted(_keys(cards)) == ["a14", "a21"]
    assert "a13" not in _keys(cards)
    assert "a22" not in _keys(cards)
    by_key = {s.key: s for s in cards}
    assert by_key["a14"].title == "No reply from Lakeside Supply in 14 days"
    assert by_key["a21"].title == "No reply from Lakeside Supply in 21 days"
    assert by_key["a14"].line == "Operations Coordinator. Follow up, or record that they passed."
    assert by_key["a14"].actions == (next_steps.Action("Open", return_to.job_page_url("a14"), "primary"),)
    assert (next_steps.NO_REPLY_MIN_DAYS, next_steps.NO_REPLY_MAX_DAYS) == (14, 21)


def test_no_reply_ignores_a_reply_an_interview_and_a_duplicate_but_keeps_outreach(
    base: Path, db: sqlite3.Connection
) -> None:
    _applied(base, "ok", 15)
    rr = _applied(base, "rr", 15)
    iv = _applied(base, "iv", 15)
    _applied(base, "dp", 15, dupe_of="ok")
    _applied(base, "so", 15, synthetic=1)
    conn = sqlite3.connect(base / "pipeline.db")
    conn.execute("UPDATE jobs SET stage = 'response_received' WHERE id = ?", (rr,))
    conn.execute("UPDATE jobs SET stage = 'interview' WHERE id = ?", (iv,))
    conn.commit()
    conn.close()

    cards = next_steps.no_reply_steps(db, _kept(db), TODAY)

    assert sorted(_keys(cards)) == ["ok", "so"]
    for gone in ("rr", "iv", "dp"):
        assert gone not in _keys(cards)


def test_no_reply_falls_back_to_the_stage_change_time_without_an_audit_row(base: Path, db: sqlite3.Connection) -> None:
    seed_job(
        base, fingerprint="na", stage="applied", stage_updated=f"{(TODAY - timedelta(days=16)).isoformat()} 08:00:00"
    )
    seed_job(
        base, fingerprint="nb", stage="applied", stage_updated=f"{(TODAY - timedelta(days=3)).isoformat()} 08:00:00"
    )
    seed_job(base, fingerprint="nc", stage="applied", stage_updated=None)  # neither: no step
    cards = next_steps.no_reply_steps(db, _kept(db), TODAY)
    assert _keys(cards) == ["na"]
    assert cards[0].title == "No reply from Lakeside Supply in 16 days"
    assert "nb" not in _keys(cards)
    assert "nc" not in _keys(cards)


def test_no_reply_restarts_after_a_reapply(base: Path, db: sqlite3.Connection) -> None:
    job_id = _applied(base, "re", 30)  # applied 30 days ago ...
    add_stage(base, job_id, "applied", at=f"{(TODAY - timedelta(days=15)).isoformat()} 12:00:00")  # ... and again
    (card,) = next_steps.no_reply_steps(db, _kept(db), TODAY)
    assert card.title == "No reply from Lakeside Supply in 15 days"
    assert "30 days" not in card.title


def test_no_reply_most_days_first_and_summary_over_three(base: Path, db: sqlite3.Connection) -> None:
    _applied(base, "x15", 15)
    _applied(base, "x20", 20)
    _applied(base, "x17", 17)
    assert _keys(next_steps.no_reply_steps(db, _kept(db), TODAY)) == ["x20", "x17", "x15"]

    _applied(base, "x18", 18)
    (summary,) = next_steps.no_reply_steps(db, _kept(db), TODAY)
    assert summary.title == "No reply from 4 companies in two weeks"
    assert summary.actions == (next_steps.Action("See them", all_jobs.view_url("applied"), "primary"),)
    assert "Lakeside Supply" not in summary.title


# ── Shape ─────────────────────────────────────────────────────────────────────


def test_steps_are_frozen_plain_data() -> None:
    step = next_steps.Step(
        kind="decide", key="decide", title="t", line="l", actions=(next_steps.Action("Go", "/x/", "primary"),)
    )
    with pytest.raises(AttributeError):
        step.title = "other"  # type: ignore[misc]
    assert next_steps.PER_KIND_MAX == 3


# ── Review fixes ──────────────────────────────────────────────────────────────


def test_researching_summary_number_is_the_chips_and_writing_cards_follow(base: Path, db: sqlite3.Connection) -> None:
    for n in range(4):
        seed_job(base, fingerprint=f"p{n}", stage="prep_in_progress")
    ready = seed_job(base, fingerprint="wr", stage="briefing_ready")
    _task(base, ready, "prep")  # a --phase=all run: in the Ready chip, drafts being written
    kept = _kept(db)

    ready_cards = next_steps.ready_steps(db, kept)
    cards = next_steps.researching_steps(db, kept, ready_cards.writing)

    assert [c.title for c in cards] == ["Researching 4 jobs", "Writing drafts for Lakeside Supply"]
    assert all_jobs.counts(db, kept=kept)["researching"] == 4
    assert cards[0].actions == (next_steps.Action("See them", all_jobs.view_url("researching"), "ghost"),)
    assert "Researching 5 jobs" not in [c.title for c in cards]
    assert _keys(ready_cards.research_done) == []


def test_outreach_titles_never_show_the_internal_prefix(base: Path, db: sqlite3.Connection) -> None:
    _applied(base, "so", 15, synthetic=1, title="[SPEC] Operations Coordinator")
    seed_job(base, fingerprint="sd", stage="materials_drafted", synthetic=1, title="[SPEC] Office Manager")
    seed_job(base, fingerprint="sn", stage="applied", synthetic=1, title="[SPEC] Office Manager", company="")
    kept = _kept(db)

    (reply,) = next_steps.no_reply_steps(db, kept, TODAY)
    (drafts,) = next_steps.ready_steps(db, kept).drafts

    assert reply.line.startswith("Operations Coordinator.")
    assert drafts.line.startswith("Office Manager.")
    for card in (reply, drafts):
        assert "[SPEC]" not in card.title
        assert "[SPEC]" not in card.line
    # The title stands in for a missing company, and is also without the prefix.
    assert next_steps._who(next_steps._jobs(db, ("jobs.id = 'id-sn'", ()), "jobs.id")[0]) == "Office Manager"


def test_no_reply_counts_days_in_the_stacks_zone(base: Path, db: sqlite3.Connection) -> None:
    # 05:00 UTC on 2026-03-15 is 22:00 on 2026-03-14 in Los Angeles (PDT, UTC-7).
    # With TODAY = 2026-03-29: UTC day count is 14, the local count is 15.
    job_id = seed_job(base, fingerprint="la", stage="applied", stage_updated="2026-03-15 05:00:00")
    add_stage(base, job_id, "applied", at="2026-03-15 05:00:00", old="materials_drafted")
    today = date(2026, 3, 29)

    (local,) = next_steps.no_reply_steps(db, _kept(db), today, tz="America/Los_Angeles")
    (utc,) = next_steps.no_reply_steps(db, _kept(db), today, tz="UTC")

    assert local.title == "No reply from Lakeside Supply in 15 days"
    assert utc.title == "No reply from Lakeside Supply in 14 days"
    assert "14 days" not in local.title


def test_no_reply_zone_also_applies_to_the_stage_updated_fallback(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="lf", stage="applied", stage_updated="2026-03-15 05:00:00")  # no audit row
    today = date(2026, 3, 29)
    (local,) = next_steps.no_reply_steps(db, _kept(db), today, tz="America/Los_Angeles")
    (utc,) = next_steps.no_reply_steps(db, _kept(db), today, tz="UTC")
    assert local.title.endswith("in 15 days")
    assert utc.title.endswith("in 14 days")
    assert not local.title.endswith("in 14 days")


def test_a_job_with_neither_company_nor_title_gets_no_card(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="bl", stage="briefing_ready", title="", company="")
    seed_job(base, fingerprint="ok", stage="briefing_ready")
    seed_job(base, fingerprint="bi", stage="interview", title="", company="")
    kept = _kept(db)
    assert _keys(next_steps.ready_steps(db, kept).research_done) == ["ok"]
    assert next_steps.interviewing_steps(db, kept, base / "companies") == ()
    assert "bl" not in _keys(next_steps.ready_steps(db, kept).research_done)
