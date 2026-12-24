"""#1585: the company research can run without a prep, and Phase A does what it did before.

The Phase A tests go through ``_run_prep_phase_a`` only, so they also hold on the code from
before the research was made a function of its own.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from findajob.llm.openrouter import FreeModelsPaused, LLMSpendCeilingExceeded

# Reuse the real Phase A harness (fixtures are plain pytest fixtures).
from tests.test_prep_phase_split import (  # noqa: F401
    COMPANY,
    FAKE_BRIEFING,
    FAKE_FIT_ANALYSIS,
    FAKE_JD,
    FAKE_MASTER_RESUME,
    FAKE_PROFILE,
    FP,
    JOB_ID,
    TITLE,
    URL,
    _fake_run_role,
    isolate_event_log,
    isolated_base,
    mocked_orchestrator,
)

SPEC = "Acme_SPECULATIVE_2026-12-01_093000"
APPROVED = "# Approved\n\nHiring signals.\n\n## Overall Recommendation: Pursue"
NO_HEADING = "# Briefing\n\n" + "Body without a verdict. " * 30 + "\n"
WHOLE = NO_HEADING + "\n## Overall Recommendation: Pursue\n"
"""Long enough to keep. ``FAKE_BRIEFING`` is not."""
SOURCES = "Raw research text."

CANDIDATE_AND_JD = (
    f"CANDIDATE PROFILE:\n{FAKE_PROFILE}\n\n"
    f"MASTER RESUME:\n{FAKE_MASTER_RESUME}\n\n"
    f"Company: {COMPANY}\nTitle: {TITLE}\n\n"
    f"JD:\n{FAKE_JD}\n\n"
)
RESEARCH_CALL = ("company_researcher", f"Research {COMPANY} thoroughly.\nJob title: {TITLE}\nJD:\n{FAKE_JD}", {})
WRITER_CALL = (
    "briefing_writer",
    f"Format the following company research into a structured briefing 1-pager for {COMPANY}. Job: {TITLE}.\n\n"
    f"RAW RESEARCH:\n{SOURCES}",
    {"cached_prefix": f"{CANDIDATE_AND_JD}---\n\n", "pin_provider": "anthropic"},
)


def _fit_call(briefing: str) -> tuple[str, str, dict]:
    prompt = f"Analyze the fit between this candidate and this role.\n\n{CANDIDATE_AND_JD}COMPANY BRIEFING:\n{briefing}"
    return ("fit_analyst", prompt, {})


def _seed(base: Path, *, outreach: bool) -> None:
    if outreach:
        folder = base / "companies" / SPEC
        folder.mkdir()
        (folder / "briefing.md").write_text(APPROVED + "\n")
    conn = sqlite3.connect(base / "data" / "pipeline.db")
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, raw_jd_text, synthetic, "
        "speculative_briefing_folder) VALUES (?, ?, ?, ?, ?, 'test', 'prep_in_progress', ?, ?, ?)",
        (JOB_ID, FP, URL, TITLE, COMPANY, FAKE_JD, int(outreach), SPEC if outreach else None),
    )
    conn.commit()
    conn.close()


def _record(monkeypatch, answers: dict[str, list[str]] | None = None) -> list[tuple[str, str, dict]]:
    """Record each model call. ``answers`` gives a role's answers in order; then the usual fake answers."""
    import findajob.prep.orchestrator as orch

    calls: list[tuple[str, str, dict]] = []
    left = {role: list(texts) for role, texts in (answers or {}).items()}

    def run_role(role: str, prompt: str, **kwargs) -> str:
        assert isinstance(kwargs.pop("conn"), sqlite3.Connection)  # without these two, no cost row
        assert kwargs.pop("job_id") == JOB_ID
        calls.append((role, prompt, kwargs))
        return left[role].pop(0) if left.get(role) else _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", run_role)
    return calls


def _roles(calls: list[tuple[str, str, dict]]) -> list[str]:
    return [role for role, _prompt, _kwargs in calls]


def _events(log: Path) -> list[str]:
    return [json.loads(line)["event"] for line in log.read_text().splitlines()] if log.exists() else []


def _research(base: Path, **options):
    """Call the function as a caller without a prep does."""
    import findajob.prep.orchestrator as orch

    conn = sqlite3.connect(base / "data" / "pipeline.db")
    try:
        result = orch.research_company(
            conn,
            JOB_ID,
            COMPANY,
            TITLE,
            jd_text=FAKE_JD,
            profile_text=FAKE_PROFILE,
            master_text=FAKE_MASTER_RESUME,
            **options,
        )
        assert conn.total_changes == 0
        assert not conn.in_transaction
    finally:
        conn.close()
    return result


# ── Phase A is unchanged ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("outreach", "answers", "expected"),
    [
        (False, {}, [RESEARCH_CALL, WRITER_CALL, _fit_call(FAKE_BRIEFING)]),
        (
            False,
            {"briefing_writer": [NO_HEADING], "fit_analyst": ["## Fit Matrix\n- Skills: 80%\n"]},
            [RESEARCH_CALL, WRITER_CALL, WRITER_CALL, _fit_call(FAKE_BRIEFING), _fit_call(FAKE_BRIEFING)],
        ),
        (True, {}, [_fit_call(APPROVED)]),
    ],
    ids=["real", "real_with_both_retries", "outreach"],
)
def test_phase_a_calls_the_same_roles_in_order(
    isolated_base,  # noqa: F811
    mocked_orchestrator,  # noqa: F811
    isolate_event_log,  # noqa: F811
    monkeypatch,
    outreach,
    answers,
    expected,
) -> None:
    import findajob.prep.orchestrator as orch

    _seed(isolated_base, outreach=outreach)
    calls = _record(monkeypatch, answers)

    assert orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID) is True

    assert calls == expected
    events = _events(isolate_event_log)
    assert events.count("briefing_missing_recommendation") == (1 if answers else 0)
    assert events.count("fit_analyst_retry") == (1 if answers else 0)
    assert events.count("fit_analysis") == 1


@pytest.mark.parametrize("outreach", [False, True], ids=["real", "outreach"])
def test_phase_a_writes_the_same_briefing(
    isolated_base,  # noqa: F811
    mocked_orchestrator,  # noqa: F811
    isolate_event_log,  # noqa: F811
    monkeypatch,
    outreach,
) -> None:
    import findajob.prep.orchestrator as orch

    _seed(isolated_base, outreach=outreach)
    _record(monkeypatch)

    orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    conn = sqlite3.connect(isolated_base / "data" / "pipeline.db")
    stage, stored, fit, probability = conn.execute(
        "SELECT stage, prep_folder_path, fit_score, probability_score FROM jobs WHERE id=?", (JOB_ID,)
    ).fetchone()
    conn.close()
    assert (stage, fit, probability) == ("briefing_ready", 75.0, 60.0)
    folder = Path(stored)
    (made,) = folder.glob("*Briefing - *.md")
    company_part, verdict = (
        ("# Approved\n\nHiring signals.", "## Overall Recommendation: Pursue")
        if outreach
        else ("# Briefing\n\nBody content.", "## Overall Recommendation: Apply with Reservations\n")
    )
    assert made.read_text() == (f"{company_part}\n\n---\n\n# Fit Analysis\n\n{FAKE_FIT_ANALYSIS}\n\n---\n\n{verdict}")
    (posting,) = folder.glob("*.txt")
    assert posting.read_text() == FAKE_JD
    others = {p.name for p in folder.iterdir()} - {made.name, posting.name}
    assert others == ({"briefing.md"} if outreach else set())
    if outreach:
        assert (folder / "briefing.md").read_text() == APPROVED + "\n"


def test_phase_a_still_goes_on_after_empty_sources(
    isolated_base,  # noqa: F811
    mocked_orchestrator,  # noqa: F811
    isolate_event_log,  # noqa: F811
    monkeypatch,
) -> None:
    import findajob.prep.orchestrator as orch

    _seed(isolated_base, outreach=False)
    calls = _record(monkeypatch, {"company_researcher": [""]})

    assert orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID) is True

    assert _roles(calls) == ["company_researcher", "briefing_writer", "fit_analyst"]


# ── the function on its own ──────────────────────────────────────────────────


@pytest.mark.parametrize("outreach", [False, True], ids=["real", "outreach"])
def test_it_touches_no_file_and_no_job(
    isolated_base,  # noqa: F811
    mocked_orchestrator,  # noqa: F811
    isolate_event_log,  # noqa: F811
    monkeypatch,
    outreach,
) -> None:
    _seed(isolated_base, outreach=outreach)
    _record(monkeypatch, {"briefing_writer": [WHOLE]})

    def tree() -> dict[str, tuple[int, bytes | None]]:
        return {
            str(p.relative_to(isolated_base)): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in isolated_base.rglob("*")
            if p != isolate_event_log
        }

    before = tree()

    # total_changes and the database file itself (in the tree) cover every row.
    result = _research(isolated_base, approved_briefing=APPROVED if outreach else "", keep_partial=True)

    assert tree() == before
    assert (result.fit_score, result.probability_score) == (75.0, 60.0)
    assert result.briefing == (APPROVED if outreach else WHOLE)
    assert "# Fit Analysis" in result.text


@pytest.mark.parametrize(
    ("answers", "roles"),
    [
        ({"company_researcher": [""]}, ["company_researcher"]),
        ({"briefing_writer": ["", ""]}, ["company_researcher", "briefing_writer", "briefing_writer"]),
        ({"briefing_writer": [FAKE_BRIEFING]}, ["company_researcher", "briefing_writer"]),
    ],
    ids=["no_sources", "no_briefing", "short_briefing"],
)
def test_nothing_to_work_from_stops_before_the_next_paid_call(
    isolated_base,  # noqa: F811
    mocked_orchestrator,  # noqa: F811
    isolate_event_log,  # noqa: F811
    monkeypatch,
    answers,
    roles,
) -> None:
    calls = _record(monkeypatch, answers)

    result = _research(isolated_base, keep_partial=True)

    assert _roles(calls) == roles
    assert (result.text, result.briefing) == ("", "")
    assert (result.fit_score, result.probability_score) == (None, None)
    assert _events(isolate_event_log)[-1] == "company_research_empty"


def test_a_missing_fit_analysis_keeps_the_briefing(
    isolated_base,  # noqa: F811
    mocked_orchestrator,  # noqa: F811
    isolate_event_log,  # noqa: F811
    monkeypatch,
) -> None:
    calls = _record(monkeypatch, {"briefing_writer": [WHOLE], "fit_analyst": ["", ""]})

    result = _research(isolated_base, keep_partial=True)

    assert _roles(calls) == ["company_researcher", "briefing_writer", "fit_analyst", "fit_analyst"]
    assert result.text == result.briefing == WHOLE
    assert (result.fit_score, result.probability_score) == (None, None)


@pytest.mark.parametrize(
    "second",
    [NO_HEADING, "", "I cannot help.", FAKE_BRIEFING],
    ids=["again_without", "empty", "shorter", "too_short_with_one"],
)
def test_a_missing_recommendation_keeps_the_briefing(
    isolated_base,  # noqa: F811
    mocked_orchestrator,  # noqa: F811
    isolate_event_log,  # noqa: F811
    monkeypatch,
    second,
) -> None:
    calls = _record(monkeypatch, {"briefing_writer": [NO_HEADING, second]})

    result = _research(isolated_base, keep_partial=True)

    assert _roles(calls).count("briefing_writer") == 2
    assert result.briefing == NO_HEADING
    assert result.text == f"{NO_HEADING}\n\n---\n\n# Fit Analysis\n\n{FAKE_FIT_ANALYSIS}"
    assert (result.fit_score, result.probability_score) == (75.0, 60.0)


@pytest.mark.parametrize("role", ["company_researcher", "briefing_writer"])
@pytest.mark.parametrize(
    "stop",
    [
        FreeModelsPaused(reason="daily_cap", role="fit_analyst"),
        LLMSpendCeilingExceeded(ceiling_usd=1.0, current_sum_usd=1.5),
    ],
    ids=["pause", "budget"],
)
def test_a_stop_before_there_is_a_briefing_passes_through(
    isolated_base,  # noqa: F811
    mocked_orchestrator,  # noqa: F811
    isolate_event_log,  # noqa: F811
    monkeypatch,
    role,
    stop,
) -> None:
    import findajob.prep.orchestrator as orch

    def run_role(called: str, prompt: str, **kwargs) -> str:
        if called == role:
            raise stop
        return _fake_run_role(called, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", run_role)

    with pytest.raises(type(stop)) as raised:
        _research(isolated_base, keep_partial=True)

    assert raised.value is stop


@pytest.mark.parametrize("keep", [True, False], ids=["interview", "prep"])
@pytest.mark.parametrize("stopped", ["second_writer", "fit_analyst", "second_fit_analyst"])
@pytest.mark.parametrize(
    "stop",
    [
        FreeModelsPaused(reason="daily_cap", role="fit_analyst"),
        LLMSpendCeilingExceeded(ceiling_usd=1.0, current_sum_usd=1.5),
        sqlite3.OperationalError("database is locked"),
    ],
    ids=["pause", "budget", "database"],
)
def test_a_stop_after_the_briefing_keeps_it_for_an_interview_only(
    isolated_base,  # noqa: F811
    mocked_orchestrator,  # noqa: F811
    isolate_event_log,  # noqa: F811
    monkeypatch,
    keep,
    stopped,
    stop,
) -> None:
    """The briefing is paid for. A prep still stops, as it always did."""
    import findajob.prep.orchestrator as orch

    first = NO_HEADING if stopped == "second_writer" else WHOLE
    answers = {"company_researcher": [SOURCES], "briefing_writer": [first], "fit_analyst": []}
    if stopped == "second_fit_analyst":
        answers["fit_analyst"] = [""]

    def run_role(role: str, _prompt: str, **_kwargs) -> str:
        if not answers[role]:
            raise stop
        return answers[role].pop(0)

    monkeypatch.setattr(orch, "run_role", run_role)
    if not keep:
        with pytest.raises(type(stop)) as raised:
            _research(isolated_base)
        assert raised.value is stop
        return

    result = _research(isolated_base, keep_partial=True)

    assert result.text == result.briefing == first
    assert (result.fit_score, result.probability_score) == (None, None)
    assert "company_research_cut_short" in _events(isolate_event_log)
