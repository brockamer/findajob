"""Golden values for the duplicate-matching keys (#1168).

``fingerprint`` / ``loose_fingerprint`` decide which postings count as the same
job, so a change to ``normalize`` or the built-in lists re-hashes every stored
job. These literals were captured from ``findajob.cleaning`` before #1168 and
must hold with no ``config/search_settings.yaml`` (and with any file that adds
nothing). See AGENTS.md, Two-Tier Dedup.
"""

from __future__ import annotations

import pytest

from findajob import cleaning
from findajob.cleaning import (
    _LOC_TRAILING_COUNTRY_RE,
    ABBREVIATIONS,
    fingerprint,
    is_coarse_location,
    loose_fingerprint,
    normalize,
    normalize_location,
)

# (title, company, location, fingerprint, loose_fingerprint,
#  normalize(title), normalize(company), normalize_location(location))
GOLDEN: list[tuple[str, str, str, str, str, str, str, str]] = [
    (
        "Sr. Mgr, Ops",
        "Example Health Partners",
        "Springfield, IL (Hybrid)",
        "32147711e57c2279",
        "dc6c81301a6f4a9d",
        "senior manager operations",
        "example health partners",
        "springfield il",
    ),
    (
        "Jr Dir of Mfg",
        "Acme Widgets Inc.",
        "Remote, US",
        "57b6f705fdfd0251",
        "e1bcf24fa76cca6c",
        "junior director of manufacturing",
        "acme widgets inc",
        "remote",
    ),
    (
        "SVP Eng",
        "Northwind Traders",
        "Toronto, Canada",
        "ca2ed5573aa9a306",
        "078fd3913c3112c8",
        "senior vice president engineer",
        "northwind traders",
        "toronto",
    ),
    (
        "VP, HW & SW Engr",
        "Contoso Ltd",
        "United States",
        "268dd49a373f71d6",
        "8edac6fbbac98960",
        "vice president hardware software engineer",
        "contoso ltd",
        "united states",
    ),
    (
        "TPM - DC Infra",
        "Fabrikam",
        "",
        "94ec05bf04b0f6b1",
        "fefd8ebde47287e1",
        "technical program manager data center infrastructure",
        "fabrikam",
        "",
    ),
    (
        "Pgm Coordinator",
        "Riverside School District",
        "London, United Kingdom",
        "defda4099c0052a5",
        "3ad21135016cea5b",
        "program coordinator",
        "riverside school district",
        "london",
    ),
    (
        "Registered Nurse (RN) ICU",
        "Example Medical Center",
        "Austin, TX, USA",
        "049740216e5bbe65",
        "e06e1361978470fc",
        "registered nurse rn icu",
        "example medical center",
        "austin tx",
    ),
    (
        "Clinical Social Worker",
        "Community Services Org",
        "Remote",
        "8992397cb9b6a201",
        "7feb8f8f9a4996ab",
        "clinical social worker",
        "community services org",
        "remote",
    ),
    (
        "High School Math Teacher",
        "Lakeside Unified",
        "Portland, OR (On-site)",
        "f3562d3ba56f2bf8",
        "01306508e84ea120",
        "high school math teacher",
        "lakeside unified",
        "portland or",
    ),
    (
        "Sous Chef",
        "Bistro Example",
        "Berlin, Germany",
        "fbc2dcbe01f4c8bb",
        "89fecb1821fb17a5",
        "sous chef",
        "bistro example",
        "berlin germany",
    ),
    (
        "Électricien de maintenance",
        "Société Exemple",
        "Lyon, France",
        "b19c58f2de8e22d1",
        "3f6fbcdafaf4551a",
        "lectricien de maintenance",
        "soci t exemple",
        "lyon france",
    ),
    (
        "Senior Accountant",
        "Example CPA LLP",
        "EU",
        "4235dc77247ed2c3",
        "63e558e958c1927f",
        "senior accountant",
        "example cpa llp",
        "eu",
    ),
    (
        "Policy Analyst",
        "Example Ops Collective",
        "Washington, DC",
        "1d9919510c0d1e89",
        "b71c747f5c1b8c5f",
        "policy analyst",
        "example operations collective",
        "washington data center",
    ),
    (
        "Mgr. of Volunteer Programs",
        "",
        "Leeds, UK",
        "309ed16052d276d3",
        "63c470d357a3e19a",
        "manager of volunteer programs",
        "",
        "leeds",
    ),
    (
        "Dir. Eng. Infra.",
        "Example Mfg Co",
        "Denver, CO, United States",
        "ba328ea9ed8a3804",
        "18bd431898f9bd95",
        "director engineer infrastructure",
        "example manufacturing co",
        "denver co",
    ),
    (
        "Warehouse Associate",
        "Example Logistics",
        "Reno, NV (Remote)",
        "601a1f9f44549b2c",
        "fb92622cadd44c0a",
        "warehouse associate",
        "example logistics",
        "reno nv",
    ),
]

COARSE: list[tuple[str, bool]] = [
    ("", True),
    ("US", True),
    ("usa", True),
    ("United States", True),
    ("Canada", True),
    ("UK", True),
    ("United Kingdom", True),
    ("EU", True),
    ("Europe", True),
    ("Remote", True),
    ("Remote (Remote)", True),
    ("Remote, Canada", True),
    ("Germany", False),
    ("Berlin, Germany", False),
    ("Barstow, TX", False),
    ("Worldwide", False),
    ("India", False),
    ("Remote - India", False),
]


@pytest.mark.parametrize(
    ("title", "company", "location", "fp", "loose", "norm_title", "norm_company", "norm_loc"),
    GOLDEN,
    ids=[g[0] for g in GOLDEN],
)
def test_golden_matching_keys(title, company, location, fp, loose, norm_title, norm_company, norm_loc) -> None:
    assert fingerprint(title, company, location) == fp
    assert loose_fingerprint(title, company) == loose
    assert normalize(title) == norm_title
    assert normalize(company) == norm_company
    assert normalize_location(location) == norm_loc


@pytest.mark.parametrize(("location", "expected"), COARSE, ids=[repr(c[0]) for c in COARSE])
def test_golden_is_coarse_location(location: str, expected: bool) -> None:
    assert is_coarse_location(location) is expected


def test_builtin_lists_frozen() -> None:
    # Changing any built-in re-hashes every stored job; see AGENTS.md Two-Tier Dedup.
    assert len(ABBREVIATIONS) == 16
    assert list(ABBREVIATIONS) == [
        r"\bsr\.?\b",
        r"\bjr\.?\b",
        r"\bmgr\.?\b",
        r"\bdir\.?\b",
        r"\beng\.?\b",
        r"\bengr\.?\b",
        r"\bops\.?\b",
        r"\binfra\.?\b",
        r"\bvp\b",
        r"\bsvp\b",
        r"\bhw\b",
        r"\bsw\b",
        r"\bdc\b",
        r"\bmfg\b",
        r"\bpgm\b",
        r"\btpm\b",
    ]
    assert list(ABBREVIATIONS.values()) == [
        "senior",
        "junior",
        "manager",
        "director",
        "engineer",
        "engineer",
        "operations",
        "infrastructure",
        "vice president",
        "senior vice president",
        "hardware",
        "software",
        "data center",
        "manufacturing",
        "program",
        "technical program manager",
    ]
    assert cleaning._COARSE_LOCATION_TOKENS == frozenset(
        {"", "us", "usa", "united states", "canada", "uk", "united kingdom", "eu", "europe", "remote"}
    )
    assert _LOC_TRAILING_COUNTRY_RE.pattern == r",\s*(?:united\s+states|usa?|canada|uk|united\s+kingdom)\s*$"


# ── Files that add nothing must change nothing (#1168) ──────────────────────

NO_OP_FILES: dict[str, str] = {
    "empty": "",
    "comment_only": "# nothing here\n",
    "search_only": "search:\n  country: ca\n  experience_levels: []\n  employment_types: [contract]\n",
    "empty_duplicate_matching": (
        "duplicate_matching:\n  extra_abbreviations: {}\n  extra_country_level_places: []\nextra_staffing_firms: []\n"
    ),
    "unreadable": "- not\n- a mapping\n",
}


def _use_settings_file(tmp_path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    from findajob import search_settings

    path = tmp_path / "search_settings.yaml"
    path.write_text(text)
    monkeypatch.setattr(search_settings, "_SETTINGS_PATH", path)
    monkeypatch.setattr(search_settings, "log_event", lambda *a, **k: None)
    search_settings._reset_cache()


def _assert_whole_table() -> None:
    for title, company, location, fp, loose, norm_title, norm_company, norm_loc in GOLDEN:
        assert fingerprint(title, company, location) == fp
        assert loose_fingerprint(title, company) == loose
        assert normalize(title) == norm_title
        assert normalize(company) == norm_company
        assert normalize_location(location) == norm_loc
    for location, expected in COARSE:
        assert is_coarse_location(location) is expected


@pytest.mark.parametrize("variant", list(NO_OP_FILES))
def test_golden_unchanged_with_a_file_that_adds_nothing(variant: str, tmp_path, monkeypatch) -> None:
    _use_settings_file(tmp_path, monkeypatch, NO_OP_FILES[variant])
    _assert_whole_table()


def test_golden_unchanged_when_an_added_token_matches_no_golden_row(tmp_path, monkeypatch) -> None:
    """Blast radius: an added short form re-keys only titles that contain it."""
    _use_settings_file(tmp_path, monkeypatch, "duplicate_matching:\n  extra_abbreviations:\n    coord: coordinator\n")
    _assert_whole_table()


def test_golden_coarse_table_unchanged_with_an_added_country_level_place(tmp_path, monkeypatch) -> None:
    _use_settings_file(tmp_path, monkeypatch, "duplicate_matching:\n  extra_country_level_places: [Germany]\n")
    for title, company, location, fp, loose, *_ in GOLDEN:
        if location != "Berlin, Germany":
            assert fingerprint(title, company, location) == fp
        assert loose_fingerprint(title, company) == loose
    for location, expected in COARSE:
        if location != "Germany":
            assert is_coarse_location(location) is expected
