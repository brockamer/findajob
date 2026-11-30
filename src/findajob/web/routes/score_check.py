"""Do higher scores lead to interviews? (/board/score-check/, #1339).

A read-only page over findajob's own records. It shows one sentence, built
from the score the board shows (``relevance_score``), and the numbers under a
collapsed Details. The AI-score and would-score checks that ``score_check``
also returns are never put in the template context: nothing of the learning
trial appears on the board while it is in shadow.
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from findajob.calibration import Band, Verdict, score_check
from findajob.web.routes.materials import get_db

router = APIRouter()

TITLE = "Do higher scores lead to interviews?"

HEADLINES: dict[Verdict, str] = {
    "yes": "Yes — your higher-scored jobs have led to more interviews.",
    "no_clear_difference": (
        "No clear difference yet — so far, higher-scored jobs haven't clearly led to more interviews "
        "than lower-scored ones."
    ),
    "opposite": "Not so far — your lower-scored jobs have led to more interviews.",
    "not_enough": (
        "Not enough answers yet. This fills in as more of your applications get a reply, or go 30 days without one."
    ),
}

SCOPE_LINE = (
    "This counts the jobs you applied to that have an answer: an interview, an offer, a rejection, "
    "or no reply after 30 days. It uses only findajob's own records and sends nothing anywhere."
)


def _pct(k: int, n: int) -> int:
    """``k / n`` as a whole percent, rounded half up (Python's ``round`` is half-even)."""
    return (200 * k + n) // (2 * n)


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def band_line(band: Band) -> str:
    if not band.readable:
        return f"Scored {band.label}: Not enough decided jobs yet"
    return (
        f"Scored {band.label}: {_plural(band.jobs, 'job', 'jobs')} with an answer"
        f" · {_plural(band.interviews, 'interview', 'interviews')} ({_pct(band.interviews, band.jobs)}%)"
        f" · {_plural(band.offers, 'offer', 'offers')} ({_pct(band.offers, band.jobs)}%)"
    )


def waiting_line(n: int) -> str | None:
    if n == 0:
        return None
    return f"Still waiting to hear on {_plural(n, 'application', 'applications')}."


@router.get("/board/score-check/", response_class=HTMLResponse)
def index(
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    report = score_check(db)
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="board/score_check.html",
        context={
            "title": TITLE,
            "headline": HEADLINES[report.relevance.verdict],
            "scope_line": SCOPE_LINE,
            "band_lines": [band_line(b) for b in report.relevance.bands],
            "waiting_line": waiting_line(report.waiting),
        },
    )
