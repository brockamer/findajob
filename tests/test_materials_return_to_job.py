"""The three materials generate routes can send the operator back to the job page (#1400).

``next`` is a NAME, never a URL: only the exact value ``job`` changes the
redirect; every other value gives today's redirect byte for byte.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from findajob import audit
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from findajob.web.return_to import JOB_PAGE, job_page_url, wants_job_page
from tests.conftest import init_test_db

# route, generator patched, today's success redirect, job-page success redirect
CASES = [
    (
        "/materials/fp/podcast/brief",
        "findajob.interview.orchestrator.generate_podcast_for_job",
        "/materials/fp#podcasts",
        "/jobs/fp/#listen",
    ),
    (
        "/materials/fp/study-guide",
        "findajob.interview.orchestrator.generate_study_guide_for_job",
        "/materials/fp#study-materials",
        "/jobs/fp/#interview",
    ),
    (
        "/materials/fp/flashcards",
        "findajob.interview.orchestrator.generate_flashcards_for_job",
        "/materials/fp#study-materials",
        "/jobs/fp/#interview",
    ),
]
IDS = ["podcast", "study-guide", "flashcards"]


@pytest.fixture()
def folder_client(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))

    def _make(*, with_briefing: bool = True) -> TestClient:
        companies = tmp_path / "companies"
        companies.mkdir(exist_ok=True)
        folder = companies / "Lakeside_Ops_2026-05-20_120000"
        folder.mkdir(exist_ok=True)
        (folder / "Tester Interview Prep - Lakeside Supply - Ops Coordinator - 20260520-120000.md").write_text("# N")
        (folder / "JD - Lakeside Supply - Ops Coordinator.txt").write_text("JD body.")
        if with_briefing:
            (folder / "Tester Briefing - Lakeside Supply - Ops Coordinator - 20260520-120000.md").write_text("# B")

        db_path = tmp_path / "pipeline.db"
        if not db_path.exists():
            init_test_db(db_path)
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, raw_jd_text) "
            "VALUES ('jid', 'fp', 'https://x.test', 'Ops Coordinator', 'Lakeside Supply', 'test', 'interview', ?, "
            "'JD body. Run the operations floor and own the plan. Run the operations floor and own the plan. ')",
            (str(folder),),
        )
        conn.commit()
        conn.close()

        mark_complete(tmp_path)
        return TestClient(create_app(companies_root=companies, db_path=db_path, base_root=tmp_path))

    return _make


# ── the helper ───────────────────────────────────────────────────────────


def test_wants_job_page_only_for_the_exact_name():
    assert JOB_PAGE == "job"
    assert wants_job_page("job") is True
    for other in (None, "", "Job", " job", "job ", "https://elsewhere.test/", "/jobs/x/", "models"):
        assert wants_job_page(other) is False


def test_job_page_url_quotes_the_fingerprint():
    assert job_page_url("fp") == "/jobs/fp/"
    assert job_page_url("a/b?c#d") == "/jobs/a%2Fb%3Fc%23d/"


# ── success redirects ────────────────────────────────────────────────────


@pytest.mark.parametrize(("route", "gen", "old", "new"), CASES, ids=IDS)
def test_absent_next_is_todays_redirect(route, gen, old, new, folder_client):
    with patch(gen):
        resp = folder_client().post(route, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == old


@pytest.mark.parametrize(("route", "gen", "old", "new"), CASES, ids=IDS)
def test_next_job_returns_to_the_job_page(route, gen, old, new, folder_client):
    with patch(gen):
        resp = folder_client().post(route, data={"next": "job"}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == new


@pytest.mark.parametrize("bad_next", ["https://elsewhere.test/", "/jobs/x/"])
@pytest.mark.parametrize(("route", "gen", "old", "new"), CASES, ids=IDS)
def test_any_other_next_is_todays_redirect(route, gen, old, new, bad_next, folder_client):
    with patch(gen):
        resp = folder_client().post(route, data={"next": bad_next}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == old
    assert "elsewhere" not in resp.headers["location"]


# ── error redirects ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("route", "param", "anchor"),
    [
        ("/materials/fp/study-guide", "study_materials_error", "#interview"),
        ("/materials/fp/flashcards", "study_materials_error", "#interview"),
        ("/materials/fp/podcast/brief", "podcast_error", "#listen"),
    ],
    ids=IDS,
)
@patch("findajob.spend_ceiling.check_launch_gate")
def test_spend_ceiling_with_next_job(mock_gate, route, param, anchor, folder_client):
    from findajob.spend_ceiling import LaunchGateRefusal

    mock_gate.return_value = LaunchGateRefusal(current_sum_usd=50.0, ceiling_usd=50.0)
    client = folder_client()
    resp = client.post(route, data={"next": "job"}, follow_redirects=False)
    assert resp.headers["location"] == f"/jobs/fp/?{param}=spend_ceiling{anchor}"
    resp = client.post(route, follow_redirects=False)
    assert resp.headers["location"] == f"/materials/fp?{param}=spend_ceiling"


@pytest.mark.parametrize(
    ("route", "param", "anchor"),
    [
        ("/materials/fp/study-guide", "study_materials_error", "#interview"),
        ("/materials/fp/podcast/brief", "podcast_error", "#listen"),
    ],
    ids=["study-guide", "podcast"],
)
def test_missing_artifacts_with_next_job(route, param, anchor, folder_client):
    client = folder_client(with_briefing=False)
    resp = client.post(route, data={"next": "job"}, follow_redirects=False)
    assert resp.headers["location"] == f"/jobs/fp/?{param}=missing_artifacts{anchor}"
    resp = client.post(route, follow_redirects=False)
    assert resp.headers["location"] == f"/materials/fp?{param}=missing_artifacts"


# ── read view and save message for files opened from the job page ────────

RESUME = "Tester Resume - Lakeside Supply - Ops Coordinator - 20260520-120000.md"
OUTREACH = "Tester Outreach to Pat Doe - Lakeside Supply - Ops Coordinator - 20260520-120000.txt"


def _folder(tmp_path: Path) -> Path:
    return tmp_path / "companies" / "Lakeside_Ops_2026-05-20_120000"


@pytest.fixture()
def read_client(folder_client, tmp_path):
    client = folder_client()
    (_folder(tmp_path) / RESUME).write_text("# Pat Tester\n\n- Ran the dock schedule\n")
    (_folder(tmp_path) / OUTREACH).write_text("Hello Pat,\n  line two stays indented\n")
    return client


def test_md_with_next_job_renders_the_read_view(read_client):
    from tests.plain_copy import assert_plain

    resp = read_client.get(f"/materials/fp/{RESUME}?next=job")
    assert resp.status_code == 200
    html = resp.text
    assert "/static/ui.css" in html
    assert 'href="/jobs/fp/"' in html
    assert "cdn.tailwindcss" not in html
    assert "Back to the job" in html
    assert "<h1>Your resume</h1>" in html
    assert "Ops Coordinator at Lakeside Supply" in html
    assert "Ran the dock schedule" in html
    assert_plain(html)


def test_txt_with_next_job_renders_inside_the_page(read_client):
    resp = read_client.get(f"/materials/fp/{OUTREACH}?next=job")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    assert "/static/ui.css" in resp.text
    assert '<pre class="doc-text">Hello Pat,\n  line two stays indented' in resp.text
    assert "<h1>Outreach notes</h1>" in resp.text


@pytest.mark.parametrize("query", ["", "?next=evil", "?next=", "?next=/jobs/fp/"])
def test_without_a_known_next_the_file_view_is_today_s(read_client, query):
    md = read_client.get(f"/materials/fp/{RESUME}{query}")
    assert md.status_code == 200
    assert "/static/ui.css" not in md.text
    txt = read_client.get(f"/materials/fp/{OUTREACH}{query}")
    assert txt.status_code == 200
    assert txt.headers["content-type"].startswith("text/plain")
    assert txt.text.startswith("Hello Pat,")


def test_raw_wins_over_next_job(read_client):
    for name in (RESUME, OUTREACH):
        resp = read_client.get(f"/materials/fp/{name}?raw=1&next=job")
        assert resp.headers["content-type"].startswith("text/plain")
        assert "/static/ui.css" not in resp.text


@pytest.mark.parametrize("name", [RESUME, OUTREACH])
def test_a_boosted_get_of_the_read_view_reloads_in_full(read_client, name):
    """The read view is a redesigned page: a boosted click from a classic page answers HX-Redirect (#1406)."""
    from urllib.parse import quote

    resp = read_client.get(f"/materials/fp/{name}?next=job", headers={"HX-Boosted": "true"})
    assert resp.status_code == 200
    assert resp.headers["HX-Redirect"] == f"/materials/fp/{quote(name)}?next=job"
    assert resp.text == ""
    # A plain (unboosted) GET renders the page as before.
    assert "HX-Redirect" not in read_client.get(f"/materials/fp/{name}?next=job").headers


@pytest.mark.parametrize("query", ["", "?next=evil", "?raw=1", "?raw=1&next=job"])
def test_a_boosted_get_of_a_classic_file_view_is_unaffected(read_client, query):
    """Only the branch that renders read.html reloads; the classic md view, raw text and downloads stay as they were."""
    for name in (RESUME, OUTREACH):
        resp = read_client.get(f"/materials/fp/{name}{query}", headers={"HX-Boosted": "true"})
        assert resp.status_code == 200, (name, query)
        assert "HX-Redirect" not in resp.headers, (name, query)


def test_a_boosted_get_of_a_missing_file_with_next_job_is_a_404(read_client):
    resp = read_client.get("/materials/fp/nope.md?next=job", headers={"HX-Boosted": "true"})
    assert resp.status_code == 404
    assert "HX-Redirect" not in resp.headers


def test_document_label_names_each_kind_and_falls_back():
    from findajob.web.job_documents import DOC_KINDS, document_label

    assert document_label(RESUME) == "Your resume"
    assert document_label("JD - Lakeside Supply - Ops Coordinator.txt") == "The posting"
    assert document_label("briefing.md") == "Briefing"
    assert document_label("notes.pdf") == "Other files"
    assert len(DOC_KINDS) == 12


def _save(client, tmp_path, **data):
    (_folder(tmp_path) / RESUME.replace(".md", ".docx")).write_bytes(b"DOCX")
    return client.post(
        f"/materials/fp/files/{RESUME}",
        data={"content": "# New", **data},
        headers={"HX-Request": "true"},
    )


def test_save_with_next_job_is_one_plain_word(read_client, tmp_path):
    with patch("findajob.web.routes.materials.render_md_to_docx"):
        resp = _save(read_client, tmp_path, next="job")
    assert resp.status_code == 200
    assert "Saved." in resp.text
    assert "save-ok" in resp.text
    assert "Tester Resume" not in resp.text
    assert "UTC" not in resp.text
    assert "text-green-700" not in resp.text


def test_save_with_next_job_when_word_export_fails(read_client, tmp_path):
    import subprocess

    boom = subprocess.CalledProcessError(1, "pandoc", stderr=b"pandoc: boom")
    with patch("findajob.web.routes.materials.render_md_to_docx", side_effect=boom):
        resp = _save(read_client, tmp_path, next="job")
    assert "Saved. The Word copy could not be updated, so save again to try once more." in resp.text
    assert "save-err" in resp.text
    assert "pandoc" not in resp.text.lower()
    assert "UTC" not in resp.text
    assert (_folder(tmp_path) / RESUME).read_text() == "# New"


def test_save_without_next_keeps_todays_message(read_client, tmp_path):
    with patch("findajob.web.routes.materials.render_md_to_docx"):
        resp = _save(read_client, tmp_path)
    assert f"Saved {RESUME} at " in resp.text
    assert "UTC" in resp.text


BRIEFING = "Tester Briefing - Lakeside Supply - Ops Coordinator - 20260520-120000.md"


def test_briefing_read_view_drops_the_repeated_title_and_nests_lists(folder_client, tmp_path):
    client = folder_client()
    (_folder(tmp_path) / BRIEFING).write_text(
        "# Company Briefing | Lakeside Supply | Ops Coordinator\n\n"
        "## Who you'll likely meet\n\n- **Likely panel:**\n  - Hiring manager\n  - A peer from finance\n\n"
        "# Fit Analysis\n\nGood fit.\n"
    )
    html = client.get(f"/materials/fp/{BRIEFING}?next=job").text
    body = html[html.index('class="card pad doc-body"') :]
    assert "Company Briefing | Lakeside Supply" not in body
    assert "<h1>Fit Analysis</h1>" in body  # only a leading title is dropped
    squashed = re.sub(r"\s+", "", body)
    assert "<li><strong>Likelypanel:</strong><ul><li>Hiringmanager</li><li>Apeerfromfinance</li></ul></li>" in squashed


def test_resume_read_view_keeps_the_candidate_name_heading(read_client):
    html = read_client.get(f"/materials/fp/{RESUME}?next=job").text
    assert "<h1>Pat Tester</h1>" in html
