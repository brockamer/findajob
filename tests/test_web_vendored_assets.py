"""Third-party browser code is served from ``static/vendor/`` at a recorded
version and hash, never fetched from another origin at page load.

``static/vendor/VERSIONS.md`` is the manifest: one table row per vendored
file with its version, the URL it was downloaded from and its sha256. These
tests fail when a template loads a script or stylesheet from another origin,
when a vendored file's bytes no longer match the manifest, when the manifest
and the directory disagree, or when the app does not serve a vendored file.

The rule is "no external refs", not "external refs need SRI", because the
Content-Security-Policy allows scripts from ``'self'`` only
(``tests/test_web_security_headers.py``). Loading a pinned CDN script would
need that policy widened on purpose, and this test changed with it.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from tests.conftest import init_test_db

WEB = Path(__file__).resolve().parent.parent / "src" / "findajob" / "web"
TEMPLATES = WEB / "templates"
VENDOR = WEB / "static" / "vendor"
MANIFEST = VENDOR / "VERSIONS.md"

_TAG_RE = re.compile(r"<(script|link)\b[^>]*>", re.I)
# Double-quoted, single-quoted and unquoted attribute values.
_ATTR_RE = re.compile(r"""([\w-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""")
_ROW_RE = re.compile(r"^\|\s*`([^`]+)`\s*\|\s*([^|]+?)\s*\|\s*<?(https://[^|>\s]+)>?\s*\|\s*`([0-9a-f]{64})`\s*\|")
_EXACT_VERSION_RE = re.compile(r"[@/]v?\d+\.\d+\.\d+(?:[/?#.]|$)")


def _attrs(tag: str) -> dict[str, str]:
    return {m[0].lower(): m[1] or m[2] or m[3] for m in _ATTR_RE.findall(tag)}


def _external_urls(text: str) -> list[str]:
    """Every <script src> and <link href> in ``text`` that is not a same-origin path."""
    urls = []
    for m in _TAG_RE.finditer(text):
        a = _attrs(m.group(0))
        url = a.get("src" if m.group(1).lower() == "script" else "href")
        if url is None:
            continue
        # A path on this origin starts with exactly one "/". "//host" is protocol-relative.
        if url.startswith("/") and not url.startswith("//"):
            continue
        urls.append(url)
    return urls


def _manifest_rows() -> dict[str, tuple[str, str, str]]:
    rows: dict[str, tuple[str, str, str]] = {}
    for line in MANIFEST.read_text().splitlines():
        m = _ROW_RE.match(line)
        if m:
            name, version, url, digest = m.groups()
            assert name not in rows, f"VERSIONS.md lists {name} twice"
            rows[name] = (version, url, digest)
    return rows


# --- Templates load nothing from another origin ----------------------------


def test_templates_load_no_external_script_or_stylesheet() -> None:
    found = {
        (path.relative_to(TEMPLATES).as_posix(), url)
        for path in TEMPLATES.rglob("*")
        if path.is_file()
        for url in _external_urls(path.read_text())
    }
    assert not found, f"templates load code from another origin (vendor it per static/vendor/VERSIONS.md): {found}"


@pytest.mark.parametrize(
    "tag",
    [
        '<script src="https://unpkg.com/htmx.org@2"></script>',
        "<script src='https://unpkg.com/htmx.org@2'></script>",
        "<script src=https://unpkg.com/htmx.org@2 defer></script>",
        '<SCRIPT SRC="//cdn.example.com/x.js"></SCRIPT>',
        '<script\n  defer\n  src="https://cdn.example.com/x.js"></script>',
        '<script src="{{ cdn_url }}"></script>',
        '<link rel="stylesheet" href="https://fonts.example.com/css">',
        "<link rel='modulepreload' href='https://cdn.example.com/m.js'>",
        '<script type="module" src="https://cdn.example.com/m.js"></script>',
    ],
)
def test_scan_flags_external_tag_shapes(tag: str) -> None:
    """Guard the guard: each shape a template could plausibly use is caught."""
    assert _external_urls(tag), f"scan missed {tag!r}"


@pytest.mark.parametrize(
    "tag",
    [
        '<script src="/static/filters.js" defer></script>',
        "<link rel='icon' href='/static/favicon.svg'>",
        "<script>window.x = 1;</script>",
    ],
)
def test_scan_passes_same_origin_tags(tag: str) -> None:
    assert _external_urls(tag) == []


def test_scan_sees_base_html_scripts() -> None:
    """The scan must find base.html's tags, so a regex that stops matching
    cannot pass the no-external test by finding nothing."""
    base = (TEMPLATES / "base.html").read_text()
    srcs = [_attrs(m.group(0)).get("src", "") for m in _TAG_RE.finditer(base)]
    assert "/static/filters.js" in srcs


# --- The manifest matches the bytes ----------------------------------------


def test_manifest_matches_the_vendor_directory() -> None:
    rows = _manifest_rows()
    assert rows, "VERSIONS.md has no file rows; the table format no longer matches"
    on_disk = {p.relative_to(VENDOR).as_posix() for p in VENDOR.rglob("*") if p.is_file() and p != MANIFEST}
    assert on_disk == set(rows), f"vendor files {sorted(on_disk)} != manifest rows {sorted(rows)}"


def test_vendored_files_match_their_recorded_sha256() -> None:
    for name, (_version, _url, digest) in _manifest_rows().items():
        actual = hashlib.sha256((VENDOR / name).read_bytes()).hexdigest()
        assert actual == digest, f"static/vendor/{name} sha256 is {actual}; VERSIONS.md records {digest}"


def test_manifest_versions_are_exact() -> None:
    for name, (version, url, _digest) in _manifest_rows().items():
        assert re.fullmatch(r"\d+\.\d+\.\d+(\s*\+.*)?", version), f"{name}: version {version!r} is not exact"
        assert _EXACT_VERSION_RE.search(url), f"{name}: source URL {url} has no exact version"


# --- The app loads and serves each file ------------------------------------


def test_every_vendored_file_is_loaded_by_base_html() -> None:
    base = (TEMPLATES / "base.html").read_text()
    for name in _manifest_rows():
        assert f'src="/static/vendor/{name}"' in base, f"base.html does not load static/vendor/{name}"


def test_app_serves_every_vendored_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FINDAJOB_AUTH_USER", raising=False)
    monkeypatch.delenv("FINDAJOB_AUTH_PASS", raising=False)
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    (tmp_path / "companies").mkdir()
    mark_complete(tmp_path)
    client = TestClient(create_app(companies_root=tmp_path / "companies", db_path=db, base_root=tmp_path))
    for name, (_version, _url, digest) in _manifest_rows().items():
        r = client.get(f"/static/vendor/{name}")
        assert r.status_code == 200, f"/static/vendor/{name} -> {r.status_code}"
        assert hashlib.sha256(r.content).hexdigest() == digest
