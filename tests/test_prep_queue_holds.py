# ruff: noqa: F811 - the ``world`` fixture is imported and used by name
"""#1523: a budget or credit stop holds the jobs in line, and only the start click clears it."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

import pytest

import findajob.prep.orchestrator as orch
from findajob import actions, find_contacts, prep_queue, spend_ceiling
from findajob.actions import ActionResult, QueuePass, request_start_waiting_preps, start_queued_preps, waiting_block
from findajob.db.migrate import apply_pending
from findajob.llm import free_mode, role_runner
from findajob.llm.openrouter import FreeModelsPaused, OpenRouterError
from tests.prep_queue_seed import World, connect, world  # noqa: F401  # the fixture is used by name


def _budget_stop(w: World) -> None:
    w.budget(10)
    w.spend(10)


def _credit_stop(w: World) -> None:
    w.credit(True)


STOPS = {"budget": _budget_stop, "credit": _credit_stop}


def _budget_back(w: World) -> None:
    w.budget(500)


def _credit_back(w: World) -> None:
    w.credit(False)


BACK = {"budget": _budget_back, "credit": _credit_back}


# ── nothing but a click starts a held job ────────────────────────────────────


def _hold_two(w: World, reason: str) -> None:
    w.waiting("a", "b")
    STOPS[reason](w)
    assert start_queued_preps(w.db) == QueuePass()
    assert w.queue() == {"a": reason, "b": reason}


def _assert_only_a_click_starts_them(w: World, reason: str) -> None:
    assert start_queued_preps(w.db) == QueuePass()
    assert w.launched == []
    assert w.queue() == {"a": reason, "b": reason}

    assert request_start_waiting_preps(w.db) == ActionResult("done")
    assert w.launched == []  # the click launches nothing itself
    assert start_queued_preps(w.db).started == ("a", "b")


def test_a_new_month_starts_nothing_after_a_budget_stop(world: World) -> None:
    _hold_two(world, "budget")
    world.next_month()
    assert not spend_ceiling.over_budget(world.db)

    _assert_only_a_click_starts_them(world, "budget")


@pytest.mark.parametrize("dollars", [500.0, None], ids=["raised", "removed"])
def test_a_raised_or_removed_budget_starts_nothing(world: World, dollars: float | None) -> None:
    _hold_two(world, "budget")
    world.budget(dollars)

    _assert_only_a_click_starts_them(world, "budget")


def test_new_credit_starts_nothing(world: World) -> None:
    _hold_two(world, "credit")
    world.credit(False)

    _assert_only_a_click_starts_them(world, "credit")


@pytest.mark.parametrize("reason", ["budget", "credit"])
def test_a_restart_starts_nothing(world: World, reason: str) -> None:
    _hold_two(world, reason)
    BACK[reason](world)
    world.db.close()
    spend_ceiling._alerts_fired.clear()
    world.db = connect(world.path)
    apply_pending(world.db)

    _assert_only_a_click_starts_them(world, reason)


def test_after_a_restart_only_the_row_in_line_starts(world: World) -> None:
    world.waiting("held", hold="credit")
    world.waiting("line")
    world.db.close()
    world.db = connect(world.path)
    apply_pending(world.db)

    assert start_queued_preps(world.db).started == ("line",)

    assert world.queue() == {"held": "credit"}


# ── setting a hold ───────────────────────────────────────────────────────────


def _slots_full(w: World) -> None:
    w.running("r1", "r2", "r3")


def _waiting_after_a_pause(w: World) -> None:
    w.job("x")
    w.task("x", "paused")


@pytest.mark.parametrize("busy", [_slots_full, _waiting_after_a_pause], ids=["slots full", "after a pause"])
@pytest.mark.parametrize("reason", ["budget", "credit"])
def test_a_stop_is_recorded_while_nothing_could_start(world: World, reason: str, busy: Callable[[World], None]) -> None:
    busy(world)
    world.waiting("a", "b")
    STOPS[reason](world)

    start_queued_preps(world.db)

    assert world.queue() == {"a": reason, "b": reason}
    assert [(e["reason"], e["count"]) for e in world.events("prep_queue_held")] == [(reason, 2)]


def test_a_hold_keeps_an_earlier_reason(world: World) -> None:
    world.waiting("old", hold="credit")
    world.waiting("a")
    _budget_stop(world)

    start_queued_preps(world.db)

    assert world.queue() == {"old": "credit", "a": "budget"}


def test_no_credit_holds_in_free_mode_when_a_role_is_paid(world: World) -> None:
    world.free_mode(free_mode.KIND_ROLES["prep"] - {"company_researcher"})
    world.waiting("a")
    world.credit(True)

    start_queued_preps(world.db)

    assert world.queue() == {"a": "credit"}


def test_no_credit_does_not_stop_work_that_is_all_free(world: World) -> None:
    world.free_mode(free_mode.KIND_ROLES["prep"])
    world.waiting("a")
    world.credit(True)

    assert start_queued_preps(world.db).started == ("a",)
    assert world.credit_checks == 0


@pytest.mark.parametrize("answer", [None, False], ids=["unknown", "has credit"])
def test_no_answer_about_credit_holds_nothing(world: World, answer: bool | None) -> None:
    world.waiting("a")
    world.credit(answer)

    assert start_queued_preps(world.db).started == ("a",)


@pytest.mark.parametrize("left", [0, -0.5])
def test_a_used_up_key_limit_holds_until_the_start_click(world: World, left: float) -> None:
    """The limit can reset by itself, and the account still has credit."""
    world.waiting("a", "b")
    world.limit_remaining = left
    world.credit(False)

    assert start_queued_preps(world.db) == QueuePass()

    assert world.launched == []
    assert world.queue() == {"a": "credit", "b": "credit"}
    assert waiting_block(world.db) == "credit"
    assert request_start_waiting_preps(world.db) == ActionResult("no_credit")
    assert world.queue() == {"a": "credit", "b": "credit"}
    assert world.credit_checks == 1  # no request of its own

    world.limit_remaining = 25
    world.credit(False)
    assert start_queued_preps(world.db) == QueuePass()
    assert request_start_waiting_preps(world.db) == ActionResult("done")
    assert start_queued_preps(world.db).started == ("a", "b")


@pytest.mark.parametrize("left", [None, 0.01], ids=["no limit", "some left"])
def test_a_key_limit_that_is_not_used_up_holds_nothing(world: World, left: float | None) -> None:
    world.waiting("a")
    world.limit_remaining = left
    world.credit(False)

    assert start_queued_preps(world.db).started == ("a",)


def test_a_used_up_key_limit_does_not_change_the_free_mode_answer(world: World) -> None:
    world.limit_remaining = 0
    world.credit(False)

    assert free_mode.credit_used_up(["prep"]) is True
    assert free_mode._key_has_no_credit() is False


def test_credit_used_up_refuses_an_unknown_kind(world: World) -> None:
    with pytest.raises(ValueError):
        free_mode.credit_used_up(["no_such_kind"])


def test_over_budget_reads_and_sends_nothing(world: World) -> None:
    assert spend_ceiling.over_budget(world.db) is False  # no budget set
    world.budget(10)
    world.spend(9.99)
    assert spend_ceiling.over_budget(world.db) is False
    world.spend(0.01)
    assert spend_ceiling.over_budget(world.db) is True
    assert world.notices == []


def test_a_locked_database_while_holding_leaves_the_line_for_the_next_pass(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.waiting("a")
    _budget_stop(world)
    monkeypatch.setattr(spend_ceiling, "_maybe_fire_threshold_alerts", lambda *_a: None)
    world.db.execute("PRAGMA busy_timeout = 0")
    other = connect(world.path)
    other.execute("BEGIN IMMEDIATE")
    try:
        assert start_queued_preps(world.db) == QueuePass()
    finally:
        other.rollback()
        other.close()

    assert world.queue() == {"a": None}
    start_queued_preps(world.db)
    assert world.queue() == {"a": "budget"}


# ── the start click ──────────────────────────────────────────────────────────


def test_start_clears_both_kinds_and_keeps_the_order(world: World) -> None:
    world.waiting("a", hold="budget")
    world.waiting("b", hold="credit")
    world.waiting("c")

    assert request_start_waiting_preps(world.db) == ActionResult("done")

    assert world.queue() == {"a": None, "b": None, "c": None}
    assert start_queued_preps(world.db).started == ("a", "b", "c")


def test_start_with_nothing_held_is_already(world: World) -> None:
    world.waiting("a")
    world.credit(True)

    assert request_start_waiting_preps(world.db) == ActionResult("already")
    assert world.credit_checks == 0


@pytest.mark.parametrize(("reason", "outcome"), [("budget", "spend_ceiling"), ("credit", "no_credit")])
def test_start_while_blocked_clears_nothing(world: World, reason: str, outcome: str) -> None:
    world.waiting("a", hold="budget")
    world.waiting("b", hold="credit")
    STOPS[reason](world)

    assert request_start_waiting_preps(world.db).outcome == outcome

    assert world.queue() == {"a": "budget", "b": "credit"}
    assert not world.db.in_transaction
    assert world.notices == []


def test_start_on_a_locked_database_is_busy(world: World) -> None:
    world.waiting("a", hold="budget")
    world.warm_credit()
    world.db.execute("PRAGMA busy_timeout = 0")
    other = connect(world.path)
    other.execute("BEGIN IMMEDIATE")
    try:
        assert request_start_waiting_preps(world.db) == ActionResult("busy")
    finally:
        other.rollback()
        other.close()

    assert world.queue() == {"a": "budget"}
    assert not world.db.in_transaction


def test_start_refuses_an_open_transaction(world: World) -> None:
    world.waiting("a", hold="budget")
    world.db.execute("UPDATE jobs SET apply_flag=1")
    with pytest.raises(RuntimeError):
        request_start_waiting_preps(world.db)


# ── start against a pass ─────────────────────────────────────────────────────


def _click(w: World) -> str:
    other = connect(w.path)
    try:
        return request_start_waiting_preps(other).outcome
    finally:
        other.close()


def test_start_lands_between_the_budget_check_and_the_hold(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.waiting("held", hold="budget")
    world.waiting("line")
    _budget_stop(world)
    real_gate = spend_ceiling.check_launch_gate
    clicks: list[str] = []

    def _gate(db: sqlite3.Connection):
        refused = real_gate(db)
        world.budget(500)
        clicks.append(_click(world))
        return refused

    monkeypatch.setattr(spend_ceiling, "check_launch_gate", _gate)

    assert start_queued_preps(world.db) == QueuePass()

    assert clicks == ["done"]
    assert world.queue() == {"held": None, "line": None}


def test_start_lands_between_the_credit_check_and_the_hold(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.waiting("held", hold="credit")
    world.waiting("line")
    real_check = free_mode.credit_used_up
    clicks: list[str] = []

    def _check(kinds):
        if clicks:
            return real_check(kinds)
        clicks.append("")
        clicks[0] = _click(world)
        return True  # what this pass was told before the credit came back

    monkeypatch.setattr(free_mode, "credit_used_up", _check)

    assert start_queued_preps(world.db) == QueuePass()

    assert clicks == ["done"]
    assert world.queue() == {"held": None, "line": "credit"}


@pytest.mark.parametrize("reason", ["budget", "credit"])
def test_start_after_the_hold_clears_it(world: World, reason: str) -> None:
    _hold_two(world, reason)
    BACK[reason](world)

    assert _click(world) == "done"

    assert start_queued_preps(world.db).started == ("a", "b")


@pytest.mark.parametrize("reason", ["budget", "credit"])
def test_a_stop_after_the_click_holds_again(world: World, reason: str) -> None:
    _hold_two(world, reason)
    BACK[reason](world)
    assert _click(world) == "done"
    world.budget(10)
    STOPS[reason](world)

    assert start_queued_preps(world.db) == QueuePass()

    assert world.queue() == {"a": reason, "b": reason}


# ── a 402 during a prep ──────────────────────────────────────────────────────

NO_CREDIT = OpenRouterError("out of credit", kind="payment", status_code=402)
NO_CREDIT_FREE = FreeModelsPaused(reason="no_credit", role="company_researcher")


def _run_prep(w: World, monkeypatch: pytest.MonkeyPatch, error: Exception) -> dict[str, str | None]:
    """A prep process whose one call answers ``error``. Returns the queue as it was right after that call."""
    seen: dict[str, str | None] = {}

    def _phase_a(*_a: object, **_kw: object) -> bool:
        try:
            role_runner.run_role("company_researcher", "prompt")
        finally:
            seen.update(w.queue())
        return False

    def _complete(**_kw: object) -> None:
        raise error

    monkeypatch.setattr(orch, "DB_PATH", str(w.path))
    monkeypatch.setattr(orch, "load_env", lambda: None)
    monkeypatch.setattr(orch, "_run_prep_phase_a", _phase_a)
    monkeypatch.setattr(orch, "_recover_from_unhandled_exception", lambda *_a, **_kw: None)
    monkeypatch.setattr(role_runner, "complete", _complete)
    monkeypatch.setattr("sys.argv", ["prep_application.py", "--phase=a", "Acme", "Sr Ops", "https://x.test", "run"])
    try:
        orch.main()
    except FreeModelsPaused:
        pass
    return seen


@pytest.mark.parametrize("error", [NO_CREDIT, NO_CREDIT_FREE], ids=["paid mode", "free mode"])
def test_a_402_holds_the_line_until_the_start_click(
    world: World, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """A key that once had credit: OpenRouter says it is not a free-tier key and gives no balance."""
    world.waiting("a", "b", "c")
    world.credit(False)
    held = {"a": "credit", "b": "credit", "c": "credit"}

    assert _run_prep(world, monkeypatch, error) == held  # already before the run ends and frees its slot

    assert start_queued_preps(world.db) == QueuePass()
    world.credit(False)  # credit is added; nothing about it starts a job
    assert start_queued_preps(world.db) == QueuePass()
    assert world.queue() == held
    assert [(e["reason"], e["count"]) for e in world.events("prep_queue_held")] == [("credit", 3)]

    assert request_start_waiting_preps(world.db) == ActionResult("done")
    assert start_queued_preps(world.db).started == ("a", "b", "c")


def test_a_402_holds_nothing_queued_after_it(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.waiting("a")
    world.credit(False)
    _run_prep(world, monkeypatch, NO_CREDIT)
    world.waiting("later")

    assert start_queued_preps(world.db).started == ("later",)

    assert world.queue() == {"a": "credit"}


def test_a_402_keeps_a_budget_hold(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.waiting("a", hold="budget")
    world.waiting("b")

    _run_prep(world, monkeypatch, NO_CREDIT)

    assert world.queue() == {"a": "budget", "b": "credit"}


@pytest.mark.parametrize(
    "error",
    [
        OpenRouterError("busy", kind="rate_limit", status_code=429),
        OpenRouterError("bad key", kind="auth", status_code=401),
        OpenRouterError("no network", kind="network"),
        FreeModelsPaused(reason="daily_cap", role="company_researcher"),
        FreeModelsPaused(reason="busy", role="company_researcher"),
    ],
    ids=["429", "401", "network", "daily cap", "free busy"],
)
def test_another_error_holds_nothing(world: World, monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    world.waiting("a")

    assert _run_prep(world, monkeypatch, error) == {"a": None}


def test_a_402_outside_a_prep_holds_nothing(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Also after a prep in the same process: the hook ends with the run."""
    _run_prep(world, monkeypatch, NO_CREDIT)
    world.waiting("a")

    assert role_runner.run_role("company_researcher", "prompt") == ""

    assert world.queue() == {"a": None}


def test_start_with_still_no_credit_holds_the_rest_again(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The key check cannot see an account spent down to zero, so the click goes through."""
    world.waiting("a", "b", "c", "d", "e", hold="credit")
    world.credit(False)
    assert request_start_waiting_preps(world.db) == ActionResult("done")
    assert start_queued_preps(world.db).started == ("a", "b", "c")

    _run_prep(world, monkeypatch, NO_CREDIT)
    for job_id in ("a", "b", "c"):  # they fail and reset, as any prep does
        world.db.execute(
            "UPDATE background_tasks SET status='failed', finished_at=datetime('now') WHERE job_id=?", (job_id,)
        )
        assert actions.reset_prep_to_scored(world.db, job_id, reason="subprocess_failed")
    world.forget_tasks()

    for _ in range(3):
        assert start_queued_preps(world.db) == QueuePass()
    assert world.launched == ["a", "b", "c"]
    assert world.queue() == {"d": "credit", "e": "credit"}


def test_a_late_402_holds_jobs_the_user_just_released(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """On purpose: a 402 is fresh evidence whenever its run began, and costs one more click."""
    world.running("older")
    world.waiting("a", "b", hold="credit")
    world.credit(False)
    assert request_start_waiting_preps(world.db) == ActionResult("done")

    _run_prep(world, monkeypatch, NO_CREDIT)

    assert start_queued_preps(world.db) == QueuePass()
    assert world.queue() == {"a": "credit", "b": "credit"}


def _contacts_run(w: World, monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    def _complete(**_kw: object) -> None:
        raise error

    contact = dict.fromkeys(("first", "connected_on", "url"), "")
    contact |= {"name": "Pat Doe", "title": "Recruiter", "company": "Acme"}
    monkeypatch.setattr(find_contacts, "DB_PATH", str(w.path))
    monkeypatch.setattr(find_contacts, "load_env", lambda: None)
    monkeypatch.setattr(find_contacts, "PROFILE_PATH", str(w.base / "missing.md"))
    monkeypatch.setattr(find_contacts, "read_candidate_name", lambda: "Sam")
    monkeypatch.setattr(find_contacts, "load_voice_samples", lambda: "")
    monkeypatch.setattr(find_contacts, "load_ranking_boost_terms", lambda: [])
    monkeypatch.setattr(find_contacts, "find_contacts", lambda _company: [contact])
    monkeypatch.setattr(find_contacts, "complete", _complete)
    monkeypatch.setattr("sys.argv", ["find_contacts.py", "Acme", "jd", str(w.base), "SAM", "ts", "0", "run"])
    try:
        find_contacts.main()
    except SystemExit:
        pass


@pytest.mark.parametrize(
    ("error", "held"),
    [(NO_CREDIT, "credit"), (NO_CREDIT_FREE, "credit"), (OpenRouterError("x", kind="network"), None)],
    ids=["paid mode", "free mode", "another error"],
)
def test_a_402_while_drafting_outreach_holds_the_line(
    world: World, monkeypatch: pytest.MonkeyPatch, error: Exception, held: str | None
) -> None:
    world.waiting("a", "b")

    _contacts_run(world, monkeypatch, error)

    assert world.queue() == {"a": held, "b": held}


@pytest.mark.parametrize("log_works", [True, False])
def test_a_hold_that_fails_never_breaks_the_prep(
    world: World, monkeypatch: pytest.MonkeyPatch, log_works: bool
) -> None:
    world.waiting("a")

    def _locked(*_a: object, **_kw: object) -> sqlite3.Connection:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(prep_queue, "connect", _locked)
    if log_works:
        prep_queue.hold_line_for_credit(world.path)
        assert len(world.events("prep_queue_hold_failed")) == 1
    else:
        world.unwritable_log(monkeypatch)
        prep_queue.hold_line_for_credit(world.path)  # does not raise

    assert world.queue() == {"a": None}


# ── nothing outward under the write lock ─────────────────────────────────────


def test_no_alert_and_no_web_request_under_the_write_lock(world: World) -> None:
    """Every faked notice, credit check and launch tries the write lock from a second connection."""
    world.waiting("a", "b")
    _budget_stop(world)
    start_queued_preps(world.db)
    assert {kind for kind, _t, _b in world.notices} == {"spend_ceiling_reached", "spend_ceiling_warning"}

    world.budget(None)
    world.credit(False)
    assert request_start_waiting_preps(world.db).outcome == "done"
    world.popen_error = OSError("no more processes")
    world.credit(False)
    start_queued_preps(world.db)

    assert world.notices[-1][0] == "prep_failure"
    assert world.credit_checks == 2
    assert world.lock_errors == []


def test_the_lock_probe_sees_a_held_lock(world: World) -> None:
    world.db.execute("BEGIN IMMEDIATE")
    world.outward("probe")
    world.db.rollback()

    assert world.lock_errors == ["probe"]
    world.lock_errors.clear()


# ── what blocks the held jobs now ────────────────────────────────────────────


def test_waiting_block(world: World) -> None:
    world.waiting("a", hold="budget")
    assert waiting_block(world.db) is None

    _credit_stop(world)
    assert waiting_block(world.db) == "credit"

    _budget_stop(world)
    assert waiting_block(world.db) == "budget"  # the budget comes first
    assert world.notices == []
    assert prep_queue.rows(world.db)[0].hold_reason == "budget"
    assert actions.request_start_waiting_preps(world.db).outcome == "no_credit"


# ── a job whose models are all free needs no credit ──────────────────────────


def _only_drafts_are_free(w: World) -> None:
    """Free mode where every role that writes drafts is free and the research still needs a paid model."""
    w.free_mode(free_mode.KIND_ROLES["prep_phase_b"])
    w.credit(True)


def test_no_credit_holds_only_the_jobs_that_need_a_paid_model(world: World) -> None:
    world.waiting("r1")
    world.waiting("w", action="write")
    world.waiting("r2", action="redo")
    _only_drafts_are_free(world)

    assert start_queued_preps(world.db) == QueuePass(started=("w",))

    assert world.launched == ["w"]
    assert world.queue() == {"r1": "credit", "r2": "credit"}
    assert start_queued_preps(world.db) == QueuePass()  # and nothing starts them by itself


def test_no_credit_found_at_a_gate_holds_only_the_jobs_that_need_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.waiting("r1")
    world.waiting("w", action="write")
    world.waiting("r2")
    refused: list[str] = []

    def _refusal(kind: str) -> str | None:
        if kind != "prep":
            return None
        refused.append(kind)
        return free_mode.D6_SENTENCE

    monkeypatch.setattr(free_mode, "credit_used_up", lambda kinds: bool(refused) and "prep" in kinds)
    monkeypatch.setattr(free_mode, "launch_refusal", _refusal)

    assert start_queued_preps(world.db) == QueuePass(started=("w",))

    assert refused == ["prep"]  # r2 was held with r1 and not asked about again
    assert world.queue() == {"r1": "credit", "r2": "credit"}


def test_the_start_click_starts_what_needs_no_credit_and_keeps_the_rest_held(world: World) -> None:
    """After a 402 or a budget stop, which hold the whole line."""
    world.waiting("r", hold="credit")
    world.waiting("w", action="write", hold="credit")
    world.waiting("b", hold="budget")
    _only_drafts_are_free(world)
    assert start_queued_preps(world.db) == QueuePass()

    assert waiting_block(world.db) is None
    assert request_start_waiting_preps(world.db) == ActionResult("done")
    assert world.queue() == {"r": "credit", "w": None, "b": "budget"}
    assert start_queued_preps(world.db).started == ("w",)

    assert waiting_block(world.db) == "credit"
    assert request_start_waiting_preps(world.db) == ActionResult("no_credit")
    assert world.queue() == {"r": "credit", "b": "budget"}


def test_a_hold_set_while_the_start_click_asks_about_credit_stays(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The click is for the holds the user saw. A Redo held since then would delete its drafts unasked."""
    world.waiting("seen", hold="budget")
    world.waiting("redo", action="redo")
    ask = actions._kinds_without_credit

    def _a_prep_is_refused_meanwhile(rows: list[prep_queue.QueueEntry]) -> set[str]:
        answer = ask(rows)
        prep_queue.hold_line_for_credit(world.path)
        return answer

    monkeypatch.setattr(actions, "_kinds_without_credit", _a_prep_is_refused_meanwhile)

    assert request_start_waiting_preps(world.db) == ActionResult("done")

    assert world.queue() == {"seen": None, "redo": "credit"}


def test_a_job_in_line_that_needs_credit_does_not_block_the_start_click(world: World) -> None:
    world.waiting("line")
    world.waiting("w", action="write", hold="budget")
    _only_drafts_are_free(world)

    assert waiting_block(world.db) is None
    assert request_start_waiting_preps(world.db) == ActionResult("done")


def test_a_402_still_holds_the_jobs_whose_models_are_all_free(world: World) -> None:
    world.waiting("r")
    world.waiting("w", action="write")
    _only_drafts_are_free(world)

    prep_queue.hold_line_for_credit(world.path)

    assert world.queue() == {"r": "credit", "w": "credit"}
    assert start_queued_preps(world.db) == QueuePass()
