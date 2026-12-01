"""Where a generate route sends the operator afterwards (#1400).

``next`` on a form is a NAME, never a URL: only the exact value ``"job"``
selects the job page, and any other value (absent, empty, a URL, a path)
means "no next", so the route redirects where it always did. This is the
same rule as ``routes.settings_free_mode.NEXT_TARGETS``.
"""

from __future__ import annotations

from urllib.parse import quote

JOB_PAGE = "job"


def wants_job_page(next_name: str | None) -> bool:
    """True only for the exact name ``"job"``."""
    return next_name == JOB_PAGE


def job_page_url(fingerprint: str) -> str:
    """The job page for ``fingerprint``, with the fingerprint URL-quoted."""
    return f"/jobs/{quote(fingerprint, safe='')}/"
