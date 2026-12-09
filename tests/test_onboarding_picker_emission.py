"""Tests for picker emission and active_sources.txt write (#408)."""

from __future__ import annotations

from pathlib import Path

import pytest

from findajob.fetchers.adapters.registry import _read_active_sources
from findajob.onboarding.injector import decide_post_interview_redirect, inject
from findajob.onboarding.parser import parse_emission


def _emission_with_picker(adapter_name: str) -> str:
    return f"""<<<FILE: profile.md>>>
# Profile
<<<END FILE: profile.md>>>

<<<FILE: master_resume.md>>>
# Master resume
<<<END FILE: master_resume.md>>>

<<<FILE: target_companies.md>>>
## Target companies
<<<END FILE: target_companies.md>>>

<<<FILE: business_sector_employers_reference.md>>>
## Reference
<<<END FILE: business_sector_employers_reference.md>>>

<<<FILE: prefilter_rules.yaml>>>
patterns: []
<<<END FILE: prefilter_rules.yaml>>>

<<<FILE: in_domain_patterns.yaml>>>
patterns: []
<<<END FILE: in_domain_patterns.yaml>>>

<<<FILE: reject_reasons.yaml>>>
reasons:
  - 'Other'
title_signal_reasons: []
<<<END FILE: reject_reasons.yaml>>>

<<<FILE: display_name.txt>>>
Test Candidate
<<<END FILE: display_name.txt>>>

<<<FILE: timezone.txt>>>
America/Los_Angeles
<<<END FILE: timezone.txt>>>

<<<FILE: ntfy_topic.txt>>>
test-topic
<<<END FILE: ntfy_topic.txt>>>

<<<FILE: rapidapi_feed.txt>>>
{adapter_name}
<<<END FILE: rapidapi_feed.txt>>>
"""


def test_picker_emission_writes_active_sources_txt(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "candidate_context").mkdir()

    parsed = parse_emission(_emission_with_picker("jobs-api14-indeed"))
    inject(tmp_path, parsed.found, skip_smoke_check=True)

    active_sources = tmp_path / "config" / "active_sources.txt"
    assert active_sources.exists()
    assert active_sources.read_text().strip() == "jobs-api14-indeed"


def test_picker_emission_jobs_api14(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "candidate_context").mkdir()

    parsed = parse_emission(_emission_with_picker("jobs-api14"))
    inject(tmp_path, parsed.found, skip_smoke_check=True)

    assert (tmp_path / "config" / "active_sources.txt").read_text().strip() == "jobs-api14"


def _emission_with_no_source() -> str:
    """The emission of a candidate who replied "none" at 3g: no source-config files."""
    return _emission_with_picker("jobs-api14").rsplit("<<<FILE: rapidapi_feed.txt>>>", 1)[0]


def _make_dirs(base: Path) -> None:
    for sub in ("config", "data", "candidate_context"):
        (base / sub).mkdir()


def test_first_run_picking_no_source_searches_nothing(tmp_path: Path) -> None:
    """A first run that picks none searches nothing, before and after /finish
    writes the sentinel (#1488). The header-only file means the paid defaults
    never apply, even in the window before the sentinel lands."""
    _make_dirs(tmp_path)
    active = tmp_path / "config" / "active_sources.txt"
    sentinel = tmp_path / "data" / ".onboarding-complete"

    inject(tmp_path, parse_emission(_emission_with_no_source()).found, skip_smoke_check=True)

    assert active.is_file()
    assert _read_active_sources(path=active, onboarding_complete_path=sentinel) == []
    sentinel.write_text("")
    assert _read_active_sources(path=active, onboarding_complete_path=sentinel) == []


def test_rerun_picking_no_source_replaces_the_earlier_sources(tmp_path: Path) -> None:
    """A re-run that picks none over a file that names sources leaves the stack
    searching nothing (#1488). inject() removes the sentinel until /finish, so
    both sentinel states are checked."""
    _make_dirs(tmp_path)
    active = tmp_path / "config" / "active_sources.txt"
    sentinel = tmp_path / "data" / ".onboarding-complete"
    active.write_text("jobs-api14\ngreenhouse\n")
    sentinel.write_text("")

    result = inject(tmp_path, parse_emission(_emission_with_no_source()).found, skip_smoke_check=True)

    assert not sentinel.exists()  # removed until /finish
    assert _read_active_sources(path=active, onboarding_complete_path=sentinel) == []
    sentinel.write_text("")
    assert _read_active_sources(path=active, onboarding_complete_path=sentinel) == []
    # Nothing searched means nothing to collect a key for.
    assert result.decision.gate_to_feed_config is False
    assert decide_post_interview_redirect(tmp_path).gate_to_feed_config is False
    # The earlier choice is kept in the backup.
    assert (result.backup_dir / "config" / "active_sources.txt").read_text() == "jobs-api14\ngreenhouse\n"


def test_rerun_picking_sources_overwrites_the_earlier_sources(tmp_path: Path) -> None:
    """A re-run that picks sources replaces the earlier list; no old name survives."""
    _make_dirs(tmp_path)
    active = tmp_path / "config" / "active_sources.txt"
    active.write_text("greenhouse\nashby\nlever\ngmail\n")

    inject(tmp_path, parse_emission(_emission_with_picker("jobs-api14")).found, skip_smoke_check=True)

    assert active.read_text() == "jobs-api14\n"


def test_failed_rerun_picking_no_source_keeps_the_earlier_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A re-run that picks none but fails the OpenRouter check before commit
    leaves the earlier file byte-for-byte, with no staged tempfile left behind."""
    import findajob.onboarding.injector as inj_mod
    from findajob.onboarding import OnboardingSmokeCheckFailed

    _make_dirs(tmp_path)
    active = tmp_path / "config" / "active_sources.txt"
    active.write_bytes(b"jobs-api14\ngreenhouse\n")
    monkeypatch.setattr(inj_mod, "free_mode_enabled", lambda _cfg: False)
    monkeypatch.setattr(inj_mod, "verify_openrouter_key", lambda _key: (False, "simulated 401"))

    with pytest.raises(OnboardingSmokeCheckFailed):
        inject(tmp_path, parse_emission(_emission_with_no_source()).found, openrouter_api_key="bad-key")

    assert active.read_bytes() == b"jobs-api14\ngreenhouse\n"
    assert not list((tmp_path / "config").glob("active_sources.txt.*.tmp"))


def test_inject_skips_sentinel_when_active_adapter_unconfigured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If active adapter's env var is blank, sentinel is NOT written; gate to feed-config."""
    monkeypatch.delenv("JOBS_API14_KEY", raising=False)
    monkeypatch.delenv("RAPIDAPI_KEY", raising=False)
    (tmp_path / "config").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "candidate_context").mkdir()

    parsed = parse_emission(_emission_with_picker("jobs-api14"))
    result = inject(tmp_path, parsed.found, skip_smoke_check=True)

    sentinel = tmp_path / "data" / ".onboarding-complete"
    assert not sentinel.exists()
    assert result.decision.gate_to_feed_config is True
    assert result.decision.pending_adapter == "jobs-api14"


def test_inject_deletes_sentinel_when_gating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When gate fires (re-run with new adapter, key blank), existing sentinel is deleted
    so the gate is enforcing, not advisory."""
    monkeypatch.delenv("JOBS_API14_KEY", raising=False)
    monkeypatch.delenv("RAPIDAPI_KEY", raising=False)
    (tmp_path / "config").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "candidate_context").mkdir()

    # Simulate a previous onboarding having written the sentinel.
    sentinel = tmp_path / "data" / ".onboarding-complete"
    sentinel.touch()
    assert sentinel.exists()

    parsed = parse_emission(_emission_with_picker("jobs-api14"))
    result = inject(tmp_path, parsed.found, skip_smoke_check=True)

    assert result.decision.gate_to_feed_config is True
    assert result.decision.pending_adapter == "jobs-api14"
    assert not sentinel.exists(), "sentinel must be deleted when gate fires so /board/ redirect is enforcing"


def test_inject_does_not_gate_to_feed_config_when_active_adapter_configured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If active adapter's env var is set, inject() doesn't gate to feed-config.
    Per #407 the sentinel is always deferred to the gmail-config gate's /finish,
    regardless of the feed-config branch — so we don't assert sentinel existence
    here, only that gate_to_feed_config is False (the user proceeds straight to
    gmail-config)."""
    monkeypatch.setenv("JOBS_API14_KEY", "existing-key")
    (tmp_path / "config").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "candidate_context").mkdir()

    parsed = parse_emission(_emission_with_picker("jobs-api14"))
    result = inject(tmp_path, parsed.found, skip_smoke_check=True)

    sentinel = tmp_path / "data" / ".onboarding-complete"
    assert not sentinel.exists()
    assert result.decision.gate_to_feed_config is False


def test_inject_replaces_a_retired_adapter_in_the_emission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#1095 retired JSearch; #1460: a stale emission naming it writes jobs-api14
    instead, so the keyword search runs, and the key form asks for jobs-api14's key."""
    monkeypatch.delenv("JOBS_API14_KEY", raising=False)
    monkeypatch.delenv("RAPIDAPI_KEY", raising=False)
    (tmp_path / "config").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "candidate_context").mkdir()

    parsed = parse_emission(_emission_with_picker("jsearch"))
    result = inject(tmp_path, parsed.found, skip_smoke_check=True)

    assert (tmp_path / "config" / "active_sources.txt").read_text().strip() == "jobs-api14"
    assert result.decision.gate_to_feed_config is True
    assert result.decision.pending_adapter == "jobs-api14"


def test_inject_commits_active_sources_under_the_shared_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The commit holds the active-sources lock, so a triage swap that holds it
    cannot write a stale list over the re-run's choice (#1488)."""
    import contextlib

    import findajob.onboarding.injector as inj

    _make_dirs(tmp_path)
    active = tmp_path / "config" / "active_sources.txt"
    active.write_text("jsearch\n")
    seen: list[str] = []

    @contextlib.contextmanager
    def _lock(path: Path):
        seen.append(f"lock {path.name}")
        yield
        seen.append(f"unlock, file={path.read_text()!r}")

    monkeypatch.setattr(inj, "active_sources_lock", _lock)
    inject(tmp_path, parse_emission(_emission_with_no_source()).found, skip_smoke_check=True)

    assert seen[0] == "lock active_sources.txt"
    assert seen[1].startswith("unlock, file='#")  # the header-only file landed while the lock was held


def test_inject_commits_feed_urls_under_its_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The commit holds the feed_urls lock, so a triage board repair that holds it
    cannot write a stale copy over the injected file (#1473)."""
    import contextlib

    import findajob.onboarding.injector as inj

    _make_dirs(tmp_path)
    seen: list[str] = []

    @contextlib.contextmanager
    def _lock(path: Path):
        seen.append(f"lock {path.name}")
        yield
        seen.append(f"unlock, file={path.read_text()!r}")

    monkeypatch.setattr(inj, "feed_urls_lock", _lock)
    emission = (
        _emission_with_no_source()
        + "\n<<<FILE: feed-urls.txt>>>\nhttps://jobs.lever.co/acme  # Acme\n<<<END FILE: feed-urls.txt>>>\n"
    )
    inject(tmp_path, parse_emission(emission).found, skip_smoke_check=True)

    assert seen[0] == "lock feed_urls.txt"
    assert "jobs.lever.co/acme" in seen[1]
