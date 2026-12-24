# ruff: noqa: F811 - the ``world`` fixture is imported and used by name
"""The same company research is never bought by two runs at once (#1614).

An interview-prep run can buy a job's company research (#1585) and takes many minutes. While it goes, no
click and no queued start may buy it again.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions, prep_queue
from findajob.prep import orchestrator as prep
from findajob.web.launch_refusal import TOAST_DETAIL_HEADER
from tests.job_page_seed import make_base, seed_job
from tests.plain_copy import visible_text
from tests.prep_queue_seed import World, connect, world  # noqa: F401  # the fixture is used by name
from tests.test_interview_research_run import FIT, RESEARCH_ROLES
from tests.test_interview_research_run import World as RunWorld

HX = {"HX-Request": "true"}
BUSY = "findajob is still working on this job. Try again when it finishes."


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def launched(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The script of every run started, in order. None really runs, so its task stays ``running``."""
    scripts: list[str] = []

    class _FakePopen:
        pid = 99999

        def __init__(self, args, **_kw):
            scripts.append(next(Path(a).name for a in args if str(a).endswith(".py")))

    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
    return scripts


@pytest.fixture()
def client(base: Path, launched: list[str]) -> TestClient:
    from findajob.web.app import create_app

    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, follow_redirects=False)


def _stage(base: Path, fp: str) -> str:
    with sqlite3.connect(base / "pipeline.db") as conn:
        return conn.execute("SELECT stage FROM jobs WHERE fingerprint=?", (fp,)).fetchone()[0]


# The clicks after "Research the company and write my notes", and the click that would buy it again.
WAYS_BACK = {
    "undo-twice": (["undo-interview", "undo-applied"], "research"),
    "pass-and-undo": (["withdrew-backup", "pass", "undo-pass"], "research"),
    "later": (["undo-interview", "undo-applied", "later"], "bring-back-research"),
}


@pytest.mark.parametrize("way", WAYS_BACK)
def test_a_job_taken_back_does_not_buy_its_research_again(
    client: TestClient, base: Path, launched: list[str], way: str
) -> None:
    fp = "fp"
    seed_job(base, fingerprint=fp, stage="scored")
    clicks, buy_again = WAYS_BACK[way]
    for click in ("applied", "interview", "interview-research", *clicks):
        answer = client.post(f"/jobs/{fp}/{click}", headers=HX if click == "undo-applied" else {})
        assert answer.status_code < 400, click
    assert launched == ["interview_prep.py"]
    before = _stage(base, fp)
    assert before == ("waitlisted" if way == "later" else "scored")

    answer = client.post(f"/jobs/{fp}/{buy_again}")

    assert launched == ["interview_prep.py"], "a second run started, and pays for the same research"
    assert _stage(base, fp) == before
    assert "action_error=interview_running" in answer.headers["location"]
    assert BUSY in client.get(answer.headers["location"]).text


# ── the two places that would not say it ─────────────────────────────────────


def _interview_run(base: Path, job_id: str) -> None:
    with sqlite3.connect(base / "pipeline.db") as conn:
        conn.execute(
            "INSERT INTO background_tasks (job_id, kind, status) VALUES (?, 'interview_prep', 'running')", (job_id,)
        )


def test_the_deck_says_it_and_stays_on_the_job(client: TestClient, base: Path, launched: list[str]) -> None:
    job_id = seed_job(base, fingerprint="s9", title="Dock Lead", relevance_score=9)
    seed_job(base, fingerprint="g7", title="Inventory Planner", relevance_score=7)
    _interview_run(base, job_id)

    answer = client.post("/jobs/s9/research", data={"next": "decide", "n": "0"})

    assert answer.headers["location"] == "/decide/?n=0&action_error=interview_running"
    text = visible_text(client.get(answer.headers["location"]).text)
    assert BUSY in text
    assert "Dock Lead" in text and "1 of 2" in text
    assert launched == []


@pytest.mark.parametrize(("stage", "route"), [("scored", "prep"), ("waitlisted", "reactivate-and-prep")])
def test_the_old_board_says_it(client: TestClient, base: Path, launched: list[str], stage: str, route: str) -> None:
    _interview_run(base, seed_job(base, fingerprint="fp", stage=stage))

    answer = client.post(f"/board/jobs/fp/{route}", headers=HX)

    assert (answer.status_code, answer.json()["detail"]) == (409, BUSY)
    assert answer.headers[TOAST_DETAIL_HEADER] == "1"
    assert (launched, _stage(base, "fp")) == ([], stage)


# ── the queue ────────────────────────────────────────────────────────────────

GATES: dict[str, Callable[..., actions.ActionResult]] = {
    "research": actions.request_prep,
    "bring_back": actions.request_reactivate_and_prep,
}
STAGES = {"research": "scored", "bring_back": "waitlisted"}
BOTH = pytest.mark.parametrize("action", GATES)


@BOTH
def test_a_queued_job_keeps_its_place_and_starts_after_the_run(world: World, action: str) -> None:
    world.waiting("a", action=action)
    world.waiting("b")
    world.task("a", "running", kind="interview_prep")
    place = world.queue_id("a")

    assert actions.start_queued_preps(world.db).started == ("b",)
    assert world.launched == ["b"]
    assert world.queue() == {"a": None}
    assert world.queue_id("a") == place
    assert world.stage("a") == STAGES[action]

    world.db.execute("UPDATE background_tasks SET status='failed' WHERE kind='interview_prep'")
    world.db.commit()
    assert actions.start_queued_preps(world.db).started == ("a",)
    assert world.launched == ["b", "a"]
    assert actions.start_queued_preps(world.db).started == ()


@BOTH
@pytest.mark.parametrize("why", ["a free place", "every place taken", "others in line"])
def test_a_click_during_the_run_does_not_queue_the_job(world: World, action: str, why: str) -> None:
    if why != "a free place":
        world.running("r1", "r2", "r3")
    if why == "others in line":
        world.waiting("b")
    before = world.queue()
    world.job("a", STAGES[action])
    world.task("a", "running", kind="interview_prep")

    assert GATES[action](world.db, "fp_a") == actions.ActionResult("interview_running")

    assert (world.launched, world.queue(), world.stage("a")) == ([], before, STAGES[action])


@pytest.mark.parametrize("action", ["research", "bring_back"])
def test_the_queue_refuses_the_row_itself(world: World, action: str) -> None:
    world.job("a", STAGES[action])
    world.task("a", "running", kind="interview_prep")
    assert prep_queue.add(world.db, "a", action, STAGES[action]) is False


@BOTH
def test_a_click_on_a_job_already_in_line_says_queued(world: World, action: str) -> None:
    """It starts by itself after the run, so there is nothing to try again."""
    world.waiting("a", action=action)
    world.task("a", "running", kind="interview_prep")

    assert GATES[action](world.db, "fp_a").outcome == "queued"
    assert (world.launched, world.queue()) == ([], {"a": None})


def test_writing_the_application_is_not_held_up(world: World) -> None:
    """It buys no research."""
    world.job("a", "briefing_ready", folder="Acme_Sr_Ops_2026-05-13_120000")
    world.task("a", "running", kind="interview_prep")
    assert actions.request_continue_prep(world.db, "fp_a").outcome == "done"


def test_writing_the_application_waits_in_line_as_before(world: World) -> None:
    world.running("r1", "r2", "r3")
    world.job("a", "briefing_ready", folder="Acme_Sr_Ops_2026-05-13_120000")
    world.task("a", "running", kind="interview_prep")
    assert actions.request_continue_prep(world.db, "fp_a").outcome == "queued"


@BOTH
def test_a_running_prep_keeps_its_own_answer(world: World, action: str) -> None:
    world.job("a", STAGES[action])
    world.task("a", "running", kind="interview_prep")
    world.task("a", "running")
    assert GATES[action](world.db, "fp_a").outcome == "prep_running"


@BOTH
def test_a_run_that_ends_right_after_the_refusal_is_still_named(
    world: World, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """The deck would say that the job had changed, and the old board would drop its row."""
    world.job("a", STAGES[action])
    world.task("a", "succeeded", kind="prep")
    world.task("a", "running", kind="interview_prep")
    world.task("a", "failed", kind="prep_phase_b")  # started later, ended earlier
    real = actions.claim_prep_slot

    def _claim_then_end(*args: object, **kwargs: object) -> str:
        answer = real(*args, **kwargs)  # type: ignore[arg-type]
        world.db.execute(
            "UPDATE background_tasks SET status='succeeded', finished_at=datetime('now') WHERE status='running'"
        )
        world.db.commit()
        return answer

    monkeypatch.setattr(actions, "claim_prep_slot", _claim_then_end)
    assert GATES[action](world.db, "fp_a").outcome == "interview_running"


# ── two starts at the same moment ────────────────────────────────────────────


@BOTH
def test_an_interview_run_that_starts_after_the_first_look_still_wins(
    world: World, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """The first look finds nothing. The claim itself must refuse."""
    world.job("a", STAGES[action])
    real = actions._wait_in_line

    def _look_then_start(*args: object, **kwargs: object) -> actions.ActionResult | None:
        answer = real(*args, **kwargs)  # type: ignore[arg-type]
        other = connect(world.path)
        other.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES ('a', 'interview_prep', 'running')")
        other.commit()
        other.close()
        assert answer is None
        return answer

    monkeypatch.setattr(actions, "_wait_in_line", _look_then_start)

    assert GATES[action](world.db, "fp_a").outcome == "interview_running"
    assert (world.launched, world.stage("a"), world.queue()) == ([], STAGES[action], {})


@BOTH
def test_a_claim_that_waits_for_the_launch_sees_it(world: World, monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    """The launch holds the write lock, not yet committed, when the click's claim arrives."""
    world.job("a", STAGES[action])
    launching = connect(world.path)
    launching.execute("BEGIN IMMEDIATE")
    launching.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES ('a', 'interview_prep', 'running')")
    answers: list[str] = []
    claiming = threading.Event()
    real = actions.claim_prep_slot

    def _claim(*args: object, **kwargs: object) -> str:
        claiming.set()
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(actions, "claim_prep_slot", _claim)

    def _click() -> None:
        db = connect(world.path)
        try:
            answers.append(GATES[action](db, "fp_a").outcome)
        finally:
            db.close()

    click = threading.Thread(target=_click)
    click.start()
    assert claiming.wait(timeout=20)
    time.sleep(0.3)
    assert answers == []  # it waits for the lock
    launching.commit()
    launching.close()
    click.join(timeout=20)

    assert answers == ["interview_running"]
    assert (world.launched, world.stage("a")) == ([], STAGES[action])


# ── real interview runs, with every model call counted ───────────────────────


@pytest.fixture()
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launched: list[str]) -> RunWorld:
    made = RunWorld(tmp_path, monkeypatch)
    monkeypatch.setattr(prep, "BASE", str(made.base))
    monkeypatch.setattr(prep, "DB_PATH", str(made.db_path))
    monkeypatch.setattr(prep, "ntfy_send", lambda *_a, **_k: None)
    return made


def _click(run: RunWorld, gate: Callable[..., actions.ActionResult], **kwargs: object) -> actions.ActionResult:
    db = connect(run.db_path)
    try:
        return gate(db, "fp", **kwargs)
    finally:
        db.close()


def _taken_back_during_the_research(run: RunWorld, clicks: list[str], last: object) -> None:
    """The user takes the job back, and tries to buy the research, before the run has saved it."""

    def answer() -> object:
        run.sql("UPDATE jobs SET stage='scored' WHERE id=?", run.job_id)
        clicks.append(_click(run, actions.request_prep).outcome)
        if isinstance(last, BaseException):
            raise last
        return last

    run.answers["fit_analyst"] = answer


def test_research_saved_by_the_run_is_used_by_the_next_click(run: RunWorld, launched: list[str]) -> None:
    run.seed()
    clicks: list[str] = []
    _taken_back_during_the_research(run, clicks, FIT)

    assert run.run() == "succeeded"
    assert clicks == ["interview_running"]
    assert run.calls == RESEARCH_ROLES

    assert _click(run, actions.request_prep) == actions.ActionResult("done", stage="briefing_ready")
    assert (run.calls, launched) == (RESEARCH_ROLES, [])


@BOTH
def test_a_row_that_waited_through_the_run_uses_its_research(run: RunWorld, launched: list[str], action: str) -> None:
    run.seed()
    waiting: list[actions.QueuePass] = []

    def _taken_back_and_in_line() -> str:
        run.sql("UPDATE jobs SET stage=? WHERE id=?", STAGES[action], run.job_id)
        run.sql("INSERT INTO prep_queue (job_id, action) VALUES (?, ?)", run.job_id, action)
        db = connect(run.db_path)
        waiting.append(actions.start_queued_preps(db))
        db.close()
        return FIT

    run.answers["fit_analyst"] = _taken_back_and_in_line
    assert run.run() == "succeeded"
    assert (waiting, launched) == ([actions.QueuePass()], [])

    db = connect(run.db_path)
    assert actions.start_queued_preps(db).started == (run.job_id,)
    task = db.execute("SELECT id FROM background_tasks WHERE kind='prep'").fetchone()[0]
    db.close()
    assert launched == ["prep_application.py"]
    job = run.job()
    assert prep._run_prep_phase_a(job["company"], job["title"], job["url"], job["id"], task_id=task) is True

    assert run.job()["stage"] == "briefing_ready"
    assert run.calls == RESEARCH_ROLES  # the first run's only


def test_after_a_run_that_saved_nothing_research_can_start_once(run: RunWorld, launched: list[str]) -> None:
    run.seed()
    clicks: list[str] = []
    _taken_back_during_the_research(run, clicks, RuntimeError("the model answered nothing"))

    assert run.run() == "failed"
    assert (clicks, launched) == (["interview_running"], [])

    assert _click(run, actions.request_prep).outcome == "done"
    assert _click(run, actions.request_prep).outcome == "already"
    assert launched == ["prep_application.py"]


def test_an_interview_run_that_comes_second_buys_nothing(run: RunWorld, launched: list[str]) -> None:
    """The claim won just before the interview run's task was written: the run stops before its first call."""
    run.seed(stage="scored")
    assert _click(run, actions.request_prep).outcome == "done"

    assert run.run() == "succeeded"

    assert run.calls == []
    assert launched == ["prep_application.py"]
