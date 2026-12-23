"""Every sentence the search pause (#1467) shows on a web page, in one place.

The health-check line is the one exception: it lives in ``notifications/health_check.py``.
``date`` is ``job_story.format_day(paused_since)`` and ``when`` is ``decide.next_search_words(now)``;
a caller with no date or no time passes ``None`` and gets the shorter sentence.
"""

from __future__ import annotations

NAV_LABEL = "Pause search"
PAGE_TITLE = "Pause your search"
INTRO_1 = (
    "Pause your search when you want a break or have found a job. While it is paused, findajob doesn't "
    "look for new jobs or new companies and doesn't send you reminders or summaries, so it spends nothing "
    "on its own."
)
INTRO_2 = (
    "It still checks your email for rejections, and you can still research a job or prepare for an "
    "interview. Those still count toward your monthly budget."
)
INTRO_3 = "A search that is already running finishes first."
PAUSE_BUTTON = "Pause search"
RESUME_BUTTON = "Resume search"

PAGE_STATUS_NO_DATE = "Your search is paused."
PAGE_SECOND_NO_WHEN = (
    "findajob isn't looking for new jobs or sending you reminders. "
    "When you resume, the search runs again at its usual time."
)

BANNER_NO_DATE = "Search paused."

# The Next steps empty state and the decide deck end, while paused.
NEXT_ALL_DONE = "All done for today. Your search is paused, so no new jobs come in until you resume it."
DECK_END = "That's everything for now. Your search is paused, so no new jobs come in until you resume it."
FIRST_RUN = "Your first search hasn't run yet. Your search is paused, so it won't run until you resume it."

# The decide deck's notice for ``action_error=search_paused``.
REFUSED_DECK = "Your search is paused, so findajob can't search now. Resume it to search again."
# The toast of a refused launch (classic "Trigger triage now", Tools "Run now").
REFUSED_TOAST = "Your search is paused, so this can't run now. Resume it under Settings → Pause search."
# The disabled Tools tile button.
TOOLS_PAUSED = "Paused — resume your search to run this"


def page_status(date: str | None) -> str:
    return f"Your search has been paused since {date}." if date else PAGE_STATUS_NO_DATE


def page_second_line(when: str | None) -> str:
    if not when:
        return PAGE_SECOND_NO_WHEN
    return (
        f"findajob isn't looking for new jobs or sending you reminders. When you resume, the next search runs {when}."
    )


def banner(date: str | None) -> str:
    return f"Search paused since {date}." if date else BANNER_NO_DATE


def resumed_notice(when: str | None) -> str:
    return f"Your search is back on. The next search runs {when}." if when else "Your search is back on."


# The notice after a Resume that did not work (``action_error=resume_failed``), on Settings, Next steps and decide.
RESUME_FAILED = (
    "findajob couldn't resume your search. Try again in a minute. If it still doesn't work, "
    "tell whoever runs findajob for you."
)
# The notice after a Pause that did not work (``action_error=pause_failed``), on the Settings page.
PAUSE_FAILED = (
    "findajob couldn't pause your search. Try again in a minute. If it still doesn't work, "
    "tell whoever runs findajob for you."
)
# Shown in place of a promise of a scheduled run, on the surfaces that would otherwise say one is coming.
NOT_UPDATING = "Your search is paused, so this won't update until you resume it."
# The suggested rules page's empty line while paused: the first sentence stays, the weekly promise goes.
NO_SUGGESTIONS_PAUSED = "No suggestions right now. " + NOT_UPDATING

# The restore result, when a restore turned the search back on or paused it (named after the real button labels).
RESTORE_RESUMED = (
    "This backup was made while your search was running, so your search is running again. "
    "To pause it, go to Settings → Pause search and choose Pause search."
)
RESTORE_PAUSED = (
    "This backup was made while your search was paused, so your search is paused now. "
    "To resume it, go to Settings → Pause search and choose Resume search."
)

# The Resume form's tick box (#1469), shown only while Gmail is set up. The line under it is on the Settings page only.
SKIP_ALERTS_LABEL = "Skip the job-alert emails that came in while paused"
SKIP_ALERTS_EXPLAIN = (
    "Leave this ticked to start fresh from now. Untick it if you want findajob to also look at the alerts "
    "that came in while you were paused."
)
# The notice (``done=alerts_not_skipped``) when Resume worked but the skip could not be saved.
ALERTS_NOT_SKIPPED = (
    "Search resumed, but the alerts from the pause could not be skipped. The next search will read them."
)

# The line on the accepted-offer result when the Pause step did not work (#1468).
ACCEPT_PAUSE_FAILED = "findajob couldn't pause your search. You can pause it under Settings → Pause search."
