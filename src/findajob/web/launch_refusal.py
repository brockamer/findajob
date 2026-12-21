"""The 409 a free-mode launch refusal (#1355) answers with, and the one a paused search (#1467) does.

Its ``detail`` is a sentence written for the user. ``static/htmx_errors.js``
shows a 409's ``detail`` in the toast only when the response carries
:data:`TOAST_DETAIL_HEADER`; every other 409 keeps the generic toast, because
their details are internal wording (stage names and the like).
"""

from __future__ import annotations

from fastapi import HTTPException

from findajob.web import pause_words

TOAST_DETAIL_HEADER = "X-Findajob-Toast-Detail"


def free_mode_refusal(sentence: str) -> HTTPException:
    """A 409 whose ``detail`` is ``sentence`` and which the toast may show as written."""
    return HTTPException(status_code=409, detail=sentence, headers={TOAST_DETAIL_HEADER: "1"})


class SearchPausedRefusal(HTTPException):
    """The 409 a launch of a paused job answers with while the search is paused (#1467).

    A type of its own, because ``board_actions._search_refusal_code`` must tell it from the
    free-mode refusal, which carries the same header.
    """


def search_paused_refusal() -> SearchPausedRefusal:
    return SearchPausedRefusal(status_code=409, detail=pause_words.REFUSED_TOAST, headers={TOAST_DETAIL_HEADER: "1"})
