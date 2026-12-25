"""The places a job is open in: ``jobs.location`` first, then ``jobs.other_locations`` (#1637).

A company board can list several places for one job. The first stays in ``location``, letter for letter
as the board gives it, because the fingerprint is made from it. The others go in ``other_locations``,
one per line. Code that decides whether two postings are the same job must never read that column: it
is empty for every job stored before it existed, so reading it would bring those jobs in again.

The names come from outside pages, so :func:`pack` caps how many are kept and how long each is. When it
leaves anything out, the last line is :data:`CUT`: a fitting place may be in the part that is missing,
so the location check lets such a job pass. Templates escape the names like any other text.
"""

from __future__ import annotations

from collections.abc import Iterable

MAX_OTHER_PLACES = 200
MAX_PLACE_LENGTH = 200
CUT = "…"


def pack(first: str, others: Iterable[object]) -> str | None:
    """``others`` as stored: one place per line, without blanks, repeats or ``first``. None when none is left."""
    seen = {_clean(first).casefold()}
    kept: list[str] = []
    cut = False
    for other in others:
        place = _clean(other)
        if place == CUT:  # the board's own "and more"
            cut = True
            continue
        if not place or place.casefold() in seen:
            continue
        if len(kept) == MAX_OTHER_PLACES:
            cut = True
            break
        seen.add(place.casefold())
        cut = cut or len(place) > MAX_PLACE_LENGTH
        kept.append(place[:MAX_PLACE_LENGTH].strip())
    return "\n".join([*kept, CUT] if cut else kept) or None


def unpack(stored: str | None) -> tuple[str, ...]:
    """The places in a stored ``other_locations`` value, without the :data:`CUT` line."""
    return tuple(place for line in (stored or "").split("\n") if (place := line.strip()) and place != CUT)


def is_cut(stored: str | None) -> bool:
    """True when the board listed more than is stored."""
    return (stored or "").split("\n")[-1] == CUT


def others_text(first: str | None, stored: str | None) -> str:
    """The other places in one line: "New York, NY; Paris, France", with "and more" at the end of a cut list."""
    names = _others(first, stored)
    return "; ".join([*names, "and more"] if names and is_cut(stored) else names)


def summary(first: str | None, stored: str | None) -> str:
    """The first place and how many more there are: "London, UK and 2 more places"."""
    names = [p for p in ((first or "").strip(), *_others(first, stored)) if p]
    if len(names) < 2:
        return "".join(names)
    more = len(names) - 1
    count = f"more than {more}" if is_cut(stored) and more >= MAX_OTHER_PLACES - 1 else str(more)
    return f"{names[0]} and {count} more {'place' if more == 1 else 'places'}"


def _others(first: str | None, stored: str | None) -> list[str]:
    """Without ``first``: adding a stored job again by hand can change its ``location`` to one of the others."""
    same = _clean(first).casefold()
    return [place for place in unpack(stored) if place.casefold() != same]


def _clean(place: object) -> str:
    """One line of text SQLite can store: half an emoji (a lone surrogate) would stop the whole search."""
    return " ".join(place.encode("utf-8", "ignore").decode("utf-8").split()) if isinstance(place, str) else ""
