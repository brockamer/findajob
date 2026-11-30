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
