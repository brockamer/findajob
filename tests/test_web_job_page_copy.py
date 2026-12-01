"""The job page's plain copy, pinned across every job state (#1400).

One page per variant: the page is 200, passes ``assert_plain``, shows the right status pill, and its
visible text has no money, no "posted", no clock zone, no stage code, no bare score and no minutes.
Also pins that the old per-folder materials page is unchanged (it still shows its cost table).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path

import pytest

from findajob.web import job_story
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


VARIANTS: list[tuple[str, Callable[[Path], None], str]] = [
    ("found-only", _found, "New"),
    ("briefing-ready", _briefing_ready, "Briefing ready"),
    ("scored-with-kept-briefing", _scored_with_briefing, "Briefing ready"),
    ("prep-in-progress", _prep_in_progress, "Researching…"),
    ("drafts-ready", _drafts_ready, "Drafts ready"),
    ("applied-with-snapshot", _applied_with_snapshot, "Applied"),
    ("interviewing", _interviewing, "Interviewing"),
    ("offer", _offer, "Offer"),
    ("synthetic-outreach", _outreach, "Outreach"),
    ("rejected", _rejected, "You passed"),
    ("rejected-duplicate", _rejected_duplicate, "Already listed"),
    ("not-selected", _not_selected, "They passed"),
    ("withdrawn", _withdrawn, "Withdrew"),
    ("backup", _backup, "Backup"),
    ("later", _later, "Later"),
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
def test_copy_is_plain_in_every_job_state(base: Path, name: str, build: Callable[[Path], None], pill: str) -> None:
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
