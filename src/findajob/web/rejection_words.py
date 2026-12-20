"""The words a rejection email is answered with, shared by the review page and Next steps (#1406).

A leaf module: it imports nothing, so ``routes.rejections_review`` and ``next_steps`` (which the routes
package imports through ``spending``) can both read one copy without an import cycle.
"""

from __future__ import annotations

YES = "Yes, it's a rejection"
NO = "No"
DIFFERENT_JOB = "Different job…"
# A real rejection for a job findajob does not track (#1558): the email leaves, no job changes.
ELSEWHERE = "Applied outside findajob"
DIFFERENT_TITLE = "Which job is this about?"
JOB_LABEL = "Job"
CHOOSE = "Choose…"
RECORD = "Record rejection"
NO_JOBS = "No jobs are waiting on a reply, so there is nothing to choose."

# The 409 sentence (and the Next steps notice) when the job has moved on since the email was suggested.
EMAIL_MOVED = "That job isn't waiting on a reply any more, so findajob didn't record it. Reload the page."
