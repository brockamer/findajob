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


def test_each_kind_of_skipped_name_gets_its_own_line() -> None:
    lines = _source_issues(
        [],
        [
            JSEARCH,
            SkippedSource(name="jsearch", retired=True, successor=None),
            SkippedSource(name="jobs-apl4", retired=False, successor=None),
        ],
        ["jsearch", "jobs-apl4", "greenhouse"],
        configured=_yes,
    )
    assert lines == [
        "WARN: Google Jobs search has shut down, so nothing is searched there. "
        "To switch to Jobs API (uses your RapidAPI key), tick it on Settings → Active sources.",
        "WARN: Google Jobs is no longer available, so nothing is searched there. "
        "Pick another source on Settings → Active sources.",
        'WARN: "jobs-apl4" in your active sources is not a source findajob knows, so nothing is searched there. '
        "Open Settings → Active sources and save to fix the list.",
    ]
    assert not any("(jobs-api14)" in line for line in lines)


def test_a_ticked_replacement_without_a_key_is_named() -> None:
    lines = _source_issues([], [JSEARCH], ["jsearch", "jobs-api14"], configured=_no)
    assert lines[1:] == [
        "WARN: Jobs API has no RapidAPI key, so it searches nothing. "
        "Set RAPIDAPI_KEY in data/.env and restart findajob."
    ]


def test_no_key_line_when_the_replacement_is_not_ticked() -> None:
    assert len(_source_issues([], [JSEARCH], ["jsearch"], configured=_no)) == 1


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
        "relevance_score INTEGER, created_at TEXT, stage_updated TEXT, prep_folder_path TEXT, dupe_of TEXT)"
    )
    (tmp_path / "companies").mkdir()
    sent: list[str] = []
    monkeypatch.setattr(health_check, "recent_log_events", lambda hours=25: [])
    monkeypatch.setattr(health_check, "db_connect", lambda: conn)
    monkeypatch.setattr(health_check, "BASE", str(tmp_path))
    monkeypatch.setattr(health_check, "send", lambda title, body, **kw: sent.append(body))
    health_check.cmd_health_check()
    assert sent and "WARN: Google Jobs search has shut down, so nothing is searched there." in sent[0]
    assert active.read_text() == "jsearch\ngreenhouse\n"


def test_key_line_after_the_user_saved_the_switch() -> None:
    """Review finding: saving Active sources drops jsearch from the file, so the
    key check must not depend on the retired name still being listed."""
    lines = _source_issues([], [], ["jobs-api14", "greenhouse"], configured=_no)
    assert lines == [
        "WARN: Jobs API has no RapidAPI key, so it searches nothing. "
        "Set RAPIDAPI_KEY in data/.env and restart findajob."
    ]
    assert _source_issues([], [], ["jobs-api14"], configured=_yes) == []


def test_unreadable_file_gives_one_line_not_a_crash(monkeypatch, tmp_path) -> None:
    from findajob.fetchers.adapters import registry

    def boom(*_a, **_k):
        raise PermissionError("denied")

    monkeypatch.setattr(registry, "skipped_sources", boom)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE jobs (id INTEGER PRIMARY KEY, title TEXT, company TEXT, stage TEXT, "
        "relevance_score INTEGER, created_at TEXT, stage_updated TEXT, prep_folder_path TEXT, dupe_of TEXT)"
    )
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


def test_only_unknown_names_asks_to_tick_not_to_save() -> None:
    """Saving with nothing ticked falls back to the default list (paid sources
    included), so the line must not tell the user to just save (#1460)."""
    lines = _source_issues([], [SkippedSource(name="jobs-apl4", retired=False, successor=None)], ["jobs-apl4"], _yes)
    assert lines == [
        'WARN: "jobs-apl4" in your active sources is not a source findajob knows, so nothing is searched there. '
        "Tick the sources you want on Settings → Active sources and save."
    ]
