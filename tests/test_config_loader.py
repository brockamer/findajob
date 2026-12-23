"""Tests for findajob.config_loader."""

from __future__ import annotations

from datetime import date

import pytest
import yaml

from findajob import config_loader
from findajob.config_loader import (
    ConfigError,
    is_company_of_interest,
    load_companies_of_interest,
    parse_target_companies_tier1,
)


class TestParseTargetCompaniesTier1:
    """#211 — parser moved from findajob.onboarding.injector.derive_companies_of_interest."""

    def test_strips_bullets_and_commentary(self):
        md = (
            "## Tier 1 — Active Focus\n"
            "- Acme Corp\n"
            "- Example Industries — would take a role there today\n"
            "- Sample Systems (public benefit corp)\n"
        )
        assert parse_target_companies_tier1(md) == ["Acme Corp", "Example Industries", "Sample Systems"]

    def test_ignores_tier2_and_beyond(self):
        md = (
            "## Tier 1 — Active Focus\n- A\n- B\n\n"
            "## Tier 2 — Strong Interest\n- C\n- D\n\n"
            "## Tier 3 — Opportunistic\n- E\n"
        )
        assert parse_target_companies_tier1(md) == ["A", "B"]

    def test_handles_star_bullets_and_numbered(self):
        md = "## Tier 1 — Active Focus\n* Alpha Co\n1. Beta Inc\n- Gamma LLC\n"
        assert parse_target_companies_tier1(md) == ["Alpha Co", "Beta Inc", "Gamma LLC"]

    def test_returns_empty_list_when_no_tier1(self):
        assert parse_target_companies_tier1("## Tier 2\n- Z\n") == []

    def test_case_insensitive_tier1_heading(self):
        # Heading regex tolerates `Tier 1` / `tier 1` / `TIER 1` / spacing variations
        assert parse_target_companies_tier1("## TIER 1\n- X\n") == ["X"]
        assert parse_target_companies_tier1("## tier1\n- Y\n") == ["Y"]

    def test_empty_input(self):
        assert parse_target_companies_tier1("") == []

    def test_parses_markdown_table(self):
        md = (
            "## Tier 1 — Dream Jobs\n"
            "| Company | HQ | Why Strong Fit |\n"
            "|---|---|---|\n"
            "| Plaud | Mountain View, CA | hardware NPI fit |\n"
            "| Meta | Menlo Park, CA | former employer |\n"
            "| CoreWeave | Roseland, NJ | GPU fleet ops |\n"
        )
        assert parse_target_companies_tier1(md) == ["Plaud", "Meta", "CoreWeave"]

    def test_table_strips_first_cell_commentary(self):
        # Commentary stripper applies inside the first cell too.
        md = (
            "## Tier 1\n"
            "| Company | HQ |\n"
            "|---|---|\n"
            "| Amazon (AWS) | Seattle, WA |\n"
            "| Example Co — known contact | Remote |\n"
        )
        assert parse_target_companies_tier1(md) == ["Amazon", "Example Co"]

    def test_table_stops_at_next_h2(self):
        md = (
            "## Tier 1\n"
            "| Company | HQ |\n"
            "|---|---|\n"
            "| A | X |\n"
            "| B | Y |\n"
            "\n"
            "## Tier 2\n"
            "| Company | HQ |\n"
            "|---|---|\n"
            "| C | Z |\n"
        )
        assert parse_target_companies_tier1(md) == ["A", "B"]

    def test_mixed_bullets_and_table(self):
        md = "## Tier 1\n- Alpha Co\n\n| Company | HQ |\n|---|---|\n| Beta Inc | NYC |\n\n- Gamma LLC\n"
        assert parse_target_companies_tier1(md) == ["Alpha Co", "Beta Inc", "Gamma LLC"]

    def test_table_without_separator_treats_all_rows_as_body(self):
        # Non-standard table (no separator row) — every `| ... |` line is
        # treated as a body row. Caller responsibility to keep target files
        # well-formed.
        md = "## Tier 1\n| Plaud |\n| Meta |\n"
        assert parse_target_companies_tier1(md) == ["Plaud", "Meta"]

    def test_slash_joiner_splits_into_multiple_names(self):
        # ` / ` with surrounding whitespace is the operator's "either/or"
        # shorthand. Without the split, neither "Google" nor "DeepMind" would
        # substring-match real-world input via is_company_of_interest.
        md = "## Tier 1\n- Google / DeepMind\n"
        assert parse_target_companies_tier1(md) == ["Google", "DeepMind"]

    def test_slash_joiner_splits_in_table(self):
        md = "## Tier 1\n| Company | HQ |\n|---|---|\n| Google / DeepMind | Mountain View, CA |\n"
        assert parse_target_companies_tier1(md) == ["Google", "DeepMind"]

    def test_slash_joiner_three_way(self):
        md = "## Tier 1\n- Google / DeepMind / OpenAI\n"
        assert parse_target_companies_tier1(md) == ["Google", "DeepMind", "OpenAI"]

    def test_slash_without_surrounding_whitespace_is_not_split(self):
        # Slashes without surrounding spaces are part of the intentional name
        # (e.g., a stock ticker or hyphenated brand). Leave untouched.
        md = "## Tier 1\n- S&P/TSX\n- Boeing/Northrop Grumman\n"
        assert parse_target_companies_tier1(md) == ["S&P/TSX", "Boeing/Northrop Grumman"]

    def test_ampersand_joined_names_pass_through(self):
        # ` & ` is too common in real company names (Procter & Gamble, Johnson
        # & Johnson, Black & Decker) to split. Leave untouched.
        md = "## Tier 1\n- Procter & Gamble\n- Johnson & Johnson\n- Black & Decker\n"
        assert parse_target_companies_tier1(md) == [
            "Procter & Gamble",
            "Johnson & Johnson",
            "Black & Decker",
        ]

    def test_slash_joiner_strips_commentary_before_split(self):
        # Commentary stripper runs first (cuts trailing "— note" / " (note)"),
        # then the slash split runs on the remaining name portion.
        md = "## Tier 1\n- Google / DeepMind — both score TPU work\n"
        assert parse_target_companies_tier1(md) == ["Google", "DeepMind"]


class TestLoadCompaniesOfInterest:
    def test_loads_from_fixture(self):
        result = load_companies_of_interest()
        assert isinstance(result, frozenset)
        assert "meta" in result
        assert "google" in result
        assert "openai" in result

    def test_lowercases_entries(self):
        result = load_companies_of_interest()
        assert all(c == c.lower() for c in result)

    def test_caches_result(self):
        result1 = load_companies_of_interest()
        result2 = load_companies_of_interest()
        assert result1 is result2  # same object — cache hit


class TestIsCompanyOfInterest:
    @pytest.mark.parametrize(
        "company",
        ["Meta", "meta", "META", "Meta Platforms, Inc.", "Google Cloud", "OpenAI Research"],
    )
    def test_positive_substring_clear(self, company):
        assert is_company_of_interest(company) is True

    @pytest.mark.parametrize(
        "company",
        ["Walmart", "Starbucks", "Acme Corp", "Random Startup LLC"],
    )
    def test_negative(self, company):
        assert is_company_of_interest(company) is False

    def test_empty_string(self):
        assert is_company_of_interest("") is False

    def test_none(self):
        # Typed as str but guard handles falsy
        assert is_company_of_interest(None) is False  # type: ignore[arg-type]


class TestLoadHardRejectRules:
    def test_returns_two_regexes(self):
        reject_re, suppressor_re = config_loader.load_hard_reject_rules()
        assert reject_re.search("Software Engineer") is not None
        assert suppressor_re is not None  # fixture has suppressors

    def test_matches_across_categories(self):
        reject_re, _ = config_loader.load_hard_reject_rules()
        # software category
        assert reject_re.search("Senior Software Engineer") is not None
        assert reject_re.search("SWE II") is not None
        # healthcare category
        assert reject_re.search("Registered Nurse") is not None
        # sales category
        assert reject_re.search("Enterprise Account Executive") is not None

    def test_no_match_for_in_domain_title(self):
        reject_re, _ = config_loader.load_hard_reject_rules()
        assert reject_re.search("Data Center Operations Engineer") is None

    def test_suppressor_compiled(self):
        _, suppressor_re = config_loader.load_hard_reject_rules()
        assert suppressor_re.search("Data Center Security Analyst") is not None
        assert suppressor_re.search("Datacenter NOC") is not None
        assert suppressor_re.search("Security Analyst") is None  # no DC context

    def test_caches_result(self):
        r1 = config_loader.load_title_rules()
        config_loader.load_hard_reject_rules()
        r2 = config_loader.load_title_rules()
        assert r1 is r2  # cache hit returns same tuple


class TestLoadInDomainRules:
    def test_positive_matches(self):
        in_domain_re, _ = config_loader.load_in_domain_rules()
        assert in_domain_re.search("Data Center Operations Engineer") is not None
        assert in_domain_re.search("NPI Manager") is not None
        assert in_domain_re.search("Operational Readiness Lead") is not None

    def test_positive_misses_out_of_domain(self):
        in_domain_re, _ = config_loader.load_in_domain_rules()
        assert in_domain_re.search("Software Engineer") is None
        assert in_domain_re.search("Account Executive") is None

    def test_poison_compiled(self):
        _, poison_re = config_loader.load_in_domain_rules()
        assert poison_re is not None
        assert poison_re.search("Data Center Workplace Services Manager") is not None
        assert poison_re.search("Custodial Lead") is not None
        assert poison_re.search("Data Center Operations") is None  # no poison term

    def test_caches_result(self):
        r1 = config_loader.load_in_domain_rules()
        r2 = config_loader.load_in_domain_rules()
        assert r1 is r2


class TestMissingFiles:
    def test_missing_rules_file_returns_never_match(self, monkeypatch, tmp_path):
        monkeypatch.setattr(config_loader, "_RULES_PATH", tmp_path / "does-not-exist.yaml")
        config_loader._reset_cache()
        with pytest.warns(UserWarning, match="prefilter_rules.yaml missing"):
            reject_re, suppressor_re = config_loader.load_hard_reject_rules()
        assert reject_re.search("Software Engineer") is None
        assert reject_re is config_loader._NEVER_MATCH
        assert suppressor_re is None

    def test_missing_in_domain_file_returns_never_match(self, monkeypatch, tmp_path):
        monkeypatch.setattr(config_loader, "_IN_DOMAIN_PATH", tmp_path / "does-not-exist.yaml")
        config_loader._reset_cache()
        with pytest.warns(UserWarning, match="in_domain_patterns.yaml missing"):
            in_domain_re, poison_re = config_loader.load_in_domain_rules()
        assert in_domain_re.search("Data Center Operations") is None
        assert poison_re is None

    def test_missing_target_companies_file_returns_empty(self, monkeypatch, tmp_path):
        monkeypatch.setattr(config_loader, "_TARGET_COMPANIES_PATH", tmp_path / "does-not-exist.md")
        config_loader._reset_cache()
        with pytest.warns(UserWarning, match="target_companies.md missing"):
            result = config_loader.load_companies_of_interest()
        assert result == frozenset()
        assert config_loader.is_company_of_interest("Meta") is False

    def test_target_companies_without_tier1_returns_empty(self, monkeypatch, tmp_path):
        bad = tmp_path / "target_companies.md"
        bad.write_text("# Some Header\n\nNo Tier 1 section here.\n")
        monkeypatch.setattr(config_loader, "_TARGET_COMPANIES_PATH", bad)
        config_loader._reset_cache()
        with pytest.warns(UserWarning, match="no '## Tier 1' section"):
            result = config_loader.load_companies_of_interest()
        assert result == frozenset()

    def test_empty_rules_file(self, monkeypatch, tmp_path):
        empty = tmp_path / "prefilter_rules.yaml"
        empty.write_text("")
        monkeypatch.setattr(config_loader, "_RULES_PATH", empty)
        config_loader._reset_cache()
        with pytest.warns(UserWarning, match="prefilter_rules.yaml is empty"):
            reject_re, _ = config_loader.load_hard_reject_rules()
        assert reject_re.search("anything") is None


class TestMalformedFiles:
    def test_bad_yaml_raises_config_error(self, monkeypatch, tmp_path):
        bad = tmp_path / "prefilter_rules.yaml"
        bad.write_text("hard_rejects: {unclosed")
        monkeypatch.setattr(config_loader, "_RULES_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="YAML parse error"):
            config_loader.load_hard_reject_rules()

    def test_top_level_list_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "prefilter_rules.yaml"
        bad.write_text("- just\n- a\n- list\n")
        monkeypatch.setattr(config_loader, "_RULES_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="top level must be a mapping"):
            config_loader.load_hard_reject_rules()

    def test_hard_rejects_as_list_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "prefilter_rules.yaml"
        bad.write_text("hard_rejects:\n  - '\\bfoo\\b'\n")
        monkeypatch.setattr(config_loader, "_RULES_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="'hard_rejects' must be a mapping"):
            config_loader.load_hard_reject_rules()

    def test_bad_regex_raises_with_pattern(self, monkeypatch, tmp_path):
        bad = tmp_path / "prefilter_rules.yaml"
        bad.write_text("hard_rejects:\n  broken:\n    - '(unclosed'\n")
        monkeypatch.setattr(config_loader, "_RULES_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match=r"invalid regex.*\(unclosed"):
            config_loader.load_hard_reject_rules()

    def test_non_string_pattern_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "prefilter_rules.yaml"
        bad.write_text("hard_rejects:\n  bad:\n    - 42\n")
        monkeypatch.setattr(config_loader, "_RULES_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="pattern in 'bad' is not a string"):
            config_loader.load_hard_reject_rules()

    def test_in_domain_positive_as_dict_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "in_domain_patterns.yaml"
        bad.write_text("positive:\n  nested: value\n")
        monkeypatch.setattr(config_loader, "_IN_DOMAIN_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="'positive' must be a list"):
            config_loader.load_in_domain_rules()


class TestLoadExcludedEmployers:
    """#84 — deterministic company exclusion via excluded_employers.yaml."""

    def test_returns_configured_values(self):
        # Fixture provides exact + regex entries
        exact_set, regex_re = config_loader.load_excluded_employers()
        assert "excluded corp" in exact_set
        assert regex_re is not None
        assert regex_re.search("State of California") is not None

    def test_returns_empty_when_file_missing(self, monkeypatch, tmp_path):
        monkeypatch.setattr(config_loader, "_EXCLUDED_EMPLOYERS_PATH", tmp_path / "missing.yaml")
        config_loader._reset_cache()
        exact_set, regex_re = config_loader.load_excluded_employers()
        assert exact_set == frozenset()
        assert regex_re is None

    def test_empty_lists_returns_empty(self, monkeypatch, tmp_path):
        f = tmp_path / "ee.yaml"
        f.write_text("exact: []\nregex: []\n")
        monkeypatch.setattr(config_loader, "_EXCLUDED_EMPLOYERS_PATH", f)
        config_loader._reset_cache()
        exact_set, regex_re = config_loader.load_excluded_employers()
        assert exact_set == frozenset()
        assert regex_re is None

    def test_exact_lowercased(self, monkeypatch, tmp_path):
        f = tmp_path / "ee.yaml"
        f.write_text('exact:\n  - "MixedCase Corp"\n')
        monkeypatch.setattr(config_loader, "_EXCLUDED_EMPLOYERS_PATH", f)
        config_loader._reset_cache()
        exact_set, _ = config_loader.load_excluded_employers()
        assert "mixedcase corp" in exact_set
        assert "MixedCase Corp" not in exact_set

    def test_exact_as_dict_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "ee.yaml"
        bad.write_text("exact:\n  nested: value\n")
        monkeypatch.setattr(config_loader, "_EXCLUDED_EMPLOYERS_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="'exact' must be a list"):
            config_loader.load_excluded_employers()

    def test_regex_as_dict_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "ee.yaml"
        bad.write_text("regex:\n  nested: value\n")
        monkeypatch.setattr(config_loader, "_EXCLUDED_EMPLOYERS_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="'regex' must be a list"):
            config_loader.load_excluded_employers()

    def test_non_string_exact_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "ee.yaml"
        bad.write_text("exact:\n  - 42\n")
        monkeypatch.setattr(config_loader, "_EXCLUDED_EMPLOYERS_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="exact entry is not a string"):
            config_loader.load_excluded_employers()

    def test_non_string_regex_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "ee.yaml"
        bad.write_text("regex:\n  - 42\n")
        monkeypatch.setattr(config_loader, "_EXCLUDED_EMPLOYERS_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="regex pattern is not a string"):
            config_loader.load_excluded_employers()

    def test_invalid_regex_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "ee.yaml"
        bad.write_text("regex:\n  - '(unclosed'\n")
        monkeypatch.setattr(config_loader, "_EXCLUDED_EMPLOYERS_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match=r"invalid regex.*\(unclosed"):
            config_loader.load_excluded_employers()

    def test_reads_per_call_so_settings_saves_take_effect(self, monkeypatch, tmp_path):
        """#729 — loader is read-per-call (not cached) so /settings/excluded-employers/
        saves take effect on the next request without process restart. Mirrors
        load_reject_reasons (#490)."""
        f = tmp_path / "excluded_employers.yaml"
        f.write_text("exact:\n  - 'First'\n")
        monkeypatch.setattr(config_loader, "_EXCLUDED_EMPLOYERS_PATH", f)
        config_loader._reset_cache()

        exact1, _ = config_loader.load_excluded_employers()
        assert exact1 == frozenset({"first"})

        # Simulate /settings/excluded-employers/ save: rewrite the file.
        f.write_text("exact:\n  - 'Second'\n")
        exact2, _ = config_loader.load_excluded_employers()
        assert exact2 == frozenset({"second"})


class TestLoadRejectReasons:
    """#429 — single source of truth for the reject-reason taxonomy."""

    def test_returns_defaults_when_file_missing(self, monkeypatch, tmp_path):
        monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", tmp_path / "missing.yaml")
        config_loader._reset_cache()
        reasons, title_signal = config_loader.load_reject_reasons()
        assert reasons == config_loader._DEFAULT_REJECT_REASONS
        assert title_signal == config_loader._DEFAULT_TITLE_SIGNAL_REASONS
        # Defaults must be field-agnostic: no operator-domain tokens.
        assert "Too TPM-Heavy" not in reasons
        assert "Too Senior" not in reasons

    def test_reads_configured_values(self, monkeypatch, tmp_path):
        f = tmp_path / "reject_reasons.yaml"
        f.write_text(
            'reasons:\n  - "Skills Gap"\n  - "Wrong Shift"\n  - "Other"\ntitle_signal_reasons:\n  - "Skills Gap"\n'
        )
        monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", f)
        config_loader._reset_cache()
        reasons, title_signal = config_loader.load_reject_reasons()
        assert reasons == ("Skills Gap", "Wrong Shift", "Other")
        assert title_signal == frozenset({"Skills Gap"})

    def test_empty_reasons_returns_defaults(self, monkeypatch, tmp_path):
        f = tmp_path / "reject_reasons.yaml"
        f.write_text("reasons: []\n")
        monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", f)
        config_loader._reset_cache()
        reasons, title_signal = config_loader.load_reject_reasons()
        assert reasons == config_loader._DEFAULT_REJECT_REASONS
        assert title_signal == config_loader._DEFAULT_TITLE_SIGNAL_REASONS

    def test_missing_title_signal_returns_empty_frozenset(self, monkeypatch, tmp_path):
        f = tmp_path / "reject_reasons.yaml"
        f.write_text('reasons:\n  - "Skills Mismatch"\n')
        monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", f)
        config_loader._reset_cache()
        reasons, title_signal = config_loader.load_reject_reasons()
        assert reasons == ("Skills Mismatch",)
        assert title_signal == frozenset()

    def test_reasons_as_dict_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "reject_reasons.yaml"
        bad.write_text("reasons:\n  nested: value\n")
        monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="'reasons' must be a list"):
            config_loader.load_reject_reasons()

    def test_title_signal_as_dict_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "reject_reasons.yaml"
        bad.write_text('reasons:\n  - "x"\ntitle_signal_reasons:\n  nested: value\n')
        monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="'title_signal_reasons' must be a list"):
            config_loader.load_reject_reasons()

    def test_non_string_reason_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "reject_reasons.yaml"
        bad.write_text("reasons:\n  - 42\n")
        monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="reasons entry is not a string"):
            config_loader.load_reject_reasons()

    def test_no_cache_picks_up_file_changes(self, monkeypatch, tmp_path):
        """#490: cache removed so /settings/reject-reasons/ saves take
        effect on the next request without a process restart."""
        f = tmp_path / "reject_reasons.yaml"
        f.write_text("reasons:\n  - One\n  - Two\n")
        monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", f)

        reasons1, _ = config_loader.load_reject_reasons()
        assert reasons1 == ("One", "Two")

        f.write_text("reasons:\n  - Three\n  - Four\n")
        reasons2, _ = config_loader.load_reject_reasons()
        assert reasons2 == ("Three", "Four")  # No _reset_cache() call needed


class TestSaveRejectReasons:
    """#490: writer for `config/reject_reasons.yaml`."""

    def test_atomic_roundtrip(self, monkeypatch, tmp_path):
        f = tmp_path / "reject_reasons.yaml"
        monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", f)

        config_loader.save_reject_reasons(("Alpha", "Beta", "Gamma"), frozenset({"Alpha"}))
        reasons, title_signal = config_loader.load_reject_reasons()
        assert reasons == ("Alpha", "Beta", "Gamma")
        assert title_signal == frozenset({"Alpha"})

    def test_rejects_empty_reasons(self, monkeypatch, tmp_path):
        f = tmp_path / "reject_reasons.yaml"
        monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", f)
        with pytest.raises(ConfigError, match="non-empty"):
            config_loader.save_reject_reasons((), frozenset())

    def test_rejects_empty_after_strip(self, monkeypatch, tmp_path):
        f = tmp_path / "reject_reasons.yaml"
        monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", f)
        with pytest.raises(ConfigError, match="non-empty|empty"):
            config_loader.save_reject_reasons(("",), frozenset())

    def test_rejects_comma_in_reason(self, monkeypatch, tmp_path):
        f = tmp_path / "reject_reasons.yaml"
        monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", f)
        with pytest.raises(ConfigError, match="comma"):
            config_loader.save_reject_reasons(("Skills, mismatch",), frozenset())

    def test_rejects_title_signal_not_in_reasons(self, monkeypatch, tmp_path):
        f = tmp_path / "reject_reasons.yaml"
        monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", f)
        with pytest.raises(ConfigError, match="title_signal"):
            config_loader.save_reject_reasons(("Alpha",), frozenset({"NotInReasons"}))

    def test_rejects_duplicate_reasons(self, monkeypatch, tmp_path):
        f = tmp_path / "reject_reasons.yaml"
        monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", f)
        with pytest.raises(ConfigError, match="duplicate"):
            config_loader.save_reject_reasons(("Alpha", "Alpha"), frozenset())

    def test_atomic_no_partial_write_on_failure(self, monkeypatch, tmp_path):
        """If os.replace fails mid-write, the original file is left intact."""
        f = tmp_path / "reject_reasons.yaml"
        f.write_text("reasons:\n  - Original\n")
        monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", f)

        def boom(*a, **kw):
            raise OSError("simulated failure")

        monkeypatch.setattr("os.replace", boom)

        with pytest.raises(OSError):
            config_loader.save_reject_reasons(("New",), frozenset())

        assert "Original" in f.read_text()

    def test_strips_whitespace(self, monkeypatch, tmp_path):
        f = tmp_path / "reject_reasons.yaml"
        monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", f)
        config_loader.save_reject_reasons(("  Padded  ",), frozenset({"  Padded  "}))
        reasons, title_signal = config_loader.load_reject_reasons()
        assert reasons == ("Padded",)
        assert title_signal == frozenset({"Padded"})


class TestScorerScope:
    """#1337: `scorer_scope` maps each reject reason to role, company or none."""

    @staticmethod
    def _point(monkeypatch, tmp_path, text=None):
        f = tmp_path / "reject_reasons.yaml"
        if text is not None:
            f.write_text(text)
        monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", f)
        return f

    def test_scopes_constant(self):
        assert config_loader.SCORER_SCOPES == ("role", "company", "none")

    def test_shipped_default_table(self):
        d = config_loader._DEFAULT_SCORER_SCOPE
        for label in ("Not relevant", "Skills Mismatch", "Not a good fit", "Low Fit Score"):
            assert d[label] == "role"
        assert d["Company Not a Fit"] == "company"
        for label in ("Geography", "Compensation", "Company passed", "Stale/Closed", "Already Applied", "Other"):
            assert d[label] == "none"

    def test_missing_file_returns_defaults(self, monkeypatch, tmp_path):
        self._point(monkeypatch, tmp_path)
        scopes = config_loader.load_scorer_scopes()
        assert set(scopes) == set(config_loader._DEFAULT_REJECT_REASONS) | {"Low Fit Score"}
        assert scopes["Skills Mismatch"] == "role"
        assert scopes["Company Not a Fit"] == "company"
        assert scopes["Geography"] == "none"
        assert scopes["Other"] == "none"

    def test_explicit_entry_overrides_default_and_unknown_is_none(self, monkeypatch, tmp_path):
        self._point(
            monkeypatch,
            tmp_path,
            "reasons:\n  - Skills Mismatch\n  - Too Senior\n  - Wrong Employer\n"
            'scorer_scope:\n  "Skills Mismatch": none\n  "Wrong Employer": company\n',
        )
        scopes = config_loader.load_scorer_scopes()
        assert scopes == {"Skills Mismatch": "none", "Too Senior": "none", "Wrong Employer": "company"}

    def test_entry_for_label_not_in_reasons_is_ignored_by_load(self, monkeypatch, tmp_path):
        self._point(monkeypatch, tmp_path, "reasons:\n  - Alpha\nscorer_scope:\n  Ghost: role\n")
        assert config_loader.load_scorer_scopes() == {"Alpha": "none"}

    def test_bad_value_raises(self, monkeypatch, tmp_path):
        self._point(monkeypatch, tmp_path, "reasons:\n  - Alpha\nscorer_scope:\n  Alpha: sideways\n")
        with pytest.raises(ConfigError, match="scorer_scope"):
            config_loader.load_scorer_scopes()

    def test_non_mapping_scorer_scope_raises(self, monkeypatch, tmp_path):
        self._point(monkeypatch, tmp_path, "reasons:\n  - Alpha\nscorer_scope:\n  - role\n")
        with pytest.raises(ConfigError, match="scorer_scope"):
            config_loader.load_scorer_scopes()

    def test_unscoped_lists_only_custom_labels_without_entry(self, monkeypatch, tmp_path):
        self._point(
            monkeypatch,
            tmp_path,
            "reasons:\n  - Skills Mismatch\n  - Geography\n  - Too Senior\n  - Shift Wrong\n  - Pay Band Wrong\n"
            "scorer_scope:\n  Shift Wrong: none\n",
        )
        assert config_loader.unscoped_reject_reasons() == ("Too Senior", "Pay Band Wrong")

    def test_unscoped_empty_for_shipped_defaults(self, monkeypatch, tmp_path):
        self._point(monkeypatch, tmp_path)
        assert config_loader.unscoped_reject_reasons() == ()

    def test_load_reject_reasons_stays_two_tuple(self, monkeypatch, tmp_path):
        self._point(monkeypatch, tmp_path, "reasons:\n  - Alpha\nscorer_scope:\n  Alpha: role\n")
        assert len(config_loader.load_reject_reasons()) == 2

    def test_save_roundtrip_with_scorer_scope(self, monkeypatch, tmp_path):
        self._point(monkeypatch, tmp_path)
        tricky = 'Pay "Band" Wrong'
        config_loader.save_reject_reasons(
            ("Alpha", tricky, "Gamma"),
            frozenset({"Alpha"}),
            scorer_scope={"Alpha": "role", tricky: "company", "Gamma": "none"},
        )
        assert config_loader.load_scorer_scopes() == {"Alpha": "role", tricky: "company", "Gamma": "none"}
        assert config_loader.unscoped_reject_reasons() == ()

    def test_save_without_scorer_scope_keeps_surviving_entries_and_drops_removed(self, monkeypatch, tmp_path):
        f = self._point(
            monkeypatch,
            tmp_path,
            "reasons:\n  - Alpha\n  - Beta\n  - Gamma\nscorer_scope:\n  Alpha: role\n  Beta: company\n  Gamma: none\n",
        )
        config_loader.save_reject_reasons(("Alpha", "Gamma", "Delta"), frozenset())
        assert "Beta" not in f.read_text()
        assert config_loader.load_scorer_scopes() == {"Alpha": "role", "Gamma": "none", "Delta": "none"}
        assert config_loader.unscoped_reject_reasons() == ("Delta",)

    def test_save_without_scorer_scope_and_no_file_writes_no_scope_block(self, monkeypatch, tmp_path):
        f = self._point(monkeypatch, tmp_path)
        config_loader.save_reject_reasons(("Alpha",), frozenset())
        assert "scorer_scope" not in f.read_text()

    def test_save_replaces_scope_when_given(self, monkeypatch, tmp_path):
        self._point(
            monkeypatch,
            tmp_path,
            "reasons:\n  - Alpha\n  - Beta\nscorer_scope:\n  Alpha: role\n  Beta: role\n",
        )
        config_loader.save_reject_reasons(("Alpha", "Beta"), frozenset(), scorer_scope={"Beta": "company"})
        assert config_loader.load_scorer_scopes() == {"Alpha": "none", "Beta": "company"}

    def test_save_rejects_scope_key_not_in_reasons_and_leaves_file(self, monkeypatch, tmp_path):
        original = "reasons:\n  - Alpha\n"
        f = self._point(monkeypatch, tmp_path, original)
        with pytest.raises(ConfigError, match="scorer_scope"):
            config_loader.save_reject_reasons(("Alpha",), frozenset(), scorer_scope={"Ghost": "role"})
        assert f.read_text() == original

    def test_save_rejects_bad_scope_value_and_leaves_file(self, monkeypatch, tmp_path):
        original = "reasons:\n  - Alpha\n"
        f = self._point(monkeypatch, tmp_path, original)
        with pytest.raises(ConfigError, match="scorer_scope"):
            config_loader.save_reject_reasons(("Alpha",), frozenset(), scorer_scope={"Alpha": "sideways"})
        assert f.read_text() == original

    def test_save_without_scope_over_malformed_scope_raises_and_leaves_file(self, monkeypatch, tmp_path):
        """Dropping a broken block would revert the operator's answers to defaults."""
        original = "reasons:\n  - Alpha\nscorer_scope:\n  Alpha: sideways\n"
        f = self._point(monkeypatch, tmp_path, original)
        with pytest.raises(ConfigError, match="scorer_scope"):
            config_loader.save_reject_reasons(("Alpha",), frozenset())
        assert f.read_bytes() == original.encode()

    def test_explicit_scope_save_over_malformed_file_fixes_it(self, monkeypatch, tmp_path):
        f = self._point(monkeypatch, tmp_path, "reasons:\n  - Alpha\nscorer_scope:\n  Alpha: sideways\n")
        config_loader.save_reject_reasons(("Alpha",), frozenset(), scorer_scope={"Alpha": "role"})
        assert "sideways" not in f.read_text()
        assert config_loader.load_scorer_scopes() == {"Alpha": "role"}

    def test_save_strips_scorer_scope_keys(self, monkeypatch, tmp_path):
        self._point(monkeypatch, tmp_path)
        config_loader.save_reject_reasons(("Alpha",), frozenset(), scorer_scope={" Alpha ": "company"})
        assert config_loader.load_scorer_scopes() == {"Alpha": "company"}


class TestAddPrefilterTitlePattern:
    """#653 — append a single title regex to `config/prefilter_rules.yaml`.

    Used by the per-row 'Add exclusion rule' affordance (POST /board/jobs/{fp}/exclude
    with locus=title). Append-one semantics (not replace-all) because the route
    has exactly one new pattern to commit; loading the existing file just to pass
    the full list back through `save_excluded_employers` would be churn.
    """

    def test_creates_file_when_missing(self, monkeypatch, tmp_path):
        f = tmp_path / "prefilter_rules.yaml"
        monkeypatch.setattr(config_loader, "_RULES_PATH", f)
        config_loader.add_prefilter_title_pattern(r"\bsales\s+engineer\b")
        import yaml as _yaml

        data = _yaml.safe_load(f.read_text())
        assert data["hard_rejects"]["operator_added"] == [r"\bsales\s+engineer\b"]

    def test_appends_to_existing_category(self, monkeypatch, tmp_path):
        f = tmp_path / "prefilter_rules.yaml"
        f.write_text("hard_rejects:\n  operator_added:\n    - '\\bfoo\\b'\n")
        monkeypatch.setattr(config_loader, "_RULES_PATH", f)
        config_loader.add_prefilter_title_pattern(r"\bbar\b")
        import yaml as _yaml

        data = _yaml.safe_load(f.read_text())
        assert data["hard_rejects"]["operator_added"] == [r"\bfoo\b", r"\bbar\b"]

    def test_preserves_other_categories(self, monkeypatch, tmp_path):
        f = tmp_path / "prefilter_rules.yaml"
        f.write_text(
            "hard_rejects:\n"
            "  spam:\n"
            "    - '\\bjoin our talent network\\b'\n"
            "  sales_bd:\n"
            "    - '\\baccount executive\\b'\n"
            "context_suppressors:\n"
            "  - '\\bsuppress me\\b'\n"
        )
        monkeypatch.setattr(config_loader, "_RULES_PATH", f)
        config_loader.add_prefilter_title_pattern(r"\bnew pattern\b")
        import yaml as _yaml

        data = _yaml.safe_load(f.read_text())
        assert data["hard_rejects"]["spam"] == [r"\bjoin our talent network\b"]
        assert data["hard_rejects"]["sales_bd"] == [r"\baccount executive\b"]
        assert data["hard_rejects"]["operator_added"] == [r"\bnew pattern\b"]
        assert data["context_suppressors"] == [r"\bsuppress me\b"]

    def test_rejects_empty_pattern(self, monkeypatch, tmp_path):
        f = tmp_path / "prefilter_rules.yaml"
        monkeypatch.setattr(config_loader, "_RULES_PATH", f)
        with pytest.raises(ConfigError, match="non-empty|empty"):
            config_loader.add_prefilter_title_pattern("   ")

    def test_rejects_uncompilable_regex(self, monkeypatch, tmp_path):
        f = tmp_path / "prefilter_rules.yaml"
        monkeypatch.setattr(config_loader, "_RULES_PATH", f)
        with pytest.raises(ConfigError, match="invalid regex"):
            config_loader.add_prefilter_title_pattern("[unclosed")

    def test_rejects_duplicate_in_same_category(self, monkeypatch, tmp_path):
        f = tmp_path / "prefilter_rules.yaml"
        f.write_text("hard_rejects:\n  operator_added:\n    - '\\bfoo\\b'\n")
        monkeypatch.setattr(config_loader, "_RULES_PATH", f)
        with pytest.raises(ConfigError, match="duplicate"):
            config_loader.add_prefilter_title_pattern(r"\bfoo\b")

    def test_strips_whitespace(self, monkeypatch, tmp_path):
        f = tmp_path / "prefilter_rules.yaml"
        monkeypatch.setattr(config_loader, "_RULES_PATH", f)
        config_loader.add_prefilter_title_pattern(r"  \bfoo\b  ")
        import yaml as _yaml

        data = _yaml.safe_load(f.read_text())
        assert data["hard_rejects"]["operator_added"] == [r"\bfoo\b"]

    def test_custom_category(self, monkeypatch, tmp_path):
        f = tmp_path / "prefilter_rules.yaml"
        monkeypatch.setattr(config_loader, "_RULES_PATH", f)
        config_loader.add_prefilter_title_pattern(r"\bfoo\b", category="custom")
        import yaml as _yaml

        data = _yaml.safe_load(f.read_text())
        assert data["hard_rejects"]["custom"] == [r"\bfoo\b"]
        assert "operator_added" not in data["hard_rejects"]

    def test_atomic_no_partial_write_on_failure(self, monkeypatch, tmp_path):
        f = tmp_path / "prefilter_rules.yaml"
        f.write_text("hard_rejects:\n  operator_added:\n    - '\\boriginal\\b'\n")
        monkeypatch.setattr(config_loader, "_RULES_PATH", f)

        def boom(*a, **kw):
            raise OSError("simulated failure")

        monkeypatch.setattr("os.replace", boom)
        with pytest.raises(OSError):
            config_loader.add_prefilter_title_pattern(r"\bnew\b")
        assert "original" in f.read_text()


class TestAddPrefilterTitlePatternLiveCompile:
    """The new pattern must join the live alternation: every hard-reject pattern is wrapped in
    ``(?:...)`` and compiled once with IGNORECASE, so a pattern that only fails there (an inline
    global flag, a named group used twice) would break the whole prefilter at triage."""

    RULES = "hard_rejects:\n  operator_added:\n    - '\\bfoo\\b'\n  spam:\n    - '\\bbar\\b'\n"

    def _point(self, monkeypatch, tmp_path, text=None):
        f = tmp_path / "prefilter_rules.yaml"
        f.write_text(self.RULES if text is None else text)
        monkeypatch.setattr(config_loader, "_RULES_PATH", f)
        config_loader._reset_cache()
        return f

    def test_an_inline_global_flag_is_refused(self, monkeypatch, tmp_path):
        f = self._point(monkeypatch, tmp_path)
        before = f.read_text()
        with pytest.raises(config_loader.PatternError):
            config_loader.add_prefilter_title_pattern("(?i)dock")
        assert f.read_text() == before

    def test_a_named_group_the_file_already_uses_is_refused(self, monkeypatch, tmp_path):
        # Alone, "(?P<x>a)" compiles and joins; it breaks the joined rule only when another
        # rule in the file already names a group "x".
        f = self._point(monkeypatch, tmp_path, "hard_rejects:\n  spam:\n    - '(?P<x>b)'\n")
        before = f.read_text()
        with pytest.raises(config_loader.PatternError):
            config_loader.add_prefilter_title_pattern("(?P<x>a)")
        assert f.read_text() == before

    def test_the_prefilter_still_compiles_and_scores_after_a_refusal(self, monkeypatch, tmp_path):
        from findajob import scorer_prefilter

        f = self._point(monkeypatch, tmp_path)
        with pytest.raises(config_loader.PatternError):
            config_loader.add_prefilter_title_pattern("(?i)dock")
        config_loader._reset_cache()
        reject_re, _ = config_loader.load_hard_reject_rules()
        assert reject_re.search("A Foo Role")
        result, _reason = scorer_prefilter.prefilter_score("Foo Coordinator", "Acme", True)
        assert result is not None and result["relevance_score"] == 1
        assert "dock" not in f.read_text()

    def test_a_normal_pattern_is_still_accepted(self, monkeypatch, tmp_path):
        f = self._point(monkeypatch, tmp_path)
        config_loader.add_prefilter_title_pattern(r"\bdock\s+supervisor\b")
        assert r"dock\s+supervisor" in f.read_text()
        config_loader._reset_cache()
        assert config_loader.load_hard_reject_rules()[0].search("Dock Supervisor")

    @pytest.mark.parametrize("pattern", ["a|", "x*", r"\b\s*\b"])
    def test_a_pattern_that_matches_nothing_in_particular_is_refused(self, monkeypatch, tmp_path, pattern):
        f = self._point(monkeypatch, tmp_path)
        before = f.read_text()
        with pytest.raises(config_loader.PatternError):
            config_loader.add_prefilter_title_pattern(pattern)
        assert f.read_text() == before

    def test_an_uncompilable_pattern_is_the_same_kind_of_refusal(self, monkeypatch, tmp_path):
        self._point(monkeypatch, tmp_path)
        with pytest.raises(config_loader.PatternError):
            config_loader.add_prefilter_title_pattern("[unclosed")

    def test_an_empty_pattern_is_not_a_pattern_error(self, monkeypatch, tmp_path):
        self._point(monkeypatch, tmp_path)
        with pytest.raises(ConfigError) as exc:
            config_loader.add_prefilter_title_pattern("  ")
        assert not isinstance(exc.value, config_loader.PatternError)


class TestAddPrefilterTitlePatternWritesALoadableFile:
    """The writer reads its own text back through the loader's validation before it writes.

    Each case here once produced a file ``load_hard_reject_rules`` refused, or a rule that never
    matched. A refusal is a ``PatternError`` and leaves the file byte for byte as it was.
    """

    RULES = "hard_rejects:\n  operator_added:\n    - '\\bfoo\\b'\n"

    def _point(self, monkeypatch, tmp_path, text=None):
        f = tmp_path / "prefilter_rules.yaml"
        f.write_text(self.RULES if text is None else text)
        monkeypatch.setattr(config_loader, "_RULES_PATH", f)
        config_loader._reset_cache()
        return f

    @pytest.mark.parametrize(
        "pattern",
        [
            "foo\x0cbar",  # a C0 control character
            "foo\x00bar",
            "foo\x7fbar",  # DEL
            "foo\tbar",  # a tab is not printable here either
            "foo\n...\nbar",  # a line that is "..." ends the YAML document
            "foo\n--- bar",  # a line that starts "--- " starts a new document
            "foo\r\nbar",  # CRLF from a textarea: two lines, one rule
            "foo\nbar",
            "foo\x85bar",  # NEL
            "foo\u2028bar",  # line separator
            "foo\u2029bar",  # paragraph separator
            "foo\x0bbar",  # vertical tab
        ],
    )
    def test_a_pattern_with_a_line_break_or_unprintable_character_is_refused(self, monkeypatch, tmp_path, pattern):
        f = self._point(monkeypatch, tmp_path)
        before = f.read_bytes()
        with pytest.raises(config_loader.PatternError):
            config_loader.add_prefilter_title_pattern(pattern)
        assert f.read_bytes() == before
        config_loader._reset_cache()
        config_loader.load_hard_reject_rules()  # still loads

    def test_a_good_pattern_added_beside_a_hand_written_entry_the_yaml_cannot_hold_is_refused(
        self, monkeypatch, tmp_path
    ):
        # A double-quoted "\f" is a valid YAML escape for a form feed. The writer re-emits every
        # entry in single quotes, where a form feed is an unacceptable character: the file would break.
        text = 'hard_rejects:\n  operator_added:\n    - "foo\\fbar"\n'
        f = self._point(monkeypatch, tmp_path, text)
        before = f.read_bytes()
        with pytest.raises(config_loader.PatternError):
            config_loader.add_prefilter_title_pattern(r"\bdock\b")
        assert f.read_bytes() == before

    def test_a_text_that_would_not_read_back_as_written_is_refused_and_the_file_is_unchanged(
        self, monkeypatch, tmp_path
    ):
        f = self._point(monkeypatch, tmp_path)
        before = f.read_bytes()
        # An emitter bug that still writes valid YAML and a valid regex, but not the rule that was
        # meant (here, upper-cased): the text parses and compiles, and reads back as other rules.
        monkeypatch.setattr(config_loader, "_yaml_scalar", lambda s: "'" + s.upper() + "'")
        with pytest.raises(config_loader.PatternError):
            config_loader.add_prefilter_title_pattern(r"\bdock\b")
        assert f.read_bytes() == before

    def test_a_normal_pattern_is_accepted_and_the_file_loads_with_every_rule(self, monkeypatch, tmp_path):
        f = self._point(monkeypatch, tmp_path, self.RULES + "context_suppressors:\n  - '\\bkeep me\\b'\n")
        config_loader.add_prefilter_title_pattern(r"\bdock\s+supervisor\b")
        import yaml as _yaml

        data = _yaml.safe_load(f.read_text())
        assert data["hard_rejects"]["operator_added"] == [r"\bfoo\b", r"\bdock\s+supervisor\b"]
        assert data["context_suppressors"] == [r"\bkeep me\b"]
        config_loader._reset_cache()
        reject_re, suppressor_re = config_loader.load_hard_reject_rules()
        assert reject_re.search("Dock Supervisor") and reject_re.search("Foo")
        assert suppressor_re is not None

    def test_a_pattern_with_a_single_quote_and_non_ascii_text_still_round_trips(self, monkeypatch, tmp_path):
        f = self._point(monkeypatch, tmp_path)
        config_loader.add_prefilter_title_pattern("o'brien\\s+caf\u00e9")
        config_loader._reset_cache()
        assert config_loader.load_hard_reject_rules()[0].search("O'Brien  Caf\u00e9")
        assert "o''brien" in f.read_text(encoding="utf-8")

    def test_an_empty_category_the_file_already_holds_is_written_so_the_loader_reads_it(self, monkeypatch, tmp_path):
        f = self._point(monkeypatch, tmp_path, "hard_rejects:\n  auto_added: []\n  operator_added: []\n")
        config_loader.add_prefilter_title_pattern(r"\bdock\b")
        config_loader._reset_cache()
        assert config_loader.load_hard_reject_rules()[0].search("Dock")
        import yaml as _yaml

        assert _yaml.safe_load(f.read_text())["hard_rejects"]["auto_added"] == []


class TestAppendProfileExcludedCategoryOneLine:
    """A sentence is one line: line breaks and runs of spaces collapse to one space."""

    def test_a_multi_line_entry_cannot_start_a_heading(self, monkeypatch, tmp_path):
        f = tmp_path / "profile.md"
        f.write_text("## Excluded Categories\n\nOld entry.\n\n## Other Section\nKeep.\n")
        monkeypatch.setattr(config_loader, "_PROFILE_PATH", f)
        config_loader.append_profile_excluded_category("Night shifts\r\n## Injected heading\n\n  in a   warehouse")
        text = f.read_text()
        assert "\nNight shifts ## Injected heading in a warehouse\n" in text
        assert [ln for ln in text.split("\n") if ln.startswith("## ")] == ["## Excluded Categories", "## Other Section"]
        assert "Keep." in text

    def test_the_presence_check_reads_the_entry_the_way_the_writer_does(self, monkeypatch, tmp_path):
        f = tmp_path / "profile.md"
        f.write_text("## Excluded Categories\n\nNight shifts in a warehouse\n")
        monkeypatch.setattr(config_loader, "_PROFILE_PATH", f)
        assert config_loader.profile_excluded_category_present("Night shifts\nin  a warehouse")
        with pytest.raises(ConfigError):
            config_loader.append_profile_excluded_category("Night shifts\nin  a warehouse")


class TestPresenceChecks:
    """The read-only duplicate checks the job page uses before it writes."""

    def test_title_pattern_present_uses_the_same_normalisation_as_the_writer(self, monkeypatch, tmp_path):
        f = tmp_path / "prefilter_rules.yaml"
        f.write_text("hard_rejects:\n  operator_added:\n    - '\\bfoo\\b'\n")
        monkeypatch.setattr(config_loader, "_RULES_PATH", f)
        assert config_loader.prefilter_title_pattern_present(r"\bfoo\b")
        assert config_loader.prefilter_title_pattern_present(r"  \bfoo\b  ")
        assert not config_loader.prefilter_title_pattern_present(r"\bfoo\b", category="other")
        assert not config_loader.prefilter_title_pattern_present(r"\bbar\b")

    def test_title_pattern_present_is_false_when_the_file_is_missing(self, monkeypatch, tmp_path):
        monkeypatch.setattr(config_loader, "_RULES_PATH", tmp_path / "nope.yaml")
        assert not config_loader.prefilter_title_pattern_present(r"\bfoo\b")

    def test_excluded_category_present_is_a_substring_check_on_the_section(self, monkeypatch, tmp_path):
        f = tmp_path / "profile.md"
        f.write_text(
            "## Identity\nNight shifts.\n\n## Excluded Categories\nNo night shifts in a warehouse.\n\n## Next\nx\n"
        )
        monkeypatch.setattr(config_loader, "_PROFILE_PATH", f)
        assert config_loader.profile_excluded_category_present(
            "night shifts in a warehouse"
        )  # a substring, any position
        assert not config_loader.profile_excluded_category_present("Night shifts in a warehouse")  # case-sensitive
        assert config_loader.profile_excluded_category_present("night shifts in a warehouse") is True
        assert config_loader.profile_excluded_category_present("No night shifts")
        assert config_loader.profile_excluded_category_present("  No night shifts  ")
        assert not config_loader.profile_excluded_category_present("Night shifts.")  # only in Identity

    def test_excluded_category_present_is_false_without_a_profile_or_section(self, monkeypatch, tmp_path):
        monkeypatch.setattr(config_loader, "_PROFILE_PATH", tmp_path / "profile.md")
        assert not config_loader.profile_excluded_category_present("x")
        (tmp_path / "profile.md").write_text("## Identity\nA person.\n")
        assert not config_loader.profile_excluded_category_present("x")


class TestProfileSectionMissing:
    def test_a_missing_profile_is_a_section_error_and_nothing_is_created(self, monkeypatch, tmp_path):
        f = tmp_path / "profile.md"
        monkeypatch.setattr(config_loader, "_PROFILE_PATH", f)
        with pytest.raises(config_loader.ProfileSectionMissing):
            config_loader.append_profile_excluded_category("anything")
        assert not f.exists()

    def test_a_missing_section_is_a_section_error_and_the_file_is_unchanged(self, monkeypatch, tmp_path):
        f = tmp_path / "profile.md"
        f.write_text("## Identity\nA person.\n")
        monkeypatch.setattr(config_loader, "_PROFILE_PATH", f)
        with pytest.raises(config_loader.ProfileSectionMissing):
            config_loader.append_profile_excluded_category("anything")
        assert f.read_text() == "## Identity\nA person.\n"

    def test_a_duplicate_is_not_a_section_error(self, monkeypatch, tmp_path):
        f = tmp_path / "profile.md"
        f.write_text("## Excluded Categories\n\nAlready here.\n")
        monkeypatch.setattr(config_loader, "_PROFILE_PATH", f)
        with pytest.raises(ConfigError) as exc:
            config_loader.append_profile_excluded_category("Already here.")
        assert not isinstance(exc.value, config_loader.ProfileSectionMissing)


class TestDefaultRejectReasonsIsPublic:
    def test_the_public_name_is_the_private_tuple(self):
        assert config_loader.DEFAULT_REJECT_REASONS is config_loader._DEFAULT_REJECT_REASONS
        assert "Not relevant" in config_loader.DEFAULT_REJECT_REASONS


class TestAppendProfileExcludedCategory:
    """#653 — append a prose entry to the ## Excluded Categories section of profile.md.

    Used by the per-row 'Add exclusion rule' affordance with locus=jd. Each call
    appends a new paragraph (blank-line separated) at the end of the section,
    immediately before the next ## H2 header.
    """

    def test_appends_paragraph_to_section(self, monkeypatch, tmp_path):
        f = tmp_path / "profile.md"
        f.write_text("## Identity\nA person.\n\n## Excluded Categories\nExisting content.\n\n## Next Section\nTail.\n")
        monkeypatch.setattr(config_loader, "_PROFILE_PATH", f)
        config_loader.append_profile_excluded_category("Reject roles that require X.")
        text = f.read_text()
        assert "## Excluded Categories\nExisting content.\n\nReject roles that require X.\n\n## Next Section" in text

    def test_appends_when_section_at_end_of_file(self, monkeypatch, tmp_path):
        f = tmp_path / "profile.md"
        f.write_text("## Identity\nA person.\n\n## Excluded Categories\nExisting content.\n")
        monkeypatch.setattr(config_loader, "_PROFILE_PATH", f)
        config_loader.append_profile_excluded_category("New rule.")
        text = f.read_text()
        assert text.endswith("Existing content.\n\nNew rule.\n")

    def test_appends_when_section_empty(self, monkeypatch, tmp_path):
        f = tmp_path / "profile.md"
        f.write_text("## Excluded Categories\n\n## Next Section\nTail.\n")
        monkeypatch.setattr(config_loader, "_PROFILE_PATH", f)
        config_loader.append_profile_excluded_category("First entry.")
        text = f.read_text()
        assert "## Excluded Categories\n\nFirst entry.\n\n## Next Section" in text

    def test_rejects_empty_entry(self, monkeypatch, tmp_path):
        f = tmp_path / "profile.md"
        f.write_text("## Excluded Categories\n\n")
        monkeypatch.setattr(config_loader, "_PROFILE_PATH", f)
        with pytest.raises(ConfigError, match="non-empty|empty"):
            config_loader.append_profile_excluded_category("   ")

    def test_rejects_when_profile_missing(self, monkeypatch, tmp_path):
        f = tmp_path / "profile.md"
        monkeypatch.setattr(config_loader, "_PROFILE_PATH", f)
        with pytest.raises(ConfigError, match="not found|missing|does not exist"):
            config_loader.append_profile_excluded_category("anything")

    def test_rejects_when_section_missing(self, monkeypatch, tmp_path):
        f = tmp_path / "profile.md"
        f.write_text("## Identity\nA person.\n")
        monkeypatch.setattr(config_loader, "_PROFILE_PATH", f)
        with pytest.raises(ConfigError, match="section"):
            config_loader.append_profile_excluded_category("anything")

    def test_strips_whitespace(self, monkeypatch, tmp_path):
        f = tmp_path / "profile.md"
        f.write_text("## Excluded Categories\n\n")
        monkeypatch.setattr(config_loader, "_PROFILE_PATH", f)
        config_loader.append_profile_excluded_category("   Padded entry.   ")
        text = f.read_text()
        assert "Padded entry." in text
        assert "   Padded entry." not in text

    def test_rejects_duplicate_entry(self, monkeypatch, tmp_path):
        f = tmp_path / "profile.md"
        f.write_text("## Excluded Categories\n\nAlready here.\n")
        monkeypatch.setattr(config_loader, "_PROFILE_PATH", f)
        with pytest.raises(ConfigError, match="duplicate|already"):
            config_loader.append_profile_excluded_category("Already here.")

    def test_atomic_no_partial_write_on_failure(self, monkeypatch, tmp_path):
        f = tmp_path / "profile.md"
        f.write_text("## Excluded Categories\n\nOriginal content.\n")
        monkeypatch.setattr(config_loader, "_PROFILE_PATH", f)

        def boom(*a, **kw):
            raise OSError("simulated failure")

        monkeypatch.setattr("os.replace", boom)
        with pytest.raises(OSError):
            config_loader.append_profile_excluded_category("Will not commit.")
        assert "Original content." in f.read_text()
        assert "Will not commit." not in f.read_text()


class TestLoadRankingBoostTerms:
    """#964 — de-field-locked contact-ranking domain-boost terms."""

    def test_returns_empty_when_file_missing_and_no_warning(self, monkeypatch, tmp_path):
        import warnings

        monkeypatch.setattr(config_loader, "_RANKING_BOOST_TERMS_PATH", tmp_path / "missing.yaml")
        config_loader._reset_cache()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            terms = config_loader.load_ranking_boost_terms()
        assert terms == frozenset()
        # Missing is the intended field-neutral default, not a degradation — stay silent.
        assert [w for w in caught if issubclass(w.category, UserWarning)] == []

    def test_terms_lowercased(self, monkeypatch, tmp_path):
        f = tmp_path / "rbt.yaml"
        f.write_text('terms:\n  - "Widget"\n  - "GADGET Systems"\n')
        monkeypatch.setattr(config_loader, "_RANKING_BOOST_TERMS_PATH", f)
        config_loader._reset_cache()
        assert config_loader.load_ranking_boost_terms() == frozenset({"widget", "gadget systems"})

    def test_empty_terms_returns_empty(self, monkeypatch, tmp_path):
        f = tmp_path / "rbt.yaml"
        f.write_text("terms: []\n")
        monkeypatch.setattr(config_loader, "_RANKING_BOOST_TERMS_PATH", f)
        config_loader._reset_cache()
        assert config_loader.load_ranking_boost_terms() == frozenset()

    def test_terms_not_a_list_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "rbt.yaml"
        bad.write_text("terms:\n  nested: value\n")
        monkeypatch.setattr(config_loader, "_RANKING_BOOST_TERMS_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="'terms' must be a list"):
            config_loader.load_ranking_boost_terms()

    def test_terms_entry_not_a_string_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "rbt.yaml"
        bad.write_text("terms:\n  - 123\n")
        monkeypatch.setattr(config_loader, "_RANKING_BOOST_TERMS_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="not a string"):
            config_loader.load_ranking_boost_terms()


class TestLoadTitleSignalKeywords:
    """#1004 — de-field-locked analyze_feedback title-keyword signals.

    Mirrors the reject_reasons pattern: a non-empty field-neutral default in
    code, optionally overridden by gitignored config (so the analysis still
    works out of the box, unlike the empty-default ranking_boost_terms).
    """

    def test_returns_field_neutral_default_when_file_missing(self, monkeypatch, tmp_path):
        monkeypatch.setattr(config_loader, "_TITLE_SIGNAL_KEYWORDS_PATH", tmp_path / "missing.yaml")
        config_loader._reset_cache()
        kws = config_loader.load_title_signal_keywords()
        assert "manager" in kws  # non-empty, useful default
        assert "data center" not in kws  # no field-specific vocabulary in the default

    def test_config_overrides_default_lowercased(self, monkeypatch, tmp_path):
        f = tmp_path / "tsk.yaml"
        f.write_text('keywords:\n  - "Widget"\n  - "GADGET Systems"\n')
        monkeypatch.setattr(config_loader, "_TITLE_SIGNAL_KEYWORDS_PATH", f)
        config_loader._reset_cache()
        assert config_loader.load_title_signal_keywords() == ("widget", "gadget systems")

    def test_empty_keywords_returns_default(self, monkeypatch, tmp_path):
        f = tmp_path / "tsk.yaml"
        f.write_text("keywords: []\n")
        monkeypatch.setattr(config_loader, "_TITLE_SIGNAL_KEYWORDS_PATH", f)
        config_loader._reset_cache()
        assert "manager" in config_loader.load_title_signal_keywords()

    def test_keywords_not_a_list_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "tsk.yaml"
        bad.write_text("keywords:\n  nested: value\n")
        monkeypatch.setattr(config_loader, "_TITLE_SIGNAL_KEYWORDS_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="'keywords' must be a list"):
            config_loader.load_title_signal_keywords()

    def test_keyword_entry_not_a_string_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "tsk.yaml"
        bad.write_text("keywords:\n  - 123\n")
        monkeypatch.setattr(config_loader, "_TITLE_SIGNAL_KEYWORDS_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="not a string"):
            config_loader.load_title_signal_keywords()


class TestLoadCritiqueThemeStopwords:
    """#995 — config-driven denylist for the critique recurring-themes surface.

    Unlike title_signal_keywords (which REPLACES its default), this loader
    UNIONS the operator's words onto a non-empty field-neutral default of
    artifact-frame vocabulary. A denylist must union: replacing it would let an
    operator who adds one word silently drop the universal frame filters and
    reintroduce the noise the default removes.
    """

    def test_returns_field_neutral_default_when_file_missing_and_no_warning(self, monkeypatch, tmp_path):
        import warnings

        monkeypatch.setattr(config_loader, "_CRITIQUE_THEME_STOPWORDS_PATH", tmp_path / "missing.yaml")
        config_loader._reset_cache()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            words = config_loader.load_critique_theme_stopwords()
        assert "resume" in words  # non-empty artifact-frame default
        assert "cover" in words
        assert "data center" not in words  # no field-specific vocabulary in the default
        # Missing is the intended field-neutral default, not a degradation — stay silent.
        assert [w for w in caught if issubclass(w.category, UserWarning)] == []

    def test_config_unions_with_default_lowercased(self, monkeypatch, tmp_path):
        f = tmp_path / "cts.yaml"
        f.write_text('stopwords:\n  - "Director"\n  - "FORMER"\n')
        monkeypatch.setattr(config_loader, "_CRITIQUE_THEME_STOPWORDS_PATH", f)
        config_loader._reset_cache()
        words = config_loader.load_critique_theme_stopwords()
        assert "director" in words  # operator addition, lowercased
        assert "former" in words
        assert "resume" in words  # UNION: default frame words survive operator override

    def test_empty_stopwords_returns_default(self, monkeypatch, tmp_path):
        f = tmp_path / "cts.yaml"
        f.write_text("stopwords: []\n")
        monkeypatch.setattr(config_loader, "_CRITIQUE_THEME_STOPWORDS_PATH", f)
        config_loader._reset_cache()
        assert "resume" in config_loader.load_critique_theme_stopwords()

    def test_stopwords_not_a_list_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "cts.yaml"
        bad.write_text("stopwords:\n  nested: value\n")
        monkeypatch.setattr(config_loader, "_CRITIQUE_THEME_STOPWORDS_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="'stopwords' must be a list"):
            config_loader.load_critique_theme_stopwords()

    def test_stopword_entry_not_a_string_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "cts.yaml"
        bad.write_text("stopwords:\n  - 123\n")
        monkeypatch.setattr(config_loader, "_CRITIQUE_THEME_STOPWORDS_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="not a string"):
            config_loader.load_critique_theme_stopwords()

    def test_malformed_yaml_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "cts.yaml"
        bad.write_text("stopwords: [unbalanced\n")
        monkeypatch.setattr(config_loader, "_CRITIQUE_THEME_STOPWORDS_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="YAML parse error"):
            config_loader.load_critique_theme_stopwords()

    def test_top_level_not_a_mapping_raises(self, monkeypatch, tmp_path):
        bad = tmp_path / "cts.yaml"
        bad.write_text("- just\n- a\n- list\n")
        monkeypatch.setattr(config_loader, "_CRITIQUE_THEME_STOPWORDS_PATH", bad)
        config_loader._reset_cache()
        with pytest.raises(ConfigError, match="top level must be a mapping"):
            config_loader.load_critique_theme_stopwords()


class TestRejectReasonAlias:
    """#1401: "Low Fit Score" was renamed "Not a good fit"; the old label keeps its meaning.

    Stored rows still carry the old label, and a saved reject_reasons.yaml
    never lists it, so the alias is applied when the file is read.
    """

    @staticmethod
    def _point(monkeypatch, tmp_path, text=None):
        f = tmp_path / "reject_reasons.yaml"
        if text is not None:
            f.write_text(text)
        monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", f)
        return f

    def test_alias_table(self):
        assert config_loader.REJECT_REASON_ALIASES == {"Low Fit Score": "Not a good fit"}

    def test_defaults_rename_in_place(self, monkeypatch, tmp_path):
        self._point(monkeypatch, tmp_path)
        reasons, title_signal = config_loader.load_reject_reasons()
        assert reasons[7] == "Not a good fit"
        assert "Low Fit Score" not in reasons
        assert {"Not a good fit", "Low Fit Score"} <= title_signal

    def test_default_scopes_include_the_alias(self, monkeypatch, tmp_path):
        self._point(monkeypatch, tmp_path)
        scopes = config_loader.load_scorer_scopes()
        assert scopes["Not a good fit"] == "role"
        assert scopes["Low Fit Score"] == "role"

    def test_saved_file_gives_the_alias_the_new_labels_title_signal_and_scope(self, monkeypatch, tmp_path):
        self._point(monkeypatch, tmp_path)
        config_loader.save_reject_reasons(
            ("Skills Mismatch", "Not a good fit", "Other"),
            frozenset({"Not a good fit"}),
            scorer_scope={"Not a good fit": "company"},
        )
        reasons, title_signal = config_loader.load_reject_reasons()
        assert reasons == ("Skills Mismatch", "Not a good fit", "Other")
        assert title_signal == frozenset({"Not a good fit", "Low Fit Score"})
        scopes = config_loader.load_scorer_scopes()
        assert scopes["Low Fit Score"] == "company"
        assert scopes["Not a good fit"] == "company"

    def test_new_label_not_title_signal_leaves_the_alias_out(self, monkeypatch, tmp_path):
        self._point(
            monkeypatch, tmp_path, "reasons:\n  - Not a good fit\n  - Other\ntitle_signal_reasons:\n  - Other\n"
        )
        _, title_signal = config_loader.load_reject_reasons()
        assert title_signal == frozenset({"Other"})

    def test_new_label_not_listed_adds_no_alias(self, monkeypatch, tmp_path):
        self._point(monkeypatch, tmp_path, "reasons:\n  - Alpha\ntitle_signal_reasons:\n  - Alpha\n")
        _, title_signal = config_loader.load_reject_reasons()
        assert title_signal == frozenset({"Alpha"})
        assert config_loader.load_scorer_scopes() == {"Alpha": "none"}

    def test_file_that_lists_the_old_label_is_left_as_written(self, monkeypatch, tmp_path):
        self._point(
            monkeypatch,
            tmp_path,
            "reasons:\n  - Not a good fit\n  - Low Fit Score\ntitle_signal_reasons:\n  - Not a good fit\n"
            "scorer_scope:\n  Not a good fit: role\n  Low Fit Score: company\n",
        )
        reasons, title_signal = config_loader.load_reject_reasons()
        assert reasons == ("Not a good fit", "Low Fit Score")
        assert title_signal == frozenset({"Not a good fit"})
        assert config_loader.load_scorer_scopes() == {"Not a good fit": "role", "Low Fit Score": "company"}

    def test_legacy_reject_labels_follow_the_loader_condition(self):
        assert config_loader.legacy_reject_labels(("Not a good fit", "Other")) == ("Low Fit Score",)
        assert config_loader.legacy_reject_labels(("Not a good fit", "Low Fit Score")) == ()
        assert config_loader.legacy_reject_labels(("Other",)) == ()

    def test_save_of_the_loaded_defaults_succeeds_and_writes_no_alias(self, monkeypatch, tmp_path):
        f = self._point(monkeypatch, tmp_path)
        reasons, title_signal = config_loader.load_reject_reasons()
        assert "Low Fit Score" in title_signal
        config_loader.save_reject_reasons(reasons, title_signal)
        assert "Low Fit Score" not in f.read_text()
        reasons2, title_signal2 = config_loader.load_reject_reasons()
        assert reasons2 == reasons
        assert title_signal2 == title_signal

    def test_save_still_rejects_an_unknown_title_signal_label(self, monkeypatch, tmp_path):
        self._point(monkeypatch, tmp_path)
        with pytest.raises(ConfigError, match="not in reasons"):
            config_loader.save_reject_reasons(("Alpha",), frozenset({"Alpha", "Typo Label"}))


# ── Per-rule exceptions (#1537) ───────────────────────────────────────────────

_GRANT_RULE = r"\bprogram\s+director\b"
_OTHER_RULE = r"\bbus\s+driver\b"
_EXC = r"\bgrants?\b"
_GRANT_KEY = ("operator_added", _GRANT_RULE)

_TWO_RULES = f"""\
hard_rejects:
  operator_added:
    - '{_GRANT_RULE}'
    - '{_OTHER_RULE}'
"""

_NARROWED = (
    _TWO_RULES
    + f"""\
rule_exceptions:
  - category: 'operator_added'
    pattern: '{_GRANT_RULE}'
    except:
      - '{_EXC}'
"""
)


@pytest.fixture
def rules_file(tmp_path, monkeypatch):
    path = tmp_path / "prefilter_rules.yaml"
    path.write_text(_TWO_RULES)
    monkeypatch.setattr(config_loader, "_RULES_PATH", path)
    config_loader._reset_cache()
    yield path
    config_loader._reset_cache()


class TestRuleExceptionsLoad:
    def test_a_file_without_the_key_loads_as_before(self, rules_file):
        reject_re, suppressor_re, narrowed = config_loader.load_title_rules()
        assert (reject_re, suppressor_re) == config_loader.load_hard_reject_rules()
        assert reject_re.pattern == f"(?:{_GRANT_RULE})|(?:{_OTHER_RULE})"
        assert narrowed is None
        assert config_loader.load_rule_exceptions() == {}

    def test_the_narrowed_rules_split_plain_from_excepted(self, rules_file):
        rules_file.write_text(_NARROWED)
        _, _, narrowed = config_loader.load_title_rules()
        assert narrowed is not None
        assert [r.pattern for r in narrowed.plain] == [f"(?:{_OTHER_RULE})"]
        assert [(r.pattern, [e.pattern for e in es]) for r, es in narrowed.excepted] == [
            (f"(?:{_GRANT_RULE})", [f"(?:{_EXC})"])
        ]
        assert config_loader.load_rule_exceptions() == {_GRANT_KEY: (_EXC,)}

    def test_two_entries_for_one_rule_merge_and_a_padded_rule_still_pairs(self, rules_file):
        rules_file.write_text(
            f"hard_rejects:\n  operator_added:\n    - '  {_GRANT_RULE}'\n"
            "rule_exceptions:\n"
            f"  - {{category: operator_added, pattern: '{_GRANT_RULE} ', except: ['a', 'b']}}\n"
            f"  - {{category: operator_added, pattern: '{_GRANT_RULE}', except: ['b', 'c']}}\n"
        )
        assert config_loader.load_rule_exceptions() == {_GRANT_KEY: ("a", "b", "c")}
        _, _, narrowed = config_loader.load_title_rules()
        assert narrowed is not None and not narrowed.plain and len(narrowed.excepted) == 1

    def test_an_orphan_entry_loads_and_narrows_nothing(self, rules_file):
        rules_file.write_text(_TWO_RULES + "rule_exceptions:\n  - {category: spam, pattern: x, except: [y]}\n")
        assert config_loader.load_title_rules()[2] is None
        assert config_loader.load_rule_exceptions() == {("spam", "x"): ("y",)}

    def test_an_empty_except_counts_as_no_exceptions(self, rules_file):
        rules_file.write_text(
            _TWO_RULES + f"rule_exceptions:\n  - category: operator_added\n    pattern: '{_GRANT_RULE}'\n    except:\n"
        )
        assert config_loader.load_title_rules()[2] is None
        assert config_loader.load_rule_exceptions() == {}
        assert len(config_loader.load_hard_reject_patterns()[0]) == 2
        config_loader.set_title_rule_exceptions("operator_added", _GRANT_RULE, [_EXC])
        assert config_loader.load_rule_exceptions() == {_GRANT_KEY: (_EXC,)}

    def test_rules_that_compile_alone_but_not_together_are_a_config_error(self, rules_file):
        rules_file.write_text("hard_rejects:\n  operator_added:\n    - '(?P<a>x)'\n    - '(?P<a>y)'\n")
        with pytest.raises(ConfigError):
            config_loader.load_title_rules()
        with pytest.raises(ConfigError):
            config_loader.set_title_rule_exceptions("operator_added", "(?P<a>x)", [_EXC])

    @pytest.mark.parametrize(
        "block",
        [
            "rule_exceptions: {a: b}",
            "rule_exceptions: [text]",
            "rule_exceptions: [{category: a, pattern: b}]",
            "rule_exceptions: [{category: a, except: [c]}]",
            "rule_exceptions: [{category: 1, pattern: b, except: [c]}]",
            "rule_exceptions: [{category: a, pattern: 1, except: [c]}]",
            "rule_exceptions: [{category: a, pattern: b, except: c}]",
            "rule_exceptions: [{category: a, pattern: b, except: [1]}]",
            "rule_exceptions: [{category: a, pattern: b, except: ['(']}]",
            "rule_exceptions: [{category: a, pattern: b, except: ['(?i)c']}]",
        ],
    )
    @pytest.mark.parametrize("loader", ["load_title_rules", "load_hard_reject_patterns", "load_rule_exceptions"])
    def test_a_wrong_shape_or_pattern_is_refused_by_every_loader(self, rules_file, block, loader):
        rules_file.write_text(_TWO_RULES + block + "\n")
        with pytest.raises(ConfigError):
            getattr(config_loader, loader)()


class TestTitleRulesDuringAReset:
    """A reset at any moment of a load must not lose a rule's exceptions: that would hide a wanted job for good."""

    TITLE = "Grant Program Director"

    def _hidden(self) -> bool:
        reject_re, _, narrowed = config_loader.load_title_rules()
        assert reject_re.search(self.TITLE)
        return narrowed is None

    @pytest.mark.parametrize("loader", ["load_title_rules", "load_hard_reject_rules"])
    @pytest.mark.parametrize("warm", [True, False])
    def test_a_reset_before_any_line_of_a_load(self, rules_file, loader, warm):
        import sys

        rules_file.write_text(_NARROWED)
        load = getattr(config_loader, loader)
        codes = {config_loader.load_title_rules.__code__, config_loader.load_hard_reject_rules.__code__}

        def run(reset_at):
            config_loader._reset_cache()
            if warm:
                config_loader.load_title_rules()
            seen = 0

            def line(frame, event, arg):
                nonlocal seen
                if event == "line":
                    if seen == reset_at:
                        # As another thread would: not while this one is inside the store.
                        if not config_loader._TITLE_RULES_LOCK.locked():
                            config_loader._reset_cache()
                    seen += 1
                return line

            previous = sys.gettrace()
            sys.settrace(lambda frame, event, arg: line if frame.f_code in codes else None)
            try:
                loaded = load()
            finally:
                sys.settrace(previous)
            return loaded, seen

        lines = run(-1)[1]
        assert lines > 1
        for at in range(lines + 1):
            loaded, _ = run(at)
            assert loaded is not None and loaded[0].search(self.TITLE)
            assert len(loaded) == 2 or loaded[2] is not None
            assert not self._hidden(), f"the exceptions are lost after a reset before line {at}"

    def test_a_load_of_the_old_file_is_not_kept_after_a_reset(self, rules_file, monkeypatch):
        config_loader._reset_cache()
        real = config_loader._safe_load_yaml

        def read_then_the_file_changes(path, label):
            data = real(path, label)
            monkeypatch.setattr(config_loader, "_safe_load_yaml", real)
            rules_file.write_text(_NARROWED)
            config_loader._reset_cache()
            return data

        monkeypatch.setattr(config_loader, "_safe_load_yaml", read_then_the_file_changes)
        assert self._hidden()  # what the file it read says
        assert not self._hidden()

    def test_an_undisturbed_load_is_cached(self, rules_file):
        first = config_loader.load_title_rules()
        assert config_loader.load_title_rules() is first


class TestRuleExceptionsWriters:
    def test_adding_and_removing_another_rule_keeps_them(self, rules_file):
        rules_file.write_text(_NARROWED)
        config_loader.add_prefilter_title_pattern(r"\bline\s+cook\b")
        assert config_loader.load_rule_exceptions() == {_GRANT_KEY: (_EXC,)}
        config_loader.remove_prefilter_title_pattern(_OTHER_RULE)
        assert config_loader.load_rule_exceptions() == {_GRANT_KEY: (_EXC,)}

    def test_removing_the_narrowed_rule_drops_them(self, rules_file):
        rules_file.write_text(_NARROWED)
        config_loader.remove_prefilter_title_pattern(_GRANT_RULE)
        assert config_loader.load_rule_exceptions() == {}
        assert "rule_exceptions" not in rules_file.read_text()

    def test_adding_a_rule_drops_exceptions_left_over_for_it(self, rules_file):
        rules_file.write_text(_NARROWED.replace(f"    - '{_GRANT_RULE}'\n", "", 1))
        assert config_loader.load_rule_exceptions() == {_GRANT_KEY: (_EXC,)}
        config_loader.add_prefilter_title_pattern(_GRANT_RULE)
        assert config_loader.load_rule_exceptions() == {}

    def test_adding_a_twin_of_a_padded_rule_keeps_its_exceptions(self, rules_file):
        rules_file.write_text(_NARROWED.replace(f"    - '{_GRANT_RULE}'", f"    - ' {_GRANT_RULE}'", 1))
        config_loader.add_prefilter_title_pattern(_GRANT_RULE)
        assert config_loader.load_rule_exceptions() == {_GRANT_KEY: (_EXC,)}

    def test_set_replace_and_clear_round_trip(self, rules_file):
        config_loader.set_title_rule_exceptions("operator_added", _GRANT_RULE, [_EXC, _EXC, r"\bO'Brien\b"])
        assert config_loader.load_rule_exceptions() == {_GRANT_KEY: (_EXC, r"\bO'Brien\b")}
        config_loader.set_title_rule_exceptions("operator_added", f" {_GRANT_RULE} ", [r"\bfood\b"])
        assert config_loader.load_rule_exceptions() == {_GRANT_KEY: (r"\bfood\b",)}
        config_loader.set_title_rule_exceptions("operator_added", _GRANT_RULE, [])
        assert config_loader.load_rule_exceptions() == {}
        assert "rule_exceptions" not in rules_file.read_text()
        assert config_loader.load_hard_reject_patterns()[0] == [
            ("operator_added", _GRANT_RULE),
            ("operator_added", _OTHER_RULE),
        ]

    @pytest.mark.parametrize(
        ("category", "pattern"),
        [("spam", _GRANT_RULE), ("operator_added", r"\bnot\s+there\b")],
    )
    def test_the_setter_refuses_an_unknown_rule(self, rules_file, category, pattern):
        with pytest.raises(ConfigError):
            config_loader.set_title_rule_exceptions(category, pattern, [_EXC])
        assert rules_file.read_text() == _TWO_RULES

    @pytest.mark.parametrize("bad", ["", "  ", "x*", r"\b", "(", "(?i)x", "a\nb", "a\tb"])
    def test_the_setter_refuses_an_exception_it_cannot_use(self, rules_file, bad):
        with pytest.raises(config_loader.PatternError):
            config_loader.set_title_rule_exceptions("operator_added", _GRANT_RULE, [_EXC, bad])
        assert rules_file.read_text() == _TWO_RULES

    @pytest.mark.parametrize("stored", ["grant ", "lead|", "x*"])
    def test_the_setter_carries_a_stored_exception_unchanged(self, rules_file, stored):
        rules_file.write_text(_NARROWED.replace(_EXC, stored))
        config_loader.set_title_rule_exceptions("operator_added", _GRANT_RULE, [stored, r" \bfood\b "])
        assert config_loader.load_rule_exceptions() == {_GRANT_KEY: (stored, r"\bfood\b")}

    def test_the_setter_refuses_a_category_that_is_not_text(self, rules_file):
        text = "hard_rejects:\n  2024:\n    - 'nurse'\n"
        rules_file.write_text(text)
        with pytest.raises(ConfigError):
            config_loader.set_title_rule_exceptions(2024, "nurse", [_EXC])  # type: ignore[arg-type]
        assert rules_file.read_text() == text

    def test_a_failed_replace_leaves_the_file_intact(self, rules_file, monkeypatch):
        import os

        def boom(*_args):
            raise OSError("disk")

        monkeypatch.setattr(os, "replace", boom)
        with pytest.raises(OSError):
            config_loader.set_title_rule_exceptions("operator_added", _GRANT_RULE, [_EXC])
        assert rules_file.read_text() == _TWO_RULES
        assert list(rules_file.parent.glob("*.tmp")) == []

    @pytest.mark.parametrize("second", ["add", "set", "remove"])
    def test_a_second_writer_waits_for_the_first(self, rules_file, monkeypatch, second):
        import os
        import threading

        real = os.replace
        inside, release = threading.Event(), threading.Event()

        def slow_replace(src, dst):
            if not inside.is_set():
                inside.set()
                assert release.wait(10)
            real(src, dst)

        monkeypatch.setattr(os, "replace", slow_replace)
        writers = {
            "add": lambda: config_loader.add_prefilter_title_pattern(r"\bline\s+cook\b"),
            "set": lambda: config_loader.set_title_rule_exceptions("operator_added", _GRANT_RULE, [_EXC]),
            "remove": lambda: config_loader.remove_prefilter_title_pattern(_OTHER_RULE),
        }
        first_name = "set" if second != "set" else "add"
        first = threading.Thread(target=writers[first_name])
        other = threading.Thread(target=writers[second])
        first.start()
        assert inside.wait(10)
        other.start()
        other.join(0.3)
        waited = other.is_alive()
        release.set()
        first.join(10)
        other.join(10)
        assert waited
        rules = [p for _, p in config_loader.load_hard_reject_patterns()[0]]
        exceptions = config_loader.load_rule_exceptions()
        if "set" in (first_name, second):
            assert exceptions == {_GRANT_KEY: (_EXC,)}
        if "add" in (first_name, second):
            assert r"\bline\s+cook\b" in rules
        if "remove" in (first_name, second):
            assert _OTHER_RULE not in rules


_EXTRA = (
    _TWO_RULES
    + f"""\
rule_exceptions:
  - category: 'operator_added'
    pattern: '{_GRANT_RULE}'
    except:
      - '{_EXC}'
    note: 'kept from a later version'
    limits: {{since: 2026-01-02, words: [a, b]}}
"""
)
_EXTRA_KEYS = {"note": "kept from a later version", "limits": {"since": date(2026, 1, 2), "words": ["a", "b"]}}


def _entries(path):
    return yaml.safe_load(path.read_text()).get("rule_exceptions", [])


def _extra_of(entry):
    return {k: v for k, v in entry.items() if k not in ("category", "pattern", "except")}


@pytest.fixture
def events(monkeypatch):
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(config_loader, "log_event", lambda name, **kw: seen.append((name, kw)), raising=False)
    return seen


class TestUnknownKeyInAnException:
    """A later version may add a key to an entry: scoring must go on, and a rewrite must keep it."""

    def test_every_loader_ignores_it(self, rules_file, events):
        rules_file.write_text(_EXTRA)
        assert config_loader.load_title_rules()[2] is not None
        assert config_loader.load_rule_exceptions() == {_GRANT_KEY: (_EXC,)}
        assert len(config_loader.load_hard_reject_patterns()[0]) == 2

    def test_it_is_logged_once_per_load(self, rules_file, events):
        rules_file.write_text(_EXTRA)
        for _ in range(3):
            config_loader.load_title_rules()
        assert events == [("rule_exceptions_unknown_key", {"keys": ["limits", "note"]})]
        config_loader._reset_cache()
        config_loader.load_title_rules()
        assert len(events) == 2

    def test_a_file_without_one_logs_nothing(self, rules_file, events):
        rules_file.write_text(_NARROWED)
        config_loader.load_title_rules()
        assert events == []

    def test_a_log_that_cannot_be_written_does_not_stop_the_load(self, rules_file, monkeypatch):
        def boom(*_args, **_kwargs):
            raise OSError("disk")

        monkeypatch.setattr(config_loader, "log_event", boom, raising=False)
        rules_file.write_text(_EXTRA)
        assert config_loader.load_title_rules()[2] is not None

    @pytest.mark.parametrize(
        "write",
        [
            lambda: config_loader.add_prefilter_title_pattern(r"\bline\s+cook\b"),
            lambda: config_loader.remove_prefilter_title_pattern(_OTHER_RULE),
            lambda: config_loader.set_title_rule_exceptions("operator_added", _GRANT_RULE, [r"\bfood\b"]),
            lambda: config_loader.set_title_rule_exceptions("operator_added", _GRANT_RULE, []),
            lambda: config_loader.set_title_rule_exceptions("operator_added", _OTHER_RULE, [r"\bfood\b"]),
        ],
        ids=["add", "remove-another", "replace", "clear", "set-another"],
    )
    def test_a_writer_keeps_it(self, rules_file, write):
        rules_file.write_text(_EXTRA)
        write()
        [entry] = [e for e in _entries(rules_file) if e["pattern"] == _GRANT_RULE]
        assert _extra_of(entry) == _EXTRA_KEYS

    def test_clearing_keeps_it_on_an_entry_with_no_exception(self, rules_file):
        rules_file.write_text(_EXTRA)
        config_loader.set_title_rule_exceptions("operator_added", _GRANT_RULE, [])
        assert config_loader.load_rule_exceptions() == {}
        assert [e["except"] for e in _entries(rules_file)] == [[]]

    def test_two_entries_for_one_rule_both_keep_theirs(self, rules_file):
        rules_file.write_text(
            _EXTRA + f"  - {{category: operator_added, pattern: '{_GRANT_RULE}', except: [z], note: second}}\n"
        )
        config_loader.add_prefilter_title_pattern(r"\bline\s+cook\b")
        assert [_extra_of(e) for e in _entries(rules_file)] == [_EXTRA_KEYS, {"note": "second"}]
        assert config_loader.load_rule_exceptions() == {_GRANT_KEY: (_EXC, "z")}

    def test_removing_the_rule_drops_its_entry(self, rules_file):
        rules_file.write_text(_EXTRA)
        config_loader.remove_prefilter_title_pattern(_GRANT_RULE)
        assert "rule_exceptions" not in rules_file.read_text()

    def test_adding_a_rule_drops_a_left_over_entry(self, rules_file):
        rules_file.write_text(_EXTRA.replace(f"    - '{_GRANT_RULE}'\n", "", 1))
        config_loader.add_prefilter_title_pattern(_GRANT_RULE)
        assert "rule_exceptions" not in rules_file.read_text()
