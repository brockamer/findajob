"""A retired or unknown name in active_sources.txt is named with what to pick instead,
and never rewritten for the user (#1460)."""

from __future__ import annotations

from pathlib import Path

import pytest

from findajob.fetchers.adapters import registry
from findajob.fetchers.adapters.registry import (
    REGISTERED_ADAPTERS,
    RETIRED_ADAPTERS,
    RETIRED_SUCCESSORS,
    SkippedSource,
    plain_name,
    skipped_sources,
    source_is_configured,
)


def test_every_successor_maps_a_retired_name_to_a_registered_one() -> None:
    retired = {cls.name for cls in RETIRED_ADAPTERS}
    registered = {cls.name for cls in REGISTERED_ADAPTERS}
    assert set(RETIRED_SUCCESSORS) <= retired
    assert set(RETIRED_SUCCESSORS.values()) <= registered
    assert RETIRED_SUCCESSORS["jsearch"] == "jobs-api14"


def test_plain_names_are_the_names_users_see() -> None:
    assert plain_name("jsearch") == "Google Jobs"
    assert plain_name("jobs-api14") == "Jobs API"
    assert plain_name("greenhouse") == next(c.display_name for c in REGISTERED_ADAPTERS if c.name == "greenhouse")
    assert plain_name("not-a-source") == "not-a-source"


def test_skipped_sources_names_retired_and_unknown_once_in_file_order(tmp_path: Path) -> None:
    active = tmp_path / "active_sources.txt"
    active.write_text("jobs-api14\njsearch\njobs-apl4\njsearch\n")
    skipped = skipped_sources(active)
    assert skipped == [
        SkippedSource(name="jsearch", retired=True, successor="jobs-api14"),
        SkippedSource(name="jobs-apl4", retired=False, successor=None),
    ]
    assert (skipped[0].plain_name, skipped[0].successor_plain_name) == ("Google Jobs", "Jobs API")
    assert skipped[1].successor_plain_name is None


def test_skipped_sources_is_empty_for_known_names(tmp_path: Path) -> None:
    active = tmp_path / "active_sources.txt"
    active.write_text("jobs-api14\ngreenhouse\n")
    assert skipped_sources(active) == []


def test_reading_skipped_sources_does_not_change_the_file(tmp_path: Path) -> None:
    active = tmp_path / "active_sources.txt"
    active.write_text("jsearch\n")
    skipped_sources(active)
    assert active.read_text() == "jsearch\n"


def test_source_is_configured_follows_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RAPIDAPI_KEY", raising=False)
    monkeypatch.delenv("JOBS_API14_KEY", raising=False)
    monkeypatch.setenv("JSEARCH_API_KEY", "old-key")  # does not carry over
    assert source_is_configured("jobs-api14") is False
    monkeypatch.setenv("RAPIDAPI_KEY", "k")
    assert source_is_configured("jobs-api14") is True
    assert source_is_configured("jsearch") is False  # retired: not a registered source
    assert source_is_configured("not-a-source") is False


def test_no_rewrite_helper_exists() -> None:
    """The reversed design (an automatic swap) must not come back unnoticed."""
    assert not hasattr(registry, "replace_retired_sources")
