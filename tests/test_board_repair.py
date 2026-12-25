"""#1473: ``repair_dead_boards``, the triage step that moves a dead job board line to its new address."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from findajob import audit
from findajob.fetchers import board_repair
from findajob.fetchers import dead_boards_store as store
from findajob.fetchers.board_health import BoardRef, feed_urls_lock
from findajob.fetchers.board_repair import MAX_RESOLVES_PER_RUN, REPAIRED_BY, repair_dead_boards, undone_targets
from findajob.fetchers.board_resolver import Resolution
from tests.conftest import init_test_db

RUN_START = "2026-12-09T00:00:00+00:00"
_AFTER_START = "2026-12-09T00:00:01+00:00"
_BEFORE_START = "2026-12-08T23:59:59+00:00"

LEVER_ACME = "https://jobs.lever.co/acme"
_LEVER_ACME_BOARD = BoardRef("lever", "acme")
ASHBY_ACME = "https://jobs.ashbyhq.com/acme"
GREENHOUSE_ACME = "https://boards.greenhouse.io/acme"
T0 = "2026-12-01 00:00:00"


class Stack:
    def __init__(self, base: Path, conn: sqlite3.Connection, log: Path) -> None:
        self.base = base
        self.feed = base / "config" / "feed_urls.txt"
        self.conn = conn
        self.log = log

    def log_run(self, *events: dict) -> None:
        """Write ``events`` to the pipeline log, each stamped after ``RUN_START``."""
        with open(self.log, "a") as f:
            for e in events:
                f.write(json.dumps({"ts": _AFTER_START, **e}) + "\n")

    def events(self, name: str) -> list[dict]:
        if not self.log.exists():
            return []
        rows = [json.loads(x) for x in self.log.read_text().splitlines() if x.strip()]
        return [r for r in rows if r.get("event") == name]

    def row(self, address: str) -> store.DeadBoard | None:
        found = [r for r in store.all_rows(self.conn) if r.address == address]
        return found[0] if found else None

    def changes(self) -> list[tuple]:
        return self.conn.execute("SELECT lever, changed_by, change_summary FROM config_changes ORDER BY id").fetchall()

    def run(self, resolver: Callable[..., Resolution]) -> list[tuple[str, str]]:
        """Run the step; every resolver call must find no transaction open (no write held over the network)."""
        open_at_call: list[bool] = []

        def checked(*args, **kwargs):
            open_at_call.append(self.conn.in_transaction)
            return resolver(*args, **kwargs)

        result = repair_dead_boards(self.conn, RUN_START, base=self.base, resolver=checked)
        assert not any(open_at_call), "a transaction was open during a resolver call"
        return result


@pytest.fixture
def stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Stack]:
    base = tmp_path / "base"
    (base / "config").mkdir(parents=True)
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    conn = sqlite3.connect(str(db), check_same_thread=False)
    log = tmp_path / "pipeline.jsonl"
    monkeypatch.setattr(audit, "LOG_PATH", str(log))
    try:
        yield Stack(base, conn, log)
    finally:
        conn.close()


class FakeResolver:
    """Records each call; answers ``results[slug]``, else ``none_found``."""

    def __init__(self, results: dict[str, Resolution] | None = None) -> None:
        self.results = results or {}
        self.calls: list[tuple[str | None, str, str]] = []
        self.excludes: list[frozenset[tuple[str, str]]] = []

    def __call__(
        self, company: str | None, kind: str, slug: str, *, exclude: frozenset[tuple[str, str]] = frozenset()
    ) -> Resolution:
        self.calls.append((company, kind, slug))
        self.excludes.append(exclude)
        return self.results.get(slug, Resolution("none_found"))


def _resolver(results: dict[str, Resolution] | None = None) -> FakeResolver:
    return FakeResolver(results)


def _moved(kind: str, slug: str, url: str, name: str) -> Resolution:
    return Resolution("repaired", kind=kind, slug=slug, url=url, name=name)


def _lever_404(slug: str) -> dict:
    return {"event": "lever_fetch_skip", "slug": slug, "status": 404}


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# ── the rewrite ──────────────────────────────────────────────────────────


def test_constants() -> None:
    assert MAX_RESOLVES_PER_RUN == 5
    assert REPAIRED_BY == "board_repair"


def test_auto_repair_rewrites_one_line_and_records_it(stack: Stack) -> None:
    stack.feed.write_bytes(
        b"# Boards\nhttps://boards.greenhouse.io/widgetco  # Widget Co\nhttps://jobs.lever.co/acme  # Acme\n"
    )
    os.chmod(stack.feed, 0o640)
    stack.log_run(_lever_404("acme"))
    fake = _resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme")})

    assert stack.run(fake) == [(LEVER_ACME, ASHBY_ACME)]

    assert stack.feed.read_bytes() == (
        b"# Boards\nhttps://boards.greenhouse.io/widgetco  # Widget Co\nhttps://jobs.ashbyhq.com/acme  # Acme\n"
    )
    assert _mode(stack.feed) == 0o640
    assert fake.calls == [("Acme", "lever", "acme")]
    assert stack.changes() == [
        ("feed_urls", "board_repair", f"Moved Acme's job board from {LEVER_ACME} to {ASHBY_ACME}")
    ]
    repaired = stack.events("board_repaired")
    assert len(repaired) == 1
    assert {k: repaired[0][k] for k in ("old", "new", "company")} == {
        "old": LEVER_ACME,
        "new": ASHBY_ACME,
        "company": "Acme",
    }
    row = stack.row(LEVER_ACME)
    assert row is not None
    assert row.repaired_to == ASHBY_ACME
    assert row.company == "Acme"
    assert row.repaired_at is not None
    assert stack.events("board_repair_failed") == []
    assert not list(stack.feed.parent.glob("*.tmp"))


def test_uncommented_line_gets_the_provider_name(stack: Stack) -> None:
    stack.feed.write_bytes(b"https://boards.greenhouse.io/acme\n")
    stack.log_run({"event": "greenhouse_fetch_skip", "slug": "acme", "status": 404})
    fake = _resolver({"acme": _moved("lever", "acme", LEVER_ACME, "Acme Robotics")})

    assert stack.run(fake) == [(GREENHOUSE_ACME, LEVER_ACME)]

    assert fake.calls == [(None, "greenhouse", "acme")]
    assert stack.feed.read_bytes() == b"https://jobs.lever.co/acme  # Acme Robotics\n"
    row = stack.row(GREENHOUSE_ACME)
    assert row is not None and row.company == "Acme Robotics"
    assert stack.changes()[0][2] == f"Moved Acme Robotics's job board from {GREENHOUSE_ACME} to {LEVER_ACME}"


def test_the_current_comment_names_the_company_not_the_stored_one(stack: Stack) -> None:
    """Ruling R5: the operator corrected the comment of a line that is still dead; the move follows it."""
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme Bank\n")
    store.record_dead(stack.conn, LEVER_ACME, "lever", "Acme", T0)  # stored before the correction
    stack.log_run(_lever_404("acme"))
    fake = _resolver({"acme": _moved("ashby", "acmebank", "https://jobs.ashbyhq.com/acmebank", "Acme Bank")})

    assert stack.run(fake) == [(LEVER_ACME, "https://jobs.ashbyhq.com/acmebank")]

    assert fake.calls == [("Acme Bank", "lever", "acme")]
    assert stack.feed.read_bytes() == b"https://jobs.ashbyhq.com/acmebank  # Acme Bank\n"
    assert stack.changes() == [
        (
            "feed_urls",
            "board_repair",
            f"Moved Acme Bank's job board from {LEVER_ACME} to https://jobs.ashbyhq.com/acmebank",
        )
    ]
    assert [e["company"] for e in stack.events("board_repaired")] == ["Acme Bank"]
    row = stack.row(LEVER_ACME)
    assert row is not None and row.company == "Acme Bank"


def test_a_still_dead_line_refreshes_the_stored_company(stack: Stack) -> None:
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme Bank\n")
    store.record_dead(stack.conn, LEVER_ACME, "lever", "Acme", T0)
    stack.log_run(_lever_404("acme"))
    fake = _resolver()

    stack.run(fake)

    assert fake.calls == [("Acme Bank", "lever", "acme")]
    row = stack.row(LEVER_ACME)
    assert row is not None and row.company == "Acme Bank"


def test_junk_comment_is_kept_but_the_row_uses_the_provider_name(stack: Stack) -> None:
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # see https://example.com for details\n")
    stack.log_run(_lever_404("acme"))
    fake = _resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme Robotics")})

    stack.run(fake)

    assert fake.calls == [(None, "lever", "acme")]
    assert stack.feed.read_bytes() == b"https://jobs.ashbyhq.com/acme  # see https://example.com for details\n"
    row = stack.row(LEVER_ACME)
    assert row is not None and row.company == "Acme Robotics"


def test_line_edited_during_resolve_is_not_overwritten(stack: Stack) -> None:
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\n")
    stack.log_run(_lever_404("acme"))
    edited = b"https://jobs.lever.co/acme-new  # Acme\n"

    def resolver(company, kind, slug, *, exclude=frozenset()):
        stack.feed.write_bytes(edited)  # the operator fixed the line while the resolve ran
        return _moved("ashby", "acme", ASHBY_ACME, "Acme")

    assert stack.run(resolver) == []

    assert stack.feed.read_bytes() == edited
    assert stack.changes() == []
    assert stack.events("board_repaired") == []
    row = stack.row(LEVER_ACME)
    assert row is not None
    assert row.repaired_to is None
    assert row.last_resolve_at is not None
    assert row.resolve_outcome is None  # a line that went away is not a failure


def test_comment_edited_during_resolve_is_not_overwritten(stack: Stack) -> None:
    """The resolver checked "Acme"; the operator renamed the line meanwhile: that move is not verified."""
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\n")
    stack.log_run(_lever_404("acme"))
    edited = b"https://jobs.lever.co/acme  # Widget Co\n"

    def resolver(company, kind, slug, *, exclude=frozenset()):
        stack.feed.write_bytes(edited)
        return _moved("ashby", "acme", ASHBY_ACME, "Acme")

    assert stack.run(resolver) == []

    assert stack.feed.read_bytes() == edited
    assert stack.changes() == []
    assert stack.events("board_repaired") == []
    row = stack.row(LEVER_ACME)
    assert row is not None
    assert row.repaired_to is None
    assert row.last_resolve_at is not None
    assert row.resolve_outcome is None


def test_a_comment_added_during_resolve_is_not_overwritten(stack: Stack) -> None:
    """No stated company when resolved (the slug stood in), one stated at write time: not verified."""
    stack.feed.write_bytes(b"https://jobs.lever.co/acme\n")
    stack.log_run(_lever_404("acme"))
    edited = b"https://jobs.lever.co/acme  # Widget Co\n"

    def resolver(company, kind, slug, *, exclude=frozenset()):
        stack.feed.write_bytes(edited)
        return _moved("ashby", "acme", ASHBY_ACME, "Acme")

    assert stack.run(resolver) == []

    assert stack.feed.read_bytes() == edited
    assert stack.changes() == []


def test_an_unchanged_uncommented_line_is_still_rewritten(stack: Stack) -> None:
    """None at resolve time and None at write time are the same company."""
    stack.feed.write_bytes(b"https://jobs.lever.co/acme\n")
    stack.log_run(_lever_404("acme"))

    assert stack.run(_resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme")})) == [(LEVER_ACME, ASHBY_ACME)]
    assert stack.feed.read_bytes() == b"https://jobs.ashbyhq.com/acme  # Acme\n"


def test_target_already_listed_drops_the_dead_line(stack: Stack) -> None:
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\nhttps://jobs.ashbyhq.com/acme  # Acme\n")
    stack.log_run(_lever_404("acme"))

    assert stack.run(_resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme")})) == [(LEVER_ACME, ASHBY_ACME)]

    assert stack.feed.read_bytes() == b"https://jobs.ashbyhq.com/acme  # Acme\n"


def test_target_listed_in_other_case_still_counts_as_listed(stack: Stack) -> None:
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\nhttps://jobs.ashbyhq.com/Acme  # Acme\n")
    stack.log_run(_lever_404("acme"))

    stack.run(_resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme")}))

    assert stack.feed.read_bytes() == b"https://jobs.ashbyhq.com/Acme  # Acme\n"


def test_later_duplicate_dead_lines_are_dropped(stack: Stack) -> None:
    stack.feed.write_bytes(b"https://boards.greenhouse.io/acme  # Acme\nhttps://job-boards.greenhouse.io/acme\n")
    stack.log_run({"event": "greenhouse_fetch_skip", "slug": "acme", "status": 404})

    stack.run(_resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme")}))

    assert stack.feed.read_bytes() == b"https://jobs.ashbyhq.com/acme  # Acme\n"


def test_line_endings_and_mode_kept(stack: Stack) -> None:
    """Review Focus 2: only the one line changes; its CRLF, the missing final newline and the mode stay."""
    stack.feed.write_bytes(b"# B\r\n\r\nhttps://jobs.lever.co/acme  # Acme\r\nhttps://boards.greenhouse.io/widgetco")
    os.chmod(stack.feed, 0o600)
    stack.log_run(_lever_404("acme"))

    stack.run(_resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme")}))

    assert stack.feed.read_bytes() == (
        b"# B\r\n\r\nhttps://jobs.ashbyhq.com/acme  # Acme\r\nhttps://boards.greenhouse.io/widgetco"
    )
    assert _mode(stack.feed) == 0o600


# ── which rows are kept, picked and resolved ────────────────────────────


def test_cap_of_five_with_six_dead_boards(stack: Stack) -> None:
    slugs = [f"acme{i}" for i in range(6)]
    stack.feed.write_bytes("".join(f"https://jobs.lever.co/{s}  # Acme {i}\n" for i, s in enumerate(slugs)).encode())
    stack.log_run(*[_lever_404(s) for s in slugs])
    fake = _resolver()

    assert stack.run(fake) == []

    assert len(fake.calls) == 5
    assert [c[2] for c in fake.calls] == slugs[:5]
    sixth = stack.row("https://jobs.lever.co/acme5")
    assert sixth is not None
    assert sixth.last_resolve_at is None
    assert sixth.resolve_outcome is None


def test_a_row_whose_source_was_removed_is_not_resolved(stack: Stack) -> None:
    """#1535: the run never asked the board, so there is no new evidence. The row and the line stay."""
    feed = b"https://jobs.lever.co/acme  # Acme\n"
    stack.feed.write_bytes(feed)
    store.record_dead(stack.conn, LEVER_ACME, "lever", "Acme", T0)
    before = stack.row(LEVER_ACME)
    stack.log_run({"event": "greenhouse_fetch", "slug": "widgetco", "count": 3})
    fake = _resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme")})

    assert stack.run(fake) == []

    assert fake.calls == []
    assert stack.row(LEVER_ACME) == before
    assert stack.feed.read_bytes() == feed


def test_a_run_without_a_verdict_does_not_resolve_an_old_row(stack: Stack) -> None:
    """A 429 says nothing about the board, so it is no confirmation (#1535)."""
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\n")
    store.record_dead(stack.conn, LEVER_ACME, "lever", "Acme", T0)
    stack.log_run({"event": "lever_fetch_skip", "slug": "acme", "status": 429})
    fake = _resolver()

    assert stack.run(fake) == []

    assert fake.calls == []


def test_old_rows_do_not_take_the_places_of_a_board_found_dead_now(stack: Stack) -> None:
    slugs = [f"old{i}" for i in range(6)] + ["acme"]
    stack.feed.write_bytes("".join(f"https://jobs.lever.co/{s}  # Acme\n" for s in slugs).encode())
    for s in slugs[:6]:
        store.record_dead(stack.conn, f"https://jobs.lever.co/{s}", "lever", "Acme", T0)
    store.record_dead(stack.conn, LEVER_ACME, "lever", "Acme", T0)
    store.touch_resolved(stack.conn, LEVER_ACME, T0)  # tried before, so an untried row would go first
    stack.log_run(_lever_404("acme"))
    fake = _resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme")})

    assert stack.run(fake) == [(LEVER_ACME, ASHBY_ACME)]

    assert fake.calls == [("Acme", "lever", "acme")]


@pytest.mark.parametrize("answers", [False, True], ids=["dead before the rotation", "answered before the rotation"])
def test_a_log_rotation_during_the_run_keeps_its_outcomes(stack: Stack, answers: bool) -> None:
    """#1545: the run's first events are in ``.1.gz`` by the time the repair reads the log."""
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\n")
    answer = {"event": "lever_fetch", "slug": "acme", "count": 3}
    if answers:  # the answer rotated away and a later try got a 404: an answer anywhere in the run wins
        stack.log_run(answer)
        audit._rotate(str(stack.log))
        stack.log_run(_lever_404("acme"))
    else:
        stack.log_run(_lever_404("acme"))
        audit._rotate(str(stack.log))
        stack.log_run({"event": "jobs_fetched", "count": 0})
    fake = _resolver()

    assert stack.run(fake) == []

    assert fake.calls == ([] if answers else [("Acme", "lever", "acme")])
    assert (stack.row(LEVER_ACME) is None) is answers


@pytest.mark.parametrize("rotated", [False, True], ids=["one log file", "new log file mid-search"])
@pytest.mark.parametrize(
    ("found_gone", "switched"),
    [("in this run", True), ("before this run", False), ("never", False)],
)
def test_a_line_is_switched_only_when_this_run_found_its_board_gone(
    stack: Stack, found_gone: str, switched: bool, rotated: bool
) -> None:
    """#1535, #1545: a new address is on offer every time, and an old row waits; only the run's own result counts."""
    before = b"https://jobs.lever.co/acme  # Acme\n"
    stack.feed.write_bytes(before)
    store.record_dead(stack.conn, LEVER_ACME, "lever", "Acme", T0)
    if found_gone != "never":
        ts = _AFTER_START if found_gone == "in this run" else _BEFORE_START
        stack.log_run({**_lever_404("acme"), "ts": ts})
    if rotated:
        stack.log_run({"event": "greenhouse_fetch", "slug": "widgetco", "count": 3})
        audit._rotate(str(stack.log))
    stack.log_run({"event": "jobs_fetched", "count": 0})
    fake = _resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme")})

    assert stack.run(fake) == ([(LEVER_ACME, ASHBY_ACME)] if switched else [])

    after = f"{ASHBY_ACME}  # Acme\n".encode()
    assert stack.feed.read_bytes() == (after if switched else before)
    assert fake.calls == ([("Acme", "lever", "acme")] if switched else [])
    assert stack.row(LEVER_ACME) is not None  # not pruned: the filter, not a missing row, kept the line


def test_workday_and_gem_are_never_resolved(stack: Stack) -> None:
    workday = "https://acme.wd5.myworkdayjobs.com/Careers"
    gem = "https://jobs.gem.com/widgetco"
    stack.feed.write_bytes(f"{workday}  # Acme\n{gem}  # Widget Co\n".encode())
    stack.log_run(
        {"event": "workday_cxs_list_skip", "tenant": "acme", "site": "Careers", "status": 404},
        {"event": "gem_board_not_found", "slug": "widgetco"},
    )
    fake = _resolver()

    assert stack.run(fake) == []

    assert fake.calls == []
    for address in (workday, gem):
        row = stack.row(address)
        assert row is not None and row.resolve_outcome == "unsupported"


def test_404_then_answer_in_the_same_run_clears_the_row(stack: Stack) -> None:
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\n")
    store.record_dead(stack.conn, LEVER_ACME, "lever", "Acme", T0)
    stack.log_run(_lever_404("acme"), {"event": "lever_fetch", "slug": "acme", "count": 3})
    fake = _resolver()

    assert stack.run(fake) == []

    assert stack.row(LEVER_ACME) is None
    assert fake.calls == []


def test_removed_line_clears_the_row_but_a_waiting_repair_stays(stack: Stack) -> None:
    stack.feed.write_bytes(b"https://boards.greenhouse.io/widgetco  # Widget Co\n")
    store.record_dead(stack.conn, LEVER_ACME, "lever", "Acme", T0)
    waiting = "https://jobs.lever.co/examplecorp"
    store.record_dead(stack.conn, waiting, "lever", "Example Corp", T0)
    store.mark_repaired(stack.conn, waiting, "https://jobs.ashbyhq.com/examplecorp", "Example Corp", T0)
    fake = _resolver()

    assert stack.run(fake) == []

    assert stack.row(LEVER_ACME) is None
    kept = stack.row(waiting)
    assert kept is not None and kept.repaired_to == "https://jobs.ashbyhq.com/examplecorp"
    assert fake.calls == []


def test_failed_outcome_is_stored(stack: Stack) -> None:
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\n")
    stack.log_run(_lever_404("acme"))

    assert stack.run(_resolver()) == []

    row = stack.row(LEVER_ACME)
    assert row is not None
    assert row.resolve_outcome == "none_found"
    assert row.last_resolve_at is not None
    assert stack.feed.read_bytes() == b"https://jobs.lever.co/acme  # Acme\n"


def test_unreachable_outcome_is_stored_like_any_other(stack: Stack) -> None:
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\n")
    stack.log_run(_lever_404("acme"))

    stack.run(_resolver({"acme": Resolution("unreachable")}))

    row = stack.row(LEVER_ACME)
    assert row is not None and row.resolve_outcome == "unreachable"


def test_old_events_before_the_run_are_ignored(stack: Stack) -> None:
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\n")
    with open(stack.log, "a") as f:
        f.write(json.dumps({"ts": _BEFORE_START, **_lever_404("acme")}) + "\n")

    assert stack.run(_resolver()) == []

    assert stack.row(LEVER_ACME) is None


def test_dead_board_with_no_mapped_line_is_skipped(stack: Stack) -> None:
    """The adapters read an indented ``#`` line that ``parse_feed_lines`` skips: no row, no error."""
    stack.feed.write_bytes(b"  # https://boards.greenhouse.io/acme\n")
    stack.log_run({"event": "greenhouse_fetch_skip", "slug": "acme", "status": 404})
    fake = _resolver()

    assert stack.run(fake) == []

    assert store.all_rows(stack.conn) == []
    assert fake.calls == []
    assert stack.events("board_repair_failed") == []


def test_earlier_line_for_the_same_board_prunes_the_old_row(stack: Stack) -> None:
    """Rows exist only for a board's first line: one that is no longer first is pruned."""
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\n")
    stack.log_run(_lever_404("acme"))
    stack.run(_resolver())
    assert stack.row(LEVER_ACME) is not None

    earlier = "https://jobs.lever.co/acme/"
    stack.feed.write_bytes(f"{earlier}  # Acme\nhttps://jobs.lever.co/acme  # Acme\n".encode())
    fake = _resolver()
    stack.run(fake)

    assert stack.row(LEVER_ACME) is None
    assert [r.address for r in store.all_rows(stack.conn)] == [earlier]
    assert fake.calls == [("Acme", "lever", "acme")]
    assert stack.events("board_repair_failed") == []


# ── fail-soft ────────────────────────────────────────────────────────────


def test_missing_feed_file_and_log_do_not_raise(stack: Stack) -> None:
    """Review Focus 5: no feed, no log, one unrepaired row -> nothing written, the row cleared."""
    store.record_dead(stack.conn, LEVER_ACME, "lever", "Acme", T0)

    assert stack.run(_resolver()) == []

    assert stack.row(LEVER_ACME) is None
    assert not stack.feed.exists()
    assert stack.events("board_repair_failed") == []


def test_unreadable_log_returns_and_keeps_rows(stack: Stack, tmp_path: Path) -> None:
    """Review Focus 5: a log that cannot be read stops the step without a crash, and prunes nothing."""
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\n")
    store.record_dead(stack.conn, LEVER_ACME, "lever", "Acme", T0)
    fake = _resolver()

    result = repair_dead_boards(stack.conn, RUN_START, base=stack.base, resolver=fake, log_path=str(tmp_path))

    assert result == []
    assert stack.row(LEVER_ACME) is not None
    assert fake.calls == []
    (failed,) = stack.events("board_repair_failed")
    assert failed["phase"] == "read_log"
    assert failed["error_type"] == "IsADirectoryError"


def test_unreadable_feed_file_returns_and_keeps_rows(stack: Stack) -> None:
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme \xff\n")
    store.record_dead(stack.conn, LEVER_ACME, "lever", "Acme", T0)

    assert stack.run(_resolver()) == []

    assert stack.row(LEVER_ACME) is not None
    (failed,) = stack.events("board_repair_failed")
    assert failed["phase"] == "read_feeds"
    assert failed["error_type"] == "UnicodeDecodeError"
    assert "error" in failed


def test_failed_write_keeps_the_file_and_logs(stack: Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    before = b"https://jobs.lever.co/acme  # Acme\n"
    stack.feed.write_bytes(before)
    stack.log_run(_lever_404("acme"))

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(board_repair.os, "replace", boom)

    assert stack.run(_resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme")})) == []

    assert stack.feed.read_bytes() == before
    (failed,) = stack.events("board_repair_failed")
    assert failed["phase"] == "write"
    assert failed["error_type"] == "OSError"
    assert "error" in failed
    row = stack.row(LEVER_ACME)
    assert row is not None and row.repaired_to is None
    assert stack.changes() == []
    assert not list(stack.feed.parent.glob("*.tmp"))


def test_a_failed_write_is_stored_as_unreachable(stack: Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    """A rewrite that keeps failing must not wait forever: as ``unreachable`` it alerts after 7 days (R4)."""
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\n")
    stack.log_run(_lever_404("acme"))

    def denied(*_a, **_k):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(board_repair.os, "replace", denied)

    assert stack.run(_resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme")})) == []

    row = stack.row(LEVER_ACME)
    assert row is not None
    assert row.resolve_outcome == "unreachable"
    assert row.last_resolve_at is not None
    assert row.repaired_to is None


def test_the_rewrite_keeps_the_file_owner(stack: Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\n")
    st = stack.feed.stat()
    stack.log_run(_lever_404("acme"))
    calls: list[tuple[str, int, int]] = []
    monkeypatch.setattr(board_repair.os, "chown", lambda p, uid, gid: calls.append((str(p), uid, gid)))

    assert stack.run(_resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme")})) == [(LEVER_ACME, ASHBY_ACME)]

    assert calls == [(str(stack.feed.with_suffix(".txt.repair.tmp")), st.st_uid, st.st_gid)]


def test_a_refused_chown_still_writes(stack: Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-root container cannot chown: the rewrite goes ahead with the writer's own owner."""
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\n")
    stack.log_run(_lever_404("acme"))

    def refused(*_a, **_k):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(board_repair.os, "chown", refused)

    assert stack.run(_resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme")})) == [(LEVER_ACME, ASHBY_ACME)]

    assert stack.feed.read_bytes() == b"https://jobs.ashbyhq.com/acme  # Acme\n"
    assert stack.events("board_repair_failed") == []
    assert not list(stack.feed.parent.glob("*.tmp"))


def test_a_lock_failure_is_logged_not_raised(stack: Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    before = b"https://jobs.lever.co/acme  # Acme\n"
    stack.feed.write_bytes(before)
    stack.log_run(_lever_404("acme"))

    def no_lock(_path=None):
        raise PermissionError("read-only config dir")

    monkeypatch.setattr(board_repair, "feed_urls_lock", no_lock)

    assert stack.run(_resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme")})) == []

    assert stack.feed.read_bytes() == before
    assert [e["phase"] for e in stack.events("board_repair_failed")] == ["lock"]
    row = stack.row(LEVER_ACME)
    assert row is not None and row.resolve_outcome == "unreachable"


def test_a_raising_resolver_is_logged_and_the_rest_go_on(stack: Stack) -> None:
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\nhttps://jobs.lever.co/widgetco  # Widget Co\n")
    stack.log_run(_lever_404("acme"), _lever_404("widgetco"))
    calls: list[str] = []

    def resolver(company, kind, slug, *, exclude=frozenset()):
        calls.append(slug)
        if slug == "acme":
            raise RuntimeError("boom")
        return Resolution("none_found")

    assert stack.run(resolver) == []

    assert calls == ["acme", "widgetco"]
    failed = stack.events("board_repair_failed")
    assert [(e["phase"], e["error_type"]) for e in failed] == [("resolve", "RuntimeError")]
    raised = stack.row(LEVER_ACME)
    assert raised is not None
    assert raised.last_resolve_at is not None  # it gives up its slot to the oldest try next run
    assert raised.resolve_outcome is None
    row = stack.row("https://jobs.lever.co/widgetco")
    assert row is not None and row.resolve_outcome == "none_found"


def test_a_failed_undone_read_skips_the_board_and_touches_it(stack: Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the undone moves, a resolve could repeat one: skip the board this run."""
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\n")
    stack.log_run(_lever_404("acme"))

    def broken(_conn, _board):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(board_repair, "undone_targets", broken)
    fake = _resolver()

    assert stack.run(fake) == []

    assert fake.calls == []
    assert [e["phase"] for e in stack.events("board_repair_failed")] == ["read_changes"]
    row = stack.row(LEVER_ACME)
    assert row is not None and row.last_resolve_at is not None


def test_a_non_oserror_in_the_write_leaves_no_temp_file(stack: Stack) -> None:
    """A lone surrogate in the provider name cannot be encoded: the temp file goes, the feed stays."""
    before = b"https://jobs.lever.co/acme\n"
    stack.feed.write_bytes(before)
    stack.log_run(_lever_404("acme"))

    assert stack.run(_resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme\ud800")})) == []

    assert stack.feed.read_bytes() == before
    assert not list(stack.feed.parent.glob("*.tmp"))
    assert [(e["phase"], e["error_type"]) for e in stack.events("board_repair_failed")] == [
        ("write", "UnicodeEncodeError")
    ]
    row = stack.row(LEVER_ACME)
    assert row is not None
    assert row.repaired_to is None
    assert row.last_resolve_at is not None
    assert row.resolve_outcome == "unreachable"  # a failing rewrite is never silent forever (R4)
    assert stack.changes() == []


def test_a_failed_db_write_is_rolled_back_before_the_next_resolve(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A half-done write is rolled back, so no transaction is open into the next board's network calls."""
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\nhttps://jobs.lever.co/widgetco  # Widget Co\n")
    stack.log_run(_lever_404("acme"), _lever_404("widgetco"))

    def half_done(conn, address, *_a):
        conn.execute("UPDATE dead_boards SET alerted_at = 'half-done' WHERE address = ?", (address,))
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(board_repair.store, "mark_repaired", half_done)
    fake = _resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme")})

    assert stack.run(fake) == [(LEVER_ACME, ASHBY_ACME)]  # Stack.run checks the open transaction

    assert [c[2] for c in fake.calls] == ["acme", "widgetco"]
    assert [e["phase"] for e in stack.events("board_repair_failed")] == ["update"]
    row = stack.row(LEVER_ACME)
    assert row is not None and row.alerted_at is None
    assert stack.conn.in_transaction is False


def test_a_failed_record_still_marks_the_repair(stack: Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    """The file already changed, so the event, the row and the return value must still say so."""
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\n")
    stack.log_run(_lever_404("acme"))

    def broken(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(board_repair, "record_lever", broken)

    assert stack.run(_resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme")})) == [(LEVER_ACME, ASHBY_ACME)]

    assert [e["phase"] for e in stack.events("board_repair_failed")] == ["record"]
    assert len(stack.events("board_repaired")) == 1
    row = stack.row(LEVER_ACME)
    assert row is not None and row.repaired_to == ASHBY_ACME


def test_repair_waits_for_a_save_holding_the_lock(stack: Stack) -> None:
    """A page save holding the lock is never overwritten: the repair re-reads after it."""
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\n")
    stack.log_run(_lever_404("acme"))
    saved = b"# saved\nhttps://jobs.lever.co/acme  # Acme\nhttps://boards.greenhouse.io/widgetco\n"
    result: list = []
    fake = _resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme")})
    with feed_urls_lock(stack.feed):
        worker = threading.Thread(target=lambda: result.append(stack.run(fake)))
        worker.start()
        time.sleep(0.3)
        assert worker.is_alive()  # blocked on the lock, has not written
        assert stack.feed.read_bytes() == b"https://jobs.lever.co/acme  # Acme\n"
        stack.feed.write_bytes(saved)  # the page save, under the lock
    worker.join(timeout=5)
    assert result == [[(LEVER_ACME, ASHBY_ACME)]]
    assert stack.feed.read_bytes() == (
        b"# saved\nhttps://jobs.ashbyhq.com/acme  # Acme\nhttps://boards.greenhouse.io/widgetco\n"
    )
    assert stack.events("board_repair_failed") == []


# ── an undone repair (U1) ────────────────────────────────────────────────


def _record_repair_row(conn: sqlite3.Connection, diff_summary: str | None) -> None:
    conn.execute(
        "INSERT INTO config_changes (lever, changed_by, change_summary, content_hash, diff_summary) "
        "VALUES ('feed_urls', 'board_repair', 'Moved Acme''s job board', 'h', ?)",
        (diff_summary,),
    )
    conn.commit()


def test_undone_repair_is_not_repeated(stack: Stack) -> None:
    before = b"https://jobs.lever.co/acme  # Acme\n"
    stack.feed.write_bytes(before)
    _record_repair_row(stack.conn, json.dumps({"old": LEVER_ACME, "new": ASHBY_ACME}))
    stack.log_run(_lever_404("acme"))
    fake = _resolver()

    assert stack.run(fake) == []

    assert fake.excludes == [frozenset({("ashby", "acme")})]
    row = stack.row(LEVER_ACME)
    assert row is not None and row.resolve_outcome == "none_found"
    assert stack.feed.read_bytes() == before


def test_repair_diff_summary_format_is_locked(stack: Stack) -> None:
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\n")
    stack.log_run(_lever_404("acme"))

    stack.run(_resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme")}))

    (diff,) = stack.conn.execute("SELECT diff_summary FROM config_changes").fetchone()
    assert diff == '{"old": "https://jobs.lever.co/acme", "new": "https://jobs.ashbyhq.com/acme"}'
    assert undone_targets(stack.conn, _LEVER_ACME_BOARD) == frozenset({("ashby", "acme")})

    for junk in (None, "not json", "[]", '{"old": "https://jobs.lever.co/other", "new": "https://jobs.ashbyhq.com/x"}'):
        _record_repair_row(stack.conn, junk)
    assert undone_targets(stack.conn, _LEVER_ACME_BOARD) == frozenset({("ashby", "acme")})


def test_undone_targets_lowercases_the_slug_and_ignores_other_writers(stack: Stack) -> None:
    _record_repair_row(stack.conn, json.dumps({"old": LEVER_ACME, "new": "https://jobs.ashbyhq.com/Acme"}))
    stack.conn.execute(
        "INSERT INTO config_changes (lever, changed_by, change_summary, content_hash, diff_summary) "
        "VALUES ('feed_urls', 'manual', 's', 'h', ?)",
        (json.dumps({"old": LEVER_ACME, "new": "https://boards.greenhouse.io/acme"}),),
    )
    stack.conn.commit()

    assert undone_targets(stack.conn, _LEVER_ACME_BOARD) == frozenset({("ashby", "acme")})
    assert undone_targets(stack.conn, BoardRef("lever", "widgetco")) == frozenset()


@pytest.mark.parametrize(
    ("line", "slug"),
    [
        (b"https://jobs.lever.co/acme/  # Acme\n", "acme"),
        (b"http://jobs.lever.co/acme  # Acme\n", "acme"),
        (b"https://jobs.lever.co/ACME  # Acme\n", "ACME"),
        (b"https://jobs.lever.co/acme?lever-source=careers  # Acme\n", "acme"),
    ],
    ids=["trailing-slash", "http", "uppercase-slug", "query-string"],
)
def test_an_undo_in_another_spelling_is_not_repeated(stack: Stack, line: bytes, slug: str) -> None:
    """U1 compares boards, not address text: any spelling of the old board's address is an undo."""
    stack.feed.write_bytes(line)
    _record_repair_row(stack.conn, json.dumps({"old": LEVER_ACME, "new": ASHBY_ACME}))
    stack.log_run(_lever_404(slug))
    excludes: list[frozenset[tuple[str, str]]] = []

    def resolver(company, kind, slug, *, exclude=frozenset()):
        """Like ``resolve``: an excluded target is never tried, so the undone move is not found."""
        excludes.append(exclude)
        if ("ashby", "acme") in exclude:
            return Resolution("none_found")
        return _moved("ashby", "acme", ASHBY_ACME, "Acme")

    assert stack.run(resolver) == []

    assert excludes == [frozenset({("ashby", "acme")})]
    assert stack.feed.read_bytes() == line
    assert len(stack.changes()) == 1  # only the earlier repair
    row = stack.row(line.decode().split()[0])
    assert row is not None and row.resolve_outcome == "none_found"


def test_undone_targets_matches_the_board_not_the_address_text(stack: Stack) -> None:
    _record_repair_row(stack.conn, json.dumps({"old": "https://jobs.lever.co/Acme/", "new": ASHBY_ACME}))
    _record_repair_row(stack.conn, json.dumps({"old": 7, "new": GREENHOUSE_ACME}))  # not text: skipped
    _record_repair_row(stack.conn, json.dumps({"old": "not a board", "new": GREENHOUSE_ACME}))

    assert undone_targets(stack.conn, _LEVER_ACME_BOARD) == frozenset({("ashby", "acme")})
    assert undone_targets(stack.conn, BoardRef("lever", "ACME")) == frozenset({("ashby", "acme")})
    assert undone_targets(stack.conn, BoardRef("greenhouse", "acme")) == frozenset()
    assert undone_targets(stack.conn, BoardRef("lever", "widgetco")) == frozenset()


def test_board_repaired_event_is_not_a_health_check_error(stack: Stack) -> None:
    stack.feed.write_bytes(b"https://jobs.lever.co/acme  # Acme\n")
    stack.log_run(_lever_404("acme"))

    stack.run(_resolver({"acme": _moved("ashby", "acme", ASHBY_ACME, "Acme")}))

    (event,) = stack.events("board_repaired")
    assert not {"error", "exception", "failed"} & set(event)
    assert "error" not in event["event"]
