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


# Destructive callers (regenerate's rmtree, stage moves) act on what this
# returns, so a remap must never name the root, a stage directory, or a place
# outside the root (#1388 review).


@pytest.mark.parametrize("tail", [".", "./", "./."])
def test_dot_tail_never_remaps_to_root(root: Path, tail: str) -> None:
    stored = f"/app/state/companies/{tail}"
    assert resolve_prep_folder(stored, root) == stored


@pytest.mark.parametrize("name", ["_applied", "_rejected", "_waitlisted", ".hidden"])
def test_top_level_stage_or_hidden_dir_never_remaps(root: Path, name: str) -> None:
    (root / name).mkdir(exist_ok=True)
    stored = f"/app/state/companies/{name}"
    assert resolve_prep_folder(stored, root) == stored


def test_symlink_out_of_root_not_followed(tmp_path: Path, root: Path) -> None:
    outside = tmp_path / "outside"
    (outside / "victim").mkdir(parents=True)
    (root / "lnk").symlink_to(outside, target_is_directory=True)
    stored = "/app/state/companies/lnk/victim"
    assert resolve_prep_folder(stored, root) == stored


def test_job_folder_under_stage_dir_still_resolves(root: Path) -> None:
    (root / "_applied" / "Acme_Job_2026-01-01_120000").mkdir(parents=True)
    stored = "/app/state/companies/_applied/Acme_Job_2026-01-01_120000"
    assert resolve_prep_folder(stored, root) == str(root / "_applied" / "Acme_Job_2026-01-01_120000")


def test_symlink_inside_root_not_followed(root: Path) -> None:
    """A link below the root must not let a remap reach another folder (scoped review)."""
    (root / "_applied" / "X").mkdir(parents=True)
    (root / "LinkApplied").symlink_to(root / "_applied", target_is_directory=True)
    stored = "/app/state/companies/LinkApplied/X"
    assert resolve_prep_folder(stored, root) == stored


def test_nested_stage_dir_never_remaps(root: Path) -> None:
    (root / "_applied" / "_rejected").mkdir(parents=True)
    stored = "/app/state/companies/_applied/_rejected"
    assert resolve_prep_folder(stored, root) == stored


def test_nul_byte_returns_unchanged(root: Path) -> None:
    stored = "/app/state/companies/bad\x00name"
    assert resolve_prep_folder(stored, root) == stored


def test_symlinked_root_still_resolves(tmp_path: Path) -> None:
    real = tmp_path / "real_companies"
    (real / "Acme_Job_2026-01-01_120000").mkdir(parents=True)
    link_root = tmp_path / "companies_link"
    link_root.symlink_to(real, target_is_directory=True)
    stored = "/app/state/companies/Acme_Job_2026-01-01_120000"
    assert resolve_prep_folder(stored, link_root) == str(link_root / "Acme_Job_2026-01-01_120000")


@pytest.mark.parametrize("sub", ["", "_applied/"])
def test_job_folder_named_with_leading_symbol_still_resolves(root: Path, sub: str) -> None:
    """A company like "@Home" gives "_Home_..." — still one job's folder, so it remaps."""
    (root / f"{sub}_Home_Job_2026-01-01_120000").mkdir(parents=True)
    stored = f"/app/state/companies/{sub}_Home_Job_2026-01-01_120000"
    assert resolve_prep_folder(stored, root) == str(root / f"{sub}_Home_Job_2026-01-01_120000")
