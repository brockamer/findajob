"""The dead/answered rule and the map from a board to its feed line (#983, #1458, #1473).

The detection tests were moved here from ``test_health_check_dead_slugs.py``
when the rule moved to ``findajob.fetchers.board_health``.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from findajob import audit
from findajob.fetchers.adapters.gem import GemAdapter
from findajob.fetchers.adapters.workday_cxs import WorkdayCXSAdapter
from findajob.fetchers.board_health import (
    BoardRef,
    detect_dead_boards,
    events_since,
    feed_urls_lock,
    feed_urls_path,
    first_lines,
    listed_addresses,
    parse_feed_lines,
    run_outcomes,
)


def _labels(events: list[dict]) -> list[str]:
    return [b.label for b in detect_dead_boards(events)]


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
        assert _labels(events) == []

    def test_single_404_slug_is_flagged(self):
        """One Greenhouse slug 404'd → reported as ats/slug."""
        events = [_skip("greenhouse", "acme", 404)]
        assert _labels(events) == ["greenhouse/acme"]

    def test_multiple_ats_slugs_collected_and_sorted(self):
        """Dead slugs across all three ATS sources, returned sorted for stable output."""
        events = [
            _skip("lever", "example-corp", 404),
            _skip("greenhouse", "acme", 404),
            _skip("ashby", "widgetco", 404),
        ]
        assert _labels(events) == [
            "ashby/widgetco",
            "greenhouse/acme",
            "lever/example-corp",
        ]

    def test_dedup_same_slug_across_runs_counts_once(self):
        """A slug failing in several runs within the window collapses to one entry."""
        events = [
            _skip("greenhouse", "acme", 404),
            {"event": "jobs_fetched", "adapters": {"greenhouse": 4872}},
            _skip("greenhouse", "acme", 404),
            _skip("greenhouse", "acme", 404),
        ]
        assert _labels(events) == ["greenhouse/acme"]

    def test_distinct_slugs_same_ats_both_kept(self):
        """Two different slugs under one ATS are distinct dead feeds."""
        events = [
            _skip("greenhouse", "acme", 404),
            _skip("greenhouse", "gadgetco", 404),
        ]
        assert _labels(events) == [
            "greenhouse/acme",
            "greenhouse/gadgetco",
        ]

    def test_non_404_status_ignored(self):
        """A 500 / 429 / 403 skip is transient or rate-limit, not a stale slug → ignored."""
        events = [
            _skip("greenhouse", "acme", 500),
            _skip("ashby", "widgetco", 429),
            _skip("lever", "gadgetco", 403),
        ]
        assert _labels(events) == []

    def test_non_int_status_ignored(self):
        """Lever's ``status='unexpected_format'`` is a parse failure, not a 404 → ignored."""
        events = [_skip("lever", "example-corp", "unexpected_format")]
        assert _labels(events) == []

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
        assert _labels(events) == []

    def test_real_404_kept_alongside_slugless_and_non_404(self):
        """End-to-end mix: only the slug-bearing 404 survives the filters."""
        events = [
            _skip("greenhouse", "acme", 404),  # kept
            _skip("ashby", "widgetco", 500),  # non-404, dropped
            {"event": "remote_ok_fetch_skip", "status": 404},  # slugless, dropped
            _skip("lever", "example-corp", "unexpected_format"),  # non-int, dropped
            {"event": "jobs_fetched", "adapters": {"greenhouse": 4872}},  # unrelated
        ]
        assert _labels(events) == ["greenhouse/acme"]

    def test_blank_slug_ignored(self):
        """Defensive: an empty-string slug is not a real feed and must not be reported."""
        events = [_skip("greenhouse", "", 404)]
        assert _labels(events) == []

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
        assert _labels(events) == []

    def test_missing_event_key_ignored(self):
        """An event dict with no ``event`` key is skipped, not matched."""
        assert _labels([{"slug": "acme", "status": 404}]) == []

    def test_bare_fetch_skip_suffix_yields_no_empty_ats(self):
        """An event literally named ``_fetch_skip`` must not produce a ``/slug`` entry."""
        events = [{"event": "_fetch_skip", "slug": "acme", "status": 404}]
        assert _labels(events) == []


class TestEventsSince:
    """AC1/AC4: read a synthetic pipeline.jsonl back through events_since.

    Exercises the real file-read + 25h cutoff path the production check depends
    on, not just the pure detector — a stale (>25h) 404 must be excluded.
    """

    def test_detects_in_window_404s_and_excludes_stale(self, tmp_path, monkeypatch):
        now = datetime.now(UTC)
        recent = (now - timedelta(hours=2)).isoformat()
        stale = (now - timedelta(hours=30)).isoformat()  # outside the 25h window

        lines = [
            {"ts": recent, "event": "greenhouse_fetch_skip", "slug": "acme", "status": 404},
            {"ts": recent, "event": "ashby_fetch_skip", "slug": "widgetco", "status": 500},  # non-404
            {"ts": recent, "event": "remote_ok_fetch_skip", "status": 404},  # slugless
            {"ts": recent, "event": "jobs_fetched", "adapters": {"greenhouse": 4872}},
            {"ts": stale, "event": "lever_fetch_skip", "slug": "example-corp", "status": 404},  # too old
        ]
        log_path = tmp_path / "pipeline.jsonl"
        log_path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
        monkeypatch.setattr(audit, "LOG_PATH", str(log_path))

        cutoff = (now - timedelta(hours=25)).isoformat()
        events = events_since(cutoff)
        assert _labels(events) == ["greenhouse/acme"]

    def test_missing_log_file_is_clean(self, tmp_path, monkeypatch):
        """No pipeline.jsonl yet (fresh install) → no events, no dead slugs, no raise."""
        monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "does_not_exist.jsonl"))
        assert _labels(events_since("")) == []

    def test_bad_json_lines_are_skipped(self, tmp_path, monkeypatch):
        log_path = tmp_path / "pipeline.jsonl"
        good = {"ts": "2026-12-09T00:00:00+00:00", "event": "greenhouse_fetch_skip", "slug": "acme", "status": 404}
        log_path.write_text("not json\n" + json.dumps(good) + "\n[1, 2]\n")
        monkeypatch.setattr(audit, "LOG_PATH", str(log_path))
        assert events_since("2026-12-09") == [good]

    def test_invalid_utf8_byte_does_not_raise(self, tmp_path, monkeypatch):
        log_path = tmp_path / "pipeline.jsonl"
        good = {"ts": "2026-12-09T00:00:00+00:00", "event": "greenhouse_fetch_skip", "slug": "acme", "status": 404}
        log_path.write_bytes(
            b'{"ts": "2026-12-09T00:00:00+00:00", "event": "\xff"}\n' + json.dumps(good).encode() + b"\n"
        )
        monkeypatch.setattr(audit, "LOG_PATH", str(log_path))
        assert good in events_since("2026-12-09")

    def test_explicit_path_wins(self, tmp_path):
        log_path = tmp_path / "other.jsonl"
        event = {"ts": "2026-12-09T00:00:00+00:00", "event": "x"}
        log_path.write_text(json.dumps(event) + "\n")
        assert events_since("2026-12-09", str(log_path)) == [event]


class TestDetectDeadWorkdayAndGem:
    """Hand-built events for the Workday and Gem branches (#1458)."""

    def test_workday_404_and_422_flagged(self):
        events = [
            {"event": "workday_cxs_list_skip", "tenant": "acme", "site": "Careers", "status": 404},
            {"event": "workday_cxs_list_skip", "tenant": "examplecorp", "site": "Jobs", "status": 422},
        ]
        assert _labels(events) == ["workday/acme/Careers", "workday/examplecorp/Jobs"]

    def test_workday_tenant_with_two_dead_sites_is_two_boards(self):
        events = [
            {"event": "workday_cxs_list_skip", "tenant": "acme", "site": "Careers", "status": 404},
            {"event": "workday_cxs_list_skip", "tenant": "acme", "site": "Jobs", "status": 422},
        ]
        assert _labels(events) == ["workday/acme/Careers", "workday/acme/Jobs"]

    def test_workday_transient_statuses_ignored(self):
        events = [
            {"event": "workday_cxs_list_skip", "tenant": "acme", "site": "Careers", "status": 429},
            {"event": "workday_cxs_list_skip", "tenant": "acme", "site": "Careers", "status": 500},
            {"event": "workday_cxs_list_skip", "tenant": "acme", "site": "Careers", "status": "422"},
        ]
        assert _labels(events) == []

    def test_workday_bad_tenant_ignored(self):
        events = [
            {"event": "workday_cxs_list_skip", "site": "Careers", "status": 404},
            {"event": "workday_cxs_list_skip", "tenant": "", "site": "Careers", "status": 404},
            {"event": "workday_cxs_list_skip", "tenant": 7, "site": "Careers", "status": 404},
            {"event": "workday_cxs_list_skip", "tenant": ["acme"], "site": "Careers", "status": 422},
        ]
        assert _labels(events) == []

    def test_workday_bad_site_ignored(self):
        events = [
            {"event": "workday_cxs_list_skip", "tenant": "acme", "status": 404},
            {"event": "workday_cxs_list_skip", "tenant": "acme", "site": "", "status": 404},
            {"event": "workday_cxs_list_skip", "tenant": "acme", "site": 7, "status": 404},
            {"event": "workday_cxs_list_skip", "tenant": "acme", "site": ["Careers"], "status": 422},
        ]
        assert _labels(events) == []

    def test_site_less_and_sited_workday_boards_sort_without_raising(self):
        """A generic ``workday_fetch_skip`` makes a BoardRef with no site; sorting must not raise."""
        events = [
            {"event": "workday_cxs_list_skip", "tenant": "acme", "site": "Careers", "status": 404},
            {"event": "workday_fetch_skip", "slug": "acme", "status": 404},
        ]
        assert _labels(events) == ["workday/acme", "workday/acme/Careers"]

    def test_gem_board_not_found_flagged_and_deduped(self):
        events = [
            {"event": "gem_board_not_found", "slug": "acme"},
            {"event": "gem_board_not_found", "slug": "acme"},
        ]
        assert _labels(events) == ["gem/acme"]

    def test_gem_bad_slug_ignored(self):
        events = [
            {"event": "gem_board_not_found"},
            {"event": "gem_board_not_found", "slug": ""},
            {"event": "gem_board_not_found", "slug": None},
            {"event": "gem_board_not_found", "slug": 5},
        ]
        assert _labels(events) == []

    def test_gem_graphql_skip_never_counted(self):
        events = [
            {"event": "gem_graphql_skip", "operation": "JobBoardList", "status": 404},
            {"event": "gem_graphql_skip", "slug": "acme", "status": 404},
        ]
        assert _labels(events) == []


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


@pytest.fixture
def events_for(tmp_path: Path, monkeypatch):
    log_path = tmp_path / "pipeline.jsonl"
    monkeypatch.setattr(audit, "LOG_PATH", str(log_path))
    monkeypatch.setattr("findajob.fetchers.adapters.gem.time.sleep", lambda _s: None)
    monkeypatch.setattr("findajob.fetchers.adapters.workday_cxs.time.sleep", lambda _s: None)
    feeds = tmp_path / "feed_urls.txt"

    def _run(adapter_cls, module: str, url: str, responses: list[MagicMock]) -> list[dict]:
        feeds.write_text(url + "\n")
        with patch(f"findajob.fetchers.adapters.{module}.requests.post", side_effect=responses):
            adapter_cls(feed_urls_path=str(feeds)).fetch([])
        return events_since("")

    return _run


def _workday_events(events_for, status: int, body: object = None) -> list[dict]:
    return events_for(
        WorkdayCXSAdapter,
        "workday_cxs",
        "https://acme.wd5.myworkdayjobs.com/Careers",
        [_http(status, body)],
    )


class TestDeadBoardsFromRealAdapterEvents:
    """Run the real adapters against mocked HTTP and read their events back.

    The detector is only worth anything if it matches what the adapters
    actually write, so nothing here is a hand-written event dict.
    """

    def test_workday_404_flagged(self, events_for):
        assert _labels(_workday_events(events_for, 404)) == ["workday/acme/Careers"]

    def test_workday_422_flagged(self, events_for):
        assert _labels(_workday_events(events_for, 422, _WORKDAY_422_BODY)) == ["workday/acme/Careers"]

    def test_workday_429_not_flagged(self, events_for):
        assert _labels(_workday_events(events_for, 429)) == []

    def test_workday_200_with_zero_postings_not_flagged(self, events_for):
        events = _workday_events(events_for, 200, {"jobPostings": [], "total": 0})
        assert _labels(events) == []

    def test_gem_null_board_flagged(self, events_for):
        events = events_for(
            GemAdapter,
            "gem",
            "https://jobs.gem.com/acme",
            [_gem_list(None, [])],
        )
        assert _labels(events) == ["gem/acme"]

    def test_gem_live_board_with_zero_postings_not_flagged(self, events_for):
        events = events_for(
            GemAdapter,
            "gem",
            "https://jobs.gem.com/acme",
            [_gem_list({"teamDisplayName": "Acme"}, [])],
        )
        assert _labels(events) == []

    def test_gem_partial_graphql_error_not_flagged(self, events_for):
        """A server fault that nulls both fields is not the missing-board shape."""
        body = [
            {
                "errors": [{"message": "internal"}],
                "data": {"oatsExternalJobPostings": None, "jobBoardExternal": None},
            }
        ]
        events = events_for(GemAdapter, "gem", "https://jobs.gem.com/acme", [_http(200, body)])
        assert _labels(events) == []

    def test_gem_endpoint_non_200_not_flagged(self, events_for):
        events = events_for(GemAdapter, "gem", "https://jobs.gem.com/acme", [_http(503)])
        assert any(e["event"] == "gem_graphql_skip" for e in events)
        assert _labels(events) == []

    def test_gem_detail_call_failure_on_live_board_not_flagged(self, events_for):
        posting = {"extId": "abc", "title": "Engineer", "locations": []}
        events = events_for(
            GemAdapter,
            "gem",
            "https://jobs.gem.com/acme",
            [_gem_list({"teamDisplayName": "Acme"}, [posting]), _http(503)],
        )
        assert any(e["event"] == "gem_graphql_skip" for e in events)
        assert _labels(events) == []

    def test_gem_board_not_found_is_not_a_health_check_error(self, events_for):
        """The ERRORS check counts an ``error`` in the name or an error/exception/failed field."""
        events = events_for(GemAdapter, "gem", "https://jobs.gem.com/acme", [_gem_list(None, [])])
        (event,) = [e for e in events if e["event"] == "gem_board_not_found"]
        assert event["slug"] == "acme"
        assert "error" not in event["event"]
        assert not any(k in event for k in ("error", "exception", "failed"))


class TestBoardRef:
    def test_labels(self):
        assert BoardRef("greenhouse", "acme").label == "greenhouse/acme"
        assert BoardRef("workday", "acme", "Careers").label == "workday/acme/Careers"


class TestRunOutcomes:
    def test_board_answered_in_the_run_is_answered(self):
        events = [{"event": "greenhouse_fetch", "slug": "acme", "count": 3}]
        dead, answered = run_outcomes(events)
        assert answered == {BoardRef("greenhouse", "acme")}
        assert dead == set()

    def test_404_then_answer_in_the_same_run_is_answered(self):
        events = [_skip("greenhouse", "acme", 404), {"event": "greenhouse_fetch", "slug": "acme", "count": 3}]
        assert run_outcomes(events) == (set(), {BoardRef("greenhouse", "acme")})

    def test_answer_then_404_is_answered(self):
        events = [{"event": "greenhouse_fetch", "slug": "acme", "count": 3}, _skip("greenhouse", "acme", 404)]
        assert run_outcomes(events) == (set(), {BoardRef("greenhouse", "acme")})

    def test_a_dead_board_alone_is_dead(self):
        assert run_outcomes([_skip("lever", "acme", 404)]) == ({BoardRef("lever", "acme")}, set())

    @pytest.mark.parametrize("kind", ["greenhouse", "lever", "ashby", "gem"])
    def test_every_kind_answers_with_its_fetch_event(self, kind):
        events = [{"event": f"{kind}_fetch", "slug": "acme", "count": 0}]
        assert run_outcomes(events) == (set(), {BoardRef(kind, "acme")})

    def test_transient_outcomes_are_neither(self):
        events = [
            _skip("greenhouse", "acme", 429),
            _skip("ashby", "acme", 503),
            {"event": "lever_fetch_error", "slug": "acme", "error": "boom"},
            _skip("lever", "widgetco", "unexpected_format"),
            {"event": "gem_graphql_skip", "slug": "acme", "status": 503},
            {"event": "workday_cxs_list_skip", "tenant": "acme", "site": "Careers", "status": 429},
        ]
        assert run_outcomes(events) == (set(), set())

    def test_malformed_events_do_not_raise(self):
        events = [
            {"event": None},
            {"event": "greenhouse_fetch", "slug": 5},
            {"event": "workday_cxs_fetch", "tenant": "acme", "site": None, "count": 1},
            {"event": "workday_cxs_fetch", "tenant": "acme", "site": "Careers", "count": "2"},
        ]
        assert run_outcomes(events) == (set(), {BoardRef("workday", "acme", "Careers")})

    def test_workday_fetch_after_a_list_skip_is_not_answered(self):
        events = [
            {"event": "workday_cxs_list_skip", "tenant": "acme", "site": "Careers", "status": 404},
            {"event": "workday_cxs_fetch", "tenant": "acme", "site": "Careers", "count": 0},
        ]
        assert run_outcomes(events) == ({BoardRef("workday", "acme", "Careers")}, set())

    def test_workday_failed_attempt_does_not_taint_the_next_attempt(self):
        events = [
            {"event": "workday_cxs_list_error", "tenant": "acme", "site": "Careers"},
            {"event": "workday_cxs_fetch", "tenant": "acme", "site": "Careers", "count": 0},
            {"event": "workday_cxs_fetch", "tenant": "acme", "site": "Careers", "count": 0},
        ]
        assert run_outcomes(events) == (set(), {BoardRef("workday", "acme", "Careers")})

    def test_workday_rows_after_a_later_page_failure_are_answered(self):
        events = [
            {"event": "workday_cxs_invalid_json", "tenant": "acme", "site": "Careers"},
            {"event": "workday_cxs_fetch", "tenant": "acme", "site": "Careers", "count": 20},
        ]
        assert run_outcomes(events) == (set(), {BoardRef("workday", "acme", "Careers")})

    def test_workday_dead_board_from_real_adapter_is_not_answered(self, events_for):
        events = _workday_events(events_for, 404)
        assert any(e["event"] == "workday_cxs_fetch" for e in events)  # the adapter logs a fetch after the skip
        assert run_outcomes(events) == ({BoardRef("workday", "acme", "Careers")}, set())

    def test_workday_live_board_with_zero_postings_is_answered(self, events_for):
        events = _workday_events(events_for, 200, {"jobPostings": [], "total": 0})
        assert run_outcomes(events) == (set(), {BoardRef("workday", "acme", "Careers")})


class TestFeedLines:
    def test_first_matching_line_wins(self):
        lines = ["https://boards.greenhouse.io/acme", "https://job-boards.greenhouse.io/acme  # Acme"]
        first = first_lines(parse_feed_lines(lines))[BoardRef("greenhouse", "acme")]
        assert first.index == 0
        assert first.address == "https://boards.greenhouse.io/acme"
        assert first.company is None

    @pytest.mark.parametrize(
        ("suffix", "comment", "company"),
        [
            ("  # Acme Robotics", "Acme Robotics", "Acme Robotics"),
            ("  #   ", None, None),
            ("  # see https://example.com for details", "see https://example.com for details", None),
            ("", None, None),
        ],
    )
    def test_company_rule(self, suffix, comment, company):
        (line,) = parse_feed_lines(["https://jobs.lever.co/acme" + suffix])
        assert line.comment == comment
        assert line.company == company
        assert line.address == "https://jobs.lever.co/acme"

    def test_workday_line_maps_by_tenant_and_site(self):
        url = "https://acme.wd5.myworkdayjobs.com/en-US/Careers"
        (line,) = parse_feed_lines([url + "  # Acme"])
        assert line.board == BoardRef("workday", "acme", "Careers")
        assert line.address == url

    def test_indexes_count_skipped_lines_and_unsupported_urls_are_dropped(self):
        lines = [
            "# Heading",
            "",
            "https://careers.example.com/jobs",
            "https://jobs.gem.com/acme",
            "https://jobs.ashbyhq.com/widgetco  # Widget Co",
        ]
        got = parse_feed_lines(lines)
        assert [(f.index, f.board) for f in got] == [(3, BoardRef("gem", "acme")), (4, BoardRef("ashby", "widgetco"))]

    def test_comment_only_and_blank_lines_never_match(self):
        assert parse_feed_lines(["# https://jobs.lever.co/acme", "   ", ""]) == []

    def test_listed_addresses_skip_blank_and_comment_lines(self):
        lines = ["# Heading", "", "https://jobs.lever.co/acme  # Acme", "https://careers.example.com/jobs"]
        assert listed_addresses(lines) == {"https://jobs.lever.co/acme", "https://careers.example.com/jobs"}


class TestPathAndLock:
    def test_feed_urls_path_reads_base_at_call_time(self, monkeypatch, tmp_path):
        from findajob import paths

        assert feed_urls_path(tmp_path) == tmp_path / "config" / "feed_urls.txt"
        monkeypatch.setattr(paths, "BASE", str(tmp_path))
        assert feed_urls_path() == tmp_path / "config" / "feed_urls.txt"

    def test_feed_urls_lock_blocks_a_second_holder(self, tmp_path):
        p = tmp_path / "feed_urls.txt"
        p.write_text("")
        got: list[bool] = []

        def other() -> None:
            with feed_urls_lock(p):
                got.append(True)

        with feed_urls_lock(p):
            worker = threading.Thread(target=other)
            worker.start()
            time.sleep(0.3)
            assert worker.is_alive()
            assert (p.parent / ".feed_urls.txt.lock").exists()
        worker.join(timeout=5)
        assert got == [True]
