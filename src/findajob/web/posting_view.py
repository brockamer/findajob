"""What the decide card and the job page show for one job's posting (#1512).

The page body is always safe HTML from :mod:`findajob.web.markdown`: the cached tidied copy when
there is one for the posting's current text, otherwise the plain layout of the stored text. The
stored text itself (``raw``) is shown only autoescaped, behind Show original.

Building a view never calls the model. ``offer_tidy`` says only that the page may ask for a tidy
(``POST /jobs/{fingerprint}/posting/tidy``) the first time the posting is opened.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass

from markupsafe import Markup

from findajob import posting_format, posting_tidy
from findajob.audit import log_event
from findajob.web import job_story
from findajob.web.markdown import render_posting_blocks, render_posting_markdown


@dataclass(frozen=True)
class PostingView:
    """``html`` is safe (cleaned) markup; ``raw`` is the stored text and must be autoescaped."""

    html: Markup
    raw: str
    tidied: bool
    offer_tidy: bool

    def __bool__(self) -> bool:
        return bool(self.raw)


EMPTY = PostingView(Markup(""), "", False, False)


def build(raw: str | None, clean_md: str | None, clean_key: str | None, synthetic: bool) -> PostingView:
    """The view for a stored posting. A blank text or a fetch placeholder gives an empty view."""
    text = job_story.posting_text(raw)
    if not text:
        return EMPTY
    row: Mapping[str, object] = {"raw_jd_text": raw, "jd_clean_md": clean_md, "jd_clean_key": clean_key}
    md = posting_tidy.cached_md(row)
    if md is not None:
        try:
            return PostingView(Markup(render_posting_markdown(md)), text, True, False)
        except Exception as e:  # noqa: BLE001 - a bad cached copy must never break the page
            # The event names the error type only: no posting text.
            log_event("posting_view_render_failed", error=type(e).__name__)
    source = posting_format.source_text(text)
    blocks = posting_format.format_plain(source)
    offer = (
        not posting_tidy.has_attempt(row)
        and posting_tidy.posting_eligible(text, synthetic, source=source)
        and posting_tidy.available()
    )
    return PostingView(Markup(render_posting_blocks(blocks)), text, False, offer)


def from_row(row: sqlite3.Row) -> PostingView:
    """The view for a ``jobs`` row that selected the posting text, its two cache columns and ``synthetic``."""
    return build(row["raw_jd_text"], row["jd_clean_md"], row["jd_clean_key"], bool(row["synthetic"]))
