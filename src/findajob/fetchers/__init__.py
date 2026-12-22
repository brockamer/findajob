"""Job fetching from Greenhouse, RapidAPI (LinkedIn/Indeed), and Gmail."""

import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urljoin, urlsplit, urlunsplit

from requests.adapters import HTTPAdapter

from findajob.audit import log_event
from findajob.classification import JD_MAX_CHARS, strip_jd_boilerplate
from findajob.cleaning import clean_company, clean_title, extract_linkedin_job_id
from findajob.fetchers import rapidapi_quota, rapidapi_refusal
from findajob.fetchers.adapters._keys import resolve_rapidapi_key
from findajob.fetchers.rapidapi_quota import RapidAPIQuotaPaused
from findajob.fetchers.retry_after import retry_after_seconds
from findajob.paths import IMAGE_ROOT, PANDOC
from findajob.urlcheck import is_fetchable_url, public_addresses, url_matches

# Per-call throttle to keep morning triage from bursting past the RapidAPI
# per-minute cap on /v2/linkedin/get. 214-job triage × ~30% LinkedIn ≈ 13s added.
_LINKEDIN_GET_THROTTLE_SEC = 0.2

_LINKEDIN_JD_PLACEHOLDER = "[LinkedIn JD unavailable — no api_id or get request failed]"

# Aggregated counters — triage.py resets at run start and emits one
# `linkedin_rate_limited` summary event at run end (issue #223 AC2).
_linkedin_rate_limit_stats: dict[str, int] = {"count": 0, "total_wait": 0}


def reset_linkedin_rate_limit_stats() -> None:
    _linkedin_rate_limit_stats["count"] = 0
    _linkedin_rate_limit_stats["total_wait"] = 0


def get_linkedin_rate_limit_stats() -> dict[str, int]:
    return dict(_linkedin_rate_limit_stats)


# ── JD Fetching ──
_JD_FETCH_TIMEOUT_SEC = 10
_JD_FETCH_MAX_REDIRECTS = 5
_JD_FETCH_MAX_BYTES = 2_000_000


def fetch_jd_http(url):
    """Fetch a JD page over https (Greenhouse/RSS/Lever and other public sources).

    Only https URLs on public hosts are fetched. Redirects are followed by hand
    so every hop passes the same check; a redirect to a non-https scheme or an
    internal host ends the fetch.
    """
    try:
        current = url
        for _ in range(_JD_FETCH_MAX_REDIRECTS + 1):
            addresses = public_addresses(current) if is_fetchable_url(current) else None
            if not addresses:
                return "[ERROR fetching JD: URL not allowed]"
            resp = _get_first_reachable(current, addresses)
            try:
                location = resp.headers.get("Location")
                if resp.is_redirect and location:
                    current = urljoin(current, location)
                    continue
                body = b"".join(_capped_chunks(resp))
            finally:
                resp.close()
            raw = body.decode(resp.encoding or "utf-8", errors="replace")
            text = subprocess.run(
                [PANDOC, "--sandbox", "-f", "html", "-t", "plain"], input=raw, capture_output=True, text=True
            ).stdout
            return strip_jd_boilerplate(text)[:JD_MAX_CHARS]
        return "[ERROR fetching JD: too many redirects]"
    except Exception as e:
        return f"[ERROR fetching JD: {e}]"


def _get_first_reachable(url: str, addresses: list[str]):
    """GET ``url`` through the first of the checked ``addresses`` that accepts a connection.

    Tries them in resolver order, as a normal connect would, so a host whose
    first answer is unreachable from here (an IPv6 address on an IPv4-only
    network, say) still works. Only checked addresses are ever dialled.
    """
    import requests

    last_error: requests.exceptions.ConnectionError | None = None
    for address in addresses:
        try:
            return _get_pinned(url, address=address, timeout=_JD_FETCH_TIMEOUT_SEC, allow_redirects=False, stream=True)
        except requests.exceptions.SSLError:
            raise  # a certificate failure is not fixed by another address
        except requests.exceptions.ConnectionError as e:
            last_error = e
    if last_error is None:
        raise ValueError("no checked address to connect to")
    raise last_error


def _get_pinned(url: str, *, address: str, **kwargs):
    """GET ``url`` by connecting to ``address``, an address its host was checked to resolve to.

    The request goes to the IP so nothing resolves the host a second time.
    The ``Host`` header, TLS SNI and the certificate hostname check all keep
    the URL's own host, so the server and certificate validation see the
    original name. Certificate verification stays on. Behind an
    ``HTTPS_PROXY`` the tunnel is opened to the IP, so a ``NO_PROXY`` entry
    must name the address, not the host, to bypass the proxy.
    """
    import requests

    split = urlsplit(url)
    host = (split.hostname or "").rstrip(".").encode("idna").decode("ascii")
    ip_host = f"[{address}]" if ":" in address else address
    netloc = ip_host if split.port is None else f"{ip_host}:{split.port}"
    header_host = f"[{host}]" if ":" in host else host
    host_header = header_host if split.port is None else f"{header_host}:{split.port}"
    pinned_url = urlunsplit((split.scheme, netloc, split.path, split.query, ""))
    with requests.Session() as session:
        session.mount("https://", _HostnameAdapter(host))
        session.mount("http://", _HostnameAdapter(host))
        return session.get(pinned_url, headers={"Host": host_header}, **kwargs)


class _HostnameAdapter(HTTPAdapter):
    """Sends SNI for, and checks the certificate against, ``hostname``, whatever address is dialled."""

    def __init__(self, hostname: str) -> None:
        self._hostname = hostname
        super().__init__()

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        pool_kwargs["server_hostname"] = self._hostname
        pool_kwargs["assert_hostname"] = self._hostname
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        # A proxied connection is built by a separate manager; give it the same
        # hostname, or SNI and the certificate check would fall back to the IP.
        proxy_kwargs["server_hostname"] = self._hostname
        proxy_kwargs["assert_hostname"] = self._hostname
        return super().proxy_manager_for(proxy, **proxy_kwargs)


def _capped_chunks(resp):
    seen = 0
    for chunk in resp.iter_content(chunk_size=65536):
        seen += len(chunk)
        yield chunk
        if seen >= _JD_FETCH_MAX_BYTES:
            break


LinkedInOutcome = Literal["ok", "no_company", "row_error", "account_error", "refused"]


@dataclass(frozen=True)
class LinkedInJobResult:
    """What the LinkedIn get returned, and whether LinkedIn answered about this row.

    ``ok`` and ``no_company`` are answers about the posting; ``row_error`` is an
    answer that the posting is unusable (``hasError`` or HTTP 404). ``account_error``
    (no key, 401/403/5xx, 429 after its retry, a timeout, a bad body or any other
    error) and ``refused`` (the quota guard declined the request) say nothing about
    the row. ``key_refused`` marks the ``account_error`` of a request RapidAPI
    answered with 401 (the key was not accepted, #1528).
    """

    description: str | None
    company: str | None
    title: str | None
    outcome: LinkedInOutcome
    key_refused: bool = False


def fetch_linkedin_job_data(job_id):
    """
    Fetch full job data via LinkedIn get endpoint.
    Returns {'description': str|None, 'company': str|None, 'title': str|None}.
    When the quota gate refuses the request (#1094), the dict also carries
    ``quota_paused: True``. Callers that need to know whether LinkedIn answered about the
    row use ``fetch_linkedin_job_result``, which reports the outcome; this is the
    dict-shaped wrapper over it.
    """
    r = fetch_linkedin_job_result(job_id)
    out: dict[str, str | bool | None] = {"description": r.description, "company": r.company, "title": r.title}
    if r.outcome == "refused":
        out["quota_paused"] = True
    return out


def fetch_linkedin_job_result(job_id) -> LinkedInJobResult:
    """
    Fetch full job data via LinkedIn get endpoint and report the outcome. Never raises.
    The request goes through the RapidAPI quota gate (#1094). When the gate refuses it,
    the outcome is ``refused`` and no per-row event is logged, because the run summary
    reports refusals. ``fetch_jd`` then keeps the placeholder text.
    LinkedIn job URLs require auth — curling them always returns "Job not found".
    The API get endpoint is the only reliable path.
    """
    api_key = resolve_rapidapi_key("RAPIDAPI_KEY", "JOBS_API14_KEY")
    if not api_key or not job_id:
        return LinkedInJobResult(None, None, None, "account_error")
    time.sleep(_LINKEDIN_GET_THROTTLE_SEC)
    params = {"id": str(job_id)}
    try:
        response = rapidapi_quota.rapidapi_get(
            rapidapi_quota.LINKEDIN_GET_URL,
            api_key=api_key,
            params=params,
            timeout=15,
            purpose="linkedin_get",
            retry=False,
        )
        if response.status_code == 429:
            wait = retry_after_seconds(response.headers)
            _linkedin_rate_limit_stats["count"] += 1
            _linkedin_rate_limit_stats["total_wait"] += wait
            time.sleep(wait)
            response = rapidapi_quota.rapidapi_get(
                rapidapi_quota.LINKEDIN_GET_URL,
                api_key=api_key,
                params=params,
                timeout=15,
                purpose="linkedin_get",
                retry=True,
            )
        if response.status_code == 404:
            # LinkedIn answered about this posting: it is gone. Same event a 404 logged
            # when raise_for_status raised it.
            log_event("linkedin_get_error", job_id=job_id, error="HTTPError", status=404)
            return LinkedInJobResult(None, None, None, "row_error")
        if response.status_code == 401:
            # RapidAPI did not accept the key: once per run, not once per row (#1528).
            rapidapi_refusal.report_key_refused(rapidapi_refusal.LINKEDIN_GET_SOURCE, response)
            return LinkedInJobResult(None, None, None, "account_error", key_refused=True)
        response.raise_for_status()
        data = response.json()
        if data.get("hasError"):
            log_event("linkedin_get_error", job_id=job_id, errors=data.get("errors"))
            return LinkedInJobResult(None, None, None, "row_error")
        payload = data.get("data", {})
        description = payload.get("description", "") or ""
        # Company name field varies across API versions — try all known keys
        company = (
            payload.get("companyName")
            or payload.get("company")
            or payload.get("organizationName")
            or (payload.get("hiringOrganization") or {}).get("name")
            or ""
        )
        title = payload.get("title", "") or ""
        cleaned_company = clean_company(company) if company else None
        return LinkedInJobResult(
            description=strip_jd_boilerplate(description)[:JD_MAX_CHARS] if description else None,
            company=cleaned_company,
            title=clean_title(title) if title else None,
            outcome="ok" if cleaned_company else "no_company",
        )
    except RapidAPIQuotaPaused:
        # The guard refused the request. The run summary reports it; no per-row event.
        return LinkedInJobResult(None, None, None, "refused")
    except Exception as e:
        log_event("linkedin_get_error", job_id=job_id, error=type(e).__name__, status=rapidapi_refusal.http_status(e))
        return LinkedInJobResult(None, None, None, "account_error")


def fetch_jd(job):
    """
    Fetch JD text for a job dict. Strategy by source:
      - jobsapi_indeed:   inline description already in job dict from search response
      - jobsapi_linkedin: call /v2/linkedin/get using stored api_id
      - gmail_linkedin:   call /v2/linkedin/get using api_id extracted from URL
                          (company enrichment handled separately in main); caches the
                          get's company, title and outcome (``_linkedin_company``,
                          ``_linkedin_title``, ``_linkedin_outcome``) in the job dict
      - everything else:  fetch the https URL (other Gmail sources)
    """
    source = job.get("source", "")

    if source == "jobsapi_indeed":
        desc = job.get("description", "")
        if desc and len(desc.strip()) > 30:
            return strip_jd_boilerplate(desc)[:JD_MAX_CHARS]
        # No inline description — do NOT curl; Indeed apply URLs are JS-rendered SPAs
        # that always return unusable content. Return sentinel instead.
        return "[No description available]"

    if source == "greenhouse_json":
        desc = job.get("description", "")
        if desc and len(desc.strip()) > 30:
            try:
                plain = subprocess.run(
                    [PANDOC, "--sandbox", "-f", "html", "-t", "plain"],
                    input=desc,
                    capture_output=True,
                    text=True,
                    timeout=10,
                ).stdout
                plain = strip_jd_boilerplate(plain)[:JD_MAX_CHARS]
                return plain if plain.strip() else "[No description available]"
            except Exception:
                return strip_jd_boilerplate(desc)[:JD_MAX_CHARS]
        return "[No description available]"

    if source in ("ashby_json", "lever_json"):
        desc = job.get("description", "")
        if desc and len(desc.strip()) > 30:
            try:
                plain = subprocess.run(
                    [PANDOC, "--sandbox", "-f", "html", "-t", "plain"],
                    input=desc,
                    capture_output=True,
                    text=True,
                    timeout=10,
                ).stdout
                plain = strip_jd_boilerplate(plain)[:JD_MAX_CHARS]
                return plain if plain.strip() else "[No description available]"
            except Exception:
                return strip_jd_boilerplate(desc)[:JD_MAX_CHARS]
        return "[No description available]"

    if source in ("jobsapi_linkedin", "gmail_linkedin"):
        api_id = job.get("api_id", "")
        if api_id:
            result = fetch_linkedin_job_result(api_id)
            # Cache resolved company/title in job dict so the main loop can use them
            # without a second API call. Company cache covers the blank-company case;
            # title cache covers the degenerate-title case (#656 — Android share-flow
            # leaves the bare URL as anchor text). The outcome tells triage whether
            # LinkedIn answered about this row (#1529).
            if source == "gmail_linkedin":
                job["_linkedin_outcome"] = result.outcome
                if result.company:
                    job["_linkedin_company"] = result.company
                if result.title:
                    job["_linkedin_title"] = result.title
            if result.description:
                return result.description
            if result.outcome == "refused":
                return _LINKEDIN_JD_PLACEHOLDER
            if result.key_refused:
                # The refused key is logged once a run; no per-row event (#1528).
                return _LINKEDIN_JD_PLACEHOLDER
        log_event("linkedin_jd_missing", title=job.get("title"), api_id=api_id)
        return _LINKEDIN_JD_PLACEHOLDER

    url = job.get("url", "")
    if url:
        return fetch_jd_http(url)

    return "[No URL available]"


# ── Gmail Ingestion ──


def _normalize_sender_to_source(sender: str, url: str = "") -> str:
    """Map an IMAP sender (and fallback URL) to a findajob source string.

    Sender is the direct ground truth from the IMAP envelope; URL is the
    fallback when the sender domain isn't in the known map. Returns
    "gmail_unknown" if neither resolves.
    """
    sender_lc = (sender or "").lower()
    if "linkedin.com" in sender_lc:
        return "gmail_linkedin"
    if "indeed" in sender_lc:
        return "gmail_indeed"
    if "ziprecruiter" in sender_lc:
        return "gmail_ziprecruiter"
    if "@google.com" in sender_lc or "careers-noreply" in sender_lc:
        return "gmail_google"
    # URL fallback — same patterns the parser uses
    url_lc = (url or "").lower()
    if "linkedin.com" in url_lc or "lnkd.in" in url_lc:
        return "gmail_linkedin"
    if "indeed.com" in url_lc:
        return "gmail_indeed"
    if "ziprecruiter.com" in url_lc:
        return "gmail_ziprecruiter"
    if "google.com" in url_lc:
        return "gmail_google"
    return "gmail_unknown"


def notify_send_raw(text: str, kind: str = "gmail_auth_failure") -> None:
    """Thin wrapper for ntfy notifications. Module-level for monkeypatching in tests.

    Splits `text` into title + body around the first newline so the existing
    notify.py CLI contract is satisfied (it requires title+body positional args).
    """
    title, _, body = text.partition("\n")
    if not body:
        body = title
    subprocess.run(
        [sys.executable, f"{IMAGE_ROOT}/scripts/notify.py", "send-raw", title, body, "--kind", kind],
        check=False,
        timeout=10,
    )


def _extract_jobs_from_html(html_content: str) -> list[dict]:
    """Shared HTML→jobs extractor. Used by parse_jobs_from_email_imap.

    Handles BeautifulSoup parsing, anchor extraction, SKIP_LABELS filtering,
    JOB_URL_PATTERNS source tagging, title/company heuristics, and URL
    deduplication. The Gmail-API variant of this function was deleted in #330
    — IMAP is now the only source of email-derived jobs.
    """
    from bs4 import BeautifulSoup

    if not html_content:
        return []

    soup = BeautifulSoup(html_content, "html.parser")
    jobs: list[dict] = []
    seen_urls: set[str] = set()

    SKIP_LABELS = {
        "view job",
        "apply",
        "apply now",
        "see job",
        "learn more",
        "view",
        "click here",
        "unsubscribe",
        "manage alerts",
        "view all jobs",
        "see all jobs",
        "update preferences",
        "privacy policy",
        "terms",
        "help",
        "contact us",
        "settings",
        "opt out",
        "manage email",
        "see more jobs",
        "view more jobs",
        "all jobs",
    }

    # (host, path prefix, source). The anchor's parsed host must be the host or
    # a subdomain of it; a substring match let a crafted href name any host.
    JOB_URL_PATTERNS = [
        ("linkedin.com", "/jobs", "gmail_linkedin"),
        ("linkedin.com", "/comm/jobs", "gmail_linkedin"),
        ("lnkd.in", "/", "gmail_linkedin"),
        ("indeed.com", "/viewjob", "gmail_indeed"),
        ("indeed.com", "/rc/clk", "gmail_indeed"),
        ("indeed.com", "/pagead", "gmail_indeed"),
        ("r.indeed.com", "/", "gmail_indeed"),
        ("ziprecruiter.com", "/jobs", "gmail_ziprecruiter"),
        ("ziprecruiter.com", "/c/", "gmail_ziprecruiter"),
        ("careers.google.com", "/", "gmail_google"),
        ("google.com", "/about/careers", "gmail_google"),
    ]

    for a in soup.find_all("a", href=True):
        href = str(a["href"])
        # LinkedIn/Indeed emails often pack "Title\nCompany" in one <a> tag.
        # Split on newline first so company doesn't get concatenated into title.
        raw_text = a.get_text(separator="\n", strip=True)
        text_lines = [part.strip() for part in raw_text.split("\n") if part.strip()]
        title = clean_title(text_lines[0]) if text_lines else ""
        anchor_company = text_lines[1] if len(text_lines) > 1 else ""  # may be overridden below

        if not title or len(title) < 6 or title.lower() in SKIP_LABELS:
            continue
        # Skip LinkedIn digest subject lines misread as job titles
        title_lower = title.lower()
        if (
            title_lower.startswith("jobs similar to")
            or title_lower.startswith("jobs at ")
            or title_lower.startswith("jobs in ")
        ):
            continue
        if href in seen_urls:
            continue
        if len(title) > 140:
            continue

        source = None
        for host, path_prefix, src in JOB_URL_PATTERNS:
            if url_matches(href, host, path_prefix):
                source = src
                break

        if not source:
            continue

        company = ""
        parent = a.find_parent()
        if parent:
            for sib in parent.find_next_siblings(limit=4):
                txt = sib.get_text(strip=True)
                if txt and 6 < len(txt) < 120 and txt.lower() not in SKIP_LABELS:
                    company = txt
                    break
            if not company:
                full_text = parent.get_text(separator=" ", strip=True)
                parts = full_text.split(title, 1)
                if len(parts) > 1:
                    candidate = parts[1].strip().split("\n")[0][:100].strip()
                    if candidate and candidate.lower() not in SKIP_LABELS:
                        company = candidate
        # Last resort: use the second line of anchor text (stripped of skip labels)
        if not company and anchor_company and anchor_company.lower() not in SKIP_LABELS:
            company = anchor_company

        company = clean_company(company)
        job_dict = {"title": title, "company": company, "url": href, "location": "", "source": source}
        # For LinkedIn URLs, extract job ID so fetch_jd can use the API path
        if source == "gmail_linkedin":
            api_id = extract_linkedin_job_id(href)
            if api_id:
                job_dict["api_id"] = api_id
        jobs.append(job_dict)
        seen_urls.add(href)

    return jobs


def parse_jobs_from_email_imap(message) -> list[dict]:
    """Walk an :class:`email.message.Message` and extract job rows.

    Iterates the MIME tree for ``text/html`` parts, decodes them, and hands
    the concatenated HTML to :func:`_extract_jobs_from_html`. Plain-text-only
    messages return an empty list.
    """
    html_parts: list[str] = []
    if message.is_multipart():
        for part in message.walk():
            if part.get_content_type() == "text/html":
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    try:
                        html_parts.append(payload.decode(charset, errors="ignore"))
                    except (LookupError, UnicodeDecodeError):
                        html_parts.append(payload.decode("utf-8", errors="ignore"))
    else:
        if message.get_content_type() == "text/html":
            payload = message.get_payload(decode=True)
            if payload:
                charset = message.get_content_charset() or "utf-8"
                try:
                    html_parts.append(payload.decode(charset, errors="ignore"))
                except (LookupError, UnicodeDecodeError):
                    html_parts.append(payload.decode("utf-8", errors="ignore"))

    return _extract_jobs_from_html("".join(html_parts))
