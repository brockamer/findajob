"""``findajob.paths.configured_web_url``: the instance's own address, or None (#1413)."""

from __future__ import annotations

from pathlib import Path

import pytest

from findajob import paths


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FINDAJOB_WEB_URL", raising=False)


def _env_file(tmp_path: Path, text: str) -> Path:
    p = tmp_path / ".env"
    p.write_text(text)
    return p


def test_env_file_value_wins_over_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINDAJOB_WEB_URL", "https://from-env.example.org")
    p = _env_file(tmp_path, "FINDAJOB_WEB_URL=https://from-file.example.org\n")
    assert paths.configured_web_url(p) == "https://from-file.example.org"


def test_a_trailing_slash_is_stripped(tmp_path: Path) -> None:
    p = _env_file(tmp_path, "FINDAJOB_WEB_URL=https://example.org/\n")
    assert paths.configured_web_url(p) == "https://example.org"


def test_a_path_prefix_is_kept(tmp_path: Path) -> None:
    p = _env_file(tmp_path, "FINDAJOB_WEB_URL=https://example.org/findajob/\n")
    assert paths.configured_web_url(p) == "https://example.org/findajob"


def test_an_unreadable_env_file_falls_back_to_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINDAJOB_WEB_URL", "http://lan.example.org:8090")
    assert paths.configured_web_url(tmp_path / "missing.env") == "http://lan.example.org:8090"
    assert paths.configured_web_url(tmp_path) == "http://lan.example.org:8090"  # a directory: OSError


def test_it_does_not_touch_os_environ(tmp_path: Path) -> None:
    import os

    p = _env_file(tmp_path, "FINDAJOB_WEB_URL=https://example.org\n")
    assert paths.configured_web_url(p) == "https://example.org"
    assert "FINDAJOB_WEB_URL" not in os.environ


def test_unset_is_none(tmp_path: Path) -> None:
    assert paths.configured_web_url(tmp_path / "missing.env") is None


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "https://findajob-handle.example.com",
        "https://findajob-handle.example.com/",
        "not a url",
        "example.org",
        "ftp://example.org",
        "javascript:alert(1)",
        "https://user@example.org",
        "https://user:pw@example.org",
        "https://example.org/?x=1",
        "https://example.org/#f",
        "https://",
    ],
)
def test_unusable_values_count_as_unset(tmp_path: Path, value: str) -> None:
    p = _env_file(tmp_path, f"FINDAJOB_WEB_URL={value}\n")
    assert paths.configured_web_url(p) is None


def test_ntfy_links_use_the_configured_address_and_skip_a_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from findajob.notifications import ntfy

    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    monkeypatch.setattr(paths, "BASE", str(tmp_path))
    monkeypatch.setattr(ntfy, "load_env", lambda *a, **k: {})
    ntfy._runtime.cache_clear()
    try:
        monkeypatch.setenv("FINDAJOB_WEB_URL", "https://jobs.example.org/")
        assert ntfy._runtime()["web_base_url"] == "https://jobs.example.org"
        ntfy._runtime.cache_clear()
        monkeypatch.setenv("FINDAJOB_WEB_URL", "https://findajob-handle.example.com")
        assert ntfy._runtime()["web_base_url"] == "http://localhost:8090"
    finally:
        ntfy._runtime.cache_clear()
