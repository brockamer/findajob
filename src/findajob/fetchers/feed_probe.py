"""Shared feed-URL probe helper (#984).

Probes each ATS board URL in ``feed_urls.txt`` against its public API for
liveness. One source of truth reused by two surfaces:

* onboarding-time validation (#984) — prevention, before first triage
* the "Verify feed URLs" settings button (#985) — self-serve remediation

Dead-board handling at runtime (#983, #1458, #1473) is a *separate*,
complementary path that never calls ``probe_feed_urls``: ``board_health`` reads
the fetch outcomes triage already logged to ``pipeline.jsonl`` (detection over
time, no re-probing); ``board_repair`` looks up a dead board's new address with
its own public GETs through ``board_resolver``, which reuses this module's
endpoint templates, User-Agent and timeout; the daily health check reports to
the operator.

Design note — *no drift*: the per-ATS slug regex and endpoint template are
read directly off the adapter classes (``GreenhouseAdapter._SLUG_RE`` etc.)
rather than copied here. If an adapter's URL convention changes, the probe
follows automatically. Reaching for those underscore-prefixed ClassVars is
deliberate within-package reuse, not a layering violation.

Contract: probing NEVER raises into the caller. A network failure, timeout,
or malformed response becomes a result with ``status="unreachable"`` — so
onboarding completion can never be blocked by a slow or offline ATS API.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote, urlsplit

import requests

from .adapters.ashby import AshbyAdapter
from .adapters.gem import _LIST_QUERY as _GEM_LIST_QUERY
from .adapters.gem import GemAdapter
from .adapters.greenhouse import GreenhouseAdapter
from .adapters.lever import LeverAdapter
from .adapters.workday_cxs import WorkdayCXSAdapter

ProbeStatus = Literal["live", "dead", "unreachable", "unsupported"]

# (kind, slug_regex, endpoint_template) sourced from the adapters themselves
# so there is exactly one definition of each ATS's URL shape.
_PROBE_KINDS = (
    ("greenhouse", GreenhouseAdapter._SLUG_RE, GreenhouseAdapter._ENDPOINT_TEMPLATE),
    ("ashby", AshbyAdapter._SLUG_RE, AshbyAdapter._ENDPOINT_TEMPLATE),
    ("lever", LeverAdapter._SLUG_RE, LeverAdapter._ENDPOINT_TEMPLATE),
)

# Workday and Gem need a POST, so they have their own probes below (#1506). Their
# URL patterns and endpoints come from the adapters too.
_WORKDAY_RE = WorkdayCXSAdapter._SLUG_RE
_GEM_RE = GemAdapter._SLUG_RE

# The Workday tenant becomes part of the request's host name. The adapter's
# pattern accepts any character but ``./?#``, so ``user:pass@`` or ``%``-escapes
# would reach the URL. The probe sends a request only for a plain DNS label.
_WORKDAY_TENANT_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
# ``\d`` in the adapter's ``wd\d+`` also matches non-ASCII digits, which no host name holds.
_WORKDAY_POD_RE = re.compile(r"wd[0-9]+")

_LIVE_REASON = "Working — this job board answered."
_COULDNT_CHECK_REASON = "Couldn't check this board right now. Try again later."
_FIX_HINT = "Correct the address, or comment the line out."

_DEFAULT_TIMEOUT = 8.0
_DEFAULT_MAX_WORKERS = 8

# Match the adapters' User-Agent exactly — no-drift extends to headers, not just
# the URL. An ATS that filters the bare python-requests UA would block the probe
# (false "unreachable") while the real fetch, which sends this, succeeds.
_UA = "findajob-pipeline/1.0 (personal job search tool)"

# A clean company display name is short and word-like. Beyond these bounds it
# reads as provenance/free-text — the #856 failure mode where junk comments
# pollute jobs.company and diverge the dedup fingerprint.
_MAX_COMPANY_NAME_LEN = 50
_MAX_COMPANY_NAME_WORDS = 6


@dataclass(frozen=True)
class FeedProbeResult:
    """Outcome of probing one ``feed_urls.txt`` line."""

    line: str
    kind: str | None
    slug: str | None
    status: ProbeStatus
    http_status: int | None
    reason: str
    company: str | None
    company_name_ok: bool

    @property
    def is_label_warning(self) -> bool:
        """A live feed whose inline comment isn't a clean company name.

        Such a feed WILL fetch jobs, and its junk comment becomes ``jobs.company``
        (the #856 pollution case). A dead/unreachable feed won't fetch, so its
        comment is moot — only live feeds qualify. The single definition of "this
        label looks off", reused by every surface that renders results.
        """
        return self.status == "live" and not self.company_name_ok


def is_plausible_company_name(name: str | None) -> bool:
    """True unless ``name`` looks like junk (a URL or sentence-like provenance).

    Flags the #856 failure mode only — *present-but-polluting* comments. A
    missing comment (None/empty) is not junk: the Ashby/Lever parser falls
    back to ``slug.title()``, so there is nothing to object to → True.
    """
    if name is None:
        return True
    text = name.strip()
    if not text:
        return True
    lowered = text.lower()
    if "http://" in lowered or "https://" in lowered or "www." in lowered:
        return False
    if len(text) > _MAX_COMPANY_NAME_LEN:
        return False
    if len(text.split()) > _MAX_COMPANY_NAME_WORDS:
        return False
    return True


def _classify(slug: str, status_code: int) -> tuple[ProbeStatus, str]:
    """Map an HTTP status to a probe verdict + plain-language reason.

    A 404 condemns the slug (dead). Any other non-200 — 5xx, 429, redirects —
    is treated as transient (unreachable), never as a dead slug, so a server
    blip can't make the UI cry wolf on a healthy feed.
    """
    if status_code == 200:
        return "live", "Live — board responded 200."
    if status_code == 404:
        return (
            "dead",
            f"404 — slug '{slug}' isn't a valid board; the company may have changed "
            "or left this ATS. Correct the slug, or comment the line out.",
        )
    return (
        "unreachable",
        f"HTTP {status_code} — couldn't verify right now (looks transient); try again later.",
    )


def probe_feed_line(line: str, *, timeout: float = _DEFAULT_TIMEOUT) -> FeedProbeResult | None:
    """Probe one feed_urls.txt line. Returns None for nothing-to-probe lines.

    Never raises on probe I/O: a network failure, timeout, or HTTP error becomes
    ``status="unreachable"`` (or ``"dead"`` for a missing board). Greenhouse,
    Ashby and Lever are probed with a GET; Workday and Gem with the POST their
    adapters send (#1506). A non-empty URL on none of these is flagged
    ``status="unsupported"`` — surfaced, never dropped.

    Caller misuse is *not* masked: an invalid ``timeout`` argument surfaces its
    ValueError rather than being swallowed into a false "unreachable" (which
    would make every feed look dead and bury the bug). The batch wrapper
    ``probe_feed_urls`` absorbs even that, so onboarding can never be blocked.
    """
    text = line.strip()
    url_part, _, comment = text.partition("#")
    url_part = url_part.strip()
    if not url_part:
        return None  # blank line or comment-only heading — nothing to probe
    company = comment.strip() or None
    company_ok = is_plausible_company_name(company)

    for kind, slug_re, template in _PROBE_KINDS:
        m = slug_re.search(url_part)
        if not m:
            continue
        slug = m.group(1)
        api_url = template.format(slug=slug)
        try:
            resp = requests.get(api_url, headers={"User-Agent": _UA}, timeout=timeout, stream=True)
        except requests.RequestException:
            return FeedProbeResult(
                line=text,
                kind=kind,
                slug=slug,
                status="unreachable",
                http_status=None,
                reason="Couldn't reach the ATS API (network error or timeout); try again later.",
                company=company,
                company_name_ok=company_ok,
            )
        # Liveness needs only the status code. stream=True stops requests from
        # eagerly downloading the body (for Greenhouse's ?content=true endpoint
        # that's every open req's full HTML); closing the response returns the
        # connection to the pool without ever reading the body.
        try:
            status_code = resp.status_code
        finally:
            resp.close()
        status, reason = _classify(slug, status_code)
        return FeedProbeResult(
            line=text,
            kind=kind,
            slug=slug,
            status=status,
            http_status=status_code,
            reason=reason,
            company=company,
            company_name_ok=company_ok,
        )

    m = _WORKDAY_RE.search(url_part)
    if m:
        return _probe_workday(text, m.group(1), m.group(2), m.group(3), company, company_ok, timeout)

    m = _GEM_RE.search(url_part)
    if m:
        return _probe_gem(text, m.group(1), company, company_ok, timeout)

    return FeedProbeResult(
        line=text,
        kind=None,
        slug=None,
        status="unsupported",
        http_status=None,
        reason=(
            "findajob can't check this kind of job board. It checks Greenhouse, Ashby, Lever, Workday "
            "and Gem boards. Comment this line out, or check whether the company posts its jobs on one of those."
        ),
        company=company,
        company_name_ok=company_ok,
    )


def _probe_workday(
    text: str,
    tenant: str,
    pod: str,
    site: str,
    company: str | None,
    company_ok: bool,
    timeout: float,
) -> FeedProbeResult:
    """Probe a Workday board with one list POST, the call triage makes (#1506).

    200 is live. 404 is a missing site and 422 a missing tenant or a wrong
    ``wdN`` pod, the same rule the health check applies to triage's
    ``workday_cxs_list_skip`` (#1458). Anything else is "couldn't check".
    """

    def result(status: ProbeStatus, http_status: int | None, reason: str) -> FeedProbeResult:
        return FeedProbeResult(
            line=text,
            kind="workday",
            slug=f"{tenant}/{site}",
            status=status,
            http_status=http_status,
            reason=reason,
            company=company,
            company_name_ok=company_ok,
        )

    host = f"{tenant}.{pod}.myworkdayjobs.com"
    api_url = WorkdayCXSAdapter._LIST_TEMPLATE.format(tenant=tenant, pod=pod, site=quote(site, safe=""))
    if (
        not _WORKDAY_TENANT_RE.fullmatch(tenant)
        or not _WORKDAY_POD_RE.fullmatch(pod)
        or urlsplit(api_url).hostname != host.lower()
    ):
        return result(
            "dead",
            None,
            "This doesn't look like a Workday job board address. Check the address, or comment the line out.",
        )

    payload = {"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""}
    headers = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": _UA}
    try:
        resp = requests.post(api_url, json=payload, headers=headers, timeout=timeout, stream=True)
    except requests.RequestException:
        return result("unreachable", None, _COULDNT_CHECK_REASON)
    # Only the status code matters; close without reading the body (see probe_feed_line).
    try:
        status_code = resp.status_code
    finally:
        resp.close()
    if status_code == 200:
        return result("live", status_code, _LIVE_REASON)
    if status_code == 404:
        return result(
            "dead",
            status_code,
            f"Not found — this company has no Workday job board named '{site}'. "
            f"The company may have moved its board. {_FIX_HINT}",
        )
    if status_code == 422:
        return result(
            "dead",
            status_code,
            f"Not found — Workday doesn't know the company '{tenant}' at this address. "
            f"The company name or the number after 'wd' may be wrong. {_FIX_HINT}",
        )
    return result("unreachable", status_code, _COULDNT_CHECK_REASON)


def _probe_gem(
    text: str,
    board: str,
    company: str | None,
    company_ok: bool,
    timeout: float,
) -> FeedProbeResult:
    """Probe a Gem board with the adapter's board-list GraphQL query (#1506).

    Gem answers HTTP 200 for a board that does not exist, so the body decides:
    the adapter's own missing-board shape is dead, a board record is live (even
    with no postings). Gem's endpoint is shared by every board, so a non-200, a
    GraphQL error or any other shape is "couldn't check", never dead (#1458).
    The request goes to the adapter's fixed endpoint; the board name is only
    a GraphQL variable.
    """

    def result(status: ProbeStatus, http_status: int | None, reason: str) -> FeedProbeResult:
        return FeedProbeResult(
            line=text,
            kind="gem",
            slug=board,
            status=status,
            http_status=http_status,
            reason=reason,
            company=company,
            company_name_ok=company_ok,
        )

    payload = [{"operationName": "JobBoardList", "variables": {"boardId": board}, "query": _GEM_LIST_QUERY}]
    headers = {"Content-Type": "application/json", "User-Agent": _UA}
    try:
        resp = requests.post(GemAdapter._ENDPOINT, json=payload, headers=headers, timeout=timeout)
    except requests.RequestException:
        return result("unreachable", None, _COULDNT_CHECK_REASON)
    status_code = resp.status_code
    if status_code != 200:
        return result("unreachable", status_code, _COULDNT_CHECK_REASON)
    try:
        batch = resp.json()
    except ValueError:
        return result("unreachable", status_code, _COULDNT_CHECK_REASON)
    item = batch[0] if isinstance(batch, list) and batch else None
    data = item.get("data") if isinstance(item, dict) else None
    if not isinstance(data, dict):
        return result("unreachable", status_code, _COULDNT_CHECK_REASON)
    if GemAdapter._is_missing_board(data):
        return result(
            "dead",
            status_code,
            f"Not found — Gem has no job board named '{board}'. The company may have moved its board. {_FIX_HINT}",
        )
    if isinstance(data.get("oatsExternalJobPostings"), dict) and isinstance(data.get("jobBoardExternal"), dict):
        return result("live", status_code, _LIVE_REASON)
    return result("unreachable", status_code, _COULDNT_CHECK_REASON)


def _safe_probe(line: str, timeout: float) -> FeedProbeResult | None:
    """probe_feed_line wrapped so NOTHING escapes — the ultimate fail-safe.

    probe_feed_line already swallows request errors; this guards against any
    other unexpected exception so a single bad line can never abort the batch
    (and thus never block onboarding).
    """
    try:
        return probe_feed_line(line, timeout=timeout)
    except Exception:  # noqa: BLE001 — deliberate fail-safe; see never-block-onboarding contract
        return FeedProbeResult(
            line=line.strip(),
            kind=None,
            slug=None,
            status="unreachable",
            http_status=None,
            reason="Couldn't verify this line (unexpected error); skipped.",
            company=None,
            company_name_ok=True,
        )


def probe_feed_urls(
    lines: Iterable[str],
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    max_workers: int = _DEFAULT_MAX_WORKERS,
) -> list[FeedProbeResult]:
    """Probe every line concurrently (bounded), preserving input order.

    Nothing-to-probe lines (blank / comment-only) are dropped; everything
    else — including unsupported and unreachable lines — is returned, so the
    caller can surface a flag rather than silently lose a line. Never raises.
    """
    items = list(lines)
    if not items:
        return []
    workers = max(1, min(max_workers, len(items)))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = executor.map(lambda ln: _safe_probe(ln, timeout), items)
    return [r for r in results if r is not None]
