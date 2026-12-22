"""Guard for #1169: no model id lives in ``src/``.

A role's model is chosen by its role file's frontmatter, the operator's
override file or ``config/model_pricing.yaml`` (direct models), never by a
string in code. This test scans every tracked text file under ``src/`` for
vendor-prefixed ids and for the common bare model-family names, and fails
with ``path:line`` for each hit.

The scan covers ``src/`` only, so the test file itself may name vendors.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"

# Every extension present under src/ today. A new extension fails
# test_every_tracked_extension_is_scanned until it is added here (or the
# file is judged not to be text), so nothing is skipped silently.
SCANNED_EXTENSIONS = frozenset({"py", "html", "js", "css", "md", "sql", "svg", "lua"})

# Third-party code is not ours to edit and may mention anything.
EXCLUDED_DIR_PARTS = ("src/findajob/web/static/vendor/",)

MODEL_ID = re.compile(
    r"(anthropic|openai|google|deepseek|perplexity|meta-llama|mistralai|x-ai|qwen)/[a-z0-9]"
    r"|gemini-\d"
    r"|claude-(opus|sonnet|haiku)-\d"
    r"|sonar-[a-z]"
)


def _tracked_src_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "src"],
        cwd=REPO,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    files = []
    for rel in out.splitlines():
        if any(part in rel for part in EXCLUDED_DIR_PARTS):
            continue
        if ".egg-info/" in rel:
            continue
        files.append(rel)
    return files


def scan_text(text: str) -> list[int]:
    """Line numbers (1-based) of every line holding a model id."""
    return [n for n, line in enumerate(text.splitlines(), start=1) if MODEL_ID.search(line)]


def scan_files(root: Path, rels: list[str]) -> list[str]:
    hits = []
    for rel in rels:
        if rel.rsplit(".", 1)[-1] not in SCANNED_EXTENSIONS:
            continue
        text = (root / rel).read_text(encoding="utf-8")
        hits.extend(f"{rel}:{n}" for n in scan_text(text))
    return hits


def test_every_tracked_extension_is_scanned() -> None:
    files = _tracked_src_files()
    assert files, "git ls-files src returned nothing"
    unscanned = sorted({rel.rsplit(".", 1)[-1] for rel in files if "." in Path(rel).name} - SCANNED_EXTENSIONS)
    assert not unscanned, f"src/ holds files with extensions the guard skips: {unscanned}"


def test_no_model_id_in_src() -> None:
    hits = scan_files(REPO, _tracked_src_files())
    assert not hits, "model id found in src/ (move it to config):\n" + "\n".join(hits)


@pytest.mark.parametrize("vendor", ["anthropic", "openai", "google", "x-ai", "qwen"])
def test_scanner_flags_a_vendor_prefixed_id(tmp_path: Path, vendor: str) -> None:
    # The id is built from pieces so this file holds no whole model id.
    fake = vendor + "/" + "some-model-1"
    (tmp_path / "mod.py").write_text(f"X = 1\nMODEL = '{fake}'\n", encoding="utf-8")
    assert scan_files(tmp_path, ["mod.py"]) == ["mod.py:2"]


@pytest.mark.parametrize(
    "fake",
    [
        "gemini" + "-3",
        "claude" + "-sonnet-5",
        "claude" + "-opus-4",
        "sonar" + "-pro",
    ],
)
def test_scanner_flags_a_bare_family_name(tmp_path: Path, fake: str) -> None:
    (tmp_path / "page.html").write_text(f"<p>{fake}</p>\n", encoding="utf-8")
    assert scan_files(tmp_path, ["page.html"]) == ["page.html:1"]


def test_scanner_ignores_unrelated_text_and_unscanned_extensions(tmp_path: Path) -> None:
    (tmp_path / "ok.py").write_text("import google_auth\nx = 'a/b'\n", encoding="utf-8")
    (tmp_path / "skip.bin").write_text("anthropic" + "/x", encoding="utf-8")
    assert scan_files(tmp_path, ["ok.py", "skip.bin"]) == []
