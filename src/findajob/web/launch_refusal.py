"""The 409 a free-mode launch refusal (#1355) answers with.

Its ``detail`` is a sentence written for the user. ``static/htmx_errors.js``
shows a 409's ``detail`` in the toast only when the response carries
:data:`TOAST_DETAIL_HEADER`; every other 409 keeps the generic toast, because
their details are internal wording (stage names and the like).
"""

from __future__ import annotations

from fastapi import HTTPException

TOAST_DETAIL_HEADER = "X-Findajob-Toast-Detail"


def free_mode_refusal(sentence: str) -> HTTPException:
    """A 409 whose ``detail`` is ``sentence`` and which the toast may show as written."""
    return HTTPException(status_code=409, detail=sentence, headers={TOAST_DETAIL_HEADER: "1"})
