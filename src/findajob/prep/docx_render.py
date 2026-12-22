"""Pandoc wrapper for rendering prep markdown into the reference-doc-themed .docx.

Extracted from `findajob.prep.orchestrator` in #210. The same render pipeline
drives both the prep flow (briefing, resume, cover) and the in-browser
edit-and-save flow under `/materials/{fp}/files/{name}` — keeping the pandoc
invocation in one place avoids drift between the two callers.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from findajob.markdown_lists import normalize_llm_markdown
from findajob.paths import BASE, PANDOC

# Turns images into their caption text and drops raw formatting. Runs before the Word step.
TEXT_ONLY_FILTER = Path(__file__).with_name("text_only.lua")
_NOT_TEXT = ("Image", "RawInline", "RawBlock")


def _is_text_only(document: bytes) -> bool:
    """True when pandoc's JSON holds no image and no raw formatting."""
    pending = [json.loads(document)]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            if node.get("t") in _NOT_TEXT:
                return False
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)
    return True


def markdown_to_docx(markdown: bytes, docx_path: str | Path, *, has_yaml_frontmatter: bool = False) -> None:
    """Turn UTF-8 Markdown into a .docx in two steps.

    ``text_only.lua`` runs in the first step, before the Word step, which gets
    only the first step's output.

    Raises:
        subprocess.CalledProcessError: either step returned non-zero, or the
            first step's output is not text only. When the first step is at
            fault, the second never runs and ``docx_path`` is untouched.
    """
    read_cmd: list[str] = [PANDOC]
    if has_yaml_frontmatter:
        read_cmd += ["-f", "markdown-yaml_metadata_block"]
    read_cmd += ["--sandbox", "-t", "json", "--lua-filter", str(TEXT_ONLY_FILTER)]
    document = subprocess.run(read_cmd, input=markdown, check=True, capture_output=True).stdout
    if not _is_text_only(document):
        raise subprocess.CalledProcessError(1, read_cmd, stderr=b"the document is not text only")
    write_cmd = [
        PANDOC,
        "-f",
        "json",
        "--lua-filter",
        f"{BASE}/config/strip-bookmarks.lua",
        "--reference-doc",
        f"{BASE}/config/reference.docx",
        "-o",
        str(docx_path),
    ]
    subprocess.run(write_cmd, input=document, check=True, capture_output=True)


def render_md_to_docx(
    md_path: str | Path,
    docx_path: str | Path,
    *,
    has_yaml_frontmatter: bool = False,
) -> None:
    """Render a markdown file to .docx using the prep reference theme.

    The .docx has no images (each becomes its caption text) and no raw
    formatting from the Markdown; see ``text_only.lua``.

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
    markdown_to_docx(text.encode("utf-8"), docx_path, has_yaml_frontmatter=has_yaml_frontmatter)
