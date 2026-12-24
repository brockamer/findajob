# ruff: noqa: F811 - the imported fixtures are named again as test arguments
"""The decide deck's plain copy, pinned in every state (#1402, Task 8).

One rendered page per variant: each is a 200, passes ``assert_plain``, and its visible text shows
the variant's own approved sentence and none of another state's. The sentences are written out
here, not read from the constants the page uses, so a reworded constant fails this file. Every job
is fictional.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.job_page_seed import seed_job
from tests.plain_copy import assert_plain
from tests.test_web_decide import (  # noqa: F401  # fixtures are used by name
    LONG_POSTING,
    _clock,
    _config_files,
    _default_reasons,
    _seed_three,
    _text,
    base,
    client,
    popen_calls,
    schedule,
)

Setup = Callable[[Path, pytest.MonkeyPatch], None]

KEYS = "r research · l later · p pass · → skip"
FREE_PREP = "The free limit for research is used up today."
FREE_SEARCH = "The free limit for searching is used up today."

# What the scorer wrote in a flag reason. It is on the page in no form.
FLAG_FAILED = "Scorer timeout after 30s"
FLAG_VALIDATION = "Validation: score out of range"
FLAG_UNSURE = "Resume gap in vendor audits"

# The words a user must never read on the deck.
_CODES = ("scored", "manual_review", "waitlisted", "briefing_ready", "prep_in_progress", "triage", "Low Fit Score")

MOVED = "That job had changed, so findajob moved on to the next one."
BUDGET = "Your monthly budget is used up."
SEARCH_FAILED = "findajob couldn't start a search. Try again in a few minutes."
SEARCHING = "findajob is searching now. New matches show up here when it finishes."
CHECK_FAILED = "findajob couldn't finish judging this one. Have a look yourself."
CHECK_UNSURE = "findajob wasn't sure about this one. Have a look yourself."
TOO_SHORT = "The posting was too short to judge."


@dataclass(frozen=True)
class Variant:
    name: str
    setup: Setup
    query: str = ""
    expect: tuple[str, ...] = ()  # each is in the visible text
    absent: tuple[str, ...] = ()  # none is in the visible text
    flags: tuple[str, ...] = ()  # none is anywhere in the page


# ── states ─────────────────────────────────────────────────────────────────────


def _nothing(_base: Path, _mp: pytest.MonkeyPatch) -> None:
    return None


def _three(base: Path, _mp: pytest.MonkeyPatch) -> None:
    _seed_three(base)


def _strong(base: Path, _mp: pytest.MonkeyPatch) -> None:
    seed_job(base, fingerprint="s9", title="Dock Lead", company="Harbor Freight Co-op", relevance_score=9)


def _good(base: Path, _mp: pytest.MonkeyPatch) -> None:
    seed_job(base, fingerprint="g7", title="Inventory Planner", company="Lakeside Supply", relevance_score=7)


def _check(flag: str, score: int | None, posting: str) -> Setup:
    def setup(base: Path, _mp: pytest.MonkeyPatch) -> None:
        seed_job(
            base,
            fingerprint="c1",
            title="Fleet Clerk",
            stage="manual_review",
            relevance_score=score,
            raw_jd_text=posting,
            score_flag_reason=flag,
        )

    return setup


def _interrupted(base: Path, _mp: pytest.MonkeyPatch) -> None:
    job_id = seed_job(
        base, fingerprint="s9", title="Dock Lead", relevance_score=9, stage_updated="2026-03-12T10:00:00+00:00"
    )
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


def _out_of_queue(base: Path, _mp: pytest.MonkeyPatch) -> None:
    """Jobs exist and none is in the queue: a Fair match and one the user passed on."""
    seed_job(base, fingerprint="f6", title="Fleet Clerk", company="Lakeside Supply", relevance_score=6)
    seed_job(base, fingerprint="r9", title="Dock Lead", stage="rejected", relevance_score=9)


def _no_schedule(base: Path, mp: pytest.MonkeyPatch) -> None:
    mp.setenv("FINDAJOB_TRIAGE_ENABLED", "false")
    _out_of_queue(base, mp)


def _no_schedule_first_run(_base: Path, mp: pytest.MonkeyPatch) -> None:
    mp.setenv("FINDAJOB_TRIAGE_ENABLED", "false")


def _searching(base: Path, mp: pytest.MonkeyPatch) -> None:
    from findajob.web.routes import decide as decide_route

    _out_of_queue(base, mp)
    mp.setattr(decide_route, "is_currently_running", lambda slug, root: slug == "triage")


def _free(base: Path, mp: pytest.MonkeyPatch) -> None:
    """The live free-mode sentences: the route reads them from ``materials.launch_refusal``."""
    _seed_three(base)
    sentences = {"prep": FREE_PREP, "triage": FREE_SEARCH}
    mp.setattr("findajob.web.routes.materials.launch_refusal", lambda kind, **_kw: sentences.get(kind))


def _write_pause(base: Path) -> None:
    (base / "config").mkdir(exist_ok=True)
    (base / "config" / "search_pause.json").write_text('{"paused_since": "2026-03-01T00:00:00+00:00"}\n')


def _paused_three(base: Path, _mp: pytest.MonkeyPatch) -> None:
    _seed_three(base)
    _write_pause(base)


def _paused_end(base: Path, mp: pytest.MonkeyPatch) -> None:
    _out_of_queue(base, mp)
    _write_pause(base)


def _paused_first_run(base: Path, _mp: pytest.MonkeyPatch) -> None:
    _write_pause(base)


RESUME_FAILED = (
    "findajob couldn't resume your search. Try again in a minute. If it still doesn't work, "
    "tell whoever runs findajob for you."
)


def _notice(code: str, words: str, setup: Setup = _three, *, kind: str = "action_error") -> Variant:
    others = tuple(w for w in (MOVED, BUDGET, SEARCH_FAILED, FREE_PREP, FREE_SEARCH) if w != words)
    return Variant(f"notice {code}", setup, f"?{kind}={code}", expect=(words, "Dock Lead"), absent=others)


VARIANTS = [
    Variant(
        "strong card",
        _strong,
        expect=("Strong match", "Dock Lead", "Research it findajob writes a briefing", "Later", "Pass", KEYS, "Skip"),
        absent=("Good match", "Check this one", "That's everything", "Search now", "Research stopped"),
    ),
    Variant(
        "good card",
        _good,
        expect=(
            "Good match",
            "Inventory Planner",
            "Read the posting",
            "Hide the posting",
            "Open the job page",
            "See all as a list",
        ),
        absent=("Strong match", "Check this one", "Your first search", "That's everything"),
    ),
    Variant(
        "check, short posting",
        _check(FLAG_FAILED, None, "Short text."),
        expect=("Check this one", TOO_SHORT),
        absent=(CHECK_FAILED, CHECK_UNSURE, "Strong match", "Good match"),
        flags=(FLAG_FAILED,),
    ),
    Variant(
        "check, judging failed",
        _check(FLAG_FAILED, None, LONG_POSTING),
        expect=("Check this one", CHECK_FAILED),
        absent=(TOO_SHORT, CHECK_UNSURE, "Strong match", "Good match"),
        flags=(FLAG_FAILED,),
    ),
    Variant(
        "check, validation failed",
        _check(FLAG_VALIDATION, 3, LONG_POSTING),
        expect=("Check this one", CHECK_FAILED),
        absent=(TOO_SHORT, CHECK_UNSURE, "Strong match", "Good match"),
        flags=(FLAG_VALIDATION,),
    ),
    Variant(
        "check, not sure",
        _check(FLAG_UNSURE, 5, LONG_POSTING),
        expect=("Check this one", CHECK_UNSURE),
        absent=(TOO_SHORT, CHECK_FAILED, "Strong match", "Good match"),
        flags=(FLAG_UNSURE,),
    ),
    Variant(
        "interrupted research",
        _interrupted,
        expect=("Research stopped before it finished.", "Research it"),
        absent=("Your drafts stopped", "Check this one"),
    ),
    _notice("moved", MOVED),
    _notice("spend_ceiling", BUDGET),
    _notice("hide_empty", "Write what to hide first."),
    _notice("hide_pattern", "findajob couldn't read that pattern."),
    _notice("hide_failed", "findajob couldn't save that. Try again."),
    _notice(
        "hide_rules_broken",
        "findajob can't read your title rules, so it couldn't add this one. Next steps has a button to fix them.",
    ),
    _notice("hide_no_section", "findajob couldn't save this to your profile. Add it in Setup instead."),
    _notice("search_failed", SEARCH_FAILED),
    _notice(
        "search_paused",
        "Your search is paused, so findajob can't search now. Resume it to search again.",
        _paused_three,
    ),
    _notice("resume_failed", RESUME_FAILED, _paused_three),
    _notice("hidden", "findajob will hide jobs like this from now on.", kind="done"),
    _notice("queued", "Queued. It starts by itself when its turn comes.", kind="done"),
    _notice("free_prep", FREE_PREP, _free),
    _notice("free_search", FREE_SEARCH, _free),
    Variant(
        "end",
        _out_of_queue,
        expect=("That's everything for now. The next search runs tonight at 9:00 PM.", "Search now"),
        absent=("Your first search", "You skipped", SEARCHING, "Strong match", "1 of"),
    ),
    Variant(
        "end, no schedule",
        _no_schedule,
        expect=("That's everything for now.",),
        absent=("The next search", "Your first search", SEARCHING, "None"),
    ),
    Variant(
        "first run",
        _nothing,
        expect=("Your first search hasn't run yet. It runs tonight at 9:00 PM.", "Search now"),
        absent=("That's everything", "You skipped", SEARCHING),
    ),
    Variant(
        "first run, no schedule",
        _no_schedule_first_run,
        expect=("Your first search hasn't run yet.",),
        absent=("It runs", "That's everything", SEARCHING, "None"),
    ),
    Variant(
        "paused end",
        _paused_end,
        expect=("That's everything for now. Your search is paused, so no new jobs come in until you resume it.",),
        absent=("Search now", "The next search", "Your first search", SEARCHING),
    ),
    Variant(
        "paused first run",
        _paused_first_run,
        expect=("Your first search hasn't run yet. Your search is paused, so it won't run until you resume it.",),
        absent=("Search now", "It runs", "That's everything", SEARCHING),
    ),
    Variant(
        "searching",
        _searching,
        expect=(SEARCHING,),
        absent=("Search now", "That's everything", "Your first search", "You skipped"),
    ),
    Variant(
        "skipped end, several",
        _three,
        query="?n=2&skip=s9&skip=g7",
        expect=("You skipped 2 jobs.", "Go back to them"),
        absent=("You skipped 1 job.", "That's everything", SEARCHING, "Search now"),
    ),
    Variant(
        "skipped end, one",
        _strong,
        query="?n=1&skip=s9",
        expect=("You skipped 1 job.", "Go back to them"),
        absent=("1 jobs", "That's everything", "Search now"),
    ),
]


@pytest.mark.parametrize("variant", VARIANTS, ids=lambda v: v.name)
def test_each_state_reads_in_plain_words(
    client: TestClient, base: Path, schedule: None, monkeypatch: pytest.MonkeyPatch, variant: Variant
) -> None:
    variant.setup(base, monkeypatch)
    r = client.get(f"/decide/{variant.query}")
    assert r.status_code == 200, r.text
    html = r.text
    text = _text(html)

    # The variant's own words are there, and no other state's.
    for words in variant.expect:
        assert words in text, (variant.name, words)
    for words in variant.absent:
        assert words not in text, (variant.name, words)

    # In every state: plain copy, no number beside "match", no stage code, no money, no flag reason.
    assert_plain(html)
    assert not re.search(r"\d\s*match|match\s*\d", text, re.IGNORECASE), text
    for code in _CODES:
        assert code not in text, (variant.name, code)
    assert "$" not in text, variant.name
    for flag in variant.flags:
        assert flag not in html, (variant.name, flag)


def test_the_pinned_variants_cover_every_deck_state() -> None:
    names = {v.name for v in VARIANTS}
    for state in (
        "strong card",
        "good card",
        "check, short posting",
        "check, judging failed",
        "check, not sure",
        "interrupted research",
        "end",
        "end, no schedule",
        "first run",
        "searching",
        "skipped end, several",
    ):
        assert state in names, state
    from findajob.web import decide

    shown = {v.query.split("=")[1] for v in VARIANTS if v.query.startswith("?action_error=")}
    assert shown >= set(decide.NOTICE_CODES), set(decide.NOTICE_CODES) - shown


def test_decide_card_tags_a_lowered_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.job_page_seed import client_for, make_base, seed_job

    base = make_base(tmp_path, monkeypatch)
    seed_job(base, fingerprint="low", relevance_score=7, llm_relevance_score=9, scored_by="llm")
    html = client_for(base).get("/decide/").text
    assert "Ranked lower: looks like jobs you passed on" in html
