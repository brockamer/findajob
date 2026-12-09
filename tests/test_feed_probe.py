"""Tests for the shared feed-URL probe helper (#984).

The helper probes each ATS board URL in feed_urls.txt against its public
API for liveness, so onboarding (#984) and the verify-feed-urls settings
button (#985) reuse one source of truth — no drift. The dead-job-board
health check (#983, #1458) reads logged fetch outcomes, not this helper.

The probe must NEVER raise into its caller: onboarding completion must
not be blockable by a slow or offline ATS API.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from findajob.fetchers.feed_probe import (
    FeedProbeResult,
    is_plausible_company_name,
    probe_feed_line,
    probe_feed_urls,
)


def _make_result(*, status: str, company_name_ok: bool) -> FeedProbeResult:
    return FeedProbeResult(
        line="https://jobs.lever.co/acme  # comment",
        kind="lever",
        slug="acme",
        status=status,  # type: ignore[arg-type]
        http_status=200 if status == "live" else None,
        reason="",
        company="comment",
        company_name_ok=company_name_ok,
    )


def test_is_label_warning_true_only_for_live_feed_with_bad_comment():
    """A live feed (it WILL fetch jobs) whose inline comment is junk is the
    #856 pollution case worth surfacing. A dead/unreachable feed won't fetch,
    so its comment is moot — not a label warning.
    """
    assert _make_result(status="live", company_name_ok=False).is_label_warning is True
    assert _make_result(status="live", company_name_ok=True).is_label_warning is False
    assert _make_result(status="dead", company_name_ok=False).is_label_warning is False
    assert _make_result(status="unreachable", company_name_ok=False).is_label_warning is False
    assert _make_result(status="unsupported", company_name_ok=False).is_label_warning is False


@patch("findajob.fetchers.feed_probe.requests.get")
def test_live_greenhouse_url_returns_live_and_probes_real_api_endpoint(mock_get):
    """A 200 from the Greenhouse boards API marks the slug live, and the
    URL actually probed is the adapter's endpoint template — not the board
    URL from feed_urls.txt. This pins the no-drift contract: the probe
    reuses GreenhouseAdapter._ENDPOINT_TEMPLATE rather than its own copy.
    """
    mock_get.return_value = MagicMock(status_code=200)

    result = probe_feed_line("https://boards.greenhouse.io/acmecorp")

    assert result is not None
    assert result.kind == "greenhouse"
    assert result.slug == "acmecorp"
    assert result.status == "live"
    assert result.http_status == 200

    probed_url = mock_get.call_args[0][0]
    assert probed_url == "https://boards-api.greenhouse.io/v1/boards/acmecorp/jobs?content=true"


@patch("findajob.fetchers.feed_probe.requests.get")
def test_404_marks_slug_dead_with_actionable_reason(mock_get):
    """A 404 is a verdict about the slug itself — it's not a valid board.
    The reason must name the offending slug so the user knows what to fix.
    """
    mock_get.return_value = MagicMock(status_code=404)

    result = probe_feed_line("https://jobs.ashbyhq.com/deadco")

    assert result is not None
    assert result.status == "dead"
    assert result.http_status == 404
    assert "404" in result.reason
    assert "deadco" in result.reason


@patch("findajob.fetchers.feed_probe.requests.get")
def test_server_error_is_unreachable_not_dead(mock_get):
    """A 5xx is transient — about the server right now, not the slug. Must
    NOT condemn the slug as dead, or the UI cries wolf on a healthy feed.
    """
    mock_get.return_value = MagicMock(status_code=503)

    result = probe_feed_line("https://jobs.lever.co/flakyco")

    assert result is not None
    assert result.status == "unreachable"
    assert result.http_status == 503
    assert result.status != "dead"


@patch("findajob.fetchers.feed_probe.requests.get")
def test_rate_limited_is_unreachable_not_dead(mock_get):
    """429 is transient back-pressure, not a dead slug."""
    mock_get.return_value = MagicMock(status_code=429)

    result = probe_feed_line("https://jobs.lever.co/busyco")

    assert result is not None
    assert result.status == "unreachable"
    assert result.status != "dead"


@patch("findajob.fetchers.feed_probe.requests.get")
def test_network_error_is_unreachable_and_never_raises(mock_get):
    """A connection failure must be swallowed into a result, never raised —
    the never-block-onboarding contract. http_status is None (no response).
    """
    mock_get.side_effect = requests.exceptions.ConnectionError("dns fail")

    result = probe_feed_line("https://boards.greenhouse.io/offlineco")

    assert result is not None
    assert result.status == "unreachable"
    assert result.http_status is None


@patch("findajob.fetchers.feed_probe.requests.get")
def test_timeout_is_unreachable_and_never_raises(mock_get):
    """A timeout must be swallowed into a result, never raised."""
    mock_get.side_effect = requests.exceptions.Timeout("slow")

    result = probe_feed_line("https://boards.greenhouse.io/slowco")

    assert result is not None
    assert result.status == "unreachable"
    assert result.http_status is None


@patch("findajob.fetchers.feed_probe.requests.get")
def test_ashby_url_probes_the_ashby_posting_api(mock_get):
    """Ashby kind detection + endpoint reuse (no drift vs AshbyAdapter)."""
    mock_get.return_value = MagicMock(status_code=200)

    result = probe_feed_line("https://jobs.ashbyhq.com/Ramp")

    assert result is not None
    assert result.kind == "ashby"
    assert result.slug == "Ramp"
    assert result.status == "live"
    assert mock_get.call_args[0][0] == "https://api.ashbyhq.com/posting-api/job-board/Ramp"


@patch("findajob.fetchers.feed_probe.requests.get")
def test_lever_url_probes_the_lever_postings_api(mock_get):
    """Lever kind detection + endpoint reuse (no drift vs LeverAdapter)."""
    mock_get.return_value = MagicMock(status_code=200)

    result = probe_feed_line("https://jobs.lever.co/zoox")

    assert result is not None
    assert result.kind == "lever"
    assert result.slug == "zoox"
    assert mock_get.call_args[0][0] == "https://api.lever.co/v0/postings/zoox"


@patch("findajob.fetchers.feed_probe.requests.get")
def test_inline_comment_captured_as_company_and_marked_clean(mock_get):
    """For Ashby/Lever the inline comment IS the company display name. A
    clean single-word company name must round-trip and read as plausible.
    """
    mock_get.return_value = MagicMock(status_code=200)

    result = probe_feed_line("https://jobs.lever.co/zoox  # Zoox")

    assert result is not None
    assert result.slug == "zoox"
    assert result.company == "Zoox"
    assert result.company_name_ok is True


@patch("findajob.fetchers.feed_probe.requests.get")
def test_blank_line_is_nothing_to_probe(mock_get):
    assert probe_feed_line("   ") is None
    mock_get.assert_not_called()


@patch("findajob.fetchers.feed_probe.requests.get")
def test_comment_only_line_is_nothing_to_probe(mock_get):
    assert probe_feed_line("# ===== Greenhouse boards =====") is None
    mock_get.assert_not_called()


@patch("findajob.fetchers.feed_probe.requests.get")
def test_unknown_ats_url_is_flagged_unsupported_not_dropped(mock_get):
    """A non-empty URL that matches no supported ATS must be surfaced as
    'unsupported' (flagged, not silently dropped) and must make no HTTP call.
    """
    result = probe_feed_line("https://careers.example.com/jobs")

    assert result is not None
    assert result.status == "unsupported"
    assert result.kind is None
    assert result.slug is None
    assert result.http_status is None
    mock_get.assert_not_called()


def test_clean_company_names_are_plausible():
    assert is_plausible_company_name("Zoox") is True
    assert is_plausible_company_name("CoreWeave") is True
    assert is_plausible_company_name("Astera Labs") is True


def test_url_in_company_name_is_implausible():
    assert is_plausible_company_name("https://acme.com") is False
    assert is_plausible_company_name("see www.acme.com/jobs") is False


def test_sentence_like_provenance_company_name_is_implausible():
    assert is_plausible_company_name("Acme Corp added via the discovery run on 2026 May cohort sweep") is False


@patch("findajob.fetchers.feed_probe.requests.get")
def test_junk_inline_comment_flags_company_name_not_ok(mock_get):
    """A junk comment (provenance/URL) is the #856 failure mode — it would
    pollute jobs.company. The probe must flag it even when the URL is live.
    """
    mock_get.return_value = MagicMock(status_code=200)

    result = probe_feed_line("https://jobs.ashbyhq.com/acme  # https://acme.com careers page")

    assert result is not None
    assert result.status == "live"
    assert result.company_name_ok is False


@patch("findajob.fetchers.feed_probe.requests.get")
def test_batch_probes_supported_lines_in_order_and_skips_blanks(mock_get):
    """The batch returns one result per probeable line, in input order.
    Blank and comment-only lines are skipped; unsupported URLs are KEPT
    (flagged), so a junk line can't silently vanish from the report.
    """
    mock_get.return_value = MagicMock(status_code=200)
    lines = [
        "https://boards.greenhouse.io/acme  # Acme",
        "",
        "# ===== heading =====",
        "https://jobs.ashbyhq.com/ramp  # Ramp",
        "https://careers.example.com/jobs",
    ]

    results = probe_feed_urls(lines)

    assert [r.kind for r in results] == ["greenhouse", "ashby", None]
    assert [r.slug for r in results] == ["acme", "ramp", None]
    assert results[2].status == "unsupported"


@patch("findajob.fetchers.feed_probe.requests.get")
def test_batch_never_raises_on_unexpected_error(mock_get):
    """A non-RequestException in the request layer must NOT escape the batch
    — it is the ultimate fail-safe for the never-block-onboarding contract.
    """
    mock_get.side_effect = ValueError("boom inside the request layer")

    results = probe_feed_urls(["https://boards.greenhouse.io/acme"])

    assert len(results) == 1
    assert results[0].status == "unreachable"


@patch("findajob.fetchers.feed_probe.requests.get")
def test_batch_offline_marks_all_unreachable(mock_get):
    """Fully offline: every line resolves to unreachable, no exception."""
    mock_get.side_effect = requests.exceptions.ConnectionError("offline")

    results = probe_feed_urls(
        [
            "https://boards.greenhouse.io/a",
            "https://jobs.ashbyhq.com/b",
            "https://jobs.lever.co/c",
        ]
    )

    assert len(results) == 3
    assert all(r.status == "unreachable" for r in results)


def test_batch_empty_input_returns_empty_list():
    assert probe_feed_urls([]) == []


@patch("findajob.fetchers.feed_probe.requests.get")
def test_batch_caps_concurrency_at_max_workers(mock_get):
    """Concurrency is bounded: with max_workers=2, no more than 2 probes are
    ever in flight at once — so a long feed list can't fan out unboundedly.
    """
    in_flight = 0
    peak = 0
    lock = threading.Lock()

    def slow(*args, **kwargs):
        nonlocal in_flight, peak
        with lock:
            in_flight += 1
            peak = max(peak, in_flight)
        time.sleep(0.05)
        with lock:
            in_flight -= 1
        return MagicMock(status_code=200)

    mock_get.side_effect = slow
    lines = [f"https://jobs.lever.co/co{i}" for i in range(6)]

    probe_feed_urls(lines, max_workers=2)

    assert peak <= 2  # the cap held
    assert peak > 1  # ...and parallelism actually happened (not serialized)


@patch("findajob.fetchers.feed_probe.requests.get")
def test_probe_sends_the_same_user_agent_as_the_adapters(mock_get):
    """No-drift extends to headers: every adapter sends a findajob User-Agent.
    If the probe sent the bare python-requests UA, an ATS that filters it would
    block the probe (-> false 'unreachable') while the real fetch succeeds.
    """
    mock_get.return_value = MagicMock(status_code=200)

    probe_feed_line("https://boards.greenhouse.io/acme")

    sent_headers = mock_get.call_args.kwargs.get("headers", {})
    assert sent_headers.get("User-Agent") == "findajob-pipeline/1.0 (personal job search tool)"


@patch("findajob.fetchers.feed_probe.requests.get")
def test_custom_timeout_is_passed_through_to_requests(mock_get):
    mock_get.return_value = MagicMock(status_code=200)

    probe_feed_line("https://boards.greenhouse.io/acme", timeout=2.5)

    assert mock_get.call_args.kwargs["timeout"] == 2.5


class _BodyForbiddenResponse:
    """A fake response that fails loudly the moment its body is touched.

    A bare MagicMock can't pin the "never read the body" half of the #1025
    contract: accessing .content / .text auto-creates child mocks and silently
    passes even if the probe downloads the body. This fake raises on every body
    accessor, so the test goes red if the probe reads what it must not. Only
    status_code (parsed from headers, allowed) is a plain attribute; close() is
    counted to assert it happens exactly once.
    """

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        self.close_calls = 0

    @property
    def content(self):
        raise AssertionError("probe must not read resp.content")

    @property
    def text(self):
        raise AssertionError("probe must not read resp.text")

    def iter_content(self, *args, **kwargs):
        raise AssertionError("probe must not stream resp.iter_content")

    def iter_lines(self, *args, **kwargs):
        raise AssertionError("probe must not stream resp.iter_lines")

    def json(self, *args, **kwargs):
        raise AssertionError("probe must not parse resp.json")

    def close(self) -> None:
        self.close_calls += 1


@patch("findajob.fetchers.feed_probe.requests.get")
def test_probe_streams_response_and_closes_without_reading_body(mock_get):
    """The probe needs only the status code, so it requests the body lazily
    (stream=True) and closes the response after reading status_code — never
    downloading the body. For Greenhouse's ?content=true endpoint that body is
    every open req's full HTML; pulling it just to classify liveness is the
    #1025 waste. The fake response raises if any body accessor is touched, so
    this pins BOTH halves of the contract: stream requested, body never read,
    connection closed exactly once.
    """
    resp = _BodyForbiddenResponse(status_code=200)
    mock_get.return_value = resp

    result = probe_feed_line("https://boards.greenhouse.io/acme")

    assert result is not None
    assert result.status == "live"  # classification unchanged
    assert result.http_status == 200
    assert mock_get.call_args.kwargs.get("stream") is True
    assert resp.close_calls == 1  # closed exactly once, no connection leak


@patch("findajob.fetchers.feed_probe.requests.get")
def test_greenhouse_eu_and_jobboards_variants_probe_the_unified_api(mock_get):
    """EU and job-boards Greenhouse URLs are valid board URLs. There is no
    separate EU API host (boards-api.eu.greenhouse.io does not resolve), so all
    variants correctly probe the unified boards-api.greenhouse.io — same host
    the adapter uses. This pins that an EU board is NOT falsely marked dead.
    """
    mock_get.return_value = MagicMock(status_code=200)
    for url, slug in [
        ("https://boards.eu.greenhouse.io/eucorp", "eucorp"),
        ("https://job-boards.greenhouse.io/jbcorp", "jbcorp"),
    ]:
        mock_get.reset_mock()
        mock_get.return_value = MagicMock(status_code=200)

        result = probe_feed_line(url)

        assert result is not None
        assert result.kind == "greenhouse"
        assert result.slug == slug
        assert result.status == "live"
        assert mock_get.call_args[0][0] == f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"


@patch("findajob.fetchers.feed_probe.requests.get")
def test_slug_with_dots_and_dashes_extracted_intact(mock_get):
    """Slugs legitimately contain dots/dashes (regex char class [A-Za-z0-9_.-]);
    they must survive into the probed URL unmangled.
    """
    mock_get.return_value = MagicMock(status_code=200)

    result = probe_feed_line("https://jobs.lever.co/my-company.io")

    assert result is not None
    assert result.slug == "my-company.io"
    assert mock_get.call_args[0][0] == "https://api.lever.co/v0/postings/my-company.io"


def test_company_name_length_boundary():
    assert is_plausible_company_name("A" * 49) is True
    assert is_plausible_company_name("A" * 50) is True
    assert is_plausible_company_name("A" * 51) is False


def test_company_name_word_count_boundary():
    assert is_plausible_company_name("one two three four five") is True  # 5 words
    assert is_plausible_company_name("one two three four five six") is True  # 6 words
    assert is_plausible_company_name("one two three four five six seven") is False  # 7 words


def test_batch_absorbs_real_invalid_timeout_without_raising():
    """The onboarding-safety guarantee, exercised against the REAL codepath:
    a genuinely invalid timeout makes urllib3 raise ValueError before any
    network call. probe_feed_urls must absorb it (degrade to unreachable),
    never raise — onboarding completion can't be blocked. No mock here on
    purpose: this is the actual ValueError path, not a simulated one.
    """
    results = probe_feed_urls(["https://boards.greenhouse.io/acme"], timeout=-1)

    assert len(results) == 1
    assert results[0].status == "unreachable"


# ───────────────────── Workday and Gem (#1506) ─────────────────────
#
# Response bodies are the ones the live endpoints returned on 2026-12-08, under
# tests/fixtures/feed_probe/: error bodies verbatim, live bodies trimmed to one
# posting with example values. The Workday probe reads only the status code, so
# its bodies are there for the record; the Gem probe's verdict comes from the body.

_FIXTURES = Path(__file__).parent / "fixtures" / "feed_probe"


def _recorded(name: str, status_code: int) -> MagicMock:
    resp = MagicMock(status_code=status_code)
    resp.json.return_value = json.loads((_FIXTURES / name).read_text())
    return resp


_WD_LINE = "https://acme.wd5.myworkdayjobs.com/External_Careers  # Acme"
_GEM_LINE = "https://jobs.gem.com/acme  # Acme"


@patch("findajob.fetchers.feed_probe.requests.post")
def test_live_workday_board_is_live_and_posts_to_the_cxs_list_endpoint(mock_post):
    mock_post.return_value = _recorded("workday_list_live.json", 200)

    result = probe_feed_line(_WD_LINE)

    assert result is not None
    assert result.status == "live"
    assert result.kind == "workday"
    assert result.slug == "acme/External_Careers"
    assert result.http_status == 200
    assert result.reason == "Working — this job board answered."
    assert result.company == "Acme"
    args, kwargs = mock_post.call_args
    assert args[0] == "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External_Careers/jobs"
    assert kwargs["json"]["limit"] == 1
    assert kwargs["headers"]["User-Agent"] == "findajob-pipeline/1.0 (personal job search tool)"
    assert kwargs["timeout"] == 8.0


@patch("findajob.fetchers.feed_probe.requests.post")
def test_workday_address_with_a_language_segment_checks_the_real_site(mock_post):
    """``/en-US/<site>`` posts to the site, not to ``en-US`` (#1525)."""
    mock_post.return_value = _recorded("workday_list_live.json", 200)

    result = probe_feed_line("https://acme.wd5.myworkdayjobs.com/en-US/External_Careers  # Acme")

    assert result is not None
    assert result.status == "live"
    assert result.slug == "acme/External_Careers"
    args, _ = mock_post.call_args
    assert args[0] == "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External_Careers/jobs"
    assert "en-US" not in args[0]


@patch("findajob.fetchers.feed_probe.requests.post")
def test_workday_404_is_a_missing_site(mock_post):
    mock_post.return_value = _recorded("workday_list_404_missing_site.json", 404)

    result = probe_feed_line(_WD_LINE)

    assert result is not None
    assert result.status == "dead"
    assert result.http_status == 404
    assert result.reason == (
        "Not found — this company has no Workday job board named 'External_Careers'. "
        "The company may have moved its board. Correct the address, or comment the line out."
    )


@patch("findajob.fetchers.feed_probe.requests.post")
def test_workday_422_is_a_missing_tenant_or_wrong_pod(mock_post):
    for fixture in ("workday_list_422_missing_tenant.json", "workday_list_422_wrong_pod.json"):
        mock_post.return_value = _recorded(fixture, 422)

        result = probe_feed_line(_WD_LINE)

        assert result is not None
        assert result.status == "dead"
        assert result.http_status == 422
        assert result.reason == (
            "Not found — Workday doesn't know the company 'acme' at this address. "
            "The company name or the number after 'wd' may be wrong. "
            "Correct the address, or comment the line out."
        )


@patch("findajob.fetchers.feed_probe.requests.post")
def test_workday_429_5xx_and_network_errors_are_couldnt_check(mock_post):
    for code in (429, 500, 503, 401):
        mock_post.return_value = MagicMock(status_code=code)
        result = probe_feed_line(_WD_LINE)
        assert result is not None
        assert result.status == "unreachable", code
        assert result.reason == "Couldn't check this board right now. Try again later."

    mock_post.side_effect = requests.exceptions.ConnectionError("dns fail")
    result = probe_feed_line(_WD_LINE)
    assert result is not None
    assert result.status == "unreachable"
    assert result.http_status is None
    assert result.reason == "Couldn't check this board right now. Try again later."


@patch("findajob.fetchers.feed_probe.requests.post")
def test_workday_address_with_a_bad_tenant_sends_no_request(mock_post):
    """The tenant becomes the request's host name. Anything but letters, digits and
    hyphens (an ``@`` would turn the tenant into userinfo, for example) is refused
    before a request is built."""
    for line in (
        "https://ev:il@acme.wd5.myworkdayjobs.com/External",
        "https://a%2fb.wd5.myworkdayjobs.com/External",
        "https://a\\b.wd5.myworkdayjobs.com/External",
        "https://acme.wd\u0661.myworkdayjobs.com/External",
    ):
        result = probe_feed_line(line)
        assert result is not None
        assert result.kind == "workday", line
        assert result.status == "dead", line
        assert result.reason == (
            "This doesn't look like a Workday job board address. Check the address, or comment the line out."
        )
    # A dotted userinfo never matches the adapter's pattern, so triage ignores it and
    # the probe reports it as unsupported, again without a request.
    result = probe_feed_line("https://evil.example@acme.wd5.myworkdayjobs.com/External")
    assert result is not None
    assert result.status == "unsupported"
    mock_post.assert_not_called()


@patch("findajob.fetchers.feed_probe.requests.post")
def test_workday_site_is_quoted_into_the_path(mock_post):
    """The site is a path segment. Quoting it keeps ``..`` or ``%`` from moving the request."""
    mock_post.return_value = _recorded("workday_list_live.json", 200)

    probe_feed_line("https://acme.wd5.myworkdayjobs.com/a%2e%2e")

    url = mock_post.call_args.args[0]
    assert url.startswith("https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/")
    assert url == "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/a%252e%252e/jobs"


@patch("findajob.fetchers.feed_probe.requests.post")
def test_live_gem_board_is_live_and_posts_the_board_list_query(mock_post):
    mock_post.return_value = _recorded("gem_board_live.json", 200)

    result = probe_feed_line(_GEM_LINE)

    assert result is not None
    assert result.status == "live"
    assert result.kind == "gem"
    assert result.slug == "acme"
    assert result.reason == "Working — this job board answered."
    args, kwargs = mock_post.call_args
    assert args[0] == "https://jobs.gem.com/api/public/graphql/batch"
    assert kwargs["json"][0]["variables"] == {"boardId": "acme"}
    assert kwargs["json"][0]["operationName"] == "JobBoardList"


@patch("findajob.fetchers.feed_probe.requests.post")
def test_live_gem_board_with_no_postings_is_still_live(mock_post):
    resp = MagicMock(status_code=200)
    resp.json.return_value = [
        {"data": {"oatsExternalJobPostings": {"jobPostings": []}, "jobBoardExternal": {"teamDisplayName": "Acme"}}}
    ]
    mock_post.return_value = resp

    result = probe_feed_line(_GEM_LINE)

    assert result is not None
    assert result.status == "live"


@patch("findajob.fetchers.feed_probe.requests.post")
def test_missing_gem_board_is_dead_although_gem_answers_200(mock_post):
    mock_post.return_value = _recorded("gem_board_missing.json", 200)

    result = probe_feed_line(_GEM_LINE)

    assert result is not None
    assert result.status == "dead"
    assert result.http_status == 200
    assert result.reason == (
        "Not found — Gem has no job board named 'acme'. "
        "The company may have moved its board. Correct the address, or comment the line out."
    )


@patch("findajob.fetchers.feed_probe.requests.post")
def test_gem_errors_and_odd_bodies_are_couldnt_check(mock_post):
    """Gem's endpoint is shared by every board, so a non-200, a GraphQL error, or a body
    of the wrong shape says nothing about this board (#1458)."""
    bad_json = MagicMock(status_code=200)
    bad_json.json.side_effect = ValueError("not json")
    graphql_error = MagicMock(status_code=200)
    graphql_error.json.return_value = [{"errors": [{"message": "boom"}]}]
    nulled_listing = MagicMock(status_code=200)
    nulled_listing.json.return_value = [{"data": {"oatsExternalJobPostings": None, "jobBoardExternal": None}}]
    not_a_list = MagicMock(status_code=200)
    not_a_list.json.return_value = {"data": {}}
    for resp in (
        MagicMock(status_code=429),
        MagicMock(status_code=502),
        bad_json,
        graphql_error,
        nulled_listing,
        not_a_list,
    ):
        mock_post.return_value = resp
        result = probe_feed_line(_GEM_LINE)
        assert result is not None
        assert result.status == "unreachable"
        assert result.reason == "Couldn't check this board right now. Try again later."

    mock_post.side_effect = requests.exceptions.Timeout("slow")
    result = probe_feed_line(_GEM_LINE)
    assert result is not None
    assert result.status == "unreachable"


@patch("findajob.fetchers.feed_probe.requests.get")
def test_unsupported_reason_names_all_five_checked_systems(mock_get):
    result = probe_feed_line("https://careers.example.com/jobs")

    assert result is not None
    assert result.status == "unsupported"
    assert result.reason == (
        "findajob can't check this kind of job board. It checks Greenhouse, Ashby, Lever, Workday "
        "and Gem boards. Comment this line out, or check whether the company posts its jobs on one of those."
    )
    mock_get.assert_not_called()
