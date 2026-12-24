"""#1485: ``POST /archive-closed/``, its undo, and the notices on ``/next/``. Every job here is fictional."""

from __future__ import annotations

import sqlite3
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from findajob import actions, audit
from findajob.actions import SweepResult
from findajob.list_digest import list_digest
from findajob.web import return_to
from findajob.web.app import create_app
from tests.conftest import init_test_db
from tests.job_page_seed import add_posting_check, make_base, seed_job
from tests.plain_copy import assert_plain

PATH = "/archive-closed/"
_CLOSED = "2026-03-11 08:00:00"
CHANGED = "Nothing was archived. The closed jobs have changed since this page loaded. Check them and try again."
NONE_LEFT = "No closed jobs are left to archive. Any you archived are in the Archived list on All jobs."
NOTHING_TO_UNDO = "Nothing to undo. Those jobs are already back in your lists."
BUSY = "findajob is busy right now. Try again in a minute."
UNDONE_ONE = "Undone. The job is back in your lists."
UNDONE = "Undone. The jobs are back in your lists."
ARCHIVED_ONE = "Archived 1 job. It's in the Archived list on All jobs."
ARCHIVED_TWO = "Archived 2 jobs. They're in the Archived list on All jobs."


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    return make_base(tmp_path, monkeypatch)


def _client(base: Path) -> TestClient:
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, follow_redirects=False)


@pytest.fixture()
def client(base: Path) -> TestClient:
    return _client(base)


def _closed_job(base: Path, fp: str) -> str:
    job_id = seed_job(base, fingerprint=fp)
    add_posting_check(base, job_id, missed=_CLOSED, closed=_CLOSED)
    return job_id


def _sql(base: Path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        rows = conn.execute(sql).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def _rows(base: Path) -> tuple[list[tuple], list[tuple]]:
    return (
        _sql(base, "SELECT fingerprint, stage, archived_at, archive_batch FROM jobs ORDER BY id"),
        _sql(base, "SELECT * FROM audit_log ORDER BY id"),
    )


def _archived(base: Path) -> set[str]:
    return {r[0] for r in _sql(base, "SELECT fingerprint FROM jobs WHERE archived_at IS NOT NULL")}


class _Notices(HTMLParser):
    """The text of each ``job-notice`` (without its buttons) and the post forms inside it."""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[tuple[str, list[str]]] = []
        self._tag: str | None = None
        self._text = ""
        self._forms: list[str] = []
        self._in_button = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if self._tag is None and "job-notice" in (a.get("class") or "").split():
            self._tag, self._text, self._forms = tag, "", []
        elif self._tag is not None and tag == "form":
            self._forms.append(a.get("action") or "")
        elif self._tag is not None and tag == "button":
            self._in_button = True

    def handle_data(self, data: str) -> None:
        if self._tag is not None and not self._in_button:
            self._text += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "button":
            self._in_button = False
        if tag == self._tag:
            self.found.append((" ".join(self._text.split()), self._forms))
            self._tag = None


def _notices(client: TestClient, url: str) -> list[tuple[str, list[str]]]:
    response = client.get(url)
    assert response.status_code == 200, url
    assert_plain(response.text)
    parser = _Notices()
    parser.feed(response.text)
    return parser.found


def _seen(base: Path) -> str:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        return list_digest(actions.closed_job_ids(conn))
    finally:
        conn.close()


def _post(client: TestClient, seen: str) -> str:
    response = client.post(PATH, data={"seen": seen})
    assert response.status_code == 303
    return response.headers["location"]


@pytest.mark.parametrize(
    ("count", "archived", "undone"),
    [(1, ARCHIVED_ONE, UNDONE_ONE), (2, ARCHIVED_TWO, UNDONE)],
)
def test_archive_then_undo_from_the_notice(
    base: Path, client: TestClient, count: int, archived: str, undone: str
) -> None:
    for i in range(count):
        _closed_job(base, f"gone{i}")
    seed_job(base, fingerprint="open")

    location = _post(client, _seen(base))

    query = parse_qs(urlsplit(location).query)
    assert query["done"] == ["closed_archived"]
    (batch,) = query["batch"]
    assert actions.CLOSED_BATCH_RE.match(batch)
    assert _archived(base) == {f"gone{i}" for i in range(count)}
    undo = f"{PATH}undo/{batch}"
    assert _notices(client, location) == [(archived, [undo])]

    response = client.post(undo)
    assert response.status_code == 303
    back = response.headers["location"]
    assert back == f"/next/?done=closed_undone&n={count}"
    assert _archived(base) == set()
    assert _notices(client, back) == [(undone, [])]
    assert _notices(client, location) == []  # nothing is left under the batch

    again = client.post(undo).headers["location"]
    assert again == "/next/?action_error=closed_undo_none"
    assert _notices(client, again) == [(NOTHING_TO_UNDO, [])]


def test_the_notice_counts_the_jobs_still_archived(base: Path, client: TestClient) -> None:
    _closed_job(base, "a")
    _closed_job(base, "b")
    location = _post(client, _seen(base))
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    try:
        assert actions.request_unarchive(conn, "a").outcome == "done"
    finally:
        conn.close()

    ((text, _forms),) = _notices(client, location)

    assert text == ARCHIVED_ONE


@pytest.mark.parametrize("seen", ["0" * 16, "", None])
def test_a_changed_set_archives_nothing_and_says_so(base: Path, client: TestClient, seen: str | None) -> None:
    _closed_job(base, "a")
    before = _rows(base)

    response = client.post(PATH, data={} if seen is None else {"seen": seen})

    assert response.headers["location"] == "/next/?action_error=closed_changed"
    assert _rows(base) == before
    assert _notices(client, response.headers["location"]) == [(CHANGED, [])]


def test_no_closed_job_left_says_so(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="open")
    before = _rows(base)

    location = _post(client, list_digest(["id-gone"]))

    assert location == "/next/?action_error=closed_none"
    assert _rows(base) == before
    assert _notices(client, location) == [(NONE_LEFT, [])]


def test_a_double_click_says_where_the_jobs_are(base: Path, client: TestClient) -> None:
    _closed_job(base, "a")
    seen = _seen(base)
    _post(client, seen)
    before = _rows(base)

    second = _post(client, seen)

    assert second == "/next/?action_error=closed_none"
    assert _rows(base) == before


def test_a_busy_database_says_so_for_both_posts(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _closed_job(base, "a")
    before = _rows(base)
    batch = "closed-" + "a" * 32
    monkeypatch.setattr(actions, "request_archive_closed", lambda db, seen: SweepResult("busy"))
    monkeypatch.setattr(actions, "request_undo_archive_closed", lambda db, b: SweepResult("busy", b))

    for response in (client.post(PATH, data={"seen": "x"}), client.post(f"{PATH}undo/{batch}")):
        assert response.status_code == 303
        assert response.headers["location"] == "/next/?action_error=save_busy"
        assert _notices(client, response.headers["location"]) == [(BUSY, [])]
    assert _rows(base) == before


@pytest.mark.parametrize("batch", ["x", "closed-ZZ", "closed-" + "A" * 32, "sweep-" + "a" * 32])
def test_undo_with_a_bad_batch_is_404(client: TestClient, batch: str) -> None:
    assert client.post(f"{PATH}undo/{batch}").status_code == 404


@pytest.mark.parametrize(
    "query",
    [
        "done=closed_archived",
        "done=closed_archived&batch=not-a-batch",
        "done=closed_archived&batch=%3Cscript%3Ealert(1)%3C/script%3E",
        "done=closed_archived&batch=closed-" + "0" * 32,
        "done=closed_archived&batch=sweep-" + "0" * 32,
        "done=evil&batch=closed-" + "0" * 32 + "&n=7777",
    ],
)
def test_a_crafted_address_shows_nothing_and_is_not_echoed(base: Path, client: TestClient, query: str) -> None:
    seed_job(base, fingerprint="a", archived_at="2026-03-10T10:00:00+00:00", archive_batch="sweep-" + "0" * 32)

    assert _notices(client, f"/next/?{query}") == []
    html = client.get(f"/next/?{query}").text
    assert "not-a-batch" not in html and "alert(1)" not in html and "0" * 32 not in html and "7777" not in html


@pytest.mark.parametrize("n", ["", "1001", "abc", "-1"])
def test_an_uncounted_undo_reads_in_the_plural(client: TestClient, n: str) -> None:
    assert _notices(client, f"/next/?done=closed_undone&n={n}") == [(UNDONE, [])]


def test_the_next_url_keeps_a_batch_only_with_a_done_code() -> None:
    batch = "closed-" + "a" * 32
    assert return_to.next_url(done="closed_archived", batch=batch) == f"/next/?done=closed_archived&batch={batch}"
    assert return_to.next_url(error="closed_none", batch=batch) == "/next/?action_error=closed_none"
    assert return_to.next_url(done="x", batch="a/b&c=d") == "/next/?done=x"


@pytest.mark.parametrize("path", [PATH, PATH + "undo/closed-" + "a" * 32])
def test_before_onboarding_both_posts_go_to_onboarding_and_write_nothing(
    path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    gone = _closed_job(tmp_path, "gone")
    seed_job(
        tmp_path,
        fingerprint="back",
        archived_at="2026-03-11T10:00:00+00:00",
        archive_batch="closed-" + "a" * 32,
    )
    before = _rows(tmp_path)

    response = _client(tmp_path).post(path, data={"seen": list_digest([gone])})

    assert response.status_code == 307
    assert response.headers["location"] == "/onboarding/"
    assert _rows(tmp_path) == before
