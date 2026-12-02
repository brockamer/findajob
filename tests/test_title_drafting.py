"""The title tokens the Hide rule and the exclusion-rule draft share (#1401)."""

from __future__ import annotations

import re

import pytest

from findajob.config_loader import title_pattern_matches
from findajob.web import job_actions as ja
from findajob.web.routes.exclusion_rule import _draft_title_pattern
from findajob.web.title_drafting import draft_title_pattern, draft_title_tokens

SEP = r"[\s/&,-]+"

# Captured from ``exclusion_rule._draft_title_pattern`` before the tokens moved out of it, with the
# ``\s+`` join the rule drafted then. Since #1406 the join is ``SEP`` and the split also takes ``&``.
OLD_PATTERNS = {
    "C++ Developer": r"\bc\+\+\s+developer\b",
    "Senior Operations/Logistics Coordinator": r"\boperations\s+logistics\s+coordinator\b",
    "Sr. Staff Engineer": r"\bengineer\b",
    "Lead": "",
    "Operations Coordinator": r"\boperations\s+coordinator\b",
    "Senior": "",
    "Operations Coordinator, Supply Chain - Remote": r"\boperations\s+coordinator\s+supply\s+chain\b",
    "Program Manager II": r"\bprogram\s+manager\b",
    "Release Engineer III Remote US": r"\brelease\s+engineer\b",
    "Data Center Technician (Night Shift)": r"\bdata\s+center\s+technician\s+\(night\b",
    "One": r"\bone\b",
    "  ": "",
    "": "",
    "Account Executive - East/West Coast Region Senior": r"\baccount\s+executive\s+east\s+west\b",
    "Sr. Manager, Hardware NPI": r"\bmanager\s+hardware\s+npi\b",
    "Principal Software Engineer .NET": r"\bsoftware\s+engineer\s+\.net\b",
    "A.B. Tester Lead/Senior/Junior": r"\ba\.b\.\s+tester\b",
    "Customer Success Manager USA": r"\bcustomer\s+success\s+manager\b",
    "Warehouse   Associate\tI": r"\bwarehouse\s+associate\b",
    "Café Manager / Barista": r"\bcafé\s+manager\s+barista\b",
    "Senior Staff": "",
    "Jr. Developer": r"\bjr\.\s+developer\b",
    "Quality Engineer - Remote - US": r"\bquality\s+engineer\b",
    "DevOps (AWS) Engineer": r"\bdevops\s+\(aws\)\s+engineer\b",
    "Sales-Ops Analyst": r"\bsales\s+ops\s+analyst\b",
}


# Captured from the old ``job_actions.hide_phrase``, which reverse-parsed the pattern above.
OLD_PHRASES = {
    "C++ Developer": "c++ developer",
    "Senior Operations/Logistics Coordinator": "operations logistics coordinator",
    "Sr. Staff Engineer": "engineer",
    "Lead": "",
    "Operations Coordinator": "operations coordinator",
    "Senior": "",
    "Operations Coordinator, Supply Chain - Remote": "operations coordinator supply chain",
    "Program Manager II": "program manager",
    "Release Engineer III Remote US": "release engineer",
    "Data Center Technician (Night Shift)": "data center technician (night",
    "One": "one",
    "  ": "",
    "": "",
    "Account Executive - East/West Coast Region Senior": "account executive east west",
    "Sr. Manager, Hardware NPI": "manager hardware npi",
    "Principal Software Engineer .NET": "software engineer .net",
    "A.B. Tester Lead/Senior/Junior": "a.b. tester",
    "Customer Success Manager USA": "customer success manager",
    "Warehouse   Associate\tI": "warehouse associate",
    "Café Manager / Barista": "café manager barista",
    "Senior Staff": "",
    "Jr. Developer": "jr. developer",
    "Quality Engineer - Remote - US": "quality engineer",
    "DevOps (AWS) Engineer": "devops (aws) engineer",
    "Sales-Ops Analyst": "sales ops analyst",
}


@pytest.mark.parametrize(("title", "old"), list(OLD_PATTERNS.items()))
def test_the_drafted_pattern_is_the_old_one_with_the_wider_join(title, old):
    """Only the join changed (#1406): every other byte of the old draft is the same."""
    assert _draft_title_pattern(title) == old.replace(r"\s+", SEP)


@pytest.mark.parametrize(("title", "phrase"), list(OLD_PHRASES.items()))
def test_the_hide_phrase_is_the_tokens_joined_and_equals_the_old_reverse_parse(title, phrase):
    assert ja.hide_phrase(title) == " ".join(draft_title_tokens(title)) == phrase


def test_the_two_captures_cover_the_same_titles():
    assert OLD_PHRASES.keys() == OLD_PATTERNS.keys()


def test_the_tokens():
    assert draft_title_tokens("C++ Developer") == ["c++", "developer"]
    assert draft_title_tokens("Senior Operations/Logistics Coordinator") == ["operations", "logistics", "coordinator"]
    assert draft_title_tokens("Senior") == []
    assert draft_title_tokens("One") == ["one"]
    assert draft_title_tokens("a b c d e f") == ["a", "b", "c", "d"]


# ── the draft matches the title it came from (#1406) ──────────────────────────

OWN_TITLES = [
    "Operations/Logistics Coordinator",
    "Sales & Marketing Lead",
    "Office Manager, East",
    "Senior Operations Coordinator",
    "Operations Coordinator, Supply Chain - Remote",
    "Account Executive - East/West Coast Region Senior",
    "Sales-Ops Analyst",
    "C++ Developer",
    "Data Center Technician (Night Shift)",
]


@pytest.mark.parametrize("title", OWN_TITLES)
def test_a_drafted_pattern_matches_its_own_title_the_way_the_prefilter_matches(title):
    pattern = draft_title_pattern(title)
    assert pattern
    assert title_pattern_matches(pattern, title)
    assert re.search(pattern, title, re.I)  # D9's check; the prefilter helper agrees


def test_the_separator_fix_pins():
    assert draft_title_tokens("Sales & Marketing Lead") == ["sales", "marketing"]
    assert draft_title_tokens("R&D Engineer") == ["r", "d", "engineer"]
    assert draft_title_pattern("Operations/Logistics Coordinator") == rf"\boperations{SEP}logistics{SEP}coordinator\b"
    assert draft_title_pattern("Senior Operations Coordinator") == rf"\boperations{SEP}coordinator\b"


@pytest.mark.parametrize(
    ("title", "unrelated"),
    [
        ("Operations/Logistics Coordinator", "Operations Manager"),
        ("Sales & Marketing Lead", "Sales Engineer"),
        ("Office Manager, East", "Office Assistant"),
        ("Operations Coordinator", "Fleet Operations Planner for the Coordinator Pool"),
    ],
)
def test_a_drafted_pattern_does_not_match_an_unrelated_title(title, unrelated):
    assert not title_pattern_matches(draft_title_pattern(title), unrelated)


def test_the_wider_join_allows_only_separators_between_the_same_words():
    pattern = draft_title_pattern("Operations Coordinator")
    assert title_pattern_matches(pattern, "Operations/Coordinator")
    assert title_pattern_matches(pattern, "operations & coordinator")
    assert not title_pattern_matches(pattern, "Operations Senior Coordinator")
    assert not title_pattern_matches(pattern, "Operationsx Coordinator")  # \b anchoring kept
    assert not title_pattern_matches(pattern, "Cooperations Coordinator")


def test_a_draft_that_misses_its_own_title_is_not_offered():
    # A noise word between the content words, a trailing symbol the word boundary cannot anchor.
    for title in ("Operations Senior Coordinator", "Junior C++"):
        assert not title_pattern_matches(draft_title_pattern(title), title)
    assert ja.hide_phrase("Operations Senior Coordinator") == ""
    assert ja.hide_phrase("Junior C++") == ""
    assert ja.hide_phrase("Operations/Logistics Coordinator") == "operations logistics coordinator"


def test_the_matcher_is_the_prefilters_own_compile():
    """Case-insensitive search, like ``_compile_patterns``; a bad pattern is a miss, never an error."""
    assert title_pattern_matches(r"\bops\b", "OPS Lead")
    assert not title_pattern_matches("(unclosed", "anything")
