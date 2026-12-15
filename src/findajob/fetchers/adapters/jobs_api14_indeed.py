"""JobsApi14IndeedAdapter — Indeed coverage via the jobs-api14 RapidAPI feed (#414).

The Indeed endpoint exposes no recency / experience-level / employment-type
filters (unlike LinkedIn), so the adapter compensates with two server-side
knobs:

1. sortType=date — most-recent first, daily triage captures fresh jobs.
2. countryCode from config/search_settings.yaml (default us) + the target
   location — geo-narrow.

Off-target rows that pass through are handled at the standard downstream
layers (prefilter hard-rejects + LLM scoring + feedback-loop training) —
same as every other adapter. Per-adapter title-allowlist filtering was
retired in favor of the single scoring path.

Per-page count is 20 (vs LinkedIn's 10). Description is inline in the
search response, so no separate /v2/linkedin/get-equivalent call needed.

Shares JOBS_API14_KEY / RAPIDAPI_KEY with `JobsApi14Adapter` via the
shared resolver (#414); both adapters are subscriptions on the same
RapidAPI account.
"""

from __future__ import annotations

import time
from typing import ClassVar

import requests

from findajob import search_settings
from findajob.audit import log_event
from findajob.cleaning import clean_company, clean_title
from findajob.fetchers import rapidapi_quota
from findajob.fetchers.rapidapi_quota import Purpose, RapidAPIQuotaPaused
from findajob.fetchers.rapidapi_refusal import http_status, report_key_refused
from findajob.fetchers.retry_after import retry_after_seconds

from ._keys import resolve_rapidapi_key
from ._locations import read_target_locations
from .base import LiveTestResult, QueryResult

__all__ = ("JobsApi14IndeedAdapter",)


class JobsApi14IndeedAdapter:
    """jobs-api14 /v2/indeed/search adapter, tuned for the missing-filter problem."""

    name: ClassVar[str] = "jobs-api14-indeed"
    display_name: ClassVar[str] = "Jobs API — Indeed (jobs-api14)"
    source_label: ClassVar[str] = "jobsapi_indeed"  # preserves DB row continuity
    required_env_vars: ClassVar[tuple[str, ...]] = ("RAPIDAPI_KEY", "JOBS_API14_KEY")

    _ENDPOINT: ClassVar[str] = "https://jobs-api14.p.rapidapi.com/v2/indeed/search"
    _HOST: ClassVar[str] = "jobs-api14.p.rapidapi.com"

    def is_configured(self) -> bool:
        return bool(self._api_key())

    def _api_key(self) -> str:
        return resolve_rapidapi_key("RAPIDAPI_KEY", "JOBS_API14_KEY")

    def fetch(self, queries: list[str]) -> list[dict]:
        api_key = self._api_key()
        if not api_key:
            log_event("jobsapi_indeed_error", error="No RAPIDAPI_KEY or JOBS_API14_KEY set in .env")
            return []

        locations = read_target_locations()
        rows: list[dict] = []
        try:
            self._fetch_all(api_key, queries, locations, rows)
        except RapidAPIQuotaPaused:
            # The quota guard refused a request: keep what was gathered so the other sources still run.
            pass
        return rows

    def _fetch_all(self, api_key: str, queries: list[str], locations: list[str], rows: list[dict]) -> None:
        last_loc = len(locations) - 1
        last_q = len(queries) - 1
        for loc_i, location in enumerate(locations):
            for q_i, query in enumerate(queries):
                data = self._call_with_retry(api_key, "indeed_search", self._params(query, location), query)
                if data is None:
                    if loc_i < last_loc or q_i < last_q:
                        time.sleep(0.6)
                    continue
                new_rows = self._parse_rows(data, query)
                rows.extend(new_rows)
                log_event("jobsapi_indeed_fetched", query=query, location=location, count=len(new_rows))
                if loc_i < last_loc or q_i < last_q:
                    time.sleep(0.6)

    def live_test(self, queries: list[str]) -> LiveTestResult:
        api_key = self._api_key()
        if not api_key:
            return LiveTestResult(
                ok=False,
                bucket="auth",
                per_query=[],
                auth_error="No API key configured.",
            )

        location = read_target_locations()[0]
        per_query: list[QueryResult] = []
        rate_limited = False
        for i, query in enumerate(queries):
            try:
                response = rapidapi_quota.rapidapi_get(
                    self._ENDPOINT,
                    api_key=api_key,
                    params=self._params(query, location),
                    timeout=30,
                    purpose="live_test",
                )
            except RapidAPIQuotaPaused as exc:
                if exc.reopens_on is None:
                    return LiveTestResult(ok=False, bucket="server", per_query=[], auth_error=None)
                return LiveTestResult(
                    ok=True, bucket="paused", per_query=per_query, auth_error=None, paused_until=exc.reopens_on
                )
            except requests.RequestException:
                if i == 0:
                    return LiveTestResult(
                        ok=False, bucket="network", per_query=[], auth_error="Couldn't reach the job search service."
                    )
                rate_limited = True
                break

            if response.status_code in (401, 403):
                return LiveTestResult(
                    ok=False,
                    bucket="auth",
                    per_query=[],
                    auth_error=f"HTTP {response.status_code}: invalid key or subscription not active.",
                )
            if response.status_code == 429:
                if i == 0:
                    return LiveTestResult(
                        ok=False,
                        bucket="rate_limit",
                        per_query=[],
                        auth_error="Rate limited on first call.",
                    )
                rate_limited = True
                break
            if 500 <= response.status_code < 600:
                return LiveTestResult(
                    ok=False,
                    bucket="server",
                    per_query=[],
                    auth_error=f"HTTP {response.status_code}: server error.",
                )

            try:
                data = response.json()
            except ValueError:
                return LiveTestResult(
                    ok=False,
                    bucket="server",
                    per_query=[],
                    auth_error="Invalid JSON response.",
                )

            if data.get("hasError"):
                return LiveTestResult(
                    ok=False,
                    bucket="auth",
                    per_query=[],
                    auth_error=f"API reported error: {data.get('errors')}.",
                )

            # Apply the same post-filter so live-test counts reflect what would actually ingest
            parsed = self._parse_rows(data, query)
            per_query.append(QueryResult(query=query, count=len(parsed)))

        if rate_limited:
            return LiveTestResult(ok=True, bucket="rate_limit", per_query=per_query, auth_error=None)

        total = sum(qr.count for qr in per_query)
        if total == 0:
            return LiveTestResult(ok=True, bucket="zero_rows", per_query=per_query, auth_error=None)
        if any(qr.count == 0 for qr in per_query):
            return LiveTestResult(ok=True, bucket="mixed", per_query=per_query, auth_error=None)
        return LiveTestResult(ok=True, bucket="success", per_query=per_query, auth_error=None)

    # ------------------------- internal helpers -------------------------

    def _params(self, query: str, location: str = "United States") -> dict[str, str]:
        # Indeed has no datePosted / experienceLevels / employmentTypes filters.
        # Compensating: sortType=date (recency-as-filter) + countryCode from
        # config/search_settings.yaml (default us) + location filter. The remaining off-target rows are dropped by the
        # title regex post-filter in _parse_rows.
        return {
            "query": query,
            "location": location,
            "countryCode": search_settings.load().country,
            "sortType": "date",
        }

    def _call_with_retry(
        self,
        api_key: str,
        purpose: Purpose,
        params: dict[str, str],
        query: str,
    ) -> dict | None:
        try:
            response = rapidapi_quota.rapidapi_get(
                self._ENDPOINT, api_key=api_key, params=params, timeout=30, purpose=purpose
            )
            if response.status_code == 429:
                wait = retry_after_seconds(response.headers)
                log_event("rapidapi_rate_limit", source=self.name, query=query, wait=wait)
                time.sleep(wait)
                response = rapidapi_quota.rapidapi_get(
                    self._ENDPOINT, api_key=api_key, params=params, timeout=30, purpose=purpose, retry=True
                )
            if response.status_code == 401:
                report_key_refused(self.name, response)
                return None
            response.raise_for_status()
            data = response.json()
            if data.get("hasError"):
                log_event("jobsapi_indeed_error", query=query, errors=data.get("errors"))
                return None
            return data
        except requests.RequestException as e:
            log_event("jobsapi_indeed_error", query=query, error=type(e).__name__, status=http_status(e))
            return None

    def _parse_rows(self, data: dict, query: str) -> list[dict]:
        rows: list[dict] = []
        for job in data.get("data", []) or []:
            raw_title = job.get("title", "")
            title = clean_title(raw_title)
            if not title:
                continue

            url = job.get("applyUrl", "")
            if not url:
                continue

            raw_company = job.get("company", {})
            if isinstance(raw_company, dict):
                raw_company = raw_company.get("name", "")
            company = clean_company(raw_company)

            loc = job.get("location", "")
            location = loc.get("location", "") if isinstance(loc, dict) else loc

            rows.append(
                {
                    "title": title,
                    "company": company,
                    "location": location,
                    "url": url,
                    "api_id": str(job.get("id", "")),
                    "source": self.source_label,
                    "query": query,
                    "description": job.get("description", ""),  # inline JD
                }
            )
        return rows
