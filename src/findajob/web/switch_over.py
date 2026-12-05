"""Old board and materials pages redirect to the redesigned pages (#1406).

A route-level dependency, not middleware: the middleware order (auth, cross-site, restore gate) stays
as it is, so an anonymous request is answered 401 before any redirect, and the onboarding guard that
runs ahead of this dependency still sends a fresh stack to ``/onboarding/``.

``TARGETS`` is keyed by the route template (``request.scope["route"].path``), never by the raw path,
so ``/materials/{fingerprint}`` matches one fingerprint and not the file route below it. Every
location is built from ``all_jobs.view_url`` or ``return_to.job_page_url`` alone: nothing from the
query string is reflected.

``FINDAJOB_CLASSIC_PAGES=1`` turns the redirects off and every old page renders again at its own
address. It is a temporary rollback switch, read at request time; #1407 removes it.

``full_page_only`` is the other half. The classic layout boosts its links and forms, and htmx would swap
a redesigned page's body under the classic ``<head>``. A boosted GET to a redesigned page therefore
answers ``HX-Redirect`` to its own address, so the browser does one full load. It does not read the
classic-pages switch: the redesigned pages exist in both modes.
"""

from __future__ import annotations

import os
from collections.abc import Callable

from fastapi import Request

from findajob.web.all_jobs import view_url
from findajob.web.return_to import job_page_url

CLASSIC_PAGES_ENV = "FINDAJOB_CLASSIC_PAGES"


class MovedToNewPage(Exception):
    """Raised by ``redirect_old_page``; ``create_app`` answers it with a 302 to ``location``."""

    def __init__(self, location: str) -> None:
        super().__init__(location)
        self.location = location


class NeedsFullPage(Exception):
    """Raised by ``full_page_only``; ``create_app`` answers it with ``HX-Redirect: location``."""

    def __init__(self, location: str) -> None:
        super().__init__(location)
        self.location = location


def _view(view_id: str) -> Callable[[Request], str]:
    return lambda request: view_url(view_id)


def _job_page(request: Request) -> str:
    return job_page_url(str(request.path_params["fingerprint"]))


TARGETS: dict[str, Callable[[Request], str]] = {
    "/": lambda request: "/next/",
    "/board/dashboard": _view("new"),
    "/board/applied": _view("applied"),
    "/board/review": _view("check"),
    "/board/waitlist": _view("later"),
    "/board/fallback": _view("backup"),
    "/board/rejected": _view("you-passed"),
    "/board/not-selected": _view("they-passed"),
    "/board/archive": _view("all"),
    "/materials/": _view("ready"),
    "/materials/{fingerprint}": _job_page,
}


def classic_pages() -> bool:
    """True while ``FINDAJOB_CLASSIC_PAGES`` is ``1``: the old pages render instead of redirecting."""
    return os.environ.get(CLASSIC_PAGES_ENV, "").strip() == "1"


def target_for(request: Request) -> str | None:
    """The new page for a GET to an old page, or ``None`` when the route is not a moved page."""
    if request.method != "GET":
        return None
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    build = TARGETS.get(path) if isinstance(path, str) else None
    return build(request) if build is not None else None


def redirect_old_page(request: Request) -> None:
    """Dependency: raise ``MovedToNewPage`` for an old page's GET while classic pages are off."""
    if classic_pages():
        return
    location = target_for(request)
    if location is not None:
        raise MovedToNewPage(location)


def full_page_only(request: Request) -> None:
    """Dependency: raise ``NeedsFullPage`` for a boosted GET (``HX-Boosted: true``) to a redesigned page.

    The location is the request's own path and query, as a same-origin path with exactly one leading
    slash.
    """
    if request.method != "GET" or request.headers.get("HX-Boosted", "").strip().lower() != "true":
        return
    # raw_path, still percent-encoded ASCII: the decoded path can hold a literal ? or # or a character a
    # header cannot carry. Not request.url.path: a path starting "//" parses as a host in a URL.
    raw = request.scope.get("raw_path")
    path = raw.decode("latin-1") if isinstance(raw, bytes) and raw else str(request.scope["path"])
    location = "/" + path.lstrip("/\\")
    query = request.scope.get("query_string", b"").decode("latin-1")
    if query:
        location += "?" + query
    raise NeedsFullPage(location)
