"""The podcast format prompts live in ``config/roles/podcast_formats/`` (#1169)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from findajob.interview.podcast_formats import FORMATS_SUBDIR, load_format_instructions
from findajob.llm.model_resolver import choosable_roles
from findajob.llm.tts import PODCAST_FORMATS

_REPO = Path(__file__).parent.parent
_FORMATS_DIR = _REPO / "config" / "roles" / "podcast_formats"
_GOLDEN = Path(__file__).parent / "fixtures" / "podcast_format_instructions_golden.json"


def test_files_in_the_directory_equal_the_declared_formats() -> None:
    assert {p.stem for p in _FORMATS_DIR.iterdir()} == set(PODCAST_FORMATS)
    assert all(p.suffix == ".md" and p.is_file() for p in _FORMATS_DIR.iterdir())


def test_loader_reads_the_repo_config_by_default() -> None:
    import findajob.paths

    assert Path(findajob.paths.BASE) == _REPO, "the loader would read a different tree than the one under test"
    assert load_format_instructions("brief").startswith("FORMAT: The Brief")


@pytest.mark.parametrize("fmt", sorted(PODCAST_FORMATS))
def test_loader_returns_the_text_the_old_dict_held_byte_for_byte(fmt: str) -> None:
    """The golden fixture holds the ``FORMAT_INSTRUCTIONS`` values as they were
    before the move. The shipped file read through the loader must equal them."""
    golden = json.loads(_GOLDEN.read_bytes().decode("utf-8"))
    assert set(golden) == set(PODCAST_FORMATS)
    got = load_format_instructions(fmt, config_dir=_REPO / "config")
    assert got.encode("utf-8") == golden[fmt].encode("utf-8")


def test_files_end_in_exactly_one_newline_and_loader_strips_it() -> None:
    for fmt in PODCAST_FORMATS:
        raw = (_FORMATS_DIR / f"{fmt}.md").read_bytes()
        assert raw.endswith(b"\n") and not raw.endswith(b"\n\n"), fmt
        assert load_format_instructions(fmt).encode("utf-8") == raw[:-1]


def test_unknown_format_raises() -> None:
    with pytest.raises(ValueError, match="Unknown podcast format: nope"):
        load_format_instructions("nope")


def test_unknown_format_raises_even_when_a_file_of_that_name_exists(tmp_path: Path) -> None:
    d = tmp_path / FORMATS_SUBDIR
    d.mkdir(parents=True)
    (d / "nope.md").write_text("x\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Unknown podcast format"):
        load_format_instructions("nope", config_dir=tmp_path)


def test_missing_file_raises_and_names_the_path(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"deep_dive\.md"):
        load_format_instructions("deep_dive", config_dir=tmp_path)


def test_empty_file_raises(tmp_path: Path) -> None:
    d = tmp_path / FORMATS_SUBDIR
    d.mkdir(parents=True)
    (d / "brief.md").write_text("\n", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        load_format_instructions("brief", config_dir=tmp_path)


def test_loader_reads_at_call_time(tmp_path: Path) -> None:
    d = tmp_path / FORMATS_SUBDIR
    d.mkdir(parents=True)
    f = d / "brief.md"
    f.write_text("one\n", encoding="utf-8")
    assert load_format_instructions("brief", config_dir=tmp_path) == "one"
    f.write_text("two\n", encoding="utf-8")
    assert load_format_instructions("brief", config_dir=tmp_path) == "two"


def test_no_podcast_format_is_a_choosable_role() -> None:
    roles = choosable_roles(config_dir=_REPO / "config")
    assert roles, "the shipped roles must be listed, or this test proves nothing"
    assert not set(roles) & set(PODCAST_FORMATS)
    assert "company_discoverer" in roles and "company_discoverer" not in PODCAST_FORMATS
    assert not any("podcast_formats" in r or "user_prompts" in r for r in roles)


def test_the_config_editor_does_not_list_the_subdirectory_files() -> None:
    from findajob.web import config_files

    for fmt in PODCAST_FORMATS:
        assert not config_files.is_editable(f"config/roles/podcast_formats/{fmt}.md")
    assert not config_files.is_editable("config/roles/user_prompts/company_discoverer.md")
    assert config_files.is_editable("config/roles/job_scorer.md")


@pytest.mark.parametrize("fmt", ["brief", "qa_drill", "critical_analysis"])
def test_generate_podcast_for_job_sends_the_requested_formats_text(fmt: str, monkeypatch) -> None:
    """#1169 review M1: the text in the scriptwriter prompt is the REQUESTED
    format's file, not a hardcoded default and not an empty string."""
    from findajob.interview import orchestrator

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")  # a sendable key: the check before the scriptwriter passes

    seen: dict[str, str] = {}

    def _fake_run_role(role: str, prompt: str, **_kw: object) -> str:
        seen["role"], seen["prompt"] = role, prompt
        return ""  # too short: stops before any TTS call

    monkeypatch.setattr(orchestrator, "run_role", _fake_run_role)
    monkeypatch.setattr(orchestrator, "ntfy_send", lambda *a, **k: None)
    with pytest.raises(RuntimeError, match="empty or too short"):
        orchestrator.generate_podcast_for_job(
            prep_folder="/nonexistent-prep-folder",
            company="Acme",
            title="Role",
            job_id="j1",
            jd_text="jd",
            briefing="b",
            resume="r",
            cover="",
            critique="",
            interview_prep="ip",
            cached_prefix="",
            podcast_format=fmt,
        )
    assert seen["role"] == "podcast_scriptwriter"
    wanted = load_format_instructions(fmt, config_dir=_REPO / "config")
    assert f"FORMAT INSTRUCTIONS:\n{wanted}\n" in seen["prompt"]
    for other in set(PODCAST_FORMATS) - {fmt}:
        assert load_format_instructions(other, config_dir=_REPO / "config") not in seen["prompt"]


def test_a_missing_or_empty_file_raises_podcast_format_unavailable(tmp_path: Path) -> None:
    from findajob.interview.podcast_formats import PodcastFormatUnavailable

    with pytest.raises(PodcastFormatUnavailable):
        load_format_instructions("deep_dive", config_dir=tmp_path)
    d = tmp_path / FORMATS_SUBDIR
    d.mkdir(parents=True)
    (d / "brief.md").write_text("\n", encoding="utf-8")
    with pytest.raises(PodcastFormatUnavailable):
        load_format_instructions("brief", config_dir=tmp_path)


def test_an_unknown_name_is_not_podcast_format_unavailable() -> None:
    from findajob.interview.podcast_formats import PodcastFormatUnavailable

    with pytest.raises(ValueError) as info:
        load_format_instructions("nope")
    assert not isinstance(info.value, PodcastFormatUnavailable)
