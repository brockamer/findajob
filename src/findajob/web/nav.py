"""The top bar's items, shared by both layouts (#1406).

``ui/base.html`` (the redesigned pages) and ``_nav.html`` (the classic pages) loop over the lists
here and nothing else, so the two bars cannot drift. All three names are Jinja globals, registered
in ``findajob.web.app``.

A top-bar item lists the path prefixes it marks. The item whose matching prefix is the longest wins,
and the bare ``/`` matches only the path ``/`` itself. The Setup menu items are never marked.
"""

from __future__ import annotations

from typing import NamedTuple


class NavItem(NamedTuple):
    href: str
    label: str
    prefixes: tuple[str, ...]


NAV_ITEMS: tuple[NavItem, ...] = (
    NavItem("/next/", "Next steps", ("/", "/next/", "/decide/")),
    NavItem("/jobs/", "All jobs", ("/jobs/",)),
    NavItem(
        "/learned/",
        "Learned",
        ("/learned/", "/board/score-check/", "/board/filter-proposals/", "/board/rejections-review/"),
    ),
)

# (href, label), in menu order.
SETUP_ITEMS: tuple[tuple[str, str], ...] = (
    ("/ingest/", "Add a job"),
    ("/config/", "Your profile and search files"),
    ("/settings/reject-reasons/", "Settings"),
    ("/settings/archive-old/", "Archive old jobs"),
    ("/spending/", "Spending"),
    ("/tools/", "Tools"),
    ("/docs/", "Help"),
    ("/about/", "About"),
)


def active_href(path: str) -> str | None:
    """The ``href`` of the top-bar item that ``path`` falls under, or ``None`` when none does."""
    best_len = 0
    best: str | None = None
    for item in NAV_ITEMS:
        for prefix in item.prefixes:
            matches = path == "/" if prefix == "/" else path.startswith(prefix)
            if matches and len(prefix) > best_len:
                best_len, best = len(prefix), item.href
    return best
