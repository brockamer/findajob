"""Find a dead company job board's new address, or say we cannot (#1473).

When a board answers 404, the company may have moved to another slug or another
applicant tracking system. ``resolve`` looks for that board and reports
``repaired`` only when exactly ONE board verifies: it is live and the provider's own
name for it matches the company. The anti-goal is switching to ANOTHER company's board,
so every doubt resolves to "do nothing":

* two boards verify                     -> ``ambiguous``
* a live board's name page raised an exception or answered a status other than 200 or 404
                                        -> ``unreachable`` (retried later, never switched)
* any request failed, even a liveness probe -> ``unreachable`` (it could hide a second board);
  only HTTP 200 and 404 are answers, every other status and every exception is a failure
* a live board with a different name, or whose name page answered 200 with no usable name
                                        -> no match (``unverified`` when nothing verifies)

The feed-repair step (#1473) calls it for each dead board. The onboarding
slug finder (#1139) reuses it. It makes no RapidAPI request and no LLM call.

No-drift rule: the liveness endpoints, the User-Agent, the timeout and the worker
bound are ``feed_probe``'s own, never a copy.

Contract: ``resolve`` never raises. Its one ``board_resolve`` event carries the
slug and the outcome but never a company name, and no error text.
"""

from __future__ import annotations

import html
import re
import threading
import unicodedata
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Literal

import requests

from findajob import audit
from findajob.fetchers.feed_probe import (
    _DEFAULT_MAX_WORKERS,
    _DEFAULT_TIMEOUT,
    _PROBE_KINDS,
    _UA,
    is_plausible_company_name,
)

Outcome = Literal["repaired", "none_found", "unverified", "ambiguous", "unreachable"]

# Trailing words that say what kind of legal entity a company is. They are not
# part of a board's name: "Acme Robotics, Inc." and "Acme Robotics" are one name.
LEGAL_SUFFIXES = frozenset({"inc", "llc", "ltd", "corp", "corporation", "co", "company", "plc", "gmbh"})

# A trailing word that many companies drop from their board's address
# ("Acme Robotics Labs" may live at "acmerobotics"). Used to widen the slug
# candidates only. It never widens the name a board must have.
DESCRIPTORS = frozenset({"technologies", "technology", "labs", "ai", "hq", "group", "holdings"})

# The most slug guesses tried for one dead board (3 kinds each: 18 liveness requests at most).
MAX_CANDIDATES = 6

# What a slug guess must look like to be requested at all. Every provider's own pattern accepts this.
SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")

# The ATS kinds a dead board may move to. Workday and Gem have no name page to check, so never a target.
TARGET_KINDS = ("greenhouse", "lever", "ashby")

# The address written to feed_urls.txt for each kind (the slug fills the braces).
REPAIR_URLS: dict[str, str] = {
    "greenhouse": "https://boards.greenhouse.io/{slug}",
    "lever": "https://jobs.lever.co/{slug}",
    "ashby": "https://jobs.ashbyhq.com/{slug}",
}

# Where the provider states the board's own name (the slug fills the braces).
# Greenhouse: the JSON field "name". Lever: the page <title>. Ashby: the page <title> without a trailing " Jobs".
NAME_URLS: dict[str, str] = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{slug}",
    "lever": "https://jobs.lever.co/{slug}",
    "ashby": "https://jobs.ashbyhq.com/{slug}",
}

_LIVENESS_URLS: dict[str, str] = {kind: template for kind, _slug_re, template in _PROBE_KINDS}

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_TOKEN_RE = re.compile(r"[^\W_]+")


@dataclass(frozen=True)
class Resolution:
    """What ``resolve`` found. ``kind``, ``slug``, ``url`` and ``name`` are set only for ``repaired``."""

    outcome: Outcome
    kind: str | None = None
    slug: str | None = None
    url: str | None = None
    name: str | None = None
    requests: int = 0


def _tokens(name: str) -> list[str]:
    """Lowercase alphanumeric tokens, without trailing legal-suffix words (always keeps one token)."""
    tokens = _TOKEN_RE.findall(name.lower())
    while len(tokens) > 1 and tokens[-1] in LEGAL_SUFFIXES:
        tokens.pop()
    return tokens


def normalize_name(name: str) -> str:
    """The identity key of a company name: lowercase letters and digits, no legal suffix, no separators."""
    return "".join(_tokens(name))


def candidates(company: str | None, dead_slug: str) -> list[str]:
    """The slugs worth trying for a dead board: at most ``MAX_CANDIDATES`` safe, distinct guesses.

    Named mode (``company`` given): the dead slug, the name joined, the name hyphenated, and
    the same two without a trailing descriptor word. Slug-only mode (``company is None``):
    the dead slug in three spellings. The dead slug always comes first.
    """
    dead = dead_slug.lower()
    if company is None:
        guesses = [dead, re.sub(r"[^a-z0-9]+", "-", dead).strip("-"), re.sub(r"[^a-z0-9]", "", dead)]
    else:
        tokens = _tokens(company)
        guesses = [dead, "".join(tokens), "-".join(tokens)]
        if len(tokens) > 1 and tokens[-1] in DESCRIPTORS:
            guesses += ["".join(tokens[:-1]), "-".join(tokens[:-1])]
    seen: set[str] = set()
    result: list[str] = []
    for guess in guesses:
        if SAFE_SLUG_RE.fullmatch(guess) and guess not in seen:
            seen.add(guess)
            result.append(guess)
    return result[:MAX_CANDIDATES]


class _Counter:
    """A thread-safe count of the GETs sent."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.n = 0

    def bump(self) -> None:
        with self._lock:
            self.n += 1


def _answered(status: int) -> bool:
    """Only 200 (the board is there) and 404 (it is not) are answers, as in ``feed_probe._classify``.

    Every other status (400, 401, 403, a redirect, 429, 5xx) says nothing about the board, so the
    request counts as failed: the lookup is incomplete and nothing is switched.
    """
    return status in (200, 404)


def _display_name(raw: object) -> str | None:
    """The provider's name for a board if it is safe to show and to write to a file, else None.

    A name with a line break, a ``#`` (the comment marker in feed_urls.txt), any other control,
    format (such as U+200B or U+202E) or line-separator character, or one that is not word-like
    (``is_plausible_company_name``) is never used, so it can neither split a line, start a comment
    nor hide text.
    """
    if not isinstance(raw, str):
        return None
    text = html.unescape(raw)
    if "#" in text:
        return None
    for ch in text:
        category = unicodedata.category(ch)
        if category in ("Zl", "Zp", "Cf") or (category == "Cc" and ch != " " and ch != "\t"):
            return None
    text = text.strip()
    if not text or not is_plausible_company_name(text):
        return None
    return " ".join(text.split())


def _title(page: str) -> str | None:
    match = _TITLE_RE.search(page)
    return match.group(1) if match else None


def _liveness(kind: str, slug: str, timeout: float, counter: _Counter) -> Literal["live", "failed", "other"]:
    """One streamed GET to the board's list endpoint.

    ``live`` is 200 and ``other`` is 404. ``failed`` is anything else: an exception or any other
    status says nothing about the board.
    """
    counter.bump()
    try:
        resp = requests.get(
            _LIVENESS_URLS[kind].format(slug=slug), headers={"User-Agent": _UA}, timeout=timeout, stream=True
        )
    except requests.RequestException:
        return "failed"
    try:
        status = resp.status_code
    finally:
        resp.close()
    if status == 200:
        return "live"
    return "other" if _answered(status) else "failed"


def _provider_name(
    kind: str, slug: str, timeout: float, counter: _Counter
) -> tuple[Literal["known", "unknown"], str | None]:
    """One GET to the board's name page. ``unknown`` unless the page answered 200 or 404.

    An exception or any other status leaves the board's identity unknown. A page that answered but
    holds no usable name (a 404, or a 200 with no safe name) is ``("known", None)``: that board is
    not verified.
    """
    counter.bump()
    try:
        resp = requests.get(NAME_URLS[kind].format(slug=slug), headers={"User-Agent": _UA}, timeout=timeout)
    except requests.RequestException:
        return "unknown", None
    try:
        status = resp.status_code
        if not _answered(status):
            return "unknown", None
        if status != 200:
            return "known", None
        try:
            if kind == "greenhouse":
                data = resp.json()
                raw = data.get("name") if isinstance(data, dict) else None
            else:
                raw = _title(resp.text)
                if raw is not None:
                    raw = raw.strip()
                    if kind == "ashby":
                        raw = raw.removesuffix(" Jobs")
        except (ValueError, TypeError, AttributeError):
            return "known", None
        return "known", _display_name(raw)
    finally:
        resp.close()


def _map(workers: int, func: Callable[[tuple[str, str]], object], items: list[tuple[str, str]]) -> list:
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(items)))) as executor:
        return list(executor.map(func, items))


def _resolve(
    company: str | None,
    dead_kind: str,
    dead_slug: str,
    exclude: frozenset[tuple[str, str]],
    timeout: float,
    max_workers: int,
    counter: _Counter,
) -> Resolution:
    key = normalize_name(company if company is not None else dead_slug)
    targets = [
        (kind, cand)
        for cand in candidates(company, dead_slug)
        for kind in TARGET_KINDS
        if not (kind == dead_kind and cand == dead_slug.lower()) and (kind, cand) not in exclude
    ]

    liveness = _map(max_workers, lambda t: _liveness(t[0], t[1], timeout, counter), targets)
    live = [t for t, state in zip(targets, liveness, strict=True) if state == "live"]
    names = _map(max_workers, lambda t: _provider_name(t[0], t[1], timeout, counter), live)

    verified: list[tuple[str, str, str]] = []
    unknown = 0
    for (kind, slug), (state, display) in zip(live, names, strict=True):
        if state == "unknown":
            unknown += 1
        elif display is not None and key and normalize_name(display) == key:
            verified.append((kind, slug, display))

    n = counter.n
    if len(verified) >= 2:
        return Resolution("ambiguous", requests=n)
    if unknown or any(state == "failed" for state in liveness):
        # Incomplete evidence: a failed request could hide a second board with the same name.
        return Resolution("unreachable", requests=n)
    if len(verified) == 1:
        kind, slug, display = verified[0]
        return Resolution("repaired", kind, slug, REPAIR_URLS[kind].format(slug=slug), display, requests=n)
    if live:
        return Resolution("unverified", requests=n)
    return Resolution("none_found", requests=n)


def resolve(
    company: str | None,
    dead_kind: str,
    dead_slug: str,
    *,
    exclude: frozenset[tuple[str, str]] = frozenset(),
    timeout: float = _DEFAULT_TIMEOUT,
    max_workers: int = _DEFAULT_MAX_WORKERS,
) -> Resolution:
    """Find the one verified new address of a dead board. Never raises.

    ``company`` is the name the operator gave the feed line, or None for a line with no comment
    (the dead slug then stands in for the name). The dead board itself is never a candidate.
    ``exclude`` holds ``(kind, slug)`` targets that must not be tried, such as a move the operator
    undid: they are never requested, so they never count toward "exactly one".

    The outcome rules, in order: two or more verified boards is ``ambiguous``; any request, a
    liveness probe or a live board's name page, that raised an exception or answered a status other
    than 200 or 404 makes the lookup ``unreachable`` (retried later, never switched); one verified
    board is ``repaired``; a live board with no matching name (a name page that answered 200 with
    no usable name is no match) is ``unverified``; else ``none_found``.

    Exactly one ``board_resolve`` event is logged per call. It carries no company name.
    The onboarding slug finder (#1139) reuses this function.
    """
    if company is not None and not company.strip():
        company = None  # a blank name names nothing: the dead slug stands in for it
    mode = "named" if company is not None else "slug_only"
    counter = _Counter()
    try:
        result = _resolve(company, dead_kind, dead_slug, exclude, timeout, max_workers, counter)
    except Exception:  # noqa: BLE001 - the resolver must never stop its caller
        result = Resolution("unreachable", requests=counter.n)
    try:
        audit.log_event(
            "board_resolve",
            kind=dead_kind,
            slug=dead_slug,
            outcome=result.outcome,
            requests=result.requests,
            mode=mode,
        )
    except Exception:  # noqa: BLE001 - a full disk must not stop the repair either
        pass
    return result
