"""#1523: the words for a job that waits to be prepped. Every string is from the plan's tables."""

from __future__ import annotations

import pytest

from findajob.prep_queue import QueueEntry
from findajob.web import queue_words as words


def test_the_fixed_words() -> None:
    assert words.QUEUED == "Queued"
    assert words.WAITING == "Waiting"
    assert words.TAKE_OUT == "Take out of the queue"
    assert words.TAKEN_OUT == "Taken out of the queue"
    assert words.KEEPS_DRAFTS == (
        "Your current drafts stay until it starts. Then findajob deletes them and writes new ones."
    )
    assert words.KEEPS_RESEARCH == (
        "Your current research stays until it starts. Then findajob deletes it and does new research."
    )
    assert words.KEEPS_RESEARCH_UNTIL_READY == "Your current research stays until the new research is ready."
    assert words.SAVED_TOOK_OUT == "Saved. findajob took this job out of the queue, so your changes are kept."
    assert words.SAVED_TOOK_OUT_NO_WORD == (
        "Saved. findajob took this job out of the queue, so your changes are kept. "
        "The Word copy could not be updated, so save again to try once more."
    )
    assert words.EPISODE_TOOK_OUT == (
        "findajob took this job's Redo out of the queue, "
        "because a Redo would remove its podcast episodes from this page."
    )
    assert words.EPISODE_TOOK_OUT_RESEARCH == (
        "findajob took this job's Redo out of the queue, "
        "because findajob can't redo the research of a job that has a podcast."
    )
    assert words.EPISODE_TOOK_OUT_RESEARCH_CLASSIC == words.EPISODE_TOOK_OUT_RESEARCH.replace("Redo", "Regenerate")
    assert words.EPISODE_TOOK_OUT_CLASSIC == words.EPISODE_TOOK_OUT.replace("Redo", "Regenerate")


@pytest.mark.parametrize(
    ("ahead", "job_page", "list_row"),
    [
        (0, "Queued: starts next.", "Starts next."),
        (1, "Queued: starts after 1 other.", "Starts after 1 other."),
        (2, "Queued: starts after 2 others.", "Starts after 2 others."),
    ],
)
def test_the_place_in_line(ahead: int, job_page: str, list_row: str) -> None:
    assert words.job_line(ahead) == job_page
    assert words.row_line(words.Waiting(None, ahead)) == list_row


@pytest.mark.parametrize(
    ("reason", "line"),
    [
        ("budget", "Waiting because your monthly budget ran out."),
        ("credit", "Waiting because your OpenRouter credit ran out."),
    ],
)
def test_a_held_row_follows_its_own_reason(reason: str, line: str) -> None:
    assert words.row_line(words.Waiting(reason, 0)) == line


def test_places_count_only_the_jobs_in_line() -> None:
    entries = [
        QueueEntry(1, "a", "research", "x", None),
        QueueEntry(2, "b", "write", "x", "budget"),
        QueueEntry(3, "c", "redo", "x", None),
        QueueEntry(4, "d", "bring_back", "x", "credit"),
    ]
    rows = words.waiting_rows(entries)
    assert (rows["a"].hold_reason, rows["a"].ahead) == (None, 0)
    assert (rows["c"].hold_reason, rows["c"].ahead) == (None, 1)
    assert rows["b"].hold_reason == "budget"
    assert rows["d"].hold_reason == "credit"


HELD_CREDIT = (
    "This job is waiting because your OpenRouter credit ran out. If you have added credit, you can start it now."
)
ABOVE_HELD_CREDIT = (
    "1 job is waiting because your OpenRouter credit ran out. If you have added credit, you can start it now."
)
ABOVE_BUDGET = "Your monthly budget is used up. 1 job is waiting. You can start it when there is budget again."
BUDGET_JOB = "Your monthly budget is used up, so this job is waiting. You can start it when there is budget again."
CREDIT_JOB = "Your OpenRouter credit is used up, so this job is waiting. You can start it when you have added credit."


@pytest.mark.parametrize(
    ("block", "reason", "line"),
    [
        ("budget", "budget", BUDGET_JOB),
        ("budget", "credit", BUDGET_JOB),
        ("credit", "budget", CREDIT_JOB),
        ("credit", "credit", CREDIT_JOB),
        (
            None,
            "budget",
            "This job is waiting because your monthly budget ran out. There is budget again, so you can start it now.",
        ),
        (None, "credit", HELD_CREDIT),
    ],
)
def test_the_job_pages_held_line(block: str | None, reason: str, line: str) -> None:
    assert words.held_job_line(block, reason) == line


@pytest.mark.parametrize(("count", "label"), [(1, "Start the waiting job"), (2, "Start all 2 waiting jobs")])
def test_the_start_button(count: int, label: str) -> None:
    assert words.start_button(count) == label


@pytest.mark.parametrize(
    ("block", "reasons", "lines"),
    [
        ("budget", ["credit"], [ABOVE_BUDGET]),
        (
            "budget",
            ["budget", "credit"],
            ["Your monthly budget is used up. 2 jobs are waiting. You can start them when there is budget again."],
        ),
        (
            "credit",
            ["budget"],
            ["Your OpenRouter credit is used up. 1 job is waiting. You can start it when you have added credit."],
        ),
        (
            "credit",
            ["budget", "credit"],
            ["Your OpenRouter credit is used up. 2 jobs are waiting. You can start them when you have added credit."],
        ),
        (None, ["budget"], ["There is budget again. 1 job is waiting for you to start it."]),
        (None, ["budget", "budget"], ["There is budget again. 2 jobs are waiting for you to start them."]),
        (None, ["credit"], [ABOVE_HELD_CREDIT]),
        (
            None,
            ["credit", "budget", "credit"],
            [
                "There is budget again. 1 job is waiting for you to start it.",
                "2 jobs are waiting because your OpenRouter credit ran out. "
                "If you have added credit, you can start them now.",
            ],
        ),
        (None, [], []),
        ("budget", [], []),
    ],
)
def test_the_lines_above_the_list(block: str | None, reasons: list[str], lines: list[str]) -> None:
    assert words.above_list(reasons, block) == lines


@pytest.mark.parametrize(("count", "line"), [(1, "1 job queued"), (3, "3 jobs queued")])
def test_the_next_steps_card_for_jobs_in_line(count: int, line: str) -> None:
    assert words.next_in_line(count) == line


@pytest.mark.parametrize(
    ("block", "count", "line"),
    [
        ("budget", 1, "1 job is waiting because your monthly budget is used up"),
        ("budget", 2, "2 jobs are waiting because your monthly budget is used up"),
        ("credit", 1, "1 job is waiting because your OpenRouter credit is used up"),
        ("credit", 2, "2 jobs are waiting because your OpenRouter credit is used up"),
        (None, 1, "1 job is waiting for you to start it"),
        (None, 2, "2 jobs are waiting for you to start them"),
    ],
)
def test_the_next_steps_card_for_held_jobs(block: str | None, count: int, line: str) -> None:
    assert words.next_held(block, count) == line
