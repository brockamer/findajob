"""Sentence shapes that make a cover letter read as machine-written (#1478).

The cover-letter role prompt bans these shapes; this module checks the letter the
model returned. The orchestrator asks for one rewrite naming the flagged sentences,
and if any remain it records them so the job page can point the user at them.

The check names shapes, not punctuation. "X isn't A; it's B", "X isn't A. It's B"
and "X isn't A — it's B" are one shape: banning the dash alone moves the contrast
to a semicolon.

Known gap: an antithesis without a negation word ("Signing is the easy part. The
harder part …") is not caught here. The prompt's ban list carries that shape;
``tests/test_letter_voice.py`` pins the gap.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

_APOS = "['’]"
# A negated copula: "isn't", "wasn't", "is not", "it's not", ...
_NEG_COPULA = rf"(?:(?:is|was|are|were){_APOS}?n{_APOS}t|(?:is|was|are|were|{_APOS}s|{_APOS}re)\s+not)"
# What follows it in the contrast shape: a noun phrase ("a formality", "paperwork")
# or a gerund ("staying in a room"). Predicate adjectives and -ed participles ("not
# able", "not sure", "not finished") stay out, so most ordinary negatives pass. A
# gerund is kept on purpose: "isn't staying in a room. They're living ..." is the
# trope, and the cost is that "was not running ... It was down ..." also counts
# (one extra rewrite; pinned in tests/test_letter_voice.py).
_PREDICATE_WORDS = (
    "able|sure|ready|available|possible|clear|certain|enough|easy|hard|likely|alone|aware|"
    "afraid|happy|interested|going|true|right|wrong|there|here|yet|always|very|so|too|as|in|on|at"
)
_NP_START = rf"(?!(?:{_PREDICATE_WORDS})\b)(?!\w+ed\b)\w+\b"
_RESTATE = rf"(?:it|they|that|this|he|she)(?:{_APOS}s|{_APOS}re|\s+(?:is|was|are|were))\b"

_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # "The audit wasn't a formality. It was the whole job." in any punctuation.
    (
        "contrast",
        re.compile(rf"\b{_NEG_COPULA}\s+{_NP_START}[^.;:!?—–]{{0,80}}(?:[.;:!?]|\s?[—–])\s*{_RESTATE}", re.I),
    ),
    # "..., not from the launch plan."
    (
        "trailing_not",
        re.compile(r",\s+not\s+(?:a|an|the|as|from|to|on|in|for|by|with|because|something|someone|just|only)\b", re.I),
    ),
    # "not as a show but as a welcome", "not only X but Y"
    (
        "not_but",
        re.compile(
            r"\bnot\s+(?:only|just|merely|as|because|about|a|an|the|to|for|from|in)\b[^.;!?]{0,60}?,?\s+but\b", re.I
        ),
    ),
    # "didn't just cut costs", "isn't only about"
    (
        "not_just",
        re.compile(rf"\b(?:(?:is|was|are|were|did|does|do){_APOS}?n{_APOS}t|not)\s+(?:just|merely|simply)\b", re.I),
    ),
    # "The checklist didn't keep the site safe. The habit did."
    (
        "reveal",
        re.compile(
            rf"\b(?:did|does|do){_APOS}?n{_APOS}t\b[^.!?]{{1,80}}[.;]\s+[A-Z](?:[^.!?\s]*\s+){{0,5}}(?:did|does|do)[.!]"
        ),
    ),
    ("dash", re.compile(r"—|\s–\s|\s--\s")),
    (
        "stock_phrase",
        re.compile(
            rf"\bI{_APOS}d welcome a conversation|\bI would welcome a conversation|"
            rf"\bthat{_APOS}s exactly the kind of|\bthat is exactly the kind of|"
            rf"\bhere{_APOS}s (?:what|the thing|why|how)\b|"
            rf"\bI{_APOS}m (?:so |very )?(?:excited|thrilled) to\b|\bI am (?:so |very )?(?:excited|thrilled) to\b|"
            r"\bthrough-line\b|\bat the intersection of\b|"
            r"\bon an ordinary (?:monday|tuesday|wednesday|thursday|friday|morning|afternoon|day)\b",
            re.I,
        ),
    ),
)

_RATHER_THAN = re.compile(r"\brather than\b", re.I)
_RATHER_THAN_LIMIT = 1
# A run of fragments: three sentences of up to three words in a row, or two of up
# to two words ("No shortcuts. No guesses."). Two short plain sentences pass.
_FRAGMENT_RUNS = ((3, 3), (2, 2))  # (run length, max words per sentence)

_DATE_LINE = re.compile(r"^[A-Z][a-z]+ \d{1,2}, \d{4}$")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
# A full stop after one of these does not end a sentence ("Dr. Smith", "the U.S. plant").
_ABBREV_END = re.compile(r"(?:\b(?:Dr|Mr|Mrs|Ms|St|Jr|Sr|Inc|Co|Corp|Ltd|vs|No|approx|etc)\.|\b(?:[A-Za-z]\.){1,3})$")
# A sign-off at the end of the body: "Best regards,", "Sincerely,".
_SIGN_OFF = re.compile(
    r"\s*\b(?:best regards|kind regards|warm regards|regards|sincerely|best|thanks|thank you|"
    r"warmly|respectfully|cheers)\s*,\s*$",
    re.I,
)
# A quote in italics: someone else's words, never checked.
_ITALIC_SPAN = re.compile(r"(?<!\*)\*(?!\*)[^*\n]+?(?<!\*)\*(?!\*)")

# Plain names for the shapes, used in the rewrite request.
SHAPE_NAMES: dict[str, str] = {
    "contrast": "says what something is not, then what it is",
    "trailing_not": 'ends on a ", not ..." correction',
    "not_but": 'a "not ... but ..." contrast',
    "not_just": 'a "not just ..." build-up',
    "reveal": 'a "A didn\'t. B did." reveal',
    "dash": "a dash used for drama",
    "stock_phrase": "a stock cover-letter phrase",
    "rather_than": 'one "rather than" too many',
    "fragments": "a run of very short sentences for effect",
}


@dataclass(frozen=True)
class Hit:
    kind: str
    sentence: str


def letter_body(letter_md: str) -> str:
    """The letter's body: no heading, contact line, date, addressee, Re: line or signature."""
    lines = [ln.strip() for ln in letter_md.splitlines()]
    kept: list[str] = []
    for ln in lines:
        if not ln or ln.startswith("#") or ln.startswith("**") or ln == "---":
            kept.append("")
            continue
        if " · " in ln or _DATE_LINE.match(ln):
            kept.append("")
            continue
        kept.append(ln)
    # The signature: the last non-empty line, when it is a short line with no sentence end.
    for i in range(len(kept) - 1, -1, -1):
        if kept[i]:
            if len(kept[i].split()) <= 4 and not kept[i].endswith((".", "!", "?")):
                kept[i] = ""
            break
    # Then the sign-off just above it, on its own line or at the end of the last sentence.
    for i in range(len(kept) - 1, -1, -1):
        if kept[i]:
            kept[i] = _SIGN_OFF.sub("", kept[i]).strip()
            break
    paragraphs = re.split(r"\n\s*\n", "\n".join(kept))
    return "\n\n".join(p.strip().replace("\n", " ") for p in paragraphs if p.strip())


def _sentence_spans(body: str) -> list[tuple[int, int]]:
    """(start, end) of each sentence, by position in ``body``; never across a line break."""
    spans: list[tuple[int, int]] = []
    for para in re.finditer(r"[^\n]+", body):
        begin = para.start()
        for gap in _SENTENCE_END.finditer(body, para.start(), para.end()):
            if _ABBREV_END.search(body[begin : gap.start()]):
                continue
            spans.append((begin, gap.start()))
            begin = gap.end()
        spans.append((begin, para.end()))
    return spans


def _sentence_at(spans: list[tuple[int, int]], body: str, pos: int) -> str:
    for s, e in spans:
        if s <= pos < e:
            return body[s:e]
    return body[pos : pos + 80]


def find_ai_cadence(letter_md: str) -> list[Hit]:
    """Every flagged shape in the letter's body, in order of position."""
    body = letter_body(letter_md)
    spans = _sentence_spans(body)
    # A quote in italics is someone else's words: a match that starts inside one is skipped.
    # The text itself is left alone, so a flagged sentence is quoted exactly as the letter has it.
    italics = [(m.start(), m.end()) for m in _ITALIC_SPAN.finditer(body)]

    def in_italics(pos: int) -> bool:
        return any(a <= pos < b for a, b in italics)

    found: list[tuple[int, Hit]] = []
    for kind, pattern in _PATTERNS:
        for m in pattern.finditer(body):
            if not in_italics(m.start()):
                found.append((m.start(), Hit(kind, _sentence_at(spans, body, m.start()))))

    rather = list(_RATHER_THAN.finditer(body))
    if len(rather) > _RATHER_THAN_LIMIT:
        m = rather[_RATHER_THAN_LIMIT]
        found.append((m.start(), Hit("rather_than", _sentence_at(spans, body, m.start()))))

    for run_len, max_words in _FRAGMENT_RUNS:
        run: list[tuple[int, int]] = []
        for st, en in spans:
            if run and "\n" in body[run[-1][1] : st]:
                run = []  # a run never crosses a paragraph break
            if len(body[st:en].split()) <= max_words:
                run.append((st, en))
                if len(run) == run_len:
                    found.append((run[0][0], Hit("fragments", " ".join(body[a:b] for a, b in run))))
            else:
                run = []

    found.sort(key=lambda pair: pair[0])
    return [hit for _, hit in found]


def flagged_sentences(hits: list[Hit]) -> list[str]:
    """Each flagged sentence once, in order."""
    seen: list[str] = []
    for h in hits:
        if h.sentence not in seen:
            seen.append(h.sentence)
    return seen


def revision_note(hits: list[Hit]) -> str:
    """The rewrite request appended to the prompt after a draft with hits."""
    lines = []
    for sentence in flagged_sentences(hits):
        kinds = sorted({h.kind for h in hits if h.sentence == sentence})
        lines.append(f'- "{sentence}" ({"; ".join(SHAPE_NAMES[k] for k in kinds)})')
    return (
        "REWRITE REQUEST: your first draft used sentence shapes that the rules forbid. "
        "Write the whole letter again from the start, following every rule, and use none "
        "of these shapes anywhere. Do not reword these sentences into the same shape; say "
        "the thing plainly once.\n" + "\n".join(lines)
    )


# ── the flag the job page reads ─────────────────────────────────────────────────

# A dot-file beside the letter: the job page skips dot-files and the folder view's
# _HIDE_FROM_VIEW_RE hides this name, so it never shows as a document. Its name
# carries the letter's own stem, so a later draft never inherits an earlier flag.
_FLAG_SUFFIX = ".voice.json"


def flag_path(letter_path: Path) -> Path:
    return letter_path.with_name(f".{letter_path.stem}{_FLAG_SUFFIX}")


def write_flag(letter_path: Path, hits: list[Hit]) -> None:
    """Record the sentences that still read as machine-written after the retry."""
    flag_path(letter_path).write_text(json.dumps({"lines": flagged_sentences(hits)}, indent=1))


def _squash(text: str) -> str:
    return " ".join(text.split())


def remaining_flagged_lines(letter_path: Path) -> list[str]:
    """The flagged sentences that are still in the letter as it reads now.

    A sentence the user has rewritten drops out, so editing the letter clears the
    flag line by line. Any unreadable or malformed flag reads as no flag.
    """
    try:
        data = json.loads(flag_path(letter_path).read_text())
        current = _squash(letter_path.read_text())
    except (OSError, ValueError):
        return []
    lines = data.get("lines") if isinstance(data, dict) else None
    if not isinstance(lines, list):
        return []
    return [s for s in lines if isinstance(s, str) and s.strip() and _squash(s) in current]
