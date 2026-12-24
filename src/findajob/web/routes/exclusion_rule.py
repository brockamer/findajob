"""#653 — per-row 'Add exclusion rule' affordance.

A small cell-level affordance that lets the operator commit a deterministic
exclusion rule straight from a board row, without copy-pasting into a raw text
editor. Two destinations:

  - locus=title → `config/prefilter_rules.yaml` `hard_rejects.operator_added`
    (Stage 1 in scorer_prefilter — title regex → score 1, no LLM call).
  - locus=jd    → `candidate_context/profile.md` `## Excluded Categories`
    (read by the LLM scorer for JD-content signals).

The split is the locus-routing question Decision 1 in #653 flags — title-only
goes to the deterministic prefilter, JD-content goes to the LLM scorer. Wrong
destination = wrong scoring stage.

Three endpoints, mirroring the regenerate-confirm cell-swap pattern (#700):
  - GET  /board/jobs/{fp}/exclude/modal — render form cell
  - POST /board/jobs/{fp}/exclude       — apply, return icon cell
  - GET  /board/jobs/{fp}/exclude/cell  — Cancel-restore icon cell
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from findajob import rule_files, user_rules
from findajob.config_loader import (
    ConfigError,
    add_prefilter_title_pattern,
    append_profile_excluded_category,
    load_rule_exceptions,
)
from findajob.web import hide_check, learned
from findajob.web.routes.materials import get_db
from findajob.web.title_drafting import draft_title_pattern

router = APIRouter(tags=["board"])


def _fetch_job(db: sqlite3.Connection, fingerprint: str) -> sqlite3.Row | None:
    return db.execute(
        "SELECT id, fingerprint, title, company, stage FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()


# The drafting moved to the web layer's shared module (#1401); tests still import this name.
_draft_title_pattern = draft_title_pattern


def _render_cell(request: Request, row: sqlite3.Row) -> HTMLResponse:
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="board/_exclude_cell.html",
        context={"row": row},
    )


def _render_error(request: Request, row: sqlite3.Row, message: str) -> HTMLResponse:
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="board/_exclude_cell.html",
        context={"row": row, "error": message},
    )


@router.get("/board/jobs/{fingerprint}/exclude/modal", response_class=HTMLResponse)
def exclude_modal(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    row = _fetch_job(db, fingerprint)
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")
    draft = _draft_title_pattern(row["title"] or "")
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="board/_exclude_modal.html",
        context={"row": row, "draft_pattern": draft},
    )


@router.get("/board/jobs/{fingerprint}/exclude/cell", response_class=HTMLResponse)
def exclude_cell(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    row = _fetch_job(db, fingerprint)
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return _render_cell(request, row)


@router.post("/board/jobs/{fingerprint}/exclude", response_class=HTMLResponse)
def exclude_apply(
    fingerprint: str,
    request: Request,
    locus: str = Form(""),
    pattern: str = Form(""),
    entry: str = Form(""),
    confirm: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    row = _fetch_job(db, fingerprint)
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")

    if locus not in ("title", "jd"):
        return _render_error(request, row, "Invalid locus — must be 'title' or 'jd'")

    if locus == "title" and rule_files.title_rules_broken():  # broken before this pattern (#1420)
        return _render_error(request, row, rule_files.CANNOT_ADD)
    try:
        if locus == "title":
            ask = None if confirm == "1" else hide_check.question(db, pattern, job_id=row["id"])
            if ask is not None:  # nothing is saved until the user confirms (#1420)
                return request.app.state.templates.TemplateResponse(
                    request=request,
                    name="board/_exclude_check.html",
                    context={
                        "row": row,
                        "ask": ask,
                        "pattern": pattern,
                        "hide_anyway": hide_check.HIDE_ANYWAY,
                        "cancel": hide_check.CANCEL,
                    },
                )
            # A rule with this text that was narrowed must hide them all again, as with "Hide jobs like this"
            # (#1537). The add below still answers "duplicate", unless the user just confirmed the question; a
            # clear that cannot be saved changes nothing and says so.
            # Only a narrowed rule goes to the gate, so an ordinary "duplicate" takes no database lock.
            value = pattern.strip()
            if load_rule_exceptions().get((user_rules.CATEGORY, value)):
                rule_id = user_rules.rule_id(user_rules.CATEGORY, value)
                cleared = user_rules.request_clear_title_rule_exceptions(db, rule_id)
                if cleared == "not_saved":
                    return _render_error(request, row, learned.NOTICES["rule_not_saved"])
                # "gone": only the exceptions were left in the file, so the rule itself is added below.
                if confirm == "1" and cleared == "done":
                    return _render_cell(request, row)
            add_prefilter_title_pattern(pattern)
        else:
            append_profile_excluded_category(entry)
    except ConfigError as e:
        return _render_error(request, row, str(e))

    if locus == "title":
        user_rules.record_title_rule_added(db, pattern)
    else:
        user_rules.record_exclusion_added(db, entry)

    return _render_cell(request, row)
