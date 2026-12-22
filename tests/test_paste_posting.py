"""Pasting the posting into a job already applied to, from the job page (#1575).

The gate is ``actions.request_save_posting``; the box shows exactly when
``actions.can_paste_posting`` is true. ``subprocess.Popen`` and the generators are faked.
"""

from __future__ import annotations

import html as html_lib
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions
from findajob.classification import PREP_MIN_JD_CHARS
from tests.fetch_stand_ins import FETCH_STAND_INS
from tests.job_page_seed import add_stage, make_base, make_folder, seed_job
from tests.plain_copy import visible_text

BOX_NONE = (
    "No job description saved. Paste it here to use interview prep, the study guide, flashcards and the podcast."
)
BOX_SHORT = (
    "The saved job description is missing or too short. Paste the full one here to use interview prep, "
    "the study guide, flashcards and the podcast."
)
SAVED = "Job description saved. You can now make your interview notes."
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
    seed_job(base, stage="applied", raw_jd_text=stored)
    assert _save(base, f"  \n{GOOD}\n ").outcome == "done"
    assert _row(base)["raw_jd_text"] == GOOD


@pytest.mark.parametrize("pasted", ["", "   \n ", *FETCH_STAND_INS])
def test_a_pasted_stand_in_or_blank_is_refused(base: Path, pasted: str) -> None:
    seed_job(base, stage="applied", raw_jd_text=None)
    before = dict(_row(base))
    assert _save(base, pasted).outcome == "posting_too_short"
    assert dict(_row(base)) == before and _all(base, "audit_log") == []


@pytest.mark.parametrize(("length", "outcome"), [(PREP_MIN_JD_CHARS - 1, "posting_too_short"), (50, "done")])
def test_the_floor_is_fifty_characters(base: Path, length: int, outcome: str) -> None:
    assert PREP_MIN_JD_CHARS == 50
    seed_job(base, stage="applied", raw_jd_text=None)
    assert _save(base, f"  {'a' * length}  ").outcome == outcome


@pytest.mark.parametrize("stage", ["applied", "response_received", "interview", "offer"])
def test_every_interview_stage_saves_and_nothing_else_moves(base: Path, stage: str) -> None:
    job_id = seed_job(base, stage=stage, raw_jd_text=None, stage_updated="2026-03-12T15:00:00+00:00")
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
    seed_job(base, stage=stage, raw_jd_text=None)
    result = _save(base, GOOD)
    assert (result.outcome, result.stage) == ("wrong_stage", stage)
    assert _row(base)["raw_jd_text"] is None and _all(base, "audit_log") == []


@pytest.mark.parametrize("cols", [{"synthetic": 1}, {"archived_at": "2026-03-20 10:00:00"}])
def test_synthetic_and_archived_jobs_are_refused(base: Path, client: TestClient, cols: dict) -> None:
    seed_job(base, stage="applied", raw_jd_text=None, **cols)
    assert _save(base, GOOD).outcome == "wrong_stage"
    assert _row(base)["raw_jd_text"] is None
    assert BOX_NONE not in _text(_page(client))


def test_unknown_job(base: Path, client: TestClient) -> None:
    assert _save(base, GOOD, fp="nope").outcome == "not_found"
    assert client.post("/jobs/nope/posting", data={"posting": GOOD}).status_code == 404


@pytest.mark.parametrize("pasted", [GOOD + " Changed.", "x"])
def test_a_usable_posting_is_never_touched(base: Path, pasted: str) -> None:
    seed_job(base, stage="applied", raw_jd_text=GOOD)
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
    seed_job(base, stage="applied", raw_jd_text=None)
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
    seed_job(base, stage="applied", raw_jd_text="Saved stub words.")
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
    seed_job(base, stage="applied", raw_jd_text=stored)
    html = _page(client)
    text = _text(html)
    assert BOX_NONE in text and BOX_SHORT not in text and NO_LINE not in text
    assert 'action="/jobs/fp/posting' in html
    assert '<label for="pasted-posting">Job description</label>' in html
    assert ">Save description</button>" in html


def test_the_box_with_a_short_saved_text(base: Path, client: TestClient) -> None:
    seed_job(base, stage="interview", raw_jd_text="Deliveries, two sites.")
    text = _text(_page(client))
    assert BOX_SHORT in text and BOX_NONE not in text and NO_LINE not in text
    assert "Deliveries, two sites." in _page(client)


def test_the_box_with_only_a_folder_posting_file(base: Path, client: TestClient) -> None:
    folder = make_folder(base, "Lakeside_Ops", {"JD - Lakeside Supply - Operations Coordinator.txt": GOOD})
    seed_job(base, stage="applied", raw_jd_text=None, prep_folder_path=str(folder))
    text = _text(_page(client))
    assert BOX_SHORT in text and BOX_NONE not in text


@pytest.mark.parametrize(("stage", "stored"), [("applied", GOOD), ("scored", None), ("not_selected", None)])
def test_no_box_when_it_cannot_help(base: Path, client: TestClient, stage: str, stored: str | None) -> None:
    seed_job(base, stage=stage, raw_jd_text=stored)
    html = _page(client)
    assert "/jobs/fp/posting" not in html and "Save description" not in html


# ── the route ──────────────────────────────────────────────────────────────────


def test_save_says_so_and_keeps_the_origin(base: Path, client: TestClient) -> None:
    seed_job(base, stage="applied", raw_jd_text=None)
    r = _post(client, GOOD, "?from=next")
    assert (r.status_code, r.headers["location"]) == (303, "/jobs/fp/?from=next&done=posting_saved#actions")
    html = _page(client, r.headers["location"])
    assert SAVED in _text(html) and "Save description" not in html


@pytest.mark.parametrize(
    ("stored", "stage", "pasted", "code", "words"),
    [
        (None, "applied", "Too short.", "posting_too_short", TOO_SHORT),
        (None, "applied", STAND_IN, "posting_too_short", TOO_SHORT),
        (GOOD, "applied", GOOD, "posting_exists", EXISTS),
        (None, "scored", GOOD, "stale", STALE),
    ],
)
def test_refusals(
    base: Path, client: TestClient, stored: str | None, stage: str, pasted: str, code: str, words: str
) -> None:
    seed_job(base, stage=stage, raw_jd_text=stored)
    r = _post(client, pasted)
    assert r.headers["location"] == f"/jobs/fp/?action_error={code}#actions"
    assert words in _text(_page(client, r.headers["location"]))
    assert _row(base)["raw_jd_text"] == stored


def test_pasted_markup_is_escaped(base: Path, client: TestClient) -> None:
    seed_job(base, stage="applied", raw_jd_text=None)
    _post(client, "</textarea><script>alert(1)</script> " + GOOD)
    html = _page(client)
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_after_a_save_the_four_steps_get_past_the_posting_check(
    base: Path, client: TestClient, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = make_folder(base, "Lakeside_Ops", {"briefing.md": "Notes."})
    seed_job(base, stage="interview", raw_jd_text=STAND_IN, prep_folder_path=str(folder))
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
