"""Word files are made without images or raw formatting; job-page text runs in pandoc's safe mode."""

from __future__ import annotations

import contextlib
import json
import re
import struct
import subprocess
import zipfile
import zlib
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from findajob import audit, fetchers
from findajob.interview import orchestrator
from findajob.markdown_lists import normalize_llm_markdown
from findajob.paths import BASE, PANDOC
from findajob.prep import docx_render
from findajob.prep.docx_render import TEXT_ONLY_FILTER, render_md_to_docx

needs_pandoc = pytest.mark.skipif(not Path(PANDOC).exists(), reason="pandoc is not installed")


def _png() -> bytes:
    """A valid 1x1 PNG."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
        + chunk(b"IEND", b"")
    )


def _members(docx: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(docx) as z:
        return {name: z.read(name) for name in z.namelist()}


def _has_media(docx: Path) -> bool:
    return any(name.startswith("word/media/") for name in _members(docx))


def _all_xml(docx: Path) -> str:
    return "".join(data.decode("utf-8", "replace") for name, data in _members(docx).items() if name.endswith(".xml"))


# ── The two callers ──────────────────────────────────────────────────────


def _prep_docx(folder: Path, markdown: str) -> Path:
    md = folder / "doc.md"
    md.write_text(markdown, encoding="utf-8")
    docx = folder / "doc.docx"
    render_md_to_docx(md, docx)
    return docx


def _interview_docx(folder: Path, markdown: str, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run the interview flow with the model and notifications faked; pandoc is whatever is in place."""
    candidate = folder / "candidate.md"
    candidate.write_text("candidate", encoding="utf-8")
    monkeypatch.setattr(audit, "LOG_PATH", str(folder / "events.jsonl"))
    monkeypatch.setattr(orchestrator, "PROFILE_PATH", str(candidate))
    monkeypatch.setattr(orchestrator, "MASTER_RESUME_PATH", str(candidate))
    # The flow stops before pandoc when the model's answer is under 500 characters.
    output = markdown + "\n\n" + "Plain filler sentence. " * 40
    with (
        patch.object(orchestrator, "read_briefing", return_value="briefing"),
        patch.object(orchestrator, "run_role", return_value=output),
        patch.object(orchestrator, "read_file_prefix", return_value="Tester"),
        patch.object(orchestrator, "ntfy_send"),
        patch.object(orchestrator, "_generate_study_materials"),
    ):
        orchestrator._generate(str(folder), "Acme", "Ops", "jid", "description")
    found = list(folder.glob("*Interview Prep*.docx"))
    return found[0] if found else folder / "missing.docx"


@pytest.fixture(params=["prep", "interview"])
def make_docx(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def _make(markdown: str) -> Path:
        if request.param == "prep":
            return _prep_docx(tmp_path, markdown)
        return _interview_docx(tmp_path, markdown, monkeypatch)

    return _make


# ── Command shape (no pandoc needed) ─────────────────────────────────────


def _lua_filters(cmd: list[str]) -> list[str]:
    return [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--lua-filter"]


def test_filter_file_ships_inside_the_package() -> None:
    assert TEXT_ONLY_FILTER.is_file()
    assert TEXT_ONLY_FILTER.parent == Path(docx_render.__file__).parent


def _record_pandoc(monkeypatch: pytest.MonkeyPatch, fail_step: str | None = None) -> list[tuple[list[str], dict]]:
    """Record each pandoc call. ``fail_step`` ("json" or "docx") makes that step fail."""
    calls: list[tuple[list[str], dict]] = []
    real_run = subprocess.run

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if fail_step == ("docx" if "-o" in cmd else "json"):
            raise subprocess.CalledProcessError(9, cmd, stderr=b"pandoc said no")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    return calls


@pytest.mark.parametrize("flow", ["prep", "interview"])
def test_word_files_are_made_in_two_steps(flow: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with patch("subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess([], 0, stdout=b'{"blocks": []}')
        if flow == "prep":
            _prep_docx(tmp_path, "# Hello\n")
        else:
            _interview_docx(tmp_path, "# Hello", monkeypatch)
    first, second = run.call_args_list
    read_cmd, write_cmd = first.args[0], second.args[0]
    assert read_cmd[read_cmd.index("-t") + 1] == "json"
    assert "-o" not in read_cmd
    assert _lua_filters(read_cmd) == [str(TEXT_ONLY_FILTER)]
    assert "--sandbox" in read_cmd
    assert write_cmd[write_cmd.index("-f") + 1] == "json"
    assert write_cmd[-2] == "-o" and write_cmd[-1].endswith(".docx")
    assert _lua_filters(write_cmd) == [f"{BASE}/config/strip-bookmarks.lua"]
    assert "--sandbox" not in write_cmd
    assert second.kwargs["input"] == b'{"blocks": []}'
    assert "--resource-path" not in read_cmd + write_cmd


@pytest.mark.parametrize("source", ["fetched", "greenhouse_json", "ashby_json", "lever_json"])
def test_job_page_conversion_runs_in_safe_mode(source: str, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="Converted posting text.", stderr="")

    monkeypatch.setattr(fetchers.subprocess, "run", fake_run)
    html = "<p>A description that is comfortably longer than thirty characters.</p>"
    if source == "fetched":

        class Response:
            headers: dict[str, str] = {}
            is_redirect = False
            encoding = "utf-8"

            def close(self) -> None:
                pass

        monkeypatch.setattr(fetchers, "is_fetchable_url", lambda url: True)
        monkeypatch.setattr(fetchers, "public_addresses", lambda url: ["192.0.2.1"])
        monkeypatch.setattr(fetchers, "_get_first_reachable", lambda url, addresses: Response())
        monkeypatch.setattr(fetchers, "_capped_chunks", lambda resp: [html.encode()])
        fetchers.fetch_jd_http("https://example.com/job")
    else:
        fetchers.fetch_jd({"source": source, "description": html})

    assert seen == [[PANDOC, "--sandbox", "-f", "html", "-t", "plain"]]


# ── Real pandoc ──────────────────────────────────────────────────────────


@needs_pandoc
def test_image_becomes_its_caption_in_the_word_file(make_docx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "pic.png").write_bytes(_png())
    monkeypatch.chdir(tmp_path)

    docx = make_docx("Before.\n\n![Caption words here](pic.png)\n\nAfter.")

    assert not _has_media(docx)
    assert _members(docx)["word/document.xml"].decode().count("Caption words here") == 1


@needs_pandoc
def test_raw_word_markup_is_dropped(make_docx) -> None:
    markdown = (
        "Kept text `<w:r><w:t>RAWINLINE</w:t></w:r>`{=openxml} here.\n\n"
        "```{=openxml}\n<w:p><w:r><w:t>RAWBLOCK</w:t></w:r></w:p>\n```\n\n"
        "A note.[^n]\n\n[^n]: Foot `<w:r><w:t>RAWNOTE</w:t></w:r>`{=openxml} text.\n"
    )
    xml = _all_xml(make_docx(markdown))

    assert "Kept text" in xml
    for word in ("RAWINLINE", "RAWBLOCK", "RAWNOTE"):
        assert word not in xml


EVERYWHERE = """---
title: "Title ![metaimg](m.png) `<a/>`{=openxml}"
abstract: |
  Abstract ![absimg](a.png)

  ```{=openxml}
  <w:p/>
  ```
nocite: "[@a, see ![nociteimg](nc.png)]"
t: "Key ![keyimg](k.png)"
---

# Heading ![headimg](h.png) <span>raw</span>

![standalone](s.png)

![figure caption](f.png){alt="alt words"}

[link ![linkimg](l.png) text](https://example.com/)

![outer ![inner](i.png) `<b/>`{=openxml} words](o.png)

| cell |
|------|
| ![cellimg](c.png) `<c/>`{=openxml} |

  : Table words ![tableimg](t.png)

Cited [see ![prefiximg](cp.png) @doe, p. 3 ![suffiximg](cs.png)].

Term ![termimg](dt.png)
:   Meaning ![meaningimg](dd.png)

| Line ![lineimg](lb.png)

> Quote ^[Inline note ![inlinenoteimg](in.png)] ~~struck ![struckimg](st.png)~~

A note.[^n]

[^n]: Note ![noteimg](n.png) <em>raw</em>

<div>

raw html block

</div>
"""


def _node_types(node: object) -> Iterator[str]:
    if isinstance(node, dict):
        if isinstance(node.get("t"), str):
            yield node["t"]
        for value in node.values():
            yield from _node_types(value)
    elif isinstance(node, list):
        for item in node:
            yield from _node_types(item)


@needs_pandoc
def test_filter_covers_every_place_images_and_raw_content_occur() -> None:
    def tree(*extra: str) -> object:
        out = subprocess.run([PANDOC, "-t", "json", *extra], input=EVERYWHERE, capture_output=True, text=True)
        assert out.returncode == 0, out.stderr
        return json.loads(out.stdout)

    wanted = {"Image", "RawInline", "RawBlock"}
    assert wanted <= set(_node_types(tree()))

    filtered = tree("--lua-filter", str(TEXT_ONLY_FILTER))

    assert not (wanted | {"Figure"}) & set(_node_types(filtered))
    words = json.dumps(filtered)
    captions = re.findall(r"!\[(\w+img)\]", EVERYWHERE)
    assert len(captions) == 16
    for caption in [*captions, "standalone", "inner"]:
        assert caption in words, caption


@needs_pandoc
def test_standalone_image_caption_appears_once(tmp_path: Path) -> None:
    xml = _all_xml(_prep_docx(tmp_path, '![Onlyonce](x.png)\n\n![Figcaption](y.png){alt="Alttext"}\n'))
    assert xml.count("Onlyonce") == 1
    assert xml.count("Figcaption") == 1


@needs_pandoc
def test_bookmark_and_centered_styling_still_apply(make_docx) -> None:
    inline = ":::centered\nMiddle line ![pic caption](p.png)\n:::"
    standalone = "::: centered\n![solo](q.png)\n:::"
    docx = make_docx(f"# A Heading\n\n{inline}\n\n{standalone}\n")
    body = _members(docx)["word/document.xml"].decode()
    assert "w:bookmarkStart" not in body
    assert body.count('w:pStyle w:val="Centered"') == 2


@needs_pandoc
def test_missing_filter_means_no_word_file(
    make_docx, request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(docx_render, "TEXT_ONLY_FILTER", tmp_path / "gone.lua")
    calls = _record_pandoc(monkeypatch)
    if "prep" in request.node.name:
        with pytest.raises(subprocess.CalledProcessError):
            make_docx("# Hello\n")
    else:
        assert not make_docx("# Hello").exists()
    assert len(calls) == 1
    assert not list(tmp_path.glob("*.docx"))


@needs_pandoc
def test_word_step_gets_no_images_or_raw_content(make_docx, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _record_pandoc(monkeypatch)

    assert make_docx(EVERYWHERE).exists()

    assert len(calls) == 2
    document = json.loads(calls[1][1]["input"])
    assert not {"Image", "RawInline", "RawBlock"} & set(_node_types(document))


@pytest.mark.parametrize("kind", ["Image", "RawInline", "RawBlock", "Str"])
def test_word_step_needs_text_only_output(kind: str, tmp_path: Path) -> None:
    # "t" is also a legal front matter key, whose value is not a node type.
    document = {"meta": {"t": {"t": "MetaMap", "c": {"t": {"t": "MetaList", "c": []}}}}, "blocks": [[{"t": kind}]]}
    with patch("subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps(document).encode())
        if kind == "Str":
            docx_render.markdown_to_docx(b"x", tmp_path / "doc.docx")
        else:
            with pytest.raises(subprocess.CalledProcessError):
                docx_render.markdown_to_docx(b"x", tmp_path / "doc.docx")
    assert run.call_count == (2 if kind == "Str" else 1)


@needs_pandoc
@pytest.mark.parametrize("markdown", ["![Caption](x.png)", "`x`{=openxml}", "```{=openxml}\nx\n```"])
def test_word_step_runs_only_on_text(markdown: str, make_docx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "empty.lua"
    empty.write_text("")
    monkeypatch.setattr(docx_render, "TEXT_ONLY_FILTER", empty)
    calls = _record_pandoc(monkeypatch)
    with contextlib.suppress(subprocess.CalledProcessError):  # prep raises, the interview flow carries on
        make_docx(markdown)
    assert len(calls) == 1
    assert not list(tmp_path.glob("*.docx"))


def test_first_step_failure_leaves_an_existing_word_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    docx = tmp_path / "doc.docx"
    docx.write_bytes(b"earlier file")
    calls = _record_pandoc(monkeypatch, fail_step="json")

    with pytest.raises(subprocess.CalledProcessError):
        _prep_docx(tmp_path, "# Hello\n")

    assert len(calls) == 1
    assert docx.read_bytes() == b"earlier file"


@needs_pandoc
def test_word_step_failure_raises_for_prep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _record_pandoc(monkeypatch)
    monkeypatch.setattr(docx_render, "BASE", str(tmp_path / "gone"))

    with pytest.raises(subprocess.CalledProcessError) as raised:
        _prep_docx(tmp_path, "# Hello\n")

    assert len(calls) == 2
    assert "-o" in raised.value.cmd
    assert raised.value.stderr


@pytest.mark.parametrize("step", ["json", "docx"])
def test_interview_flow_carries_on_after_a_failed_step(
    step: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    if step == "docx" and not Path(PANDOC).exists():
        pytest.skip("pandoc is not installed")
    _record_pandoc(monkeypatch, fail_step=step)

    assert not _interview_docx(tmp_path, "# Hello", monkeypatch).exists()

    captured = capsys.readouterr()
    assert "INTERVIEW_PREP_COMPLETE:" in captured.out
    assert "pandoc said no" in captured.err
    events = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    names = [event["event"] for event in events]
    assert "interview_prep_complete" in names
    failed = events[names.index("interview_docx_failed")]
    assert (failed["job_id"], failed["company"], failed["title"], failed["returncode"]) == ("jid", "Acme", "Ops", 9)
    assert "pandoc said no" not in json.dumps(events)


def test_interview_passes_the_notes_as_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with patch("subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess([], 0, stdout=b"{}")
        _interview_docx(tmp_path, "- a\n  - b", monkeypatch)
    assert run.call_args_list[0].kwargs["input"].startswith(b"- a\n  - b\n\n")


def test_missing_pandoc_still_stops_the_interview_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docx_render, "PANDOC", str(tmp_path / "no-pandoc"))
    with pytest.raises(FileNotFoundError):
        _interview_docx(tmp_path, "# Hello", monkeypatch)


RESUME = """# Candidate Name

:::centered
City | name@example.com
:::

## Experience

**Role**, Company (2020 - 2024)

- Led a team
  - Nested point
- Cut lead time by 30% -- "on schedule"

| Skill | Years |
|:------|------:|
| Planning | 8 |

[Profile](https://example.com/me)
"""
COVER = "Dear team,\n\nI would like to apply.[^1]\n\n1. One\n2. Two\n\n[^1]: A note.\n\nRegards,\\\nName\n"
BRIEFING = "---\ntitle: Briefing\ndate: today\n---\n\n# Company Briefing\n\n## Overview\n\n> A quote.\n\n- *em*\n"


@needs_pandoc
@pytest.mark.parametrize(("markdown", "frontmatter"), [(RESUME, False), (COVER, False), (BRIEFING, True)])
def test_two_steps_give_the_same_document_as_one(markdown: str, frontmatter: bool, tmp_path: Path) -> None:
    text = normalize_llm_markdown(markdown).encode()
    one = tmp_path / "one.docx"
    source = ["-f", "markdown-yaml_metadata_block"] if frontmatter else []
    styling = ["--lua-filter", f"{BASE}/config/strip-bookmarks.lua", "--reference-doc", f"{BASE}/config/reference.docx"]
    subprocess.run([PANDOC, *source, *styling, "-o", str(one)], input=text, check=True, capture_output=True)
    md = tmp_path / "two.md"
    md.write_text(markdown, encoding="utf-8")
    two = tmp_path / "two.docx"

    render_md_to_docx(md, two, has_yaml_frontmatter=frontmatter)

    for part in ("word/document.xml", "word/footnotes.xml"):
        assert _members(two)[part] == _members(one)[part], part
