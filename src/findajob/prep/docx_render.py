"""Pandoc wrapper for rendering prep markdown into the reference-doc-themed .docx.

Extracted from `findajob.prep.orchestrator` in #210. The same render pipeline
drives both the prep flow (briefing, resume, cover) and the in-browser
edit-and-save flow under `/materials/{fp}/files/{name}` — keeping the pandoc
invocation in one place avoids drift between the two callers.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from findajob.markdown_lists import normalize_llm_markdown
from findajob.paths import BASE, PANDOC


def render_md_to_docx(
    md_path: str | Path,
    docx_path: str | Path,
    *,
    has_yaml_frontmatter: bool = False,
) -> None:
    """Render a markdown file to .docx using the prep reference theme.

    Args:
        md_path: Source markdown file path.
        docx_path: Destination .docx; overwritten if present.
        has_yaml_frontmatter: When True, pass ``-f markdown-yaml_metadata_block``
            so pandoc parses YAML frontmatter and omits it from the body
            (used for briefings).

    Raises:
        subprocess.CalledProcessError: pandoc returned non-zero.
    """
    md_path = Path(md_path)
    # LLM-written lists nest with 2 or 3 spaces; normalize them so pandoc nests
    # them the same way the web view does (#1494), and a one-line centered
    # block becomes a fenced div pandoc reads (#1500). The file on disk is unchanged.
    text = normalize_llm_markdown(md_path.read_text(encoding="utf-8", errors="replace"))
    cmd: list[str] = [PANDOC]
    if has_yaml_frontmatter:
        cmd += ["-f", "markdown-yaml_metadata_block"]
    cmd += [
        "--resource-path",
        str(md_path.parent),
        "--lua-filter",
        f"{BASE}/config/strip-bookmarks.lua",
        "--reference-doc",
        f"{BASE}/config/reference.docx",
        "-o",
        str(docx_path),
    ]
    subprocess.run(
        cmd,
        input=text.encode("utf-8"),
        check=True,
        capture_output=True,
    )
