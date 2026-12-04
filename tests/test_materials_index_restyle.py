"""The /materials/ index restyle (#1241).

Each section is a card with a heading and a row count; each row shows a
plain-English stage badge, a labelled "Fit" chip with a tooltip, and a
date-only date. These tests pin what a user can see: a known stage shows
its label (never the raw code), an unknown stage still renders with its raw
code, a null score shows "Fit —", an empty section says so, and the
overflow note and the collapsed Rejected list still work.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import audit
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from findajob.web.routes import materials
from tests.conftest import init_test_db

_BADGE_RE = re.compile(r'<span class="rounded px-2 py-0\.5 text-xs font-medium [^"]*">([^<]*)</span>')


@pytest.fixture()
def index_client(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    companies = tmp_path / "companies"
    companies.mkdir()
    db_path = tmp_path / "pipeline.db"
    init_test_db(db_path)
    mark_complete(tmp_path)
    app = create_app(companies_root=companies, db_path=db_path, base_root=tmp_path)
    return TestClient(app), db_path


def _insert(
    db_path: Path,
    fp: str,
    *,
    stage: str,
    fit_score: float | None = 7.0,
    company: str = "Globex",
    title: str = "Widget Analyst",
    created_at: str = "2026-05-01T12:00:00",
    stage_updated: str | None = "2026-05-03T09:30:00",
) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, fit_score, created_at, "
        "stage_updated) VALUES (?, ?, 'https://x.test', ?, ?, 'test', ?, ?, ?, ?)",
        (fp, fp, title, company, stage, fit_score, created_at, stage_updated),
    )
    conn.commit()
    conn.close()


def _section(html: str, name: str) -> str:
    """The HTML of one section card, from its heading to the next card."""
    start = html.index(f'<h2 class="text-lg font-semibold">{name} ')
    end = html.find("<section", start)
    return html[start : end if end != -1 else len(html)]


def test_stage_badge_known_and_unknown():
    assert materials.stage_badge("interview")[0] == "Interviewing"
    assert materials.stage_badge("scored")[0] == "Briefing saved"
    assert materials.stage_badge("some_future_stage")[0] == "some_future_stage"
    assert materials.stage_badge(None)[0] == ""


@pytest.mark.classic_pages
def test_known_stage_shows_label_not_raw_code(index_client):
    client, db_path = index_client
    _insert(db_path, "fp-int", stage="interview", company="Initech", title="Ops Lead")
    _insert(db_path, "fp-draft", stage="materials_drafted", company="Hooli", title="Data Wrangler")

    html = client.get("/materials/").text

    badges = _BADGE_RE.findall(html)
    assert "Interviewing" in badges
    assert "Drafts ready" in badges
    assert "interview" not in badges
    assert "materials_drafted" not in badges
    # The old "(stage)" suffix is gone from the row text.
    assert "(interview)" not in html
    assert "(materials_drafted)" not in html


@pytest.mark.classic_pages
def test_unknown_stage_still_renders_with_raw_code(index_client, monkeypatch):
    """A stage with no badge label (here `manual_review`, which the schema
    allows but no index section lists) renders with its raw code."""
    client, db_path = index_client
    assert "manual_review" not in materials._STAGE_BADGES
    monkeypatch.setattr(
        materials,
        "_INDEX_QUERY_SECTIONS",
        [*materials._INDEX_QUERY_SECTIONS, ("Elsewhere", "stage = 'manual_review'", "created_at DESC")],
    )
    _insert(db_path, "fp-new", stage="manual_review", company="Vandelay", title="Importer")

    resp = client.get("/materials/")

    assert resp.status_code == 200
    section = _section(resp.text, "Elsewhere")
    assert "Vandelay — Importer" in section
    assert "manual_review" in _BADGE_RE.findall(section)


@pytest.mark.classic_pages
def test_score_chip_has_label_and_tooltip_and_null_score_is_muted(index_client):
    client, db_path = index_client
    _insert(db_path, "fp-scored", stage="applied", fit_score=8.5, company="Initech", title="Ops Lead")
    _insert(db_path, "fp-null", stage="applied", fit_score=None, company="Hooli", title="Data Wrangler")

    html = client.get("/materials/").text

    assert "Fit 8.5" in html
    assert 'title="Fit score: how well the job matches your profile, 1–10, from the scorer."' in html
    assert "Fit —" in html
    assert "[8.5]" not in html


@pytest.mark.classic_pages
def test_date_is_date_only(index_client):
    client, db_path = index_client
    _insert(db_path, "fp-a", stage="applied", stage_updated="2026-05-03T09:30:00")
    _insert(
        db_path,
        "fp-r",
        stage="rejected",
        company="Umbrella",
        title="Field Tech",
        created_at="2026-04-20T08:15:00",
        stage_updated="2026-04-22T10:00:00",
    )

    html = client.get("/materials/").text

    assert ">2026-05-03</span>" in html
    # The rejected list shows its created date, date only.
    assert ">2026-04-20</span>" in html
    assert "T09:30:00" not in html
    assert "T08:15:00" not in html


@pytest.mark.classic_pages
def test_headings_counts_intro_and_empty_section(index_client):
    client, db_path = index_client
    _insert(db_path, "fp-1", stage="applied", company="Initech", title="Ops Lead")
    _insert(db_path, "fp-2", stage="interview", company="Hooli", title="Data Wrangler")

    html = client.get("/materials/").text

    assert "Pick a job to open its folder." in html
    applied = _section(html, "Applied")
    assert re.search(r"Applied <span[^>]*>2</span></h2>", applied)
    waitlisted = _section(html, "Waitlisted")
    assert re.search(r"Waitlisted <span[^>]*>0</span></h2>", waitlisted)
    assert "No jobs here yet." in waitlisted
    # Section order is unchanged.
    order = [html.index(f">{n} <span") for n in ("Briefing ready", "In flight", "Applied", "Waitlisted")]
    assert order == sorted(order)


@pytest.mark.classic_pages
def test_overflow_note_and_collapsed_rejected(index_client, monkeypatch):
    client, db_path = index_client
    monkeypatch.setattr(materials, "_PER_SECTION_CAP", 2)
    for i in range(3):
        _insert(db_path, f"fp-a{i}", stage="applied", title=f"Role {i}", created_at=f"2026-05-0{i + 1}T00:00:00")
        _insert(db_path, f"fp-r{i}", stage="rejected", title=f"Gone {i}", created_at=f"2026-05-0{i + 1}T00:00:00")

    html = client.get("/materials/").text

    applied = _section(html, "Applied")
    assert re.search(r"Applied <span[^>]*>2\+</span></h2>", applied)
    assert "…and more" in applied
    assert "<details" in html
    assert "<details open" not in html
    assert "Rejected (2+)" in html
    rejected = html[html.index("<details") :]
    assert "…and more" in rejected


@pytest.mark.classic_pages
def test_date_falls_back_to_created_when_stage_never_updated(index_client):
    client, db_path = index_client
    _insert(db_path, "fp-new", stage="applied", created_at="2026-04-11T07:00:00", stage_updated=None)

    html = client.get("/materials/").text

    assert ">2026-04-11</span>" in _section(html, "Applied")
