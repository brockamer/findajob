"""Role metadata in role-file frontmatter: label, summary, group, use_noun, cost_operations (#1169)."""

from __future__ import annotations

from pathlib import Path

import pytest

from findajob.llm.model_resolver import GROUPS, RoleInfo, choosable_roles, resolve, role_info
from findajob.llm.openrouter import _read_role_file

_REPO = Path(__file__).parent.parent
_ROLES = _REPO / "config" / "roles"

# role -> (group, label, use_noun): the foreman-approved wording, word for word.
_EXPECTED: dict[str, tuple[str, str, str]] = {
    "job_scorer": ("scoring", "Job scorer", "job score"),
    "company_researcher": ("research", "Company researcher", "company research"),
    "fit_analyst": ("research", "Fit analyst", "fit analysis"),
    "network_analyst": ("research", "Network analyst", "network analysis"),
    "resume_tailor": ("application", "Résumé tailor", "tailored résumé"),
    "resume_change_reviewer": ("application", "Résumé reviewer", "résumé check"),
    "recruiter_critic": ("application", "Recruiter critic", "recruiter read"),
    "cover_letter_writer": ("application", "Cover letter writer", "cover letter"),
    "briefing_writer": ("application", "Briefing writer", "briefing"),
    "outreach_drafter": ("application", "Outreach drafter", "outreach draft"),
    "interview_prep": ("interview", "Interview prep", "interview prep"),
    "study_guide_generator": ("interview", "Study guide", "study guide"),
    "flashcard_generator": ("interview", "Flashcards", "flashcard set"),
    "podcast_scriptwriter": ("interview", "Podcast script", "podcast script"),
    "onboarding_interviewer": ("other", "Setup interview", "setup answer"),
    "voice_processor": ("other", "Writing style", "writing-style update"),
    "posting_formatter": ("scoring", "Posting tidier", "tidied posting"),
    "company_discoverer": ("other", "Company discovery", "company discovery run"),
    "speculative_roles_synth": ("other", "Speculative roles", "speculative role list"),
    "candidate_led_briefing": ("other", "Candidate-led briefing", "candidate-led briefing"),
}


@pytest.fixture
def cfg(tmp_path: Path) -> Path:
    roles = tmp_path / "config" / "roles"
    roles.mkdir(parents=True)
    (roles / "full.md").write_text(
        "---\n"
        "model: openrouter:vendor-a/model-one\n"
        "label: Cover letter writer\n"
        "summary: Writes your cover letter: it's short, and it's yours. Résumé aware.\n"
        "group: application\n"
        "use_noun: tailored résumé\n"
        "cost_operations: [score, rescore]\n"
        "---\nBODY\n"
    )
    (roles / "bare_role_name.md").write_text("---\nmodel: openrouter:vendor-b/model-two\nmax_tokens: 100\n---\nBODY\n")
    (roles / "badgroup.md").write_text("---\nmodel: openrouter:vendor-b/model-two\ngroup: nonsense\n---\nBODY\n")
    return tmp_path / "config"


def test_role_info_reads_every_field(cfg: Path) -> None:
    info = role_info("full", config_dir=cfg)
    assert info == RoleInfo(
        role="full",
        label="Cover letter writer",
        summary="Writes your cover letter: it's short, and it's yours. Résumé aware.",
        group="application",
        use_noun="tailored résumé",
        cost_operations=("score", "rescore"),
    )


def test_role_info_defaults_for_a_role_without_the_keys(cfg: Path) -> None:
    info = role_info("bare_role_name", config_dir=cfg)
    assert info.role == "bare_role_name"
    assert info.label == "Bare role name"
    assert info.summary == ""
    assert info.group == "other"
    assert info.use_noun == "bare role name"
    assert info.cost_operations == ("bare_role_name",)


def test_role_info_unknown_group_falls_back_to_other(cfg: Path) -> None:
    assert role_info("badgroup", config_dir=cfg).group == "other"


def test_role_info_missing_role_file_uses_defaults(cfg: Path) -> None:
    info = role_info("no_such_role", config_dir=cfg)
    assert (info.label, info.summary, info.group) == ("No such role", "", "other")
    assert info.cost_operations == ("no_such_role",)


def test_new_keys_do_not_disturb_the_model_or_the_transport_parser(cfg: Path) -> None:
    assert resolve("full", config_dir=cfg).api_id == "vendor-a/model-one"
    front, body = _read_role_file(cfg / "roles" / "full.md")
    assert front["model"] == "openrouter:vendor-a/model-one"
    assert front["summary"].endswith("Résumé aware.")  # an apostrophe and an é survive the other parser too
    assert "it's short" in front["summary"]
    assert body == "BODY"


def test_every_shipped_role_has_the_approved_metadata() -> None:
    shipped = {p.stem for p in _ROLES.glob("*.md")}
    assert shipped == set(_EXPECTED)
    for role, (group, label, noun) in _EXPECTED.items():
        info = role_info(role, config_dir=_REPO / "config")
        assert (info.group, info.label, info.use_noun) == (group, label, noun), role
        assert info.group in GROUPS
        assert info.summary.endswith("."), role


def test_every_shipped_summary_is_one_plain_sentence() -> None:
    for role in _EXPECTED:
        s = role_info(role, config_dir=_REPO / "config").summary
        assert s and s == s.strip(), role
        # The posting tidier's approved summary (#1512) is two short sentences, word for word.
        sentences = 2 if role == "posting_formatter" else 1
        assert s.count(".") == sentences, f"{role}: {s!r} is not {sentences} sentence(s)"
        assert '"' not in s, role  # an apostrophe is fine (fit_analyst has one); a double quote is not


def test_only_the_scorer_has_extra_cost_operations() -> None:
    for role in _EXPECTED:
        ops = role_info(role, config_dir=_REPO / "config").cost_operations
        assert ops == (("score", "rescore") if role == "job_scorer" else (role,)), role


def test_every_choosable_shipped_role_is_described() -> None:
    for role in choosable_roles(config_dir=_REPO / "config"):
        assert role in _EXPECTED, role


@pytest.mark.parametrize("role", sorted(_EXPECTED))
def test_shipped_frontmatter_still_gives_the_transport_its_settings(role: str) -> None:
    front, body = _read_role_file(_ROLES / f"{role}.md")
    assert front["model"].startswith("openrouter:")
    assert front["label"] == _EXPECTED[role][1]
    assert body.strip()
    assert "label:" not in body.splitlines()[0]
