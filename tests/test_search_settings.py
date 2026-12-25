"""Tests for findajob.search_settings (#1168)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from findajob import search_settings
from findajob.search_settings import DEFAULT, SearchSettings


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    seen: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(search_settings, "log_event", lambda name, **kw: seen.append((name, kw)))
    return seen


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "search_settings.yaml"
    monkeypatch.setattr(search_settings, "_SETTINGS_PATH", path)
    search_settings._reset_cache()
    return path


def _names(events: list[tuple[str, dict[str, Any]]]) -> list[str]:
    return [name for name, _ in events]


def test_default_values_are_todays_behaviour() -> None:
    assert DEFAULT.country == "us"
    assert DEFAULT.experience_levels == ("midSenior", "director")
    assert DEFAULT.employment_types == ("fulltime",)
    assert DEFAULT.extra_abbreviations == ()
    assert DEFAULT.extra_country_level_places == ()
    assert DEFAULT.extra_staffing_firms == ()
    assert DEFAULT.version == (0, 0)


def test_absent_file_gives_default(cfg: Path, events: list) -> None:
    assert not cfg.exists()
    assert search_settings.load() is DEFAULT
    assert events == []


@pytest.mark.parametrize("text", ["", "\n\n", "# only a comment\n", "search:\nduplicate_matching:\n"])
def test_empty_and_comment_only_files_give_default_values(cfg: Path, events: list, text: str) -> None:
    cfg.write_text(text)
    got = search_settings.load()
    assert got == SearchSettings(version=got.version)
    assert events == []


def test_full_valid_file_is_parsed(cfg: Path, events: list) -> None:
    cfg.write_text(
        "search:\n"
        "  country: CA\n"
        "  experience_levels: [director, senior]\n"
        "  employment_types: [fulltime, contract]\n"
        "duplicate_matching:\n"
        "  extra_abbreviations:\n"
        "    coord: coordinator\n"
        "    RN: Registered  Nurse\n"
        "  extra_country_level_places: [Germany, ' Australia ']\n"
        "extra_staffing_firms: ['Example Staffing', 'Other  Recruiters']\n"
    )
    got = search_settings.load()
    assert got.country == "ca"
    assert got.experience_levels == ("director", "senior")
    assert got.employment_types == ("fulltime", "contract")
    assert got.extra_abbreviations == (("coord", "coordinator"), ("rn", "registered nurse"))
    assert got.extra_country_level_places == ("Germany", "Australia")
    assert got.extra_staffing_firms == ("example staffing", "other recruiters")
    assert got.version[1] == cfg.stat().st_size
    assert events == []


def test_empty_list_means_no_filter(cfg: Path, events: list) -> None:
    cfg.write_text("search:\n  experience_levels: []\n  employment_types: []\n")
    got = search_settings.load()
    assert got.experience_levels == ()
    assert got.employment_types == ()
    assert events == []


def test_list_of_only_bad_entries_keeps_default_not_every_level(cfg: Path, events: list) -> None:
    cfg.write_text("search:\n  experience_levels: ['mid senior', 3]\n")
    assert search_settings.load().experience_levels == ("midSenior", "director")
    assert _names(events) == ["search_settings_entry_skipped"] * 2


def test_bad_country_is_skipped_with_event(cfg: Path, events: list) -> None:
    cfg.write_text("search:\n  country: USA\n  employment_types: [contract]\n")
    got = search_settings.load()
    assert got.country == "us"
    assert got.employment_types == ("contract",)
    assert _names(events) == ["search_settings_entry_skipped"]
    assert events[0][1]["key"] == "search.country"


def test_list_given_as_string_is_skipped(cfg: Path, events: list) -> None:
    cfg.write_text("search:\n  experience_levels: director\nextra_staffing_firms: example staffing\n")
    got = search_settings.load()
    assert got.experience_levels == ("midSenior", "director")
    assert got.extra_staffing_firms == ()
    assert [kw["key"] for _, kw in events] == ["search.experience_levels", "extra_staffing_firms"]


def test_bad_abbreviation_key_is_skipped(cfg: Path, events: list) -> None:
    cfg.write_text("duplicate_matching:\n  extra_abbreviations:\n    r n: registered nurse\n    coord: coordinator\n")
    got = search_settings.load()
    assert got.extra_abbreviations == (("coord", "coordinator"),)
    assert _names(events) == ["search_settings_entry_skipped"]


def test_bad_abbreviation_value_is_skipped(cfg: Path, events: list) -> None:
    cfg.write_text("duplicate_matching:\n  extra_abbreviations:\n    coord: 'coordinator!'\n    acct: 5\n")
    assert search_settings.load().extra_abbreviations == ()
    assert _names(events) == ["search_settings_entry_skipped"] * 2


def test_blank_list_entries_are_skipped(cfg: Path, events: list) -> None:
    cfg.write_text("extra_staffing_firms: ['', '  ', Example Staffing]\n")
    assert search_settings.load().extra_staffing_firms == ("example staffing",)
    assert _names(events) == ["search_settings_entry_skipped"]  # one event per key and reason


def test_unknown_keys_are_skipped_with_event(cfg: Path, events: list) -> None:
    cfg.write_text("duplicate_matching:\n  extra_trailing_countries: [germany]\nwhatever: 1\n")
    assert search_settings.load() == SearchSettings(version=search_settings.load().version, country_known=False)
    assert sorted(kw["key"] for _, kw in events) == ["duplicate_matching.extra_trailing_countries", "whatever"]


def test_wrong_type_section_is_skipped(cfg: Path, events: list) -> None:
    cfg.write_text("search: [a, b]\nduplicate_matching: 3\n")
    got = search_settings.load()
    assert got.country == "us"
    assert [kw["key"] for _, kw in events] == ["search", "duplicate_matching"]


@pytest.mark.parametrize(
    "text", ["- a\n- b\n", "just a string\n", "search: [unclosed\n  country: ca\n", "\tbad: tab\n"]
)
def test_unreadable_file_gives_defaults_and_one_event(cfg: Path, events: list, text: str) -> None:
    cfg.write_text(text)
    got = search_settings.load()
    assert got == SearchSettings(version=got.version, country_known=False)
    assert _names(events) == ["search_settings_unreadable"]
    assert "error" in events[0][1]


def test_unreadable_message_says_extras_are_off(cfg: Path, events: list) -> None:
    cfg.write_text("- a\n")
    search_settings.load()
    message = events[0][1]["message"]
    assert "config/search_settings.yaml could not be read" in message
    assert "extra matching entries are off until it is fixed" in message
    assert "built-in defaults" in message


def test_non_utf8_file_is_unreadable(cfg: Path, events: list) -> None:
    cfg.write_bytes(b"search:\n  country: \xff\xfe\n")
    got = search_settings.load()
    assert got.country == "us"
    assert _names(events) == ["search_settings_unreadable"]


def test_events_fire_once_per_version(cfg: Path, events: list) -> None:
    cfg.write_text("- a\n")
    search_settings.load()
    search_settings.load()
    assert _names(events) == ["search_settings_unreadable"]
    cfg.write_text("- a\n- bbbb\n")  # different size: a new version
    search_settings.load()
    search_settings.load()
    assert _names(events) == ["search_settings_unreadable"] * 2


def test_valid_file_is_cached_and_edit_is_picked_up(cfg: Path, events: list) -> None:
    cfg.write_text("search:\n  country: ca\n")
    first = search_settings.load()
    assert search_settings.load() is first
    cfg.write_text("search:\n  country: de\n  employment_types: []\n")  # longer, so a new version
    assert search_settings.load().country == "de"


def test_same_size_rewrite_in_same_mtime_needs_cache_reset(cfg: Path) -> None:
    """Documents the cache key: (mtime_ns, size). Same size and mtime hides an edit until reset."""
    import os

    cfg.write_text("search:\n  country: ca\n")
    stat = cfg.stat()
    assert search_settings.load().country == "ca"
    cfg.write_text("search:\n  country: de\n")  # same length
    os.utime(cfg, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert search_settings.load().country == "ca"
    search_settings._reset_cache()
    assert search_settings.load().country == "de"


def test_file_removed_after_read_gives_default(cfg: Path) -> None:
    cfg.write_text("search:\n  country: ca\n")
    assert search_settings.load().country == "ca"
    cfg.unlink()
    assert search_settings.load() is DEFAULT


def test_module_does_not_import_cleaning() -> None:
    import ast
    import inspect

    imported: set[str] = set()
    for node in ast.walk(ast.parse(inspect.getsource(search_settings))):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported.update(f"{node.module}.{a.name}" for a in node.names)
    assert not {m for m in imported if "cleaning" in m}


def test_example_file_loads_as_the_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Copying config/search_settings.yaml.example unchanged gives today's behaviour."""
    example = Path(__file__).resolve().parent.parent / "config" / "search_settings.yaml.example"
    monkeypatch.setattr(search_settings, "_SETTINGS_PATH", example)
    search_settings._reset_cache()
    loaded = search_settings.load()
    assert loaded.version != (0, 0)
    assert loaded == SearchSettings(version=loaded.version)
    assert loaded.country == DEFAULT.country
    assert loaded.experience_levels == DEFAULT.experience_levels
    assert loaded.employment_types == DEFAULT.employment_types


def test_a_failing_logger_never_breaks_matching(cfg: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A broken file plus an unwritable log must not make normalize() raise."""
    from findajob import cleaning

    def boom(name: str, **kw: Any) -> None:
        raise OSError("log directory is read-only")

    monkeypatch.setattr(search_settings, "log_event", boom)
    cfg.write_text("- a\n")
    assert search_settings.load() == SearchSettings(version=search_settings.load().version, country_known=False)
    cfg.write_text("duplicate_matching:\n  extra_abbreviations: {sr: sister}\n")
    assert cleaning.normalize("Sr Analyst") == "senior analyst"


# ── is the search country known? (#1475) ─────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "",
        "# nothing here\n",
        "search:\n  experience_levels: [senior]\n",
        "search:\n  country: US\n",
        "search:\n  country: de\n",
        "search:\n  country: us\n  contry: de\n",
        "extra_staffing_firms: [Acme Staffing]\n",
    ],
)
def test_the_country_is_known(cfg: Path, events: list, text: str) -> None:
    cfg.write_text(text)
    assert search_settings.load().country_known is True


def test_the_country_is_known_without_a_file(cfg: Path) -> None:
    assert search_settings.load().country_known is True


@pytest.mark.parametrize(
    "text",
    [
        "search:\n  country: Germany\n",
        "search:\n  country: [de]\n",
        "search:\n  contry: de\n",
        "country: de\n",
        "Search:\n  country: de\n",
        "search: de\n",
        "search: no\n",
        "search: []\n",
        "duplicate_matching:\n  country: de\n",
        "search: [unclosed\n",
        "- de\n",
    ],
)
def test_the_country_is_not_known(cfg: Path, events: list, text: str) -> None:
    cfg.write_text(text)
    got = search_settings.load()
    assert (got.country, got.country_known) == ("us", False)
    assert search_settings.load().country_known is False  # the remembered answer too


def test_a_file_that_cannot_be_opened_leaves_the_country_unknown(
    cfg: Path, events: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Locked:
        def stat(self) -> None:
            raise PermissionError("no access")

    monkeypatch.setattr(search_settings, "_SETTINGS_PATH", _Locked())
    assert search_settings.load().country_known is False
