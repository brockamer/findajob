"""The daily health check names a retired or unknown active source (#1460)."""

from __future__ import annotations

import sqlite3

from findajob.fetchers.adapters.registry import SkippedSource
from findajob.notifications import health_check
from findajob.notifications.health_check import _source_issues

JSEARCH = SkippedSource(name="jsearch", retired=True, successor="jobs-api14")


def _yes(_name: str) -> bool:
    return True


def _no(_name: str) -> bool:
    return False


def test_nothing_skipped_says_nothing() -> None:
    assert _source_issues([{"event": "jobs_fetched"}], [], ["jobs-api14"], configured=_yes) == []


def test_a_swap_in_the_window_is_reported() -> None:
    lines = _source_issues(
        [{"event": "adapter_replaced", "adapter": "jsearch", "successor": "jobs-api14"}], [], ["jobs-api14"], _yes
    )
    assert lines == [
        "NOTE: findajob switched Google Jobs (jsearch) to Jobs API (jobs-api14) in config/active_sources.txt. "
        "To undo, untick Jobs API on Settings → Active sources."
    ]


def test_a_swap_that_could_not_happen_names_the_reason() -> None:
    def line(events: list[dict]) -> str:
        return _source_issues(events, [JSEARCH], ["jsearch", "greenhouse"], _yes)[0]

    no_key = [{"event": "adapter_replace_skipped", "adapter": "jsearch", "reason": "no_key"}]
    assert line(no_key) == (
        "WARN: config/active_sources.txt still lists jsearch (Google Jobs, shut down), so nothing is searched "
        "there, and findajob could not switch it to jobs-api14 (Jobs API): this stack has no RapidAPI key "
        "(RAPIDAPI_KEY). The next triage switches it once a working RAPIDAPI_KEY is set."
    )
    failed = [{"event": "adapter_replace_skipped", "adapter": "jsearch", "reason": "check_failed: not subscribed"}]
    assert "the Jobs API key check failed (not subscribed)." in line(failed)
    assert "triage has not tried yet." in line([])


def test_a_swap_whose_key_check_could_not_run_says_so_plainly() -> None:
    # #1529: the quota guard (#1094) can leave the successor's key check unrun ("unchecked").
    lines = _source_issues(
        [{"event": "adapter_replace_skipped", "adapter": "jsearch", "reason": "unchecked"}],
        [JSEARCH],
        ["jsearch", "greenhouse"],
        _yes,
    )
    assert lines == ["WARN: Couldn't check the job search connection this run. It will try again next run."]
    assert "triage has not tried yet" not in lines[0]
    # A swap that later failed outright still names the failed step, not the softer line.
    later_failed = _source_issues(
        [
            {"event": "adapter_replace_skipped", "adapter": "jsearch", "reason": "unchecked"},
            {"event": "adapter_replace_failed", "phase": "write"},
        ],
        [JSEARCH],
        ["jsearch", "greenhouse"],
        _yes,
    )
    assert "the swap failed at the write step" in later_failed[0]
    assert "Couldn't check the job search connection" not in later_failed[0]


def test_retired_without_successor_and_unknown_names() -> None:
    lines = _source_issues(
        [],
        [
            SkippedSource(name="jsearch", retired=True, successor=None),
            SkippedSource(name="jobs-apl4", retired=False, successor=None),
        ],
        ["jsearch", "jobs-apl4", "greenhouse"],
        _yes,
    )
    assert lines == [
        "WARN: config/active_sources.txt lists jsearch (Google Jobs), which findajob no longer supports; "
        "it is ignored. Pick another source on Settings → Active sources.",
        'WARN: "jobs-apl4" in config/active_sources.txt is not a source findajob knows; it is ignored. '
        "Remove it on Settings → Active sources.",
    ]


def test_a_list_with_nothing_searched_gets_one_more_line() -> None:
    lines = _source_issues([], [SkippedSource(name="jobs-apl4", retired=False, successor=None)], ["jobs-apl4"], _yes)
    assert lines[-1] == (
        "WARN: no source in config/active_sources.txt is searched, so this stack finds no new jobs. "
        "Tick at least one source it should use on Settings → Active sources and save."
    )


NO_SEARCH_LINE = (
    "WARN: no source in config/active_sources.txt is searched, so this stack finds no new jobs. "
    "Tick at least one source it should use on Settings → Active sources and save."
)


def test_a_header_only_list_gets_the_nothing_searched_line_once() -> None:
    lines = _source_issues([], [], [], _yes, file_present=True)
    assert lines == [NO_SEARCH_LINE]


def test_an_absent_file_does_not_get_the_nothing_searched_line() -> None:
    assert _source_issues([], [], [], _yes, file_present=False) == []


def test_a_list_with_a_searched_name_does_not_get_the_line() -> None:
    assert _source_issues([], [], ["greenhouse"], _yes, file_present=True) == []


def test_cmd_health_check_warns_for_a_header_only_file_not_an_absent_one(monkeypatch, tmp_path) -> None:
    from findajob.fetchers.adapters import registry

    active = tmp_path / "config" / "active_sources.txt"
    active.parent.mkdir()
    monkeypatch.setattr(registry, "_active_sources_path", lambda: active)
    monkeypatch.setattr(registry, "_onboarding_complete_path", lambda: tmp_path / "data" / ".onboarding-complete")

    def run() -> str:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE jobs (id INTEGER PRIMARY KEY, title TEXT, company TEXT, stage TEXT, "
            "relevance_score INTEGER, created_at TEXT, stage_updated TEXT, prep_folder_path TEXT, dupe_of TEXT, "
            "speculative_briefing_folder TEXT, archived_at TEXT, scored_by TEXT, llm_relevance_score INTEGER)"
        )
        conn.execute("CREATE TABLE speculative_requests (briefing_folder TEXT, status TEXT)")
        (tmp_path / "companies").mkdir(exist_ok=True)
        sent: list[str] = []
        monkeypatch.setattr(health_check, "recent_log_events", lambda hours=25: [])
        monkeypatch.setattr(health_check, "db_connect", lambda: conn)
        monkeypatch.setattr(health_check, "BASE", str(tmp_path))
        monkeypatch.setattr(health_check, "send", lambda title, body, **kw: sent.append(body))
        health_check.cmd_health_check()
        return sent[0]

    assert NO_SEARCH_LINE not in run()  # absent file
    active.write_text("# Managed by /settings/active-sources/.\n")
    assert run().count(NO_SEARCH_LINE) == 1


def test_a_ticked_jobs_api_without_a_key_is_named() -> None:
    assert _source_issues([], [], ["jobs-api14", "greenhouse"], configured=_no) == [
        "WARN: Jobs API has no RapidAPI key, so it searches nothing. "
        "Set RAPIDAPI_KEY in data/.env and restart findajob."
    ]
    assert _source_issues([], [], ["greenhouse"], configured=_no) == []


def test_refused_searches_are_counted() -> None:
    events = [{"event": "jobsapi_403"}, {"event": "jobsapi_403"}, {"event": "jobs_fetched"}]
    assert _source_issues(events, [], ["jobs-api14"], configured=_yes) == [
        "WARN: RapidAPI refused 2 Jobs API search(es) in the last 25h, so they found nothing. "
        "Check that your RapidAPI account is subscribed to Jobs API and that RAPIDAPI_KEY is right."
    ]


def test_cmd_health_check_sends_the_line_and_leaves_the_file(monkeypatch, tmp_path) -> None:
    """The line reaches the notification, read from the real active-sources file."""
    from findajob.fetchers.adapters import registry

    active = tmp_path / "config" / "active_sources.txt"
    active.parent.mkdir()
    active.write_text("jsearch\ngreenhouse\n")
    monkeypatch.setattr(registry, "_active_sources_path", lambda: active)

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE jobs (id INTEGER PRIMARY KEY, title TEXT, company TEXT, stage TEXT, "
        "relevance_score INTEGER, created_at TEXT, stage_updated TEXT, prep_folder_path TEXT, dupe_of TEXT, "
        "speculative_briefing_folder TEXT, archived_at TEXT, scored_by TEXT, llm_relevance_score INTEGER)"
    )
    conn.execute("CREATE TABLE speculative_requests (briefing_folder TEXT, status TEXT)")
    (tmp_path / "companies").mkdir()
    sent: list[str] = []
    monkeypatch.setattr(health_check, "recent_log_events", lambda hours=25: [])
    monkeypatch.setattr(health_check, "db_connect", lambda: conn)
    monkeypatch.setattr(health_check, "BASE", str(tmp_path))
    monkeypatch.setattr(health_check, "send", lambda title, body, **kw: sent.append(body))
    health_check.cmd_health_check()
    assert sent and "WARN: config/active_sources.txt still lists jsearch (Google Jobs, shut down)" in sent[0]
    assert active.read_text() == "jsearch\ngreenhouse\n"


def test_unreadable_file_gives_one_line_not_a_crash(monkeypatch, tmp_path) -> None:
    from findajob.fetchers.adapters import registry

    def boom(*_a, **_k):
        raise PermissionError("denied")

    monkeypatch.setattr(registry, "skipped_sources", boom)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE jobs (id INTEGER PRIMARY KEY, title TEXT, company TEXT, stage TEXT, "
        "relevance_score INTEGER, created_at TEXT, stage_updated TEXT, prep_folder_path TEXT, dupe_of TEXT, "
        "speculative_briefing_folder TEXT, archived_at TEXT, scored_by TEXT, llm_relevance_score INTEGER)"
    )
    conn.execute("CREATE TABLE speculative_requests (briefing_folder TEXT, status TEXT)")
    (tmp_path / "companies").mkdir()
    sent: list[str] = []
    monkeypatch.setattr(health_check, "recent_log_events", lambda hours=25: [])
    monkeypatch.setattr(health_check, "db_connect", lambda: conn)
    monkeypatch.setattr(health_check, "BASE", str(tmp_path))
    monkeypatch.setattr(health_check, "send", lambda title, body, **kw: sent.append(body))
    health_check.cmd_health_check()
    assert (
        sent
        and (
            "WARN: findajob couldn't read your list of active sources, "
            "so it skipped the check for sources that aren't searched."
        )
        in sent[0]
    )


def test_no_key_line_for_a_stack_on_the_default_list(monkeypatch, tmp_path) -> None:
    """Advisor finding: with no file, the default list includes jobs-api14; a
    stack that runs without RapidAPI on purpose must not get a daily key WARN."""
    from findajob.fetchers.adapters import registry

    monkeypatch.delenv("RAPIDAPI_KEY", raising=False)
    monkeypatch.delenv("JOBS_API14_KEY", raising=False)
    monkeypatch.setattr(registry, "_active_sources_path", lambda: tmp_path / "config" / "active_sources.txt")
    monkeypatch.setattr(registry, "_onboarding_complete_path", lambda: tmp_path / "data" / ".onboarding-complete")
    assert "jobs-api14" in registry._read_active_sources()  # the default list
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE jobs (id INTEGER PRIMARY KEY, title TEXT, company TEXT, stage TEXT, "
        "relevance_score INTEGER, created_at TEXT, stage_updated TEXT, prep_folder_path TEXT, dupe_of TEXT, "
        "speculative_briefing_folder TEXT, archived_at TEXT, scored_by TEXT, llm_relevance_score INTEGER)"
    )
    conn.execute("CREATE TABLE speculative_requests (briefing_folder TEXT, status TEXT)")
    (tmp_path / "companies").mkdir()
    sent: list[str] = []
    monkeypatch.setattr(health_check, "recent_log_events", lambda hours=25: [])
    monkeypatch.setattr(health_check, "db_connect", lambda: conn)
    monkeypatch.setattr(health_check, "BASE", str(tmp_path))
    monkeypatch.setattr(health_check, "send", lambda title, body, **kw: sent.append(body))
    health_check.cmd_health_check()
    assert not any("has no RapidAPI key" in body for body in sent)


def test_a_failed_swap_names_the_failed_step() -> None:
    events = [{"event": "adapter_replace_failed", "phase": "check", "error_type": "RuntimeError"}]
    line = _source_issues(events, [JSEARCH], ["jsearch", "greenhouse"], _yes)[0]
    assert "the swap failed at the check step (see adapter_replace_failed)." in line
    assert "triage has not tried yet" not in line
