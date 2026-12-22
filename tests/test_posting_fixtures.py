"""#1512: the synthetic posting fixtures stay what they claim to be.

``tests/fixtures/postings/`` holds one stored-text example per source family:

* ``<name>.txt`` is the text findajob stores in ``jobs.raw_jd_text``.
* ``<name>.html`` is the page or API field that text was made from, for the sources that
  go through pandoc (``fetch_jd`` / ``fetch_jd_http``). Those ``.txt`` files are produced
  by the real conversion plus ``strip_jd_boilerplate``; a test regenerates and compares,
  and is skipped when pandoc is absent so CI does not depend on a pandoc version.
* ``<name>.tidy.md`` is a correct clean-up of that text, written by hand, which the guard
  tests (``test_posting_guard.py``) must accept.

Every fixture is synthetic and field-neutral: invented company names and generic cities.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from findajob.classification import JD_MAX_CHARS, strip_jd_boilerplate
from findajob.paths import PANDOC
from tests.plain_copy import _JARGON_RE, plain_copy_problems

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "postings"

# Every fixture, with the source family it stands in for.
NAMES = (
    "greenhouse_json",
    "ashby_json",
    "lever_json",
    "linkedin_api",
    "indeed_inline",
    "fetched_page",
    "hn_whoishiring",
    "manual_paste",
    "html_fallback",
)
# The fixtures whose stored text is the output of ``pandoc -f html -t plain``.
PANDOC_NAMES = ("greenhouse_json", "ashby_json", "lever_json", "fetched_page")

_pandoc_available = Path(PANDOC).exists()


def pandoc_text(html: str) -> str:
    """What ``fetch_jd`` / ``fetch_jd_http`` store for ``html``."""
    plain = subprocess.run(
        [PANDOC, "--sandbox", "-f", "html", "-t", "plain"], input=html, capture_output=True, text=True, timeout=30
    ).stdout
    return strip_jd_boilerplate(plain)[:JD_MAX_CHARS]


def read(name: str, suffix: str) -> str:
    # newline="" keeps the CRLF in manual_paste.txt exactly as stored.
    with (FIXTURE_DIR / f"{name}{suffix}").open(encoding="utf-8", newline="") as fh:
        return fh.read()


def test_every_fixture_has_its_files() -> None:
    for name in NAMES:
        assert (FIXTURE_DIR / f"{name}.txt").is_file(), name
        assert (FIXTURE_DIR / f"{name}.tidy.md").is_file(), name
    for name in PANDOC_NAMES:
        assert (FIXTURE_DIR / f"{name}.html").is_file(), name
    on_disk = {p.name.split(".")[0] for p in FIXTURE_DIR.iterdir()}
    assert on_disk == set(NAMES), "a fixture file has no entry in NAMES"


@pytest.mark.skipif(not _pandoc_available, reason="pandoc is not installed")
@pytest.mark.parametrize("name", PANDOC_NAMES)
def test_pandoc_text_matches_a_fresh_conversion(name: str) -> None:
    assert read(name, ".txt") == pandoc_text(read(name, ".html"))


@pytest.mark.parametrize("name", NAMES)
def test_fixture_fits_the_stored_size_cap(name: str) -> None:
    for suffix in (".txt", ".tidy.md"):
        assert len(read(name, suffix)) <= JD_MAX_CHARS, (name, suffix)


@pytest.mark.parametrize("name", NAMES)
def test_fixture_has_no_jargon_word(name: str) -> None:
    for suffix in (".txt", ".tidy.md") + ((".html",) if name in PANDOC_NAMES else ()):
        text = read(name, suffix)
        assert not _JARGON_RE.search(text), (name, suffix, _JARGON_RE.search(text))
        assert plain_copy_problems(text) == [], (name, suffix)


def test_manual_paste_keeps_its_windows_line_ends_and_tabs() -> None:
    raw = read("manual_paste", ".txt")
    assert "\r\n" in raw
    assert "\t" in raw
