"""Third-party browser code is served from ``static/vendor/`` at a recorded
version and hash, never fetched from a CDN at page load.

``static/vendor/VERSIONS.md`` is the manifest: one table row per vendored
file with its version, the URL it was downloaded from and its sha256. These
tests fail when a template loads an unpinned external script or stylesheet,
when a vendored file's bytes no longer match the manifest, or when the
manifest and the directory disagree.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "src" / "findajob" / "web"
TEMPLATES = WEB / "templates"
VENDOR = WEB / "static" / "vendor"
MANIFEST = VENDOR / "VERSIONS.md"

_SCRIPT_RE = re.compile(r"<script\b[^>]*>", re.I)
_LINK_RE = re.compile(r"<link\b[^>]*>", re.I)
_ATTR_RE = re.compile(r'(\w[\w-]*)\s*=\s*"([^"]*)"')
_EXACT_VERSION_RE = re.compile(r"[@/]v?\d+\.\d+\.\d+(?:[/?#.]|$)")
_ROW_RE = re.compile(r"^\|\s*`([^`]+)`\s*\|\s*([^|]+?)\s*\|\s*<?(https://[^|>\s]+)>?\s*\|\s*`([0-9a-f]{64})`\s*\|\s*$")


def _attrs(tag: str) -> dict[str, str]:
    return {k.lower(): v for k, v in _ATTR_RE.findall(tag)}


def _external_refs() -> list[tuple[str, dict[str, str], str]]:
    """(template, attrs, url) for every script src and link href that leaves this origin."""
    refs = []
    for path in sorted(TEMPLATES.rglob("*.html")):
        text = path.read_text()
        rel = path.relative_to(TEMPLATES).as_posix()
        for tag in _SCRIPT_RE.findall(text):
            a = _attrs(tag)
            if "src" in a and not a["src"].startswith("/static/"):
                refs.append((rel, a, a["src"]))
        for tag in _LINK_RE.findall(text):
            a = _attrs(tag)
            if "href" in a and not a["href"].startswith("/static/"):
                refs.append((rel, a, a["href"]))
    return refs


def _manifest_rows() -> dict[str, tuple[str, str, str]]:
    rows: dict[str, tuple[str, str, str]] = {}
    for line in MANIFEST.read_text().splitlines():
        m = _ROW_RE.match(line)
        if m:
            name, version, url, digest = m.groups()
            assert name not in rows, f"VERSIONS.md lists {name} twice"
            rows[name] = (version, url, digest)
    return rows


def test_external_assets_are_pinned_with_integrity() -> None:
    """A template may load browser code from another origin only at an exact
    version with an SRI hash. Today there are none: everything is vendored."""
    for rel, attrs, url in _external_refs():
        assert _EXACT_VERSION_RE.search(url), f"{rel} loads {url} without an exact version"
        assert attrs.get("integrity", "").startswith(("sha256-", "sha384-", "sha512-")), (
            f"{rel} loads {url} without an integrity= hash"
        )
        assert attrs.get("crossorigin") == "anonymous", f'{rel} loads {url} without crossorigin="anonymous"'


def test_scan_sees_the_templates_script_tags() -> None:
    """Guard the guard: the scan must find base.html's static scripts, so a
    regex that stops matching cannot pass the test above by finding nothing."""
    base = (TEMPLATES / "base.html").read_text()
    srcs = [_attrs(t).get("src", "") for t in _SCRIPT_RE.findall(base)]
    assert "/static/filters.js" in srcs


def test_manifest_matches_the_vendor_directory() -> None:
    rows = _manifest_rows()
    assert rows, "VERSIONS.md has no file rows; the table format no longer matches"
    on_disk = {p.name for p in VENDOR.iterdir() if p.is_file() and p.name != MANIFEST.name}
    assert on_disk == set(rows), f"vendor files {sorted(on_disk)} != manifest rows {sorted(rows)}"


def test_vendored_files_match_their_recorded_sha256() -> None:
    for name, (_version, _url, digest) in _manifest_rows().items():
        actual = hashlib.sha256((VENDOR / name).read_bytes()).hexdigest()
        assert actual == digest, f"static/vendor/{name} sha256 is {actual}; VERSIONS.md records {digest}"


def test_manifest_versions_are_exact() -> None:
    for name, (version, url, _digest) in _manifest_rows().items():
        assert re.fullmatch(r"\d+\.\d+\.\d+(\s*\+.*)?", version), f"{name}: version {version!r} is not exact"
        assert _EXACT_VERSION_RE.search(url), f"{name}: source URL {url} has no exact version"


def test_every_vendored_file_is_loaded_by_base_html() -> None:
    base = (TEMPLATES / "base.html").read_text()
    for name in _manifest_rows():
        assert f'src="/static/vendor/{name}"' in base, f"base.html does not load static/vendor/{name}"
