"""Row choices saved per chip (#1403, D4): ``POST /jobs/view-prefs`` and the cold-load merge.

The page writes UI preferences only, never job state: one ``view_prefs`` row, ``tab='jobs'``,
holding ``<view>.show`` / ``<view>.rows`` pairs. Search, filters and sort are never stored.
"""

from __future__ import annotations

import re
import sqlite3
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qsl

import pytest
from fastapi.testclient import TestClient

from findajob.web import all_jobs, view_prefs
from findajob.web.app import create_app
from tests.job_page_seed import make_base, seed_job
from tests.plain_copy import visible_text


@pytest.fixture(autouse=True)
def _default_reasons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from findajob import config_loader

    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", tmp_path / "config" / "reject_reasons.yaml")


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def client(base: Path) -> TestClient:
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, follow_redirects=False)


@pytest.fixture()
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict]]:
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(all_jobs, "log_event", lambda event, **fields: seen.append((event, fields)))
    return seen


def _stored(base: Path) -> str | None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        row = conn.execute("SELECT query_string FROM view_prefs WHERE tab='jobs'").fetchone()
    finally:
        conn.close()
    return row[0] if row else None


def _all_prefs(base: Path) -> list[tuple]:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        return conn.execute("SELECT tab, query_string FROM view_prefs ORDER BY tab").fetchall()
    finally:
        conn.close()


def _pairs(stored: str | None) -> set[tuple[str, str]]:
    return set(parse_qsl(stored or "", keep_blank_values=True))


def _seed_prefs(base: Path, query_string: str) -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        view_prefs.save(conn, "jobs", query_string)
    finally:
        conn.close()


def _post(client: TestClient, data, **kw):
    return client.post("/jobs/view-prefs", data=data, **kw)


# --- Save ---------------------------------------------------------------------------------


def test_save_stores_the_chip_choices_and_redirects_to_the_canonical_url(base: Path, client: TestClient) -> None:
    resp = _post(
        client,
        {"view": "applied", "show": ["pay", "people"], "rows": "compact", "do": "save", "q": "dock"},
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/jobs/?view=applied&q=dock&show=pay,people&rows=compact"
    assert _stored(base) == "applied.show=pay,people&applied.rows=compact"
    assert "q=dock" not in (_stored(base) or "")


def test_a_second_save_for_another_chip_keeps_the_first_chips_pairs(base: Path, client: TestClient) -> None:
    _post(client, {"view": "applied", "show": ["pay", "people"], "rows": "compact", "do": "save"})
    _post(client, {"view": "new", "show": "notes", "do": "save"})
    assert _pairs(_stored(base)) == {
        ("applied.show", "pay,people"),
        ("applied.rows", "compact"),
        ("new.show", "notes"),
    }
    # Saving the same chip again replaces its pairs and leaves the other chip's alone.
    _post(client, {"view": "applied", "show": "place", "do": "save"})
    assert _pairs(_stored(base)) == {("applied.show", "place"), ("new.show", "notes")}
    assert ("applied.rows", "compact") not in _pairs(_stored(base))


def test_saving_with_nothing_ticked_stores_nothing_for_the_chip(base: Path, client: TestClient) -> None:
    """No extras and no compact is the default, so the chip's pairs are removed (and the last one deletes the row)."""
    _post(client, {"view": "applied", "show": "pay", "do": "save"})
    _post(client, {"view": "new", "show": "notes", "do": "save"})
    resp = _post(client, {"view": "applied", "do": "save"})
    assert resp.status_code == 303
    # The choice applies now: "none" is explicit in the URL.
    assert resp.headers["location"] == "/jobs/?view=applied&show="
    assert _pairs(_stored(base)) == {("new.show", "notes")}
    _post(client, {"view": "new", "do": "save"})
    assert _stored(base) is None


def test_the_stored_string_holds_only_row_choices_never_search_filters_or_sort(base: Path, client: TestClient) -> None:
    resp = _post(
        client,
        {
            "view": "applied",
            "show": "pay",
            "rows": "compact",
            "do": "save",
            "q": "dock",
            "sort": "company",
            "match": "strong,fair",
            "remote": "Hybrid",
            "found_from": "2026-03-01",
            "people": "1",
            "docs": "1",
        },
    )
    assert resp.status_code == 303
    stored = _stored(base)
    assert stored == "applied.show=pay&applied.rows=compact"
    for word in ("dock", "sort", "match", "remote", "found", "people=", "docs", "2026"):
        assert word not in stored
    # The redirect keeps what the user had on screen.
    location = resp.headers["location"]
    assert "q=dock" in location and "match=strong,fair" in location and "show=pay" in location


# --- Cold load ----------------------------------------------------------------------------


def test_a_cold_load_merges_the_saved_choices_into_the_url(base: Path, client: TestClient) -> None:
    _seed_prefs(base, "applied.show=pay,people&applied.rows=compact&new.show=notes")
    resp = client.get("/jobs/?view=applied")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/jobs/?view=applied&show=pay,people&rows=compact"
    other = client.get("/jobs/?view=new")
    assert other.headers["location"] == "/jobs/?view=new&show=notes"
    # The landing page renders the saved choices, and does not redirect again.
    landed = client.get(resp.headers["location"])
    assert landed.status_code == 200


def test_a_cold_load_keeps_the_search_and_filters_and_writes_them_canonically(base: Path, client: TestClient) -> None:
    _seed_prefs(base, "applied.show=pay&applied.rows=compact")
    resp = client.get("/jobs/?view=applied&q=x&match=good&match=strong&sort=company")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/jobs/?view=applied&q=x&sort=company&match=strong,good&show=pay&rows=compact"
    # An empty q and a repeated param do not survive into the redirect (the address bar ends canonical).
    resp = client.get("/jobs/?view=applied&q=&people=1&people=1")
    assert resp.headers["location"] == "/jobs/?view=applied&people=1&show=pay&rows=compact"


def test_an_explicit_empty_show_is_not_merged(base: Path, client: TestClient) -> None:
    _seed_prefs(base, "applied.show=pay&applied.rows=compact")
    for url in (
        "/jobs/?view=applied&show=",
        "/jobs/?view=applied&rows=compact",
        "/jobs/?view=applied&rows=",
        "/jobs/?view=applied&show=pay",
    ):
        assert client.get(url).status_code == 200, url


def test_a_show_naming_only_unknown_choices_counts_as_explicit(base: Path, client: TestClient) -> None:
    """``show=evil`` parses to "none", not to "unnamed": the URL did name ``show``, so no merge and no loop."""
    _seed_prefs(base, "applied.show=pay&applied.rows=compact")
    assert all_jobs.ListState.parse({"show": "evil"}).show == ()
    resp = client.get("/jobs/?view=applied&show=evil")
    assert resp.status_code == 200
    assert "Pay band" not in resp.text  # no extras: the saved choice did not apply


def test_a_cold_load_with_nothing_saved_renders_the_defaults(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="n1")
    assert client.get("/jobs/?view=new").status_code == 200
    # Saved choices for another chip do not redirect this one.
    _seed_prefs(base, "applied.show=pay")
    assert client.get("/jobs/?view=new").status_code == 200
    assert client.get("/jobs/").status_code == 200


def test_a_canonical_url_with_saved_choices_is_never_redirected(base: Path, client: TestClient) -> None:
    _seed_prefs(base, "applied.show=pay,people&applied.rows=compact")
    resp = client.get("/jobs/?view=applied")
    landing = client.get(resp.headers["location"])
    assert landing.status_code == 200
    assert "location" not in landing.headers


def test_a_cold_load_only_reads_it_writes_nothing(base: Path, client: TestClient) -> None:
    _seed_prefs(base, "applied.show=pay")
    before = _all_prefs(base)
    client.get("/jobs/?view=applied")
    client.get("/jobs/?view=applied&q=x&show=notes")
    assert _all_prefs(base) == before


def test_a_damaged_stored_row_is_ignored_value_by_value(base: Path, client: TestClient) -> None:
    _seed_prefs(base, "applied.show=pay,evil&applied.rows=huge&bogus.show=pay&applied.sort=company&junk")
    resp = client.get("/jobs/?view=applied")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/jobs/?view=applied&show=pay"
    assert client.get("/jobs/?view=new").status_code == 200


# --- Reset --------------------------------------------------------------------------------


def test_reset_removes_only_that_chips_pairs(base: Path, client: TestClient) -> None:
    _seed_prefs(base, "applied.show=pay&applied.rows=compact&new.show=notes")
    resp = _post(client, {"view": "applied", "do": "reset"})
    assert resp.status_code == 303
    assert resp.headers["location"] == "/jobs/?view=applied"
    assert _pairs(_stored(base)) == {("new.show", "notes")}


def test_resetting_the_last_chip_deletes_the_row(base: Path, client: TestClient) -> None:
    _seed_prefs(base, "applied.show=pay")
    resp = _post(client, {"view": "applied", "do": "reset", "q": "dock", "show": "pay", "rows": "compact"})
    assert resp.headers["location"] == "/jobs/?view=applied&q=dock"  # the saved choices are gone from the URL too
    assert _stored(base) is None
    assert _all_prefs(base) == []
    # Resetting with nothing saved is not an error.
    assert _post(client, {"view": "applied", "do": "reset"}).status_code == 303


def test_reset_leaves_the_boards_view_prefs_alone(base: Path, client: TestClient) -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        view_prefs.save(conn, "dashboard", "sort=company")
    finally:
        conn.close()
    _seed_prefs(base, "applied.show=pay")
    _post(client, {"view": "applied", "do": "reset"})
    assert _all_prefs(base) == [("dashboard", "sort=company")]


# --- Validation ---------------------------------------------------------------------------


@pytest.mark.parametrize("view", ["bogus", "", "../x", "applied.show", "ALL"])
def test_an_unknown_view_is_400_and_writes_nothing(base: Path, client: TestClient, view: str) -> None:
    assert _post(client, {"view": view, "show": "pay", "do": "save"}).status_code == 400
    assert _post(client, {"show": "pay", "do": "save"}).status_code == 400
    assert _all_prefs(base) == []


@pytest.mark.parametrize("action", ["", "delete", "SAVE", "save,reset"])
def test_an_unknown_action_is_400_and_writes_nothing(base: Path, client: TestClient, action: str) -> None:
    assert _post(client, {"view": "applied", "show": "pay", "do": action}).status_code == 400
    assert _post(client, {"view": "applied", "show": "pay"}).status_code == 400
    assert _all_prefs(base) == []


def test_unknown_choices_are_dropped_and_never_stored(base: Path, client: TestClient) -> None:
    resp = _post(
        client, {"view": "applied", "show": ["evil", "pay", "../../x", "pay,evil"], "rows": "huge", "do": "save"}
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/jobs/?view=applied&show=pay"
    assert _stored(base) == "applied.show=pay"


def test_a_search_over_200_characters_is_not_carried_into_the_url(client: TestClient) -> None:
    """The list state drops an over-long ``q`` (as on the GET page); the redirect never carries it."""
    resp = _post(client, {"view": "applied", "show": "pay", "do": "save", "q": "x" * 201})
    assert resp.status_code == 303
    assert resp.headers["location"] == "/jobs/?view=applied&show=pay"
    resp = _post(client, {"view": "applied", "show": "pay", "do": "save", "q": "x" * 200})
    assert "q=" + "x" * 200 in resp.headers["location"]


HOSTILE = [
    "dock\r\nSet-Cookie: a=b",
    "//evil.example/steal",
    "javascript:alert(1)",
    "https://evil.example/",
    "%0d%0aLocation: https://evil.example",
    "a b&view=all#frag",
]


@pytest.mark.parametrize("q", HOSTILE)
def test_the_location_is_built_from_parsed_state_and_never_echoes_a_request_value(client: TestClient, q: str) -> None:
    for do in ("save", "reset"):
        resp = _post(
            client, {"view": "applied", "show": "pay", "do": do, "q": q, "sort": q, "match": q, "found_from": q}
        )
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert location.startswith("/jobs/?view=applied")
        assert "\r" not in location and "\n" not in location
        assert "evil.example" not in location.replace("%2F", "/").split("?", 1)[0]
        assert "://" not in location.split("?", 1)[0]
        assert "set-cookie" not in resp.headers
        # What a ``q`` becomes is the list state's own rendering of it: percent-encoded, one parameter.
        parsed = dict(parse_qsl(location.split("?", 1)[1], keep_blank_values=True))
        assert parsed["view"] == "applied"
        assert set(parsed) <= {"view", "q", "show"}
        assert parsed.get("q", "").strip() == parsed.get("q", "")


def test_every_location_starts_with_the_list_path(base: Path, client: TestClient) -> None:
    for data in (
        {"view": "all", "do": "save"},
        {"view": "new", "show": "pay", "do": "save", "q": "dock"},
        {"view": "later", "do": "reset", "people": "1"},
        {"view": "check", "do": "save", "rows": "compact", "match": "weak"},
    ):
        resp = _post(client, data)
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/jobs/?view=")


# --- Busy writer (#1236) ------------------------------------------------------------------


def test_a_busy_writer_still_redirects_with_the_choices_and_logs_the_skip(
    base: Path, client: TestClient, events: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    def locked(*_a: object, **_k: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(view_prefs, "save", locked)
    resp = _post(client, {"view": "applied", "show": ["pay", "people"], "rows": "compact", "do": "save", "q": "dock"})
    assert resp.status_code == 303
    assert resp.headers["location"] == "/jobs/?view=applied&q=dock&show=pay,people&rows=compact"
    assert [e for e, _ in events] == ["all_jobs_prefs_save_skipped"]
    assert events[0][1]["view"] == "applied"
    assert _stored(base) is None


def test_a_busy_writer_on_reset_also_still_redirects(
    base: Path, client: TestClient, events: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_prefs(base, "applied.show=pay&new.show=notes")

    def locked(*_a: object, **_k: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(view_prefs, "save", locked)
    seed_job(base, fingerprint="r1", comp_estimate="Pay band A")
    resp = _post(client, {"view": "applied", "do": "reset"})
    assert resp.status_code == 303
    # The reset was skipped, so the saved row is still there: the URL names ``show`` (none) so the defaults
    # apply now, and it is not cold-loaded back to the saved choices.
    assert resp.headers["location"] == "/jobs/?view=applied&show="
    assert [e for e, _ in events] == ["all_jobs_prefs_save_skipped"]
    assert _stored(base) == "applied.show=pay&new.show=notes"  # nothing half-written
    landed = client.get(resp.headers["location"])
    assert landed.status_code == 200
    assert "Pay band A" not in landed.text
    # The negative pair: the same page reached bare is merged with the saved choices.
    assert client.get("/jobs/?view=applied").headers["location"] == "/jobs/?view=applied&show=pay"


def test_a_locked_row_read_on_a_real_busy_database_is_skipped_not_a_500(
    base: Path, client: TestClient, events: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real thing: another connection holds the write lock and the request's own wait is short."""
    from findajob.web import app as web_app

    holder = sqlite3.connect(base / "pipeline.db", isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    real_connect = web_app.connect
    monkeypatch.setattr(web_app, "connect", lambda path, **kw: real_connect(path, **{**kw, "timeout": 0.05}))
    try:
        resp = _post(client, {"view": "applied", "show": "pay", "do": "save"})
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert resp.status_code == 303
    assert resp.headers["location"] == "/jobs/?view=applied&show=pay"
    assert [e for e, _ in events] == ["all_jobs_prefs_save_skipped"]
    assert _stored(base) is None


def test_any_other_operational_error_is_not_swallowed(
    base: Path, events: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_a: object, **_k: object) -> None:
        raise sqlite3.OperationalError("no such table: view_prefs")

    monkeypatch.setattr(view_prefs, "save", broken)
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    strict = TestClient(app, follow_redirects=False, raise_server_exceptions=False)
    resp = _post(strict, {"view": "applied", "show": "pay", "do": "save"})
    assert resp.status_code == 500
    assert events == []
    # The same error raised straight from the helper propagates too.
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            all_jobs.save_display(conn, "applied", ("pay",), "")
        assert not conn.in_transaction  # the failed write was rolled back, not left holding the lock
    finally:
        conn.close()


# --- The read-modify-write is one transaction ---------------------------------------------


def test_the_write_lock_is_taken_before_the_row_is_read(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two saves for different chips cannot lose each other's pairs: the lock is held across read and write.

    While ``save_display`` reads the current row, a second connection tries to start its own write
    transaction and is refused, so it can only read the row after the first save has committed.
    """
    _seed_prefs(base, "new.show=notes")
    probe = sqlite3.connect(base / "pipeline.db", timeout=0, isolation_level=None)
    refused: list[str] = []
    real_load = view_prefs.load

    def load_and_probe(conn: sqlite3.Connection, tab: str) -> str | None:
        try:
            probe.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            refused.append(str(exc))
        else:
            probe.execute("ROLLBACK")
        return real_load(conn, tab)

    monkeypatch.setattr(view_prefs, "load", load_and_probe)
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        assert all_jobs.save_display(conn, "applied", ("pay",), "compact") is True
    finally:
        conn.close()
        probe.close()
    assert refused and "locked" in refused[0]
    assert _pairs(_stored(base)) == {("new.show", "notes"), ("applied.show", "pay"), ("applied.rows", "compact")}


def test_the_write_lock_is_still_held_when_the_row_is_written(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Held from the read through the write, not only during the read: a second connection is refused at save time."""
    probe = sqlite3.connect(base / "pipeline.db", timeout=0, isolation_level=None)
    refused: list[str] = []
    real_save = view_prefs.save
    real_reset = view_prefs.reset

    def probing(real):  # noqa: ANN001, ANN202
        def wrapper(conn: sqlite3.Connection, *args: object) -> None:
            try:
                probe.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                refused.append(str(exc))
            else:
                probe.execute("ROLLBACK")
            real(conn, *args)

        return wrapper

    monkeypatch.setattr(view_prefs, "save", probing(real_save))
    monkeypatch.setattr(view_prefs, "reset", probing(real_reset))
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        assert all_jobs.save_display(conn, "applied", ("pay",), "") is True
        assert all_jobs.reset_display(conn, "applied") is True  # the last chip: ``reset`` writes
        assert not conn.in_transaction  # and the lock is released afterwards
    finally:
        conn.close()
        probe.close()
    assert len(refused) == 2 and all("locked" in r for r in refused)
    assert _stored(base) is None


def test_the_transaction_is_ended_even_when_save_writes_nothing(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``view_prefs.save`` may return without committing; ``_update_prefs`` still ends its own transaction."""
    monkeypatch.setattr(view_prefs, "save", lambda *a, **k: None)
    conn = sqlite3.connect(base / "pipeline.db")
    other = sqlite3.connect(base / "pipeline.db", timeout=0)
    try:
        assert all_jobs.save_display(conn, "applied", ("pay",), "") is True
        assert not conn.in_transaction
        other.execute("BEGIN IMMEDIATE")  # the write lock is free
        other.rollback()
    finally:
        conn.close()
        other.close()


def test_a_connection_already_in_a_transaction_is_refused_not_joined(base: Path) -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute("BEGIN")
        with pytest.raises(RuntimeError, match="no open transaction"):
            all_jobs.save_display(conn, "applied", ("pay",), "")
        with pytest.raises(RuntimeError, match="no open transaction"):
            all_jobs.reset_display(conn, "applied")
        assert conn.in_transaction  # the caller's transaction is untouched
    finally:
        conn.close()


def test_two_saves_for_different_chips_keep_both(base: Path) -> None:
    first = sqlite3.connect(base / "pipeline.db")
    second = sqlite3.connect(base / "pipeline.db")
    try:
        assert all_jobs.save_display(first, "applied", ("pay",), "") is True
        assert all_jobs.save_display(second, "new", ("notes",), "compact") is True
        assert all_jobs.load_display(first, "applied") == (("pay",), "")
        assert all_jobs.load_display(first, "new") == (("notes",), "compact")
        assert all_jobs.reset_display(second, "applied") is True
        assert all_jobs.load_display(first, "applied") == (None, "")
    finally:
        first.close()
        second.close()


# --- Cross-site ---------------------------------------------------------------------------


def test_job_list_prefs_reject_cross_site(base: Path, client: TestClient) -> None:
    _seed_prefs(base, "applied.show=pay")
    before = _all_prefs(base)
    for do in ("save", "reset"):
        resp = _post(
            client,
            {"view": "applied", "show": "notes", "do": do},
            headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
        )
        assert resp.status_code == 403
        assert "cross-site" in resp.text.lower()
        assert _all_prefs(base) == before
    # The same post from the page itself is accepted (the negative pair).
    ok = _post(client, {"view": "applied", "show": "notes", "do": "save"}, headers={"Sec-Fetch-Site": "same-origin"})
    assert ok.status_code == 303
    assert _all_prefs(base) != before


# --- The sheet ----------------------------------------------------------------------------


class _Collect(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))


def _sheet(html: str) -> str:
    start = html.index('id="show-sheet"')
    return html[html.rindex("<dialog", 0, start) : html.index("</dialog>", start)]


def test_the_show_sheet_is_a_post_form_to_the_prefs_route(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="s1")
    html = client.get(
        "/jobs/?view=applied&q=dock&sort=company&match=strong,fair&people=1&show=pay,notes&rows=compact"
    ).text
    sheet = _sheet(html)
    parser = _Collect()
    parser.feed(sheet)
    forms = [a for t, a in parser.tags if t == "form" and a.get("action")]
    assert len(forms) == 1
    assert forms[0]["method"] == "post" and forms[0]["action"] == "/jobs/view-prefs"
    inputs = {(a["name"], a.get("value")): a for t, a in parser.tags if t == "input" and a.get("name")}
    # The checkboxes reflect the current choices.
    assert "checked" in inputs[("show", "pay")] and "checked" in inputs[("show", "notes")]
    assert "checked" not in inputs[("show", "place")]
    assert "checked" in inputs[("rows", "compact")]
    # Hidden fields carry the view and the rest of the state, but not the choices themselves.
    assert inputs[("view", "applied")]["type"] == "hidden"
    assert inputs[("q", "dock")]["type"] == "hidden"
    assert inputs[("sort", "company")]["type"] == "hidden"
    assert inputs[("match", "strong,fair")]["type"] == "hidden"
    assert inputs[("people", "1")]["type"] == "hidden"
    assert not [k for k, a in inputs.items() if k[0] in ("show", "rows") and a["type"] == "hidden"]
    buttons = {a.get("value"): a for t, a in parser.tags if t == "button" and a.get("name") == "do"}
    assert set(buttons) == {"save", "reset"}
    text = visible_text(sheet)
    assert "Save" in text and "Reset view" in text
    assert "Show jobs" not in text
    assert "Compact rows" in text and "One line per job, without the extras above." in text


def test_the_show_sheet_unchecked_when_nothing_is_chosen(base: Path, client: TestClient) -> None:
    html = client.get("/jobs/?view=new").text
    parser = _Collect()
    parser.feed(_sheet(html))
    checked = [a for t, a in parser.tags if t == "input" and a.get("name") in ("show", "rows") and "checked" in a]
    assert checked == []


def test_the_show_sheet_of_a_cold_load_shows_the_saved_choices(base: Path, client: TestClient) -> None:
    _seed_prefs(base, "applied.show=people&applied.rows=compact")
    url = client.get("/jobs/?view=applied").headers["location"]
    parser = _Collect()
    parser.feed(_sheet(client.get(url).text))
    checked = {
        (a["name"], a["value"])
        for t, a in parser.tags
        if t == "input" and "checked" in a and a["name"] in ("show", "rows")
    }
    assert checked == {("show", "people"), ("rows", "compact")}


# --- Chip links ---------------------------------------------------------------------------


def test_a_chip_link_keeps_search_and_sort_but_not_the_row_choices(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="c1")
    html = client.get("/jobs/?view=applied&show=pay&rows=compact&q=dock&sort=company").text
    assert 'href="/jobs/?view=all&amp;q=dock&amp;sort=company"' in html
    assert not [h for h in re.findall(r'class="chip[^"]*" href="([^"]*)"', html) if "show=" in h or "rows=" in h]
    # Clear all and an active filter's remove link keep the row choices (unchanged behaviour).
    assert 'href="/jobs/?view=applied&amp;show=pay&amp;rows=compact"' in html


def test_following_a_chip_link_lands_on_that_chips_own_saved_choices(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="c2")
    _seed_prefs(base, "all.show=people")
    html = client.get("/jobs/?view=applied&show=pay&q=dock&sort=company").text
    href = re.search(r'class="chip" href="(/jobs/\?view=all[^"]*)"', html)
    assert href is not None
    url = href.group(1).replace("&amp;", "&")
    assert url == "/jobs/?view=all&q=dock&sort=company"
    resp = client.get(url)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/jobs/?view=all&q=dock&sort=company&show=people"
