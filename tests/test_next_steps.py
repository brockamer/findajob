"""The Next steps rules (#1404): the job steps, findajob's questions, setup, the strip and the page.

Every job here is fictional. The rules are plain functions over a connection, so these tests seed
rows with ``tests/job_page_seed`` and read the cards back, and pin each count to the All jobs chip it
must agree with (``all_jobs.counts``).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from findajob import background_tasks, user_rules
from findajob.list_digest import list_digest
from findajob.openrouter_credits import CreditInfo, CreditLookup
from findajob.title_rule_audit import FlaggedRule
from findajob.title_rule_narrow import Offer
from findajob.web import all_jobs, decide, job_documents, new_matches, next_steps, return_to, update_check
from findajob.web.return_to import NEXT_ORIGIN, job_page_url
from tests.job_page_seed import add_posting_check, add_stage, make_base, make_folder, seed_job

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
    assert _keys(next_steps.researching_steps(db, kept, writing=writing)) == ["wr"]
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
    assert done.actions == (
        next_steps.Action("Read briefing", return_to.job_page_url("rd") + return_to.NEXT_ORIGIN.query(), "primary"),
    )

    drafts = ready.drafts[0]
    assert drafts.kind == next_steps.DRAFTS
    assert drafts.title == "Drafts ready for Lakeside Supply"
    assert drafts.line == (
        "Operations Coordinator. Review the resume and cover letter, send them, then mark it applied."
    )
    assert drafts.actions == (
        next_steps.Action("Review and send", return_to.job_page_url("dr") + return_to.NEXT_ORIGIN.query(), "primary"),
    )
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
    assert all(
        a.href == return_to.job_page_url(s.key) + return_to.NEXT_ORIGIN.query() for s in three.drafts for a in s.actions
    )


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

    cards = next_steps.researching_steps(db, kept, writing=())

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
    (card,) = next_steps.researching_steps(db, _kept(db), writing=())
    assert card.title == "Researching Lakeside Supply"
    assert "Writing" not in card.title


def test_researching_summary_over_three(base: Path, db: sqlite3.Connection) -> None:
    for n in range(4):
        seed_job(base, fingerprint=f"p{n}", stage="prep_in_progress")
    (summary,) = next_steps.researching_steps(db, _kept(db), writing=())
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
    assert card.actions == (
        next_steps.Action("Open prep pack", return_to.job_page_url("ip") + return_to.NEXT_ORIGIN.query(), "primary"),
    )
    assert (
        len([c for c in next_steps.interviewing_steps(db, kept, base / "companies")])
        == (all_jobs.counts(db, kept=kept)["interviewing"])
    )


def test_interviewing_while_the_notes_are_being_written(base: Path, db: sqlite3.Connection) -> None:
    job_id = _interview_job(base, "iw", {BRIEFING: "# Briefing"})
    _task(base, job_id, "interview_prep")

    (card,) = next_steps.interviewing_steps(db, _kept(db), base / "companies")

    assert card.line == "Operations Coordinator. findajob is writing your interview notes."
    assert card.actions == (
        next_steps.Action("Open", return_to.job_page_url("iw") + return_to.NEXT_ORIGIN.query(), "primary"),
    )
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
    assert summary.title == "Interviewing for 4 jobs"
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
    assert by_key["a14"].actions == (
        next_steps.Action("Open", return_to.job_page_url("a14") + return_to.NEXT_ORIGIN.query(), "primary"),
        next_steps.Action("They passed", "/jobs/a14/they-passed", "ghost", method="post", fields=(("next", "next"),)),
    )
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
    assert summary.title == "No reply on 4 jobs in two weeks"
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
    cards = next_steps.researching_steps(db, kept, writing=ready_cards.writing)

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


def test_a_blank_row_still_counts_in_a_summary_so_it_equals_the_chip(base: Path, db: sqlite3.Connection) -> None:
    for n in range(4):
        seed_job(base, fingerprint=f"p{n}", stage="prep_in_progress")
    seed_job(base, fingerprint="pb", stage="prep_in_progress", title="", company="")
    kept = _kept(db)

    (summary,) = next_steps.researching_steps(db, kept, writing=())

    assert summary.title == "Researching 5 jobs"
    assert all_jobs.counts(db, kept=kept)["researching"] == 5
    assert "Researching 4 jobs" not in summary.title


def test_a_blank_row_still_counts_in_a_ready_summary(base: Path, db: sqlite3.Connection) -> None:
    for n in range(3):
        seed_job(base, fingerprint=f"d{n}", stage="materials_drafted")
    seed_job(base, fingerprint="db", stage="materials_drafted", title="", company="")

    (summary,) = next_steps.ready_steps(db, _kept(db)).drafts

    assert summary.title == "Drafts ready for 4 jobs"
    assert "Drafts ready for 3 jobs" not in summary.title


def test_a_blank_row_still_counts_in_an_interviewing_summary(base: Path, db: sqlite3.Connection) -> None:
    for n in range(3):
        seed_job(base, fingerprint=f"i{n}", stage="interview")
    seed_job(base, fingerprint="ib", stage="interview", title="", company="")
    kept = _kept(db)

    (summary,) = next_steps.interviewing_steps(db, kept, base / "companies")

    assert summary.title == "Interviewing for 4 jobs"
    assert all_jobs.counts(db, kept=kept)["interviewing"] == 4


def test_a_blank_row_still_counts_in_a_no_reply_summary(base: Path, db: sqlite3.Connection) -> None:
    for n in range(3):
        _applied(base, f"n{n}", 15)
    _applied(base, "nb", 15, title="", company="")

    (summary,) = next_steps.no_reply_steps(db, _kept(db), TODAY)

    assert summary.title == "No reply on 4 jobs in two weeks"


def test_researching_steps_needs_writing_so_no_caller_drops_the_writing_cards(
    base: Path, db: sqlite3.Connection
) -> None:
    with pytest.raises(TypeError):
        next_steps.researching_steps(db, _kept(db))  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        next_steps.researching_steps(db, _kept(db), ())  # type: ignore[misc]


# ── Rejection emails ──────────────────────────────────────────────────────────

REVIEW_URL = "/board/rejections-review/"
SENDER = "recruiting@careers.example.org"


def _suggestion(
    base: Path,
    n: int,
    *,
    subject: str = "Your application to Lakeside Supply",
    company: str | None = None,
    matched: str | None = None,
    action: str = "pending",
    detected: str | None = None,
) -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(
            "INSERT INTO rejection_suggestions (gmail_message_id, received_at, detected_at, sender, subject, "
            "body_excerpt, extracted_company, matched_job_id, match_status, confidence, suggested_reason, user_action) "
            "VALUES (?, '2026-03-20 10:00:00', ?, ?, ?, 'We went another way.', ?, ?, "
            "'exact', 'high', 'company_rejection', ?)",
            (f"m{n}", detected or f"2026-03-2{n} 10:00:00", SENDER, subject, company, matched, action),
        )
        conn.commit()
    finally:
        conn.close()


def test_a_matched_email_names_the_subject_the_company_and_the_title(base: Path, db: sqlite3.Connection) -> None:
    job_id = seed_job(base, fingerprint="ap", stage="applied")
    _suggestion(base, 1, subject="Update on your application", matched=job_id, company="Someone Else")

    (card,) = next_steps.rejection_steps(db)

    assert card.title == "Help findajob learn: is this a rejection?"
    assert (
        card.line
        == "\u201cUpdate on your application\u201d from Lakeside Supply looks like a no for Operations Coordinator."
    )
    review = f"{REVIEW_URL}1/"
    assert [(a.label, a.href, a.method, a.fields) for a in card.actions] == [
        ("Yes, it's a rejection", f"{review}confirm", "post", (("next", "next"),)),
        ("No", f"{review}dismiss", "post", (("next", "next"),)),
        ("Different job\u2026", f"{review}reattribute", "post", (("next", "next"),)),
        ("Applied outside findajob", f"{review}elsewhere", "post", (("next", "next"),)),  # #1558
    ]
    assert card.actions[2].sheet is not None
    assert card.actions[3].sheet is None  # one click, no sheet
    assert card.kind == next_steps.REJECTION
    assert "Someone Else" not in card.line  # the matched job's company wins over the guess


def test_an_unmatched_email_with_a_company_names_the_subject_and_the_company(
    base: Path, db: sqlite3.Connection
) -> None:
    _suggestion(base, 1, subject="Thanks for applying", company="Riverbend Goods")
    (card,) = next_steps.rejection_steps(db)
    assert card.line == "\u201cThanks for applying\u201d from Riverbend Goods looks like a no."
    assert "looks like a no for" not in card.line


def test_an_email_that_names_no_one_shows_the_subject_only(base: Path, db: sqlite3.Connection) -> None:
    _suggestion(base, 1, subject="Thanks for applying")
    (card,) = next_steps.rejection_steps(db)
    assert card.line == "\u201cThanks for applying\u201d looks like a no."
    assert " from " not in card.line


def test_a_matched_id_with_no_job_row_counts_as_unmatched(base: Path, db: sqlite3.Connection) -> None:
    _suggestion(base, 1, subject="Thanks for applying", matched="id-gone", company="Riverbend Goods")
    (card,) = next_steps.rejection_steps(db)
    assert card.line == "\u201cThanks for applying\u201d from Riverbend Goods looks like a no."


def test_a_long_subject_is_cut_at_eighty_characters(base: Path, db: sqlite3.Connection) -> None:
    _suggestion(base, 1, subject="A" * 120)
    _suggestion(base, 2, subject="B" * 80, detected="2026-03-01 10:00:00")
    cards = next_steps.rejection_steps(db)
    long = next(c for c in cards if "A" in c.line)
    exact = next(c for c in cards if "B" in c.line)
    assert long.line == "\u201c" + "A" * 80 + "\u2026\u201d looks like a no."
    assert "A" * 81 not in long.line
    assert exact.line == "\u201c" + "B" * 80 + "\u201d looks like a no."  # exactly 80: no ellipsis
    assert "\u2026" not in exact.line


def test_a_dismissed_email_is_not_a_card_and_emails_come_newest_first(base: Path, db: sqlite3.Connection) -> None:
    _suggestion(base, 1, subject="old one", detected="2026-03-01 10:00:00")
    _suggestion(base, 2, subject="new one", detected="2026-03-05 10:00:00")
    _suggestion(base, 3, subject="gone one", action="dismissed", detected="2026-03-09 10:00:00")
    cards = next_steps.rejection_steps(db)
    assert [c.line.split("\u201d")[0].lstrip("\u201c") for c in cards] == ["new one", "old one"]
    assert not any("gone one" in c.line for c in cards)


def test_equal_detection_times_are_ordered_by_id(base: Path, db: sqlite3.Connection) -> None:
    for n in (1, 2, 3):
        _suggestion(base, n, subject=f"mail {n}", detected="2026-03-05 10:00:00")
    cards = next_steps.rejection_steps(db)
    assert [c.key for c in cards] == ["3", "2", "1"]


def test_four_pending_emails_become_one_summary_card(base: Path, db: sqlite3.Connection) -> None:
    for n in (1, 2, 3, 4):
        _suggestion(base, n, subject=f"mail {n}")
    (summary,) = next_steps.rejection_steps(db)
    assert summary.title == "Help findajob learn: 4 emails look like rejections"
    assert summary.actions == (next_steps.Action("Answer them", REVIEW_URL, "primary"),)
    assert "mail" not in summary.line
    # Three is still three cards.
    conn = sqlite3.connect(base / "pipeline.db")
    conn.execute("UPDATE rejection_suggestions SET user_action = 'dismissed' WHERE id = 4")
    conn.commit()
    conn.close()
    assert len(next_steps.rejection_steps(db)) == 3


def test_no_pending_email_means_no_card(base: Path, db: sqlite3.Connection) -> None:
    assert next_steps.rejection_steps(db) == ()


def test_the_sender_address_is_never_shown(base: Path, db: sqlite3.Connection) -> None:
    job_id = seed_job(base, fingerprint="ap", stage="applied")
    _suggestion(base, 1, matched=job_id)
    _suggestion(base, 2, company="Riverbend Goods")
    _suggestion(base, 3)
    cards = next_steps.rejection_steps(db)
    assert len(cards) == 3
    for card in cards:
        text = " ".join([card.title, card.line, *(a.label + a.href for a in card.actions)])
        assert SENDER not in text
        assert "example.org" not in text
        assert "recruiting" not in text


# ── Suggested rules ───────────────────────────────────────────────────────────

RULES_URL = "/board/filter-proposals/"
PATTERN = r"\bwarehouse\s+associate\b"


EFFECT = (
    "Hide them and findajob hides these in your list now, and new ones it finds. "
    "You can still see them under Weak matches on All jobs, and undo this any time on Learned."
)


def _proposal(base: Path, n: int, status: str = "pending") -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(
            "INSERT INTO filter_proposals (pattern, pattern_norm, status) VALUES (?, ?, ?)",
            (PATTERN + str(n), f"norm{n}", status),
        )
        conn.commit()
    finally:
        conn.close()


def _rule(
    base: Path, pattern: str, *, danger: int = 0, sample: str = "[]", created: str | None = None, count: int = 0
) -> int:
    """One pending proposal with a readable pattern, a preview danger count and support titles."""
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        cur = conn.execute(
            "INSERT INTO filter_proposals (pattern, pattern_norm, status, preview_danger_count, support_sample, "
            "created_at, support_count) VALUES (?, ?, 'pending', ?, ?, COALESCE(?, datetime('now')), ?)",
            (pattern, pattern, danger, sample, created, count),
        )
        conn.commit()
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


def test_no_pending_proposal_means_no_rule_card(base: Path, db: sqlite3.Connection) -> None:
    assert next_steps.rule_steps(db) == ()
    _proposal(base, 1, status="applied")
    assert next_steps.rule_steps(db) == ()


def test_one_proposal_is_one_card_in_plain_words(base: Path, db: sqlite3.Connection) -> None:
    pid = _rule(base, r"\boffice\s+manager\b")
    _proposal(base, 2, status="applied")
    (step,) = next_steps.rule_steps(db)
    assert step.kind == next_steps.RULE
    assert step.key == str(pid)
    assert step.title == "Hide jobs with \u201coffice manager\u201d in the title?"
    assert step.line == "Based on jobs you passed on. " + EFFECT
    assert step.actions == (
        next_steps.Action("Hide them", f"{RULES_URL}{pid}/apply", "primary", method="post", fields=(("next", "next"),)),
        next_steps.Action(
            "No, keep showing them", f"{RULES_URL}{pid}/skip", "", method="post", fields=(("next", "next"),)
        ),
    )


def test_the_card_never_carries_the_pattern(base: Path, db: sqlite3.Connection) -> None:
    _rule(base, r"\boffice\s+manager\b")
    _rule(base, r"(?:odd|weird)\d+", sample='["Operations Coordinator"]')
    for step in next_steps.rule_steps(db):
        text = " ".join([step.title, step.line, *(a.label + a.href + repr(a.fields) for a in step.actions)])
        assert "\\b" not in text
        assert "\\s" not in text
        assert "(?:" not in text


def test_a_rule_with_danger_keeps_have_a_look_and_no_hide_them(base: Path, db: sqlite3.Connection) -> None:
    pid = _rule(base, r"\boffice\s+manager\b", danger=2)
    (step,) = next_steps.rule_steps(db)
    assert step.actions == (next_steps.Action("Have a look", RULES_URL, "primary"),)
    assert pid  # the card is still that rule's
    assert step.key == str(pid)
    assert "Hide them" not in [a.label for a in step.actions]
    # #1559: the line names no button the card does not have.
    assert step.line.endswith(" Some of these look like good matches, so have a look before you decide.")
    assert "Hide them" not in step.line


def test_a_rule_whose_danger_is_unknown_is_not_offered_for_hiding(base: Path, db: sqlite3.Connection) -> None:
    pid = _rule(base, r"\boffice\s+manager\b")
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute("UPDATE filter_proposals SET preview_danger_count = NULL WHERE id = ?", (pid,))
        conn.commit()
    finally:
        conn.close()
    (step,) = next_steps.rule_steps(db)
    assert [a.label for a in step.actions] == ["Have a look"]


def test_an_unreadable_pattern_keeps_the_fallback_title_and_the_same_line(base: Path, db: sqlite3.Connection) -> None:
    _rule(base, r"(?:odd|weird)\d+", sample='["Operations Coordinator"]', count=4)
    (step,) = next_steps.rule_steps(db)
    assert step.title == "findajob suggests a rule"
    assert step.line == ("You passed on 4 jobs like these, such as \u201cOperations Coordinator\u201d. " + EFFECT)


def test_the_card_line_counts_passes_and_names_up_to_three_examples(base: Path, db: sqlite3.Connection) -> None:
    pattern = r"\boffice\s+manager\b"
    sample = '["Office Manager", "Front Office Manager", "Office Manager II", "Fourth One"]'
    _rule(base, pattern, sample=sample, count=5)
    (step,) = next_steps.rule_steps(db)
    assert step.line == (
        "You passed on 5 jobs like these, such as \u201cOffice Manager\u201d, "
        "\u201cFront Office Manager\u201d and \u201cOffice Manager II\u201d. " + EFFECT
    )


@pytest.mark.parametrize(
    ("count", "sample", "sentence"),
    [
        (1, '["Office Manager"]', "You passed on 1 job like this, such as \u201cOffice Manager\u201d."),
        (2, '["A One", "B Two"]', "You passed on 2 jobs like these, such as \u201cA One\u201d and \u201cB Two\u201d."),
        (3, "[]", "You passed on 3 jobs like these."),
        (0, '["Office Manager"]', "Based on jobs you passed on."),
    ],
)
def test_the_card_line_singular_pair_no_examples_and_no_count(
    base: Path, db: sqlite3.Connection, count: int, sample: str, sentence: str
) -> None:
    _rule(base, r"\boffice\s+manager\b", sample=sample, count=count)
    (step,) = next_steps.rule_steps(db)
    assert step.line == sentence + " " + EFFECT


def test_a_null_pass_count_reads_as_no_count(base: Path, db: sqlite3.Connection) -> None:
    pid = _rule(base, r"\boffice\s+manager\b", count=7)
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute("UPDATE filter_proposals SET support_count = NULL WHERE id = ?", (pid,))
        conn.commit()
    finally:
        conn.close()
    (step,) = next_steps.rule_steps(db)
    assert step.line == "Based on jobs you passed on. " + EFFECT


def test_more_than_three_rules_are_one_summary_card(base: Path, db: sqlite3.Connection) -> None:
    for n in range(4):
        _proposal(base, n)
    (step,) = next_steps.rule_steps(db)
    assert step.kind == next_steps.RULE
    assert step.key == "rules"
    assert step.title == "findajob suggests 4 rules"
    assert step.line == "Based on jobs you passed on. Nothing is hidden until you say yes."
    assert step.actions == (next_steps.Action("Have a look", RULES_URL),)
    text = " ".join([step.title, step.line, *(a.label + a.href for a in step.actions)])
    assert "warehouse" not in text
    assert "\\b" not in text


# ── Setup and the new version ─────────────────────────────────────────────────

CHANGELOG = "https://example.org/changelog"
UPDATE = update_check.UpdateBanner(current="1.2.3", latest="1.4.5", substrate="docker", changelog_url=CHANGELOG)
ZONE = "Etc/GMT+3"


def _setup(**over: object) -> tuple[next_steps.Step, ...]:
    args: dict[str, object] = {"update": None, "timezone": None, "budget": False, "sources": (False, 0)}
    args.update(over)
    return next_steps.setup_steps(**args)  # type: ignore[arg-type]


def test_nothing_pending_means_no_setup_card() -> None:
    assert _setup() == ()


def test_the_update_card_is_its_own_card_with_two_buttons_and_no_versions() -> None:
    (card,) = _setup(update=UPDATE)
    assert card.kind == next_steps.UPDATE
    assert card.title == "A new version is ready"
    assert card.line == "See what's new, then update when it suits you."
    assert card.actions == (
        next_steps.Action("What's new", CHANGELOG, "ghost", external=True),
        next_steps.Action("How to update", "/docs/operations/install-docker#updating", "primary"),
    )
    text = " ".join([card.title, card.line, *(a.label for a in card.actions)])
    assert "1.2.3" not in text
    assert "1.4.5" not in text


def test_with_everything_pending_the_update_card_then_one_setup_card_for_sources() -> None:
    cards = _setup(update=UPDATE, timezone=ZONE, budget=True, sources=(True, 4))
    assert [c.kind for c in cards] == [next_steps.UPDATE, next_steps.SETUP]
    setup = cards[1]
    assert setup.title == "Choose where findajob looks for jobs"
    assert setup.line == "It is using its starting list of job sites. Two more setup items are waiting."
    assert setup.actions == (next_steps.Action("Set up", "/settings/active-sources/"),)
    assert setup.key == "sources"
    # Only one setup card: neither of the others has a card of its own yet.
    text = " ".join(c.title + c.line for c in cards)
    assert "monthly budget" not in text
    assert "New time zone waiting" not in text


def test_with_budget_and_time_zone_pending_the_budget_card_says_one_more() -> None:
    (card,) = _setup(timezone=ZONE, budget=True)
    assert card.title == "Set a monthly budget"
    assert card.line == "Nothing limits spending yet. One more setup item is waiting."
    assert card.actions == (next_steps.Action("Set up", "/settings/spend-ceiling/"),)
    assert "Two more" not in card.line


def test_with_sources_and_budget_pending_the_sources_card_says_one_more() -> None:
    (card,) = _setup(budget=True, sources=(True, 2))
    assert card.title == "Choose where findajob looks for jobs"
    assert card.line.endswith(" One more setup item is waiting.")
    assert "Two more" not in card.line


def test_the_time_zone_card_always_has_its_line_and_never_the_zone() -> None:
    (card,) = _setup(timezone=ZONE)
    assert card.title == "New time zone waiting"
    assert card.line == "Your new time zone starts after the next update."
    assert card.actions == (next_steps.Action("Time zone settings", "/settings/timezone/"),)
    assert "more setup" not in card.line
    text = " ".join([card.title, card.line, *(a.label + a.href for a in card.actions)])
    assert "GMT" not in text
    assert ZONE not in text


def test_the_budget_card_alone_has_no_extra_sentence() -> None:
    (card,) = _setup(budget=True)
    assert card.line == "Nothing limits spending yet."
    assert "waiting" not in card.line


def test_an_empty_saved_sources_list_is_a_sources_card_that_says_nothing_is_ticked() -> None:
    (card,) = _setup(sources_empty=True)
    assert card.key == "sources"
    assert card.title == "Choose where findajob looks for jobs"
    assert card.line == "Nothing is ticked, so findajob isn't looking for new jobs."
    assert card.actions == (next_steps.Action("Set up", "/settings/active-sources/"),)


def test_no_empty_list_means_no_such_card() -> None:
    assert _setup(sources_empty=False) == ()


def test_the_sources_count_is_not_shown() -> None:
    (card,) = _setup(sources=(True, 7))
    assert "7" not in card.title + card.line


# ── The strip ─────────────────────────────────────────────────────────────────


def test_the_strip_has_six_items_with_their_counts_and_links(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="a", stage="briefing_ready")
    seed_job(base, fingerprint="b", stage="prep_in_progress")
    seed_job(base, fingerprint="c", stage="applied")
    seed_job(base, fingerprint="d", stage="response_received")
    seed_job(base, fingerprint="e", stage="interview")
    counts = all_jobs.counts(db, kept=_kept(db))

    strip = next_steps.strip(counts)

    assert [(i.label, i.count, i.href) for i in strip] == [
        ("Found", 5, all_jobs.view_url("all")),
        ("Researching", 1, all_jobs.view_url("researching")),
        ("Ready for you", 1, all_jobs.view_url("ready")),
        ("Applied", 2, all_jobs.view_url("applied")),
        ("Interviewing", 1, all_jobs.view_url("interviewing")),
        ("Offer", 0, all_jobs.view_url("offer")),
    ]
    assert [i.href for i in strip][2] == "/jobs/?view=ready"


def test_the_strip_keeps_its_zeros_and_is_empty_at_first_run(base: Path, db: sqlite3.Connection) -> None:
    assert next_steps.strip(all_jobs.counts(db, kept=_kept(db))) == ()
    seed_job(base, fingerprint="a", stage="rejected")
    strip = next_steps.strip(all_jobs.counts(db, kept=_kept(db)))
    assert len(strip) == 6
    assert [i.count for i in strip][1:] == [0, 0, 0, 0, 0]


def test_the_strip_stays_when_every_job_is_archived(base: Path, db: sqlite3.Connection) -> None:
    """#1465: ``all`` is 0 after everything is archived, but jobs exist, so this is not a first run."""
    counts = {"all": 0, "archived": 3, "researching": 0, "ready": 0, "applied": 0, "interviewing": 0, "offer": 0}
    strip = next_steps.strip(counts)
    assert len(strip) == 6
    assert [i.count for i in strip] == [0, 0, 0, 0, 0, 0]
    assert next_steps.strip({**counts, "archived": 0}) == ()
    # The first-run test also holds for a counts mapping with no ``archived`` key.
    assert next_steps.strip({k: v for k, v in counts.items() if k != "archived"}) == ()


# ── The greeting ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("hour", "minute", "word"),
    [
        (4, 59, "Good evening"),
        (0, 0, "Good evening"),
        (5, 0, "Good morning"),
        (11, 59, "Good morning"),
        (12, 0, "Good afternoon"),
        (17, 59, "Good afternoon"),
        (18, 0, "Good evening"),
        (23, 59, "Good evening"),
    ],
)
def test_the_greeting_follows_the_local_hour(hour: int, minute: int, word: str) -> None:
    assert next_steps.greeting(datetime(2026, 3, 30, hour, minute)) == word


# ── in_flight ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", [*background_tasks.PREP_TASK_KINDS, "interview_prep"])
def test_in_flight_is_true_with_a_running_task_of_every_prep_kind_and_interview_prep(
    base: Path, db: sqlite3.Connection, kind: str
) -> None:
    job_id = seed_job(base, fingerprint="a", stage="prep_in_progress")
    assert next_steps.in_flight(db) is False
    _task(base, job_id, kind)
    assert next_steps.in_flight(db) is True


def test_in_flight_is_false_for_a_running_task_of_another_kind(base: Path, db: sqlite3.Connection) -> None:
    job_id = seed_job(base, fingerprint="a", stage="prep_in_progress")
    _task(base, job_id, "speculative_research")
    assert next_steps.in_flight(db) is False


def test_in_flight_ignores_a_finished_task_another_kind_and_a_duplicate(base: Path, db: sqlite3.Connection) -> None:
    job_id = seed_job(base, fingerprint="a", stage="prep_in_progress")
    dupe = seed_job(base, fingerprint="b", stage="prep_in_progress", dupe_of="a")
    _task(base, job_id, "prep", status="succeeded")
    _task(base, job_id, "speculative_research")
    _task(base, dupe, "prep")
    assert next_steps.in_flight(db) is False


# ── build ─────────────────────────────────────────────────────────────────────

NOW = datetime(2026, 3, 30, 9, 30)


def _build(base: Path, db: sqlite3.Connection, **over: object) -> next_steps.Home:
    """``build`` with the search facts given as plain values (wrapped in callables) or as callables."""
    args: dict[str, object] = {
        "kept": _kept(db),
        "today": TODAY,
        "tz": "UTC",
        "now": NOW,
        "companies_root": base / "companies",
        "update": None,
        "timezone": None,
        "budget": False,
        "sources": (False, 0),
        "when": None,
        "search_enabled": False,
        "searching": False,
    }
    args.update(over)
    for name in ("when", "search_enabled", "searching"):
        value = args[name]
        if not callable(value):
            args[name] = lambda value=value: value
    return next_steps.build(db, **args)  # type: ignore[arg-type]


def _boom() -> object:
    raise AssertionError("a search fact was read for a page that does not show the empty state")


def test_the_search_facts_are_not_read_while_there_are_main_steps(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="n9", relevance_score=9)
    home = _build(base, db, when=_boom, search_enabled=_boom, searching=_boom)
    assert home.count == 1
    assert home.empty is None


def test_the_search_facts_are_not_read_while_something_is_researching(base: Path, db: sqlite3.Connection) -> None:
    job_id = seed_job(base, fingerprint="wr", stage="briefing_ready")
    _task(base, job_id, "prep")
    home = _build(base, db, when=_boom, search_enabled=_boom, searching=_boom)
    assert home.count == 0
    assert home.empty is None


def test_a_running_search_reads_only_that_fact(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="a", stage="rejected")
    home = _build(base, db, when=_boom, search_enabled=_boom, searching=lambda: True)
    assert home.empty == next_steps.Empty("searching", decide.SEARCHING, False)


def test_each_search_fact_is_read_once_for_an_empty_state(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="a", stage="rejected")
    reads: list[str] = []

    def fact(name: str, value: object) -> object:
        def read() -> object:
            reads.append(name)
            return value

        return read

    home = _build(
        base,
        db,
        when=fact("when", "tonight"),
        search_enabled=fact("search_enabled", True),
        searching=fact("searching", False),
    )
    assert home.empty is not None and home.empty.kind == "all_done"
    assert sorted(reads) == ["search_enabled", "searching", "when"]


def test_a_day_with_things_to_do_counts_only_the_main_cards(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="n9", relevance_score=9)  # decide: 1 card
    seed_job(base, fingerprint="d1", stage="materials_drafted", stage_updated="2026-03-10 09:00:00")
    for n in range(4):  # a summary card: counts as one
        seed_job(base, fingerprint=f"r{n}", stage="briefing_ready", stage_updated=f"2026-03-1{n} 09:00:00")
    seed_job(base, fingerprint="p1", stage="prep_in_progress")  # researching: not counted
    _suggestion(base, 1)
    _proposal(base, 1)  # Also: not counted

    home = _build(base, db, budget=True, update=UPDATE)

    assert [s.kind for s in home.steps] == [
        next_steps.DECIDE,
        next_steps.DRAFTS,
        next_steps.RESEARCH_DONE,
        next_steps.REJECTION,
    ]
    assert home.count == 4
    assert home.heading == "Good morning. 4 things today."
    assert home.subline == "Most important first. Each one takes a minute or two."
    assert [s.key for s in home.researching] == ["p1"]
    assert [s.kind for s in home.also] == [next_steps.RULE, next_steps.UPDATE, next_steps.SETUP]
    assert home.empty is None
    assert "5 things" not in home.heading


def test_the_heading_for_one_thing_and_for_none(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="n9", relevance_score=9)
    one = _build(base, db, now=datetime(2026, 3, 30, 13, 0))
    assert one.heading == "Good afternoon. 1 thing today."
    assert "1 things" not in one.heading
    conn = sqlite3.connect(base / "pipeline.db")
    conn.execute("UPDATE jobs SET stage = 'rejected'")
    conn.commit()
    conn.close()
    none = _build(base, db, now=datetime(2026, 3, 30, 19, 0))
    assert none.heading == "Good evening."
    assert none.subline == ""
    assert none.count == 0


def test_the_main_cards_come_in_the_plans_order(base: Path, db: sqlite3.Connection) -> None:
    _applied(base, "nr", 15)
    seed_job(base, fingerprint="rd", stage="briefing_ready")
    seed_job(base, fingerprint="dr", stage="materials_drafted")
    seed_job(base, fingerprint="iv", stage="interview")
    # Another company: a match at a company with an open application is not a new match.
    seed_job(base, fingerprint="n9", relevance_score=9, company="Riverbend Goods")
    _suggestion(base, 1)
    home = _build(base, db)
    assert [s.kind for s in home.steps] == [
        next_steps.DECIDE,
        next_steps.INTERVIEWING,
        next_steps.DRAFTS,
        next_steps.RESEARCH_DONE,
        next_steps.NO_REPLY,
        next_steps.REJECTION,
    ]


def test_writing_drafts_cards_land_in_researching_and_are_not_counted(base: Path, db: sqlite3.Connection) -> None:
    job_id = seed_job(base, fingerprint="wr", stage="briefing_ready")
    _task(base, job_id, "prep")
    home = _build(base, db)
    assert [s.title for s in home.researching] == ["Writing drafts for Lakeside Supply"]
    assert home.steps == ()
    assert home.count == 0
    assert home.empty is None  # something is still being researched, so it is not "all done"
    assert home.in_flight is True


def test_archived_jobs_make_no_card_and_no_strip_count(base: Path, db: sqlite3.Connection) -> None:
    """#1465: an archived job keeps its stage but is in no card, no step count and no strip count."""
    at = "2026-03-11T10:00:00+00:00"
    seed_job(base, fingerprint="a_rd", stage="briefing_ready", archived_at=at)
    seed_job(base, fingerprint="a_dr", stage="materials_drafted", archived_at=at)
    run = seed_job(base, fingerprint="a_pp", stage="prep_in_progress", archived_at=at)
    _task(base, run, "prep")
    _interview_job(base, "a_iv", {PREP_PACK: "Questions to expect."}, archived_at=at)
    _applied(base, "a_ap", 15, archived_at=at)
    seed_job(base, fingerprint="a_s8", relevance_score=8, archived_at=at)
    seed_job(base, fingerprint="a_mr", stage="manual_review", relevance_score=None, archived_at=at)
    seed_job(base, fingerprint="live", stage="rejected")  # one live job, so this is not a first run
    kept = _kept(db)

    ready = next_steps.ready_steps(db, kept)
    assert ready.research_done == () and ready.drafts == () and ready.writing == ()
    assert next_steps.researching_steps(db, kept, writing=ready.writing) == ()
    assert next_steps.interviewing_steps(db, kept, base / "companies") == ()
    assert next_steps.no_reply_steps(db, kept, TODAY) == ()
    assert next_steps.decide_step(db, kept) is None
    home = _build(base, db)
    assert home.steps == () and home.researching == ()
    assert [i.count for i in home.strip] == [1, 0, 0, 0, 0, 0]


def test_a_stack_with_only_archived_jobs_is_not_a_first_run(base: Path, db: sqlite3.Connection) -> None:
    """#1465: "has any job ever been found" counts archived jobs, so the empty state is not first_run."""
    seed_job(base, fingerprint="a1", archived_at="2026-03-11T10:00:00+00:00")
    home = _build(base, db)
    assert home.empty is not None and home.empty.kind != "first_run"
    # The strip stays, with six zeros: ``all`` is 0 but ``archived`` is not (not an empty tuple).
    assert len(home.strip) == 6
    assert [i.count for i in home.strip] == [0, 0, 0, 0, 0, 0]


def test_the_strip_is_empty_at_first_run_and_full_after(base: Path, db: sqlite3.Connection) -> None:
    assert _build(base, db).strip == ()
    seed_job(base, fingerprint="a", stage="rejected")
    assert len(_build(base, db).strip) == 6


def test_first_run_says_when_the_first_search_runs(base: Path, db: sqlite3.Connection) -> None:
    home = _build(base, db, when="tonight at 2:00 AM", search_enabled=True)
    assert home.empty == next_steps.Empty("first_run", decide.first_run_text("tonight at 2:00 AM"), True)
    assert home.empty is not None
    assert home.empty.text == "Your first search hasn't run yet. It runs tonight at 2:00 AM."
    assert home.heading == "Good morning."
    assert "All done" not in home.empty.text


def test_first_run_has_no_search_now_button_when_the_tile_is_off(base: Path, db: sqlite3.Connection) -> None:
    home = _build(base, db, when=None, search_enabled=False)
    assert home.empty == next_steps.Empty("first_run", decide.FIRST_RUN, False)


def test_all_done_with_and_without_a_next_search(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="a", stage="rejected")
    with_when = _build(base, db, when="tonight at 2:00 AM", search_enabled=True)
    without = _build(base, db, when=None, search_enabled=False)
    assert with_when.empty == next_steps.Empty(
        "all_done", "All done for today. The next search runs tonight at 2:00 AM.", True
    )
    assert without.empty == next_steps.Empty("all_done", "All done for today.", False)
    assert "next search" not in without.empty.text  # type: ignore[union-attr]


def test_while_a_search_runs_the_empty_state_says_so_and_has_no_button(base: Path, db: sqlite3.Connection) -> None:
    first = _build(base, db, when="tonight", search_enabled=True, searching=True)
    assert first.empty == next_steps.Empty("searching", decide.SEARCHING, False)
    seed_job(base, fingerprint="a", stage="rejected")
    later = _build(base, db, when="tonight", search_enabled=True, searching=True)
    assert later.empty == next_steps.Empty("searching", decide.SEARCHING, False)
    assert "All done" not in later.empty.text  # type: ignore[union-attr]


def test_no_empty_state_while_there_is_something_to_do(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="n9", relevance_score=9)
    home = _build(base, db, searching=True, search_enabled=True, when="tonight")
    assert home.empty is None


def test_the_also_cards_come_in_the_rulings_order(base: Path, db: sqlite3.Connection) -> None:
    _proposal(base, 1)
    home = _build(base, db, update=UPDATE, timezone=ZONE, budget=True, sources=(True, 3))
    assert [(c.kind, c.key) for c in home.also] == [
        (next_steps.RULE, "1"),
        (next_steps.UPDATE, "update"),
        (next_steps.SETUP, "sources"),
    ]
    assert home.also[2].line.endswith("Two more setup items are waiting.")
    assert "One more" not in home.also[2].line


def test_build_agrees_with_the_chips(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="n9", relevance_score=9)
    seed_job(base, fingerprint="n7", relevance_score=7)
    seed_job(base, fingerprint="dr", stage="materials_drafted")
    kept = _kept(db)
    home = _build(base, db, kept=kept)
    counts = all_jobs.counts(db, kept=kept)
    assert home.steps[0].title == f"Decide on {counts['new']} new matches"
    assert [i.count for i in home.strip] == [
        counts[v] for v in ("all", "researching", "ready", "applied", "interviewing", "offer")
    ]


# ── digest ────────────────────────────────────────────────────────────────────


def test_the_digest_is_sixteen_lowercase_hex_characters_and_stable(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="p1", stage="prep_in_progress")
    first = _build(base, db)
    again = _build(base, db)
    assert len(first.digest) == 16
    assert set(first.digest) <= set("0123456789abcdef")
    assert first.digest == again.digest == next_steps.digest(first)


def test_the_digest_changes_when_research_finishes_or_a_count_moves(base: Path, db: sqlite3.Connection) -> None:
    job_id = seed_job(base, fingerprint="p1", stage="prep_in_progress")
    _task(base, job_id, "prep")
    before = _build(base, db)
    conn = sqlite3.connect(base / "pipeline.db")
    conn.execute("UPDATE jobs SET stage = 'briefing_ready' WHERE id = ?", (job_id,))
    conn.execute("UPDATE background_tasks SET status = 'succeeded'")
    conn.commit()
    conn.close()
    done = _build(base, db)
    assert done.digest != before.digest
    seed_job(base, fingerprint="a", stage="applied")
    assert _build(base, db).digest != done.digest


def test_the_digest_changes_when_a_rule_is_skipped(base: Path, db: sqlite3.Connection) -> None:
    keep = _rule(base, r"\boffice\s+manager\b")
    skip = _rule(base, r"\boperations\s+coordinator\b")
    before = _build(base, db)
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute("UPDATE filter_proposals SET status = 'skipped' WHERE id = ?", (skip,))
        conn.commit()
    finally:
        conn.close()
    after = _build(base, db)
    assert [c.key for c in after.also] == [str(keep)]
    assert len(before.also) == 2
    assert after.digest != before.digest


def test_the_digest_ignores_the_time_of_day_and_the_empty_text(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="a", stage="applied")
    morning = _build(base, db, now=datetime(2026, 3, 30, 9, 0))
    evening = _build(base, db, now=datetime(2026, 3, 30, 19, 0), when="tonight")
    assert morning.digest == evening.digest


def test_the_digest_follows_a_cards_line(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="a", stage="applied")
    plain = _build(base, db, timezone=ZONE)
    more = _build(base, db, timezone=ZONE, budget=True)  # the budget card leads, with a "one more" sentence
    assert plain.digest != more.digest


def test_the_digest_follows_the_empty_kind_but_not_its_text(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="a", stage="rejected")
    all_done = _build(base, db, when="tonight at 2:00 AM", search_enabled=True)
    searching = _build(base, db, when="tonight at 2:00 AM", search_enabled=True, searching=True)
    assert all_done.empty is not None and searching.empty is not None
    assert (all_done.empty.kind, searching.empty.kind) == ("all_done", "searching")
    assert all_done.digest != searching.digest
    # The same kind, different clock and different words: the same digest.
    later = _build(base, db, now=datetime(2026, 3, 30, 19, 0), when="tomorrow at 6:00 AM", search_enabled=True)
    assert later.empty is not None and later.empty.text != all_done.empty.text
    assert later.digest == all_done.digest


def test_the_digest_of_two_homes_that_differ_only_in_empty_kind_differs(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="a", stage="rejected")
    home = _build(base, db, when="tonight", search_enabled=True)
    assert home.empty is not None
    other = replace(home, empty=replace(home.empty, kind="searching"))
    none = replace(home, empty=None)
    assert len({next_steps.digest(home), next_steps.digest(other), next_steps.digest(none)}) == 3


# ── money cards (#1405, D8) ───────────────────────────────────────────────────

SEE_SPENDING = next_steps.Action("See spending", "/spending/")


def _spend(base: Path, usd: float, at: str = "2026-03-10 10:00:00") -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(
            "INSERT INTO cost_log (job_id, operation, model, cost_usd, logged_at) VALUES (NULL, 'prep', 'm', ?, ?)",
            (usd, at),
        )
        conn.commit()
    finally:
        conn.close()


def _credit(state: str | None, status: str = "ok") -> CreditLookup:
    info = None if state is None else CreditInfo(remaining_usd=3.0, state=state)  # type: ignore[arg-type]
    return CreditLookup(status=status, info=info)  # type: ignore[arg-type]


def _money(home: next_steps.Home) -> list[next_steps.Step]:
    return [s for s in home.also if s.kind == next_steps.MONEY]


def test_eighty_five_percent_of_the_budget_is_the_nearly_used_card(base: Path, db: sqlite3.Connection) -> None:
    _spend(base, 8.5)
    (card,) = _money(_build(base, db, ceiling=10.0))
    assert (card.title, card.line) == (
        "Your monthly budget is nearly used",
        "New research may stop before the month ends.",
    )
    assert card.actions == (SEE_SPENDING,)


def test_a_used_up_budget_is_the_used_up_card_only(base: Path, db: sqlite3.Connection) -> None:
    _spend(base, 10.0)
    (card,) = _money(_build(base, db, ceiling=10.0))
    assert card.title == "Your monthly budget is used up"
    assert card.line == "findajob has paused its AI work until next month, or until you raise the budget."
    assert card.actions == (SEE_SPENDING,)
    assert "nearly" not in card.title


def test_a_budget_that_is_fine_or_not_set_gives_no_money_card(base: Path, db: sqlite3.Connection) -> None:
    _spend(base, 7.9)
    assert _money(_build(base, db, ceiling=10.0)) == []
    assert _money(_build(base, db, ceiling=None)) == []
    _spend(base, 100.0, at="2026-02-20 10:00:00")  # last month's spend never counts
    assert _money(_build(base, db, ceiling=10.0)) == []


def test_low_credit_is_its_own_card_and_follows_the_budget_card(base: Path, db: sqlite3.Connection) -> None:
    (card,) = _money(_build(base, db, ceiling=10.0, credit=_credit("amber")))
    assert (card.title, card.line) == (
        "Your AI credit is running low",
        "Add credit with your AI provider so findajob can keep working.",
    )
    assert card.actions == (SEE_SPENDING,)
    _spend(base, 10.0)
    both = _money(_build(base, db, ceiling=10.0, credit=_credit("red")))
    assert [c.title for c in both] == ["Your monthly budget is used up", "Your AI credit is running low"]


@pytest.mark.parametrize(
    "credit",
    [_credit("normal"), _credit(None, "no_limit"), _credit(None, "unknown"), None],
    ids=["normal", "no-limit", "unknown", "not-read"],
)
def test_credit_that_is_fine_or_has_no_figure_gives_no_card(
    base: Path, db: sqlite3.Connection, credit: CreditLookup | None
) -> None:
    assert _money(_build(base, db, ceiling=10.0, credit=credit)) == []


def test_the_credit_card_does_not_need_a_budget(base: Path, db: sqlite3.Connection) -> None:
    (card,) = _money(_build(base, db, ceiling=None, credit=_credit("amber")))
    assert card.title == "Your AI credit is running low"


def test_the_also_order_is_rules_money_update_setup(base: Path, db: sqlite3.Connection) -> None:
    _spend(base, 9.0)
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute("INSERT INTO filter_proposals (pattern, pattern_norm, status) VALUES ('x', 'x', 'pending')")
        conn.commit()
    finally:
        conn.close()
    home = _build(base, db, ceiling=10.0, credit=_credit("amber"), update=UPDATE, timezone=ZONE)
    assert [s.kind for s in home.also] == [
        next_steps.RULE,
        next_steps.MONEY,
        next_steps.MONEY,
        next_steps.UPDATE,
        next_steps.SETUP,
    ]


def test_the_budget_setup_card_and_the_money_cards_exclude_each_other(base: Path, db: sqlite3.Connection) -> None:
    _spend(base, 9.5)
    with_budget = _build(base, db, ceiling=10.0, credit=_credit("amber"), budget=False)
    assert [s.kind for s in with_budget.also] == [next_steps.MONEY, next_steps.MONEY]
    without = _build(base, db, ceiling=None, credit=None, budget=True)
    assert [s.kind for s in without.also] == [next_steps.SETUP]
    assert without.also[0].title == "Set a monthly budget"


def test_no_money_card_holds_a_figure_or_a_dollar_sign(base: Path, db: sqlite3.Connection) -> None:
    _spend(base, 8.5)
    for ceiling in (10.0, 8.0):
        for step in _money(_build(base, db, ceiling=ceiling, credit=_credit("red"))):
            text = f"{step.title} {step.line} " + " ".join(a.label for a in step.actions)
            assert not any(ch in text for ch in "$¢"), text
            assert not any(ch.isdigit() for ch in text), text


def test_the_digest_changes_when_the_budget_or_credit_state_changes(base: Path, db: sqlite3.Connection) -> None:
    fine = _build(base, db, ceiling=10.0, credit=_credit("normal"))
    low = _build(base, db, ceiling=10.0, credit=_credit("amber"))
    _spend(base, 8.5)
    nearly = _build(base, db, ceiling=10.0, credit=_credit("normal"))
    _spend(base, 5.0)
    used = _build(base, db, ceiling=10.0, credit=_credit("normal"))
    assert len({fine.digest, low.digest, nearly.digest, used.digest}) == 4


def test_a_home_with_no_ceiling_does_not_read_the_months_spend(base: Path, db: sqlite3.Connection) -> None:
    seen: list[str] = []
    db.set_trace_callback(seen.append)
    _build(base, db, ceiling=None)
    assert not any("cost_log" in s for s in seen)
    _build(base, db, ceiling=10.0)
    assert any("cost_log" in s for s in seen)


SHIFT = r"\bshift\s+supervisor\b"


def _flagged(i: int) -> FlaggedRule:
    return FlaggedRule("operator_added", rf"\bnight\s+porter{i}\b", 4, 2, ("Night Shift Supervisor",))


def test_a_flagged_rule_card_plural_and_singular() -> None:
    two = FlaggedRule("operator_added", SHIFT, 4, 2, ("Shift Supervisor, Community Programs", "Night Shift Supervisor"))
    one = replace(two, checks=3, good=1)  # not flagged in practice; the copy still has a singular form
    (card,) = next_steps.rule_check_steps([two])
    assert card.title == "A rule may be hiding jobs you'd want"
    assert card.line == (
        "Hides titles with \u201cshift supervisor\u201d. findajob checked a few jobs this rule hid, "
        "and 2 looked like good matches."
    )
    assert next_steps.rule_check_steps([one])[0].line.endswith("and 1 looked like a good match.")
    rid = user_rules.rule_id("operator_added", SHIFT)
    assert card.key == rid and card.kind == next_steps.RULE_CHECK
    assert [(a.label, a.href, a.kind, a.method, a.fields) for a in card.actions] == [
        ("Show these jobs again", f"/learned/title-rules/{rid}/show", "primary", "post", (("next", "next"),)),
        ("Keep hiding them", f"/learned/title-rules/{rid}/keep", "", "post", (("next", "next"),)),
    ]


def test_a_card_with_an_offer_has_the_third_button_between_the_two() -> None:
    rule = _flagged(0)
    offer = Offer(("community",), (r"\bcommunitys?\b",), "0123456789abcdef")
    (card,) = next_steps.rule_check_steps([rule], {(rule.category, rule.pattern): offer})
    rid = user_rules.rule_id(rule.category, rule.pattern)
    assert card.line.endswith(
        "looked like good matches. You can also keep the rule but stop it hiding new jobs with "
        "\u201ccommunity\u201d in the title."
    )
    assert [(a.label, a.href, a.fields) for a in card.actions][1] == (
        "Show only the ones like the good matches",
        f"/learned/title-rules/{rid}/narrow",
        (("next", "next"), ("seen", "0123456789abcdef")),
    )
    assert [a.label for a in card.actions] == [
        "Show these jobs again",
        "Show only the ones like the good matches",
        "Keep hiding them",
    ]


def test_the_count_in_a_card_is_the_good_checks_not_the_titles() -> None:
    rule = FlaggedRule("operator_added", SHIFT, 6, 3, ("Night Shift Supervisor",))
    assert "and 3 looked like good matches." in next_steps.rule_check_steps([rule])[0].line


def test_three_flagged_rules_are_three_cards_and_none_is_none() -> None:
    assert len(next_steps.rule_check_steps([_flagged(i) for i in range(3)])) == 3
    assert next_steps.rule_check_steps([]) == ()


def test_more_than_three_flagged_rules_is_one_summary_card() -> None:
    (card,) = next_steps.rule_check_steps([_flagged(i) for i in range(4)])
    assert card.title == "4 rules may be hiding jobs you'd want" and card.actions[0].href == "/learned/"
    assert card.key == "rule_check:all" and card.actions[0].label == "Have a look"


# ── Waiting preps (#1523) ─────────────────────────────────────────────────────


def _queue(base: Path, job_id: str, hold: str | None = None, action: str = "research") -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute("INSERT INTO prep_queue (job_id, action, hold_reason) VALUES (?, ?, ?)", (job_id, action, hold))
        conn.commit()
    finally:
        conn.close()


def _queue_titles(home: next_steps.Home) -> list[str]:
    return [s.title for s in home.researching if s.key.startswith("queue:")]


@pytest.mark.parametrize(
    ("count", "title"),
    [(1, "1 job queued"), (2, "2 jobs queued")],
)
def test_jobs_in_line_are_one_summary_card_and_no_card_each(
    base: Path, db: sqlite3.Connection, count: int, title: str
) -> None:
    for i in range(count):
        _queue(base, seed_job(base, fingerprint=f"q{i}", company=f"Queued Co {i}"))

    home = _build(base, db)

    [card] = home.researching
    if count == 1:
        key, action = "queue:in_line:q0", next_steps.Action("Open", job_page_url("q0") + NEXT_ORIGIN.query(), "ghost")
    else:
        key, action = "queue:in_line", next_steps.Action("See them", all_jobs.view_url("researching"), "ghost")
    assert (card.kind, card.key, card.title, card.line) == (next_steps.RESEARCHING, key, title, "")
    assert card.actions == (action,)
    assert home.steps == ()  # a queued job is not in Decide
    assert home.empty is None  # something is still to be worked on
    assert home.held is False


@pytest.mark.parametrize(
    ("block", "one", "many"),
    [
        (
            "budget",
            "1 job is waiting because your monthly budget is used up",
            "2 jobs are waiting because your monthly budget is used up",
        ),
        (
            "credit",
            "1 job is waiting because your OpenRouter credit is used up",
            "2 jobs are waiting because your OpenRouter credit is used up",
        ),
        (None, "1 job is waiting for you to start it", "2 jobs are waiting for you to start them"),
    ],
)
def test_held_jobs_are_one_card_worded_by_what_blocks_them_now(
    base: Path, db: sqlite3.Connection, block: str | None, one: str, many: str
) -> None:
    _queue(base, seed_job(base, fingerprint="h0"), hold="budget")
    assert _queue_titles(_build(base, db, block=block)) == [one]

    _queue(base, seed_job(base, fingerprint="h1"), hold="credit")
    home = _build(base, db, block=block)

    assert _queue_titles(home) == [many]
    assert home.held is True


def test_jobs_in_line_and_held_jobs_each_have_their_card(base: Path, db: sqlite3.Connection) -> None:
    _queue(base, seed_job(base, fingerprint="a"))
    _queue(base, seed_job(base, fingerprint="b"), hold="budget")

    home = _build(base, db, block="budget")

    assert _queue_titles(home) == ["1 job queued", "1 job is waiting because your monthly budget is used up"]


def test_a_queued_job_is_in_no_other_card(base: Path, db: sqlite3.Connection) -> None:
    folder = make_folder(base, "kept", {BRIEFING: "# Briefing\nText"})
    _queue(base, seed_job(base, fingerprint="new", relevance_score=9))
    _queue(base, seed_job(base, fingerprint="rd", stage="briefing_ready"), action="write")
    _queue(base, seed_job(base, fingerprint="dr", stage="materials_drafted"), action="redo")
    _queue(base, seed_job(base, fingerprint="kp", prep_folder_path=str(folder)))
    _queue(base, seed_job(base, fingerprint="mr", stage="manual_review", relevance_score=None))

    home = _build(base, db)

    assert home.steps == ()
    assert [s.key for s in home.researching] == ["queue:in_line"]
    assert _queue_titles(home) == ["5 jobs queued"]


def test_running_cards_and_their_summary_count_running_jobs_only(base: Path, db: sqlite3.Connection) -> None:
    for i in range(2):
        _task(base, seed_job(base, fingerprint=f"run{i}", stage="prep_in_progress"), "prep")
    _queue(base, seed_job(base, fingerprint="wait", company="Queued Co"))

    two = next_steps.researching_steps(db, _kept(db), writing=())

    assert _keys(two) == ["run0", "run1"]
    assert not any("Queued Co" in s.title for s in two)
    for i in range(2, 4):
        _task(base, seed_job(base, fingerprint=f"run{i}", stage="prep_in_progress"), "prep")
    [summary] = next_steps.researching_steps(db, _kept(db), writing=())
    assert summary.title == "Researching 4 jobs"  # the chip says 5: the queued job is in its list
    assert all_jobs.counts(db, kept=_kept(db))["researching"] == 5


def test_the_page_polls_for_a_job_in_line_and_not_for_a_held_one(base: Path, db: sqlite3.Connection) -> None:
    job_id = seed_job(base, fingerprint="q")
    _queue(base, job_id, hold="budget")
    assert next_steps.in_flight(db) is False

    db.execute("UPDATE prep_queue SET hold_reason=NULL")
    db.commit()
    assert next_steps.in_flight(db) is True


def test_the_digest_follows_the_queue_count(base: Path, db: sqlite3.Connection) -> None:
    _queue(base, seed_job(base, fingerprint="q0"))
    one = _build(base, db).digest
    _queue(base, seed_job(base, fingerprint="q1"))
    assert _build(base, db).digest != one


def test_the_strip_counts_are_the_chips_with_jobs_waiting(base: Path, db: sqlite3.Connection) -> None:
    _queue(base, seed_job(base, fingerprint="dr", stage="materials_drafted"), action="redo")
    _queue(base, seed_job(base, fingerprint="new"), hold="credit")
    seed_job(base, fingerprint="rd", stage="briefing_ready")

    counts = all_jobs.counts(db, kept=_kept(db))
    home = _build(base, db)

    assert [(i.label, i.count) for i in home.strip] == [(label, counts[view]) for label, view in next_steps.STRIP]
    assert (counts["researching"], counts["ready"]) == (2, 1)


# ── closed postings (#1485) ───────────────────────────────────────────────────


def _closed(base: Path, fingerprint: str, stage: str = "waitlisted") -> str:
    """A job with a closed posting, at a stage that asks for nothing on this page."""
    job_id = seed_job(base, fingerprint=fingerprint, stage=stage)
    add_posting_check(base, job_id, missed="2026-03-29 08:00:00", closed="2026-03-29 08:00:00")
    return job_id


def test_there_is_no_closed_card_with_no_closed_job(base: Path, db: sqlite3.Connection) -> None:
    seed_job(base, fingerprint="open", stage="waitlisted")
    assert next_steps.closed_step(db) is None
    assert [s for s in _build(base, db).also if s.kind == next_steps.CLOSED] == []


@pytest.mark.parametrize(
    ("n", "title", "line", "see", "archive"),
    [
        (
            1,
            "1 job you haven't applied to has closed",
            "Its posting is gone. You can archive it, and undo that later.",
            "See it",
            "Archive it",
        ),
        (
            3,
            "3 jobs you haven't applied to have closed",
            "Their postings are gone. You can archive them, and undo that later.",
            "See them",
            "Archive them",
        ),
    ],
)
def test_the_closed_card_counts_and_offers_the_list_and_the_click(
    base: Path, db: sqlite3.Connection, n: int, title: str, line: str, see: str, archive: str
) -> None:
    ids = [_closed(base, f"g{i}") for i in range(n)]

    card = next_steps.closed_step(db)

    assert card is not None
    seen = list_digest(ids)
    assert (card.kind, card.key, card.title, card.line) == (next_steps.CLOSED, f"closed:{seen}", title, line)
    assert card.actions == (
        next_steps.Action(see, "/jobs/?view=all&closed=1"),
        next_steps.Action(archive, "/archive-closed/", method="post", fields=(("seen", seen),)),
    )
    assert all(a.kind != "primary" for a in card.actions)
    assert all_jobs.counts(db, all_jobs.ListState(closed=True))["all"] == n


def test_the_closed_card_is_last_in_also_and_does_not_count_as_a_thing_today(
    base: Path, db: sqlite3.Connection
) -> None:
    before = _build(base, db, budget=True)
    _closed(base, "g")

    home = _build(base, db, budget=True)

    assert [s.kind for s in home.also] == [next_steps.SETUP, next_steps.CLOSED]
    assert (home.count, home.heading) == (before.count, before.heading)


def test_one_closed_job_swapped_for_another_changes_the_digest(base: Path, db: sqlite3.Connection) -> None:
    first = _closed(base, "a")
    other = seed_job(base, fingerprint="b", stage="waitlisted")
    before = _build(base, db)

    db.execute("DELETE FROM posting_checks WHERE job_id=?", (first,))
    db.commit()
    add_posting_check(base, other, missed="2026-03-29 08:00:00", closed="2026-03-29 08:00:00")
    after = _build(base, db)

    assert [s.title for s in before.also] == [s.title for s in after.also]
    assert before.digest != after.digest


def test_the_statement_count_does_not_grow_with_the_closed_jobs(base: Path, db: sqlite3.Connection) -> None:
    def statements() -> int:
        seen: list[str] = []
        db.set_trace_callback(seen.append)
        _build(base, db)
        db.set_trace_callback(None)
        return len(seen)

    _closed(base, "g0")
    one = statements()
    for i in range(1, 20):
        _closed(base, f"g{i}")

    assert statements() == one
