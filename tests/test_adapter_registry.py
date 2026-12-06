"""Tests for the adapter registry (#408)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from findajob import audit
from findajob.fetchers.adapters import iter_configured_adapters, log_unknown_sources
from findajob.fetchers.adapters.jsearch import JSearchAdapter
from findajob.fetchers.adapters.registry import (
    _DEFAULT_ACTIVE_SOURCES,
    REGISTERED_ADAPTERS,
    RETIRED_ADAPTERS,
)


def _unknown_events(log: Path) -> list[dict]:
    if not log.exists():
        return []
    rows = [json.loads(line) for line in log.read_text().splitlines() if line.strip()]
    return [r for r in rows if r["event"] == "adapter_unknown"]


def test_registry_contains_jobs_api14_not_jsearch() -> None:
    names = {cls.name for cls in REGISTERED_ADAPTERS}
    assert "jobs-api14" in names
    assert "jsearch" not in names


def test_jsearch_is_retired_not_registered_nor_default() -> None:
    """#1095: JSearch keeps its module but no stack runs it."""
    assert JSearchAdapter not in REGISTERED_ADAPTERS
    assert "jsearch" not in _DEFAULT_ACTIVE_SOURCES
    assert JSearchAdapter in RETIRED_ADAPTERS


def test_retired_name_is_logged_once_and_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBS_API14_KEY", "k")
    log = tmp_path / "logs" / "pipeline.jsonl"
    monkeypatch.setattr(audit, "LOG_PATH", str(log))
    active = tmp_path / "active.txt"
    active.write_text("jobs-api14\njsearch\n")
    with patch("findajob.fetchers.adapters.registry._active_sources_path", return_value=active):
        names = [a.name for a in iter_configured_adapters()]
        assert _unknown_events(log) == []  # iterating alone logs nothing
        log_unknown_sources()
    assert names == ["jobs-api14"]
    events = _unknown_events(log)
    assert len(events) == 1
    assert events[0]["adapter"] == "jsearch"
    assert events[0]["retired"] is True
    assert events[0]["message"] == "Skipped jsearch: findajob no longer supports this source."


def test_unknown_name_is_logged_as_not_retired(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBS_API14_KEY", "k")
    log = tmp_path / "logs" / "pipeline.jsonl"
    monkeypatch.setattr(audit, "LOG_PATH", str(log))
    active = tmp_path / "active.txt"
    active.write_text("jobs-api14\njobs-apl4\n")
    with patch("findajob.fetchers.adapters.registry._active_sources_path", return_value=active):
        names = [a.name for a in iter_configured_adapters()]
        assert _unknown_events(log) == []  # iterating alone logs nothing
        log_unknown_sources()
    assert names == ["jobs-api14"]
    events = _unknown_events(log)
    assert len(events) == 1
    assert events[0]["adapter"] == "jobs-apl4"
    assert events[0]["retired"] is False
    assert events[0]["message"] == "Skipped jobs-apl4: findajob has no source with this name."


def test_duplicated_unknown_name_is_logged_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "logs" / "pipeline.jsonl"
    monkeypatch.setattr(audit, "LOG_PATH", str(log))
    active = tmp_path / "active.txt"
    active.write_text("jsearch\njsearch\nnope\nnope\n")
    with patch("findajob.fetchers.adapters.registry._active_sources_path", return_value=active):
        assert list(iter_configured_adapters()) == []
        log_unknown_sources()
    events = _unknown_events(log)
    assert sorted(e["adapter"] for e in events) == ["jsearch", "nope"]


def test_iter_configured_adapters_yields_nothing_for_a_header_only_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1472: triage reads a present file with no names as "search nothing", even with every key set."""
    monkeypatch.setenv("JOBS_API14_KEY", "k")
    monkeypatch.setenv("RAPIDAPI_KEY", "k")
    active = tmp_path / "active.txt"
    active.write_text("# Managed by /settings/active-sources/. Edit there to keep this file in sync.\n")
    with (
        patch("findajob.fetchers.adapters.registry._active_sources_path", return_value=active),
        patch("findajob.fetchers.adapters.registry._onboarding_complete_path", return_value=tmp_path / "none"),
    ):
        assert list(iter_configured_adapters()) == []
    (tmp_path / "sentinel").write_text("ok")
    with (
        patch("findajob.fetchers.adapters.registry._active_sources_path", return_value=active),
        patch("findajob.fetchers.adapters.registry._onboarding_complete_path", return_value=tmp_path / "sentinel"),
    ):
        assert list(iter_configured_adapters()) == []


def test_iter_configured_adapters_filters_by_active_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBS_API14_KEY", "k")
    active = tmp_path / "active.txt"
    active.write_text("jobs-api14\n")
    with patch("findajob.fetchers.adapters.registry._active_sources_path", return_value=active):
        names = [a.name for a in iter_configured_adapters()]
    assert names == ["jobs-api14"]


def test_iter_configured_adapters_skips_unconfigured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Adapter listed in active_sources.txt but missing env var → skipped, logged."""
    monkeypatch.delenv("JOBS_API14_KEY", raising=False)
    monkeypatch.delenv("RAPIDAPI_KEY", raising=False)
    log = tmp_path / "logs" / "pipeline.jsonl"
    monkeypatch.setattr(audit, "LOG_PATH", str(log))
    active = tmp_path / "active.txt"
    active.write_text("jobs-api14\n")
    with patch("findajob.fetchers.adapters.registry._active_sources_path", return_value=active):
        names = [a.name for a in iter_configured_adapters()]
    assert names == []
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert [r["adapter"] for r in rows if r["event"] == "adapter_not_configured"] == ["jobs-api14"]


def test_iter_configured_adapters_skips_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Adapter name in active_sources.txt that isn't registered is skipped (and logged)."""
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "logs" / "pipeline.jsonl"))
    monkeypatch.setenv("JOBS_API14_KEY", "k")
    active = tmp_path / "active.txt"
    active.write_text("jobs-api14\nworkday\n")  # workday not registered in this PR
    with patch("findajob.fetchers.adapters.registry._active_sources_path", return_value=active):
        names = [a.name for a in iter_configured_adapters()]
    assert names == ["jobs-api14"]


def test_iter_configured_adapters_default_when_file_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """After #410.5 the default expanded to all 7 registered adapters. Only those
    that pass `is_configured()` get yielded — with just `JOBS_API14_KEY` set
    and no feed_urls.txt / gmail.json on disk, only the two adapters that
    accept that key are yielded (`jobs-api14` and `jobs-api14-indeed` per
    #414's RAPIDAPI_KEY consolidation). JSearch is retired (#1095) and no
    longer in the default.

    Sentinel is also patched to a nonexistent path so the #681 logic
    resolves to "legacy absent" (default) rather than "onboarded-none" ([]).
    """
    monkeypatch.setenv("JOBS_API14_KEY", "k")
    monkeypatch.delenv("RAPIDAPI_KEY", raising=False)
    nonexistent = tmp_path / "missing.txt"
    no_sentinel = tmp_path / "no-sentinel"
    with (
        patch("findajob.fetchers.adapters.registry._active_sources_path", return_value=nonexistent),
        patch("findajob.fetchers.adapters.registry._onboarding_complete_path", return_value=no_sentinel),
    ):
        names = [a.name for a in iter_configured_adapters()]
    assert set(names) == {"jobs-api14", "jobs-api14-indeed"}


def test_iter_configured_adapters_empty_when_onboarded_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#681 fix: post-onboarding with no `active_sources.txt` → zero adapters.

    Sentinel present + active_sources.txt absent means the user explicitly
    picked "none — Manual only" in onboarding Phase-3g. The orchestrator
    must yield zero adapters so no fetcher fires and no RapidAPI quota is
    consumed.
    """
    monkeypatch.setenv("JOBS_API14_KEY", "k")
    monkeypatch.setenv("RAPIDAPI_KEY", "k")
    nonexistent = tmp_path / "missing.txt"
    sentinel = tmp_path / "onboarding-complete"
    sentinel.write_text("ok")
    with (
        patch("findajob.fetchers.adapters.registry._active_sources_path", return_value=nonexistent),
        patch("findajob.fetchers.adapters.registry._onboarding_complete_path", return_value=sentinel),
    ):
        names = [a.name for a in iter_configured_adapters()]
    assert names == []


def test_jobs_api14_indeed_adapter_is_registered() -> None:
    """JobsApi14IndeedAdapter (#414) ships in the registry alongside its sibling."""
    from findajob.fetchers.adapters.jobs_api14_indeed import JobsApi14IndeedAdapter
    from findajob.fetchers.adapters.registry import REGISTERED_ADAPTERS

    assert JobsApi14IndeedAdapter in REGISTERED_ADAPTERS
