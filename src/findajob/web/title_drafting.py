"""Draft the words of a title rule from a job title (#653, #1401).

Plain Python, no FastAPI. The exclusion-rule route builds its regex from these tokens,
and the job page's "Hide jobs like this" sheet quotes them, so the sheet shows the words
the drafted rule matches. Both live in the web layer; this module sits beside them so
neither has to import the other.
"""

from __future__ import annotations

import re

_NOISE = frozenset(
    {
        "senior",
        "sr",
        "sr.",
        "lead",
        "principal",
        "staff",
        "junior",
        "jr",
        "i",
        "ii",
        "iii",
        "iv",
        "remote",
        "us",
        "usa",
    }
)


# What a drafted rule allows between two words: the separators the tokens were split on, so the
# rule matches the title it came from ("Operations/Logistics Coordinator", "Sales & Marketing").
TOKEN_JOIN = r"[\s/&,-]+"


def draft_title_tokens(title: str) -> list[str]:
    """The first 2-4 content words of a title, lowercased, with seniority and locale noise dropped.

    One content word is kept as it is; with two or more, at most four are kept. A title
    with no content word gives ``[]``.
    """
    tokens = [t for t in re.split(r"[\s,/&\-]+", title.lower()) if t and t not in _NOISE]
    return tokens[:4] if len(tokens) >= 2 else tokens


def draft_title_pattern(title: str) -> str:
    """Suggest a word-boundary regex for the operator to edit before commit.

    Strategy: lowercase the title, strip seniority/locale noise tokens, then
    wrap the remaining first 2–4 content tokens in `\\b...\\b`. The operator
    edits this in the textarea before saving — the draft is a starting point,
    not a finished rule. Word-boundary anchoring satisfies the #497 invariant
    (substring containment is never the right answer for title matching).
    """
    head = draft_title_tokens(title)
    if not head:
        return ""
    return r"\b" + TOKEN_JOIN.join(re.escape(t) for t in head) + r"\b"
