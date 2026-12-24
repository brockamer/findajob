"""#1582: research on a cold-outreach job finishes when its approved briefing gives no recommendation."""

from __future__ import annotations

import json
import sqlite3

import pytest

from findajob.prep.briefing import NO_RECOMMENDATION, split_recommendation

# Reuse the real Phase A harness (fixtures are plain pytest fixtures).
from tests.test_prep_phase_split import (  # noqa: F401
    COMPANY,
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
AGREED_LINES = (
    "## No recommendation\n\n"
    "This briefing did not say whether to pursue this company. "
    "Read the fit analysis above and decide for yourself.\n"
)


@pytest.mark.parametrize(
    "ending",
    [
        "## ✅ Overall Recommendation: Pursue\n\nStrong signals.\n",
        "## ⚠️ Overall Recommendation: Pursue with Reservations\n",
        "## Overall Recommendation: Pass",
        "## Overall Recommendation\n\nPursue. Strong signals.\n",
        "### Recommendation: Pursue\n",
        "## 8. **Overall Recommendation**: Pursue\n",
        "# Final recommendation - Pass\n",
        "**Overall Recommendation: Pursue**\n",
        "**Overall Recommendation:** Pursue, because the team is growing.\n",
        "Overall Recommendation: Pursue\n",
        "## Recommendation\n\n### Pursue with reservations\n",
        "**✅ Overall Recommendation: Pursue**\n",
        "✅ Overall Recommendation: Pursue\n",
        "- **Overall Recommendation:** Pursue\n",
        "##✅ Overall Recommendation: Pursue\n",
        "##Overall Recommendation: Pursue\n",
        "## Overall Recommendation Pursue\n",
        "## Overall Verdict: Pursue\n",
        "## My Final Recommendation: Pursue\n",
    ],
)
def test_a_real_recommendation_is_kept_as_it_is(ending: str) -> None:
    before, recommendation = split_recommendation("# Acme\n\nHiring signals.\n\n" + ending)

    assert before == "# Acme\n\nHiring signals."
    assert recommendation == ending


@pytest.mark.parametrize(
    "ending",
    [
        "",
        "## Overall Recommendation:\n",
        "## Overall Recommendation\n\n---\n\n",
        "## ✅ Overall Recommendation: **\n",
        "### Recommendation: N/A\n",
        "**Overall Recommendation:**\n",
        "## Overall Recommendation: Not available\n",
        "## Overall Recommendation:\n\n### References\n\n[1] https://example.com/acme\n",
        "## Overall Recommendation:\n\n**References**\n\nAcme careers page\n",
        "## Overall Recommendation:\n\n[1] https://example.com/acme\n",
    ],
)
def test_no_recommendation_gets_the_agreed_lines(ending: str) -> None:
    before, recommendation = split_recommendation("# Acme\n\nHiring signals.\n\n" + ending)

    assert recommendation == NO_RECOMMENDATION == AGREED_LINES
    assert "Hiring signals." in before
    assert "ecommendation" not in before


@pytest.mark.parametrize(
    "early",
    [
        "**Overall Recommendation: Pursue**",
        "Overall recommendation: lead with the lab work.",
        "## Recommendation\n\nLead with the lab work.",
    ],
)
def test_the_heading_the_prompt_asks_for_wins_over_an_earlier_line(early: str) -> None:
    ending = "## ✅ Overall Recommendation: Pursue\n\nStrong signals.\n"

    before, recommendation = split_recommendation(f"# Acme\n\n{early}\n\n## Contacts\n\nNone known.\n\n{ending}")

    assert recommendation == ending
    assert early in before and "## Contacts" in before


def test_sections_after_an_empty_heading_are_kept() -> None:
    before, recommendation = split_recommendation("# Acme\n\n## Recommendation\n\n## Contacts\n\nNone known.\n")

    assert recommendation == NO_RECOMMENDATION
    assert "## Contacts\n\nNone known." in before


@pytest.mark.parametrize(
    "section",
    [
        "## Recommendations for the first call\n\nLead with the lab work.\n",
        "## Recommendation for the first call\n\nLead with the lab work.\n",
        "**Recommendation:** lead with the lab work.\n",
        "Our recommendation: lead with the lab work.\n",
    ],
)
def test_advice_on_something_else_is_not_the_recommendation(section: str) -> None:
    before, recommendation = split_recommendation("# Acme\n\n" + section)

    assert recommendation == NO_RECOMMENDATION
    assert section.strip() in before


def _seed(base, briefing: str) -> None:
    folder = base / "companies" / SPEC
    folder.mkdir(parents=True)
    (folder / "briefing.md").write_text(briefing)
    conn = sqlite3.connect(base / "data" / "pipeline.db")
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, raw_jd_text, synthetic, "
        "speculative_briefing_folder) VALUES (?, ?, ?, ?, ?, 'web_speculative', 'prep_in_progress', 'jd text', 1, ?)",
        (JOB_ID, FP, URL, TITLE, COMPANY, SPEC),
    )
    conn.commit()
    conn.close()


def _research(base, monkeypatch) -> tuple[list[str], str, str]:
    """Run research. Returns the paid roles, the job's stage and the text of its briefing."""
    import findajob.prep.orchestrator as orch

    roles: list[str] = []
    monkeypatch.setattr(orch, "run_role", lambda role, p, **kw: roles.append(role) or _fake_run_role(role, p, **kw))
    orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)
    conn = sqlite3.connect(base / "data" / "pipeline.db")
    stage, folder = conn.execute("SELECT stage, prep_folder_path FROM jobs WHERE id=?", (JOB_ID,)).fetchone()
    conn.close()
    (made,) = (base / "companies" / folder).glob("*Briefing - *.md")
    return roles, stage, made.read_text()


def test_research_finishes_and_pays_once_without_a_recommendation(
    isolated_base,  # noqa: F811
    mocked_orchestrator,  # noqa: F811
    isolate_event_log,  # noqa: F811
    monkeypatch,
) -> None:
    approved = "# Acme\n\nHiring signals.\n"
    _seed(isolated_base, approved)

    roles, stage, briefing = _research(isolated_base, monkeypatch)

    assert stage == "briefing_ready"
    assert roles == ["fit_analyst"]
    assert briefing.index("Hiring signals.") < briefing.index("# Fit Analysis") < briefing.index(AGREED_LINES)
    assert briefing.endswith(AGREED_LINES)
    assert (isolated_base / "companies" / SPEC / "briefing.md").read_text() == approved
    events = [json.loads(line)["event"] for line in isolate_event_log.read_text().splitlines()]
    assert "speculative_briefing_no_recommendation" in events
    assert "prep_validation_failed" not in events


def test_research_keeps_a_recommendation_under_another_heading(
    isolated_base,  # noqa: F811
    mocked_orchestrator,  # noqa: F811
    isolate_event_log,  # noqa: F811
    monkeypatch,
) -> None:
    _seed(isolated_base, "# Acme\n\nHiring signals.\n\n### Recommendation: Pursue\n")

    _, stage, briefing = _research(isolated_base, monkeypatch)

    assert stage == "briefing_ready"
    assert briefing.index("# Fit Analysis") < briefing.index("### Recommendation: Pursue")
    assert "No recommendation" not in briefing


def test_an_ordinary_job_still_needs_the_heading(
    isolated_base,  # noqa: F811
    mocked_orchestrator,  # noqa: F811
    isolate_event_log,  # noqa: F811
    monkeypatch,
) -> None:
    import findajob.prep.orchestrator as orch

    conn = sqlite3.connect(isolated_base / "data" / "pipeline.db")
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, raw_jd_text) "
        "VALUES (?, ?, ?, ?, ?, 'test', 'prep_in_progress', ?)",
        (JOB_ID, FP, URL, TITLE, COMPANY, "A real job description. " * 20),
    )
    conn.commit()
    conn.close()
    roles: list[str] = []

    def no_heading(role, prompt, **kw):
        roles.append(role)
        return "# Briefing\n\nBody.\n" if role == "briefing_writer" else _fake_run_role(role, prompt, **kw)

    monkeypatch.setattr(orch, "run_role", no_heading)

    with pytest.raises(SystemExit):
        orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    assert roles.count("briefing_writer") == 2
    conn = sqlite3.connect(isolated_base / "data" / "pipeline.db")
    assert conn.execute("SELECT stage FROM jobs WHERE id=?", (JOB_ID,)).fetchone() == ("scored",)
    conn.close()
