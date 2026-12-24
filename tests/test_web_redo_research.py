"""The pages of a Redo without drafts (#1584): the button, its sheet, the click, the refusals and the words.

``tests/test_redo_research.py`` covers the folder answers and the run, and ``tests/test_actions_gates_prep.py``
the gate. ``subprocess.Popen`` is faked everywhere.
"""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from findajob import actions, config_loader, prep_queue_worker
from findajob.llm import free_mode
from findajob.notifications import ntfy
from findajob.web import decide, job_actions
from findajob.web.launch_refusal import TOAST_DETAIL_HEADER
from findajob.web.return_to import DECIDE_PATH
from tests.job_page_seed import add_stage, client_for, make_base, make_folder, seed_job
from tests.plain_copy import assert_plain, visible_text

LABEL = "Redo the research…"
DRAFTS_LABEL = "Redo my drafts…"
ROUTE = "/jobs/fp/redo-research"
SHEET_TEXT = "findajob will research this company again and replace the research you have. Redo it?"

UNREADABLE = "findajob can't open this job's folder, so it can't tell what a redo would replace. Nothing was changed."
INTERVIEW = (
    "findajob can't redo this research because this job also has interview notes, a study guide, flashcards or a "
    "podcast. Nothing was changed."
)
NO_POSTING = (
    "findajob can't redo this research because the saved job description is missing or too short. "
    "Your research is unchanged."
)
STALE = "This job changed since the page loaded. Here's where it is now."
BOARD_STALE = "This job has changed since the page loaded. Reload the page to see what you can do now."
NEEDS_POSTING = "This needs the job description, and the saved one is missing or too short."

KEEPS_DRAFTS = "Your current drafts stay until it starts. Then findajob deletes them and writes new ones."
KEEPS_RESEARCH = "Your current research stays until it starts. Then findajob deletes it and does new research."
UNTIL_READY = "Your current research stays until the new research is ready."

RESEARCH_STOPPED = "Research stopped before it finished."
DRAFTS_STOPPED = "Your drafts stopped before they finished."

BRIEFING = {"Pat Doe Briefing - Lakeside.md": "# Briefing\n\nNotes about the company."}
DRAFTS = {**BRIEFING, "Pat Doe Resume - Lakeside.md": "Resume."}
SENT = {**DRAFTS, "Pat Doe Resume - Lakeside.applied-2026-03-12.md": "Resume."}
INTERVIEW_FILES = {**BRIEFING, "Pat Doe Interview Prep - Lakeside.md": "Questions."}
FOLDER = "Lakeside_Ops"

REDO_FROM = ["scored", "briefing_ready", "materials_drafted"]


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A temporary install. The reasons, the rules and the profile are read from it, not from the checkout."""
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", tmp_path / "config" / "reject_reasons.yaml")
    monkeypatch.setattr(config_loader, "_RULES_PATH", tmp_path / "config" / "prefilter_rules.yaml")
    monkeypatch.setattr(config_loader, "_PROFILE_PATH", tmp_path / "candidate_context" / "profile.md")
    config_loader._reset_cache()
    return make_base(tmp_path, monkeypatch)


@pytest.fixture(autouse=True)
def popen_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    class _FakePopen:
        pid = 99999

        def __init__(self, args: list[str], **_kw: object) -> None:
            calls.append(args)

    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
    return calls


@pytest.fixture()
def client(base: Path) -> TestClient:
    client = client_for(base)
    client.follow_redirects = False
    return client


@pytest.fixture()
def closed_folder(base: Path) -> Iterator[Path]:
    """A folder with research that this user may not open."""
    if os.geteuid() == 0:
        pytest.skip("root can open every folder")
    folder = make_folder(base, "Closed_Ops", BRIEFING)
    folder.chmod(0)
    yield folder
    folder.chmod(0o755)


def _job(base: Path, stage: str = "briefing_ready", files: dict[str, str] | None = None, **cols: object) -> Path:
    folder = make_folder(base, FOLDER, BRIEFING if files is None else files)
    seed_job(base, stage=stage, prep_folder_path=str(folder), **cols)
    return folder


def _sql(base: Path, sql: str, *args: object) -> list[tuple]:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        rows = conn.execute(sql, args).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def _state(base: Path, folder: Path) -> tuple[object, ...]:
    """What a refusal must leave as it was."""
    files = {p.name: p.read_text() for p in folder.iterdir()} if folder.is_dir() else None
    tables = ("jobs", "audit_log", "background_tasks", "prep_queue")
    return (files, *(_sql(base, f"SELECT * FROM {t} ORDER BY 1") for t in tables))


def _page(client: TestClient, query: str = "") -> str:
    r = client.get(f"/jobs/fp/{query}")
    assert r.status_code == 200, r.text[:300]
    assert_plain(r.text)
    return html_lib.unescape(r.text)


def _block(html: str) -> str:
    start = html.index('id="actions"')
    return html[start : html.index("</section>", start)]


def _offers(html: str) -> tuple[bool, bool]:
    """Whether the page has the research button, and whether it has the drafts button. A button has its sheet."""
    found = []
    for label, sheet in ((LABEL, "redo-research"), (DRAFTS_LABEL, "redo-drafts")):
        shown = label in _block(html)
        assert (f'<dialog class="sheet" id="{sheet}"' in html) == shown
        assert (f'action="/jobs/fp/{sheet}' in html) == shown
        found.append(shown)
    return found[0], found[1]


# ── the button ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("stage", REDO_FROM)
def test_the_button_shows_only_with_research_and_no_drafts(client: TestClient, base: Path, stage: str) -> None:
    _job(base, stage)
    assert _offers(_page(client)) == (True, False)


@pytest.mark.parametrize(
    ("stage", "files"),
    [
        ("briefing_ready", DRAFTS),
        ("scored", DRAFTS),
        ("briefing_ready", SENT),
        ("scored", {"JD - Lakeside.txt": "The posting."}),
        ("briefing_ready", {"Pat Doe Briefing - Lakeside.md": ""}),
    ],
    ids=["drafts", "drafts-at-new", "sent", "no-research", "empty-research"],
)
def test_no_button_with_drafts_or_without_research(
    client: TestClient, base: Path, stage: str, files: dict[str, str]
) -> None:
    _job(base, stage, files)
    assert _offers(_page(client)) == (False, False)


@pytest.mark.parametrize(
    "stage",
    ["manual_review", "waitlisted", "rejected", "applied", "interview", "offer", "not_selected", "withdrawn"],
)
def test_no_button_at_another_stage(client: TestClient, base: Path, stage: str) -> None:
    _job(base, stage)
    assert _offers(_page(client)) == (False, False)


@pytest.mark.parametrize("stage", REDO_FROM)
def test_no_button_on_an_outreach_job(client: TestClient, base: Path, stage: str) -> None:
    """An outreach job keeps today's page: "Redo my drafts…" with the drafts ready, nothing before."""
    _job(base, stage, synthetic=1, title="[SPEC] Grant Writer")
    assert _offers(_page(client)) == (False, stage == "materials_drafted")


@pytest.mark.parametrize("cols", [{"archived_at": "2026-03-11T10:00:00+00:00"}, {"dupe_of": "id-other"}])
def test_no_button_on_an_archived_job_or_a_duplicate(client: TestClient, base: Path, cols: dict[str, str]) -> None:
    seed_job(base, fingerprint="other")
    _job(base, **cols)
    assert _offers(_page(client))[0] is False


@pytest.mark.parametrize("stage", REDO_FROM)
def test_no_button_while_prep_runs_or_waits(client: TestClient, base: Path, stage: str) -> None:
    _job(base, stage)
    _sql(base, "INSERT INTO background_tasks (job_id, kind, status) VALUES ('id-fp', 'prep', 'running')")
    assert _offers(_page(client)) == (False, False)
    _sql(base, "DELETE FROM background_tasks")
    assert _offers(_page(client)) == (True, False)
    _sql(base, "INSERT INTO prep_queue (job_id, action) VALUES ('id-fp', 'redo')")
    assert _offers(_page(client)) == (False, False)


@pytest.mark.parametrize("stage", REDO_FROM)
def test_no_button_when_the_folder_cannot_be_read(
    client: TestClient, base: Path, closed_folder: Path, stage: str
) -> None:
    seed_job(base, stage=stage, prep_folder_path=str(closed_folder))
    assert _offers(_page(client))[0] is False


@pytest.mark.parametrize("stage", REDO_FROM)
def test_no_button_when_the_folder_is_in_another_place(client: TestClient, base: Path, stage: str) -> None:
    make_folder(base, f".stale/{FOLDER}", BRIEFING)
    seed_job(base, stage=stage, prep_folder_path=str(base / "companies" / FOLDER))
    assert _offers(_page(client))[0] is False


@pytest.mark.parametrize("stage", REDO_FROM)
def test_no_button_when_interview_files_exist(client: TestClient, base: Path, stage: str) -> None:
    """With the drafts ready "Redo my drafts…" goes too: there are none, and the Redo would be refused."""
    _job(base, stage, INTERVIEW_FILES)
    assert _offers(_page(client)) == (False, False)


def test_the_button_shows_at_drafts_ready_without_drafts(client: TestClient, base: Path) -> None:
    folder = _job(base, "materials_drafted")
    assert _offers(_page(client)) == (True, False)
    (folder / "Pat Doe Cover - Lakeside.md").write_text("Letter.")
    assert _offers(_page(client)) == (False, True)


@pytest.mark.parametrize("stored", [None, FOLDER])
def test_a_gone_folder_at_drafts_ready_keeps_the_full_redo(
    client: TestClient, base: Path, popen_calls: list[list[str]], stored: str | None
) -> None:
    path = str(base / "companies" / stored) if stored else None
    seed_job(base, stage="materials_drafted", prep_folder_path=path)
    assert _offers(_page(client)) == (False, True)
    r = client.post("/jobs/fp/redo-drafts")
    assert r.headers["location"] == "/jobs/fp/#actions"
    assert len(popen_calls) == 1 and "--phase=a" not in popen_calls[0]


def test_the_sheet_says_the_research_is_replaced(client: TestClient, base: Path) -> None:
    _job(base)
    html = _page(client)
    assert 'data-sheet="redo-research"' in _block(html)
    sheet = html[html.index('<dialog class="sheet" id="redo-research"') :]
    sheet = sheet[: sheet.index("</dialog>")]
    assert SHEET_TEXT in sheet and "Cancel" in sheet
    assert re.search(
        r'<form[^>]*method="post"[^>]*action="/jobs/fp/redo-research[^"]*"[^>]*>\s*'
        r"<button[^>]*>Redo the research</button>",
        sheet,
    )
    # The trigger posts nothing: the only form to the route is inside the sheet.
    assert html.count(f'action="{ROUTE}') == 1


def test_the_decide_deck_does_not_offer_it(client: TestClient, base: Path) -> None:
    panel = job_actions.build_panel(
        stage="scored",
        synthetic=False,
        dupe=False,
        has_briefing=True,
        interrupted=None,
        set_aside=False,
        prep_running=False,
        reasons=("Other",),
        redo_research=True,
    )
    assert "redo-research" in [b.route for b in panel.buttons]
    assert "redo-research" not in [b.route for b in decide.card_buttons(panel)]
    _job(base, "scored")
    seed_job(base, fingerprint="new")
    r = client.get(DECIDE_PATH)
    assert r.status_code == 200
    assert "redo-research" not in r.text and LABEL not in html_lib.unescape(r.text)


# ── the click ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("stage", REDO_FROM)
def test_the_click_starts_one_run_and_keeps_the_origin(
    client: TestClient, base: Path, popen_calls: list[list[str]], stage: str
) -> None:
    folder = _job(base, stage)
    files = {p.name: p.read_text() for p in folder.iterdir()}
    forms = re.findall(r'action="(/jobs/fp/redo-research[^"]*)"', _page(client, "?from=next"))
    assert forms == [f"{ROUTE}?from=next"]

    r = client.post(forms[0])

    assert (r.status_code, r.headers["location"]) == (303, "/jobs/fp/?from=next#actions")
    assert len(popen_calls) == 1 and "--phase=a" in popen_calls[0]
    assert {p.name: p.read_text() for p in folder.iterdir()} == files
    assert _sql(base, "SELECT stage, prep_folder_path FROM jobs") == [("prep_in_progress", str(folder))]
    assert _sql(base, "SELECT old_value, new_value, changed_by FROM audit_log WHERE field_changed='stage'") == [
        (stage, "prep_in_progress", actions.RESEARCH_REDO)
    ]
    assert "job_page_redo_research_dispatched" in (base / "events.jsonl").read_text()
    # A second click meets the run and starts nothing.
    assert client.post(ROUTE).headers["location"] == "/jobs/fp/#actions"
    assert len(popen_calls) == 1


def test_a_full_house_puts_the_click_in_the_queue(
    client: TestClient, base: Path, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    wakes: list[None] = []
    monkeypatch.setattr(prep_queue_worker, "wake", lambda: wakes.append(None))
    folder = _job(base)
    for i in range(actions.MAX_CONCURRENT_PREPS):
        seed_job(base, fingerprint=f"busy{i}", stage="prep_in_progress")
    r = client.post(ROUTE)
    assert (r.status_code, r.headers["location"]) == (303, "/jobs/fp/#actions")
    assert _sql(base, "SELECT job_id, action, hold_reason FROM prep_queue") == [("id-fp", "redo", None)]
    assert popen_calls == [] and len(wakes) == 1 and folder.is_dir()


def test_the_daily_free_limit_refuses_the_click(
    client: TestClient, base: Path, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _job(base)
    monkeypatch.setattr("findajob.llm.free_mode.launch_refusal", lambda _kind, **_kw: "The free limit is used up.")
    before = _state(base, folder)
    assert client.post(ROUTE).headers["location"] == "/jobs/fp/?action_error=free_prep#actions"
    assert _state(base, folder) == before and popen_calls == []


# ── the refusals ───────────────────────────────────────────────────────────────


def _refused_job(base: Path, why: str) -> Path:
    """A job whose Redo is refused for ``why``. Returns its folder, which may not exist."""
    if why == "unreadable":
        make_folder(base, f".stale/{FOLDER}", BRIEFING)
        folder = base / "companies" / FOLDER
        seed_job(base, stage="materials_drafted", prep_folder_path=str(folder))
        return folder
    if why == "interview":
        return _job(base, "materials_drafted", INTERVIEW_FILES)
    assert why == "no_posting"
    return _job(base, "materials_drafted", raw_jd_text="Short.")


_REFUSALS = [
    ("unreadable", "redo_unreadable", UNREADABLE),
    ("interview", "redo_interview_files", INTERVIEW),
    ("no_posting", "redo_research_no_posting", NO_POSTING),
]


@pytest.mark.parametrize(("why", "code", "sentence"), _REFUSALS)
def test_each_refusal_has_its_sentence(
    client: TestClient, base: Path, popen_calls: list[list[str]], why: str, code: str, sentence: str
) -> None:
    """The job page, the board and the older materials page say the same, and nothing changes."""
    folder = _refused_job(base, why)
    before = _state(base, folder)
    target = f"/jobs/fp/?action_error={code}#actions"

    for url in (ROUTE, "/jobs/fp/redo-drafts", "/materials/fp/regenerate"):
        r = client.post(url)
        assert (r.status_code, r.headers["location"]) == (303, target), url
    board = client.post("/board/jobs/fp/regenerate", headers={"HX-Request": "true"})
    assert (board.status_code, board.json()["detail"]) == (409, sentence)
    assert board.headers[TOAST_DETAIL_HEADER] == "1"

    assert _state(base, folder) == before and popen_calls == []
    shown = visible_text(_page(client, f"?action_error={code}"))
    assert shown.count(sentence) == 1


def test_the_no_posting_sentence_is_said_once(client: TestClient, base: Path) -> None:
    _job(base, raw_jd_text="Short.")
    assert NEEDS_POSTING in visible_text(_page(client))
    refused = visible_text(_page(client, "?action_error=redo_research_no_posting"))
    assert NO_POSTING in refused and NEEDS_POSTING not in refused


@pytest.mark.parametrize("files", [DRAFTS, INTERVIEW_FILES, None], ids=["drafts", "interview", "gone"])
def test_an_old_page_never_starts_a_full_redo(
    client: TestClient, base: Path, popen_calls: list[list[str]], files: dict[str, str] | None
) -> None:
    """The page showed the button; since then the folder changed."""
    folder = base / "companies" / FOLDER
    if files is None:
        seed_job(base, stage="briefing_ready", prep_folder_path=str(folder))
    else:
        _job(base, files=files)
    before = _state(base, folder)
    code = "redo_interview_files" if files is INTERVIEW_FILES else "stale"
    assert client.post(ROUTE).headers["location"] == f"/jobs/fp/?action_error={code}#actions"
    assert _state(base, folder) == before and popen_calls == []


def test_a_job_that_changed_during_the_click_says_so(
    client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _job(base, "materials_drafted")
    monkeypatch.setattr(actions, "request_regenerate", lambda *_a, **_kw: actions.ActionResult("redo_changed"))
    for url in (ROUTE, "/jobs/fp/redo-drafts", "/materials/fp/regenerate"):
        assert client.post(url).headers["location"] == "/jobs/fp/?action_error=stale#actions", url
    board = client.post("/board/jobs/fp/regenerate", headers={"HX-Request": "true"})
    assert (board.status_code, board.json()["detail"]) == (409, BOARD_STALE)
    assert STALE in visible_text(_page(client, "?action_error=stale"))


# ── the queue sentence ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("hold", [None, "budget"], ids=["in-line", "held"])
@pytest.mark.parametrize(
    ("stage", "files", "synthetic", "sentence"),
    [
        ("briefing_ready", BRIEFING, 0, UNTIL_READY),
        ("materials_drafted", BRIEFING, 0, UNTIL_READY),
        ("materials_drafted", DRAFTS, 0, KEEPS_DRAFTS),
        ("briefing_ready", DRAFTS, 0, KEEPS_DRAFTS),
        ("briefing_ready", BRIEFING, 1, KEEPS_RESEARCH),
        ("materials_drafted", DRAFTS, 1, KEEPS_DRAFTS),
        ("materials_drafted", INTERVIEW_FILES, 0, ""),
        ("materials_drafted", SENT, 0, ""),
        ("briefing_ready", {"JD - Lakeside.txt": "The posting."}, 0, ""),
    ],
    ids=["research", "ready", "drafts", "early-drafts", "outreach", "outreach-drafts", "interview", "sent", "nothing"],
)
def test_the_queue_sentence_is_true_for_each_kind_of_redo(
    client: TestClient,
    base: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    files: dict[str, str],
    synthetic: int,
    sentence: str,
    hold: str | None,
) -> None:
    monkeypatch.setattr(actions, "waiting_block", lambda _db: None)
    _job(base, stage, files, synthetic=synthetic)
    # As a click stores it: research only for a real job without drafts. That alone must not show the sentence.
    agreed = "research" if not synthetic and files is not DRAFTS else "all"
    insert = "INSERT INTO prep_queue (job_id, action, agreed, hold_reason) VALUES ('id-fp', 'redo', ?, ?)"
    _sql(base, insert, agreed, hold)
    text = visible_text(_block(_page(client)))
    assert [s for s in (UNTIL_READY, KEEPS_DRAFTS, KEEPS_RESEARCH) if s in text] == ([sentence] if sentence else [])


def _queue_sentences(client: TestClient) -> list[str]:
    text = visible_text(_block(_page(client)))
    assert "Take out of the queue" in text
    return [s for s in (UNTIL_READY, KEEPS_DRAFTS, KEEPS_RESEARCH) if s in text]


def test_a_full_redo_whose_drafts_were_removed_does_not_promise_the_research(client: TestClient, base: Path) -> None:
    """Put back, the drafts are deleted at the start, and the folder with them."""
    folder = _job(base, "materials_drafted", DRAFTS)
    _sql(base, "INSERT INTO prep_queue (job_id, action, agreed) VALUES ('id-fp', 'redo', 'all')")
    assert _queue_sentences(client) == [KEEPS_DRAFTS]
    draft = folder / "Pat Doe Resume - Lakeside.md"
    draft.unlink()
    assert _queue_sentences(client) == []
    draft.write_text("Resume.")
    assert _queue_sentences(client) == [KEEPS_DRAFTS]


def test_a_redo_queued_before_the_update_does_not_promise_the_research(client: TestClient, base: Path) -> None:
    """Such a row holds no agreement, and does a full Redo if draft files appear."""
    folder = _job(base, "materials_drafted")
    _sql(base, "INSERT INTO prep_queue (job_id, action) VALUES ('id-fp', 'redo')")
    assert _queue_sentences(client) == []
    (folder / "Pat Doe Resume - Lakeside.md").write_text("Resume.")
    assert _queue_sentences(client) == [KEEPS_DRAFTS]


def test_the_queue_sentence_does_not_say_that_a_research_redo_deletes_drafts(client: TestClient, base: Path) -> None:
    """Queued as research only, and there are drafts now: its start will be refused."""
    _job(base, "materials_drafted", DRAFTS)
    _sql(base, "INSERT INTO prep_queue (job_id, action, agreed) VALUES ('id-fp', 'redo', 'research')")
    text = visible_text(_block(_page(client)))
    assert "Take out of the queue" in text
    assert not [s for s in (UNTIL_READY, KEEPS_DRAFTS, KEEPS_RESEARCH) if s in text]


def test_the_queue_sentence_promises_nothing_about_a_closed_folder(
    client: TestClient, base: Path, closed_folder: Path
) -> None:
    seed_job(base, stage="materials_drafted", prep_folder_path=str(closed_folder))
    _sql(base, "INSERT INTO prep_queue (job_id, action) VALUES ('id-fp', 'redo')")
    text = visible_text(_block(_page(client)))
    assert "Take out of the queue" in text
    assert not [s for s in (UNTIL_READY, KEEPS_DRAFTS, KEEPS_RESEARCH) if s in text]


# ── the line about a run that stopped ──────────────────────────────────────────


def _claim(base: Path, stage: str, by: str, at: str, back: str) -> None:
    """A prep claim at ``at``, and the job's return to ``stage`` at ``back``."""
    add_stage(base, "id-fp", "prep_in_progress", f"2026-03-12 {at}", old=stage, changed_by=by)
    add_stage(base, "id-fp", stage, f"2026-03-12 {back}", old="prep_in_progress", changed_by="system")


def _failed_run(base: Path, kind: str, started: str, finished: str) -> None:
    _sql(
        base,
        "INSERT INTO background_tasks (job_id, kind, status, started_at, finished_at) "
        "VALUES ('id-fp', ?, 'failed', ?, ?)",
        kind,
        f"2026-03-12 {started}",
        f"2026-03-12 {finished}",
    )


@pytest.mark.parametrize("stage", REDO_FROM)
def test_a_failed_redo_does_not_say_the_drafts_stopped(client: TestClient, base: Path, stage: str) -> None:
    _job(base, stage)
    _claim(base, stage, actions.RESEARCH_REDO, "11:00:00", "11:05:00")
    _failed_run(base, "prep", "11:00:00", "11:05:00")
    html = _page(client)
    text = visible_text(_block(html))
    assert RESEARCH_STOPPED in text
    assert DRAFTS_STOPPED not in text and "Finish my drafts" not in text
    assert ("Write my application" in text) == (stage != "materials_drafted")
    assert _offers(html) == (True, False)


@pytest.mark.parametrize("stage", ["scored", "briefing_ready"])
def test_a_redo_that_was_handed_back_does_not_rename_a_drafts_run(client: TestClient, base: Path, stage: str) -> None:
    """The drafts run failed. One second later a research redo claimed the job and gave it back, with no run."""
    _job(base, stage)
    _claim(base, stage, "user", "11:00:00", "11:05:00")
    _failed_run(base, "prep_phase_b", "11:00:00", "11:05:00")
    _claim(base, stage, actions.RESEARCH_REDO, "11:05:01", "11:05:02")
    text = visible_text(_block(_page(client)))
    assert DRAFTS_STOPPED in text and "Finish my drafts" in text and RESEARCH_STOPPED not in text


@pytest.mark.parametrize("stage", REDO_FROM)
def test_another_claim_that_was_handed_back_does_not_rename_a_redo(client: TestClient, base: Path, stage: str) -> None:
    """The other way round: the research redo failed, and a claim without the mark came and went."""
    _job(base, stage)
    _claim(base, stage, actions.RESEARCH_REDO, "11:00:00", "11:05:00")
    _failed_run(base, "prep", "11:00:00", "11:05:00")
    _claim(base, stage, "user", "11:05:01", "11:05:02")
    text = visible_text(_block(_page(client)))
    assert RESEARCH_STOPPED in text and DRAFTS_STOPPED not in text and "Finish my drafts" not in text


def test_an_ordinary_run_that_stopped_says_nothing_at_drafts_ready(client: TestClient, base: Path) -> None:
    _job(base, "materials_drafted", DRAFTS)
    _claim(base, "materials_drafted", "user", "11:00:00", "11:05:00")
    _failed_run(base, "prep", "11:00:00", "11:05:00")
    text = visible_text(_block(_page(client)))
    assert RESEARCH_STOPPED not in text and DRAFTS_STOPPED not in text


# ── the older pages ────────────────────────────────────────────────────────────

BOARD_DELETES = "Regenerating will delete your tailored materials for this job"
MATERIALS_DELETES = "This replaces the existing materials."


@pytest.mark.classic_pages
@pytest.mark.parametrize(
    ("files", "synthetic", "says"),
    [
        (BRIEFING, 0, SHEET_TEXT),
        (DRAFTS, 0, "deletes"),
        (BRIEFING, 1, "deletes"),
        (INTERVIEW_FILES, 0, INTERVIEW),
        (INTERVIEW_FILES, 1, "deletes"),
        ("moved", 0, UNREADABLE),
    ],
    ids=["research", "drafts", "outreach", "interview", "outreach-interview", "unreadable"],
)
def test_the_older_pages_say_what_will_happen(
    client: TestClient, base: Path, files: dict[str, str] | str, synthetic: int, says: str
) -> None:
    if isinstance(files, str):
        _refused_job(base, "unreadable")
    else:
        _job(base, "materials_drafted", files, synthetic=synthetic)
    refused = says in (INTERVIEW, UNREADABLE)

    r = client.get("/materials/fp")
    if files == "moved":
        assert r.status_code == 404  # no folder at the job's path, so this page has nothing to show
    else:
        assert r.status_code == 200
        materials = html_lib.unescape(r.text)
        expected = MATERIALS_DELETES if says == "deletes" else says
        assert [t for t in (SHEET_TEXT, MATERIALS_DELETES, INTERVIEW, UNREADABLE) if t in materials] == [expected]
        assert ('action="/materials/fp/regenerate"' in materials) == (not refused)

    r = client.get("/board/jobs/fp/regenerate/confirm", headers={"HX-Request": "true"})
    if refused:
        assert (r.status_code, r.json()["detail"]) == (409, says)
        assert r.headers[TOAST_DETAIL_HEADER] == "1"
        return
    assert r.status_code == 200
    board = html_lib.unescape(r.text)
    expected = BOARD_DELETES if says == "deletes" else says
    assert [t for t in (SHEET_TEXT, BOARD_DELETES) if t in board] == [expected]


# ── a confirm that said "research only" never deletes drafts ───────────────────

LANDED = {"Pat Doe Resume - Lakeside.md": b"My own draft \xff\x00", "Pat Doe Cover - Lakeside.docx": b"PK\x03\x04"}


def _bytes(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in folder.iterdir()}


def _confirm(client: TestClient, page: str) -> tuple[str, dict[str, str]]:
    """Open the confirm of ``page``. Returns the address its button posts to and what it sends along."""
    if page == "board":
        r = client.get("/board/jobs/fp/regenerate/confirm", headers={"HX-Request": "true"})
        assert r.status_code == 200
        values = re.search(r"hx-vals='([^']*)'", r.text)
        return "/board/jobs/fp/regenerate", json.loads(values[1]) if values else {}
    url = "/materials/fp" if page == "materials" else "/jobs/fp/"
    route = "/materials/fp/regenerate" if page == "materials" else "/jobs/fp/redo-drafts"
    form = re.search(rf'<form[^>]*action="{route}[^"]*".*?</form>', client.get(url).text, re.DOTALL)
    assert form is not None
    return route, dict(re.findall(r'<input type="hidden" name="([^"]*)" value="([^"]*)">', form[0]))


def _post(client: TestClient, route: str, values: dict[str, str]) -> Response:
    return client.post(route, data=values, headers={"HX-Request": "true"} if route.startswith("/board") else {})


@pytest.mark.classic_pages
@pytest.mark.parametrize("page", ["board", "materials"])
@pytest.mark.parametrize(
    ("files", "synthetic", "sent"), [(BRIEFING, 0, {"agreed": "research"}), (DRAFTS, 0, {}), (BRIEFING, 1, {})]
)
def test_the_older_confirms_send_what_they_said(
    client: TestClient, base: Path, page: str, files: dict[str, str], synthetic: int, sent: dict[str, str]
) -> None:
    _job(base, "materials_drafted", files, synthetic=synthetic)
    assert _confirm(client, page)[1] == sent


@pytest.mark.classic_pages
@pytest.mark.parametrize("page", ["board", "materials"])
def test_an_old_confirm_deletes_no_drafts_and_says_why(
    client: TestClient, base: Path, popen_calls: list[list[str]], page: str
) -> None:
    """Drafts land between the confirm and the click."""
    folder = _job(base, "materials_drafted")
    route, values = _confirm(client, page)
    for name, data in LANDED.items():
        (folder / name).write_bytes(data)
    files = _bytes(folder)
    rows = [_sql(base, f"SELECT * FROM {t}") for t in ("jobs", "audit_log", "background_tasks", "prep_queue")]

    r = _post(client, route, values)

    if page == "board":
        assert (r.status_code, r.json()["detail"]) == (409, BOARD_STALE)
        assert r.headers[TOAST_DETAIL_HEADER] == "1"
    else:
        assert r.status_code == 303
        landed_on = client.get(r.headers["location"])
        assert landed_on.status_code == 200 and STALE in visible_text(html_lib.unescape(landed_on.text))
    assert _bytes(folder) == files and set(LANDED) < set(files)
    assert rows == [_sql(base, f"SELECT * FROM {t}") for t in ("jobs", "audit_log", "background_tasks", "prep_queue")]
    assert popen_calls == []


@pytest.mark.classic_pages
@pytest.mark.parametrize("page", ["board", "materials"])
def test_a_confirm_that_waited_in_the_queue_deletes_no_drafts(
    client: TestClient, base: Path, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch, page: str
) -> None:
    notices: list[tuple[str, str]] = []
    monkeypatch.setattr(ntfy, "send", lambda title, body, *_a, **_kw: notices.append((title, body)))
    monkeypatch.setattr(free_mode, "credit_used_up", lambda _kinds: False)
    folder = _job(base, "materials_drafted")
    for i in range(actions.MAX_CONCURRENT_PREPS):
        seed_job(base, fingerprint=f"busy{i}", stage="prep_in_progress")
    _post(client, *_confirm(client, page))
    assert _sql(base, "SELECT job_id, action, agreed FROM prep_queue") == [("id-fp", "redo", "research")]
    for name, data in LANDED.items():
        (folder / name).write_bytes(data)
    files = _bytes(folder)
    _sql(base, "UPDATE jobs SET stage='briefing_ready' WHERE stage='prep_in_progress'")

    for _ in range(2):
        prep_queue_worker.run_once(base / "pipeline.db", base)

    assert _bytes(folder) == files and popen_calls == []
    assert _sql(base, "SELECT stage, prep_folder_path FROM jobs WHERE id='id-fp'") == [
        ("materials_drafted", str(folder))
    ]
    assert _sql(base, "SELECT * FROM prep_queue") == []
    assert notices == [
        (
            "Prep failed: Lakeside Supply — Operations Coordinator",
            "Operations Coordinator at Lakeside Supply couldn't start, so findajob took it out of the queue. "
            "Nothing you made was deleted. Open the job to try again.",
        )
    ]


@pytest.mark.parametrize("values", [{}, {"agreed": "all"}])
@pytest.mark.parametrize("route", ["/board/jobs/fp/regenerate", "/materials/fp/regenerate", "/jobs/fp/redo-drafts"])
def test_a_click_that_was_told_deleted_is_a_full_redo(
    client: TestClient, base: Path, popen_calls: list[list[str]], route: str, values: dict[str, str]
) -> None:
    folder = _job(base, "materials_drafted", DRAFTS)
    _post(client, route, values)
    assert not folder.exists()
    assert len(popen_calls) == 1 and "--phase=a" not in popen_calls[0]


@pytest.mark.parametrize("route", ["/board/jobs/fp/regenerate", "/materials/fp/regenerate", "/jobs/fp/redo-drafts"])
def test_an_unknown_agreed_value_deletes_nothing(
    client: TestClient, base: Path, popen_calls: list[list[str]], route: str
) -> None:
    folder = _job(base, "materials_drafted", DRAFTS)
    files = _bytes(folder)
    _post(client, route, {"agreed": "something"})
    assert _bytes(folder) == files and popen_calls == []


@pytest.mark.parametrize("files", [{"JD - Lakeside.txt": "The posting."}, {}, {"Pat Doe Briefing - Lakeside.md": ""}])
@pytest.mark.parametrize("drafts_land", [False, True])
def test_drafts_ready_with_an_empty_folder_offers_the_research(
    client: TestClient, base: Path, popen_calls: list[list[str]], files: dict[str, str], drafts_land: bool
) -> None:
    """Neither drafts nor research: the sheet must not speak of drafts, and its click must not delete any."""
    folder = _job(base, "materials_drafted", files)
    html = _page(client)
    assert LABEL in _block(html) and DRAFTS_LABEL not in _block(html)
    assert SHEET_TEXT in html and job_actions.CONFIRM_REDO not in html
    route, values = _confirm(client, "job")
    assert values == {"agreed": "research"}
    if drafts_land:
        for name, data in LANDED.items():
            (folder / name).write_bytes(data)
    before = _bytes(folder)

    r = client.post(route, data=values)

    assert _bytes(folder) == before
    if drafts_land:
        assert r.headers["location"] == "/jobs/fp/?action_error=stale#actions" and popen_calls == []
    else:
        assert r.headers["location"] == "/jobs/fp/#actions"
        assert len(popen_calls) == 1 and "--phase=a" in popen_calls[0]
