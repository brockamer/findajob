"""What the job page calls each document (#1400).

Part 1: the plain names. Each label ``routes.materials._GROUP_RULES`` can give a
file maps to ``(step, key, user label)``: the step of the job's story the
document belongs to, a short key, and the words the user reads.

This module stays a plain module with no FastAPI import. ``document_label``
imports the folder-view classifier inside the function, so importing this
module never imports the routes (``routes.materials`` imports this module only
inside ``file_serve``).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

OTHER_LABEL = "Other files"

# _GROUP_RULES label -> (step, key, user label)
DOC_KINDS: dict[str, tuple[str, str, str]] = {
    "Job Description": ("researched", "posting", "The posting"),
    "Briefing": ("researched", "briefing", "Briefing"),
    "Briefing (speculative)": ("researched", "briefing", "Briefing"),
    "Resume": ("drafts", "resume", "Your resume"),
    "Resume Changes": ("drafts", "resume_changes", "What changed in your resume"),
    "Cover Letter": ("drafts", "cover", "Cover letter"),
    "Outreach": ("drafts", "outreach", "Outreach notes"),
    "Recruiter Critique": ("drafts", "critique", "Recruiter's critique"),
    "Review Checklist": ("drafts", "checklist", "Before you send"),
    "Interview Prep": ("interviewing", "interview_notes", "Interview notes"),
    "Study Guide": ("interviewing", "study_guide", "Study guide"),
    "Flashcards": ("interviewing", "flashcards", "Flashcards"),
}


def document_label(filename: str) -> str:
    """The user's name for ``filename``; ``"Other files"`` for a file with no kind."""
    from findajob.web.routes.materials import _classify_file

    group, _order = _classify_file(filename)
    kind = DOC_KINDS.get(group)
    return kind[2] if kind else OTHER_LABEL


# ---------------------------------------------------------------------------
# Part 2: a prep folder's files grouped into documents per step.
# ---------------------------------------------------------------------------

STEP_KEYS = ("researched", "drafts", "interviewing", "other")
QUIZLET_LABEL = "Download for Quizlet"
_SPECULATIVE_BRIEFING = "briefing.md"
_READABLE_EXTS = (".md", ".txt")


@dataclass(frozen=True)
class Document:
    key: str
    label: str
    read_name: str | None
    download_name: str | None
    editable_md: bool
    recipient: str | None
    earlier: tuple[tuple[str, float], ...]
    extra_downloads: tuple[tuple[str, str], ...]


def list_folder(folder: Path) -> list[tuple[str, float]]:
    """(name, mtime) for each regular file in ``folder``, sorted by name.

    The only directory read in this module; tests patch it.
    """
    out: list[tuple[str, float]] = []
    for p in sorted(folder.iterdir()):
        try:
            if p.is_file():
                out.append((p.name, p.stat().st_mtime))
        except OSError:
            continue
    return out


def _skipped(name: str) -> bool:
    from findajob.web.routes.materials import _HIDE_FROM_VIEW_RE

    return name.startswith((".", "NOT_SELECTED_")) or bool(_HIDE_FROM_VIEW_RE.search(name))


def _recipient(name: str) -> str | None:
    from findajob.web.routes.materials import _OUTREACH_RECIPIENT_RE

    if " Outreach to " not in name:
        return None
    m = _OUTREACH_RECIPIENT_RE.search(name)
    return m.group(1).strip() if m else None


def _document_for_group(
    group: str,
    key: str,
    label: str,
    recipient: str | None,
    stems: dict[str, dict[str, tuple[str, float]]],
) -> Document:
    """One document from the stems of a (group, recipient): the newest stem wins."""

    def newest(stem: str) -> tuple[float, str]:
        return (max(m for _n, m in stems[stem].values()), stem)

    ordered = sorted(stems, key=newest, reverse=True)
    top = stems[ordered[0]]
    read_name = (top.get(".md") or top.get(".txt") or (None, 0.0))[0]
    extras: tuple[tuple[str, str], ...] = ()
    if group == "Flashcards":
        read_name = None
        download_name = (top.get(".apkg") or (None, 0.0))[0]
        csv = top.get(".csv")
        if csv:
            extras = ((QUIZLET_LABEL, csv[0]),)
    else:
        docx = top.get(".docx")
        download_name = docx[0] if docx else read_name
    earlier: list[tuple[str, float]] = []
    for stem in ordered[1:]:
        old = stems[stem].get(".md") or stems[stem].get(".txt")
        if old:
            earlier.append(old)
    return Document(
        key=key,
        label=label,
        read_name=read_name,
        download_name=download_name,
        editable_md=bool(read_name and read_name.endswith(".md") and read_name != _SPECULATIVE_BRIEFING),
        recipient=recipient,
        earlier=tuple(earlier),
        extra_downloads=extras,
    )


def documents_by_step(files: list[tuple[str, float]]) -> dict[str, list[Document]]:
    """Group (name, mtime) files into documents per step of the job's story.

    Keys: researched, drafts, interviewing, other. Within a step the order
    follows ``DOC_KINDS``; outreach gives one document per recipient.
    """
    from findajob.web.routes.materials import _classify_file

    # (group, recipient) -> stem -> ext -> (name, mtime)
    grouped: dict[tuple[str, str | None], dict[str, dict[str, tuple[str, float]]]] = {}
    others: list[str] = []
    for name, mtime in files:
        if _skipped(name):
            continue
        group, _order = _classify_file(name)
        if group not in DOC_KINDS:
            others.append(name)
            continue
        p = Path(name)
        grouped.setdefault((group, _recipient(name)), {}).setdefault(p.stem, {})[p.suffix.lower()] = (name, mtime)

    result: dict[str, list[Document]] = {k: [] for k in STEP_KEYS}
    kind_order = {g: i for i, g in enumerate(DOC_KINDS)}
    for (group, recipient), stems in sorted(grouped.items(), key=lambda kv: (kind_order[kv[0][0]], kv[0][1] or "")):
        step, key, label = DOC_KINDS[group]
        if recipient is not None:
            key = f"{key}:{recipient}"
        result[step].append(_document_for_group(group, key, label, recipient, stems))

    for name in sorted(others):
        result["other"].append(
            Document(
                key=name,
                label=name,
                read_name=name if name.lower().endswith(_READABLE_EXTS) else None,
                download_name=name,
                editable_md=False,
                recipient=None,
                earlier=(),
                extra_downloads=(),
            )
        )
    return result


def has_kind(docs_by_step: dict[str, list[Document]], step: str) -> bool:
    """True when ``step`` holds at least one document."""
    return bool(docs_by_step.get(step))


def latest_flashcards(files: list[tuple[str, float]], folder: Path) -> list | None:
    """The cards in the newest flashcards ``.json``, or None.

    Mirrors ``folder_view``: only the newest file is tried, and a file that
    cannot be read or parsed gives None.
    """
    candidates = [(n, m) for n, m in files if " Flashcards - " in n and n.endswith(".json")]
    if not candidates:
        return None
    name = max(candidates, key=lambda f: (f[1], f[0]))[0]
    try:
        data = json.loads((folder / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, list) else None


def cover_voice_lines(folder: Path | None, docs_by_step: dict[str, list[Document]]) -> dict[str, list[str]]:
    """Per document key, the cover letter's sentences that may still sound machine-written (#1478).

    Only the newest cover letter is looked at; an older draft's flag never shows.
    """
    from findajob.prep.letter_voice import remaining_flagged_lines

    if folder is None:
        return {}
    out: dict[str, list[str]] = {}
    for doc in docs_by_step.get("drafts", []):
        if doc.key == "cover" and doc.read_name:
            lines = remaining_flagged_lines(folder / doc.read_name)
            if lines:
                out[doc.key] = lines
    return out
