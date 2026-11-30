"""Every role prompt under `config/roles/` stays candidate- and field-neutral (#1153).

Role prompts are shared by every candidate and every career field, so they must
not carry examples written for one candidate or one field. This is a denylist
check: it catches the known field vocabulary and the known single-résumé
headings, not every possible lapse.

The role files and `podcast_formats/` are read as plain text. No code fills
`{{...}}` placeholders in them, so an unfilled placeholder reaches the model as
literal text. The `user_prompts/` files are `str.format` templates, where `{{`
is the legal escape for a literal brace, so the placeholder check skips them.
"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from tests.test_onboarding_role_prompt_invariants import _field_locked_terms, _term_regex

_ROLES_DIR = Path(__file__).parents[1] / "config" / "roles"

# Single-résumé headings and phrases that once sat in role prompts, on top of the
# shared field vocabulary. Stored base64-encoded for the reason given at
# `_FIELD_LOCKED_TERMS_B64` in tests/test_onboarding_role_prompt_invariants.py.
_SINGLE_CANDIDATE_TERMS_B64 = (
    "aHlwZXJzY2FsZXI=",
    "VGVjaG5pY2lhbiBXb3JrZmxvdw==",
    "Tm90YWJsZSBQZWVyICYgTWFuYWdlciBRdW90ZXM=",
    "RnJhbWluZyBmb3IgUHJpdmF0ZS1TZWN0b3I=",
)


def _denied_terms() -> list[str]:
    extra = [base64.b64decode(t).decode("ascii") for t in _SINGLE_CANDIDATE_TERMS_B64]
    return _field_locked_terms() + extra


def _all_role_files() -> list[Path]:
    files = sorted(_ROLES_DIR.rglob("*.md"))
    assert files, f"no role prompts found under {_ROLES_DIR}"
    return files


def _system_role_files() -> list[Path]:
    files = sorted(p for p in _ROLES_DIR.rglob("*.md") if "user_prompts" not in p.relative_to(_ROLES_DIR).parts)
    assert files, f"no role prompts found under {_ROLES_DIR}"
    return files


def _rel(p: Path) -> str:
    return str(p.relative_to(_ROLES_DIR))


@pytest.mark.parametrize("path", _system_role_files(), ids=_rel)
def test_role_prompt_has_no_placeholders(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert "{{" not in text, f"{path.name} has a `{{{{...}}}}` placeholder no code fills; see #1153"


@pytest.mark.parametrize("path", _all_role_files(), ids=_rel)
def test_role_prompt_has_no_field_locked_terms(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    for term in _denied_terms():
        match = _term_regex(term).search(text)
        assert match is None, (
            f"{_rel(path)} has {match.group(0)!r}, a word written for one candidate or field; reword the prompt (#1153)"
        )
