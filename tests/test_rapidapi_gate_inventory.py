"""Inventory: no RapidAPI request leaves the tree outside the quota gate (#1094).

Every billed RapidAPI call goes through ``findajob.fetchers.rapidapi_quota``.
A new call site that builds the key header, or that calls an HTTP client beside
a RapidAPI host, fails here. Same idea as ``PLAIN_FORM_ROUTES``: the test fails
until the call is routed through the gate or the file is allowlisted with a
reason.
"""

from __future__ import annotations

import re
from pathlib import Path

from findajob.fetchers.adapters.jsearch import JSearchAdapter
from findajob.fetchers.adapters.registry import REGISTERED_ADAPTERS, RETIRED_ADAPTERS

REPO = Path(__file__).resolve().parent.parent

GATE = "src/findajob/fetchers/rapidapi_quota.py"
ALLOWLIST = {
    "src/findajob/fetchers/adapters/jsearch.py": (
        "retired (#1095), not in REGISTERED_ADAPTERS; re-registering it must route it through the gate"
    ),
}

# Rule A: a quoted header literal.
KEY_HEADER_RE = re.compile(r"""["']x-rapidapi-key["']""", re.IGNORECASE)
# Rule B: an HTTP client call in a file that names a RapidAPI host.
RAPIDAPI_HOST = ".p.rapidapi.com"
HTTP_CLIENT_RE = re.compile(
    r"\brequests\.(get|post|put|request|Session)\b|\breq\.(get|post)\b|\burlopen\(|\bhttpx\b|\burllib3\b"
)


def _sources() -> dict[str, str]:
    out: dict[str, str] = {}
    for root in ("src/findajob", "scripts"):
        for path in sorted((REPO / root).rglob("*.py")):
            out[path.relative_to(REPO).as_posix()] = path.read_text(encoding="utf-8")
    return out


def _exempt(rel: str) -> bool:
    return rel == GATE or rel in ALLOWLIST


def test_no_rapidapi_key_header_outside_the_gate():
    offenders = [rel for rel, text in _sources().items() if not _exempt(rel) and KEY_HEADER_RE.search(text)]
    assert offenders == []


def test_no_http_client_call_beside_a_rapidapi_host():
    offenders = [
        rel
        for rel, text in _sources().items()
        if not _exempt(rel) and RAPIDAPI_HOST in text and HTTP_CLIENT_RE.search(text)
    ]
    assert offenders == []


def test_allowlist_entries_are_still_needed():
    sources = _sources()
    stale = [rel for rel in ALLOWLIST if not KEY_HEADER_RE.search(sources.get(rel, ""))]
    assert stale == []


def test_jsearch_allowlist_holds_only_while_retired():
    assert JSearchAdapter in RETIRED_ADAPTERS
    assert JSearchAdapter not in REGISTERED_ADAPTERS


def test_gate_module_holds_the_header():
    """Control: the scan is not vacuous, so a clean result means something."""
    sources = _sources()
    assert GATE in sources
    assert KEY_HEADER_RE.search(sources[GATE])
