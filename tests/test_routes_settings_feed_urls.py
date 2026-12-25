from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests
from fastapi.testclient import TestClient

from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from tests.conftest import init_test_db


@pytest.fixture
def feed_urls_path(tmp_path: Path) -> Path:
    return tmp_path / "config" / "feed_urls.txt"


@pytest.fixture
def client(tmp_path: Path, feed_urls_path: Path) -> TestClient:
    feed_urls_path.parent.mkdir(parents=True, exist_ok=True)
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    companies = tmp_path / "companies"
    companies.mkdir()
    mark_complete(tmp_path)  # before create_app so the onboarding guard lets us in
    return TestClient(
        create_app(companies_root=companies, db_path=db, base_root=tmp_path), headers={"HX-Request": "true"}
    )


def test_get_lists_configured_feeds(client: TestClient, feed_urls_path: Path) -> None:
    feed_urls_path.write_text("https://boards.greenhouse.io/anthropic\nhttps://jobs.lever.co/zoox  # Zoox\n")
    resp = client.get("/settings/feed-urls/")
    assert resp.status_code == 200
    # Pre-Verify listing is display-only: each configured URL is shown, and an
    # inline comment is surfaced as a label. (Company/ATS/status come on Verify.)
    assert "boards.greenhouse.io/anthropic" in resp.text
    assert "jobs.lever.co/zoox" in resp.text
    assert "Zoox" in resp.text  # inline comment shown as label


def test_get_absent_file_shows_friendly_notice(client: TestClient, feed_urls_path: Path) -> None:
    assert not feed_urls_path.exists()
    resp = client.get("/settings/feed-urls/")
    assert resp.status_code == 200
    assert "feed_urls.txt" in resp.text


def test_settings_nav_includes_feed_urls(client: TestClient) -> None:
    resp = client.get("/settings/feed-urls/")
    assert "/settings/feed-urls/" in resp.text
    assert "Feed URLs" in resp.text


def test_verify_renders_per_row_status(client: TestClient, feed_urls_path: Path) -> None:
    feed_urls_path.write_text(
        "https://boards.greenhouse.io/liveco\nhttps://jobs.lever.co/deadco\nhttps://careers.example.com/jobs\n"
    )

    def fake_get(url: str, **kwargs: object) -> MagicMock:
        return MagicMock(status_code=200 if "liveco" in url else 404)

    with patch("findajob.fetchers.feed_probe.requests.get", side_effect=fake_get):
        resp = client.post("/settings/feed-urls/verify")
    assert resp.status_code == 200
    assert "live" in resp.text
    assert "dead" in resp.text
    assert "404" in resp.text  # dead-slug reason / http_status surfaced
    assert "unsupported" in resp.text  # the unknown board (probed without a network call)


def test_verify_checks_workday_and_gem_lines_instead_of_calling_them_unsupported(
    client: TestClient, feed_urls_path: Path
) -> None:
    """#1506: a working Workday or Gem line shows as live; a missing Gem board shows as dead."""
    feed_urls_path.write_text(
        "https://acme.wd5.myworkdayjobs.com/External  # Acme\n"
        "https://jobs.gem.com/liveboard  # Live Board Co\n"
        "https://jobs.gem.com/goneboard  # Gone Board Co\n"
    )

    def fake_post(url: str, **kwargs: object) -> MagicMock:
        resp = MagicMock(status_code=200)
        if "myworkdayjobs" in url:
            resp.json.return_value = {"total": 3, "jobPostings": []}
            return resp
        board = kwargs["json"][0]["variables"]["boardId"]  # type: ignore[index]
        record = {"teamDisplayName": "Live Board Co"} if board == "liveboard" else None
        resp.json.return_value = [
            {"data": {"oatsExternalJobPostings": {"jobPostings": []}, "jobBoardExternal": record}}
        ]
        return resp

    with patch("findajob.fetchers.feed_probe.requests.post", side_effect=fake_post):
        resp = client.post("/settings/feed-urls/verify")
    assert resp.status_code == 200
    assert "unsupported" not in resp.text
    assert resp.text.count("✓ live") == 2
    assert "Not found — Gem has no job board named &#39;goneboard&#39;." in resp.text


def test_verify_all_unreachable_shows_offline_banner(client: TestClient, feed_urls_path: Path) -> None:
    feed_urls_path.write_text("https://boards.greenhouse.io/anyco\n")
    with patch("findajob.fetchers.feed_probe.requests.get", side_effect=requests.ConnectionError("x")):
        resp = client.post("/settings/feed-urls/verify")
    assert resp.status_code == 200
    assert "offline" in resp.text.lower()


def test_verify_flags_live_feed_with_junk_comment_label(client: TestClient, feed_urls_path: Path) -> None:
    """A live feed whose inline comment is junk (would pollute jobs.company,
    #856) gets a distinct label warning on its row — even though it resolves."""
    feed_urls_path.write_text("https://jobs.lever.co/junkco  # https://junk.com careers\n")
    with patch(
        "findajob.fetchers.feed_probe.requests.get",
        side_effect=lambda url, **k: MagicMock(status_code=200),
    ):
        resp = client.post("/settings/feed-urls/verify")
    assert resp.status_code == 200
    assert "live" in resp.text  # the URL resolves
    assert "show as your company name" in resp.text.lower()  # ...but the label is flagged


def test_verify_clean_live_feed_has_no_label_warning(client: TestClient, feed_urls_path: Path) -> None:
    feed_urls_path.write_text("https://jobs.lever.co/zoox  # Zoox\n")
    with patch(
        "findajob.fetchers.feed_probe.requests.get",
        side_effect=lambda url, **k: MagicMock(status_code=200),
    ):
        resp = client.post("/settings/feed-urls/verify")
    assert resp.status_code == 200
    assert "show as your company name" not in resp.text.lower()


# --- #1473: one plain line for a company job board that is down -------------------------------

USER_LINE = "findajob can't reach Acme's job board right now, so jobs from Acme may not show up for a while."


def _record(
    tmp_path: Path, address: str, company: str | None, *, repaired_to: str | None = None, days_ago: float = 0
) -> None:
    from contextlib import closing
    from datetime import UTC, datetime, timedelta

    from findajob.db import connect
    from findajob.fetchers import dead_boards_store

    with closing(connect(tmp_path / "pipeline.db")) as conn:
        found = dead_boards_store.store_now(datetime.now(UTC) - timedelta(days=days_ago))
        dead_boards_store.record_dead(conn, address, "lever", company, found)
        if repaired_to is not None:
            conn.execute(
                "UPDATE dead_boards SET repaired_to = ?, repaired_at = ? WHERE address = ?",
                (repaired_to, "2026-12-02 00:00:00", address),
            )
            conn.commit()


def test_down_board_shows_the_user_line(client: TestClient, feed_urls_path: Path, tmp_path: Path) -> None:
    feed_urls_path.write_text("https://jobs.lever.co/acme  # Acme\n")
    _record(tmp_path, "https://jobs.lever.co/acme", "Acme")
    resp = client.get("/settings/feed-urls/")
    assert resp.status_code == 200
    assert USER_LINE in resp.text
    assert 'data-testid="board-down-notice"' in resp.text


@pytest.mark.parametrize(("days_ago", "shown"), [(1.9, True), (2.1, False)])
def test_a_board_not_found_dead_lately_shows_no_line(
    client: TestClient, feed_urls_path: Path, tmp_path: Path, days_ago: float, shown: bool
) -> None:
    """#1535: the line says "right now", so two days without a search that confirms it hide it."""
    feed_urls_path.write_text("https://jobs.lever.co/acme  # Acme\n")
    _record(tmp_path, "https://jobs.lever.co/acme", "Acme", days_ago=days_ago)
    resp = client.get("/settings/feed-urls/")
    assert resp.status_code == 200
    assert "jobs.lever.co/acme" in resp.text
    assert (USER_LINE in resp.text) is shown


def test_repaired_unnamed_and_unlisted_rows_show_nothing(
    client: TestClient, feed_urls_path: Path, tmp_path: Path
) -> None:
    feed_urls_path.write_text(
        "https://jobs.lever.co/repaired  # Acme\nhttps://jobs.lever.co/unnamed\nhttps://jobs.lever.co/live  # Live Co\n"
    )
    _record(tmp_path, "https://jobs.lever.co/repaired", "Acme", repaired_to="https://jobs.ashbyhq.com/acme")
    _record(tmp_path, "https://jobs.lever.co/unnamed", None)
    _record(tmp_path, "https://jobs.lever.co/gone", "Acme")  # no longer listed
    resp = client.get("/settings/feed-urls/")
    assert resp.status_code == 200
    assert "can't reach" not in resp.text
    assert 'data-testid="board-down-notice"' not in resp.text


def test_database_trouble_shows_the_page_without_a_line(
    client: TestClient, feed_urls_path: Path, tmp_path: Path
) -> None:
    import sqlite3

    feed_urls_path.write_text("https://jobs.lever.co/acme  # Acme\n")
    _record(tmp_path, "https://jobs.lever.co/acme", "Acme")  # without the failure, the line would show
    with patch(
        "findajob.fetchers.dead_boards_store.all_rows", side_effect=sqlite3.OperationalError("no such table")
    ) as all_rows:
        resp = client.get("/settings/feed-urls/")
    all_rows.assert_called_once()
    assert resp.status_code == 200
    assert "jobs.lever.co/acme" in resp.text
    assert "can't reach" not in resp.text


def test_two_down_boards_of_one_company_show_one_line(client: TestClient, feed_urls_path: Path, tmp_path: Path) -> None:
    feed_urls_path.write_text("https://jobs.lever.co/acme  # Acme\nhttps://jobs.ashbyhq.com/acme-two  # Acme\n")
    _record(tmp_path, "https://jobs.lever.co/acme", "Acme")
    _record(tmp_path, "https://jobs.ashbyhq.com/acme-two", "Acme")
    resp = client.get("/settings/feed-urls/")
    assert resp.status_code == 200
    assert resp.text.count(USER_LINE) == 1


def test_company_name_is_escaped_in_the_user_line(client: TestClient, feed_urls_path: Path, tmp_path: Path) -> None:
    name = "O'Brien <b>Co"
    feed_urls_path.write_text(f"https://jobs.lever.co/obrien  # {name}\n")
    _record(tmp_path, "https://jobs.lever.co/obrien", name)
    resp = client.get("/settings/feed-urls/")
    assert resp.status_code == 200
    assert "findajob can't reach O&#39;Brien &lt;b&gt;Co's job board right now" in resp.text
    assert "<b>Co" not in resp.text


def test_unreadable_feed_file_still_shows_the_page(client: TestClient, feed_urls_path: Path, tmp_path: Path) -> None:
    feed_urls_path.write_text("https://jobs.lever.co/acme  # Acme\n")
    _record(tmp_path, "https://jobs.lever.co/acme", "Acme")
    with patch("pathlib.Path.read_text", side_effect=PermissionError("denied")):
        resp = client.get("/settings/feed-urls/")
    assert resp.status_code == 200
    assert "can't reach" not in resp.text
