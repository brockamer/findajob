"""Static invariants for `config/roles/onboarding_interviewer.md` (#621).

The onboarding interviewer's role prompt is purely instructions to an LLM —
no Python parser to test against. The failure mode #621 documents (LLM
mixes letters / digits / bullets across questions in the same session) is
behavioral and only verifiable empirically via a full interview run.

These tests guard against the **structural cause** the bug originated from:
optional "letter OR digit" phrasing in the meta-rule, which gave the LLM
freedom to drift. Once locked to a single style with explicit prohibition
on the others, mid-session drift becomes the LLM's mistake to fix, not
the prompt's licence to grant.

Tests are static-only (regex grep over the file). They're cheap, run
without network, and fire if a future edit reintroduces the optionality
that caused #621.
"""

from __future__ import annotations

import base64
import re
from pathlib import Path

import pytest

_ROLE_PATH = Path(__file__).parent.parent / "config" / "roles" / "onboarding_interviewer.md"


def _read_role() -> str:
    return _ROLE_PATH.read_text(encoding="utf-8")


# ── #621: option-prefix style is locked, not optional ────────────────────


def test_meta_rule_does_not_offer_letter_or_digit_choice() -> None:
    """The original bug source — "letter (a, b, c, …) or digit (1, 2, 3, …)"
    in the meta-rule — must not return. The LLM treated this as licence to
    pick a style per question, producing the mid-session drift testers saw."""
    text = _read_role()
    # The exact phrasing pre-#621 was "Number or letter every list of options"
    # plus "prefix each with a letter (a, b, c, …) or digit (1, 2, 3, …)".
    # Guard both forms.
    assert "Number or letter every list" not in text, (
        "The meta-rule must commit to one option-prefix style, not offer the LLM a choice. See #621."
    )
    # Detect "letter ... or digit" / "digit ... or letter" patterns within ~80
    # chars of each other in the meta-rule paragraph. False-positive-safe
    # because legitimate Phase-5 emit rules use long-form constructs like
    # "3g selection includes `a` (paid service) OR `c` (Gmail alerts)" — the
    # tokens "letter" and "digit" don't co-occur there.
    assert not re.search(
        r"\bletter\b[^.]{0,80}\bor\b[^.]{0,80}\bdigit\b",
        text,
        re.IGNORECASE,
    ), "meta-rule still offers letter-OR-digit style choice; see #621"
    assert not re.search(
        r"\bdigit\b[^.]{0,80}\bor\b[^.]{0,80}\bletter\b",
        text,
        re.IGNORECASE,
    ), "meta-rule still offers digit-OR-letter style choice; see #621"


def test_meta_rule_commits_to_letter_style() -> None:
    """The replacement instruction picks letters (a, b, c, …) — the style
    every actual question in the prompt already uses (sub-phase 3g source
    selection, Pass A/B category lists). The bullet "Letter every list of
    options" anchors the rule; absence means the meta-rule was dropped
    or weakened."""
    text = _read_role()
    assert "Letter every list of options" in text, (
        "meta-rule heading 'Letter every list of options' is missing; see #621"
    )


def test_meta_rule_forbids_bullets() -> None:
    """Bullets ("- foo", "* foo") were the third drift mode the user
    observed. The meta-rule must explicitly forbid them — without that,
    the LLM falls back to its training-default list style on long lists."""
    text = _read_role()
    # Match the explicit prohibition phrase in the rewritten rule.
    assert re.search(
        r"Do NOT use\s+(digits|bullets)|never use\s+(digits|bullets)",
        text,
        re.IGNORECASE,
    ), "meta-rule must explicitly forbid digits and bullets to prevent drift; see #621"


# ── #753: opaque-token confirmation must echo the full value verbatim ────


def test_opaque_token_rule_present() -> None:
    """The general Phase-5 opaque-token rule must be present.

    The bug shape (#753): during the live #672 walkthrough, the interviewer
    confirmed the user's just-provided ntfy topic by showing "last 4 chars"
    — and hallucinated the substring by one character. Storage was correct,
    but the chat reflection was wrong. The fix is a prompt-level rule
    requiring full-string echo in backticks for any non-language token,
    plus an explicit anti-pattern against partial-character extraction.

    Both pieces must be present together — the positive rule alone passes
    a soft contains-check that wouldn't catch the bug class, and the
    anti-pattern alone gives the LLM no positive instruction to follow.
    """
    text = _read_role()
    # Positive rule: full-value echo in backticks. Heading match anchors the
    # rule's location in Phase 5 so a future doc-restructure that displaces
    # the rule fails loudly instead of quietly losing it.
    assert "Confirming opaque tokens" in text, "Phase-5 'Confirming opaque tokens' rule heading missing; see #753"
    assert re.search(
        r"full\s+value\s+verbatim",
        text,
        re.IGNORECASE,
    ), "opaque-token rule must instruct full-value verbatim echo; see #753"

    # Anti-pattern: explicit prohibition against last-N-characters or substring
    # reflection. The bare positive rule is too soft — LLMs route around it.
    assert re.search(
        r"Do NOT show only\s+(?:the\s+)?`?last\s+N\s+characters`?",
        text,
    ), "opaque-token rule must explicitly forbid 'last N characters' reflection; see #753"
    assert re.search(
        r"\bsubstring\b",
        text,
        re.IGNORECASE,
    ), "opaque-token rule must explicitly forbid substring reflection; see #753"


def test_ntfy_topic_section_references_opaque_token_rule() -> None:
    """The ntfy_topic.txt section was the documented failure site in #753;
    its 'Confirm before emitting' line must point at the opaque-token rule
    AND restate the anti-pattern locally. Both are required so the LLM
    hits the rule on the actual emission path, not just in the general
    Phase-5 preamble it may have lost focus on by Group 1 turn-45+.
    """
    text = _read_role()
    # Pull the ntfy_topic.txt block — between its enumerator and the next
    # blank-line-bounded section. Generous regex; anchor on the label.
    match = re.search(
        r"5\.\s+`ntfy_topic\.txt`.*?(?=\n\nGroup 2)",
        text,
        re.DOTALL,
    )
    assert match is not None, "could not locate ntfy_topic.txt section; prompt structure changed?"
    section = match.group(0)
    assert "Confirming opaque tokens" in section, (
        "ntfy_topic.txt section must reference the 'Confirming opaque tokens' rule; see #753"
    )
    assert re.search(
        r"full\s+value\s+verbatim",
        section,
        re.IGNORECASE,
    ), "ntfy_topic.txt section must restate the full-value-verbatim instruction locally; see #753"
    assert re.search(
        r"Do NOT show only\s+(?:the\s+)?`?last\s+N\s+characters`?",
        section,
    ), "ntfy_topic.txt section must restate the last-N-characters anti-pattern locally; see #753"


# ── #1128 / #1129: Pass A is grounded in the candidate, and its answers name the effect ──

# Field-locked vocabulary the role file must not contain. The role prompt is the
# interviewer's ONLY system prompt, so one field's words in an example read to the
# model as a hint for every candidate (a live session suggested exclusions from
# that field to a candidate outside it). The terms are stored base64-encoded so
# this file does not itself contain them: the repo's domain-neutrality hooks stay
# quiet and a grep for the words finds only real hits in the role file.
# If a term false-positives (a healthcare meaning, a startup accelerator), reword the
# prompt text rather than removing the term from this list.
_FIELD_LOCKED_TERMS_B64 = (
    "ZGF0YSBjZW50ZXI=",
    "ZGF0YSBjZW50cmU=",
    "ZGF0YWNlbnRlcg==",
    "aGFyZHdhcmU=",
    "aW5mcmFzdHJ1Y3R1cmU=",
    "TlBJ",
    "R1BV",
    "c2VydmVyIHJhY2s=",
    "cmFjaw==",
    "YWNjZWxlcmF0b3I=",
)


def _field_locked_terms() -> list[str]:
    return [base64.b64decode(t).decode("ascii") for t in _FIELD_LOCKED_TERMS_B64]


def _term_regex(term: str) -> re.Pattern[str]:
    """Word-boundary match; words of a multi-word term may be joined by space, hyphen or nothing."""
    return re.compile(r"\b" + r"[\s-]*".join(re.escape(w) for w in term.split()) + r"s?\b", re.IGNORECASE)


def _phase_4_framing_and_pass_a() -> str:
    """The text from the `## Phase 4` heading to the `### Pass B` heading (framing + Pass A)."""
    text = _read_role()
    match = re.search(r"^## Phase 4\b.*?(?=^### Pass B)", text, re.DOTALL | re.MULTILINE)
    assert match is not None, "could not locate '## Phase 4' .. '### Pass B'; prompt structure changed?"
    return match.group(0)


def _pass_a_section() -> str:
    """The text from the `### Pass A` heading to the next `### ` heading."""
    text = _read_role()
    match = re.search(r"^### Pass A\b.*?(?=^### )", text, re.DOTALL | re.MULTILINE)
    assert match is not None, "could not locate the '### Pass A' section; prompt structure changed?"
    return match.group(0)


def test_term_regex_matches_spacing_variants() -> None:
    """The vocabulary matcher must catch spaced, hyphenated and joined spellings (and a plural)."""
    rx = _term_regex("data center")
    for variant in ("data center", "data-center", "datacenter", "Data  Centers"):
        assert rx.search(variant), variant
    assert not _term_regex("rack").search("track")


def test_role_file_has_no_field_locked_vocabulary() -> None:
    """No line of the role file may carry one field's vocabulary (#1128)."""
    hits: list[str] = []
    for lineno, line in enumerate(_read_role().splitlines(), start=1):
        for term in _field_locked_terms():
            if _term_regex(term).search(line):
                hits.append(f"L{lineno}: {term}")
    assert not hits, (
        "role file carries field-locked vocabulary; use field-neutral wording or "
        "examples drawn from the candidate's own resume. See #1128. Offending lines: " + "; ".join(hits)
    )


def test_pass_a_requires_named_source_for_each_suggestion() -> None:
    """Pass A must ground every suggested category and example title (#1128)."""
    section = _pass_a_section()
    flat = re.sub(r"[\s>]+", " ", section).lower()
    assert "resume" in flat or "r\u00e9sum\u00e9" in flat, "Pass A must name the resume as a source"
    assert "something they said earlier" in flat or "prior answer" in flat, (
        "Pass A must name the candidate's earlier answers as a source"
    )
    assert "traceable" in flat, "Pass A must require each suggestion to be traceable to a source"
    assert "each suggested category" in flat and "each example title" in flat, (
        "Pass A grounding rule must cover both suggested categories and example titles"
    )
    assert re.search(r"name which|say which|point to which", flat), (
        "Pass A must require the interviewer to be able to name the source of each suggestion"
    )
    assert re.search(r"general (priors|assumptions|knowledge) about (a|the) field", flat), (
        "Pass A must forbid categories drawn from general priors about a field"
    )


def test_pass_a_polarity_asks_what_to_hide() -> None:
    """The opening list and the loop options name the effect on the feed (#1129)."""
    section = _pass_a_section()
    assert not re.search(r"\bkeep\b", section, re.IGNORECASE), (
        "Pass A must not use 'keep' (it reads as keep-the-jobs, not keep-the-exclusion); see #1129"
    )
    flat = re.sub(r"[\s>]+", " ", section)
    assert "Which of these should I hide from you?" in flat
    for option in ("**Hide all of these**", "**Show me some of these**", "**Don't hide this category**"):
        assert option in flat, f"Pass A loop option {option} missing; see #1129"
    assert "should these still reach you?" in flat, "borderline titles must be asked as 'still reach you?'"
    assert "I will not filter that one" in flat, "the interviewer must confirm a title the user wants to see"
    assert not re.search(r"\*\*Yes\*\*", section), "no Pass A option may be a bare **Yes**; see #1129"
    assert not re.search(r"\*\*Skip\*\*", section), "no Pass A option may be a bare **Skip**; see #1129"


def test_phase_4_framing_and_pass_a_have_no_yes_no_polarity() -> None:
    """The Phase 4 framing copy shows the same hide-oriented options as Pass A (#1129)."""
    block = _phase_4_framing_and_pass_a()
    assert not re.search(r"\*\*Yes\*\*", block), "Phase 4 framing offers a bare **Yes**; see #1129"
    assert not re.search(r"\*\*Skip\*\*", block), "Phase 4 framing offers a bare **Skip**; see #1129"
    assert not re.search(r"yes\s*/\s*no", block, re.IGNORECASE), "Phase 4 framing uses yes/no polarity; see #1129"
    assert "**Hide all of these**" in block
    assert not re.search(r"\bkeep\b", block, re.IGNORECASE), "Phase 4 framing uses 'keep'; see #1129"


# ── #1153: examples in role prompts and config docs are candidate-neutral ──

_REPO_ROOT = Path(__file__).parent.parent

# Real company names the Tier 1 name-splitting caveat once used as examples, and a
# reject label that read as one person's own. Base64 for the same reason as above.
_REAL_EXAMPLE_TERMS_B64 = (
    "U0FQ",
    "Q29jYS1Db2xh",
    "UHJvY3Rlcg==",
    "R2FtYmxl",
    "VG9vIFNvZnR3YXJlLUhlYXZ5",
)

_DISCOVERER_JARGON_B64 = "aHlwZXJzY2FsZXI="


def _b64_terms(encoded: tuple[str, ...]) -> list[str]:
    return [base64.b64decode(t).decode("ascii") for t in encoded]


def _field_locked_hits(text: str) -> list[str]:
    hits: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for term in _field_locked_terms():
            if _term_regex(term).search(line):
                hits.append(f"L{lineno}: {term}")
    return hits


def _strip_regex_escapes(text: str) -> str:
    r"""Turn regex tokens like ``\b``, ``\s*`` and ``\s+`` into spaces so the words they join can be matched."""
    return re.sub(r"\\[A-Za-z][*+?]?", " ", text)


def _jsearch_queries_section() -> str:
    """The `## config/jsearch_queries.txt` section of the config reference."""
    text = (_REPO_ROOT / "docs" / "operations" / "config-reference.md").read_text(encoding="utf-8")
    match = re.search(r"^## config/jsearch_queries\.txt\b.*?(?=^## )", text, re.DOTALL | re.MULTILINE)
    assert match is not None, "could not locate the '## config/jsearch_queries.txt' section; doc structure changed?"
    return match.group(0)


def test_role_file_has_no_real_company_or_personal_label_examples() -> None:
    """Examples in the onboarding prompt use fictional names and field-neutral labels (#1153)."""
    text = _read_role()
    hits = [term for term in _b64_terms(_REAL_EXAMPLE_TERMS_B64) if re.search(rf"\b{re.escape(term)}\b", text)]
    assert not hits, f"onboarding role file uses a real company name or a one-person label as an example: {hits}"


def test_in_domain_patterns_example_has_no_field_locked_vocabulary() -> None:
    """The in-domain patterns example spans fields; no line carries one field's vocabulary (#1153)."""
    raw = (_REPO_ROOT / "config" / "in_domain_patterns.yaml.example").read_text(encoding="utf-8")
    hits = _field_locked_hits(_strip_regex_escapes(raw))
    assert not hits, "in_domain_patterns.yaml.example carries field-locked vocabulary: " + "; ".join(hits)


def test_config_reference_query_examples_have_no_field_locked_vocabulary() -> None:
    """The jsearch_queries.txt examples in the config reference are field-neutral (#1153)."""
    hits = _field_locked_hits(_jsearch_queries_section())
    assert not hits, "config-reference jsearch_queries section carries field-locked vocabulary: " + "; ".join(hits)


def test_jsearch_section_strip_finds_known_vocabulary() -> None:
    """The section and escape helpers must see a planted term, or the two tests above prove nothing."""
    planted = _field_locked_terms()[0]
    assert _field_locked_hits(_strip_regex_escapes(r"'\b" + planted.replace(" ", r"\s*") + r"\b'"))
    assert "jsearch_queries" in _jsearch_queries_section()


@pytest.mark.parametrize("role", ["voice_processor.md", "company_discoverer.md"])
def test_other_role_prompts_have_no_field_locked_vocabulary(role: str) -> None:
    """Role prompts other than onboarding also carry no one field's vocabulary (#1153)."""
    text = (_REPO_ROOT / "config" / "roles" / role).read_text(encoding="utf-8")
    hits = _field_locked_hits(text)
    assert not hits, f"{role} carries field-locked vocabulary: " + "; ".join(hits)


def test_company_discoverer_has_no_one_field_jargon() -> None:
    """company_discoverer.md uses no single field's industry jargon (#1153)."""
    term = base64.b64decode(_DISCOVERER_JARGON_B64).decode("ascii")
    text = (_REPO_ROOT / "config" / "roles" / "company_discoverer.md").read_text(encoding="utf-8")
    assert not re.search(rf"\b{re.escape(term)}s?\b", text, re.IGNORECASE), "company_discoverer.md uses field jargon"


def test_voice_processor_redacts_organizations_when_unsure() -> None:
    """The writing-style prompt redacts an organization tied to the candidate, and when unsure (#1153).

    The RULES line keeps prose when in doubt; organizations are the stated exception,
    so the two rules cannot be read as contradicting each other.
    """
    text = re.sub(r"\s+", " ", (_REPO_ROOT / "config" / "roles" / "voice_processor.md").read_text(encoding="utf-8"))
    assert "someone close to them has a personal connection to" in text  # REDACT list
    assert "redact it as a named institution, however well known it is." in text  # keep-list carve-out
    assert "If you cannot tell which case applies, redact it." in text
    assert (
        "The one exception is organizations, programs and movements: when you are unsure "
        "whether one is tied to the candidate or someone close to them, redact it"
    ) in text  # RULES line agrees
