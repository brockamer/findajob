"""The job page at GET /jobs/{fingerprint}/ (#1400): header, steps, posting, details, notes."""

from __future__ import annotations

import json
import re
import socket
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from findajob import cost_rollups
from findajob.web import job_documents, job_story
from tests.job_page_seed import (
    add_note_version,
    add_stage,
    client_for,
    make_base,
    make_folder,
    seed_cost,
    seed_job,
)
from tests.plain_copy import assert_plain, visible_text


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fixed zone and fixed 'today', so "Mar 10" has no year."""
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.delenv("FINDAJOB_LEARNED_ADJUSTMENT", raising=False)
    monkeypatch.setattr(job_story, "today_local", lambda tz=None, now=None: date(2026, 3, 20))


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


def _page(base: Path, fp: str = "fp") -> str:
    r = client_for(base).get(f"/jobs/{fp}/")
    assert r.status_code == 200, r.text[:300]
    return r.text


# ── a job with no folder ───────────────────────────────────────────────────────


def test_job_with_no_folder_and_no_history(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_job(base)

    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("the page touched the folder or the network")

    monkeypatch.setattr(job_documents, "list_folder", boom)
    monkeypatch.setattr(socket.socket, "connect", boom)
    html = _page(base)
    text = visible_text(html)

    assert "Found Mar 10" in text
    assert "Ran shipping for two sites." in text
    assert "Coordinate weekly deliveries across two warehouses." in html
    assert "Open the posting" in text
    assert 'href="https://jobs.example.test/1"' in html
    assert "Strong match" in text
    assert "Lakeside Supply · Springfield · Hybrid" in text
    assert "New" in text
    assert "posted" not in text.lower()
    assert "8/10" not in text
    assert not re.search(r"\b8\b", text)
    assert_plain(html)


def test_unknown_fingerprint_is_404(base: Path) -> None:
    assert client_for(base).get("/jobs/nope/").status_code == 404


def test_no_trailing_slash_redirects(base: Path) -> None:
    seed_job(base)
    r = client_for(base).get("/jobs/fp", follow_redirects=False)
    assert r.status_code in (307, 308)
    assert r.headers["location"].endswith("/jobs/fp/")


def test_old_jd_page_still_works(base: Path) -> None:
    seed_job(base)
    r = client_for(base).get("/jobs/fp/jd")
    assert r.status_code == 200
    assert "Coordinate weekly deliveries" in r.text


def test_posting_is_read_in_a_details_and_copyable(base: Path) -> None:
    seed_job(base, raw_jd_text="Line one <b>bold</b>\nLine two")
    html = _page(base)
    assert re.search(r"<details[^>]*>\s*<summary>Read</summary>", html)
    assert '<pre class="posting"' in html
    assert "<b>bold</b>" not in html
    assert "&lt;b&gt;bold&lt;/b&gt;" in html
    assert "Copy — paste into Google Docs" in html
    assert "The posting" in html


def test_empty_posting_says_so(base: Path) -> None:
    seed_job(base, raw_jd_text="")
    html = _page(base)
    assert "No description saved for this job." in html
    assert '<pre class="posting"' not in html


def test_posting_sits_on_the_researched_step_when_there_is_one(base: Path) -> None:
    job_id = seed_job(base, stage="briefing_ready", stage_updated="2026-03-12 15:00:00")
    add_stage(base, job_id, "briefing_ready")
    html = _page(base)
    found_at = html.index("Found Mar 10")
    researched_at = html.index("Researched Mar 12")
    posting_at = html.index("The posting")
    assert found_at < researched_at < posting_at


def test_posting_sits_on_found_when_nothing_else_happened(base: Path) -> None:
    seed_job(base)
    html = _page(base)
    assert html.index("Found Mar 10") < html.index("The posting")
    assert "Researched" not in html


def test_current_step_is_marked(base: Path) -> None:
    job_id = seed_job(base, stage="briefing_ready", stage_updated="2026-03-12 15:00:00")
    add_stage(base, job_id, "briefing_ready")
    html = _page(base)
    assert html.count('aria-current="step"') == 1
    current = html.index('aria-current="step"')
    assert current < html.index("Researched Mar 12") + 200
    assert current > html.index("Found Mar 10")


def test_a_job_with_a_folder_gets_its_pill_and_step_from_the_briefing(base: Path) -> None:
    make_folder(
        base,
        "lakeside",
        {"Pat Doe Briefing - Lakeside Supply - Operations Coordinator - 20260310.md": "# Briefing\nText"},
    )
    seed_job(base, stage="scored", prep_folder_path=str(base / "companies" / "lakeside"))
    html = _page(base)
    text = visible_text(html)
    assert "Briefing ready" in text
    assert "Researched" in text
    assert_plain(html)


def test_a_missing_folder_does_not_break_the_page(base: Path) -> None:
    seed_job(base, prep_folder_path=str(base / "companies" / "gone"))
    assert "Found Mar 10" in visible_text(_page(base))


# ── dates ──────────────────────────────────────────────────────────────────────


def test_mixed_timestamp_formats_show_the_local_day(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    # ISO-T in jobs, space format in audit_log; both late/early UTC so the local day differs.
    job_id = seed_job(
        base,
        stage="briefing_ready",
        created_at="2026-03-11T05:00:00+00:00",
        stage_updated="2026-03-12 03:00:00",
    )
    add_stage(base, job_id, "briefing_ready", at="2026-03-12 03:00:00")
    text = visible_text(_page(base))
    assert "Found Mar 10" in text
    assert "Researched Mar 11" in text


# ── money ──────────────────────────────────────────────────────────────────────


def test_no_cost_anywhere_and_cost_rollups_not_called(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job_id = seed_job(base)
    seed_cost(base, job_id, 0.4321)

    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("per_job_breakdown was called")

    monkeypatch.setattr(cost_rollups, "per_job_breakdown", boom)
    html = _page(base)
    text = visible_text(html)
    assert "0.4321" not in html
    assert "$" not in text
    assert "Cost" not in text
    assert_plain(html)


def test_routes_jobs_does_not_import_cost_rollups() -> None:
    source = (Path(__file__).resolve().parent.parent / "src/findajob/web/routes/jobs.py").read_text()
    assert "cost_rollups" not in source


# ── details ────────────────────────────────────────────────────────────────────


def test_pay_is_shown_when_set(base: Path) -> None:
    seed_job(base, comp_estimate="$70,000 to $85,000")
    text = visible_text(_page(base))
    assert "Pay" in text
    assert "$70,000 to $85,000" in text


def test_pay_and_people_rows_are_left_out_when_empty(base: Path) -> None:
    seed_job(base)
    text = visible_text(_page(base))
    assert "Pay" not in text
    assert "People you know" not in text


def test_people_you_know(base: Path) -> None:
    seed_job(base, known_contacts="Sam Rivers, Alex Chen")
    text = visible_text(_page(base))
    assert "People you know" in text
    assert "Sam Rivers, Alex Chen" in text


def test_applied_here_before_no_then_yes(base: Path) -> None:
    seed_job(base, fingerprint="fp")
    text = visible_text(_page(base))
    assert re.search(r"Applied here before\s+No\b", text)

    seed_job(base, fingerprint="fp2", stage="applied", title="Warehouse Lead", company="Lakeside Supply")
    html = _page(base)
    text = visible_text(html)
    assert re.search(r"Applied here before\s+Yes", text)
    assert "Warehouse Lead: Applied" in text
    assert 'href="/jobs/fp2/"' in html
    assert_plain(html)


def test_found_on_shows_the_mapped_name(base: Path) -> None:
    seed_job(base, source="jobsapi_linkedin")
    text = visible_text(_page(base))
    assert re.search(r"Found on\s+LinkedIn", text)


# ── notes ──────────────────────────────────────────────────────────────────────


def test_notes_current_text_and_earlier_versions(base: Path) -> None:
    job_id = seed_job(base, user_notes="Call the hiring manager Friday.")
    add_note_version(base, job_id, "First thought.", "2026-03-11 10:00:00")
    add_note_version(base, job_id, "Second thought.", "2026-03-12 10:00:00")
    add_note_version(base, job_id, "Call the hiring manager Friday.", "2026-03-13 10:00:00")
    html = _page(base)
    text = visible_text(html)
    assert "Call the hiring manager Friday." in text
    assert re.search(r"<details[^>]*>\s*<summary>Earlier versions</summary>", html)
    assert text.index("Mar 12 Second thought.") < text.index("Mar 11 First thought.")
    # The newest saved version is the current text; it is not listed twice.
    assert text.count("Call the hiring manager Friday.") == 1
    assert_plain(html)


def test_no_notes(base: Path) -> None:
    seed_job(base)
    html = _page(base)
    assert "No notes yet." in html
    assert "Earlier versions" not in html


# ── outreach (synthetic) ───────────────────────────────────────────────────────


def test_synthetic_outreach_job(base: Path) -> None:
    job_id = seed_job(
        base,
        stage="applied",
        synthetic=1,
        url="speculative://Lakeside/0/1",
        title="[SPEC] Grant Writer",
        company="Northwind Analytics",
        source="web_speculative",
        ai_notes="They run a small grants team.",
        stage_updated="2026-03-12 15:00:00",
    )
    add_stage(base, job_id, "applied", at="2026-03-12 15:00:00")
    html = _page(base)
    text = visible_text(html)
    assert "Open the posting" not in text
    assert "[SPEC]" not in html
    assert "Grant Writer" in text
    assert "Outreach" in text
    assert "Outreach Mar 12" in text
    assert "They run a small grants team." in text
    assert_plain(html)


# ── closing step ───────────────────────────────────────────────────────────────


def test_passed_job_shows_the_users_reason(base: Path) -> None:
    job_id = seed_job(base, stage="rejected", reject_reason="Skills Mismatch", stage_updated="2026-03-14 09:00:00")
    add_stage(base, job_id, "rejected", at="2026-03-14 09:00:00")
    text = visible_text(_page(base))
    assert "You passed Mar 14" in text
    assert "Skills Mismatch" in text


def test_non_http_url_has_no_open_button(base: Path) -> None:
    seed_job(base, url="javascript:alert(1)")
    html = _page(base)
    assert "Open the posting" not in html


# ── what findajob learned ──────────────────────────────────────────────────────


def _evidence() -> str:
    return json.dumps(
        {
            "status": "would_lower",
            "role": {"n": 2},
            "company": {"n": 1},
            "neighbors": [
                {"kind": "reject", "title": "Dispatcher", "company": "Harbor Freight Co"},
                {"kind": "reject", "title": "Yard Clerk", "company": "Harbor Freight Co"},
                {"kind": "reject", "title": "Planner", "company": "Elm Street Foods"},
                {"kind": "reject", "title": "Fourth One", "company": "Extra Co"},
                {"kind": "advance", "title": "Not Shown", "company": "Nope Co"},
            ],
        }
    )


def test_learned_note_in_shadow_mode(base: Path) -> None:
    seed_job(base, shadow_evidence=_evidence())
    html = _page(base)
    text = visible_text(html)
    assert "Similar to 3 jobs you passed on." in text
    assert "<summary>Why?</summary>" in html
    assert "Dispatcher at Harbor Freight Co" in text
    assert "Planner at Elm Street Foods" in text
    assert "Fourth One" not in text
    assert "Not Shown" not in text
    assert_plain(html)


def test_learned_note_is_hidden_when_off(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "off")
    seed_job(base, shadow_evidence=_evidence())
    text = visible_text(_page(base))
    assert "Similar to" not in text
    assert "Why?" not in text


def test_one_job_is_singular(base: Path) -> None:
    ev = json.dumps({"status": "would_lower", "role": {"n": 1}, "company": {"n": 0}, "neighbors": []})
    seed_job(base, shadow_evidence=ev)
    text = visible_text(_page(base))
    assert "Similar to 1 job you passed on." in text
    assert "Why?" not in text


# ── documents on their steps (Task 6) ──────────────────────────────────────────

CO = "Lakeside Supply"
TITLE = "Operations Coordinator"
TS = "20260312"


def _n(kind: str, ext: str, ts: str = TS) -> str:
    return f"Pat Doe {kind} - {CO} - {TITLE} - {ts}.{ext}"


def _drafts_job(
    base: Path,
    *,
    stage: str = "materials_drafted",
    extra_files: dict[str, str] | None = None,
    **cols: object,
) -> str:
    files = {
        f"JD - {CO} - {TITLE}.md": "posting file text",
        _n("Briefing", "md"): "# Briefing\nText",
        _n("Briefing", "docx"): "x",
        _n("Resume", "md"): "## Summary\nClean resume.",
        _n("Resume", "docx"): "x",
        _n("Resume Changes", "md"): "Changed the summary.",
        _n("Cover", "md"): "Dear team.",
        _n("Cover", "docx"): "x",
        f"Pat Doe Outreach to Sam Rivers - {CO} - {TS}.txt": "Hello Sam.",
        _n("Critique", "md"): "Looks fine.",
        f"Review Checklist - {CO} - {TITLE}.md": "- check",
        **(extra_files or {}),
    }
    folder = make_folder(base, "lakeside", files)
    job_id = seed_job(
        base,
        stage=stage,
        prep_folder_path=str(folder),
        stage_updated="2026-03-12 15:00:00",
        **cols,
    )
    add_stage(base, job_id, "briefing_ready", at="2026-03-11 10:00:00")
    if stage != "briefing_ready":
        add_stage(base, job_id, stage, at="2026-03-12 15:00:00")
    return job_id


def test_drafts_variant_steps_and_documents(base: Path) -> None:
    _drafts_job(base)
    html = _page(base)
    text = visible_text(html)

    assert "Researched Mar 11" in text
    assert "Drafts written Mar 12" in text
    researched = text.index("Researched Mar 11")
    drafts = text.index("Drafts written Mar 12")
    assert researched < text.index("Briefing", researched) < drafts
    assert researched < text.index("The posting", researched) < drafts
    labels = [
        "Your resume",
        "What changed in your resume",
        "Cover letter",
        "Outreach notes for Sam Rivers",
        "Recruiter's critique",
        "Before you send",
    ]
    positions = [text.index(label, drafts) for label in labels]
    assert positions == sorted(positions)

    assert "?next=job" in html
    assert re.search(r'href="/materials/fp/[^"]*Resume%20-[^"]*\.md\?next=job"', html)
    assert text.count("Copy — paste into Google Docs") >= 7
    assert "Download" in text
    # The download targets the Word file, not the markdown.
    assert re.search(r"jobPage\.download\([^)]*Resume%20-[^)]*\.docx", html)
    # Edit form posts to the existing save route with a hidden next=job.
    assert re.search(r'hx-post="/materials/fp/files/[^"]*Resume%20-[^"]*\.md"', html)
    assert '<input type="hidden" name="next" value="job">' in html
    assert "Saving…" in text
    assert "UTC" not in text
    assert not re.search(r"\b\d+ ?(B|K|M|KB|MB)\b", text)
    assert ".md" not in text
    assert ".docx" not in text
    assert_plain(html)


def test_job_page_script_is_plain_and_first(base: Path) -> None:
    _drafts_job(base)
    html = _page(base)
    assert '<script src="/static/job_page.js"></script>' in html
    assert html.index("job_page.js") < html.index("Researched Mar 11")
    assert "cdn" not in html.lower()


def test_static_job_page_js_defines_helpers() -> None:
    js = (Path(__file__).resolve().parent.parent / "src/findajob/web/static/job_page.js").read_text()
    for name in ("copyUrl", "copyText", "download"):
        assert name in js
    assert "Copy didn't work." in js
    assert "Download didn't work." in js


def test_prep_in_progress_has_no_edit(base: Path) -> None:
    _drafts_job(base, stage="prep_in_progress")
    html = _page(base)
    text = visible_text(html)
    assert "Researching…" in text
    assert "hx-post" not in html
    assert not re.search(r"\bEdit\b", text)
    assert "Read" in text
    assert_plain(html)


def test_prep_in_progress_with_phase_b_says_writing_drafts(base: Path) -> None:
    job_id = _drafts_job(base, stage="prep_in_progress")
    from findajob import background_tasks

    conn = sqlite3.connect(base / "pipeline.db")
    background_tasks.record_start(conn, job_id=job_id, kind="prep_phase_b")
    conn.close()
    text = visible_text(_page(base))
    assert "Writing drafts…" in text
    assert not re.search(r"\bEdit\b", text)


def test_synthetic_speculative_briefing_reads_but_has_no_edit(base: Path) -> None:
    folder = make_folder(base, "spec", {"briefing.md": "# Briefing\nThey run a grants team."})
    job_id = seed_job(
        base,
        stage="applied",
        synthetic=1,
        url="speculative://Lakeside/0/1",
        title="[SPEC] Grant Writer",
        company="Northwind Analytics",
        source="web_speculative",
        stage_updated="2026-03-12 15:00:00",
        speculative_briefing_folder=str(folder),
    )
    add_stage(base, job_id, "applied", at="2026-03-12 15:00:00")
    html = _page(base)
    text = visible_text(html)
    assert "Briefing" in text
    assert "briefing.md?next=job" in html
    assert "hx-post" not in html
    assert not re.search(r"\bEdit\b", text)
    assert_plain(html)


MASTER = (
    "# Jane Candidate\n\n"
    "## Experience\n"
    "- Led the night shift through a site move without missing a delivery date.\n\n"
    "## Selected Quotes\n"
    "*(For interview prep, cover letters, and outreach — not for submitted resumes)*\n"
    '- "She turned a struggling night shift into the steadiest team in the building."\n\n'
    "## Skills\n"
    "- Scheduling, inventory control\n"
)
COPIED = "## Summary\nShe turned a struggling night shift into the steadiest team in the building.\n"


def _master(base: Path) -> None:
    (base / "candidate_context").mkdir(exist_ok=True)
    (base / "candidate_context" / "master_resume.md").write_text(MASTER, encoding="utf-8")


def test_marked_text_warning_for_a_marked_resume(base: Path) -> None:
    _master(base)
    _drafts_job(base, extra_files={_n("Resume", "md"): COPIED})
    html = _page(base)
    text = visible_text(html)
    assert 'role="alert"' in html
    assert "Remove marked text before you send this resume." in text
    assert "not for submitted resumes" in text
    assert "steadiest team in the building" in text
    assert "Pat Doe Resume" not in text
    assert "Your resume" in text
    assert_plain(html)


def test_no_marked_text_warning_for_a_clean_resume(base: Path) -> None:
    _master(base)
    _drafts_job(base)
    html = _page(base)
    assert "Remove marked text" not in html
    assert 'role="alert"' not in html.replace('id="htmx-error-toast" class="toast hidden" role="alert"', "")


def test_applied_with_a_snapshot_says_when_it_was_sent(base: Path) -> None:
    snap = _n("Resume", "applied-2026-03-12.md")
    snap = snap.replace(".applied-2026-03-12.md", "") + ".applied-2026-03-12.md"
    job_id = _drafts_job(base, stage="applied", extra_files={snap: "snapshot"})
    text = visible_text(_page(base))
    assert "Sent on Mar 12. Edits here don't change what they received." in text
    assert job_id


def test_earlier_versions_and_other_files(base: Path) -> None:
    _drafts_job(
        base,
        extra_files={
            _n("Resume", "md", "20260301"): "old resume",
            _n("Resume", "docx", "20260301"): "x",
            "notes from call.pdf": "x",
            "call notes.txt": "typed notes",
            ".failed_prep": "boom",
            "NOT_SELECTED_x_2026-03-01.txt": "gone",
        },
    )
    # Make the 0301 resume older than the 0312 one.
    import os

    folder = base / "companies" / "lakeside"
    for p in folder.glob("*20260301*"):
        os.utime(p, (100, 100))
    html = _page(base)
    text = visible_text(html)
    assert re.search(r"<details[^>]*>\s*<summary>Earlier versions</summary>", html)
    assert "20260301.md?next=job" in html or "20260301.md" in html
    assert "Other files" in text
    assert "notes from call.pdf" in text
    assert "call notes.txt" in text
    assert re.search(r'href="/materials/fp/call%20notes\.txt\?next=job"', html)
    assert "notes from call.pdf?next=job" not in html
    assert "failed_prep" not in html
    assert "NOT_SELECTED" not in html
    other = html[html.index("Other files") :]
    assert "hx-post" not in other


def test_no_other_files_section_when_none(base: Path) -> None:
    _drafts_job(base)
    assert "Other files" not in _page(base)


def test_empty_folder_says_no_documents_yet(base: Path) -> None:
    folder = make_folder(base, "empty", {".failed_prep": "x"})
    seed_job(base, stage="scored", prep_folder_path=str(folder))
    text = visible_text(_page(base))
    assert "No documents yet." in text


def test_a_job_with_no_folder_has_no_documents_notice(base: Path) -> None:
    seed_job(base)
    assert "No documents yet." not in _page(base)


def test_posting_from_the_database_wins_over_the_jd_file(base: Path) -> None:
    _drafts_job(base, raw_jd_text="Database posting text.")
    html = _page(base)
    text = visible_text(html)
    assert text.count("The posting") == 1
    assert "Database posting text." in html
    assert "posting file text" not in html
    assert re.search(r"jobPage\.download\([^)]*JD%20-[^)]*\.md", html)


def test_empty_database_posting_reads_the_jd_file(base: Path) -> None:
    _drafts_job(base, raw_jd_text="")
    html = _page(base)
    text = visible_text(html)
    assert text.count("The posting") == 1
    assert "No description saved for this job." not in text
    assert re.search(r'href="/materials/fp/JD%20-[^"]*\.md\?next=job"', html)


def test_notes_heading_and_copy_label(base: Path) -> None:
    seed_job(base)
    text = visible_text(_page(base))
    assert "Your notes" in text
    assert "Copy — paste into Google Docs" in text
