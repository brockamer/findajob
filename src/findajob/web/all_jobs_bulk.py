"""Words, rules and result parameters for bulk actions on the All jobs list (#1463).

One module holds every approved word and the single count helper, ``count_words``,
which picks a singular or a plural form so no line ever reads "1 jobs". It also holds
the actions each view offers and the confirm rule. Confirm sentences carry ``{n}`` and
``{reason}`` placeholders for the page script to fill; they ride in attributes, not in
visible text (D10).

After a batch the route redirects with a few short parameters (``bulk``, ``bulk_n``,
``bulk_already``, ``bulk_skipped``, ``bulk_skip``, ``bulk_busy``). ``parse_result`` reads
them back and never echoes request text: names pass ``parse_fingerprint``, numbers a
strict digit match capped at ``BULK_CAP``, and unknown codes give ``None``. Titles in the
line come only from the database.

A job already in the target state is neither changed nor skipped; the line shows it as the
"already" tail (D1). Ticked jobs that left the view are counted as skipped and named, while
unknown or malformed ones are dropped (D2). Named titles follow the view's sort order,
left-the-view jobs after gate refusals, at most five (D4). The line cannot be checked against the database, so a
reload repeats it until the user navigates away (D8).
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from findajob import actions
from findajob.web.job_actions import BRING_BACK_FROM_ARCHIVE
from findajob.web.job_story import display_title
from findajob.web.return_to import parse_fingerprint

CONFIRM_OVER = 10
CONFIRM_PASS = 2

LABELS: dict[str, str] = {
    "later": "Later",
    "pass": "Pass ▾",
    "withdrew": "I withdrew",
    "archive": "Archive",
    "unarchive": BRING_BACK_FROM_ARCHIVE,
    "applied": "I applied",
}

CONFIRM: dict[str, str] = {
    "pass": 'Pass on {n} jobs as "{reason}"? findajob learns from each one.',
    "later": "Move {n} jobs to Later?",
    "archive": "Archive {n} jobs? You can bring them back from Archived.",
    "withdrew": "Mark {n} jobs as withdrawn?",
    "unarchive": "Bring back {n} jobs to your lists?",
    "applied": "Mark {n} jobs as applied?",
}

YES = "Yes, do it"
CANCEL = "Cancel"
CLEAR = "Clear"
SELECT_SHOWN = "Select all shown"
SELECT_WORD = "Select"
SELECTED = "selected"

RESULT: dict[str, tuple[str, str]] = {
    "pass": ("Passed on 1 job.", "Passed on {n} jobs."),
    "later": ("Moved 1 job to Later.", "Moved {n} jobs to Later."),
    "archive": ("Archived 1 job.", "Archived {n} jobs."),
    "withdrew": ("Marked 1 job as withdrawn.", "Marked {n} jobs as withdrawn."),
    "unarchive": ("Brought back 1 job.", "Brought back {n} jobs."),
    "applied": ("Marked 1 job as applied.", "Marked {n} jobs as applied."),
}
NO_CHANGE = "No jobs changed."
LIST_CHANGED = "Nothing was done. The list has changed since you opened it. Check it and try again."
OVER_CAP = "You can change up to 500 jobs at once. Narrow the view and try again."
SKIPPED_ONE = "1 skipped because it changed or findajob is working on it: {title}."
SKIPPED_MANY = "{n} skipped because they changed or findajob is working on them: {titles}"
# "I applied" skips a job whose own page offers no "I applied" (not researched yet, or past applying), so it
# says that instead (#1560). Every other action keeps the line above.
SKIPPED_APPLIED_ONE = "1 skipped because it can't be marked as applied right now: {title}."
SKIPPED_APPLIED_MANY = "{n} skipped because they can't be marked as applied right now: {titles}"
BUSY: tuple[str, str] = (
    "1 not changed because findajob is busy right now. Try again in a minute.",
    "{n} not changed because findajob is busy right now. Try again in a minute.",
)
ALREADY: tuple[str, str] = ("1 was already there.", "{n} were already there.")

_LATER_PASS_ARCHIVE = ("later", "pass", "archive")
# "I applied" sits on Ready for you and All only (#1560); on All the route skips a job with no briefing.
VIEW_ACTIONS: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(("all", "ready"), ("applied", *_LATER_PASS_ARCHIVE)),
    **dict.fromkeys(("new", "check", "fair", "weak"), _LATER_PASS_ARCHIVE),
    **dict.fromkeys(("later", "backup"), ("pass", "archive")),
    **dict.fromkeys(("applied", "interviewing", "offer"), ("withdrew", "archive")),
    **dict.fromkeys(("you-passed", "they-passed", "withdrew"), ("archive",)),
    "archived": ("unarchive",),
    "researching": (),
}

MAX_NAMED = 5
RESULT_CODES = frozenset({*actions.BULK_ACTIONS, "over", "changed"})


def list_digest(fingerprints: Sequence[str]) -> str:
    """A short digest of a view's fingerprint set; "Select all" carries it so the server can tell the list moved."""
    return hashlib.sha256("\n".join(sorted(fingerprints)).encode()).hexdigest()[:16]


_NUMBER_RE = re.compile(r"^[0-9]{1,3}\Z")


def count_words(n: int, one: str, many: str) -> str:
    """The one count helper: the singular form for 1, the plural form otherwise."""
    return (one if n == 1 else many).format(n=n)


def select_all_in_view(n: int) -> str:
    return f"Select all {n} in this view"


def needs_confirm(action: str, n: int) -> bool:
    return n > CONFIRM_OVER or (action == "pass" and n >= CONFIRM_PASS)


@dataclass(frozen=True)
class BulkOutcome:
    code: str
    changed: int = 0
    already: int = 0
    skipped: int = 0
    named: tuple[str, ...] = ()
    busy: int = 0

    def pairs(self) -> list[tuple[str, str]]:
        out = [("bulk", self.code)]
        if self.code in ("over", "changed"):
            return out
        out.append(("bulk_n", str(self.changed)))
        if self.already:
            out.append(("bulk_already", str(self.already)))
        if self.skipped:
            out.append(("bulk_skipped", str(self.skipped)))
            if self.named:
                out.append(("bulk_skip", ",".join(self.named)))
        if self.busy:
            out.append(("bulk_busy", str(self.busy)))
        return out


def result_pairs(
    code: str,
    *,
    changed: int = 0,
    already: int = 0,
    skipped: Sequence[str] = (),
    busy: int = 0,
) -> list[tuple[str, str]]:
    named = tuple(n for n in skipped if parse_fingerprint(n) is not None and "," not in n)[:MAX_NAMED]
    return BulkOutcome(code, changed, already, len(skipped), named, busy).pairs()


def _number(raw: str | None) -> int | None:
    if raw is None or _NUMBER_RE.match(raw) is None:
        return None
    value = int(raw)
    return value if value <= actions.BULK_CAP else None


def parse_result(params: Mapping[str, str]) -> BulkOutcome | None:
    code = params.get("bulk")
    if code not in RESULT_CODES:
        return None
    if code in ("over", "changed"):
        return BulkOutcome(code)
    changed = _number(params.get("bulk_n"))
    if changed is None:
        return None
    counts: dict[str, int] = {}
    for key in ("bulk_already", "bulk_skipped", "bulk_busy"):
        raw = params.get(key)
        if raw is None:
            counts[key] = 0
            continue
        value = _number(raw)
        if value is None:
            return None
        counts[key] = value
    skipped = counts["bulk_skipped"]
    limit = min(MAX_NAMED, skipped)
    names: list[str] = []
    for part in (params.get("bulk_skip") or "").split(",", MAX_NAMED * 2):
        name = parse_fingerprint(part)
        if name is not None and name not in names:
            names.append(name)
        if len(names) >= limit:
            break
    named = tuple(names)
    return BulkOutcome(code, changed, counts["bulk_already"], skipped, named, counts["bulk_busy"])


def _titles(db: sqlite3.Connection, names: Sequence[str]) -> list[str]:
    if not names:
        return []
    marks = ",".join("?" * len(names))
    rows = db.execute(
        f"SELECT fingerprint, title, synthetic FROM jobs WHERE fingerprint IN ({marks})",  # noqa: S608
        tuple(names),
    ).fetchall()
    by_fp = {r[0]: display_title(r[1], bool(r[2])) for r in rows}
    return [by_fp[n] for n in names if by_fp.get(n)]


def _skipped_sentence(db: sqlite3.Connection, outcome: BulkOutcome) -> str:
    titles = _titles(db, outcome.named)
    one, many = (
        (SKIPPED_APPLIED_ONE, SKIPPED_APPLIED_MANY) if outcome.code == "applied" else (SKIPPED_ONE, SKIPPED_MANY)
    )
    if outcome.skipped == 1:
        if titles:
            return one.format(title=titles[0])
        return one.split(": {title}")[0] + "."
    if not titles:
        return many.split(": {titles}")[0].format(n=outcome.skipped) + "."
    more = outcome.skipped - len(titles)
    tail = f"… and {more} more." if more > 0 else "."
    return many.format(n=outcome.skipped, titles=", ".join(titles) + tail)


def bulk_line(db: sqlite3.Connection, outcome: BulkOutcome) -> str:
    if outcome.code == "changed":
        return LIST_CHANGED
    if outcome.code == "over":
        return OVER_CAP
    parts = [count_words(outcome.changed, *RESULT[outcome.code]) if outcome.changed else NO_CHANGE]
    if outcome.already:
        parts.append(count_words(outcome.already, *ALREADY))
    if outcome.skipped:
        parts.append(_skipped_sentence(db, outcome))
    if outcome.busy:
        parts.append(count_words(outcome.busy, *BUSY))
    return " ".join(parts)
