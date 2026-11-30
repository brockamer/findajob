"""Unit tests for ``findajob.paths.resolve_prep_folder`` (#1388)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from findajob import paths
from findajob.paths import resolve_prep_folder


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    r = tmp_path / "companies"
    (r / "_applied").mkdir(parents=True)
    return r


def test_legacy_prefix_resolves_under_root(root: Path) -> None:
    (root / "Acme_PM_2026-01-01_100000").mkdir()
    stored = "/app/state/companies/Acme_PM_2026-01-01_100000"
    assert resolve_prep_folder(stored, root) == str(root / "Acme_PM_2026-01-01_100000")


def test_legacy_stage_subfolder_resolves(root: Path) -> None:
    (root / "_applied" / "Acme_PM_2026-01-01_100000").mkdir()
    stored = "/app/state/companies/_applied/Acme_PM_2026-01-01_100000"
    assert resolve_prep_folder(stored, root) == str(root / "_applied" / "Acme_PM_2026-01-01_100000")


def test_existing_current_path_unchanged(root: Path) -> None:
    (root / "Acme_PM_2026-01-01_100000").mkdir()
    stored = str(root / "Acme_PM_2026-01-01_100000")
    assert resolve_prep_folder(stored, root) == stored


def test_existing_path_wins_over_remap(tmp_path: Path, root: Path) -> None:
    """A stored path that exists is returned as stored even if a remap target also exists."""
    real = tmp_path / "elsewhere" / "companies" / "X"
    real.mkdir(parents=True)
    (root / "X").mkdir()
    assert resolve_prep_folder(str(real), root) == str(real)


def test_truly_missing_folder_unchanged(root: Path) -> None:
    stored = "/app/state/companies/Gone_PM_2026-01-01_100000"
    assert resolve_prep_folder(stored, root) == stored


def test_no_companies_component_unchanged(root: Path) -> None:
    (root / "Acme").mkdir()
    stored = "/srv/other/Acme"
    assert resolve_prep_folder(stored, root) == stored


@pytest.mark.parametrize("stored", [None, ""])
def test_falsy_unchanged(root: Path, stored: str | None) -> None:
    assert resolve_prep_folder(stored, root) == stored


def test_last_companies_component_is_used(root: Path) -> None:
    (root / "Acme").mkdir()
    (root / "companies" / "Acme").mkdir(parents=True)
    # The LAST "companies" wins, so the rest is just "Acme", not "companies/Acme".
    stored = "/old/companies/x/companies/Acme"
    assert resolve_prep_folder(stored, root) == str(root / "Acme")


def test_companies_as_final_component_unchanged(root: Path) -> None:
    stored = "/app/state/companies"
    assert resolve_prep_folder(stored, root) == stored


def test_traversal_in_stored_path_not_followed(tmp_path: Path, root: Path) -> None:
    (tmp_path / "secret").mkdir()
    stored = "/app/state/companies/../../secret"
    assert resolve_prep_folder(stored, root) == stored


def test_default_root_follows_paths_base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "companies" / "Acme").mkdir(parents=True)
    monkeypatch.setattr(paths, "BASE", str(tmp_path))
    got = resolve_prep_folder("/app/state/companies/Acme")
    assert got == os.path.join(str(tmp_path), "companies", "Acme")
