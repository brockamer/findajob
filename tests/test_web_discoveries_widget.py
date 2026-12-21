"""Dashboard discoveries widget — #288 Section B.

Covers the helper's edge cases (missing/malformed JSON) and the five visual
states the widget renders on /board/dashboard.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from findajob.web.discoveries import STALE_THRESHOLD_DAYS, load_discoveries_summary
from tests.conftest import init_test_db


def _write_json(base_root: Path, payload: dict) -> Path:
    cc = base_root / "candidate_context"
    cc.mkdir(parents=True, exist_ok=True)
    p = cc / "discovered_companies.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


def test_load_returns_none_when_file_missing(tmp_path: Path) -> None:
    assert load_discoveries_summary(tmp_path) is None


def test_load_returns_none_on_malformed_json(tmp_path: Path) -> None:
    cc = tmp_path / "candidate_context"
    cc.mkdir()
    (cc / "discovered_companies.json").write_text("{not valid json", encoding="utf-8")
    assert load_discoveries_summary(tmp_path) is None


def test_load_returns_none_on_valid_json_of_the_wrong_shape(tmp_path: Path) -> None:
    cc = tmp_path / "candidate_context"
    cc.mkdir()
    (cc / "discovered_companies.json").write_text("[]", encoding="utf-8")
    assert load_discoveries_summary(tmp_path) is None


def test_load_returns_none_on_non_utf8_bytes(tmp_path: Path) -> None:
    cc = tmp_path / "candidate_context"
    cc.mkdir()
    (cc / "discovered_companies.json").write_bytes(b"\xff\xfe")
    assert load_discoveries_summary(tmp_path) is None


def test_load_returns_none_when_required_fields_missing(tmp_path: Path) -> None:
    _write_json(tmp_path, {"companies": [], "model": "x"})  # no generated_at
    assert load_discoveries_summary(tmp_path) is None


def test_load_returns_none_on_unparseable_date(tmp_path: Path) -> None:
    _write_json(tmp_path, {"generated_at": "not-a-date", "companies": []})
    assert load_discoveries_summary(tmp_path) is None


def test_load_fresh_summary(tmp_path: Path) -> None:
    _write_json(
        tmp_path,
        {
            "generated_at": "2026-04-26",
            "companies": [
                {"name": "Alpha Co"},
                {"name": "Beta Inc"},
                {"name": "Gamma LLC"},
            ],
        },
    )
    s = load_discoveries_summary(tmp_path, today=date(2026, 4, 28))
    assert s is not None
    assert s.count == 3
    assert s.generated_at_date == "2026-04-26"
    assert s.days_since == 2
    assert s.is_stale is False
    assert s.top_names == ["Alpha Co", "Beta Inc", "Gamma LLC"]


@pytest.mark.parametrize(
    ("stamp", "tz", "expected_day"),
    [
        # #1439: a run late in the evening in a zone behind UTC is the next UTC day.
        ("2026-04-27T03:30:00+00:00", "America/Los_Angeles", "2026-04-26"),
        ("2026-04-27T03:30:00Z", "America/Los_Angeles", "2026-04-26"),
        # A zone ahead of UTC moves the day forward.
        ("2026-04-26T20:00:00+00:00", "Asia/Tokyo", "2026-04-27"),
        # A stamp with no offset is UTC.
        ("2026-04-27T03:30:00", "America/Los_Angeles", "2026-04-26"),
        ("2026-04-27T03:30:00+00:00", "UTC", "2026-04-27"),
    ],
)
def test_load_full_timestamp_reads_as_the_local_day(tmp_path: Path, stamp: str, tz: str, expected_day: str) -> None:
    _write_json(tmp_path, {"generated_at": stamp, "companies": [{"name": "Alpha Co"}]})
    s = load_discoveries_summary(tmp_path, today=date(2026, 4, 27), tz=tz)
    assert s is not None
    assert s.generated_at_date == expected_day
    assert s.days_since == (date(2026, 4, 27) - date.fromisoformat(expected_day)).days


@pytest.mark.parametrize("tz", ["America/Los_Angeles", "Asia/Tokyo", "UTC"])
def test_load_date_only_stamp_from_an_older_version_is_that_day_in_any_zone(tmp_path: Path, tz: str) -> None:
    _write_json(tmp_path, {"generated_at": "2026-04-26", "companies": []})
    s = load_discoveries_summary(tmp_path, today=date(2026, 4, 27), tz=tz)
    assert s is not None
    assert s.generated_at_date == "2026-04-26"
    assert s.days_since == 1


@pytest.mark.parametrize(
    ("stamp", "tz"),
    [
        ("2026-04-26Tnot-a-time", "UTC"),
        # A year at the edge of the calendar overflows on the zone shift: no page error.
        ("0001-01-01T00:00:00+00:00", "America/Los_Angeles"),
        ("9999-12-31T23:00:00+00:00", "Asia/Tokyo"),
    ],
)
def test_load_returns_none_on_unparseable_timestamp(tmp_path: Path, stamp: str, tz: str) -> None:
    _write_json(tmp_path, {"generated_at": stamp, "companies": []})
    assert load_discoveries_summary(tmp_path, today=date(2026, 4, 27), tz=tz) is None


def test_load_caps_top_names_at_5(tmp_path: Path) -> None:
    _write_json(
        tmp_path,
        {
            "generated_at": "2026-04-26",
            "companies": [{"name": f"Co{i}"} for i in range(8)],
        },
    )
    s = load_discoveries_summary(tmp_path, today=date(2026, 4, 26))
    assert s is not None
    assert s.count == 8
    assert s.top_names == ["Co0", "Co1", "Co2", "Co3", "Co4"]


def test_load_marks_stale_past_threshold(tmp_path: Path) -> None:
    _write_json(
        tmp_path,
        {"generated_at": "2026-04-12", "companies": [{"name": "X"}]},
    )
    s = load_discoveries_summary(tmp_path, today=date(2026, 4, 28))
    assert s is not None
    assert s.days_since == 16
    assert s.days_since > STALE_THRESHOLD_DAYS
    assert s.is_stale is True


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    companies = tmp_path / "companies"
    companies.mkdir()
    mark_complete(tmp_path)
    return TestClient(create_app(companies_root=companies, db_path=db, base_root=tmp_path))


@pytest.mark.classic_pages
def test_dashboard_widget_empty_never_run(client: TestClient) -> None:
    r = client.get("/board/dashboard")
    assert r.status_code == 200
    assert "cron runs weekly Sundays" in r.text


@pytest.mark.classic_pages
def test_dashboard_widget_empty_zero_hits(client: TestClient, tmp_path: Path) -> None:
    today = date.today().isoformat()
    _write_json(tmp_path, {"generated_at": today, "companies": []})
    r = client.get("/board/dashboard")
    assert r.status_code == 200
    assert "0 companies this run" in r.text
    assert f"updated {today}" in r.text
    assert "/config/files/candidate_context/discovered_companies.md" in r.text


@pytest.mark.classic_pages
def test_dashboard_widget_fresh(client: TestClient, tmp_path: Path) -> None:
    today = date.today().isoformat()
    _write_json(
        tmp_path,
        {
            "generated_at": today,
            "companies": [{"name": "Lightmatter"}, {"name": "Lambda Labs"}],
        },
    )
    r = client.get("/board/dashboard")
    assert r.status_code == 200
    assert "2 companies" in r.text
    assert f"updated {today}" in r.text
    assert "weekly cron may have skipped" not in r.text


@pytest.mark.classic_pages
def test_dashboard_widget_stale(client: TestClient, tmp_path: Path) -> None:
    """Past-threshold runs render the stale variant with the warning text."""
    from datetime import timedelta

    stale_date = (date.today() - timedelta(days=STALE_THRESHOLD_DAYS + 5)).isoformat()
    _write_json(
        tmp_path,
        {"generated_at": stale_date, "companies": [{"name": "Old Co"}]},
    )
    r = client.get("/board/dashboard")
    assert r.status_code == 200
    assert "weekly cron may have skipped" in r.text
    assert stale_date in r.text


@pytest.mark.classic_pages
def test_dashboard_widget_link_target(client: TestClient, tmp_path: Path) -> None:
    """All non-empty states render the canonical config-editor link."""
    _write_json(
        tmp_path,
        {"generated_at": date.today().isoformat(), "companies": [{"name": "X"}]},
    )
    r = client.get("/board/dashboard")
    assert "/config/files/candidate_context/discovered_companies.md" in r.text


@pytest.mark.classic_pages
def test_dashboard_widget_stale_while_paused_shows_the_plain_form(client: TestClient, tmp_path: Path) -> None:
    """#1467: a run the pause skipped is not reported as one the cron may have skipped."""
    from datetime import timedelta

    stale_date = (date.today() - timedelta(days=STALE_THRESHOLD_DAYS + 5)).isoformat()
    _write_json(
        tmp_path,
        {"generated_at": stale_date, "companies": [{"name": "Old Co"}]},
    )
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "search_pause.json").write_text('{"paused_since": "2026-12-01T00:00:00+00:00"}\n')
    r = client.get("/board/dashboard")
    assert r.status_code == 200
    assert "weekly cron may have skipped" not in r.text
    assert f"(updated {stale_date})" in r.text


@pytest.mark.classic_pages
def test_dashboard_widget_never_run_while_paused_says_it_will_not_update(client: TestClient, tmp_path: Path) -> None:
    """#1467: no promise of a weekly run while the search is paused."""
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "search_pause.json").write_text('{"paused_since": "2026-12-01T00:00:00+00:00"}\n')
    r = client.get("/board/dashboard")
    assert "Your search is paused, so this won&#39;t update until you resume it." in r.text or (
        "Your search is paused, so this won't update until you resume it." in r.text
    )
    assert "cron runs weekly Sundays" not in r.text
