"""Byte-identical golden outputs for ``build_prompt`` (#1169).

The ``*.golden.txt`` fixtures were rendered by the code as it stood before the
user-prompt template moved from a Python string into
``config/roles/user_prompts/company_discoverer.md``. They pin that the move is a
pure relocation: same profile in, same bytes out.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from findajob.discoverer.prompt import build_prompt

_GOLDEN = Path(__file__).parent / "golden"
_CASES = ("bullet", "v3_sentence", "fallback")


def _profile(name: str) -> str:
    return (_GOLDEN / f"profile_{name}.md").read_text(encoding="utf-8")


def _golden(name: str) -> str:
    return (_GOLDEN / f"prompt_{name}.golden.txt").read_bytes().decode("utf-8")


@pytest.mark.parametrize("name", _CASES)
def test_build_prompt_matches_golden_bytes(name: str) -> None:
    assert build_prompt(_profile(name)).encode("utf-8") == _golden(name).encode("utf-8")


@pytest.mark.parametrize("name", _CASES)
def test_opening_sentence_unchanged(name: str) -> None:
    """The opening sentence drives the search query, so pin it on its own."""
    got = build_prompt(_profile(name))
    assert got.split(". ", 1)[0] == _golden(name).split(". ", 1)[0]


def test_golden_cases_cover_the_three_anchor_shapes() -> None:
    assert "hiring Senior Person at Place for making widgets and gizmos." in _golden("bullet")
    assert "hiring Lead Coordinator for running cross-team programs for new products." in _golden("v3_sentence")
    assert "hiring people in the candidate's field." in _golden("fallback")
    assert "(not specified in profile)" in _golden("fallback")
    assert "(none specified)" in _golden("fallback")
