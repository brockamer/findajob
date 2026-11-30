"""The job page at GET /jobs/{fingerprint}/ (#1400): header, steps, posting, details, notes."""

from __future__ import annotations

import json
import re
import socket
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
    assert ">Copy<" in html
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
