"""Regression tests for src/findajob/cleaning.py — #182 dedup cluster.

Covers three bug modes surfaced during #61 PR-B smoke test:
- A — leading whitespace in title produces different fingerprints
- B — same URL re-ingested produces different fingerprints (location volatility)
- C — LinkedIn ↔ Greenhouse syndication ingested as two rows (coarse location)

Plus broader clean_title / clean_company / fingerprint coverage.
"""

from __future__ import annotations

import pytest

from findajob.cleaning import (
    ABBREVIATIONS,
    clean_company,
    clean_title,
    fingerprint,
    is_coarse_location,
    loose_fingerprint,
    normalize,
    normalize_location,
)

# ── Bug A — title whitespace ────────────────────────────────────────────────


class TestCleanTitleWhitespace:
    def test_leading_space_stripped(self):
        assert clean_title(" Director of Lab Services") == "Director of Lab Services"

    def test_trailing_space_stripped(self):
        assert clean_title("Director of Lab Services ") == "Director of Lab Services"

    def test_leading_nbsp_stripped(self):
        # Non-breaking space (U+00A0) — str.strip() with no args does NOT strip this.
        assert clean_title(" Director of Lab Services") == "Director of Lab Services"

    def test_leading_tab_stripped(self):
        assert clean_title("\tDirector of Lab Services") == "Director of Lab Services"

    def test_internal_whitespace_runs_collapsed(self):
        assert clean_title("Director  of   Lab    Services") == "Director of Lab Services"

    def test_internal_nbsp_collapsed(self):
        assert clean_title("Director of Lab Services") == "Director of Lab Services"

    def test_whitespace_variants_produce_same_fingerprint(self):
        """Bug A: two titles differing only in leading whitespace must dedupe."""
        fp1 = fingerprint(clean_title("Director of Lab Services"), "Nscale", "Barstow, TX")
        fp2 = fingerprint(clean_title(" Director of Lab Services"), "Nscale", "Barstow, TX")
        fp3 = fingerprint(clean_title(" Director of Lab Services"), "Nscale", "Barstow, TX")
        assert fp1 == fp2 == fp3


# ── Bug B — location volatility ─────────────────────────────────────────────


class TestLocationNormalization:
    def test_parenthetical_onsite_stripped(self):
        assert normalize_location("Barstow, TX (On-site)") == normalize_location("Barstow, TX")

    def test_parenthetical_remote_stripped(self):
        assert normalize_location("Austin, TX (Remote)") == normalize_location("Austin, TX")

    def test_parenthetical_hybrid_stripped(self):
        assert normalize_location("Menlo Park, CA (Hybrid)") == normalize_location("Menlo Park, CA")

    def test_trailing_country_us_stripped(self):
        # "Sunnyvale, CA, United States" should match "Sunnyvale, CA"
        assert normalize_location("Sunnyvale, CA, United States") == normalize_location("Sunnyvale, CA")

    def test_trailing_country_us_abbrev_stripped(self):
        assert normalize_location("Sunnyvale, CA, US") == normalize_location("Sunnyvale, CA")

    def test_distinct_cities_remain_distinct(self):
        """Preserve genuine per-location reqs (Data Center Site Manager case)."""
        assert normalize_location("Austin, TX") != normalize_location("Menlo Park, CA")

    def test_empty_location_stable(self):
        assert normalize_location("") == ""
        assert normalize_location("   ") == ""


class TestBugBSameUrlStableFingerprint:
    def test_location_suffix_variance_produces_same_fingerprint(self):
        """Bug B: re-ingest of same URL shouldn't produce new fingerprint when
        only the LinkedIn-appended on-site/remote tag varies."""
        fp_run1 = fingerprint("Director of Lab Services", "Nscale", "Barstow, TX")
        fp_run2 = fingerprint("Director of Lab Services", "Nscale", "Barstow, TX (On-site)")
        assert fp_run1 == fp_run2


# ── Bug C — cross-source syndication with coarse location ──────────────────


class TestCoarseLocationDetector:
    def test_empty_is_coarse(self):
        assert is_coarse_location("")

    def test_country_code_is_coarse(self):
        assert is_coarse_location("US")
        assert is_coarse_location("United States")
        assert is_coarse_location("UK")
        assert is_coarse_location("Canada")

    def test_specific_city_is_not_coarse(self):
        assert not is_coarse_location("Barstow, TX")
        assert not is_coarse_location("Menlo Park, CA")
        assert not is_coarse_location("Sunnyvale, CA, United States")

    def test_country_with_noise_is_still_coarse(self):
        # "US (Remote)" after stripping parenthetical is just "US" — coarse.
        assert is_coarse_location("US (Remote)")


class TestLooseFingerprint:
    def test_same_company_title_produces_same_loose_fp(self):
        fp1 = loose_fingerprint("Data Center Operations Program Manager", "Nscale")
        fp2 = loose_fingerprint("Data Center Operations Program Manager", "Nscale")
        assert fp1 == fp2

    def test_different_titles_produce_different_loose_fps(self):
        fp1 = loose_fingerprint("Data Center Operations Program Manager", "Nscale")
        fp2 = loose_fingerprint("Director of Lab Services", "Nscale")
        assert fp1 != fp2


class TestBugCCrossSourceDedup:
    """LinkedIn syndication of a Greenhouse posting — one side has coarse location."""

    def test_linkedin_specific_vs_greenhouse_coarse_loose_matches(self):
        """LinkedIn says 'Barstow, TX', Greenhouse says 'US' — (company, title) must match."""
        linkedin_loose = loose_fingerprint("Data Center Operations Program Manager", "Nscale")
        greenhouse_loose = loose_fingerprint("Data Center Operations Program Manager", "Nscale")
        assert linkedin_loose == greenhouse_loose

    def test_distinct_cities_do_not_get_loose_matched(self):
        """Same (company, title) but both sides have specific cities — not a candidate
        for Tier 2 loose match. Triage should gate the Tier 2 lookup on coarseness."""
        austin = is_coarse_location("Austin, TX")
        menlo = is_coarse_location("Menlo Park, CA")
        # Both specific → Tier 2 should not be used.
        assert not austin
        assert not menlo


# ── Broader coverage for cleaning primitives ───────────────────────────────


class TestCleanTitleExisting:
    def test_strips_via_dice(self):
        assert clean_title("Director of Lab Services · Jobs via Dice · Austin, TX") == "Director of Lab Services"

    def test_strips_salary_suffix(self):
        assert clean_title("Senior SRE · $180K - $220K · Remote") == "Senior SRE"

    def test_strips_days_ago(self):
        assert clean_title("Staff Engineer · 2 days ago") == "Staff Engineer"


class TestCleanCompany:
    def test_strips_location_suffix(self):
        assert clean_company("Google · Sunnyvale, CA, US") == "Google"

    def test_strips_connections_count(self):
        assert clean_company("Meta · 12 connections") == "Meta"

    def test_empty_returns_empty(self):
        assert clean_company("") == ""


class TestNormalize:
    def test_lowercases(self):
        assert normalize("DIRECTOR OF LAB") == "director of lab"

    def test_collapses_whitespace(self):
        assert normalize("director   of    lab") == "director of lab"

    def test_expands_abbreviations(self):
        assert "senior" in normalize("Sr. Engineer")
        assert "director" in normalize("Dir. of Ops")


# ── Per-instance additions from config/search_settings.yaml (#1168) ─────────


@pytest.fixture
def settings_file(tmp_path, monkeypatch):
    """Point the settings loader at a tmp file; capture the events both modules log."""
    from findajob import search_settings

    events: list[tuple[str, dict]] = []

    def record(name, **kw):
        events.append((name, kw))

    monkeypatch.setattr(search_settings, "log_event", record)
    path = tmp_path / "search_settings.yaml"
    monkeypatch.setattr(search_settings, "_SETTINGS_PATH", path)

    def write(text: str) -> list[tuple[str, dict]]:
        path.write_text(text)
        search_settings._reset_cache()
        return events

    return write


class TestExtraAbbreviations:
    def test_added_short_form_makes_two_spellings_match(self, settings_file):
        assert normalize("Program Coord") != normalize("Program Coordinator")
        settings_file("duplicate_matching:\n  extra_abbreviations:\n    coord: coordinator\n")
        assert normalize("Program Coord") == normalize("Program Coordinator") == "program coordinator"
        assert normalize("Program Coord.") == "program coordinator"
        assert fingerprint("Program Coord", "Acme", "") == fingerprint("Program Coordinator", "Acme", "")

    def test_added_short_form_is_word_bounded(self, settings_file):
        settings_file("duplicate_matching:\n  extra_abbreviations:\n    coord: coordinator\n")
        assert normalize("Coordinator") == "coordinator"
        assert normalize("Subcoord Lead") == "subcoord lead"

    def test_added_short_form_applies_to_company_and_place(self, settings_file):
        settings_file("duplicate_matching:\n  extra_abbreviations:\n    ctr: center\n")
        assert normalize("Example Medical Ctr") == "example medical center"
        assert normalize_location("Ctr City, TX") == "center city tx"

    def test_builtin_token_is_skipped_with_event(self, settings_file):
        before = normalize("Dir of Sales")
        events = settings_file(
            "duplicate_matching:\n  extra_abbreviations:\n    dir: directory\n    coord: coordinator\n"
        )
        assert normalize("Dir of Sales") == before == "director of sales"
        assert normalize("Coord") == "coordinator"
        skipped = [kw for name, kw in events if name == "search_settings_entry_skipped"]
        assert len(skipped) == 1
        assert skipped[0]["key"] == "duplicate_matching.extra_abbreviations"
        assert "dir" in skipped[0]["reason"]

    def test_builtin_token_list_matches_abbreviations(self):
        import re as _re

        from findajob.cleaning import _BUILTIN_ABBREVIATION_TOKENS

        tokens = {_re.fullmatch(r"\\b([a-z]+)(?:\\\.\?)?\\b", p).group(1) for p in ABBREVIATIONS}
        assert tokens == _BUILTIN_ABBREVIATION_TOKENS
        assert len(_BUILTIN_ABBREVIATION_TOKENS) == 16

    def test_edit_is_picked_up_without_restart(self, settings_file):
        settings_file("duplicate_matching:\n  extra_abbreviations:\n    coord: coordinator\n")
        assert normalize("Coord") == "coordinator"
        settings_file("duplicate_matching:\n  extra_abbreviations:\n    acct: accountant\n")
        assert normalize("Coord") == "coord"
        assert normalize("Acct") == "accountant"

    def test_unreadable_file_turns_extras_off(self, settings_file):
        settings_file("duplicate_matching:\n  extra_abbreviations:\n    coord: coordinator\n")
        assert normalize("Coord") == "coordinator"
        events = settings_file("duplicate_matching: [unclosed\n")
        assert normalize("Coord") == "coord"
        assert [n for n, _ in events] == ["search_settings_unreadable"]


class TestExtraCountryLevelPlaces:
    def test_added_place_is_coarse(self, settings_file):
        assert is_coarse_location("Germany") is False
        settings_file("duplicate_matching:\n  extra_country_level_places: [Germany]\n")
        assert is_coarse_location("Germany") is True
        assert is_coarse_location("germany ") is True
        assert is_coarse_location("Berlin, Germany") is False

    def test_added_place_is_matched_after_normalization(self, settings_file):
        settings_file("duplicate_matching:\n  extra_country_level_places: ['United  Arab Emirates (Remote)']\n")
        assert is_coarse_location("United Arab Emirates") is True

    def test_added_place_uses_added_short_forms(self, settings_file):
        settings_file(
            "duplicate_matching:\n"
            "  extra_abbreviations:\n    rep: republic\n"
            "  extra_country_level_places: [Czech Rep]\n"
        )
        assert is_coarse_location("Czech Republic") is True

    def test_builtin_coarse_places_still_coarse(self, settings_file):
        settings_file("duplicate_matching:\n  extra_country_level_places: [Germany]\n")
        for place in ("", "US", "Canada", "UK", "EU", "Europe", "Remote"):
            assert is_coarse_location(place) is True

    def test_trailing_countries_key_is_ignored_with_event(self, settings_file):
        events = settings_file("duplicate_matching:\n  extra_trailing_countries: [Germany]\n")
        assert normalize_location("Berlin, Germany") == "berlin germany"
        skipped = [kw for name, kw in events if name == "search_settings_entry_skipped"]
        assert [kw["key"] for kw in skipped] == ["duplicate_matching.extra_trailing_countries"]


def test_location_gate_reads_only_the_search_country(settings_file):
    """#1217: the gate keeps its own token sets; it must not see the matching lists or cleaning.

    #1475: with no places listed it asks which country findajob searches, and nothing else.
    """
    import inspect
    import re

    from findajob import location_gate

    source = inspect.getsource(location_gate)
    assert "cleaning" not in source
    assert re.findall(r"search_settings\.\w+\(\)", source) == ["search_settings.load()"]
    assert set(re.findall(r"\bsettings\.(\w+)", source)) == {"country", "country_known"}

    settings_file(
        "duplicate_matching:\n  extra_country_level_places: [dublin]\n  extra_abbreviations: {sg: singapore}\n"
    )
    targets = location_gate.load_targets()
    assert targets is not None and targets.assumed
    assert location_gate.location_mismatch("Dublin", targets) is None
    assert location_gate.location_mismatch("Sg", targets) is None
