"""Tests for slug-level dead job-board detection in health_check (#983, #1458).

Distinct from the source-level dead-feed check (#637, test_health_check_dead_feeds):
that one fires when an *entire* adapter (all of Greenhouse) stops producing jobs.
This one fires when a *single* feed-URL slug 404s while the rest of the source is
healthy — e.g. greenhouse/openai is dead but Greenhouse overall still returns
thousands of jobs from its other slugs, so the source-level check stays silent.

The direct-fetcher adapters (Greenhouse / Lever / Ashby) emit a
``<ats>_fetch_skip`` event with ``slug`` + ``status`` on any non-200, then
continue. Workday emits ``workday_cxs_list_skip`` (404 or 422 for a gone tenant
or site) and Gem emits ``gem_board_not_found`` (Gem answers 200 for a missing
board). We read those breadcrumbs back out of pipeline.jsonl at health-check
time and surface the dead boards (#1458). ``TestDeadBoardsFromRealAdapterEvents``
builds the events by running the real adapters against mocked HTTP.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from findajob import audit
from findajob.fetchers.adapters.gem import GemAdapter
from findajob.fetchers.adapters.workday_cxs import WorkdayCXSAdapter
from findajob.notifications import ntfy
from findajob.notifications.health_check import _dead_slug_warning, _detect_dead_slugs


def _skip(ats: str, slug: str, status: object) -> dict:
    """Build a synthetic ``<ats>_fetch_skip`` event as the adapters emit it."""
    return {"event": f"{ats}_fetch_skip", "slug": slug, "status": status}


class TestDetectDeadSlugs:
    def test_no_skips_returns_empty(self):
        """A clean run with no fetch_skip events → no dead slugs."""
        events = [
            {"event": "jobs_fetched", "adapters": {"greenhouse": 4872}},
            {"event": "pipeline_complete"},
        ]
        assert _detect_dead_slugs(events) == []

    def test_single_404_slug_is_flagged(self):
        """One Greenhouse slug 404'd → reported as ats/slug."""
        events = [_skip("greenhouse", "openai", 404)]
        assert _detect_dead_slugs(events) == ["greenhouse/openai"]

    def test_multiple_ats_slugs_collected_and_sorted(self):
        """Dead slugs across all three ATS sources, returned sorted for stable output."""
        events = [
            _skip("lever", "huggingface", 404),
            _skip("greenhouse", "openai", 404),
            _skip("ashby", "replicate", 404),
        ]
        assert _detect_dead_slugs(events) == [
            "ashby/replicate",
            "greenhouse/openai",
            "lever/huggingface",
        ]

    def test_dedup_same_slug_across_runs_counts_once(self):
        """A slug failing in several runs within the window collapses to one entry."""
        events = [
            _skip("greenhouse", "openai", 404),
            {"event": "jobs_fetched", "adapters": {"greenhouse": 4872}},
            _skip("greenhouse", "openai", 404),
            _skip("greenhouse", "openai", 404),
        ]
        assert _detect_dead_slugs(events) == ["greenhouse/openai"]

    def test_distinct_slugs_same_ats_both_kept(self):
        """Two different slugs under one ATS are distinct dead feeds."""
        events = [
            _skip("greenhouse", "openai", 404),
            _skip("greenhouse", "anthropic", 404),
        ]
        assert _detect_dead_slugs(events) == [
            "greenhouse/anthropic",
            "greenhouse/openai",
        ]

    def test_non_404_status_ignored(self):
        """A 500 / 429 / 403 skip is transient or rate-limit, not a stale slug → ignored."""
        events = [
            _skip("greenhouse", "openai", 500),
            _skip("ashby", "replicate", 429),
            _skip("lever", "stripe", 403),
        ]
        assert _detect_dead_slugs(events) == []

    def test_non_int_status_ignored(self):
        """Lever's ``status='unexpected_format'`` is a parse failure, not a 404 → ignored."""
        events = [_skip("lever", "huggingface", "unexpected_format")]
        assert _detect_dead_slugs(events) == []

    def test_slugless_fetch_skip_ignored(self):
        """API sources (remote_ok/remotive/jobicy) emit *_fetch_skip without a slug.

        These are not ATS feed-URL slugs — they must not appear in the warning,
        and a missing ``slug`` key must not raise.
        """
        events = [
            {"event": "remote_ok_fetch_skip", "status": 404},
            {"event": "himalayas_fetch_skip", "offset": 100, "status": 404},
            {"event": "algora_fetch_skip", "org": "acme", "status": 404},
        ]
        assert _detect_dead_slugs(events) == []

    def test_real_404_kept_alongside_slugless_and_non_404(self):
        """End-to-end mix: only the slug-bearing 404 survives the filters."""
        events = [
            _skip("greenhouse", "openai", 404),  # kept
            _skip("ashby", "replicate", 500),  # non-404, dropped
            {"event": "remote_ok_fetch_skip", "status": 404},  # slugless, dropped
            _skip("lever", "huggingface", "unexpected_format"),  # non-int, dropped
            {"event": "jobs_fetched", "adapters": {"greenhouse": 4872}},  # unrelated
        ]
        assert _detect_dead_slugs(events) == ["greenhouse/openai"]

    def test_blank_slug_ignored(self):
        """Defensive: an empty-string slug is not a real feed and must not be reported."""
        events = [_skip("greenhouse", "", 404)]
        assert _detect_dead_slugs(events) == []

    def test_non_string_event_does_not_crash(self):
        """A corrupt pipeline.jsonl line with a non-string ``event`` must not crash.

        ``cmd_health_check`` runs the whole daily report through this helper with
        no try/except, so a single malformed line raising AttributeError would
        take down every other check (triage-ran, watchdog, queue health) too.
        """
        events = [
            {"event": None, "slug": "x", "status": 404},
            {"event": 123, "slug": "y", "status": 404},
            {"event": ["greenhouse_fetch_skip"], "slug": "z", "status": 404},
        ]
        assert _detect_dead_slugs(events) == []

    def test_missing_event_key_ignored(self):
        """An event dict with no ``event`` key is skipped, not matched."""
        assert _detect_dead_slugs([{"slug": "openai", "status": 404}]) == []

    def test_bare_fetch_skip_suffix_yields_no_empty_ats(self):
        """An event literally named ``_fetch_skip`` must not produce a ``/slug`` entry."""
        events = [{"event": "_fetch_skip", "slug": "openai", "status": 404}]
        assert _detect_dead_slugs(events) == []


class TestDeadSlugsFromPipelineJsonl:
    """AC1/AC4: read a synthetic pipeline.jsonl back through recent_log_events.

    Exercises the real file-read + 25h cutoff path the production check depends
    on, not just the pure detector — a stale (>25h) 404 must be excluded.
    """

    def test_detects_in_window_404s_and_excludes_stale(self, tmp_path, monkeypatch):
        now = datetime.now(UTC)
        recent = (now - timedelta(hours=2)).isoformat()
        stale = (now - timedelta(hours=30)).isoformat()  # outside the 25h window

        lines = [
            {"ts": recent, "event": "greenhouse_fetch_skip", "slug": "openai", "status": 404},
            {"ts": recent, "event": "ashby_fetch_skip", "slug": "replicate", "status": 500},  # non-404
            {"ts": recent, "event": "remote_ok_fetch_skip", "status": 404},  # slugless
            {"ts": recent, "event": "jobs_fetched", "adapters": {"greenhouse": 4872}},
            {"ts": stale, "event": "lever_fetch_skip", "slug": "huggingface", "status": 404},  # too old
        ]
        log_path = tmp_path / "pipeline.jsonl"
        log_path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
        monkeypatch.setattr(ntfy, "LOG_PATH", str(log_path))

        events = ntfy.recent_log_events(hours=25)
        assert _detect_dead_slugs(events) == ["greenhouse/openai"]

    def test_missing_log_file_is_clean(self, tmp_path, monkeypatch):
        """No pipeline.jsonl yet (fresh install) → no events, no dead slugs, no raise."""
        monkeypatch.setattr(ntfy, "LOG_PATH", str(tmp_path / "does_not_exist.jsonl"))
        assert _detect_dead_slugs(ntfy.recent_log_events(hours=25)) == []


class TestDeadSlugWarning:
    """The operator-facing WARN line — capped to the first ~5 like the other checks."""

    def test_empty_returns_none(self):
        """No dead slugs → no WARN line appended."""
        assert _dead_slug_warning([]) is None

    def test_mixed_ats_plural_line(self):
        assert _dead_slug_warning(["gem/acme", "greenhouse/acme", "workday/acme"]) == (
            "WARN: 3 job boards not found in the last search: gem/acme, greenhouse/acme, workday/acme"
        )

    def test_single_slug_line(self):
        assert (
            _dead_slug_warning(["greenhouse/acme"]) == "WARN: 1 job board not found in the last search: greenhouse/acme"
        )

    def test_lists_all_when_five_or_fewer(self):
        slugs = ["ashby/replicate", "greenhouse/openai", "lever/huggingface"]
        assert _dead_slug_warning(slugs) == (
            "WARN: 3 job boards not found in the last search: ashby/replicate, greenhouse/openai, lever/huggingface"
        )

    def test_caps_list_at_five_but_count_is_total(self):
        """>5 dead slugs: count reflects the true total, only first 5 are named."""
        slugs = [f"greenhouse/co{i}" for i in range(7)]
        msg = _dead_slug_warning(slugs)
        assert msg is not None
        assert msg.startswith("WARN: 7 job boards not found in the last search: ")
        assert "greenhouse/co0" in msg
        assert "greenhouse/co4" in msg
        assert "greenhouse/co5" not in msg
        assert "greenhouse/co6" not in msg
        listed = msg.split("last search: ", 1)[1]
        assert len(listed.split(", ")) == 5


class TestDetectDeadWorkdayAndGem:
    """Hand-built events for the Workday and Gem branches (#1458)."""

    def test_workday_404_and_422_flagged(self):
        events = [
            {"event": "workday_cxs_list_skip", "tenant": "acme", "site": "Careers", "status": 404},
            {"event": "workday_cxs_list_skip", "tenant": "examplecorp", "site": "Jobs", "status": 422},
        ]
        assert _detect_dead_slugs(events) == ["workday/acme", "workday/examplecorp"]

    def test_workday_tenant_with_two_dead_sites_listed_once(self):
        events = [
            {"event": "workday_cxs_list_skip", "tenant": "acme", "site": "Careers", "status": 404},
            {"event": "workday_cxs_list_skip", "tenant": "acme", "site": "Jobs", "status": 422},
        ]
        assert _detect_dead_slugs(events) == ["workday/acme"]

    def test_workday_transient_statuses_ignored(self):
        events = [
            {"event": "workday_cxs_list_skip", "tenant": "acme", "site": "Careers", "status": 429},
            {"event": "workday_cxs_list_skip", "tenant": "acme", "site": "Careers", "status": 500},
            {"event": "workday_cxs_list_skip", "tenant": "acme", "site": "Careers", "status": "422"},
        ]
        assert _detect_dead_slugs(events) == []

    def test_workday_bad_tenant_ignored(self):
        events = [
            {"event": "workday_cxs_list_skip", "site": "Careers", "status": 404},
            {"event": "workday_cxs_list_skip", "tenant": "", "status": 404},
            {"event": "workday_cxs_list_skip", "tenant": 7, "status": 404},
            {"event": "workday_cxs_list_skip", "tenant": ["acme"], "status": 422},
        ]
        assert _detect_dead_slugs(events) == []

    def test_gem_board_not_found_flagged_and_deduped(self):
        events = [
            {"event": "gem_board_not_found", "slug": "acme"},
            {"event": "gem_board_not_found", "slug": "acme"},
        ]
        assert _detect_dead_slugs(events) == ["gem/acme"]

    def test_gem_bad_slug_ignored(self):
        events = [
            {"event": "gem_board_not_found"},
            {"event": "gem_board_not_found", "slug": ""},
            {"event": "gem_board_not_found", "slug": None},
            {"event": "gem_board_not_found", "slug": 5},
        ]
        assert _detect_dead_slugs(events) == []

    def test_gem_graphql_skip_never_counted(self):
        events = [
            {"event": "gem_graphql_skip", "operation": "JobBoardList", "status": 404},
            {"event": "gem_graphql_skip", "slug": "acme", "status": 404},
        ]
        assert _detect_dead_slugs(events) == []


_WORKDAY_422_BODY = {
    "errorCode": "HTTP_422",
    "errorCaseId": "3BA289MXCSORA3",
    "httpStatus": 422,
    "message": "",
    "messageParams": {},
}


def _http(status: int, body: object = None) -> MagicMock:
    resp = MagicMock(status_code=status)
    resp.json.return_value = body
    return resp


def _gem_list(board: dict | None, postings: list[dict]) -> MagicMock:
    return _http(
        200,
        [{"data": {"oatsExternalJobPostings": {"jobPostings": postings}, "jobBoardExternal": board}}],
    )


class TestDeadBoardsFromRealAdapterEvents:
    """Run the real adapters against mocked HTTP and read their events back.

    The detector is only worth anything if it matches what the adapters
    actually write, so nothing here is a hand-written event dict.
    """

    @pytest.fixture
    def events_for(self, tmp_path: Path, monkeypatch):
        log_path = tmp_path / "pipeline.jsonl"
        monkeypatch.setattr(audit, "LOG_PATH", str(log_path))
        monkeypatch.setattr(ntfy, "LOG_PATH", str(log_path))
        monkeypatch.setattr("findajob.fetchers.adapters.gem.time.sleep", lambda _s: None)
        monkeypatch.setattr("findajob.fetchers.adapters.workday_cxs.time.sleep", lambda _s: None)
        feeds = tmp_path / "feed_urls.txt"

        def _run(adapter_cls, module: str, url: str, responses: list[MagicMock]) -> list[dict]:
            feeds.write_text(url + "\n")
            with patch(f"findajob.fetchers.adapters.{module}.requests.post", side_effect=responses):
                adapter_cls(feed_urls_path=str(feeds)).fetch([])
            return ntfy.recent_log_events(hours=25)

        return _run

    def _workday(self, events_for, status: int, body: object = None) -> list[dict]:
        return events_for(
            WorkdayCXSAdapter,
            "workday_cxs",
            "https://acme.wd5.myworkdayjobs.com/Careers",
            [_http(status, body)],
        )

    def test_workday_404_flagged(self, events_for):
        assert _detect_dead_slugs(self._workday(events_for, 404)) == ["workday/acme"]

    def test_workday_422_flagged(self, events_for):
        assert _detect_dead_slugs(self._workday(events_for, 422, _WORKDAY_422_BODY)) == ["workday/acme"]

    def test_workday_429_not_flagged(self, events_for):
        assert _detect_dead_slugs(self._workday(events_for, 429)) == []

    def test_workday_200_with_zero_postings_not_flagged(self, events_for):
        events = self._workday(events_for, 200, {"jobPostings": [], "total": 0})
        assert _detect_dead_slugs(events) == []

    def test_gem_null_board_flagged(self, events_for):
        events = events_for(
            GemAdapter,
            "gem",
            "https://jobs.gem.com/acme",
            [_gem_list(None, [])],
        )
        assert _detect_dead_slugs(events) == ["gem/acme"]

    def test_gem_live_board_with_zero_postings_not_flagged(self, events_for):
        events = events_for(
            GemAdapter,
            "gem",
            "https://jobs.gem.com/acme",
            [_gem_list({"teamDisplayName": "Acme"}, [])],
        )
        assert _detect_dead_slugs(events) == []

    def test_gem_partial_graphql_error_not_flagged(self, events_for):
        """A server fault that nulls both fields is not the missing-board shape."""
        body = [
            {
                "errors": [{"message": "internal"}],
                "data": {"oatsExternalJobPostings": None, "jobBoardExternal": None},
            }
        ]
        events = events_for(GemAdapter, "gem", "https://jobs.gem.com/acme", [_http(200, body)])
        assert _detect_dead_slugs(events) == []

    def test_gem_endpoint_non_200_not_flagged(self, events_for):
        events = events_for(GemAdapter, "gem", "https://jobs.gem.com/acme", [_http(503)])
        assert any(e["event"] == "gem_graphql_skip" for e in events)
        assert _detect_dead_slugs(events) == []

    def test_gem_detail_call_failure_on_live_board_not_flagged(self, events_for):
        posting = {"extId": "abc", "title": "Engineer", "locations": []}
        events = events_for(
            GemAdapter,
            "gem",
            "https://jobs.gem.com/acme",
            [_gem_list({"teamDisplayName": "Acme"}, [posting]), _http(503)],
        )
        assert any(e["event"] == "gem_graphql_skip" for e in events)
        assert _detect_dead_slugs(events) == []

    def test_gem_board_not_found_is_not_a_health_check_error(self, events_for):
        """The ERRORS check counts an ``error`` in the name or an error/exception/failed field."""
        events = events_for(GemAdapter, "gem", "https://jobs.gem.com/acme", [_gem_list(None, [])])
        (event,) = [e for e in events if e["event"] == "gem_board_not_found"]
        assert event["slug"] == "acme"
        assert "error" not in event["event"]
        assert not any(k in event for k in ("error", "exception", "failed"))
