"""Cosmetic post-processing for prep output documents.

- `_add_cover_letter_spacing(docx_path)` — applies 12pt paragraph spacing
  to body paragraphs in a cover letter `.docx`. The `BodyText` style in
  `config/reference.docx` has `space_after=20 twips` (~1pt), which renders
  too tight; direct paragraph formatting here overrides the style for the
  cover letter only.
- `_add_briefing_spacing(docx_path)` — room above briefing headings, a
  little space after body paragraphs, compact list items (#1494).
- `_linkify_contact_info(md)` — converts bare email + LinkedIn URLs to
  Markdown hyperlinks before pandoc conversion so the docx has
  clickable links.

Imports are at module top so a missing `python-docx` install fails loudly
at orchestrator import time, not silently per-call. Cosmetic-only runtime
failures (corrupt docx, python-docx API drift) are caught and logged
without blocking prep.
"""

import re

from docx import Document
from docx.opc.exceptions import OpcError
from docx.shared import Pt
from docx.text.paragraph import Paragraph

from findajob.audit import log_event


def _add_cover_letter_spacing(docx_path: str) -> None:
    """Post-process cover letter .docx for readable paragraph spacing.

    Heading 1 (paragraph 0) is left untouched — the reference.docx theme
    renders it correctly. Adjustments:
    1. Add 12pt space-before to paragraph [2] (the date) to separate it
       from the contact-info line.
    2. Apply 12pt space-after to every body paragraph from [2] onward,
       overriding the BodyText style's tight 1pt default.

    Bookmark anchors are no longer stripped here — `config/strip-bookmarks.lua`
    handles them at pandoc time, upstream of this post-process.
    """
    try:
        doc = Document(docx_path)
        if not doc.paragraphs:
            return

        if len(doc.paragraphs) > 2:
            doc.paragraphs[2].paragraph_format.space_before = Pt(12)

        for para in doc.paragraphs[2:]:
            if para.text.strip():
                para.paragraph_format.space_after = Pt(12)

        doc.save(docx_path)
    except (KeyError, AttributeError, ValueError, OSError, OpcError) as exc:
        log_event(
            "cover_letter_spacing_failed",
            docx_path=docx_path,
            error=f"{type(exc).__name__}: {exc}",
        )


# Briefing spacing (#1494), in points: room above each heading so sections
# do not run together, a little air after body paragraphs, list items kept
# compact. Applied directly, so the shared reference.docx (and with it the
# resume's tight layout) is unchanged.
_BRIEFING_SPACE_BEFORE = {"Heading 1": 22, "Heading 2": 16, "Heading 3": 12}
_BRIEFING_SPACE_AFTER = {"Body Text": 6, "First Paragraph": 6, "Compact": 3}


def _is_rule(para: Paragraph) -> bool:
    """True for pandoc's horizontal rule: a text-less paragraph holding a VML ``o:hr`` shape."""
    return not para.text.strip() and 'o:hr="t"' in para._element.xml


def _add_briefing_spacing(docx_path: str) -> None:
    """Post-process a briefing .docx so its sections and lists read cleanly.

    The first paragraph (the document title) keeps the theme's spacing. A
    horizontal rule (an empty paragraph) right before a heading is removed:
    the heading's space above already separates the sections, and Word would
    otherwise print the rule alone at the top of a page when the break falls
    there. Any other rule gets space on both sides.
    """
    try:
        doc = Document(docx_path)
        paras = doc.paragraphs
        for para, nxt in zip(paras, paras[1:], strict=False):
            next_style = nxt.style.name if nxt.style is not None else ""
            if _is_rule(para) and next_style in _BRIEFING_SPACE_BEFORE:
                element = para._element
                element.getparent().remove(element)
        for index, para in enumerate(doc.paragraphs):
            style = para.style.name if para.style is not None else ""
            fmt = para.paragraph_format
            if style in _BRIEFING_SPACE_BEFORE and index > 0:
                fmt.space_before = Pt(_BRIEFING_SPACE_BEFORE[style])
                fmt.space_after = Pt(4)
            elif style in _BRIEFING_SPACE_AFTER:
                fmt.space_after = Pt(_BRIEFING_SPACE_AFTER[style])
            elif _is_rule(para):
                fmt.space_before = Pt(8)
                fmt.space_after = Pt(8)
        doc.save(docx_path)
    except (KeyError, AttributeError, ValueError, OSError, OpcError) as exc:
        log_event(
            "briefing_spacing_failed",
            docx_path=docx_path,
            error=f"{type(exc).__name__}: {exc}",
        )


_CONTACT_TOKEN_RE = re.compile(
    r"(?P<md_link>\[[^\]]*\]\([^)]*\))"
    r"|(?P<email>(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b)"
    r"|(?P<linkedin>(?<![A-Za-z0-9./-])(?:https?://)?(?:www\.)?linkedin\.com/in/[A-Za-z0-9_-]+)",
    re.IGNORECASE,
)


def _linkify_contact_info(md: str) -> str:
    """Ensure bare email addresses and LinkedIn URLs are Markdown hyperlinks.

    Runs on resume markdown before pandoc conversion so the .docx has clickable links.
    Leaves every existing Markdown link untouched as a whole.
    """

    def _replace(match: re.Match[str]) -> str:
        if match.group("md_link") is not None:
            return match.group(0)
        email = match.group("email")
        if email is not None:
            return f"[{email}](mailto:{email})"
        linkedin = match.group("linkedin")
        assert linkedin is not None
        href = linkedin if linkedin.lower().startswith(("http://", "https://")) else f"https://{linkedin}"
        return f"[{linkedin}]({href})"

    return _CONTACT_TOKEN_RE.sub(_replace, md)
