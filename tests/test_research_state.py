"""``findajob.prep.briefing.research_state``: research there, not there, or cannot tell (#1585).

Errors are faked for one path at a time instead of with ``chmod``, which does nothing for root.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from findajob.prep import briefing
from findajob.prep.briefing import HOLDING_FOLDERS, find_briefing, research_state

JOB = "Acme_PM_2026-01-01_100000"
TITLED = "Candidate Briefing - Acme - 20260101-000000.md"
NEWER = "Candidate Briefing - Acme - 20260102-000000.md"


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    r = tmp_path / "companies"
    r.mkdir()
    return r


@pytest.fixture()
def folder(root: Path) -> Path:
    f = root / JOB
    f.mkdir()
    return f


def _write(path: Path, data: str | bytes, mtime: float = 100) -> Path:
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    os.utime(path, (mtime, mtime))
    return path


def _refuse(
    monkeypatch: pytest.MonkeyPatch,
    target: Any,
    name: str,
    path: Path,
    error: type[OSError] = PermissionError,
) -> None:
    """Make ``target.name`` raise ``error`` for ``path`` only."""
    real: Callable[..., Any] = getattr(target, name, open)

    def fake(asked: Any, *args: Any, **kwargs: Any) -> Any:
        # pytest's own cleanup of the temporary folder asks by file descriptor
        if not isinstance(asked, int) and os.fspath(asked) == str(path):
            raise error(str(path))
        return real(asked, *args, **kwargs)

    monkeypatch.setattr(target, name, fake, raising=False)


# Each row: the files in the job's folder as (name, content, mtime), the answer, and the file
# that ``find_briefing`` picks.
@pytest.mark.parametrize(
    ("files", "expected", "picked"),
    [
        pytest.param([], "missing", None, id="empty-folder"),
        pytest.param([("Candidate Briefing - Acme.docx", "word", 100)], "missing", None, id="word-file-only"),
        pytest.param([("Candidate Resume - Acme.md", "resume", 100)], "missing", None, id="other-documents"),
        pytest.param([(TITLED, "research", 100)], "ready", TITLED, id="title-cased"),
        pytest.param([("briefing.md", "research", 100)], "ready", "briefing.md", id="bare"),
        pytest.param([(TITLED, "old", 100), (NEWER, "new", 200)], "ready", NEWER, id="newest-wins"),
        pytest.param([(TITLED, "old", 100), (NEWER, "", 200)], "unknown", NEWER, id="empty-newer-older-has-text"),
        pytest.param([(TITLED, "", 100), ("briefing.md", "copy", 100)], "unknown", TITLED, id="empty-bare-has-text"),
        pytest.param([(TITLED, "text", 100), (NEWER, " \n", 200)], "unknown", NEWER, id="blank-newer"),
        pytest.param([(TITLED, "", 100)], "missing", TITLED, id="only-an-empty-one"),
        pytest.param([(TITLED, " \n", 100)], "missing", TITLED, id="only-a-blank-one"),
        pytest.param([(TITLED, "", 100), ("briefing.md", "", 100)], "missing", TITLED, id="all-empty"),
        pytest.param([(TITLED, b"\xff\xfe\xff", 100)], "unknown", TITLED, id="not-utf-8"),
    ],
)
def test_each_folder_state(
    root: Path, folder: Path, files: list[tuple[str, str | bytes, int]], expected: str, picked: str | None
) -> None:
    for name, data, mtime in files:
        _write(folder / name, data, mtime)
    assert research_state(str(folder), root) == expected
    assert find_briefing(folder) == (folder / picked if picked else None)


@pytest.mark.parametrize("stored", [None, ""])
def test_no_stored_path_is_missing(root: Path, stored: str | None) -> None:
    assert research_state(stored, root) == "missing"


def test_a_gone_folder_is_missing(root: Path) -> None:
    # No holding folder exists yet, which is fine.
    assert research_state(str(root / JOB), root) == "missing"
    for holding in HOLDING_FOLDERS:
        (root / holding).mkdir(exist_ok=True)
    assert research_state(str(root / JOB), root) == "missing"


def test_a_briefing_that_cannot_be_opened_is_unknown(root: Path, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write(folder / TITLED, "research")
    _refuse(monkeypatch, briefing, "open", path)
    assert research_state(str(folder), root) == "unknown"


def test_a_briefing_that_cannot_be_examined_is_unknown(root: Path, folder: Path) -> None:
    (folder / TITLED).symlink_to(folder / TITLED)  # a link to itself
    assert research_state(str(folder), root) == "unknown"


def test_an_unlistable_folder_is_unknown(root: Path, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(folder / TITLED, "research")
    _refuse(monkeypatch, os, "scandir", folder)
    assert research_state(str(folder), root) == "unknown"


def test_a_file_in_place_of_the_folder_is_unknown(root: Path) -> None:
    _write(root / JOB, "not a folder")
    assert research_state(str(root / JOB), root) == "unknown"


def test_a_path_with_a_nul_byte_is_unknown(root: Path) -> None:
    assert research_state(str(root / "Acme\0PM"), root) == "unknown"


@pytest.mark.parametrize("holding", ["", *HOLDING_FOLDERS])
def test_a_folder_found_elsewhere_is_unknown(root: Path, holding: str) -> None:
    (root / holding / JOB).mkdir(parents=True)
    stored = root / "_applied" / JOB if holding != "_applied" else root / JOB
    assert research_state(str(stored), root) == "unknown"


def test_a_folder_moved_back_during_the_search_is_unknown(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The move lands after the top level was listed and before ``_applied`` is."""
    (root / "_applied" / JOB).mkdir(parents=True)
    real = os.listdir

    def fake(path: Any) -> list[str]:
        if os.fspath(path) == str(root / "_applied") and (root / "_applied" / JOB).exists():
            (root / "_applied" / JOB).rename(root / JOB)
        return real(path)

    monkeypatch.setattr(os, "listdir", fake)
    assert research_state(str(root / "_rejected" / JOB), root) == "unknown"


@pytest.mark.parametrize("holding", HOLDING_FOLDERS)
def test_an_unreadable_holding_folder_is_unknown(root: Path, holding: str, monkeypatch: pytest.MonkeyPatch) -> None:
    (root / holding).mkdir(parents=True)
    _refuse(monkeypatch, os, "listdir", root / holding)
    assert research_state(str(root / JOB), root) == "unknown"


def test_a_missing_companies_folder_is_unknown(tmp_path: Path) -> None:
    gone = tmp_path / "companies"
    assert research_state(str(gone / JOB), gone) == "unknown"


def test_an_unreadable_companies_folder_is_unknown(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _refuse(monkeypatch, os, "listdir", root)
    assert research_state(str(root / JOB), root) == "unknown"


@pytest.mark.parametrize("holding", ["", "_applied"])
def test_a_moved_layout_still_resolves(root: Path, holding: str) -> None:
    """A stored path with an old prefix, as a restore into another layout leaves it."""
    old = os.path.join("/old/state/companies", holding, JOB)
    assert research_state(old, root) == "missing"
    (root / holding / JOB).mkdir(parents=True)
    assert research_state(old, root) == "missing"
    _write(root / holding / JOB / TITLED, "research")
    assert research_state(old, root) == "ready"
