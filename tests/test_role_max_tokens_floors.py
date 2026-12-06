"""Floors under the prep roles' max_tokens (#1495).

The default prep model thinks before it writes, and its thinking counts against
``max_tokens``. At 4,096 every tailored résumé it wrote was cut off mid-bullet,
and at 1,024 so were outreach drafts and critiques. These floors stop a later
edit from putting a role back under what a complete answer needs.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROLES_DIR = Path(__file__).resolve().parent.parent / "config" / "roles"

FLOORS = {
    "resume_tailor": 16384,
    "briefing_writer": 16384,
    "cover_letter_writer": 8192,
    "recruiter_critic": 8192,
    "outreach_drafter": 8192,
}


@pytest.mark.parametrize(("role", "floor"), sorted(FLOORS.items()))
def test_prep_role_max_tokens_is_at_least_its_floor(role: str, floor: int) -> None:
    text = (ROLES_DIR / f"{role}.md").read_text(encoding="utf-8")
    front = text.split("---", 2)[1]
    match = re.search(r"^max_tokens:\s*(\d+)\s*$", front, re.MULTILINE)
    assert match, f"{role}.md has no max_tokens"
    assert int(match.group(1)) >= floor
