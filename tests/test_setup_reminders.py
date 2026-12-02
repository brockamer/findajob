"""The setup reminders (#1404): the board's banners and the Next steps page share these rules."""

from __future__ import annotations

from pathlib import Path

import pytest

from findajob import config_loader
from findajob.fetchers.adapters import registry
from findajob.web import setup_reminders


@pytest.fixture
def ceiling_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "config" / "spend_ceiling.txt"
    monkeypatch.setattr(config_loader, "_SPEND_CEILING_PATH", path)
    return path


@pytest.fixture
def active_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "config" / "active_sources.txt"
    monkeypatch.setattr(registry, "_active_sources_path", lambda: path)
    return path


def test_budget_reminder_with_no_ceiling_file(ceiling_path: Path) -> None:
    assert not ceiling_path.exists()
    assert setup_reminders.budget_reminder({}) is True
    assert setup_reminders.budget_reminder({"spend_ceiling_banner_dismissed": "1"}) is False
    # Only the exact "1" dismisses.
    assert setup_reminders.budget_reminder({"spend_ceiling_banner_dismissed": "0"}) is True


def test_budget_reminder_takes_the_callers_ceiling_and_reads_no_file(
    ceiling_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden() -> float | None:
        raise AssertionError("the caller already read the ceiling")

    monkeypatch.setattr(setup_reminders, "load_spend_ceiling", forbidden)
    assert setup_reminders.budget_reminder({}, ceiling_set=False) is True
    assert setup_reminders.budget_reminder({}, ceiling_set=True) is False
    assert setup_reminders.budget_reminder({"spend_ceiling_banner_dismissed": "1"}, ceiling_set=False) is False


def test_budget_reminder_off_when_a_ceiling_is_set(ceiling_path: Path) -> None:
    ceiling_path.parent.mkdir(parents=True)
    ceiling_path.write_text("25\n", encoding="utf-8")
    assert setup_reminders.budget_reminder({}) is False


def test_timezone_reminder_returns_the_pick_when_it_differs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "America/New_York")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "timezone").write_text("Asia/Tokyo\n", encoding="utf-8")
    assert setup_reminders.timezone_reminder({}, tmp_path) == "Asia/Tokyo"
    assert setup_reminders.timezone_reminder({"timezone_banner_dismissed": "1"}, tmp_path) is None


def test_timezone_reminder_none_when_pick_matches_or_is_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    assert setup_reminders.timezone_reminder({}, tmp_path) is None  # no pick
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "timezone").write_text("Asia/Tokyo\n", encoding="utf-8")
    assert setup_reminders.timezone_reminder({}, tmp_path) is None  # pick matches the active zone


def _stub_adapter(adapter_name: str, configured: bool) -> type:
    class _Stub:
        name = adapter_name

        def is_configured(self) -> bool:
            return configured

    return _Stub


def test_sources_reminder_shows_when_no_file_and_no_cookie(active_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        registry,
        "REGISTERED_ADAPTERS",
        [
            _stub_adapter("stub-default-ready", True),
            _stub_adapter("stub-default-unready", False),
            _stub_adapter("stub-ready-not-default", True),
        ],
    )
    monkeypatch.setattr(registry, "_DEFAULT_ACTIVE_SOURCES", ["stub-default-ready", "stub-default-unready"])
    assert not active_path.exists()
    # Only an adapter in the default set that is also configured counts: one of the three.
    assert setup_reminders.sources_reminder({}) == (True, 1)


def test_sources_reminder_off_with_the_file_or_the_cookie(active_path: Path) -> None:
    assert setup_reminders.sources_reminder({"active_sources_banner_dismissed": "1"}) == (False, 0)
    active_path.parent.mkdir(parents=True)
    active_path.write_text("jobs-api14\n", encoding="utf-8")
    assert setup_reminders.sources_reminder({}) == (False, 0)
    assert setup_reminders.sources_reminder({"active_sources_banner_dismissed": "1"}) == (False, 0)
