"""Pasting the posting into a job already applied to, from the job page (#1575).

The gate is ``actions.request_save_posting``; the box shows exactly when
``actions.can_paste_posting`` is true. ``subprocess.Popen`` and the generators are faked.
"""

from __future__ import annotations

import contextlib
import html as html_lib
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from findajob import actions, audit
from findajob.classification import PREP_MIN_JD_CHARS
from findajob.interview import orchestrator
from tests.fetch_stand_ins import FETCH_STAND_INS
from tests.job_page_seed import add_posting_check, add_stage, make_base, make_folder, seed_job
from tests.plain_copy import visible_text

BOX_NONE = "No job description saved. Paste it here to use interview prep, the study guide, flashcards and the podcast."
BOX_SHORT = (
    "The saved job description is missing or too short. Paste the full one here to use interview prep, "
    "the study guide, flashcards and the podcast."
)
BOX_NONE_UNRESEARCHED = (
    "No job description saved. findajob needs it to research this company for an interview. Paste it here."
)
BOX_SHORT_UNRESEARCHED = (
    "The saved job description is missing or too short. findajob needs the full one to research this company "
    "for an interview. Paste it here."
)
SAVED = "Job description saved. You can now make your interview notes."
SAVED_UNRESEARCHED = "Job description saved."
TOO_SHORT = "That's too short to be the full job description, so nothing was saved. Paste the whole posting."
EXISTS = "This job already has a description, so nothing was changed."
STALE = "This job changed since the page loaded. Here's where it is now."
NO_LINE = "No description saved for this job."

GOOD = "Coordinate weekly deliveries across two warehouses and keep the stock records current.\nTwo sites."
STAND_IN = "[No description available]"


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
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


def _seed(base: Path, **kw: object) -> str:
    """A job with a research briefing kept, which the paste box needs; ``kw`` goes to ``seed_job``."""
    folder = base / "companies" / "Lakeside_Ops"
    if not folder.exists():
        make_folder(base, "Lakeside_Ops", {"briefing.md": "Notes."})
    kw.setdefault("prep_folder_path", str(folder))
    return seed_job(base, **kw)


def _db(base: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    return conn


def _row(base: Path, fp: str = "fp") -> sqlite3.Row:
    conn = _db(base)
    try:
        return conn.execute("SELECT * FROM jobs WHERE fingerprint=?", (fp,)).fetchone()
    finally:
        conn.close()


def _all(base: Path, table: str) -> list[dict]:
    conn = _db(base)
    try:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table}").fetchall()]
    finally:
        conn.close()


def _save(base: Path, text: str, fp: str = "fp") -> actions.ActionResult:
    conn = _db(base)
    try:
        return actions.request_save_posting(conn, fp, text)
    finally:
        conn.close()


def _page(client: TestClient, url: str = "/jobs/fp/") -> str:
    r = client.get(url)
    assert r.status_code == 200
    return r.text


def _text(html: str) -> str:
    return " ".join(html_lib.unescape(visible_text(html)).split())


def _post(client: TestClient, text: str, query: str = ""):
    return client.post(f"/jobs/fp/posting{query}", data={"posting": text})


# ── the gate ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("stored", [None, "", "   ", "Too short.", *FETCH_STAND_INS])
def test_a_missing_posting_is_replaced(base: Path, stored: str | None) -> None:
    _seed(base, stage="applied", raw_jd_text=stored)
    assert _save(base, f"  \n{GOOD}\n ").outcome == "done"
    assert _row(base)["raw_jd_text"] == GOOD


@pytest.mark.parametrize("pasted", ["", "   \n ", *FETCH_STAND_INS])
def test_a_pasted_stand_in_or_blank_is_refused(base: Path, pasted: str) -> None:
    _seed(base, stage="applied", raw_jd_text=None)
    before = dict(_row(base))
    assert _save(base, pasted).outcome == "posting_too_short"
    assert dict(_row(base)) == before and _all(base, "audit_log") == []


@pytest.mark.parametrize(("length", "outcome"), [(PREP_MIN_JD_CHARS - 1, "posting_too_short"), (50, "done")])
def test_the_floor_is_fifty_characters(base: Path, length: int, outcome: str) -> None:
    assert PREP_MIN_JD_CHARS == 50
    _seed(base, stage="applied", raw_jd_text=None)
    assert _save(base, f"  {'a' * length}  ").outcome == outcome


@pytest.mark.parametrize("stage", ["applied", "response_received", "interview", "offer"])
def test_every_interview_stage_saves_and_nothing_else_moves(base: Path, stage: str) -> None:
    job_id = _seed(base, stage=stage, raw_jd_text=None, stage_updated="2026-03-12T15:00:00+00:00")
    add_stage(base, job_id, "applied", old="scored")
    conn = _db(base)
    clock = actions.applied_entry_times(conn)
    conn.close()
    before = dict(_row(base))

    assert _save(base, GOOD).outcome == "done"

    after = dict(_row(base))
    changed = {k for k in before if before[k] != after[k]}
    assert changed == {"raw_jd_text", "updated_at"}
    conn = _db(base)
    assert actions.applied_entry_times(conn) == clock
    conn.close()
    assert _all(base, "feedback_log") == []


@pytest.mark.parametrize(
    "stage",
    ["scored", "manual_review", "prep_in_progress", "briefing_ready", "materials_drafted", "waitlisted", "rejected",
     "not_selected", "withdrawn", "withdrawn_fallback"],
)  # fmt: skip
def test_other_stages_are_refused(base: Path, stage: str) -> None:
    _seed(base, stage=stage, raw_jd_text=None)
    result = _save(base, GOOD)
    assert (result.outcome, result.stage) == ("wrong_stage", stage)
    assert _row(base)["raw_jd_text"] is None and _all(base, "audit_log") == []


@pytest.mark.parametrize("cols", [{"synthetic": 1}, {"archived_at": "2026-03-20 10:00:00"}])
def test_synthetic_and_archived_jobs_are_refused(base: Path, client: TestClient, cols: dict) -> None:
    _seed(base, stage="applied", raw_jd_text=None, **cols)
    assert _save(base, GOOD).outcome == "wrong_stage"
    assert _row(base)["raw_jd_text"] is None
    assert BOX_NONE not in _text(_page(client))


def test_unknown_job(base: Path, client: TestClient) -> None:
    assert _save(base, GOOD, fp="nope").outcome == "not_found"
    assert client.post("/jobs/nope/posting", data={"posting": GOOD}).status_code == 404


@pytest.mark.parametrize("pasted", [GOOD + " Changed.", "x"])
def test_a_usable_posting_is_never_touched(base: Path, pasted: str) -> None:
    _seed(base, stage="applied", raw_jd_text=GOOD)
    before = dict(_row(base))
    assert _save(base, pasted).outcome == "posting_exists"
    assert dict(_row(base)) == before and _all(base, "audit_log") == []


@pytest.mark.parametrize(
    ("change", "outcome"),
    [
        ("stage='offer'", "wrong_stage"),
        ("stage='not_selected'", "wrong_stage"),
        ("synthetic=1", "wrong_stage"),
        ("archived_at='2026-03-20 10:00:00'", "wrong_stage"),
        ("raw_jd_text='Another short text.'", "wrong_stage"),
        (f"raw_jd_text='{'b' * 60}'", "posting_exists"),
    ],
)
def test_a_change_between_the_read_and_the_write(
    base: Path, monkeypatch: pytest.MonkeyPatch, change: str, outcome: str
) -> None:
    _seed(base, stage="applied", raw_jd_text=None)
    real = actions.posting_missing
    fired = []

    def _then_change(text: str | None) -> bool:
        # The second call checks the pasted text, after the row is read and before the write.
        fired.append(text)
        if text == GOOD:
            other = _db(base)
            other.execute(f"UPDATE jobs SET {change} WHERE fingerprint='fp'")
            other.commit()
            other.close()
        return real(text)

    monkeypatch.setattr(actions, "posting_missing", _then_change)
    assert _save(base, GOOD).outcome == outcome
    assert GOOD in fired
    assert _row(base)["raw_jd_text"] != GOOD and _all(base, "audit_log") == []


def test_the_audit_row_holds_no_posting_text(base: Path) -> None:
    _seed(base, stage="applied", raw_jd_text="Saved stub words.")
    assert _save(base, GOOD).outcome == "done"
    [row] = _all(base, "audit_log")
    assert (row["field_changed"], row["old_value"], row["new_value"], row["changed_by"]) == (
        "raw_jd_text",
        "17 chars",
        f"{len(GOOD)} chars",
        "user",
    )
    log = base / "events.jsonl"
    assert not log.exists() or "warehouses" not in log.read_text()


# ── the page ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("stored", [None, "", *FETCH_STAND_INS])
def test_the_box_with_no_posting_text(base: Path, client: TestClient, stored: str | None) -> None:
    _seed(base, stage="applied", raw_jd_text=stored)
    html = _page(client)
    text = _text(html)
    assert BOX_NONE in text and BOX_SHORT not in text and NO_LINE not in text
    assert 'action="/jobs/fp/posting' in html
    assert '<label for="pasted-posting">Job description</label>' in html
    assert ">Save description</button>" in html


def test_the_box_with_a_short_saved_text(base: Path, client: TestClient) -> None:
    _seed(base, stage="interview", raw_jd_text="Deliveries, two sites.")
    text = _text(_page(client))
    assert BOX_SHORT in text and BOX_NONE not in text and NO_LINE not in text
    assert "Deliveries, two sites." in _page(client)


def test_the_box_with_only_a_folder_posting_file(base: Path, client: TestClient) -> None:
    _seed(base, stage="applied", raw_jd_text=None)
    jd_file = base / "companies" / "Lakeside_Ops" / "JD - Lakeside Supply - Operations Coordinator.txt"
    jd_file.write_text(GOOD, encoding="utf-8")
    text = _text(_page(client))
    assert BOX_SHORT in text and BOX_NONE not in text


@pytest.mark.parametrize(("stage", "stored"), [("applied", GOOD), ("scored", None), ("not_selected", None)])
def test_no_box_when_it_cannot_help(base: Path, client: TestClient, stage: str, stored: str | None) -> None:
    _seed(base, stage=stage, raw_jd_text=stored)
    html = _page(client)
    assert "/jobs/fp/posting" not in html and "Save description" not in html


# ── the route ──────────────────────────────────────────────────────────────────


def test_save_says_so_and_keeps_the_origin(base: Path, client: TestClient) -> None:
    _seed(base, stage="applied", raw_jd_text=None)
    r = _post(client, GOOD, "?from=next")
    assert (r.status_code, r.headers["location"]) == (303, "/jobs/fp/?from=next&done=posting_saved#actions")
    html = _page(client, r.headers["location"])
    assert SAVED in _text(html) and "Save description" not in html


@pytest.mark.parametrize(
    ("stored", "stage", "pasted", "code", "words"),
    [
        (None, "applied", "Too short.", "posting_too_short", TOO_SHORT),
        (None, "applied", STAND_IN, "posting_too_short", TOO_SHORT),
        (GOOD, "applied", GOOD + " More.", "posting_exists", EXISTS),
        (None, "scored", GOOD, "stale", STALE),
    ],
)
def test_refusals(
    base: Path, client: TestClient, stored: str | None, stage: str, pasted: str, code: str, words: str
) -> None:
    _seed(base, stage=stage, raw_jd_text=stored)
    r = _post(client, pasted)
    assert r.headers["location"] == f"/jobs/fp/?action_error={code}#actions"
    assert words in _text(_page(client, r.headers["location"]))
    assert _row(base)["raw_jd_text"] == stored


def test_pasted_markup_is_escaped(base: Path, client: TestClient) -> None:
    _seed(base, stage="applied", raw_jd_text=None)
    _post(client, "</textarea><script>alert(1)</script> " + GOOD)
    html = _page(client)
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_after_a_save_the_four_steps_get_past_the_posting_check(
    base: Path, client: TestClient, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(base, stage="interview", raw_jd_text=STAND_IN)
    paths = ["study-guide", "flashcards", "rerun-interview-prep"]

    def _locations() -> list[str]:
        return [client.post(f"/materials/fp/{p}").headers["location"] for p in paths]

    def _podcast() -> str:
        r = client.post("/materials/fp/podcast/deep_dive")
        return f"{r.status_code} {r.headers.get('location', '')} {r.text}"

    # Each materials route is stopped at the spend check, which comes after the posting check: nothing runs.
    with monkeypatch.context() as m:
        m.setattr("findajob.spend_ceiling.check_launch_gate", lambda _db: object())
        assert all("posting_missing" in where for where in [*_locations(), _podcast()])

    assert _post(client, GOOD).headers["location"].endswith("done=posting_saved#actions")

    with monkeypatch.context() as m:
        m.setattr("findajob.spend_ceiling.check_launch_gate", lambda _db: object())
        after = [*_locations(), _podcast()]
    assert all("spend_ceiling" in where for where in after), after
    assert popen_calls == []
    conn = _db(base)
    result = actions.request_interview(conn, "fp")
    conn.close()
    assert (result.outcome, result.launch_note) == ("done", None)
    assert len(popen_calls) == 1


# ── the same text again ────────────────────────────────────────────────────────


def test_saving_the_saved_text_again_is_done_and_writes_nothing(base: Path, client: TestClient) -> None:
    _seed(base, stage="applied", raw_jd_text=GOOD)
    before = dict(_row(base))
    assert _post(client, f"  {GOOD}\n").headers["location"] == "/jobs/fp/?done=posting_saved#actions"
    assert dict(_row(base)) == before and _all(base, "audit_log") == []


# ── a locked or failing database ───────────────────────────────────────────────


def test_a_locked_database_answers_busy_and_leaves_the_connection_clean(base: Path) -> None:
    _seed(base, stage="applied", raw_jd_text=None)
    holder = _db(base)
    holder.execute("BEGIN IMMEDIATE")
    conn = sqlite3.connect(base / "pipeline.db", timeout=0.05)
    conn.row_factory = sqlite3.Row
    try:
        assert actions.request_save_posting(conn, "fp", GOOD).outcome == "busy"
        assert not conn.in_transaction
    finally:
        holder.rollback()
        holder.close()
        conn.close()
    assert _row(base)["raw_jd_text"] is None and _all(base, "audit_log") == []


def test_the_page_says_busy(base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(base, stage="applied", raw_jd_text=None)
    monkeypatch.setattr(actions, "request_save_posting", lambda *_a: actions.ActionResult("busy"))
    assert _post(client, GOOD).headers["location"] == "/jobs/fp/?action_error=save_busy#actions"


def test_a_failed_audit_write_leaves_the_posting_unsaved(base: Path) -> None:
    _seed(base, stage="applied", raw_jd_text=None)
    conn = _db(base)
    conn.execute("CREATE TRIGGER no_audit BEFORE INSERT ON audit_log BEGIN SELECT RAISE(ABORT, 'boom'); END")
    conn.commit()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            actions.request_save_posting(conn, "fp", GOOD)
        assert not conn.in_transaction
    finally:
        conn.close()
    assert _row(base)["raw_jd_text"] is None


# ── the box shows when the notes or the research can use the posting (#1585) ────


def _folder_setup(base: Path, kind: str) -> str | None:
    """The stored ``prep_folder_path`` for one folder state."""
    if kind == "none":
        return None
    if kind == "gone":
        return str(base / "companies" / "Gone")
    files = {
        "no_briefing": {"Resume - x.md": "r"},
        "empty_briefing": {"briefing.md": ""},
        "not_text": {},
        "titled": {"Tester Briefing - Lakeside.md": "Notes."},
        "bare": {"briefing.md": "Notes."},
        "moved": {"briefing.md": "Notes."},
    }[kind]
    folder = make_folder(base, "Lakeside_Run", files)
    if kind == "not_text":
        (folder / "briefing.md").write_bytes(b"\xff\xfe\x00bad")
    if kind == "moved":
        return "/elsewhere/state/companies/Lakeside_Run"
    return str(folder)


def _first_model_calls(base: Path, job_id: str, monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], list[tuple]]:
    """Run the real orchestrator with the model and ntfy faked; (roles called, notifications)."""
    (base / "profile.md").write_text("PROFILE")
    (base / "master.md").write_text("MASTER")
    monkeypatch.delenv("FINDAJOB_TASK_ID", raising=False)
    monkeypatch.setattr(orchestrator, "BASE", str(base))
    roles: list[str] = []
    sent: list[tuple] = []

    def _role(role: str, _prompt: str, **_kw: object) -> str:
        roles.append(role)
        return ""

    with (
        patch.object(orchestrator, "DB_PATH", str(base / "pipeline.db")),
        patch.object(orchestrator, "PROFILE_PATH", str(base / "profile.md")),
        patch.object(orchestrator, "MASTER_RESUME_PATH", str(base / "master.md")),
        patch.object(orchestrator, "load_env"),
        patch.object(orchestrator, "positional_argv", return_value=["Lakeside", "Coordinator", job_id]),
        patch.object(orchestrator, "run_role", side_effect=_role),
        patch.object(orchestrator, "ntfy_send", side_effect=lambda *a, **_kw: sent.append(a)),
        patch.object(orchestrator, "log_event", side_effect=audit.log_event),
        contextlib.suppress(SystemExit),  # an empty answer ends the run as failed
    ):
        orchestrator.main()
    return roles, sent


@pytest.mark.parametrize(
    ("kind", "research"),
    [
        ("none", "missing"),
        ("gone", "missing"),
        ("no_briefing", "missing"),
        ("empty_briefing", "missing"),
        ("not_text", "unknown"),
        ("titled", "ready"),
        ("bare", "ready"),
        ("moved", "ready"),
    ],
)
def test_the_box_shows_only_when_the_run_reaches_the_model(
    base: Path,
    client: TestClient,
    popen_calls: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    research: str,
) -> None:
    """The run is the notes for a researched job, and the research with the notes for another one."""
    job_id = seed_job(base, stage="interview", raw_jd_text=None, prep_folder_path=_folder_setup(base, kind))
    assert ("Save description" in _page(client)) is (research != "unknown")
    if research == "unknown":
        assert _post(client, GOOD).headers["location"] == "/jobs/fp/?action_error=stale#actions"
        assert _row(base)["raw_jd_text"] is None and _all(base, "audit_log") == []
        return
    code = "posting_saved" if research == "ready" else "posting_saved_only"
    assert _post(client, GOOD).headers["location"].endswith(f"done={code}#actions")
    if research == "ready":
        assert _first_model_calls(base, job_id, monkeypatch)[0] == ["interview_prep"]
        return
    conn = _db(base)
    assert actions.request_interview(conn, "fp").launch_note == "no_research"
    assert popen_calls == []
    assert actions.request_interview_research(conn, "fp").outcome == "done"
    conn.close()
    assert len(popen_calls) == 1 and "--research" in popen_calls[0]


def test_a_folder_error_means_no_box_and_the_page_still_loads(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(base, stage="applied", raw_jd_text=None)
    monkeypatch.setattr(actions, "research_state", lambda *_a: "unknown")
    assert "Save description" not in _page(client)
    assert _save(base, GOOD).outcome == "wrong_stage"


@pytest.mark.parametrize("stage", ["applied", "interview", "offer"])
@pytest.mark.parametrize(
    ("stored", "files", "words"),
    [
        (None, None, BOX_NONE_UNRESEARCHED),
        (STAND_IN, {"Resume - x.md": "r"}, BOX_NONE_UNRESEARCHED),
        ("Deliveries, two sites.", None, BOX_SHORT_UNRESEARCHED),
        (None, {"JD - Lakeside Supply - Operations Coordinator.txt": GOOD}, BOX_SHORT_UNRESEARCHED),
    ],
)
def test_the_box_and_its_answer_on_an_unresearched_job(
    base: Path, client: TestClient, stage: str, stored: str | None, files: dict[str, str] | None, words: str
) -> None:
    """The box is for the research, so it does not promise interview notes (#1585)."""
    folder = make_folder(base, "Lakeside_Run", files) if files else None
    seed_job(base, stage=stage, raw_jd_text=stored, prep_folder_path=str(folder) if folder else None)
    text = _text(_page(client))
    all_words = (BOX_NONE, BOX_SHORT, BOX_NONE_UNRESEARCHED, BOX_SHORT_UNRESEARCHED)
    assert [w for w in all_words if w in text] == [words]
    where = _post(client, GOOD, "?from=next").headers["location"]
    assert where == "/jobs/fp/?from=next&done=posting_saved_only#actions"
    after = _text(_page(client, where))
    assert SAVED_UNRESEARCHED in after and SAVED not in after


def test_the_page_of_a_good_posting_does_not_ask_for_the_research(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(base, stage="applied", raw_jd_text=GOOD)

    def _read(*_a: object) -> str:
        raise AssertionError("the folder was read")

    monkeypatch.setattr(actions, "interview_research_state", _read)
    _page(client)


def test_a_good_posting_reads_no_folder(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(base, stage="applied", raw_jd_text=GOOD)

    def _read(*_a: object) -> str:
        raise AssertionError("the folder was read")

    monkeypatch.setattr(actions, "research_state", _read)
    assert actions.can_paste_posting(_row(base)) is False


# ── the interview notice follows the box ───────────────────────────────────────

_LEAD = "We couldn't make your interview notes because the saved job description is missing or too short. "
_PASTE = "Paste the job description on the job's page, then try again."
_SITE = "Prepare from the job posting on the company's site."
_NTFY_LEAD = "Your interview notes couldn't be made because the saved job description is missing or too short. "


@pytest.mark.classic_pages  # the old materials page redirects unless this is set
@pytest.mark.parametrize(
    ("cols", "words"),
    [
        ({}, _PASTE),
        ({"archived_at": "2026-03-20 10:00:00"}, _SITE),
    ],
)
def test_the_interview_notice_names_the_box_only_when_it_shows(
    base: Path,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    popen_calls: list[list[str]],
    cols: dict,
    words: str,
) -> None:
    job_id = _seed(base, stage="applied", raw_jd_text=None, **cols)

    conn = _db(base)
    result = actions.request_interview(conn, "fp")
    conn.close()
    assert (result.launch_note, result.sentence) == ("posting_missing", _LEAD + words)
    assert popen_calls == []

    where = client.post("/jobs/fp/interview").headers["location"]
    if not cols:  # an archived job's page shows no action notices worth pinning here
        assert _LEAD + words in _text(_page(client, where))
    board = client.post("/board/jobs/fp/interview", headers={"HX-Request": "true"})
    assert _LEAD + words in html_lib.unescape(board.text)
    materials = client.get("/materials/fp?interview_rerun_error=posting_missing")
    assert _LEAD + words in html_lib.unescape(materials.text)

    roles, sent = _first_model_calls(base, job_id, monkeypatch)
    assert roles == [] and [a[1] for a in sent] == [_NTFY_LEAD + words]


def test_without_research_the_notice_is_about_the_research_and_the_box_shows(
    base: Path, client: TestClient, popen_calls: list[list[str]]
) -> None:
    """The research is the first thing missing, so it is named and not the posting (#1585)."""
    folder = make_folder(base, "Lakeside_Empty", {"Resume - x.md": "r"})
    seed_job(base, stage="applied", raw_jd_text=None, prep_folder_path=str(folder))
    conn = _db(base)
    result = actions.request_interview(conn, "fp")
    conn.close()
    assert (result.launch_note, result.sentence) == (
        "no_research",
        actions.INTERVIEW_MARKED + actions.INTERVIEW_NO_RESEARCH,
    )
    assert popen_calls == []
    assert "Save description" in _page(client)


def test_a_pasted_posting_is_not_an_earlier_one(base: Path) -> None:
    """#1485: the user's own text replaces the one kept from an earlier posting address."""
    job_id = _seed(base, stage="applied", raw_jd_text="")
    add_posting_check(base, job_id, posted_again="2026-03-09 08:00:00", text_is_older=True)
    assert _save(base, GOOD).outcome == "done"
    assert [r["text_is_older"] for r in _all(base, "posting_checks")] == [0]
