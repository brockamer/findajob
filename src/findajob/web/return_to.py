"""Where a route sends the operator afterwards (#1400, #1402, #1405, #1406).

``next`` on a form is a NAME, never a URL: only the exact values ``"job"``, ``"decide"``, ``"learned"``,
``"rules"`` and ``"next"`` select the job page, the decide deck, Learned, the rules page's In use section
and Next steps, and any other value (absent, empty, a URL, a path) means "no next", so the route redirects
where it always did. This is the same rule as ``routes.settings_free_mode.NEXT_TARGETS``. Each target's
address is built here (``job_page_url``, ``decide_url``, ``learned_url``, ``rules_url``, ``next_url``), so a
route never builds one from a request value.

A job page also knows the list it was opened from (#1461). Its URL carries ``from=jobs`` (All jobs, with the
list's own filters and sort as further pairs), ``from=next`` (Next steps) or ``from=decide`` (the new-matches
deck, with its own ``n`` and ``skip`` pairs): the same rule, a NAME and never a URL. :class:`Origin` holds
that origin; the page's back link, its form addresses and its redirects are built from it, from the fixed
names and from pairs the caller got out of ``ListState.parse``, :func:`parse_n` or :func:`parse_skips`, never
from a raw request value. This module imports nothing from findajob, so the All jobs module can use it; the
code that reads an origin out of a request lives in ``findajob.web.all_jobs.origin_from``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import quote, urlencode

JOB_PAGE = "job"
DECIDE = "decide"
LEARNED = "learned"
RULES = "rules"
NEXT = "next"
FROM_ALL_JOBS = "jobs"
# What a job-page action finished with, as the list answers it (``?done=`` and ``&job=``, #1461).
LATER = "later"
PASSED = "passed"
THEY_PASSED = "they_passed"
WITHDREW = "withdrew"
BROUGHT_BACK = "brought_back"  # Bring back from the Archived chip (#1465)
LEFT_QUEUE = "left_queue"  # Take out of the queue (#1523)
LIST_DONE = frozenset({LATER, PASSED, THEY_PASSED, WITHDREW, BROUGHT_BACK, LEFT_QUEUE})
# The words of the back link. One place, so they are easy to change.
BACK_TO_ALL_JOBS = "Back to All jobs"
BACK_TO_NEXT = "Back to Next steps"
BACK_TO_NEW_MATCHES = "Back to new matches"

ALL_JOBS_PATH = "/jobs/"
DECIDE_PATH = "/decide/"
NEXT_PATH = "/next/"
LEARNED_PATH = "/learned/"
RULES_PATH = "/board/filter-proposals/"
RULES_FRAGMENT = "#in-use"
MAX_N = 1000
MAX_RULE_ID = 2**31 - 1
MAX_SKIPS = 200
_N_RE = re.compile(r"[0-9]{1,4}")
_SKIP_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def wants_job_page(next_name: str | None) -> bool:
    """True only for the exact name ``"job"``."""
    return next_name == JOB_PAGE


def job_page_url(fingerprint: str) -> str:
    """The job page for ``fingerprint``, with the fingerprint URL-quoted."""
    return f"/jobs/{quote(fingerprint, safe='')}/"


def wants_decide(next_name: str | None) -> bool:
    """True only for the exact name ``"decide"`` (#1402)."""
    return next_name == DECIDE


def wants_learned(next_name: str | None) -> bool:
    """True only for the exact name ``"learned"`` (Undo on the Learned page, #1405)."""
    return next_name == LEARNED


def _done_pairs(done: str | None, n: int | None) -> list[tuple[str, str]]:
    """``done`` when set, and ``n`` only with it and only as an int in 0..:data:`MAX_N` (#1474)."""
    params: list[tuple[str, str]] = []
    if done:
        params.append(("done", done))
        if n is not None and 0 <= n <= MAX_N:
            params.append(("n", str(n)))
    return params


def learned_url(*, done: str | None = None, error: str | None = None, n: int | None = None) -> str:
    """The Learned page: the fixed path ``/learned/`` plus ``done`` or ``action_error`` when set.

    ``n`` (a count a notice words) is kept only with a ``done`` and only in 0..:data:`MAX_N`. The values go
    through ``urlencode``, so none can change the path or reach another host.
    """
    params = _done_pairs(done, n)
    if error:
        params.append(("action_error", error))
    return f"{LEARNED_PATH}?{urlencode(params)}" if params else LEARNED_PATH


def wants_rules(next_name: str | None) -> bool:
    """True only for the exact name ``"rules"`` (Undo on the rules page, #1406)."""
    return next_name == RULES


def rules_url(*, done: str | None = None, error: str | None = None, n: int | None = None) -> str:
    """The rules page at its In use section: the fixed path plus ``done`` or ``action_error`` and ``#in-use``.

    ``n`` is kept as in :func:`learned_url`. The values go through ``urlencode``, so none can change the path
    or reach another host.
    """
    params = _done_pairs(done, n)
    if error:
        params.append(("action_error", error))
    query = f"?{urlencode(params)}" if params else ""
    return f"{RULES_PATH}{query}{RULES_FRAGMENT}"


def rules_page_url(*, error: str | None = None) -> str:
    """The rules page at the top (no section fragment): the fixed path plus ``action_error`` when set.

    The value goes through ``urlencode``, so it cannot change the path or reach another host.
    """
    return f"{RULES_PATH}?{urlencode([('action_error', error)])}" if error else RULES_PATH


def wants_next(next_name: str | None) -> bool:
    """True only for the exact name ``"next"`` (an action taken on the Next steps page, #1406)."""
    return next_name == NEXT


def next_url(
    *,
    done: str | None = None,
    error: str | None = None,
    job: str | None = None,
    n: int | None = None,
    rule: int | None = None,
    batch: str | None = None,
) -> str:
    """The Next steps page: the fixed path ``/next/`` plus ``done``, ``job``, ``n``, ``rule``, ``batch``,
    ``action_error``.

    ``job`` is kept only with a ``done`` and only when it is a well-formed fingerprint
    (:func:`parse_fingerprint`). ``n`` is kept only with a ``done`` and only in 0..:data:`MAX_N`. ``rule`` (a
    suggested rule's id, #1559) is kept only with a ``done`` and only as a positive int up to
    :data:`MAX_RULE_ID`. ``batch`` (an archive batch id, #1485) is kept only with a ``done`` and only when it
    passes the fingerprint check. The values go through ``urlencode``, so none can change the path or reach
    another host.
    """
    params: list[tuple[str, str]] = []
    if done:
        params.append(("done", done))
        if (fingerprint := parse_fingerprint(job)) is not None:
            params.append(("job", fingerprint))
        if n is not None and 0 <= n <= MAX_N:
            params.append(("n", str(n)))
        if rule is not None and 1 <= rule <= MAX_RULE_ID:
            params.append(("rule", str(rule)))
        if (batch_id := parse_fingerprint(batch)) is not None:
            params.append(("batch", batch_id))
    if error:
        params.append(("action_error", error))
    return f"{NEXT_PATH}?{urlencode(params)}" if params else NEXT_PATH


def parse_fingerprint(raw: str | None) -> str | None:
    """``raw`` when it is 1 to 64 letters, digits, ``_`` or ``-`` (the deck's skip rule), else ``None``."""
    if raw is None or _SKIP_RE.fullmatch(raw) is None:
        return None
    return raw


def result_pairs(done: str | None, job: str | None) -> list[tuple[str, str]]:
    """``done`` and ``job`` for a list page's one-line result, or ``[]`` unless both are well formed.

    ``done`` must be one of :data:`LIST_DONE` and ``job`` a fingerprint (:func:`parse_fingerprint`).
    """
    fingerprint = parse_fingerprint(job)
    if done not in LIST_DONE or fingerprint is None:
        return []
    return [("done", str(done)), ("job", fingerprint)]


@dataclass(frozen=True)
class Origin:
    """The list a job page was opened from: its name (``jobs``, ``next`` or ``decide``) and, for All jobs, the
    list's own query pairs; for the deck, its ``n`` and ``skip`` pairs. Build ``list_pairs`` from
    ``ListState.pairs()`` or from :func:`parse_n` and :func:`parse_skips`; this class does not check them.
    """

    name: str
    list_pairs: tuple[tuple[str, str], ...] = ()

    def pairs(self) -> list[tuple[str, str]]:
        """``from`` first, then the list's pairs: what a job-page address carries."""
        return [("from", self.name), *self.list_pairs]

    def query(self) -> str:
        """The origin as a query string with its leading ``?``, every value ``urlencode``d."""
        return "?" + urlencode(self.pairs())

    def list_url(self, *, done: str | None = None, job: str | None = None) -> str:
        """The list this origin names: Next steps, the deck, or All jobs with its pairs.

        ``done`` and ``job`` (the one-line result a list page shows) are added only when well formed.
        The deck has no result line. It deals the next card after Later or Pass (``n`` rises by one, as
        it does when the card's own choice moves on) and the same card otherwise.
        """
        if self.name == NEXT:
            return next_url(done=done, job=job)
        if self.name == DECIDE:
            return self._deck_url(moved=done in (LATER, PASSED) and parse_fingerprint(job) is not None)
        pairs = [*self.list_pairs, *result_pairs(done, job)]
        return f"{ALL_JOBS_PATH}?{urlencode(pairs)}" if pairs else ALL_JOBS_PATH

    def answers(self, code: str) -> bool:
        """True when this origin's list shows the result of ``code`` (one of :data:`LIST_DONE`).

        All jobs and Next steps show every code. The deck deals the next card and shows no line, so it
        answers Later and Pass only: every other code stays on the job page.
        """
        return self.name != DECIDE or code in (LATER, PASSED)

    def _deck_url(self, *, moved: bool) -> str:
        n = parse_n(next((v for k, v in self.list_pairs if k == "n"), None))
        if moved and n is not None:
            n += 1
        return decide_url(n=n, skip=[v for k, v in self.list_pairs if k == "skip"])

    @property
    def back_label(self) -> str:
        if self.name == NEXT:
            return BACK_TO_NEXT
        return BACK_TO_NEW_MATCHES if self.name == DECIDE else BACK_TO_ALL_JOBS


ALL_JOBS_ORIGIN = Origin(FROM_ALL_JOBS)
NEXT_ORIGIN = Origin(NEXT)


def parse_n(raw: str | None) -> int | None:
    """A count carried in a form value or query (the deck's cards passed, a restored count): 0..1000, else ``None``."""
    if raw is None or _N_RE.fullmatch(raw) is None:
        return None
    value = int(raw)
    return value if value <= MAX_N else None


def parse_rule_id(raw: str | None) -> int | None:
    """A suggested rule's id carried in a query: a positive int of at most :data:`MAX_RULE_ID`, else ``None``."""
    if raw is None or re.fullmatch(r"[0-9]{1,10}", raw) is None:
        return None
    value = int(raw)
    return value if 1 <= value <= MAX_RULE_ID else None


def parse_skips(values: Iterable[str]) -> list[str]:
    """The deck's skipped fingerprints: each kept only when it is 1 to 64 letters, digits, ``_`` or ``-``.

    At most 200 are kept, in their order: past the cap the OLDEST drop out, so the newest skip (the
    card just skipped) is always kept and Skip never reloads the same card. A job whose skip drops
    out comes back into the deck. The decide page and ``decide_url`` share this rule.
    """
    return [s for s in values if _SKIP_RE.fullmatch(s)][-MAX_SKIPS:]


def decide_url(
    *,
    n: int | None,
    skip: Iterable[str],
    done: str | None = None,
    error: str | None = None,
) -> str:
    """The deck URL: the fixed path ``/decide/`` plus ``n``, ``skip``, ``done`` and ``action_error``.

    ``n`` is kept only as an int in 0..1000. A ``skip`` is kept only when it is 1 to 64 letters,
    digits, ``_`` or ``-`` (at most the newest 200 are kept). Everything goes through ``urlencode``, so no
    value can change the path or reach another host.
    """
    params: list[tuple[str, str]] = []
    if n is not None and 0 <= n <= MAX_N:
        params.append(("n", str(n)))
    params.extend(("skip", s) for s in parse_skips(skip))
    if done:
        params.append(("done", done))
    if error:
        params.append(("action_error", error))
    return f"{DECIDE_PATH}?{urlencode(params)}" if params else DECIDE_PATH
