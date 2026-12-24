"""#1468: every word of "I accepted this offer", and the result parameters.

The expected sentences are written out here, as section 5 of the plan approved them, so a reworded
constant fails. Every job is made up.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob import actions, search_pause
from findajob.actions import AcceptResult, BulkResult, SweepResult
from findajob.web import accept_offer as words
from findajob.web import pause_words
from tests.job_page_seed import make_base, seed_job
from tests.plain_copy import assert_plain

BATCH = "sweep-" + "a" * 32


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def db(base: Path):
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


def _job(base: Path, fp: str, stage: str, title: str = "Operations Coordinator", **cols: object) -> str:
    return seed_job(base, fingerprint=fp, stage=stage, title=title, **cols)


def _accepted(base: Path, db: sqlite3.Connection, fp: str = "got") -> str:
    """A job at Offer, marked through the real gate."""
    job_id = _job(base, fp, "offer", title="Depot Manager", company="Northfield Depot")
    result = actions.request_accept_offer(
        db, fp, pause_search=False, withdraw=False, seen="", archive_waiting=False, base=base
    )
    assert result.outcome == "done"
    return job_id


def _result(**kw: object) -> AcceptResult:
    return AcceptResult(kw.pop("outcome", "done"), **kw)  # type: ignore[arg-type]


def _round_trip(result: AcceptResult) -> words.AcceptOutcome:
    outcome = words.parse_result(dict(words.result_pairs(result)))
    assert outcome is not None
    return outcome


def _card(db: sqlite3.Connection, job_id: str, result: AcceptResult) -> words.ResultCard:
    card = words.result_lines(db, job_id, _round_trip(result))
    assert card is not None
    return card


def _fps(n: int) -> tuple[str, ...]:
    return tuple(f"open{i}" for i in range(n))


# ── the approved words ───────────────────────────────────────────────────────


def test_every_string_of_section_5_is_word_for_word() -> None:
    assert [words.BUTTON, words.BADGE, words.UNACCEPT_BUTTON] == [
        "I accepted this offer",
        "Offer accepted",
        "I didn't accept this offer",
    ]
    assert words.SHEET_TITLE == "I accepted this offer"
    assert words.SHEET_INTRO == "Congratulations! findajob can wrap up your search. Untick anything you don't want."
    assert words.PAUSE_LABEL == "Pause my search"
    assert words.PAUSE_HELP == (
        "findajob stops looking for new jobs and sending reminders until you resume. "
        "A search that is already running finishes first."
    )
    assert words.ALREADY_PAUSED == "Your search is already paused."
    assert words.WITHDRAW_LABEL == (
        "Mark my 1 other open application as Withdrew",
        "Mark my {n} other open applications as Withdrew",
    )
    assert words.WITHDRAW_HELP == (
        "This only updates findajob. It doesn't tell the employers, so let them know yourself. "
        "You can undo this one job at a time, on each job's page."
    )
    assert words.SHOW_THEM == "Show them"
    assert words.NO_APPLICATIONS == "You have no other open applications."
    assert words.ARCHIVE_LABEL == ("Archive the 1 job still waiting", "Archive the {n} jobs still waiting")
    assert words.ARCHIVE_HELP == (
        "They leave your lists, and you can bring them back at any time. This includes jobs with research "
        "or drafts ready; their files stay saved. Jobs you saved for later stay where they are."
    )
    assert words.NOTHING_WAITING == "No jobs are waiting for you."
    assert (words.YES_BUTTON, words.CANCEL_BUTTON) == ("Yes, I accepted", "Cancel")
    assert words.RESULT_TITLE == "Congratulations on your new job!"
    assert (words.PAUSED_NOW, words.PAUSED_BEFORE) == ("Your search is paused.", "Your search was already paused.")
    assert words.WITHDREW == ("Marked 1 application as Withdrew.", "Marked {n} applications as Withdrew.")
    assert words.LEFT_ALONE == (
        "1 application was left alone, because it was just updated or findajob is still working on it: {titles}",
        "{n} applications were left alone, because they were just updated or findajob is still working on "
        "them: {titles}",
    )
    assert words.ARCHIVED == ("Archived 1 waiting job.", "Archived {n} waiting jobs.")
    assert words.NOTHING_TO_ARCHIVE == "No waiting jobs to archive."
    assert words.STILL_WORKING == (
        "findajob is still working on 1 job, so it stays in your lists.",
        "findajob is still working on {n} jobs, so they stay in your lists.",
    )
    assert (words.RESUME_LINK, words.WITHDRAWN_LINK, words.UNDO_SWEEP_BUTTON) == (
        "Resume your search",
        "See withdrawn applications",
        "Undo this sweep",
    )
    assert pause_words.ACCEPT_PAUSE_FAILED == (
        "findajob couldn't pause your search. You can pause it under Settings → Pause search."
    )
    assert words.NOT_CHANGED_BUSY == (
        "1 application wasn't changed because findajob is busy. "
        "Open All jobs, choose Applied, Interviewing or Offer, tick it and choose I withdrew.",
        "{n} applications weren't changed because findajob is busy. "
        "Open All jobs, choose Applied, Interviewing or Offer, tick them and choose I withdrew.",
    )
    assert words.NOT_CHANGED_ERROR == (
        "1 application wasn't changed because something went wrong. "
        "Open All jobs, choose Applied, Interviewing or Offer, tick it and choose I withdrew.",
        "{n} applications weren't changed because something went wrong. "
        "Open All jobs, choose Applied, Interviewing or Offer, tick them and choose I withdrew.",
    )
    assert words.ARCHIVE_FAILED == (
        "findajob couldn't archive your waiting jobs. Open All jobs, tick them and choose Archive."
    )
    assert words.ALREADY_ACCEPTED == "You already marked this offer as accepted, so nothing changed just now."
    assert words.REMOVED == (
        "Removed the accepted mark. Your search, your applications and your archived jobs stay as they are."
    )
    assert words.UNMARKED_BUSY == (
        "This offer isn't marked as accepted yet, because findajob is busy. What it did so far is below. "
        "Choose I accepted this offer again to finish."
    )
    assert words.UNMARKED_MOVED == (
        "This offer isn't marked as accepted, because the job was moved or archived while findajob was "
        "working. What it did is below."
    )


def test_every_string_is_plain() -> None:
    seen = 0
    for name, value in vars(words).items():
        if not name.isupper() or name.startswith(("FIELD_", "DONE_")):
            continue
        texts = value.values() if isinstance(value, dict) else value if isinstance(value, tuple) else (value,)
        for text in texts:
            if isinstance(text, str):
                assert_plain(f"<p>{text.format(n=2, titles='Dock Lead.')}</p>")
                seen += 1
    assert seen > 35
    assert_plain(f"<p>{pause_words.ACCEPT_PAUSE_FAILED}</p>")


def test_form_fields_and_notice_codes() -> None:
    assert (words.FIELD_PAUSE, words.FIELD_WITHDRAW, words.FIELD_ARCHIVE, words.FIELD_SEEN) == (
        "pause_search",
        "withdraw",
        "archive_waiting",
        "seen",
    )
    assert words.NOTICES == {words.DONE_ALREADY: words.ALREADY_ACCEPTED, words.DONE_REMOVED: words.REMOVED}
    assert len({words.DONE_ACCEPTED, words.DONE_ALREADY, words.DONE_REMOVED}) == 3


# ── which result gets a card ─────────────────────────────────────────────────


@pytest.mark.parametrize("outcome", ["busy", "wrong_stage", "changed", "already", "not_found"])
def test_an_answer_from_the_pre_check_gets_no_card(outcome: str) -> None:
    result = _result(outcome=outcome)
    assert not words.steps_ran(result)
    assert not words.shows_card(result)
    assert words.result_pairs(result) == []


@pytest.mark.parametrize("outcome", ["busy", "wrong_stage"])
@pytest.mark.parametrize(
    "steps",
    [
        {"pause": "done"},
        {"pause": "failed"},
        {"withdrew": BulkResult(changed=("a",))},
        {"withdrew": BulkResult(skipped=("a",))},
        {"withdrew": BulkResult(not_tried=("a",))},
        {"sweep": SweepResult("done", BATCH, 3)},
        {"sweep": SweepResult("busy")},
        {"sweep_failed": True},
    ],
)
def test_a_run_that_stopped_at_the_mark_gets_a_card(outcome: str, steps: dict) -> None:
    result = _result(outcome=outcome, **steps)
    assert words.shows_card(result)
    assert _round_trip(result).unmarked == ("busy" if outcome == "busy" else "moved")


@pytest.mark.parametrize("outcome", ["busy", "wrong_stage"])
def test_steps_that_found_nothing_to_do_are_no_change(outcome: str) -> None:
    result = _result(outcome=outcome, pause="already", sweep=SweepResult("nothing"), still_working=2)
    assert not words.shows_card(result)


@pytest.mark.parametrize("outcome", ["changed", "already", "not_found"])
def test_only_busy_and_wrong_stage_can_be_unmarked(outcome: str) -> None:
    assert not words.shows_card(_result(outcome=outcome, pause="done"))


def test_a_done_result_always_has_a_card() -> None:
    assert words.shows_card(_result())


# ── parameters and back ──────────────────────────────────────────────────────


def test_a_full_result_goes_to_parameters_and_back() -> None:
    result = _result(
        pause="done",
        withdrew=BulkResult(changed=_fps(3), skipped=("s1", "s2"), not_tried=("n1",)),
        sweep=SweepResult("done", BATCH, 4),
        still_working=2,
    )
    assert words.result_pairs(result) == [
        ("done", "accepted"),
        ("acc_pause", "done"),
        ("acc_n", "3"),
        ("acc_skipped", "2"),
        ("acc_skip", "s1,s2"),
        ("acc_busy", "1"),
        ("acc_sweep", BATCH),
        ("acc_left", "2"),
    ]
    assert _round_trip(result) == words.AcceptOutcome(
        pause="done",
        withdrew=3,
        skipped=2,
        named=("s1", "s2"),
        busy=1,
        broke=0,
        sweep=BATCH,
        still_working=2,
        unmarked=None,
    )


def test_not_tried_after_another_error_has_its_own_parameter() -> None:
    result = _result(withdrew=BulkResult(not_tried=("n1", "n2")), withdraw_error=True)
    pairs = dict(words.result_pairs(result))
    assert pairs["acc_error"] == "2" and "acc_busy" not in pairs
    assert (_round_trip(result).broke, _round_trip(result).busy) == (2, 0)


@pytest.mark.parametrize(
    ("kw", "sweep"),
    [
        ({"sweep": SweepResult("nothing")}, "nothing"),
        ({"sweep": SweepResult("busy")}, "busy"),
        ({"sweep_failed": True}, "failed"),
        ({}, None),
    ],
)
def test_what_the_archive_step_did(kw: dict, sweep: str | None) -> None:
    assert _round_trip(_result(**kw)).sweep == sweep


def test_a_count_above_500_is_read_back() -> None:
    result = _result(withdrew=BulkResult(changed=_fps(1201)), sweep=SweepResult("nothing"), still_working=700)
    outcome = _round_trip(result)
    assert (outcome.withdrew, outcome.still_working) == (1201, 700)


GOOD = {"done": "accepted", "acc_pause": "done", "acc_n": "1"}


def test_the_smallest_good_parameters_are_read() -> None:
    assert words.parse_result(GOOD) is not None


@pytest.mark.parametrize(
    "bad",
    [
        {"done": "saved"},
        {"acc_pause": "maybe"},
        {"acc_pause": ""},
        {"acc_n": "-1"},
        {"acc_n": "1.5"},
        {"acc_n": "1\n"},
        {"acc_n": "١"},
        {"acc_n": "9999999"},
        {"acc_skipped": "x"},
        {"acc_busy": "x"},
        {"acc_error": "x"},
        {"acc_busy": "1", "acc_error": "1"},
        {"acc_skipped": "1", "acc_skip": "<b>"},
        {"acc_skipped": "1", "acc_skip": "a,b"},
        {"acc_skipped": "6", "acc_skip": "a,b,c,d,e,f"},
        {"acc_skip": "a"},
        {"acc_sweep": "sweep-zz"},
        {"acc_sweep": BATCH + "\n"},
        {"acc_sweep": "done"},
        {"acc_left": "1"},
        {"acc_sweep": "nothing", "acc_left": "x"},
        {"acc_unmarked": "later"},
    ],
)
def test_crafted_values_show_nothing(bad: dict[str, str]) -> None:
    assert words.parse_result({**GOOD, **bad}) is None


@pytest.mark.parametrize("missing", ["done", "acc_pause", "acc_n"])
def test_a_missing_required_parameter_shows_nothing(missing: str) -> None:
    assert words.parse_result({k: v for k, v in GOOD.items() if k != missing}) is None


# ── the card ─────────────────────────────────────────────────────────────────


def test_the_card_of_a_full_run(base: Path, db: sqlite3.Connection) -> None:
    job_id = _accepted(base, db)
    _job(base, "s1", "applied", title="Dock Lead")
    _job(base, "w1", "scored", title="Stock Clerk", company="Harbor Co-op")
    _job(base, "w2", "scored", title="Night Porter", company="Ridge Co-op")
    actions.archive_jobs(db, ["id-w1", "id-w2"], batch=BATCH)
    result = _result(
        pause="done",
        withdrew=BulkResult(changed=("a", "b"), skipped=("s1",)),
        sweep=SweepResult("done", BATCH, 2),
        still_working=1,
    )
    assert _card(db, job_id, result) == words.ResultCard(
        title="Congratulations on your new job!",
        lead=None,
        lines=(
            "Your search is paused.",
            "Marked 2 applications as Withdrew.",
            "1 application was left alone, because it was just updated or findajob is still working on it: Dock Lead.",
            "Archived 2 waiting jobs.",
            "findajob is still working on 1 job, so it stays in your lists.",
        ),
        resume=True,
        withdrawn_link=True,
        undo_batch=BATCH,
    )


def test_singular_and_plural_of_every_counted_line(base: Path, db: sqlite3.Connection) -> None:
    job_id = _accepted(base, db)
    _job(base, "w1", "scored")
    actions.archive_jobs(db, ["id-w1"], batch=BATCH)
    one = _card(
        db,
        job_id,
        _result(
            withdrew=BulkResult(changed=("a",), not_tried=("n",)),
            sweep=SweepResult("done", BATCH, 1),
            still_working=1,
        ),
    ).lines
    assert one == (
        "Marked 1 application as Withdrew.",
        words.NOT_CHANGED_BUSY[0],
        "Archived 1 waiting job.",
        "findajob is still working on 1 job, so it stays in your lists.",
    )
    many = _card(
        db,
        job_id,
        _result(
            withdrew=BulkResult(changed=("a", "b"), not_tried=("n", "m")),
            withdraw_error=True,
            sweep=SweepResult("nothing"),
            still_working=3,
        ),
    ).lines
    assert many == (
        "Marked 2 applications as Withdrew.",
        words.NOT_CHANGED_ERROR[1].format(n=2),
        "No waiting jobs to archive.",
        "findajob is still working on 3 jobs, so they stay in your lists.",
    )
    assert words.count_words(1, *words.WITHDRAW_LABEL) == "Mark my 1 other open application as Withdrew"
    assert words.count_words(4, *words.ARCHIVE_LABEL) == "Archive the 4 jobs still waiting"


def test_more_than_five_refused_reads_and_n_more(base: Path, db: sqlite3.Connection) -> None:
    job_id = _accepted(base, db)
    for i in range(7):
        _job(base, f"s{i}", "applied", title=f"Clerk {i}", company=f"Co-op {i}")
    result = _result(withdrew=BulkResult(skipped=tuple(f"s{i}" for i in range(7))))
    assert dict(words.result_pairs(result))["acc_skip"] == "s0,s1,s2,s3,s4"
    assert _card(db, job_id, result).lines == (
        "7 applications were left alone, because they were just updated or findajob is still working on "
        "them: Clerk 0, Clerk 1, Clerk 2, Clerk 3, Clerk 4… and 2 more.",
    )


def test_an_outreach_title_loses_its_prefix(base: Path, db: sqlite3.Connection) -> None:
    job_id = _accepted(base, db)
    _job(base, "spec", "applied", title="[SPEC] Dock Lead", synthetic=1)
    line = _card(db, job_id, _result(withdrew=BulkResult(skipped=("spec",)))).lines[0]
    assert line.endswith(": Dock Lead.") and "SPEC" not in line


def test_a_refused_job_with_no_title_in_the_database_gets_no_line(base: Path, db: sqlite3.Connection) -> None:
    job_id = _accepted(base, db)
    assert _card(db, job_id, _result(withdrew=BulkResult(skipped=("gone",)))).lines == ()


def test_string_25_shows_only_when_archive_was_ticked(base: Path, db: sqlite3.Connection) -> None:
    job_id = _accepted(base, db)
    unticked = _result(still_working=2)
    assert "acc_left" not in dict(words.result_pairs(unticked))
    assert _card(db, job_id, unticked).lines == ()
    ticked = _result(sweep=SweepResult("nothing"), still_working=2)
    assert words.STILL_WORKING[1].format(n=2) in _card(db, job_id, ticked).lines


def test_no_withdrew_line_when_nothing_was_withdrawn(base: Path, db: sqlite3.Connection) -> None:
    """A second run after a stop may find nothing left: the card says nothing about withdrawals."""
    job_id = _accepted(base, db)
    card = _card(db, job_id, _result(pause="already", sweep=SweepResult("nothing")))
    assert card.lines == ("Your search was already paused.", "No waiting jobs to archive.")
    assert not card.withdrawn_link and card.resume


@pytest.mark.parametrize(
    ("kw", "line"),
    [
        ({"pause": "failed"}, pause_words.ACCEPT_PAUSE_FAILED),
        ({"sweep": SweepResult("busy")}, words.ARCHIVE_FAILED),
        ({"sweep_failed": True}, words.ARCHIVE_FAILED),
    ],
)
def test_a_step_that_did_not_work(base: Path, db: sqlite3.Connection, kw: dict, line: str) -> None:
    card = _card(db, _accepted(base, db), _result(**kw))
    assert card.lines == (line,)
    assert not card.resume and card.undo_batch is None


def test_a_sweep_already_undone_has_no_line_and_no_button(base: Path, db: sqlite3.Connection) -> None:
    card = _card(db, _accepted(base, db), _result(sweep=SweepResult("done", BATCH, 2)))
    assert card.lines == () and card.undo_batch is None


def test_the_card_is_absent_when_the_job_is_not_accepted(base: Path, db: sqlite3.Connection) -> None:
    job_id = _job(base, "fp", "offer")
    assert words.result_lines(db, job_id, _round_trip(_result(pause="done"))) is None


@pytest.mark.parametrize(
    ("outcome", "stage", "lead"),
    [("busy", "offer", words.UNMARKED_BUSY), ("wrong_stage", "interview", words.UNMARKED_MOVED)],
)
def test_the_card_of_an_unmarked_offer(base: Path, db: sqlite3.Connection, outcome: str, stage: str, lead: str) -> None:
    job_id = _job(base, "fp", stage)
    card = _card(db, job_id, _result(outcome=outcome, pause="done"))
    assert (card.title, card.lead, card.lines) == (None, lead, ("Your search is paused.",))


def test_a_moved_offer_gives_no_false_reason_for_the_applications_left_alone(
    base: Path, db: sqlite3.Connection
) -> None:
    """String 34 replaces string 22 there: they were refused because the offer moved."""
    job_id = _job(base, "fp", "interview")
    _job(base, "s1", "applied", title="Dock Clerk", company="Elm Co-op")
    _job(base, "s2", "applied", title="Yard Clerk", company="Oak Co-op")
    one = _card(db, job_id, _result(outcome="wrong_stage", pause="done", withdrew=BulkResult(skipped=("s1",))))
    two = _card(db, job_id, _result(outcome="wrong_stage", pause="done", withdrew=BulkResult(skipped=("s1", "s2"))))
    assert one.lines[1:] == ("1 application was left alone: Dock Clerk.",)
    assert two.lines[1:] == ("2 applications were left alone: Dock Clerk, Yard Clerk.",)
    assert "because" not in " ".join([*one.lines, *two.lines])


def test_the_card_does_not_call_a_resumed_search_paused(base: Path, db: sqlite3.Connection) -> None:
    job_id = _accepted(base, db)
    for pause in ("done", "already"):
        card = words.result_lines(db, job_id, _round_trip(_result(pause=pause)), paused=False)
        assert card is not None and card.lines == () and card.resume is False
    failed = words.result_lines(db, job_id, _round_trip(_result(pause="failed")), paused=False)
    assert failed is not None and len(failed.lines) == 1


@pytest.mark.parametrize(
    ("done", "stage", "accepted", "shows"),
    [
        (words.DONE_ALREADY, "offer", True, True),
        (words.DONE_ALREADY, "offer", False, False),
        (words.DONE_REMOVED, "offer", False, True),
        (words.DONE_REMOVED, "offer", True, False),
        (words.DONE_REMOVED, "applied", False, False),
        ("other", "offer", False, False),
    ],
)
def test_a_notice_shows_only_when_the_job_agrees(done: str, stage: str, accepted: bool, shows: bool) -> None:
    assert words.done_notice(done, stage, accepted) == (words.NOTICES[done] if shows else "")


def test_an_unmarked_busy_card_needs_the_accept_button(base: Path, db: sqlite3.Connection) -> None:
    """String 32 says to choose it again, so it shows only on an unarchived Offer."""
    outcome = _round_trip(_result(outcome="busy", pause="done"))
    moved = _job(base, "moved", "interview")
    archived = _job(base, "arch", "offer", company="Ridge Co-op")
    actions.archive_jobs(db, [archived])
    assert words.result_lines(db, moved, outcome) is None
    assert words.result_lines(db, archived, outcome) is None


def test_an_unmarked_card_goes_away_once_the_job_is_accepted(base: Path, db: sqlite3.Connection) -> None:
    job_id = _accepted(base, db)
    for name in ("busy", "wrong_stage"):
        outcome = _round_trip(_result(outcome=name, pause="done"))
        assert words.result_lines(db, job_id, outcome) is None


def test_no_card_for_an_unknown_job(db: sqlite3.Connection) -> None:
    assert words.result_lines(db, "nope", _round_trip(_result())) is None


# ── the sheet ────────────────────────────────────────────────────────────────


def test_the_sheet_lists_the_open_applications_and_counts_the_waiting_jobs(base: Path, db: sqlite3.Connection) -> None:
    job_id = _job(base, "got", "offer", title="Depot Manager", company="Northfield Depot")
    _job(base, "a", "applied", title="Dock Lead", company="Alder Co-op")
    _job(base, "o", "applied", title="[SPEC] Route Planner", company="Birch Co-op", synthetic=1)
    _job(base, "i", "interview", title="Stock Lead", company="Cedar Co-op")
    _job(base, "w", "scored", company="Elm Co-op")
    _job(base, "r", "materials_drafted", company="Fir Co-op")
    _job(base, "later", "waitlisted", company="Gum Co-op")
    view = words.sheet_view(db, job_id, base)
    assert not view.paused
    assert [(a.title, a.company, a.status) for a in view.applications] == [
        ("Dock Lead", "Alder Co-op", "Applied"),
        ("Route Planner", "Birch Co-op", "Outreach"),
        ("Stock Lead", "Cedar Co-op", "Interviewing"),
    ]
    assert view.withdraw_label == "Mark my 3 other open applications as Withdrew"
    assert view.seen == actions.applications_digest(actions.open_applications(db, job_id))
    assert (view.waiting, view.archive_label) == (2, "Archive the 2 jobs still waiting")


def test_an_empty_sheet_on_a_paused_search(base: Path, db: sqlite3.Connection) -> None:
    job_id = _job(base, "got", "offer")
    search_pause.pause(base)
    view = words.sheet_view(db, job_id, base)
    assert view.paused
    assert view.applications == () and view.withdraw_label is None
    assert view.waiting == 0 and view.archive_label is None


def test_an_accepted_second_offer_is_listed_with_its_badge(base: Path, db: sqlite3.Connection) -> None:
    _accepted(base, db, "other")
    job_id = _job(base, "got", "offer", company="Ridge Co-op")
    assert [a.status for a in words.sheet_view(db, job_id, base).applications] == ["Offer accepted"]


# ── waiting preps (#1523) ────────────────────────────────────────────────────


def test_the_queue_sentence_is_word_for_word() -> None:
    assert words.QUEUE_WONT_START == (
        "1 job in the queue won't start. It goes back to how it was, and nothing you made is deleted.",
        "{n} jobs in the queue won't start. They go back to how they were, and nothing you made is deleted.",
    )


def test_the_sheet_counts_every_queued_job_held_ones_included(base: Path, db: sqlite3.Connection) -> None:
    job_id = _job(base, "got", "offer")
    assert words.sheet_view(db, job_id, base).queue_label is None

    queued = [("a", None), ("b", "budget")]
    for count, (fp, hold) in enumerate(queued, start=1):
        row_id = _job(base, fp, "scored")
        db.execute("INSERT INTO prep_queue (job_id, action, hold_reason) VALUES (?, 'research', ?)", (row_id, hold))
        db.commit()
        label = words.sheet_view(db, job_id, base).queue_label
        assert label == words.QUEUE_WONT_START[count > 1].format(n=count)
