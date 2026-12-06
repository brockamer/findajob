"""Every relative link in tracked Markdown points at a file that exists (#1156).

Docs move and get deleted; a link to the old path keeps rendering as a link and
fails only when someone clicks it. This walks every tracked ``*.md`` file and
checks that each relative target exists on disk:

- inline links and images, ``[text](path)`` and ``![alt](path)``;
- reference definitions, ``[label]: path``;
- HTML ``<a href="path">`` and ``<img src="path">``.

URLs with a scheme (``https:``, ``mailto:``) and same-page anchors (``#heading``)
are skipped, and a ``#fragment`` on a file link is ignored: only the file is
checked, because heading slugs are renderer-specific. Text inside fenced code
blocks (at any indentation, so a fence inside a list item counts) and inside
inline code spans is not a link and is skipped, so a plan may quote a snippet
written for another file. Footnote definitions (``[^1]: text``) are not links.
A ``%20``-style escape in a path is decoded before the file is looked up.

A path starting with ``/`` resolves from the repository root; any other path
resolves from the linking file's directory, as GitHub renders it.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from urllib.parse import unquote

import pytest

_REPO = Path(__file__).parents[1]

_INLINE = re.compile(r"\]\(\s*(?:<([^>]+)>|([^)\s]+))(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?\s*\)")
_REFERENCE = re.compile(r"^\s{0,3}\[(?!\^)[^\]]+\]:\s*<?(\S+?)>?(?:\s|$)")
_HTML = re.compile(r"<(?:a|img)\b[^>]*?\b(?:href|src)\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE)
_FENCE = re.compile(r"^\s*(`{3,}(?!.*`)|~{3,})(.*)$")
_CODE_SPAN = re.compile(r"(`+).*?\1")


def _link_lines(text: str) -> list[tuple[int, str]]:
    """Return ``(line_number, line)`` for lines outside fenced code, code spans removed."""
    out: list[tuple[int, str]] = []
    fence: str | None = None
    for number, line in enumerate(text.splitlines(), start=1):
        match = _FENCE.match(line)
        if fence is None:
            if match:
                fence = match.group(1)
                continue
            out.append((number, _CODE_SPAN.sub("", line)))
        elif (
            match and match.group(1)[0] == fence[0] and len(match.group(1)) >= len(fence) and not match.group(2).strip()
        ):
            fence = None
    return out


def broken_links(root: Path, files: list[str]) -> list[str]:
    """Return ``"<file>:<line>: <target>"`` for each relative link whose file is missing."""
    broken: list[str] = []
    for name in files:
        source = root / name
        for number, line in _link_lines(source.read_text(encoding="utf-8")):
            targets = [m.group(1) or m.group(2) for m in _INLINE.finditer(line)]
            targets += [m.group(1) for m in _HTML.finditer(line)]
            reference = _REFERENCE.match(line)
            if reference:
                targets.append(reference.group(1))
            for target in targets:
                if _SCHEME.match(target) or target.startswith("#"):
                    continue
                path = unquote(target.split("#", 1)[0].split("?", 1)[0])
                if not path:
                    continue
                resolved = root / path.lstrip("/") if path.startswith("/") else source.parent / path
                if not resolved.exists():
                    broken.append(f"{name}:{number}: {target}")
    return broken


def _tracked_markdown(root: Path) -> list[str]:
    result = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z", "*.md"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [name for name in result.stdout.split("\0") if name]


def test_tracked_markdown_has_no_broken_relative_links() -> None:
    files = _tracked_markdown(_REPO)
    assert files, "git ls-files found no Markdown; the check would pass vacuously"
    broken = broken_links(_REPO, files)
    assert not broken, "Broken relative links:\n" + "\n".join(broken)


@pytest.fixture
def docs(tmp_path: Path) -> Path:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "real.md").write_text("# Real\n", encoding="utf-8")
    (tmp_path / "img.png").write_bytes(b"")
    return tmp_path


def _check(root: Path, body: str) -> list[str]:
    (root / "docs" / "page.md").write_text(body, encoding="utf-8")
    return broken_links(root, ["docs/page.md"])


def test_finds_each_kind_of_broken_link(docs: Path) -> None:
    body = (
        "[a](gone.md)\n"
        "![b](../missing.png)\n"
        "[c]: ./also-gone.md\n"
        '<a href="nope.md">d</a> <img src="/no.png">\n'
        "[e](real.md#any-anchor) [f](../img.png) [g](/docs/real.md)\n"
        "[![badge](../img.png)](outer-gone.md) [h](t1.md 'title') [i](t2.md (title))\n"
        "[j](<spaced gone.md>) [k](real%2Emd)\n"
        "```inline``` [l](after-span.md)\n"
    )
    assert _check(docs, body) == [
        "docs/page.md:1: gone.md",
        "docs/page.md:2: ../missing.png",
        "docs/page.md:3: ./also-gone.md",
        "docs/page.md:4: nope.md",
        "docs/page.md:4: /no.png",
        "docs/page.md:6: outer-gone.md",
        "docs/page.md:6: t1.md",
        "docs/page.md:6: t2.md",
        "docs/page.md:7: spaced gone.md",
        "docs/page.md:8: after-span.md",
    ]


def test_skips_urls_anchors_and_code(docs: Path) -> None:
    body = (
        "[x](https://example.com/gone.md) [y](mailto:a@example.com) [z](#heading)\n"
        "`[span](gone.md)`\n"
        "- item\n"
        "  ```markdown\n"
        "  [fenced](gone.md)\n"
        "  ```\n"
        "~~~\n"
        "[tilde](gone.md)\n"
        "~~~\n"
        "[^1]: a footnote, not a link\n"
        "```\n"
        "```python\n"
        "[still fenced](gone.md)\n"
        "```\n"
    )
    assert _check(docs, body) == []
