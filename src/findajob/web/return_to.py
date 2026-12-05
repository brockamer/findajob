"""Where a route sends the operator afterwards (#1400, #1402, #1405, #1406).

``next`` on a form is a NAME, never a URL: only the exact values ``"job"``, ``"decide"``, ``"learned"``,
``"rules"`` and ``"next"`` select the job page, the decide deck, Learned, the rules page's In use section
and Next steps, and any other value (absent, empty, a URL, a path) means "no next", so the route redirects
where it always did. This is the same rule as ``routes.settings_free_mode.NEXT_TARGETS``. Each target's
address is built here (``job_page_url``, ``decide_url``, ``learned_url``, ``rules_url``, ``next_url``), so a
route never builds one from a request value.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from urllib.parse import quote, urlencode

JOB_PAGE = "job"
DECIDE = "decide"
LEARNED = "learned"
RULES = "rules"
NEXT = "next"

DECIDE_PATH = "/decide/"
NEXT_PATH = "/next/"
LEARNED_PATH = "/learned/"
RULES_PATH = "/board/filter-proposals/"
RULES_FRAGMENT = "#in-use"
MAX_N = 1000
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


def learned_url(*, done: str | None = None, error: str | None = None) -> str:
    """The Learned page: the fixed path ``/learned/`` plus ``done`` or ``action_error`` when set.

    The values go through ``urlencode``, so none can change the path or reach another host.
    """
    params: list[tuple[str, str]] = []
    if done:
        params.append(("done", done))
    if error:
        params.append(("action_error", error))
    return f"{LEARNED_PATH}?{urlencode(params)}" if params else LEARNED_PATH


def wants_rules(next_name: str | None) -> bool:
    """True only for the exact name ``"rules"`` (Undo on the rules page, #1406)."""
    return next_name == RULES


def rules_url(*, done: str | None = None, error: str | None = None) -> str:
    """The rules page at its In use section: the fixed path plus ``done`` or ``action_error`` and ``#in-use``.

    The values go through ``urlencode``, so none can change the path or reach another host.
    """
    params: list[tuple[str, str]] = []
    if done:
        params.append(("done", done))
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


def next_url(*, done: str | None = None, error: str | None = None) -> str:
    """The Next steps page: the fixed path ``/next/`` plus ``done`` or ``action_error`` when set.

    The values go through ``urlencode``, so none can change the path or reach another host.
    """
    params: list[tuple[str, str]] = []
    if done:
        params.append(("done", done))
    if error:
        params.append(("action_error", error))
    return f"{NEXT_PATH}?{urlencode(params)}" if params else NEXT_PATH


def parse_n(raw: str | None) -> int | None:
    """The deck's count of cards passed from a form value: 0..1000, or ``None`` for anything else."""
    if raw is None or _N_RE.fullmatch(raw) is None:
        return None
    value = int(raw)
    return value if value <= MAX_N else None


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
