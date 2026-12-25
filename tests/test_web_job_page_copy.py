"""The job page's plain copy, pinned across every job state (#1400).

One page per variant: the page is 200, passes ``assert_plain``, shows the right status pill, and its
visible text has no money, no "posted", no clock zone, no stage code, no bare score and no minutes.
Also pins that the old per-folder materials page is unchanged (it still shows its cost table).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from datetime import date
from pathlib import Path

import pytest

from findajob import actions, config_loader
from findajob.web import job_actions, job_story
from tests.job_page_seed import add_stage, client_for, make_base, make_folder, seed_cost, seed_job
from tests.plain_copy import assert_plain, visible_text

CO = "Lakeside Supply"
TITLE = "Operations Coordinator"
TS = "20260312"
MP3 = "interview_prep_podcast_brief.mp3"
CARDS = [{"front": "Why this role?", "back": "It fits my work.", "tags": ["fit"]}]


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fixed zone and fixed 'today'; a podcast key so the Listen section renders."""
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.delenv("FINDAJOB_LEARNED_ADJUSTMENT", raising=False)
    monkeypatch.setattr(job_story, "today_local", lambda tz=None, now=None: date(2026, 3, 20))


@pytest.fixture(autouse=True)
def _default_reasons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No reject_reasons.yaml: the page reads the built-in reasons, never a file on this machine."""
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", tmp_path / "config" / "reject_reasons.yaml")


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


def _n(kind: str, ext: str) -> str:
    return f"Pat Doe {kind} - {CO} - {TITLE} - {TS}.{ext}"


def _briefing_files() -> dict[str, str]:
    return {f"JD - {CO} - {TITLE}.md": "posting file text", _n("Briefing", "md"): "# Briefing\nText"}


def _drafts_files() -> dict[str, str]:
    return {
        **_briefing_files(),
        _n("Briefing", "docx"): "x",
        _n("Resume", "md"): "## Summary\nClean resume.",
        _n("Resume", "docx"): "x",
        _n("Resume Changes", "md"): "Changed the summary.",
        _n("Cover", "md"): "Dear team.",
        _n("Cover", "docx"): "x",
        f"Pat Doe Outreach to Sam Rivers - {CO} - {TS}.txt": "Hello Sam.",
        _n("Critique", "md"): "Looks fine.",
        f"Review Checklist - {CO} - {TITLE}.md": "- check",
    }


def _pack_files() -> dict[str, str]:
    return {
        **_briefing_files(),
        _n("Interview Prep", "md"): "# Notes\nAsk about deliveries.",
        _n("Study Guide", "md"): "# Guide\nKey themes.",
        _n("Flashcards", "apkg"): "x",
        _n("Flashcards", "csv"): "q,a",
        _n("Flashcards", "json"): json.dumps(CARDS),
    }


def _job(
    base: Path,
    stage: str,
    files: dict[str, str] | None,
    history: list[tuple[str, str]],
    **cols: object,
) -> None:
    """A job at ``stage`` with an optional folder and a stage history of (stage, time) pairs."""
    folder = make_folder(base, "lakeside", files) if files is not None else None
    job_id = seed_job(
        base,
        stage=stage,
        prep_folder_path=str(folder) if folder else None,
        stage_updated=history[-1][1] if history else None,
        **cols,
    )
    for new, at in history:
        add_stage(base, job_id, new, at=at)


R, D, A, IV = "2026-03-11 10:00:00", "2026-03-12 15:00:00", "2026-03-13 09:00:00", "2026-03-15 15:00:00"
END = "2026-03-18 09:00:00"


def _found(base: Path) -> None:
    _job(base, "scored", None, [])


def _briefing_ready(base: Path) -> None:
    _job(base, "briefing_ready", _briefing_files(), [("briefing_ready", R)])


def _scored_with_briefing(base: Path) -> None:
    _job(base, "scored", _briefing_files(), [("briefing_ready", R), ("scored", D)])


def _prep_in_progress(base: Path) -> None:
    _job(base, "prep_in_progress", _briefing_files(), [("briefing_ready", R), ("prep_in_progress", D)])


def _drafts_ready(base: Path) -> None:
    _job(base, "materials_drafted", _drafts_files(), [("briefing_ready", R), ("materials_drafted", D)])


def _applied_with_snapshot(base: Path) -> None:
    files = {**_drafts_files(), _n("Resume", "applied-2026-03-13.md"): "snapshot"}
    _job(base, "applied", files, [("briefing_ready", R), ("materials_drafted", D), ("applied", A)])


def _interviewing(base: Path) -> None:
    _job(base, "interview", _pack_files(), [("briefing_ready", R), ("interview", IV)])
    (base / "companies" / "lakeside" / MP3).write_bytes(b"ID3")


def _offer(base: Path) -> None:
    _job(base, "offer", _pack_files(), [("briefing_ready", R), ("interview", IV), ("offer", END)])


def _offer_with_the_sheet(base: Path) -> None:
    """An offer whose accept sheet lists another application and a waiting job (#1468)."""
    _offer(base)
    seed_job(base, fingerprint="app", stage="applied", title="Dock Supervisor")
    seed_job(base, fingerprint="wait", stage="scored", title="Stock Clerk")


def _offer_accepted(base: Path) -> None:
    _offer(base)
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(
            "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_by) "
            "VALUES ('id-fp', 'offer_accepted', '0', '1', 'user')"
        )
        conn.commit()
    finally:
        conn.close()


def _outreach(base: Path) -> None:
    folder = make_folder(base, "spec", {"briefing.md": "# Briefing\nThey run a grants team."})
    job_id = seed_job(
        base,
        stage="applied",
        synthetic=1,
        url="speculative://Lakeside/0/1",
        title="[SPEC] Grant Writer",
        company="Northwind Analytics",
        source="web_speculative",
        ai_notes="They run a small grants team.",
        stage_updated=A,
        speculative_briefing_folder=str(folder),
    )
    add_stage(base, job_id, "applied", at=A)


def _rejected(base: Path) -> None:
    _job(base, "rejected", _drafts_files(), [("briefing_ready", R), ("rejected", END)], reject_reason="Skills Mismatch")


def _rejected_duplicate(base: Path) -> None:
    _job(base, "rejected", None, [("rejected", END)], dupe_of="other-fp", reject_reason="Skills Mismatch")


def _not_selected(base: Path) -> None:
    _job(
        base, "not_selected", _drafts_files(), [("applied", A), ("not_selected", END)], reject_reason="Skills Mismatch"
    )


def _withdrawn(base: Path) -> None:
    _job(base, "withdrawn", _drafts_files(), [("applied", A), ("withdrawn", END)], reject_reason="Skills Mismatch")


def _backup(base: Path) -> None:
    _job(base, "withdrawn_fallback", _drafts_files(), [("applied", A), ("withdrawn_fallback", END)])


def _later(base: Path) -> None:
    _job(base, "waitlisted", None, [("waitlisted", END)])


def _response_received(base: Path) -> None:
    _job(base, "response_received", _drafts_files(), [("materials_drafted", D), ("response_received", A)])


def _weak_match(base: Path) -> None:
    """A scored job under the Dashboard's floor: the panel adds "Looks fine — keep it"."""
    _job(base, "scored", None, [], relevance_score=4)


def _outreach_briefing_ready(base: Path) -> None:
    """A synthetic job before sending: the panel says "I sent it"."""
    _job(
        base,
        "briefing_ready",
        _briefing_files(),
        [("briefing_ready", R)],
        synthetic=1,
        title="[SPEC] Grant Writer",
        company="Northwind Analytics",
    )


def _writing_while_briefing_ready(base: Path) -> None:
    """Phase B running while the row sits at briefing_ready: no button that moves the folder."""
    _job(base, "briefing_ready", _briefing_files(), [("briefing_ready", R)])
    _seed_task(base, "id-fp", "prep_phase_b", "running")


def _rejected_with_the_old_label(base: Path) -> None:
    _job(base, "rejected", _drafts_files(), [("briefing_ready", R), ("rejected", END)], reject_reason="Low Fit Score")


def _not_selected_after_a_board_reattribution(base: Path) -> None:
    _job(base, "not_selected", _drafts_files(), [("applied", A), ("not_selected", END)], reject_reason="Reattributed")


def _discovered(base: Path) -> None:
    _job(base, "discovered", None, [])


def _enriched(base: Path) -> None:
    _job(base, "enriched", None, [])


def _queue(base: Path, action: str, hold: str | None = None) -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(
            "INSERT INTO prep_queue (job_id, action, hold_reason) VALUES ('id-fp', ?, ?)",
            (action, hold),
        )
        conn.commit()
    finally:
        conn.close()


def _queued_redo(base: Path) -> None:
    _drafts_ready(base)
    _queue(base, "redo")


def _held_for_budget(base: Path) -> None:
    """Budget only: the approved credit words name OpenRouter, which ``assert_plain`` refuses."""
    _found(base)
    _queue(base, "research", "budget")


def _no_posting(base: Path) -> None:
    _job(base, "scored", None, [], raw_jd_text=None)


def _seed_task(base: Path, job_id: str, kind: str, status: str) -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES (?, ?, ?)", (job_id, kind, status))
        conn.commit()
    finally:
        conn.close()


VARIANTS: list[tuple[str, Callable[[Path], None], str]] = [
    ("found-only", _found, "New"),
    ("briefing-ready", _briefing_ready, "Briefing ready"),
    ("scored-with-kept-briefing", _scored_with_briefing, "Briefing ready"),
    ("prep-in-progress", _prep_in_progress, "Researching…"),
    ("drafts-ready", _drafts_ready, "Drafts ready"),
    ("applied-with-snapshot", _applied_with_snapshot, "Applied"),
    ("interviewing", _interviewing, "Interviewing"),
    ("offer", _offer, "Offer"),
    ("offer-with-the-accept-sheet", _offer_with_the_sheet, "Offer"),
    ("offer-accepted", _offer_accepted, "Offer accepted"),
    ("synthetic-outreach", _outreach, "Outreach"),
    ("rejected", _rejected, "You passed"),
    ("rejected-duplicate", _rejected_duplicate, "Already listed"),
    ("not-selected", _not_selected, "They passed"),
    ("withdrawn", _withdrawn, "Withdrew"),
    ("backup", _backup, "Backup"),
    ("later", _later, "Later"),
    # The action panel's remaining states (#1401); the others are above or pinned in test_web_job_actions.py.
    ("discovered-no-buttons", _discovered, "New"),
    ("enriched-no-buttons", _enriched, "New"),
    ("response-received", _response_received, "Applied"),
    ("weak-match-scored", _weak_match, "New"),
    ("outreach-briefing-ready", _outreach_briefing_ready, "Briefing ready"),
    ("writing-at-briefing-ready", _writing_while_briefing_ready, "Writing drafts…"),
    ("rejected-with-the-old-label", _rejected_with_the_old_label, "You passed"),
    ("not-selected-after-a-reattribution", _not_selected_after_a_board_reattribution, "They passed"),
    # Jobs that wait to be prepped, and one that cannot be (#1523).
    ("queued-redo", _queued_redo, "Queued"),
    ("held-for-budget", _held_for_budget, "Waiting"),
    ("no-posting", _no_posting, "New"),
]

# Stage codes that must never reach the page: every code with an underscore, plus the one-word
# codes that are not everyday words. "applied", "interview", "offer", "rejected" and "withdrawn"
# are left out on purpose: approved copy uses them in sentences ("your interview notes").
_CODES = sorted({s for s in job_story.STAGES if "_" in s} | {"scored", "enriched", "discovered", "waitlisted"})
_CODE_RE = re.compile(r"\b(" + "|".join(_CODES) + r")\b")


def test_the_code_list_is_the_one_in_the_ruling() -> None:
    assert "response_received" in _CODES and "prep_in_progress" in _CODES
    assert {"scored", "enriched", "discovered", "waitlisted"} <= set(_CODES)
    assert not {"applied", "interview", "offer", "rejected", "withdrawn"} & set(_CODES)


@pytest.mark.parametrize(("name", "build", "pill"), VARIANTS, ids=[v[0] for v in VARIANTS])
def test_copy_is_plain_in_every_job_state(
    base: Path, monkeypatch: pytest.MonkeyPatch, name: str, build: Callable[[Path], None], pill: str
) -> None:
    monkeypatch.setattr(actions, "waiting_block", lambda db: None)  # the real one can ask OpenRouter
    build(base)
    fp = "fp"
    r = client_for(base).get(f"/jobs/{fp}/")
    assert r.status_code == 200, r.text[:300]
    html = r.text
    text = visible_text(html)

    assert_plain(html)
    assert re.search(rf'<span class="pill[^"]*">{re.escape(pill)}</span>', html), f"pill {pill!r} missing"

    assert "$" not in text
    assert "posted" not in text.lower()
    assert "UTC" not in text
    assert not re.search(r"\bcosts?\b", text, re.IGNORECASE)
    assert not _CODE_RE.search(text), _CODE_RE.search(text)
    assert not re.search(r"\b8\b", text)
    assert "/materials/" not in text
    assert not re.search(r"\bmin\b", text)
    # A renamed default's old label and the board's own "Reattributed" are never shown (#1401).
    assert "Low Fit" not in html and "Reattributed" not in html


@pytest.mark.classic_pages
def test_the_materials_page_still_shows_its_cost_breakdown(base: Path) -> None:
    _drafts_ready(base)
    seed_cost(base, "id-fp")
    r = client_for(base).get("/materials/fp")
    assert r.status_code == 200
    assert "LLM Cost Breakdown" in r.text
    assert "ui.css" not in r.text


def test_the_hide_no_section_notice_is_the_approved_sentence_and_is_plain(base: Path) -> None:
    _found(base)
    html = client_for(base).get("/jobs/fp/?action_error=hide_no_section").text
    assert "findajob couldn't save this to your profile. Add it in Setup instead." in visible_text(html)
    assert_plain(html)


def test_the_sent_kept_notice_is_the_approved_sentence_and_is_plain(base: Path) -> None:
    _found(base)
    assert job_actions.NOTICES["sent_kept"] == "You already sent these drafts, so findajob kept them."
    html = client_for(base).get("/jobs/fp/?action_error=sent_kept").text
    assert "You already sent these drafts, so findajob kept them." in visible_text(html)
    assert_plain(html)
    assert_plain(job_actions.NOTICES["sent_kept"])


def test_a_stored_old_reason_label_shows_in_its_new_words(base: Path) -> None:
    """ "Low Fit Score" is stored on old rows; the page reads it as "Not a good fit" everywhere."""
    _rejected_with_the_old_label(base)
    html = client_for(base).get("/jobs/fp/").text
    text = visible_text(html)
    assert "Low Fit" not in html
    assert "Not a good fit" in text
    assert_plain(html)


def test_the_sent_toast_and_the_hidden_notice_are_plain(base: Path) -> None:
    job_id = seed_job(base, stage="applied", synthetic=1, title="[SPEC] Grant Writer")
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(
            "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at, changed_by) "
            "VALUES (?, 'stage', 'briefing_ready', 'applied', datetime('now'), 'outreach_button')",
            (job_id,),
        )
        conn.commit()
    finally:
        conn.close()
    client = client_for(base)
    sent = client.get("/jobs/fp/?done=applied").text
    assert "Marked as sent." in visible_text(sent)
    assert_plain(sent)
    for code, sentence in job_actions.DONE_NOTICES.items():
        html = client.get(f"/jobs/fp/?done={code}").text
        assert sentence in visible_text(html), code
        assert_plain(html)


# ── Copy goes through clipboard.js, so it works on a plain-http instance (#1406) ───────────────

_STATIC = Path(__file__).resolve().parent.parent / "src" / "findajob" / "web" / "static"


def test_the_job_page_loads_the_clipboard_helper_before_its_own_script(base: Path) -> None:
    _job(base, "materials_drafted", _drafts_files(), [("scored", R), ("materials_drafted", D)])
    html = client_for(base).get("/jobs/fp/").text
    helper = '<script src="/static/clipboard.js"></script>'
    script = '<script src="/static/job_page.js"></script>'
    assert html.count(helper) == 1 and html.count(script) == 1
    assert html.index(helper) < html.index(script)  # neither is deferred: they run in this order
    tags = re.findall(r"<script\b[^>]*>", html)
    for src in ("/static/clipboard.js", "/static/job_page.js"):
        (tag,) = [t for t in tags if src in t]
        assert "defer" not in tag and "async" not in tag and 'type="module"' not in tag
    assert "cdn" not in html.lower()


def test_job_page_js_copies_through_the_helper_and_never_calls_the_clipboard_api_itself() -> None:
    js = (_STATIC / "job_page.js").read_text()
    assert "findajobCopyText" in js
    assert "navigator.clipboard" not in js and "execCommand" not in js
    # With the helper missing, or a copy that did not happen, the user gets the same sentence as before.
    assert js.count("Copy didn't work.") == 1 and "COPY_FAILED" in js
    assert "if (!window.findajobCopyText)" in js
    # Both helpers still resolve to null on success, so the Alpine callers keep working.
    assert "copyUrl: function (url)" in js and "copyText: function (text)" in js
    assert "copied ? null :" in js and "window.jobPage.copyText(text)" in js


# ── the "Ranked lower" tag and its undo button (#1391) ─────────────────────────

_TAG = "Ranked lower: looks like jobs you passed on"


def _lowered_seed(base: Path, **cols: object) -> None:
    from tests.job_page_seed import seed_job

    seed_job(base, relevance_score=5, llm_relevance_score=8, scored_by="llm", **cols)


def test_tag_and_button_show_only_for_a_lowered_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.job_page_seed import client_for, make_base, seed_job

    base = make_base(tmp_path, monkeypatch)
    _lowered_seed(base, fingerprint="low")
    seed_job(base, fingerprint="same", relevance_score=8, llm_relevance_score=8, scored_by="llm")
    client = client_for(base)
    low = client.get("/jobs/low/").text
    same = client.get("/jobs/same/").text
    assert _TAG in low and "No, this one&#39;s fine" in low.replace("'", "&#39;")
    assert 'method="post" action="/jobs/low/score-fine' in low
    assert _TAG not in same and "score-fine" not in same


def test_tag_is_plain_and_shows_even_when_env_is_shadow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.job_page_seed import client_for, make_base

    base = make_base(tmp_path, monkeypatch)
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "shadow")
    _lowered_seed(base, fingerprint="low")
    html = client_for(base).get("/jobs/low/").text
    assert _TAG in html
    assert not re.search(r"\d|shadow|loop|evidence|score", _TAG, re.IGNORECASE)
    assert_plain(html)


def test_score_restored_notice_renders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.job_page_seed import client_for, make_base, seed_job

    base = make_base(tmp_path, monkeypatch)
    seed_job(base, fingerprint="fp")
    html = client_for(base).get("/jobs/fp/?done=score_restored").text
    assert "Back to how findajob first ranked it." in html


def test_lowered_row_past_scored_keeps_the_tag_but_not_the_button(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.job_page_seed import client_for, make_base

    base = make_base(tmp_path, monkeypatch)
    _lowered_seed(base, fingerprint="late", stage="briefing_ready")
    html = client_for(base).get("/jobs/late/").text
    assert _TAG in html
    assert "score-fine" not in html
