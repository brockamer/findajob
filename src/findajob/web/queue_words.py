"""The words for a job that waits to be prepped (#1523), and which of them a page shows.

Every string here is approved copy. The lists, the job page and Next steps read them from this one
module, so the pages cannot disagree. Plain Python: it imports nothing from ``findajob.web``.

A held job has two reasons to tell apart. ``block`` is what stops it from starting **now**
(``actions.waiting_block``: ``"budget"``, ``"credit"`` or ``None``) and comes first. With no block,
the words follow the reason each job was held for (``hold_reason``).

Two related sentences live with their pages: the one Decide shows after "Research it" is queued
(``web.decide``) and the ones for a refused Redo (``web.job_actions``, ``prep.failure_words``).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from findajob.prep_queue import QueueEntry

QUEUED = "Queued"
WAITING = "Waiting"
TAKE_OUT = "Take out of the queue"
TAKEN_OUT = "Taken out of the queue"

# The job page, for a queued or held Redo that deletes the folder: with drafts to lose, and with research only.
KEEPS_DRAFTS = "Your current drafts stay until it starts. Then findajob deletes them and writes new ones."
KEEPS_RESEARCH = "Your current research stays until it starts. Then findajob deletes it and does new research."
# The same, for a Redo that does the research only and deletes nothing (#1584).
KEEPS_RESEARCH_UNTIL_READY = "Your current research stays until the new research is ready."

SAVED_TOOK_OUT = "Saved. findajob took this job out of the queue, so your changes are kept."
SAVED_TOOK_OUT_NO_WORD = f"{SAVED_TOOK_OUT} The Word copy could not be updated, so save again to try once more."
# Making a podcast episode took a waiting Redo out. The older materials page calls the same button Regenerate.
EPISODE_TOOK_OUT = (
    "findajob took this job's Redo out of the queue, because a Redo would remove its podcast episodes from this page."
)
EPISODE_TOOK_OUT_CLASSIC = (
    "findajob took this job's Regenerate out of the queue, because a Regenerate would remove its podcast episodes "
    "from this page."
)
# The same for a real job without drafts, whose Redo would do the research only (#1584).
EPISODE_TOOK_OUT_RESEARCH = (
    "findajob took this job's Redo out of the queue, because findajob can't redo the research of a job that has "
    "a podcast."
)
EPISODE_TOOK_OUT_RESEARCH_CLASSIC = (
    "findajob took this job's Regenerate out of the queue, because findajob can't redo the research of a job that "
    "has a podcast."
)


@dataclass(frozen=True)
class Waiting:
    """One job's place in the queue: ``hold_reason`` is ``None`` for a job in line, and ``ahead``
    then counts the jobs in line before it."""

    hold_reason: str | None
    ahead: int


def waiting_rows(entries: Iterable[QueueEntry]) -> dict[str, Waiting]:
    """``job_id`` -> :class:`Waiting`, from one read of ``prep_queue.rows`` (queue order)."""
    out: dict[str, Waiting] = {}
    ahead = 0
    for entry in entries:
        out[entry.job_id] = Waiting(entry.hold_reason, 0 if entry.hold_reason else ahead)
        ahead += entry.hold_reason is None
    return out


def job_line(ahead: int) -> str:
    """The job page's line for a job in line."""
    if ahead == 0:
        return "Queued: starts next."
    if ahead == 1:
        return "Queued: starts after 1 other."
    return f"Queued: starts after {ahead} others."


def row_line(waiting: Waiting) -> str:
    """A list row's line. A held row follows its own reason, whatever blocks it now."""
    if waiting.hold_reason == "budget":
        return "Waiting because your monthly budget ran out."
    if waiting.hold_reason == "credit":
        return "Waiting because your OpenRouter credit ran out."
    if waiting.ahead == 0:
        return "Starts next."
    if waiting.ahead == 1:
        return "Starts after 1 other."
    return f"Starts after {waiting.ahead} others."


def held_job_line(block: str | None, hold_reason: str) -> str:
    """The job page's line for a held job."""
    if block == "budget":
        return "Your monthly budget is used up, so this job is waiting. You can start it when there is budget again."
    if block == "credit":
        return "Your OpenRouter credit is used up, so this job is waiting. You can start it when you have added credit."
    if hold_reason == "credit":
        return (
            "This job is waiting because your OpenRouter credit ran out. "
            "If you have added credit, you can start it now."
        )
    return "This job is waiting because your monthly budget ran out. There is budget again, so you can start it now."


def start_button(count: int) -> str:
    """The one start button; ``count`` is every held job. Shown only when nothing blocks."""
    return "Start the waiting job" if count == 1 else f"Start all {count} waiting jobs"


def above_list(reasons: Sequence[str], block: str | None) -> list[str]:
    """The lines above the Researching list, from the ``hold_reason`` of every held job.

    A block gives one line that counts them all. With none, each reason has its own line and count.
    """
    count = len(reasons)
    if not count:
        return []
    if block == "budget":
        if count == 1:
            return ["Your monthly budget is used up. 1 job is waiting. You can start it when there is budget again."]
        return [
            f"Your monthly budget is used up. {count} jobs are waiting. You can start them when there is budget again."
        ]
    if block == "credit":
        if count == 1:
            return ["Your OpenRouter credit is used up. 1 job is waiting. You can start it when you have added credit."]
        return [
            f"Your OpenRouter credit is used up. {count} jobs are waiting. "
            "You can start them when you have added credit."
        ]
    lines: list[str] = []
    credit = sum(1 for reason in reasons if reason == "credit")
    budget = count - credit
    if budget == 1:
        lines.append("There is budget again. 1 job is waiting for you to start it.")
    elif budget:
        lines.append(f"There is budget again. {budget} jobs are waiting for you to start them.")
    if credit == 1:
        lines.append(
            "1 job is waiting because your OpenRouter credit ran out. If you have added credit, you can start it now."
        )
    elif credit:
        lines.append(
            f"{credit} jobs are waiting because your OpenRouter credit ran out. "
            "If you have added credit, you can start them now."
        )
    return lines


def next_in_line(count: int) -> str:
    """The Next steps card for the jobs in line."""
    return "1 job queued" if count == 1 else f"{count} jobs queued"


def next_held(block: str | None, count: int) -> str:
    """The Next steps card for the held jobs."""
    one = count == 1
    if block == "budget":
        if one:
            return "1 job is waiting because your monthly budget is used up"
        return f"{count} jobs are waiting because your monthly budget is used up"
    if block == "credit":
        if one:
            return "1 job is waiting because your OpenRouter credit is used up"
        return f"{count} jobs are waiting because your OpenRouter credit is used up"
    return "1 job is waiting for you to start it" if one else f"{count} jobs are waiting for you to start them"
