"""Is the match working? (/board/score-check/, #1339, restyled in #1405).

A read-only page over findajob's own records. It shows one sentence, built
from the match the board shows (``relevance_score``), and the numbers under a
collapsed Details. The AI-score and would-score checks that ``score_check``
also returns are never put in the template context: nothing of the learning
trial appears on the board while it is in shadow.

The page renders ``learned/score_check.html`` on the new shell. Its verdict sentences are the
Learned page's (:data:`findajob.web.learned.VERDICT_SENTENCES`), so the card and the page agree.
``TITLE``, ``HEADLINES`` and ``band_line`` are the old page's words: they stay, unused by the new
page, for the rollback to ``board/score_check.html`` (plan D6).
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from findajob.calibration import DEFAULT_PARAMS, Band, Verdict, score_check
from findajob.web import learned
from findajob.web.routes.materials import get_db

router = APIRouter()

# The new page's words (plan strings 31 and 32).
PAGE_TITLE = "Is the match working? - findajob"
HEADING = "Is the match working?"
# One word group per calibration band, weakest first. The bands are the calibration's own and do
# not change here: this only names them.
BAND_WORDS = ("Weak or fair matches", "Good matches", "Strong matches", "Very strong matches")
if len(BAND_WORDS) != len(DEFAULT_PARAMS.band_labels):  # not an assert: python -O must not strip it
    raise RuntimeError("BAND_WORDS must name every calibration band")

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


def band_row(band: Band) -> str:
    """One band as a plain sentence (string 32): no number stands for the band."""
    word = BAND_WORDS[band.index]
    if not band.readable:
        return f"{word}: not enough answers yet."
    return f"{word}: {band.interviews} of {band.jobs} led to an interview, {band.offers} to an offer."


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
    summary = learned.match_summary(db, check=report)
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="learned/score_check.html",
        context={
            "page_title": PAGE_TITLE,
            "heading": HEADING,
            "headline": summary.sentence,
            "basis": summary.basis,
            "scope_line": SCOPE_LINE,
            "details_label": "Details",
            "band_rows": [band_row(b) for b in report.relevance.bands],
            "waiting_line": waiting_line(report.waiting),
        },
    )
