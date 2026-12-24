"""Research for an interview on a job applied to without it, on the job page (#1585).

The gate is ``actions.request_interview_research``; the Interviewing step's states are
``job_actions.interview_step``. ``subprocess.Popen`` is faked, and so is the question whether the click
costs money (``free_mode.click_costs_money``).
"""

from __future__ import annotations

import html as html_lib
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions
from findajob.llm import free_mode
from findajob.spend_ceiling import LaunchGateRefusal
from tests.job_page_seed import make_base, make_folder, seed_job
from tests.plain_copy import assert_plain, visible_text

# The agreed words, written out once more so a change to one of them fails here.
FIRST = "findajob has to research this company before it can prepare you for the interview."
OFFER = (
    f"{FIRST} This costs money. One click pays for the research, your interview notes, a study guide and flashcards."
)
OFFER_PODCAST = (
    f"{FIRST} This costs money. One click pays for the research, your interview notes, a study guide, "
    "flashcards and a podcast episode."
)
OFFER_FREE = f"{FIRST} One click does the research, your interview notes, a study guide and flashcards."
RETRY = "The last try stopped before it finished. A new try does the research from the start and costs money again."
RETRY_FREE = "The last try stopped before it finished. A new try does the research from the start."
NEEDS_POSTING = f"{FIRST} It needs the job description first. Paste it above."
UNREADABLE = (
    "findajob can't open this job's folder, so it can't tell whether the research is already done. "
    "It started nothing, so you don't pay twice."
)
RESEARCHING = "findajob is researching this company. After that, it writes your interview notes."
WRITING = "findajob is writing your interview notes."
NOTES = (
    "Your research is saved, but your interview notes aren't written yet. Writing them costs money. "
    "You don't pay for the research again."
)
NOTES_FREE = "Your research is saved, but your interview notes aren't written yet."
NO_RESEARCH = "findajob hasn't researched this company yet, so it hasn't started your interview notes."
MARKED = "Marked as interviewing. "

RESEARCH_BUTTON = ("interview-research", "Research the company and write my notes")
NOTES_BUTTON = ("interview", "Write my interview notes")

BRIEFING = {"briefing.md": "Notes about the company."}
PACK = {**BRIEFING, "Pat Doe Interview Prep - Lakeside Supply - Operations Coordinator - 20260312.md": "# Notes\nAsk."}
FINISHED = {
    "Pat Doe Study Guide - Lakeside Supply - Operations Coordinator - 20260312.md": "# Guide\nThemes.",
    "interview_prep_podcast_brief.mp3": "ID3",
}
MAKERS = (
    "Redo the prep pack",
    "Write the study guide",
    "Write it again",
    "Make flashcards",
    "Make them again",
    "Make this episode",
    "Make it again",
)
FIRST_MAKERS = ("Write the study guide", "Make flashcards", "Make this episode")


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def popen_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    class _FakePopen:
        pid = 99999

        def __init__(self, args, **_kw):
            calls.append(args)

    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
    return calls


@pytest.fixture()
def client(base: Path, popen_calls: list[list[str]]) -> TestClient:
    from findajob.web.app import create_app

    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, follow_redirects=False)


@dataclass(frozen=True)
class State:
    """One job at the Interviewing stage, and what its step must show."""

    says: tuple[str, ...]
    button: tuple[str, str] | None = None
    makes: tuple[str, ...] = ()
    files: dict[str, str] | None = None
    unreadable: bool = False  # a briefing that is not text: it cannot be told whether the research is there
    tasks: tuple[str, ...] = ()  # the statuses of the job's interview_prep tasks, oldest first
    has_posting: bool = True
    outreach: bool = False
    approved: bool = False  # an outreach job's research, in its own folder
    paid: bool = True
    podcast: bool = False


STATES: dict[str, State] = {
    "researching": State((RESEARCHING,), tasks=("running",)),
    "researching-after-a-failed-try": State((RESEARCHING,), tasks=("failed", "running")),
    "running-and-unreadable": State((RESEARCHING,), unreadable=True, tasks=("running",)),
    "writing-the-notes": State((WRITING,), files=BRIEFING, tasks=("running",)),
    "writing-the-notes-again": State((WRITING,), makes=FIRST_MAKERS, files=PACK, tasks=("running",), podcast=True),
    "unreadable": State((UNREADABLE,), unreadable=True),
    "unreadable-and-no-posting": State((UNREADABLE,), unreadable=True, has_posting=False),
    "no-posting": State((NEEDS_POSTING,), has_posting=False),
    "no-posting-after-a-failed-try": State((NEEDS_POSTING,), has_posting=False, tasks=("failed",)),
    "missing": State((OFFER,), RESEARCH_BUTTON),
    "missing-with-a-folder": State((OFFER,), RESEARCH_BUTTON, files={"Resume - x.md": "r"}),
    "missing-with-a-podcast": State((OFFER_PODCAST,), RESEARCH_BUTTON, podcast=True),
    "missing-and-free": State((OFFER_FREE,), RESEARCH_BUTTON, paid=False),
    "missing-after-a-failed-try": State((RETRY, OFFER), RESEARCH_BUTTON, tasks=("succeeded", "failed")),
    "missing-after-a-paused-try": State((RETRY, OFFER), RESEARCH_BUTTON, tasks=("paused",)),
    "missing-after-a-failed-try-and-free": State(
        (RETRY_FREE, OFFER_FREE), RESEARCH_BUTTON, tasks=("failed",), paid=False
    ),
    "missing-after-a-newer-good-run": State((OFFER,), RESEARCH_BUTTON, tasks=("failed", "succeeded")),
    "outreach-without-research": State((OFFER,), RESEARCH_BUTTON, outreach=True, has_posting=False),
    "no-notes": State((NOTES,), NOTES_BUTTON, files=BRIEFING),
    "no-notes-with-a-podcast": State((NOTES,), NOTES_BUTTON, files=BRIEFING, podcast=True),
    "no-notes-and-free": State((NOTES_FREE,), NOTES_BUTTON, files=BRIEFING, paid=False),
    "no-notes-after-a-failed-try": State((NOTES,), NOTES_BUTTON, files=BRIEFING, tasks=("failed",)),
    "outreach-with-approved-research": State((NOTES,), NOTES_BUTTON, outreach=True, approved=True),
    "complete": State((), makes=("Redo the prep pack", *FIRST_MAKERS), files=PACK, podcast=True),
}
STATE_PARAMS = pytest.mark.parametrize("state", STATES.values(), ids=STATES)


def _task(base: Path, status: str) -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(
            "INSERT INTO background_tasks (job_id, kind, status) VALUES ('id-fp', 'interview_prep', ?)", (status,)
        )
        conn.commit()
    finally:
        conn.close()


def _seed(base: Path, monkeypatch: pytest.MonkeyPatch, state: State, **cols: object) -> list[tuple[str, bool]]:
    """Seed ``state``; returns the list that collects each question about money as ``(kind, podcast)``."""
    asked: list[tuple[str, bool]] = []

    def costs(kind: str, *, podcast: bool) -> bool:
        asked.append((kind, podcast))
        return state.paid

    monkeypatch.setattr(free_mode, "click_costs_money", costs)
    if state.podcast:
        monkeypatch.setenv("GEMINI_API_KEY", "k")
    folder = None
    if state.files is not None or state.unreadable:
        folder = make_folder(base, "Lakeside_Ops", state.files or {})
    if state.unreadable and folder is not None:
        (folder / "briefing.md").write_bytes(b"\xff\xfe\x00bad")
    if state.outreach:
        cols = {
            "title": "[SPEC] Grant Writer",
            "source": "web_speculative",
            "url": "speculative://Lakeside/0/1",
            **cols,
        }
    if state.approved:
        make_folder(base, "Lakeside_Approved", {"briefing.md": "Approved research."})
        cols["speculative_briefing_folder"] = "Lakeside_Approved"
    if not state.has_posting:
        cols["raw_jd_text"] = None
    cols.setdefault("stage", "interview")
    seed_job(base, synthetic=int(state.outreach), prep_folder_path=str(folder) if folder else None, **cols)
    for status in state.tasks:
        _task(base, status)
    return asked


def _page(client: TestClient, url: str = "/jobs/fp/") -> str:
    r = client.get(url)
    assert r.status_code == 200, r.text[:300]
    return r.text


def _step(html: str) -> str:
    """The Interviewing step, without the confirm sheet of the redo button."""
    step = html.split('id="interview"', 1)[1].split("</ol>", 1)[0]
    return re.sub(r"<dialog.*?</dialog>", "", step, flags=re.S)


def _said(step: str) -> tuple[str, ...]:
    found = re.findall(r'<p(?: role="status")?>(.*?)</p>', step, re.S)
    return tuple(html_lib.unescape(text).strip() for text in found)


def _buttons(step: str) -> list[tuple[str, str]]:
    """(route, label) of each form in the step that posts to the job's own routes."""
    form = r'<form method="post" action="/jobs/fp/([a-z-]+)\?from=jobs"[^>]*>\s*<button[^>]*><span[^>]*>(.*?)</span>'
    return re.findall(form, step, re.S)


# ── what the step shows ────────────────────────────────────────────────────────


@STATE_PARAMS
def test_each_state_of_the_step(base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch, state: State) -> None:
    _seed(base, monkeypatch, state)
    html = _page(client)
    step = _step(html)
    assert _said(step) == state.says
    assert _buttons(step) == ([state.button] if state.button else [])
    text = visible_text(step)
    assert {m for m in MAKERS if m in text} == set(state.makes)
    assert 'role="alert"' not in step
    going = "running" in state.tasks
    assert ('<p role="status">' in step) is going
    assert ('hx-get="/jobs/fp/progress"' in html) is going
    assert_plain(html)


@STATE_PARAMS
def test_the_cost_is_said_with_the_button(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch, state: State
) -> None:
    """The one exception to "the job page shows no cost": a click that is not known to be free says so.
    No state shows a figure, and every other state keeps the ban."""
    asked = _seed(base, monkeypatch, state)
    text = visible_text(_page(client))
    assert bool(re.search(r"\bcosts?\b", text, re.IGNORECASE)) is (state.button is not None and state.paid)
    assert "$" not in text
    kinds = {RESEARCH_BUTTON: "interview_research", NOTES_BUTTON: "interview_prep"}
    assert asked == ([(kinds[state.button], state.podcast)] if state.button else [])


def test_the_button_turns_itself_off_after_the_click(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(base, monkeypatch, STATES["missing"])
    step = _step(_page(client))
    assert '@submit="sent = true"' in step and ':disabled="sent"' in step
    assert '<span x-show="sent" x-cloak>Starting…</span>' in step
    assert " disabled" not in step.replace(":disabled", "")  # it works with no JavaScript


def test_the_paste_box_is_above_the_step_that_points_to_it(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(base, monkeypatch, STATES["no-posting"])
    html = _page(client)
    assert html.index('id="pasted-posting"') < html.index('id="interview"')


@pytest.mark.parametrize("unreadable", [False, True])
def test_no_generate_button_without_research_but_finished_work_stays(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch, unreadable: bool
) -> None:
    files = {name: text for name, text in {**PACK, **FINISHED}.items() if name not in BRIEFING}
    _seed(base, monkeypatch, State((), files=files, unreadable=unreadable, podcast=True))
    step = _step(_page(client))
    text = visible_text(step)
    assert "Interview notes" in text and "Study guide" in text and "<audio" in step
    assert [m for m in MAKERS if m in text] == []


def test_no_generate_button_without_notes(base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(base, monkeypatch, State((), files={**BRIEFING, **FINISHED}, podcast=True))
    step = _step(_page(client))
    text = visible_text(step)
    assert "Study guide" in text and "<audio" in step
    assert [m for m in MAKERS if m in text] == []


@pytest.mark.parametrize("stage", ["applied", "response_received", "offer"])
def test_other_stages_offer_no_research(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    asked = _seed(base, monkeypatch, STATES["missing"], stage=stage)
    html = _page(client)
    assert "/jobs/fp/interview-research" not in html and FIRST not in visible_text(html)
    assert asked == []


@pytest.mark.parametrize("name", ["missing", "unreadable", "no-notes", "complete"])
def test_an_archived_job_offers_nothing(
    base: Path, client: TestClient, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _seed(base, monkeypatch, STATES[name], archived_at="2026-03-20 10:00:00")
    step = _step(_page(client))
    assert _said(step) == () and _buttons(step) == []
    assert [m for m in MAKERS if m in visible_text(step)] == []
    r = client.post("/jobs/fp/interview-research")
    assert r.headers["location"] == "/jobs/fp/?action_error=stale#actions"
    assert popen_calls == []


# ── the click ──────────────────────────────────────────────────────────────────


def test_the_click_starts_one_run_and_keeps_the_origin(
    base: Path, client: TestClient, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(base, monkeypatch, STATES["missing"])
    for _ in range(2):  # the second click finds the first one's run and starts nothing
        r = client.post("/jobs/fp/interview-research?from=next")
        assert (r.status_code, r.headers["location"]) == (303, "/jobs/fp/?from=next#actions")
        assert len(popen_calls) == 1
    assert popen_calls[0].index("--research") < popen_calls[0].index("--")
    html = _page(client, "/jobs/fp/?from=next")
    assert _said(_step(html)) == (RESEARCHING,)
    assert 'hx-get="/jobs/fp/progress"' in html


@pytest.mark.parametrize("name", ["no-notes", "complete", "outreach-with-approved-research"])
def test_a_stale_page_cannot_buy_research_that_is_there(
    base: Path, client: TestClient, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _seed(base, monkeypatch, STATES[name])
    r = client.post("/jobs/fp/interview-research")
    assert (r.status_code, r.headers["location"]) == (303, "/jobs/fp/#actions")
    assert popen_calls == []


@pytest.mark.parametrize("name", ["no-notes", "outreach-with-approved-research"])
def test_the_notes_button_starts_the_notes_and_no_research(
    base: Path, client: TestClient, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _seed(base, monkeypatch, STATES[name])
    r = client.post("/jobs/fp/interview")
    assert (r.status_code, r.headers["location"]) == (303, "/jobs/fp/#actions")
    assert len(popen_calls) == 1 and "--research" not in popen_calls[0]
    assert _said(_step(_page(client))) == (WRITING,)


@pytest.mark.parametrize(
    ("name", "stage", "refuse", "code", "sentence"),
    [
        ("missing", "applied", "", "stale", "This job changed since the page loaded. Here's where it is now."),
        ("missing", "interview", "spend", "spend_ceiling", "Your monthly budget is used up."),
        ("missing", "interview", "free", "free_interview_research", "The free limit is used up."),
        ("unreadable", "interview", "", "folder_unreadable", UNREADABLE),
        ("no-posting", "interview", "", "", NEEDS_POSTING),
    ],
)
def test_each_refusal_has_its_sentence(
    base: Path,
    client: TestClient,
    popen_calls: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    stage: str,
    refuse: str,
    code: str,
    sentence: str,
) -> None:
    _seed(base, monkeypatch, STATES[name], stage=stage)
    if refuse == "spend":
        refusal = LaunchGateRefusal(ceiling_usd=50.0, current_sum_usd=51.0)
        monkeypatch.setattr("findajob.spend_ceiling.check_launch_gate", lambda _db: refusal)
    if refuse == "free":

        def refused(kind: str, **_kw: object) -> str | None:
            return "The free limit is used up." if kind == "interview_research" else None

        monkeypatch.setattr("findajob.llm.free_mode.launch_refusal", refused)
        monkeypatch.setattr("findajob.web.routes.materials.launch_refusal", refused)
    r = client.post("/jobs/fp/interview-research")
    query = f"?action_error={code}" if code else ""
    assert (r.status_code, r.headers["location"]) == (303, f"/jobs/fp/{query}#actions")
    assert popen_calls == []
    html = _page(client, r.headers["location"])
    assert sentence in visible_text(html)
    assert_plain(html)


def test_an_unknown_job_is_404(client: TestClient) -> None:
    assert client.post("/jobs/nope/interview-research").status_code == 404


# ── "Interview scheduled" ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "code", "sentence"),
    [("missing", "interview_no_research", NO_RESEARCH), ("unreadable", "folder_unreadable", UNREADABLE)],
)
@pytest.mark.parametrize("stage", ["applied", "interview"])
def test_interview_scheduled_says_why_it_started_nothing(
    base: Path,
    client: TestClient,
    popen_calls: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    code: str,
    sentence: str,
    stage: str,
) -> None:
    _seed(base, monkeypatch, STATES[name], stage=stage)
    moved = stage != "interview"
    r = client.post("/jobs/fp/interview")
    assert r.headers["location"] == f"/jobs/fp/?action_error={code}{'_moved' if moved else ''}#actions"
    assert popen_calls == []
    html = _page(client, r.headers["location"])
    notice = re.search(r'<p class="job-notice" role="status">(.*?)</p>', html, re.S)
    assert notice is not None
    assert html_lib.unescape(notice.group(1)) == (MARKED if moved else "") + sentence
    assert_plain(html)


OVER_BUDGET = (
    "Marked as interviewing. Your monthly budget is used up, so findajob hasn't started your interview notes. "
    "You can start them next month, or sooner if you raise the budget."
)
OVER_BUDGET_NOTES_KEPT = (
    "Marked as interviewing. Your monthly budget is used up, so findajob didn't update your interview notes. "
    "The ones you have are still here."
)
NO_POSTING = "Marked as interviewing. We couldn't make your interview notes because the saved job description is"


@pytest.mark.parametrize("page", ["job page", "old board"])
@pytest.mark.parametrize(
    ("state", "sentence"),
    [
        (STATES["no-notes"], OVER_BUDGET),
        (STATES["outreach-with-approved-research"], OVER_BUDGET),
        (STATES["complete"], OVER_BUDGET_NOTES_KEPT),
        (STATES["missing"], MARKED + NO_RESEARCH),
        (STATES["unreadable"], MARKED + UNREADABLE),
        (State((), files=BRIEFING, has_posting=False), NO_POSTING),
    ],
    ids=["no-notes", "outreach", "earlier-notes", "no-research", "unreadable", "no-posting"],
)
def test_a_used_up_budget_still_saves_the_interview(
    base: Path,
    client: TestClient,
    popen_calls: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    state: State,
    sentence: str,
    page: str,
) -> None:
    _seed(base, monkeypatch, state, stage="applied")
    refusal = LaunchGateRefusal(ceiling_usd=50.0, current_sum_usd=51.0)
    monkeypatch.setattr("findajob.spend_ceiling.check_launch_gate", lambda _db: refusal)
    if page == "job page":
        r = client.post("/jobs/fp/interview")
        assert r.status_code == 303
        html = _page(client, r.headers["location"])
        found = re.search(r'<p class="job-notice" role="status">(.*?)</p>\s*(<p>.*?</p>)?', html, re.S)
        assert found is not None
        said = html_lib.unescape(found.group(1))
        assert ("See spending" in (found.group(2) or "")) is ("budget" in sentence)
        assert_plain(html)
    else:
        r = client.post("/board/jobs/fp/interview", headers={"HX-Request": "true"})
        assert r.status_code == 200
        said = html_lib.unescape(r.text)
    assert sentence in said
    assert ("budget" in said) is ("budget" in sentence)

    conn = sqlite3.connect(base / "pipeline.db")
    try:
        assert conn.execute("SELECT stage FROM jobs WHERE fingerprint='fp'").fetchone()[0] == "interview"
        assert conn.execute("SELECT COUNT(*) FROM background_tasks").fetchone()[0] == 0
    finally:
        conn.close()
    assert popen_calls == []


# ── reading the page ───────────────────────────────────────────────────────────


@STATE_PARAMS
def test_a_get_starts_nothing(
    base: Path, client: TestClient, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch, state: State
) -> None:
    _seed(base, monkeypatch, state)

    def snapshot() -> tuple[object, ...]:
        conn = sqlite3.connect(base / "pipeline.db")
        try:
            tables = ("jobs", "background_tasks", "audit_log", "cost_log", "feedback_log", "notifications")
            rows = [conn.execute(f"SELECT * FROM {table}").fetchall() for table in tables]
        finally:
            conn.close()
        paths = sorted((base / "companies").rglob("*"))
        return rows, [(p, p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else b"") for p in paths]

    before = snapshot()
    _page(client)
    client.get("/jobs/fp/progress", headers={"HX-Request": "true"})
    assert snapshot() == before
    assert popen_calls == []
