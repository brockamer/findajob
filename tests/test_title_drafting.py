"""The title tokens the Hide rule and the exclusion-rule draft share (#1401)."""

from __future__ import annotations

import pytest

from findajob.web import job_actions as ja
from findajob.web.routes.exclusion_rule import _draft_title_pattern
from findajob.web.title_drafting import draft_title_tokens

# Captured from ``exclusion_rule._draft_title_pattern`` before the tokens moved out of it.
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
def test_the_drafted_pattern_is_byte_identical_to_the_old_one(title, old):
    assert _draft_title_pattern(title) == old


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
