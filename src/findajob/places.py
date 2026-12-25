"""The places a job is open in: ``jobs.location`` first, then ``jobs.other_locations`` (#1637).

A company board can list several places for one job. The first stays in ``location``, letter for letter
as the board gives it, because the fingerprint is made from it. The others go in ``other_locations``,
one per line. Code that decides whether two postings are the same job must never read that column: it
is empty for every job stored before it existed, so reading it would bring those jobs in again.

The names come from outside pages, so :func:`pack` caps how many are kept and how long each is.
Templates escape them like any other text.
"""

from __future__ import annotations

from collections.abc import Iterable

MAX_OTHER_PLACES = 30
MAX_PLACE_LENGTH = 100


def pack(first: str, others: Iterable[object]) -> str | None:
    """``others`` as stored: one place per line, without blanks, repeats or ``first``. None when none is left."""
    seen = {_clean(first).casefold()}
    kept: list[str] = []
    for other in others:
        place = _clean(other)
        if place and place.casefold() not in seen:
            seen.add(place.casefold())
            kept.append(place)
            if len(kept) == MAX_OTHER_PLACES:
                break
    return "\n".join(kept) or None


def unpack(stored: str | None) -> tuple[str, ...]:
    """The places in a stored ``other_locations`` value."""
    return tuple(place for line in (stored or "").split("\n") if (place := line.strip()))


def summary(first: str | None, stored: str | None) -> str:
    """The first place and how many more there are: "London, UK and 2 more places"."""
    all_places = [p for p in ((first or "").strip(), *unpack(stored)) if p]
    if len(all_places) < 2:
        return "".join(all_places)
    more = len(all_places) - 1
    return f"{all_places[0]} and {more} more {'place' if more == 1 else 'places'}"


def _clean(place: object) -> str:
    return " ".join(place.split())[:MAX_PLACE_LENGTH].strip() if isinstance(place, str) else ""
