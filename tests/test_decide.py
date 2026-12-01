"""The decide deck's model: progress, next-search words, check reasons and the card (#1402, D4 to D8)."""

from __future__ import annotations

import ast
import inspect
import sqlite3
from datetime import date, datetime
from pathlib import Path

import pytest

from findajob.web import decide, job_actions, job_story
from tests.job_page_seed import add_stage, make_base, seed_job
from tests.plain_copy import plain_copy_problems

# ── progress ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("of", "unskipped", "skipped", "want"),
    [
        (None, 6, 0, (1, 6)),
        (6, 5, 0, (2, 6)),
        (6, 4, 1, (3, 6)),
        (6, 7, 0, (1, 7)),  # new arrivals raise the total, never the position
        (6, 0, 2, (6, 6)),  # only skipped left: the page shows the skipped end; the position never passes the total
        (0, 0, 0, (1, 1)),
    ],
)
def test_progress(of, unskipped, skipped, want):
    assert decide.progress(of, unskipped, skipped) == want


def test_progress_text_is_plain():
    assert decide.progress_text(2, 6) == "2 of 6"


# ── when the next search runs ──────────────────────────────────────────────────

_THURSDAY_10AM = datetime(2026, 3, 12, 10, 0)  # a Thursday


@pytest.mark.parametrize(
    ("cron", "now", "want"),
    [
        ("0 21 * * *", _THURSDAY_10AM, "tonight at 9:00 PM"),
        ("0 15 * * *", _THURSDAY_10AM, "today at 3:00 PM"),
        ("0 2 * * *", _THURSDAY_10AM, "tonight at 2:00 AM"),  # after midnight reads as tonight (Q8)
        ("0 8 * * *", _THURSDAY_10AM, "tomorrow at 8:00 AM"),
        ("0 2 * * 2", _THURSDAY_10AM, "on Tuesday at 2:00 AM"),
        ("30 4 * * *", datetime(2026, 3, 12, 1, 0), "tonight at 4:30 AM"),  # before 5 AM, the same day
        ("0 6 * * *", datetime(2026, 3, 12, 1, 0), "today at 6:00 AM"),
        ("0 2 12 4 *", _THURSDAY_10AM, "on Apr 12 at 2:00 AM"),
    ],
)
def test_next_search_words(monkeypatch, cron, now, want):
    monkeypatch.setenv("FINDAJOB_TRIAGE_SCHEDULE", cron)
    monkeypatch.delenv("FINDAJOB_TRIAGE_ENABLED", raising=False)
    out = decide.next_search_words(now)
    assert out == want
    assert "UTC" not in out
    assert "/" not in out


def test_next_search_words_none_when_disabled_or_unparsed(monkeypatch):
    monkeypatch.setenv("FINDAJOB_TRIAGE_SCHEDULE", "0 21 * * *")
    monkeypatch.setenv("FINDAJOB_TRIAGE_ENABLED", "false")
    assert decide.next_search_words(_THURSDAY_10AM) is None
    monkeypatch.setenv("FINDAJOB_TRIAGE_ENABLED", "true")
    monkeypatch.setenv("FINDAJOB_TRIAGE_SCHEDULE", "*/30 * * * *")
    assert decide.next_search_words(_THURSDAY_10AM) is None


def test_end_and_first_run_sentences(monkeypatch):
    assert (
        decide.end_text("tonight at 9:00 PM") == "That's everything for now. The next search runs tonight at 9:00 PM."
    )
    assert decide.end_text(None) == "That's everything for now."
    assert decide.first_run_text("tomorrow at 8:00 AM") == (
        "Your first search hasn't run yet. It runs tomorrow at 8:00 AM."
    )
    assert decide.first_run_text(None) == "Your first search hasn't run yet."
    assert decide.skipped_text(1) == "You skipped 1 job."
    assert decide.skipped_text(3) == "You skipped 3 jobs."


# ── why a job needs a check ────────────────────────────────────────────────────

_LONG_POSTING = "Coordinate weekly deliveries across two warehouses. " * 20


@pytest.mark.parametrize(
    ("flag", "jd", "score", "want"),
    [
        ("Scorer timeout", "x" * 10, None, job_actions.LINE_TOO_SHORT),
        ("Scorer timeout", _LONG_POSTING, None, decide.CHECK_FAILED),
        ("Scorer failed: timeout (n/a)", _LONG_POSTING, None, decide.CHECK_FAILED),
        ("Validation: missing field", _LONG_POSTING, None, decide.CHECK_FAILED),
        (None, _LONG_POSTING, None, decide.CHECK_FAILED),
        ("", _LONG_POSTING, None, decide.CHECK_FAILED),
        ("Ambiguous title, JD absent", _LONG_POSTING, 5, decide.CHECK_UNSURE),
        ("Ambiguous title, JD absent", _LONG_POSTING, None, decide.CHECK_UNSURE),
        (None, _LONG_POSTING, 6, decide.CHECK_UNSURE),
    ],
)
def test_check_reason(flag, jd, score, want):
    out = decide.check_reason(flag, jd, score)
    assert out == want
    assert "Scorer" not in out
    assert "Validation" not in out
    assert "JD" not in out
    assert "manual" not in out.lower()
    assert plain_copy_problems(out) == []


def test_the_new_check_sentences_are_the_approved_ones():
    assert decide.CHECK_FAILED == "findajob couldn't finish judging this one. Have a look yourself."
    assert decide.CHECK_UNSURE == "findajob wasn't sure about this one. Have a look yourself."


# ── the card's facts ───────────────────────────────────────────────────────────


@pytest.fixture
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


def _db(base: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    return conn


def _row(conn: sqlite3.Connection, fp: str) -> sqlite3.Row:
    return conn.execute("SELECT * FROM jobs WHERE fingerprint = ?", (fp,)).fetchone()


def test_applied_before_line_with_a_date(base: Path):
    seed_job(base, fingerprint="new", relevance_score=8)
    old = seed_job(base, fingerprint="old", stage="applied", title="Dock Supervisor")
    add_stage(base, old, "applied", at="2026-03-01 12:00:00")
    conn = _db(base)
    try:
        line = decide.applied_before_line(conn, _row(conn, "new"), today=date(2026, 3, 13))
    finally:
        conn.close()
    assert line == "You applied here before: Dock Supervisor, 12 days ago."
    assert "applied_before" not in line


def test_applied_before_line_today_yesterday_and_future(base: Path):
    seed_job(base, fingerprint="new")
    old = seed_job(base, fingerprint="old", stage="applied", title="Dock Supervisor")
    add_stage(base, old, "applied", at="2026-03-13 12:00:00")
    conn = _db(base)
    try:
        row = _row(conn, "new")
        assert decide.applied_before_line(conn, row, today=date(2026, 3, 13)) == (
            "You applied here before: Dock Supervisor, today."
        )
        assert decide.applied_before_line(conn, row, today=date(2026, 3, 14)) == (
            "You applied here before: Dock Supervisor, yesterday."
        )
        assert decide.applied_before_line(conn, row, today=date(2026, 3, 12)) == (
            "You applied here before: Dock Supervisor, today."
        )
    finally:
        conn.close()


def test_applied_before_line_without_a_date_or_a_sibling(base: Path):
    seed_job(base, fingerprint="new", company="Harbor Freight Co-op")
    seed_job(base, fingerprint="elsewhere", company="Lakeside Supply", stage="applied", title="Other")
    conn = _db(base)
    try:
        assert decide.applied_before_line(conn, _row(conn, "new"), today=date(2026, 3, 13)) == ""
    finally:
        conn.close()
    seed_job(base, fingerprint="old", company="Harbor Freight Co-op", stage="applied", title="Dock Supervisor")
    conn = _db(base)
    try:
        line = decide.applied_before_line(conn, _row(conn, "new"), today=date(2026, 3, 13))
    finally:
        conn.close()
    assert line == "You applied here before: Dock Supervisor."
    assert "ago" not in line


def test_applied_before_line_names_the_newest(base: Path):
    seed_job(base, fingerprint="new")
    a = seed_job(base, fingerprint="a", stage="applied", title="Older Role")
    b = seed_job(base, fingerprint="b", stage="applied", title="Newer Role")
    add_stage(base, a, "applied", at="2026-02-01 12:00:00")
    add_stage(base, b, "applied", at="2026-03-05 12:00:00")
    conn = _db(base)
    try:
        line = decide.applied_before_line(conn, _row(conn, "new"), today=date(2026, 3, 13))
    finally:
        conn.close()
    assert line == "You applied here before: Newer Role, 8 days ago."


def test_card_facts(base: Path):
    seed_job(
        base,
        fingerprint="c",
        location="Springfield",
        remote_status="Hybrid",
        created_at="2026-03-12T14:00:00+00:00",
        comp_estimate="$50k to $60k",
        known_contacts="Pat Example (Dock Lead)",
        strengths_alignment="Ran shipping for two sites.",
    )
    conn = _db(base)
    try:
        facts = decide.card_facts(conn, _row(conn, "c"), today=date(2026, 3, 13))
    finally:
        conn.close()
    assert facts.place == "Springfield"
    assert facts.work_mode == "Hybrid"
    assert facts.found == "Found yesterday"
    assert facts.pay == "$50k to $60k"
    assert facts.people == decide.PEOPLE_YOU_KNOW == "People you know"
    assert facts.why == "Ran shipping for two sites."
    assert facts.applied_before == ""


def test_card_facts_leave_out_what_is_empty_and_never_show_a_number(base: Path):
    seed_job(
        base,
        fingerprint="c",
        location="Remote",
        remote_status="Remote",
        comp_estimate="",
        known_contacts=None,
        strengths_alignment="Hard reject: title",
        relevance_score=8,
    )
    conn = _db(base)
    try:
        facts = decide.card_facts(conn, _row(conn, "c"), today=date(2026, 3, 13))
    finally:
        conn.close()
    assert facts.work_mode == ""
    assert facts.pay == ""
    assert facts.people == ""
    assert facts.why == ""
    assert "8" not in " ".join([facts.place, facts.work_mode, facts.pay, facts.people, facts.why])


# ── labels ─────────────────────────────────────────────────────────────────────

_LABELS = {name: value for name, value in vars(decide).items() if name.isupper() and isinstance(value, str)}


def test_the_label_constants_are_the_approved_strings():
    assert decide.PAGE_TITLE == "New matches - findajob"
    assert decide.DONE_FOR_NOW == "← Done for now"
    assert decide.RESEARCH == "Research it"
    assert decide.RESEARCH_SUB == "findajob writes a briefing"
    assert decide.LATER == "Later"
    assert decide.LATER_SUB == "keep it for another day"
    assert decide.PASS == "Pass"
    assert decide.PASS_SUB == "tell findajob why"
    assert decide.WHY_PASS == "Why pass?"
    assert decide.KEYS_LINE == "r research · l later · p pass · → skip"
    assert decide.SKIP == "Skip"
    assert decide.READ_POSTING == "Read the posting"
    assert decide.SEE_ALL == "See all as a list"
    assert decide.SEARCH_NOW == "Search now"
    assert decide.GO_BACK == "Go back to them"
    assert decide.MOVED == "That job had changed, so findajob moved on to the next one."
    assert decide.SEARCH_FAILED == "findajob couldn't start a search. Try again in a few minutes."
    assert decide.SEARCHING == "findajob is searching now. New matches show up here when it finishes."
    assert decide.HEADING_CHECK == job_actions.HEADING_CHECK == "Check this one"
    assert decide.NEXT_PREFIX == "Next: "


def test_every_label_is_plain_copy():
    assert _LABELS
    for name, text in _LABELS.items():
        assert plain_copy_problems(text) == [], name


def test_found_ago_and_work_mode_come_from_job_story():
    assert job_story.found_ago("2026-03-13T01:00:00+00:00", today=date(2026, 3, 13)) in {
        "Found today",
        "Found yesterday",
    }


# ── no route module ────────────────────────────────────────────────────────────


def test_decide_does_not_import_a_route_module():
    tree = ast.parse(inspect.getsource(decide))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")
            imported.extend(f"{node.module}.{a.name}" for a in node.names)
        elif isinstance(node, ast.Import):
            imported.extend(a.name for a in node.names)
    assert imported
    assert not [m for m in imported if ".routes" in m or m.endswith("routes")], imported
