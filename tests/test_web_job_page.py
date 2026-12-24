"""The job page at GET /jobs/{fingerprint}/ (#1400): header, steps, posting, details, notes."""

from __future__ import annotations

import json
import re
import socket
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from findajob import actions, cost_rollups
from findajob.web import job_actions, job_documents, job_story
from findajob.web.routes import jobs as jobs_route
from tests.job_page_seed import (
    add_note_version,
    add_posting_check,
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

    client = client_for(base)
    monkeypatch.setattr(job_documents, "list_folder", boom)
    monkeypatch.setattr(jobs_route, "_resolve_folder_with_speculative_fallback", boom)
    monkeypatch.setattr(jobs_route, "_marked_content_warnings", boom)
    monkeypatch.setattr(Path, "iterdir", boom)
    monkeypatch.setattr(socket.socket, "connect", boom)
    r = client.get("/jobs/fp/")
    assert r.status_code == 200, r.text[:300]
    html = r.text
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


@pytest.mark.parametrize(
    "raw",
    [
        "[ERROR fetching JD: URL not allowed]",
        "[No description available]",
        "[LinkedIn JD unavailable \u2014 no api_id or get request failed]",
    ],
)
def test_a_fetch_placeholder_reads_as_no_posting(base: Path, raw: str) -> None:
    seed_job(base, raw_jd_text=raw)
    html = _page(base)
    assert "No description saved for this job." in html
    assert (
        "ERROR fetching" not in html
        and "[No description available]" not in html
        and "LinkedIn JD unavailable" not in html
    )
    assert '<pre class="posting"' not in html
    assert "Copy \u2014 paste into Google Docs" not in html


def test_a_placeholder_posting_falls_back_to_the_jd_file(base: Path) -> None:
    _drafts_job(base, raw_jd_text="[ERROR fetching JD: URL not allowed]")
    html = _page(base)
    assert "ERROR fetching" not in html
    assert re.search(r'href="/materials/fp/JD%20-[^"]*\.md\?next=job"', html)


def test_the_posting_keeps_its_copy_id(base: Path) -> None:
    seed_job(base, raw_jd_text="Line one\nLine two")
    assert '<pre class="posting" id="posting-text">Line one\nLine two</pre>' in _page(base)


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


def test_earlier_versions_drop_consecutive_identical_texts(base: Path) -> None:
    job_id = seed_job(base, user_notes="Current text.")
    add_note_version(base, job_id, "Same thought.", "2026-03-11 10:00:00")
    add_note_version(base, job_id, "Same thought.", "2026-03-12 10:00:00")
    add_note_version(base, job_id, "Other thought.", "2026-03-13 10:00:00")
    add_note_version(base, job_id, "Same thought.", "2026-03-14 10:00:00")
    add_note_version(base, job_id, "Current text.", "2026-03-15 10:00:00")
    text = visible_text(_page(base))
    # The two saves in a row with the same text show once; the same text again later still shows.
    assert text.count("Same thought.") == 2
    assert text.count("Other thought.") == 1
    assert "Mar 12 Same thought." in text and "Mar 11 Same thought." not in text


def test_downloads_fetch_the_source_bytes_not_the_rendered_page(base: Path) -> None:
    # A Markdown-only document (no .docx) and the posting file download as their source,
    # so the Download URL carries ?raw=1 (file_serve applies it to .md/.txt only).
    _drafts_job(base)
    html = _page(base)
    assert re.search(r'jobPage\.download\("/materials/fp/[^"]*Resume%20Changes%20-[^"]*\.md\?raw=1"', html)
    assert re.search(r'jobPage\.download\("/materials/fp/JD%20-[^"]*\.md\?raw=1"', html)
    assert not re.search(r'jobPage\.download\("[^"]*\.md"', html)


def test_repeated_saves_of_the_current_text_are_not_earlier_versions(base: Path) -> None:
    job_id = seed_job(base, user_notes="Current text.")
    add_note_version(base, job_id, "Old thought.", "2026-03-11 10:00:00")
    add_note_version(base, job_id, "Current text.", "2026-03-12 10:00:00")
    add_note_version(base, job_id, "Current text.", "2026-03-13 10:00:00")
    text = visible_text(_page(base))
    assert text.count("Current text.") == 1
    assert "Mar 11 Old thought." in text


def test_no_notes(base: Path) -> None:
    seed_job(base)
    html = _page(base)
    # No notes: the form is empty (the form itself is tested in test_web_job_page_notes.py).
    assert re.search(r'<textarea[^>]*name="notes"[^>]*>\s*</textarea>', html)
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


def test_learned_note_in_on_mode(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "on")
    seed_job(base, shadow_evidence=_evidence())
    assert "Similar to 3 jobs you passed on." in visible_text(_page(base))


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


# ── interview prep pack and Listen (Task 7) ────────────────────────────────────

CARDS = [
    {"front": "Why this role?", "back": "It fits my work.", "tags": ["fit"]},
    {"front": "Biggest win?", "back": "Cut delivery time.", "tags": ["wins"]},
]
MP3 = "interview_prep_podcast_brief.mp3"


@pytest.fixture(autouse=True)
def _no_gemini_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)


def _pack_files(*, notes: bool = True, study: bool = True, cards: bool = True) -> dict[str, str]:
    files = {
        f"JD - {CO} - {TITLE}.md": "posting file text",
        _n("Briefing", "md"): "# Briefing\nText",
    }
    if notes:
        files[_n("Interview Prep", "md")] = "# Notes\nAsk about deliveries."
    if study:
        files[_n("Study Guide", "md")] = "# Guide\nKey themes."
    if cards:
        files[_n("Flashcards", "apkg")] = "x"
        files[_n("Flashcards", "csv")] = "q,a"
        files[_n("Flashcards", "json")] = json.dumps(CARDS)
    return files


def _interview_job(base: Path, files: dict[str, str] | None = None, stage: str = "interview") -> str:
    folder = make_folder(base, "lakeside", _pack_files() if files is None else files)
    job_id = seed_job(base, stage=stage, prep_folder_path=str(folder), stage_updated="2026-03-15 15:00:00")
    add_stage(base, job_id, "briefing_ready", at="2026-03-11 10:00:00")
    add_stage(base, job_id, "interview", at="2026-03-15 15:00:00")
    return job_id


def test_interviewing_pack_with_listen(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    _interview_job(base)
    (base / "companies" / "lakeside" / MP3).write_bytes(b"ID3")
    html = _page(base)
    text = visible_text(html)

    assert 'id="interview"' in html
    assert 'id="listen"' in html
    interview = text.index("Interviewing Mar 15")
    positions = [text.index(w, interview) for w in ("Interview notes", "Study guide", "Flashcards", "Listen")]
    assert positions == sorted(positions)
    for label in ("Interview notes", "Study guide", "Flashcards"):
        assert text.count(label) == 1, label
    # generate forms: plain POST with a hidden next=job
    for action in ("/materials/fp/study-guide", "/materials/fp/flashcards", "/materials/fp/podcast/brief"):
        assert re.search(
            rf'<form method="post" action="{re.escape(action)}"[^>]*>\s*<input type="hidden" name="next" value="job">',
            html,
        ), action
    assert "Write it again" in text
    assert "Make them again" in text
    assert "Make it again" in text  # the brief episode exists
    assert "Make this episode" in text  # the others do not
    assert "Write the study guide" not in text
    assert "Make flashcards" not in text
    # the flashcard viewer
    assert "Study here" in text
    for word in ("Question", "Answer", "Shuffle", "Full screen", "Back", "Next", "All topics"):
        assert word in text, word
    assert "flashcardViewer(" in html
    assert "Why this role?" in html
    # Listen: audio and a download; one row per format
    assert re.search(r'<audio controls preload="metadata"[^>]*src="/materials/fp/' + MP3, html)
    assert "Deep Dive" in text and "The Brief" in text and "Q&A Drill" in text
    assert "Download" in text
    assert not re.search(r"\bmin\b|minute|~\d", text)
    assert not re.search(r"MB|KB|UTC", text)
    assert_plain(html)


def test_pack_is_in_place_of_the_generic_document_list(base: Path) -> None:
    _interview_job(base)
    text = visible_text(_page(base))
    for label in ("Interview notes", "Study guide", "Flashcards", "Briefing"):
        assert text.count(label) == 1, label


def test_pack_without_key_has_no_generate_podcast_and_no_listen(base: Path) -> None:
    _interview_job(base)
    html = _page(base)
    assert "Listen" not in visible_text(html)
    assert 'id="listen"' not in html
    assert "/podcast/" not in html
    assert "<audio" not in html


def test_pack_with_an_unusable_key_has_no_generate_podcast_and_no_listen(
    base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k k")
    _interview_job(base)
    html = _page(base)
    assert 'id="listen"' not in html
    assert "/podcast/" not in html


def test_generating_labels_replace_the_forms(base: Path) -> None:
    job_id = _interview_job(base)
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(
            "INSERT INTO background_tasks (kind, job_id, status) VALUES ('study_guide', ?, 'running')", (job_id,)
        )
        conn.execute(
            "INSERT INTO background_tasks (kind, job_id, status) VALUES ('interview_prep', ?, 'running')",
            (job_id,),
        )
        conn.commit()
    finally:
        conn.close()
    html = _page(base)
    text = visible_text(html)
    assert "findajob is writing your interview notes." in text
    assert "Being made…" in text
    assert "/materials/fp/study-guide" not in html
    assert "/materials/fp/flashcards" in html
    assert '<span class="muted">Being made…</span>' in html


def test_podcast_being_made_replaces_its_forms(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    job_id = _interview_job(base)
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute("INSERT INTO background_tasks (kind, job_id, status) VALUES ('podcast', ?, 'running')", (job_id,))
        conn.commit()
    finally:
        conn.close()
    html = _page(base)
    assert "/materials/fp/podcast/" not in html
    assert html.count('<span class="muted">Being made…</span>') == 5


def test_first_time_labels_when_nothing_exists(base: Path) -> None:
    _interview_job(base, _pack_files(study=False, cards=False))
    text = visible_text(_page(base))
    assert "Write the study guide" in text
    assert "Make flashcards" in text
    assert "Study here" not in text
    assert text.count("Study guide") == 1
    assert text.count("Flashcards") == 1


def test_no_forms_when_the_job_is_past_interviewing(base: Path) -> None:
    _interview_job(base, stage="offer")
    html = _page(base)
    assert "/materials/fp/study-guide" not in html
    assert "/materials/fp/flashcards" not in html


@pytest.mark.parametrize(
    ("code", "sentence"),
    [
        ("already_generating", "This is already being made. Give it a minute."),
        ("spend_ceiling", "Your monthly budget is used up."),
        ("generation_failed", "That didn't work. Try again later."),
        ("posting_missing", "This needs the job description, and the saved one is missing or too short."),
        (
            "missing_artifacts",
            "Your briefing and interview notes need to be ready first. If the notes are still being written, "
            "try again in a minute.",
        ),
    ],
)
@pytest.mark.parametrize("param", ["study_materials_error", "podcast_error"])
def test_each_fixed_code_renders_its_sentence(
    base: Path, monkeypatch: pytest.MonkeyPatch, param: str, code: str, sentence: str
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    _interview_job(base)
    r = client_for(base).get(f"/jobs/fp/?{param}={code}")
    assert r.status_code == 200
    assert sentence in visible_text(r.text)
    assert_plain(r.text)


def _spending_buttons(html: str) -> list[str]:
    return re.findall(r'<a class="btn[^"]*" href="/spending/"[^>]*>([^<]*)</a>', html)


@pytest.mark.parametrize("param", ["action_error", "study_materials_error", "podcast_error"])
def test_the_budget_used_up_notice_has_a_see_spending_button(
    base: Path, monkeypatch: pytest.MonkeyPatch, param: str
) -> None:
    """The notice keeps its shipped words and gains one button to Spending, wherever the page shows it (#1406)."""
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    _interview_job(base)
    r = client_for(base).get(f"/jobs/fp/?{param}=spend_ceiling")
    assert r.status_code == 200
    assert "Your monthly budget is used up." in visible_text(r.text)
    assert _spending_buttons(r.text) == ["See spending"]
    assert_plain(r.text)


@pytest.mark.parametrize("param", ["action_error", "study_materials_error", "podcast_error"])
def test_other_notices_have_no_see_spending_button(base: Path, monkeypatch: pytest.MonkeyPatch, param: str) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    _interview_job(base)
    code = "prep_running" if param == "action_error" else "generation_failed"
    r = client_for(base).get(f"/jobs/fp/?{param}={code}")
    assert r.status_code == 200
    assert _spending_buttons(r.text) == []
    # The top bar's Setup menu still links to Spending, as a menu item rather than a button.
    assert '<a href="/spending/">Spending</a>' in r.text


def test_podcasts_unavailable_renders_its_sentence_without_a_key(base: Path) -> None:
    _interview_job(base)
    r = client_for(base).get("/jobs/fp/?podcast_error=podcasts_unavailable")
    assert "Listening isn't available right now." in visible_text(r.text)
    assert "Make this episode" not in r.text


@pytest.mark.parametrize("param", ["study_materials_error", "podcast_error"])
def test_unknown_error_values_are_never_echoed(base: Path, monkeypatch: pytest.MonkeyPatch, param: str) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    _interview_job(base)
    for value in ("<b>zzz</b>", "zzz", "free_paused_zzz"):
        r = client_for(base).get(f"/jobs/fp/?{param}={value}")
        assert r.status_code == 200
        assert "zzz" not in r.text
        assert 'role="alert"' not in r.text.split('id="interview"', 1)[1].split("</ol>", 1)[0]


def test_free_mode_notice_shows_only_while_it_is_on(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from findajob.web.routes import materials

    _interview_job(base)
    url = "/jobs/fp/?study_materials_error=free_mode_refused"
    monkeypatch.setattr(materials, "launch_refusal", lambda kind, **k: "The free limit is used up for today.")
    assert "The free limit is used up for today." in visible_text(client_for(base).get(url).text)
    monkeypatch.setattr(materials, "launch_refusal", lambda kind, **k: None)
    assert "free limit" not in visible_text(client_for(base).get(url).text)


def test_free_paused_reason_renders_its_sentence(base: Path) -> None:
    from findajob.llm import free_mode
    from findajob.llm.openrouter import FreeModelsPaused

    _interview_job(base)
    sentence = free_mode.message_for(FreeModelsPaused(reason="daily_cap", role=""))
    r = client_for(base).get("/jobs/fp/?study_materials_error=free_paused_daily_cap")
    assert sentence in visible_text(r.text)


def test_post_with_next_job_lands_on_the_job_page(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _interview_job(base, _pack_files(notes=False))
    client = client_for(base)
    r = client.post("/materials/fp/study-guide", data={"next": "job"})
    assert r.history, "expected a redirect"
    assert str(r.url).endswith("/jobs/fp/?study_materials_error=missing_artifacts#interview")
    assert r.status_code == 200
    assert "Your briefing and interview notes need to be ready first." in visible_text(r.text)


def test_listen_needs_a_key_or_an_episode(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _interview_job(base)
    assert "Listen" not in visible_text(_page(base))
    (base / "companies" / "lakeside" / MP3).write_bytes(b"ID3")
    html = _page(base)
    assert "Listen" in visible_text(html)
    assert "<audio" in html
    assert "Make this episode" not in html and "Make it again" not in html


def _current_title(html: str) -> str:
    m = re.search(r'aria-current="step">\s*<h2>(.*?)</h2>', html, re.S)
    assert m, "no current step"
    return m.group(1).strip()


def test_listen_sits_on_the_current_step(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    # A drafts job with an episode: the current step is "Drafts written".
    _drafts_job(base)
    (base / "companies" / "lakeside" / MP3).write_bytes(b"ID3")
    html = _page(base)
    text = visible_text(html)
    assert html.count('id="listen"') == 1
    assert text.index("Drafts written") < text.index("Listen")
    assert "<audio" in html


def test_briefing_only_job_with_a_key_has_no_generate_form(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    _drafts_job(base)  # a briefing, no interview notes: the episode cannot be made
    html = _page(base)
    assert "Make this episode" not in html and "Make it again" not in html
    assert "/podcast/" not in html
    assert 'id="listen"' not in html


def test_interviewing_job_with_notes_has_the_generate_form(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    _interview_job(base)
    html = _page(base)
    assert html.count('id="listen"') == 1
    assert "Make this episode" in visible_text(html)
    assert "/materials/fp/podcast/brief" in html


def test_existing_episode_shows_without_notes_but_cannot_be_remade(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    _drafts_job(base)
    (base / "companies" / "lakeside" / MP3).write_bytes(b"ID3")
    html = _page(base)
    assert "<audio" in html
    assert "Make this episode" not in html and "Make it again" not in html


def test_speculative_only_folder_has_no_generate_form(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    files = {"briefing.md": "# Briefing\nThey run a grants team.", _n("Interview Prep", "md"): "x"}
    folder = make_folder(base, "spec", files)
    job_id = seed_job(
        base,
        stage="applied",
        synthetic=1,
        url="speculative://Lakeside/0/1",
        title="[SPEC] Grant Writer",
        source="web_speculative",
        stage_updated="2026-03-12 15:00:00",
        speculative_briefing_folder=str(folder),
    )
    add_stage(base, job_id, "applied", at="2026-03-12 15:00:00")
    html = _page(base)
    assert "Make this episode" not in html and "Make it again" not in html
    assert "/podcast/" not in html


def test_podcast_error_notice_shows_without_any_possible_episode(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _drafts_job(base)
    r = client_for(base).get("/jobs/fp/?podcast_error=podcasts_unavailable")
    assert "Listening isn't available right now." in visible_text(r.text)


def test_current_step_is_the_stage_step_for_an_unapplied_interview(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    job_id = _interview_job(base, stage="applied")
    add_stage(base, job_id, "applied", at="2026-03-16 10:00:00")
    html = _page(base)
    assert "Interviewing" in visible_text(html)  # the pack is kept
    assert _current_title(html).startswith("Applied")
    # Listen follows the current step, so it sits before the Interviewing step.
    assert html.index("Applied Mar") < html.index('id="listen"') < html.index("Interviewing")


def test_current_step_is_researched_while_drafts_are_redone(base: Path) -> None:
    job_id = _drafts_job(base, stage="prep_in_progress")
    add_stage(base, job_id, "prep_in_progress", at="2026-03-13 10:00:00")
    html = _page(base)
    assert "Drafts written" in visible_text(html)  # the old drafts are still on disk
    assert _current_title(html).startswith("Researched")


def test_flashcard_full_screen_control_has_a_close_name_only_when_full_screen(
    base: Path,
) -> None:
    _interview_job(base)
    html = _page(base)
    assert re.search(r'<span x-show="!isFullscreen">Full screen</span>', html)
    close = (
        '<span x-show="isFullscreen" x-cloak><span aria-hidden="true">×</span><span class="sr-only">Close</span></span>'
    )
    assert close in html


def test_listen_on_the_closing_step_of_a_closed_job(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _drafts_job(base, stage="rejected", reject_reason="Not for me")
    (base / "companies" / "lakeside" / MP3).write_bytes(b"ID3")
    html = _page(base)
    text = visible_text(html)
    assert html.count('id="listen"') == 1
    assert text.index("You passed") < text.index("Listen")
    assert "<audio" in html


def test_no_listen_on_a_found_only_job(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    folder = make_folder(base, "lakeside", {f"JD - {CO} - {TITLE}.md": "x"})
    seed_job(base, stage="scored", prep_folder_path=str(folder))
    html = _page(base)
    assert "Listen" not in visible_text(html)
    assert 'id="listen"' not in html


def test_no_listen_for_a_job_with_no_folder(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    seed_job(base, stage="materials_drafted")
    assert "Listen" not in visible_text(_page(base))


def test_earlier_versions_carry_their_saved_day(base: Path) -> None:
    import os

    _drafts_job(base, extra_files={_n("Resume", "md", "20260301"): "old resume"})
    folder = base / "companies" / "lakeside"
    # 2026-03-01 12:00 UTC
    os.utime(folder / _n("Resume", "md", "20260301"), (1772366400, 1772366400))
    html = _page(base)
    assert re.search(r"Mar 1\s*·\s*<a[^>]*>Read</a>", html) or "Mar 1 · " in visible_text(html)


def test_a_stored_low_fit_score_reads_as_not_a_good_fit(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Q11 (#1401): the stored words are never rewritten, but the page shows the current label."""
    from findajob import config_loader

    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", base / "config" / "no_such_reject_reasons.yaml")
    job_id = seed_job(base, stage="rejected", reject_reason="Low Fit Score")
    add_stage(base, job_id, "rejected", old="scored")
    text = visible_text(_page(base))
    assert "Not a good fit" in text
    assert "Low Fit" not in text
    assert _q(base, "SELECT reject_reason FROM jobs WHERE fingerprint='fp'") == "Low Fit Score"


def test_a_job_triage_closed_by_itself_reads_set_aside(base: Path) -> None:
    job_id = seed_job(base, stage="rejected", reject_reason="Missing company")
    add_stage(base, job_id, "rejected", old="enriched")
    text = visible_text(_page(base))
    assert "findajob set this one aside" in text
    assert "You passed" not in text


def test_a_job_triage_closed_by_itself_shows_no_reason(base: Path) -> None:
    """Triage stores a reason on the jobs it closes itself ("Other"); the page does not show it."""
    job_id = seed_job(base, stage="rejected", reject_reason="Missing company")
    add_stage(base, job_id, "rejected", old="enriched")
    text = visible_text(_page(base))
    assert "findajob set this one aside" in text
    assert "Missing company" not in text


def test_a_job_the_user_passed_on_shows_the_reason_they_gave(base: Path) -> None:
    job_id = seed_job(base, stage="rejected", reject_reason="Missing company")
    add_stage(base, job_id, "rejected", old="scored")
    text = visible_text(_page(base))
    assert "You passed" in text
    assert "Missing company" in text


def test_a_job_the_user_passed_on_reads_you_passed(base: Path) -> None:
    job_id = seed_job(base, stage="rejected", reject_reason="Other")
    add_stage(base, job_id, "rejected", old="scored")
    text = visible_text(_page(base))
    assert "You passed" in text
    assert "set this one aside" not in text


def _q(base: Path, sql: str) -> object:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        return conn.execute(sql).fetchone()[0]
    finally:
        conn.close()


def test_briefing_ready_with_a_running_phase_b_offers_no_decision(base: Path) -> None:
    """The page's action panel is filtered by the same running-prep rule the routes enforce."""
    job_id = _drafts_job(base, stage="briefing_ready")
    from findajob import background_tasks

    conn = sqlite3.connect(base / "pipeline.db")
    background_tasks.record_start(conn, job_id=job_id, kind="prep_phase_b")
    conn.close()

    text = visible_text(_page(base))

    for label in ("I applied", "Later", "Pass", "Write my application", "Finish my drafts"):
        assert label not in text


def test_briefing_ready_without_a_running_task_offers_the_decision(base: Path) -> None:
    _drafts_job(base, stage="briefing_ready")

    text = visible_text(_page(base))

    for label in ("I applied", "Later", "Pass", "Write my application"):
        assert label in text


# ── the Hide sheet macro (#1402, Task 4) ───────────────────────────────────────

_HIDE_SHEET_MARKUP = (
    '<dialog class="sheet" id="hide-like-this" aria-labelledby="hide-like-this-title">\n'
    '    <div class="sheet-head">\n'
    '      <h2 id="hide-like-this-title">Hide jobs like this…</h2>\n'
    '      <form method="dialog"><button class="btn ghost sm" type="submit">Close</button></form>\n'
    "    </div>\n"
    '    <div class="sheet-body">\n'
    "\n"
    '<form method="post" action="/jobs/fp/hide-like-this?from=jobs">\n'
    '  <p><button id="hide-title" class="btn primary" type="submit" name="choice" value="title">'
    "Hide titles like 'operations coordinator'</button></p>\n"
    '  <details><summary>Advanced</summary><textarea name="pattern" rows="2" spellcheck="false" '
    'aria-labelledby="hide-title">\\boperations[\\s/&amp;,-]+coordinator\\b</textarea></details>\n'
    "</form>\n"
    "\n"
    '<form method="post" action="/jobs/fp/hide-like-this?from=jobs">\n'
    '  <p class="label"><label for="hide-sentence">Describe what to avoid</label></p>\n'
    '  <p><textarea id="hide-sentence" name="sentence" rows="3"></textarea></p>\n'
    '  <p><button id="hide-describe" class="btn" type="submit" name="choice" value="describe">'
    "Describe what to avoid</button></p>\n"
    "</form>\n"
    "</div>\n"
    "  </dialog>"
)


def test_hide_sheet_markup_on_the_job_page_is_pinned(base: Path) -> None:
    """Pins the exact <dialog id="hide-like-this"> markup of a scored job's page, so the
    macro refactor changes nothing a user or a script can see. No return path: the job page
    sends the user back to the job page."""
    seed_job(base, stage="scored")
    html = _page(base)

    found = re.search(r'<dialog class="sheet" id="hide-like-this".*?</dialog>', html, re.S)
    assert found is not None
    assert found.group(0) == _HIDE_SHEET_MARKUP
    assert 'name="next"' not in found.group(0)
    assert 'type="hidden"' not in found.group(0)


def test_hide_sheet_macro_renders_return_fields_in_both_forms_escaped(base: Path) -> None:
    env = client_for(base).app.state.templates.env
    tmpl = env.from_string(
        '{% from "jobs/_hide_sheet.html" import hide_sheet %}'
        "{{ hide_sheet(fp, labels, phrase, pattern, return_fields=fields) }}"
    )
    html = tmpl.render(
        fp="s9",
        labels=job_actions,
        phrase="operations coordinator",
        pattern=r"\boperations\s+coordinator\b",
        fields=[("next", "decide"), ("n", "0"), ("skip", "aa11"), ("skip", '"><x')],
    )

    forms = re.findall(r"<form method=\"post\".*?</form>", html, re.S)
    assert len(forms) == 2
    for form in forms:
        assert 'action="/jobs/s9/hide-like-this"' in form
        assert '<input type="hidden" name="next" value="decide">' in form
        assert '<input type="hidden" name="n" value="0">' in form
        assert '<input type="hidden" name="skip" value="aa11">' in form
        assert '<input type="hidden" name="skip" value="&#34;&gt;&lt;x">' in form
        assert '"><x' not in form
        assert "<x" not in form
    assert 'id="hide-like-this"' in html


# ── redo the prep pack (#1406) ─────────────────────────────────────────────────

_REDO_FORM = re.compile(r'<form[^>]*method="post"[^>]*action="/jobs/fp/interview\?from=jobs"[^>]*>')


def _seed_interview_prep_task(base: Path, job_id: str, status: str) -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute(
            "INSERT INTO background_tasks (kind, job_id, status) VALUES ('interview_prep', ?, ?)", (job_id, status)
        )
        conn.commit()
    finally:
        conn.close()


def test_redo_the_prep_pack_sheet_posts_to_the_interview_route(base: Path) -> None:
    _interview_job(base)
    html = _page(base)
    text = visible_text(html)

    assert text.count("Redo the prep pack") == 2  # the button and the sheet's title (which adds "?")
    assert re.search(r'<button[^>]*data-sheet="redo-prep-pack"[^>]*>\s*Redo the prep pack\s*</button>', html)
    sheet = re.search(r'<dialog class="sheet" id="redo-prep-pack".*?</dialog>', html, re.S)
    assert sheet is not None
    sheet_html = sheet.group(0)
    assert "Redo the prep pack?" in visible_text(sheet_html)
    assert "findajob writes your interview notes again from what it knows now." in visible_text(sheet_html)
    assert _REDO_FORM.search(sheet_html)
    assert re.search(r"<button[^>]*type=\"submit\"[^>]*>\s*Redo it\s*</button>", sheet_html)
    assert "Cancel" in visible_text(sheet_html)
    assert_plain(html)


def test_redo_the_prep_pack_is_in_the_interviewing_step(base: Path) -> None:
    _interview_job(base)
    html = _page(base)
    step = html.index('id="interview"')
    assert html.index('data-sheet="redo-prep-pack"') > step
    assert html.count('id="redo-prep-pack"') == 1


@pytest.mark.parametrize("stage", ["offer", "applied"])
def test_no_redo_button_past_or_before_interviewing(base: Path, stage: str) -> None:
    _interview_job(base, stage=stage)
    html = _page(base)
    assert "Redo the prep pack" not in visible_text(html)
    assert "redo-prep-pack" not in html  # "Interview scheduled" may post to the same route; the sheet is what is absent


def test_no_redo_button_while_the_notes_are_being_written(base: Path) -> None:
    job_id = _interview_job(base)
    _seed_interview_prep_task(base, job_id, "running")
    html = _page(base)
    text = visible_text(html)
    assert "findajob is writing your interview notes." in text
    assert "Redo the prep pack" not in text
    assert "redo-prep-pack" not in html
    assert not _REDO_FORM.search(html)


def test_redo_button_returns_when_the_notes_run_has_finished(base: Path) -> None:
    job_id = _interview_job(base)
    _seed_interview_prep_task(base, job_id, "succeeded")
    html = _page(base)
    text = visible_text(html)
    assert "findajob is writing your interview notes." not in text
    assert "Redo the prep pack" in text
    assert _REDO_FORM.search(html)


# ── the cover letter's voice flag (#1478) ──────────────────────────────────────

_FLAG_INTRO = "Some sentences in this cover letter may still sound machine-written."


def _flagged_job(base: Path, letter: str, lines: list[str]) -> None:
    stem = Path(_n("Cover", "md")).stem
    _drafts_job(
        base,
        extra_files={
            _n("Cover", "md"): letter,
            f".{stem}.voice.json": json.dumps({"lines": lines}),
        },
    )


def test_the_cover_letter_flag_lists_the_lines_under_the_document(base: Path) -> None:
    _flagged_job(base, "The audit wasn't a formality. It was the whole job. Thanks.", ["The audit wasn't a formality."])
    html = _page(base)
    text = visible_text(html)
    cover = text.index("Cover letter")
    assert text.index(_FLAG_INTRO) > cover
    assert "Read it out loud before you send it, and rewrite any line you wouldn't say yourself." in text
    assert "These are the lines to look at:" in text
    assert text.index("The audit wasn't a formality.", text.index("These are the lines to look at:")) > cover
    # The flag file is never listed as a document of its own.
    assert "voice.json" not in text
    assert_plain(html)


def test_a_line_the_user_rewrote_drops_out_and_with_none_left_the_flag_is_gone(base: Path) -> None:
    _flagged_job(base, "The audit took a month. Thanks.", ["The audit wasn't a formality."])
    text = visible_text(_page(base))
    assert _FLAG_INTRO not in text


def test_no_flag_file_means_no_flag(base: Path) -> None:
    _drafts_job(base)
    assert _FLAG_INTRO not in visible_text(_page(base))


# ── whether the posting is still open (#1485) ─────────────────────────────────

_CLOSED = "This posting has closed."
_SINCE = "The posting has closed since you applied."
_POSTING_LINES = (
    _CLOSED,
    _SINCE,
    "Still open. Checked today.",
    "Still open. Checked yesterday.",
    "Still open. Checked 2 days ago.",
)
_GONE = {"seen": "2026-03-10 08:00:00", "missed": "2026-03-11 08:00:00", "closed": "2026-03-12 08:00:00"}


def _posting_lines(html: str) -> list[str]:
    """Each posting sentence on the page, once per time it shows."""
    text = visible_text(html)
    assert "May be closed" not in text
    return [line for line in _POSTING_LINES for _ in range(text.count(line))]


@pytest.mark.parametrize(
    ("cols", "check", "expected"),
    [
        ({}, _GONE, [_CLOSED]),
        ({"stage": "waitlisted"}, _GONE, [_CLOSED]),
        ({}, {"seen": "2026-03-20 08:00:00"}, ["Still open. Checked today."]),
        ({}, {"seen": "2026-03-19 08:00:00"}, ["Still open. Checked yesterday."]),
        ({}, {"seen": "2026-03-18 08:00:00"}, ["Still open. Checked 2 days ago."]),
        ({}, {"seen": "2026-03-17 08:00:00"}, []),
        ({}, {"seen": "2026-03-19 08:00:00", "missed": "2026-03-20 08:00:00"}, []),
        ({"stage": "rejected"}, _GONE, []),
        ({"archived_at": "2026-03-15 08:00:00"}, _GONE, []),
        ({"dupe_of": "id-other"}, _GONE, []),
        ({"synthetic": 1}, _GONE, []),
        ({}, None, []),
    ],
    ids=(
        "closed",
        "closed-later",
        "today",
        "yesterday",
        "two-days",
        "three-days",
        "one-miss",
        "passed-on",
        "archived",
        "duplicate",
        "synthetic",
        "no-record",
    ),
)
def test_the_posting_line(base: Path, cols: dict, check: dict | None, expected: list[str]) -> None:
    job_id = seed_job(base, **cols)
    if check is not None:
        add_posting_check(base, job_id, **check)
    html = _page(base)
    assert _posting_lines(html) == expected
    assert_plain(html)


@pytest.mark.parametrize(
    ("applied_at", "expected"),
    [("2026-03-05 09:00:00", [_SINCE]), ("2026-03-11 09:00:00", []), (None, [])],
    ids=("closed-after-applying", "closed-before-applying", "unknown-applied-time"),
)
def test_the_posting_line_after_applying(base: Path, applied_at: str | None, expected: list[str]) -> None:
    job_id = seed_job(base, stage="applied", stage_updated=None)
    if applied_at is not None:
        add_stage(base, job_id, "applied", at=applied_at, old="scored")
    add_posting_check(base, job_id, **_GONE)
    assert _posting_lines(_page(base)) == expected


def test_the_posting_line_sits_under_open_the_posting(base: Path) -> None:
    add_posting_check(base, seed_job(base), **_GONE)
    html = _page(base)
    start = html.index('class="job-head"')
    head = html[start : html.index("</header>", start)]
    assert head.index("Open the posting") < head.index(f'<p class="muted">{_CLOSED}</p>')


def test_reading_a_closed_job_writes_nothing(base: Path) -> None:
    job_id = seed_job(base, stage="applied")
    add_stage(base, job_id, "applied", at="2026-03-05 09:00:00", old="scored")
    add_posting_check(base, job_id, **_GONE)
    client = client_for(base)

    def dump() -> list[str]:
        conn = sqlite3.connect(base / "pipeline.db")
        try:
            return list(conn.iterdump())
        finally:
            conn.close()

    before = dump()
    assert client.get("/jobs/fp/").status_code == 200
    assert client.get("/jobs/").status_code == 200
    assert dump() == before


# ── "Offer accepted" (#1468) ──


def _accept(base: Path, fp: str) -> None:
    """Mark a seeded Offer job as accepted through the real gate, with every step off."""
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    try:
        result = actions.request_accept_offer(
            conn, fp, pause_search=False, withdraw=False, seen="", archive_waiting=False, base=base
        )
    finally:
        conn.close()
    assert result.outcome == "done"


def test_the_job_page_says_offer_accepted(base: Path) -> None:
    seed_job(base, stage="offer")
    assert "Offer accepted" not in _page(base)
    _accept(base, "fp")
    assert re.search(r'class="pill[^"]*">\s*Offer accepted\s*<', _page(base))


def test_the_job_page_of_an_archived_accepted_offer_keeps_the_badge(base: Path) -> None:
    """The job page pill follows the job's stage; only the lists read "Archived" for it."""
    seed_job(base, stage="offer")
    _accept(base, "fp")
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    try:
        actions.archive_jobs(conn, ["id-fp"])
    finally:
        conn.close()
    assert re.search(r'class="pill[^"]*">\s*Offer accepted\s*<', _page(base))


# ── a job that was posted again (#1485) ───────────────────────────────────────

_POSTED = "2026-03-19 08:00:00"


def _words(html: str) -> str:
    return " ".join(visible_text(html).split())


def test_a_job_with_drafts_says_they_are_for_the_earlier_posting(base: Path) -> None:
    add_posting_check(base, _drafts_job(base), posted_again=_POSTED, text_is_older=True)
    assert "Posted again on Mar 19. Your drafts were written for the earlier posting." in _words(_page(base))


def test_a_briefing_alone_is_not_drafts(base: Path) -> None:
    folder = make_folder(base, "lakeside", {_n("Briefing", "md"): "# Briefing"})
    job_id = seed_job(base, stage="briefing_ready", prep_folder_path=str(folder))
    add_posting_check(base, job_id, posted_again=_POSTED, text_is_older=True)
    assert "Posted again on Mar 19. The job description here is from the earlier posting." in _words(_page(base))


def test_a_job_with_no_saved_posting_does_not_speak_of_one(base: Path) -> None:
    add_posting_check(base, seed_job(base, raw_jd_text=""), posted_again=_POSTED, text_is_older=True)
    text = _words(_page(base))
    assert "Posted again on Mar 19." in text
    assert "earlier posting" not in text


def test_a_job_back_at_the_same_address_says_only_the_day(base: Path) -> None:
    add_posting_check(base, _drafts_job(base), posted_again=_POSTED)
    text = _words(_page(base))
    assert "Posted again on Mar 19." in text
    assert "earlier posting" not in text
