"""GemAdapter — Gem GraphQL board-feed ingestion (#249)."""

from __future__ import annotations

import re
import time
from typing import ClassVar

import requests

from findajob.audit import log_event
from findajob.cleaning import clean_company, clean_title

from ._slugs import _parse_feed_slugs
from .base import BoardReport, LiveTestResult, QueryResult, build_board_report, was_redirected

_LIST_QUERY = """\
query JobBoardList($boardId: String!) {
  oatsExternalJobPostings(boardId: $boardId) {
    jobPostings {
      extId
      title
      locations {
        name
        city
        isoCountry
        isRemote
      }
      job {
        locationType
        employmentType
      }
    }
  }
  jobBoardExternal(vanityUrlPath: $boardId) {
    teamDisplayName
  }
}"""

_DETAIL_QUERY = """\
query ExternalJobPostingQuery($boardId: String!, $extId: String!) {
  oatsExternalJobPosting(boardId: $boardId, extId: $extId) {
    title
    descriptionHtml
    extId
    locations {
      name
      city
      isoCountry
      isRemote
    }
    job {
      locationType
      employmentType
      teamDisplayName
    }
  }
}"""


class GemAdapter:
    """Gem board-feed ingestion via public GraphQL batch endpoint.

    Gem is a board-feed source — ``queries`` on fetch() / live_test() is
    ignored. Slugs are parsed from config/feed_urls.txt; two phases per
    slug: one list call, then one detail call per posting (description is
    not on the list response). No auth required.
    """

    name: ClassVar[str] = "gem"
    display_name: ClassVar[str] = "Gem boards"
    source_label: ClassVar[str] = "gem_graphql"
    required_env_vars: ClassVar[tuple[str, ...]] = ()

    _SLUG_RE: ClassVar[re.Pattern] = re.compile(r"jobs\.gem\.com/([A-Za-z0-9_.-]+)")
    _ENDPOINT: ClassVar[str] = "https://jobs.gem.com/api/public/graphql/batch"
    _JOB_URL_TEMPLATE: ClassVar[str] = "https://jobs.gem.com/{slug}/{ext_id}"
    _PER_BOARD_CAP: ClassVar[int] = 500
    _UA: ClassVar[str] = "findajob-pipeline/1.0 (personal job search tool)"

    def __init__(self, feed_urls_path: str | None = None) -> None:
        if feed_urls_path is None:
            from findajob.paths import BASE

            feed_urls_path = f"{BASE}/config/feed_urls.txt"
        self._feed_urls_path = feed_urls_path
        self.board_reports: list[BoardReport] = []

    def _parse_feeds(self) -> list[tuple[str, str]]:
        return _parse_feed_slugs(self._feed_urls_path, self._SLUG_RE)

    def is_configured(self) -> bool:
        return bool(self._parse_feeds())

    def _graphql(self, operation: str, query: str, variables: dict, timeout: int = 15) -> dict | None:
        item, _ = self._graphql_item(operation, query, variables, timeout)
        return None if item is None else item.get("data")

    def _graphql_item(self, operation: str, query: str, variables: dict, timeout: int) -> tuple[dict | None, bool]:
        """The answer to one operation, whole, so a caller can see ``errors`` beside ``data``.

        The flag says whether the request was redirected.
        """
        payload = [{"operationName": operation, "variables": variables, "query": query}]
        headers = {"Content-Type": "application/json", "User-Agent": self._UA}
        try:
            resp = requests.post(self._ENDPOINT, json=payload, headers=headers, timeout=timeout)
        except Exception as e:  # noqa: BLE001
            log_event("gem_graphql_error", operation=operation, error=str(e))
            return None, False
        if resp.status_code != 200:
            log_event("gem_graphql_skip", operation=operation, status=resp.status_code)
            return None, False
        try:
            batch = resp.json()
        except ValueError:
            log_event("gem_graphql_invalid_json", operation=operation)
            return None, False
        if not isinstance(batch, list) or not batch:
            return None, False
        item = batch[0]
        if "errors" in item and not item.get("data"):
            log_event("gem_graphql_errors", operation=operation, errors=str(item["errors"][:1]))
            return None, False
        return item, was_redirected(resp)

    def fetch(self, queries: list[str]) -> list[dict]:
        del queries
        jobs: list[dict] = []
        self.board_reports = []
        for slug, display_name in self._parse_feeds():
            jobs.extend(self._fetch_board(slug, display_name))
        return jobs

    def _fetch_board(self, slug: str, display_name_override: str) -> list[dict]:
        item, redirected = self._graphql_item("JobBoardList", _LIST_QUERY, {"boardId": slug}, timeout=30)
        data = None if item is None else item.get("data")
        if item is None or data is None:
            return []

        postings = (data.get("oatsExternalJobPostings") or {}).get("jobPostings") or []
        if self._is_missing_board(data):
            # Gem answers HTTP 200 for a board that does not exist: an empty
            # postings list and a null board record. The health check reads
            # this event (#1458).
            log_event("gem_board_not_found", slug=slug)
            return []
        api_company = (data.get("jobBoardExternal") or {}).get("teamDisplayName") or ""
        has_explicit_override = display_name_override != slug.title()
        company = clean_company(
            display_name_override if has_explicit_override else (api_company or display_name_override)
        )

        whole = not redirected and not item.get("errors") and len(postings) <= self._PER_BOARD_CAP
        urls = [self._posting_url(slug, p) for p in postings]
        self.board_reports.append(build_board_report(f"{self.source_label}/{slug}", urls, whole=whole))

        rows: list[dict] = []
        for posting in postings[: self._PER_BOARD_CAP]:
            url = self._posting_url(slug, posting)
            if url is None:
                continue
            ext_id = posting["extId"]

            detail_data = self._graphql(
                "ExternalJobPostingQuery",
                _DETAIL_QUERY,
                {"boardId": slug, "extId": ext_id},
            )
            detail = (detail_data or {}).get("oatsExternalJobPosting") or {}

            listed = detail.get("locations") or posting.get("locations")
            locations = [loc for loc in listed if isinstance(loc, dict)] if isinstance(listed, list) else []
            location = self._extract_location(locations)

            rows.append(
                {
                    "title": clean_title(detail.get("title") or posting.get("title", "")),
                    "company": company,
                    "url": url,
                    "location": location,
                    "other_locations": [self._extract_location([loc]) for loc in locations[1:]],
                    "source": self.source_label,
                    "description": detail.get("descriptionHtml", ""),
                }
            )
            time.sleep(0.5)

        log_event("gem_fetch", slug=slug, count=len(rows))
        return rows

    def _posting_url(self, slug: str, posting: object) -> str | None:
        """The address of one listed posting, or None when it has no usable id."""
        ext_id = posting.get("extId") if isinstance(posting, dict) else None
        if not isinstance(ext_id, str) or not ext_id.strip():
            return None
        return self._JOB_URL_TEMPLATE.format(slug=slug, ext_id=ext_id)

    @staticmethod
    def _is_missing_board(data: dict) -> bool:
        """True only for the exact shape Gem returns for a board that does not exist.

        That shape is a postings object holding an empty list, plus a board record
        that is present and null. A server fault that nulls the postings object
        itself is not this shape, so it is not reported as a missing board.
        """
        listing = data.get("oatsExternalJobPostings")
        return (
            isinstance(listing, dict)
            and listing.get("jobPostings") == []
            and "jobBoardExternal" in data
            and data["jobBoardExternal"] is None
        )

    @staticmethod
    def _extract_location(locations: list[dict]) -> str:
        if not locations:
            return ""
        loc = locations[0]
        if loc.get("isRemote"):
            return "Remote"
        parts = [loc.get("city", ""), loc.get("name", "")]
        return next((p for p in parts if p), "")

    def live_test(self, queries: list[str]) -> LiveTestResult:
        del queries
        feeds = self._parse_feeds()
        if not feeds:
            return LiveTestResult(
                ok=False,
                bucket="auth",
                per_query=[],
                auth_error="No Gem URLs configured in feed_urls.txt.",
            )
        slug, _display_name = feeds[0]
        payload = [{"operationName": "JobBoardList", "variables": {"boardId": slug}, "query": _LIST_QUERY}]
        headers = {"Content-Type": "application/json", "User-Agent": self._UA}
        try:
            resp = requests.post(self._ENDPOINT, json=payload, headers=headers, timeout=15)
        except requests.RequestException as e:
            return LiveTestResult(ok=False, bucket="network", per_query=[], auth_error=str(e))
        if resp.status_code != 200:
            return LiveTestResult(
                ok=False,
                bucket="server",
                per_query=[],
                auth_error=f"HTTP {resp.status_code}: server error.",
            )
        try:
            batch = resp.json()
        except ValueError:
            return LiveTestResult(ok=False, bucket="server", per_query=[], auth_error="Invalid JSON response.")
        if not isinstance(batch, list) or not batch:
            return LiveTestResult(ok=False, bucket="server", per_query=[], auth_error="Unexpected response shape.")
        item = batch[0]
        if "errors" in item and not item.get("data"):
            return LiveTestResult(
                ok=False,
                bucket="server",
                per_query=[],
                auth_error="GraphQL request returned errors.",
            )
        data = item.get("data") or {}
        if self._is_missing_board(data):
            # Gem answers 200 for a missing board; that is not a working feed (#1506).
            return LiveTestResult(
                ok=False,
                bucket="auth",
                per_query=[],
                auth_error=f"Gem board '{slug}' not found.",
            )
        postings = (data.get("oatsExternalJobPostings") or {}).get("jobPostings") or []
        count = len(postings)
        per_query = [QueryResult(query=slug, count=count)]
        if count > 0:
            return LiveTestResult(ok=True, bucket="success", per_query=per_query, auth_error=None)
        return LiveTestResult(ok=True, bucket="zero_rows", per_query=per_query, auth_error=None)
