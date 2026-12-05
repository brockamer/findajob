"""Board Dashboard tab."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from tests.conftest import init_test_db


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score) "
        "VALUES ('jid1','fp1','https://example.com/meta-dc-ops','Senior DC Ops','Meta','test','scored',8)"
    )
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score) "
        "VALUES ('jid2','fp2','https://example.com/google-npi','NPI PM','Google','test','materials_drafted',9)"
    )
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score) "
        "VALUES ('jid3','fp3','https://example.com/acme-jr','Junior','Acme','test','scored',3)"
    )
    conn.commit()
    conn.close()
    companies = tmp_path / "companies"
    companies.mkdir()
    mark_complete(tmp_path)
    return TestClient(create_app(companies_root=companies, db_path=db, base_root=tmp_path))


@pytest.mark.classic_pages
def test_dashboard_shows_in_scope_jobs(client: TestClient) -> None:
    r = client.get("/board/dashboard")
    assert r.status_code == 200
    assert "Senior DC Ops" in r.text
    assert "NPI PM" in r.text
    # fp3 (score=3) is filtered out by score<7. Check by fingerprint — the
    # reject-reason dropdown now contains substrings like "Too Junior" for
    # every rendered row, so bare-word "Junior" is a false-positive signal.
    assert 'data-fingerprint="fp3"' not in r.text


@pytest.mark.classic_pages
def test_dashboard_defaults_to_compact_density(client: TestClient) -> None:
    r = client.get("/board/dashboard")
    assert r.status_code == 200
    assert "density-compact" in r.text
    # Active density button carries the filled style
    assert "bg-slate-900 text-white" in r.text


@pytest.mark.classic_pages
def test_dashboard_expanded_density_param(client: TestClient) -> None:
    r = client.get("/board/dashboard?density=expanded")
    assert r.status_code == 200
    assert "density-expanded" in r.text
    assert "density-compact" not in r.text


@pytest.mark.classic_pages
def test_dashboard_rejects_invalid_density(client: TestClient) -> None:
    """Unknown density value falls back to the default (compact)."""
    r = client.get("/board/dashboard?density=nonsense")
    assert r.status_code == 200
    assert "density-compact" in r.text
    assert "density-nonsense" not in r.text


@pytest.mark.classic_pages
def test_dashboard_rows_have_cell_text_wrapper_with_title(client: TestClient) -> None:
    """Each text cell wraps its content in .cell-text-wrap with a title tooltip."""
    r = client.get("/board/dashboard")
    assert "cell-text-wrap" in r.text
    # At least one cell has a title attribute populated from the row data
    assert 'title="Senior DC Ops"' in r.text


@pytest.mark.classic_pages
def test_dashboard_title_links_to_job_url(client: TestClient) -> None:
    """Title cell on each row hyperlinks to the original job URL, opens in new tab."""
    r = client.get("/board/dashboard")
    assert 'href="https://example.com/meta-dc-ops"' in r.text
    assert 'target="_blank"' in r.text
    assert 'rel="noopener noreferrer"' in r.text


@pytest.mark.classic_pages
def test_speculative_title_links_to_internal_jd_viewer(tmp_path: Path) -> None:
    """[SPEC]-prefixed rows must NOT render the speculative:// sentinel as an href.
    Regression for the title-click-goes-nowhere bug."""
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, "
        "stage, relevance_score, raw_jd_text, synthetic) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "jid-spec1",
            "spec1",
            "speculative://Anthropic/0/42",
            "[SPEC] Director of Capacity",
            "Anthropic",
            "web_speculative",
            "scored",
            7,
            "Lead capacity planning for clusters.",
            1,
        ),
    )
    conn.commit()
    conn.close()
    companies = tmp_path / "companies"
    companies.mkdir()
    mark_complete(tmp_path)
    client = TestClient(create_app(companies_root=companies, db_path=db, base_root=tmp_path))

    r = client.get("/board/dashboard")
    assert r.status_code == 200
    assert "speculative://" not in r.text  # sentinel must not leak as href
    assert 'href="/jobs/spec1/jd"' in r.text


def test_jd_viewer_renders_raw_jd_text(tmp_path: Path) -> None:
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, "
        "stage, raw_jd_text, synthetic) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "jid-spec1",
            "spec1",
            "speculative://Anthropic/0/42",
            "[SPEC] Director of Capacity",
            "Anthropic",
            "web_speculative",
            "scored",
            "Lead capacity planning for clusters.",
            1,
        ),
    )
    conn.commit()
    conn.close()
    companies = tmp_path / "companies"
    companies.mkdir()
    mark_complete(tmp_path)
    client = TestClient(create_app(companies_root=companies, db_path=db, base_root=tmp_path))

    r = client.get("/jobs/spec1/jd")
    assert r.status_code == 200
    assert "Director of Capacity" in r.text
    assert "Anthropic" in r.text
    assert "Lead capacity planning for clusters." in r.text


@pytest.mark.classic_pages
def test_materials_redirects_synthetic_row_to_jd_viewer(tmp_path: Path) -> None:
    """Synthetic rows with no spec_briefing_folder fall back to the JD viewer
    (the role-card description). Real (non-synthetic) rows with no prep folder
    still 404. Per #485 the synthetic-with-spec-folder path is covered
    separately by test_materials_serves_spec_folder_when_synthetic_pre_prep.
    """
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, "
        "stage, raw_jd_text, synthetic) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "jid-spec1",
            "spec1",
            "speculative://Anthropic/0/42",
            "[SPEC] Director",
            "Anthropic",
            "web_speculative",
            "scored",
            "Lead capacity.",
            1,
        ),
    )
    # Real job with no prep folder — must still 404, not redirect.
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, "
        "stage, raw_jd_text, synthetic) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("jid-real1", "real1", "https://x.test/real1", "Director", "Acme", "test", "scored", "Real JD.", 0),
    )
    conn.commit()
    conn.close()
    companies = tmp_path / "companies"
    companies.mkdir()
    mark_complete(tmp_path)
    client = TestClient(create_app(companies_root=companies, db_path=db, base_root=tmp_path))

    r = client.get("/materials/spec1", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/jobs/spec1/jd"

    r = client.get("/materials/real1", follow_redirects=False)
    assert r.status_code == 404


@pytest.mark.classic_pages
def test_materials_serves_spec_folder_when_synthetic_pre_prep(tmp_path: Path) -> None:
    """Synthetic row with a populated speculative_briefing_folder pointing to
    a real on-disk folder containing briefing.md serves that folder via the
    materials view — operator can read the deep-research brief before
    flag-for-prep (#485)."""
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    conn = sqlite3.connect(db)
    spec_folder_name = "Acme_SPECULATIVE_2026-05-07_103045"
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, "
        "stage, raw_jd_text, synthetic, speculative_briefing_folder) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "jid1",
            "spec1",
            "speculative://Acme/0/0",
            "[SPEC] Lead",
            "Acme",
            "web_speculative",
            "scored",
            "desc.",
            1,
            spec_folder_name,
        ),
    )
    conn.commit()
    conn.close()
    companies = tmp_path / "companies"
    spec_folder = companies / spec_folder_name
    spec_folder.mkdir(parents=True)
    (spec_folder / "briefing.md").write_text("# Acme deep-research briefing\n\nBody.\n")
    mark_complete(tmp_path)
    client = TestClient(create_app(companies_root=companies, db_path=db, base_root=tmp_path))

    r = client.get("/materials/spec1", follow_redirects=False)
    # Renders the materials folder view (200), not a 303 to JD viewer.
    assert r.status_code == 200, r.text[:300]
    # The spec briefing's bare `briefing.md` filename gets classified as
    # "Briefing (speculative)" by _classify_file — check the group label.
    assert "Briefing (speculative)" in r.text
    assert "briefing.md" in r.text


def test_jd_viewer_404_for_unknown_fingerprint(tmp_path: Path) -> None:
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    companies = tmp_path / "companies"
    companies.mkdir()
    mark_complete(tmp_path)
    client = TestClient(create_app(companies_root=companies, db_path=db, base_root=tmp_path))

    r = client.get("/jobs/nope/jd")
    assert r.status_code == 404


# ── #1222: a briefing outlives the decision window ─────────────────────────


@pytest.fixture
def briefing_client(tmp_path: Path) -> TestClient:
    """Rows around the briefing link: one reset to scored with its briefing
    on disk, one reset whose folder is gone, one still briefing_ready."""
    import os
    from datetime import UTC, datetime, timedelta

    db = tmp_path / "pipeline.db"
    init_test_db(db)
    companies = tmp_path / "companies"
    companies.mkdir()

    expired = companies / "Expired_Co_Ops_2026-10-01_120000"
    expired.mkdir()
    briefing = expired / "Cand Briefing - Expired Co - Ops - 20261001-120000.md"
    briefing.write_text("# Briefing\n")
    ten_days_ago = (datetime.now(UTC) - timedelta(days=10, hours=1)).timestamp()
    os.utime(briefing, (ten_days_ago, ten_days_ago))

    fresh = companies / "Fresh_Co_Ops_2026-10-13_120000"
    fresh.mkdir()
    (fresh / "Cand Briefing - Fresh Co - Ops - 20261013-120000.md").write_text("# Briefing\n")

    reset_yesterday = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    conn = sqlite3.connect(db)
    rows = [
        ("jidE", "fpE", "Expired Co", "scored", str(expired)),
        ("jidG", "fpG", "Gone Co", "scored", str(companies / "Gone_Co_Ops_2026-09-01_120000")),
        ("jidF", "fpF", "Fresh Co", "briefing_ready", str(fresh)),
    ]
    for jid, fp, company, stage, folder in rows:
        conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score, "
            "prep_folder_path, stage_updated) VALUES (?, ?, 'https://example.com/j', 'Ops', ?, 'test', ?, 8, ?, ?)",
            (jid, fp, company, stage, folder, reset_yesterday),
        )
    conn.commit()
    conn.close()
    mark_complete(tmp_path)
    return TestClient(create_app(companies_root=companies, db_path=db, base_root=tmp_path))


@pytest.mark.classic_pages
def test_scored_row_with_briefing_links_it_with_its_age(briefing_client: TestClient) -> None:
    """The reset row must not look like a bare scored row: it links the
    briefing, aged from the briefing file, not from the reset's stage_updated."""
    r = briefing_client.get("/board/dashboard")

    assert r.status_code == 200
    assert 'href="/materials/fpE"' in r.text
    assert "Briefing ready (10 days)" in r.text


@pytest.mark.classic_pages
def test_scored_row_whose_folder_is_gone_shows_no_briefing_link(briefing_client: TestClient) -> None:
    r = briefing_client.get("/board/dashboard")

    assert 'data-fingerprint="fpG"' in r.text
    assert 'href="/materials/fpG"' not in r.text


@pytest.mark.classic_pages
def test_briefing_ready_row_shows_briefing_link_with_age(briefing_client: TestClient) -> None:
    r = briefing_client.get("/board/dashboard")

    assert 'href="/materials/fpF"' in r.text
    assert "Briefing ready (today)" in r.text


def _dashboard_row(client: TestClient, fingerprint: str) -> str:
    text = client.get("/board/dashboard").text
    anchor = text.find(f'data-fingerprint="{fingerprint}"')
    assert anchor != -1, f"{fingerprint} not rendered"
    return text[anchor : text.find("</tr>", anchor)]


@pytest.mark.classic_pages
def test_dashboard_hides_waitlist_and_reject_while_prep_runs(client: TestClient) -> None:
    """#1141: /waitlist and /reject return 409 for prep_in_progress, so the
    row offers neither."""
    conn = sqlite3.connect(client.app.state.db_path)
    conn.execute("UPDATE jobs SET stage='prep_in_progress' WHERE fingerprint='fp1'")
    conn.commit()
    conn.close()

    row = _dashboard_row(client, "fp1")

    assert 'value="waitlist"' not in row
    assert 'aria-label="Reject with reason"' not in row
    assert "Prep is running" in row


@pytest.mark.classic_pages
def test_dashboard_offers_waitlist_and_reject_for_a_scored_row(client: TestClient) -> None:
    row = _dashboard_row(client, "fp1")

    assert 'value="waitlist"' in row
    assert 'aria-label="Reject with reason"' in row


# ── #1413: a prep run owns the job at any stage, not only prep_in_progress ───

_RUNNING_PREP_TITLE = "Prep is running — reject after it finishes."


def _seed_briefing_ready_job(client: TestClient, fingerprint: str, *, task_status: str | None) -> None:
    """A briefing_ready row, optionally with a Phase B task in ``task_status``."""
    conn = sqlite3.connect(client.app.state.db_path)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score) "
        "VALUES (?, ?, 'https://example.com/br', 'Ops Lead', 'Briefco', 'test', 'briefing_ready', 8)",
        (f"id_{fingerprint}", fingerprint),
    )
    if task_status is not None:
        conn.execute(
            "INSERT INTO background_tasks (job_id, kind, status) VALUES (?, 'prep_phase_b', ?)",
            (f"id_{fingerprint}", task_status),
        )
    conn.commit()
    conn.close()


def _assert_row_owned_by_prep(html: str) -> None:
    assert "Prep…" in html
    assert "Briefing ready" not in html
    for offered in ('<option value="apply">', 'value="waitlist"', 'value="prep"'):
        assert offered not in html
    assert 'aria-label="Reject with reason"' not in html
    assert _RUNNING_PREP_TITLE in html


@pytest.mark.classic_pages
def test_dashboard_briefing_ready_row_with_a_running_phase_b_offers_nothing_the_server_refuses(
    client: TestClient,
) -> None:
    _seed_briefing_ready_job(client, "fpB", task_status="running")

    _assert_row_owned_by_prep(_dashboard_row(client, "fpB"))


@pytest.mark.classic_pages
@pytest.mark.parametrize("task_status", [None, "succeeded"])
def test_dashboard_briefing_ready_row_without_a_running_task_still_offers_the_decisions(
    client: TestClient, task_status: str | None
) -> None:
    _seed_briefing_ready_job(client, "fpB", task_status=task_status)

    row = _dashboard_row(client, "fpB")

    assert "Briefing ready" in row
    assert '<option value="apply">Applied</option>' in row
    assert 'value="waitlist"' in row
    assert 'aria-label="Reject with reason"' in row
    assert "Prep…" not in row


def test_regenerate_cell_for_a_briefing_ready_row_with_a_running_phase_b_offers_nothing_refused(
    client: TestClient,
) -> None:
    _seed_briefing_ready_job(client, "fpB", task_status="running")

    cell = client.get("/board/jobs/fpB/regenerate/cell").text

    assert "Prep…" in cell
    assert "Briefing ready" not in cell
    for offered in ('<option value="apply">', 'value="waitlist"', 'value="prep"', 'value="regenerate"'):
        assert offered not in cell


@pytest.mark.parametrize("stage_task", [("briefing_ready", "prep_phase_b"), ("prep_in_progress", "prep")])
def test_status_cell_of_a_row_with_a_running_prep_shows_no_empty_dropdown(
    client: TestClient, stage_task: tuple[str, str]
) -> None:
    """While prep runs the status cell holds only its "Prep…" label, not an empty dropdown."""
    stage, kind = stage_task
    conn = sqlite3.connect(client.app.state.db_path)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score) "
        "VALUES ('id_fpX', 'fpX', 'https://example.com/x', 'Ops Lead', 'Xco', 'test', ?, 8)",
        (stage,),
    )
    conn.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES ('id_fpX', ?, 'running')", (kind,))
    conn.commit()
    conn.close()

    cell = client.get("/board/jobs/fpX/regenerate/cell").text

    assert "Prep…" in cell
    assert "<select" not in cell
    assert "Change status" not in cell


def test_prep_route_row_for_a_briefing_ready_job_with_a_running_phase_b_offers_nothing_refused(
    client: TestClient,
) -> None:
    """The click answers with the current row; it must show the job is busy, not look unchanged."""
    _seed_briefing_ready_job(client, "fpB", task_status="running")

    response = client.post("/board/jobs/fpB/prep", headers={"HX-Request": "true"})

    assert response.status_code == 200
    _assert_row_owned_by_prep(response.text)


@pytest.mark.classic_pages
def test_review_and_waitlist_tab_rows_still_offer_waitlist_and_reject(client: TestClient) -> None:
    """Those tabs' SELECTs carry no prep_running column; a missing key renders as not running."""
    conn = sqlite3.connect(client.app.state.db_path)
    conn.execute("UPDATE jobs SET stage='manual_review' WHERE fingerprint='fp1'")
    conn.execute("UPDATE jobs SET stage='waitlisted' WHERE fingerprint='fp3'")
    conn.commit()
    conn.close()

    review = client.get("/board/review").text
    waitlist = client.get("/board/waitlist").text

    assert 'data-fingerprint="fp1"' in review
    assert 'aria-label="Reject with reason"' in review
    assert 'data-fingerprint="fp3"' in waitlist
    assert 'aria-label="Reject with reason"' in waitlist
    assert _RUNNING_PREP_TITLE not in review + waitlist


@pytest.mark.classic_pages
def test_dashboard_materials_drafted_row_offers_regenerate_unless_prep_runs(client: TestClient) -> None:
    """The server refuses Regenerate while a prep task of the job runs, so the cell hides it."""
    assert 'value="regenerate"' in _dashboard_row(client, "fp2")

    conn = sqlite3.connect(client.app.state.db_path)
    conn.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES ('jid2', 'prep_phase_b', 'running')")
    conn.commit()
    conn.close()

    row = _dashboard_row(client, "fp2")

    assert 'value="regenerate"' not in row
    assert "Prep…" in row
    assert 'value="waitlist"' not in row


@pytest.mark.classic_pages
def test_dashboard_materials_drafted_row_with_a_finished_task_still_offers_regenerate(client: TestClient) -> None:
    conn = sqlite3.connect(client.app.state.db_path)
    conn.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES ('jid2', 'prep', 'succeeded')")
    conn.commit()
    conn.close()

    assert 'value="regenerate"' in _dashboard_row(client, "fp2")


@pytest.mark.classic_pages
def test_dashboard_prep_in_progress_row_does_not_offer_regenerate(client: TestClient) -> None:
    conn = sqlite3.connect(client.app.state.db_path)
    conn.execute("UPDATE jobs SET stage='prep_in_progress' WHERE fingerprint='fp2'")
    conn.commit()
    conn.close()

    row = _dashboard_row(client, "fp2")

    assert 'value="regenerate"' not in row
    assert "Prep…" in row
