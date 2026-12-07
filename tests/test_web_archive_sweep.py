"""The Archive old jobs page, ``/settings/archive-old/`` (#1466, Task 3).

A plain-form Settings page: a count for each list, a confirm that archives every waiting job found N or
more days ago as one sweep, and an Undo for that sweep. Every job here is fictional.
"""

from __future__ import annotations

import html as htmllib
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions
from tests.job_page_seed import make_base, seed_job
from tests.plain_copy import assert_plain

PAGE = "/settings/archive-old/"
BATCH_RE = re.compile(r"sweep-[0-9a-f]{32}")


def _ago(days: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def client(base: Path) -> TestClient:
    from findajob.web.app import create_app

    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, follow_redirects=False)


def _seed_default(base: Path) -> None:
    """One old job in each list, one recent, one never swept."""
    seed_job(base, fingerprint="w", stage="scored", created_at=_ago(40))
    seed_job(base, fingerprint="r", stage="briefing_ready", created_at=_ago(40))
    seed_job(base, fingerprint="l", stage="waitlisted", created_at=_ago(40))
    seed_job(base, fingerprint="new", stage="scored", created_at=_ago(10))
    seed_job(base, fingerprint="ap", stage="applied", created_at=_ago(40))


def _archived(base: Path) -> set[str]:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        return {r[0] for r in conn.execute("SELECT fingerprint FROM jobs WHERE archived_at IS NOT NULL")}
    finally:
        conn.close()


class _Page(HTMLParser):
    """The page's inputs, checkboxes and post forms inside the archive-old section."""

    def __init__(self) -> None:
        super().__init__()
        self.in_section = 0
        self.inputs: list[dict[str, str | None]] = []
        self.forms: list[tuple[str, str]] = []
        self.buttons: list[str] = []
        self._action: str | None = None
        self._label = ""
        self._in_button = False
        self._btn = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "section" and a.get("data-testid") == "archive-old":
            self.in_section = 1
        if not self.in_section:
            return
        if tag == "input":
            self.inputs.append(a)
        if tag == "form" and a.get("method") == "post":
            self._action, self._label = a.get("action") or "", ""
        if tag == "button":
            self._in_button, self._btn = True, ""

    def handle_data(self, data: str) -> None:
        if self._action is not None:
            self._label += data
        if self._in_button:
            self._btn += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "button" and self._in_button:
            self.buttons.append(" ".join(self._btn.split()))
            self._in_button = False
        if tag == "form" and self._action is not None:
            self.forms.append((self._action, " ".join(self._label.split())))
            self._action = None


def _parse(html: str) -> _Page:
    page = _Page()
    page.feed(html)
    return page


def _section(html: str) -> str:
    start = html.index('data-testid="archive-old"')
    return html[html.rfind("<section", 0, start) : html.index("</section>", start) + len("</section>")]


def _text(html: str) -> str:
    return " ".join(htmllib.unescape(re.sub(r"<[^>]+>", " ", _section(html))).split())


def _get(client: TestClient, url: str) -> str:
    r = client.get(url)
    assert r.status_code == 200, (url, r.status_code)
    return r.text


def _checked(page: _Page) -> dict[str, bool]:
    return {str(i["value"]): "checked" in i for i in page.inputs if i.get("name") == "list"}


def test_default_page_has_days_field_three_lists_and_the_default_ticks(client: TestClient, base: Path) -> None:
    _seed_default(base)
    html = _get(client, PAGE)
    page = _parse(html)
    days = [i for i in page.inputs if i.get("name") == "days"]
    assert len(days) == 1 and days[0]["value"] == "30" and days[0]["aria-label"] == "Number of days"
    assert _checked(page) == {"waiting": True, "ready": True, "later": False}
    text = _text(html)
    for label in ("Waiting for you to decide", "Ready for you", "Later", "Choose what to archive"):
        assert label in text
    assert text.count("1 job") >= 3 and "1 jobs" not in text
    assert "Archive ticked jobs" in page.buttons and "Count again" in page.buttons
    assert "Archive old jobs" in html and "<title>Archive old jobs — Settings</title>" in html.replace("\n", "")


def test_page_has_the_settings_sub_nav_entry(client: TestClient) -> None:
    html = _get(client, PAGE)
    assert 'href="/settings/archive-old/"' in html and 'aria-current="page"' in html


def test_days_and_list_in_the_query_change_the_counts_and_the_ticks(client: TestClient, base: Path) -> None:
    _seed_default(base)
    seed_job(base, fingerprint="w15", stage="scored", created_at=_ago(15))
    assert "No jobs" in _text(_get(client, PAGE + "?days=60"))
    seven = _text(_get(client, PAGE + "?days=7"))
    assert "3 jobs" in seven  # the scored jobs found 40, 15 and 10 days ago
    html = _get(client, PAGE + "?days=30&list=later")
    assert _checked(_parse(html)) == {"waiting": False, "ready": False, "later": True}
    html = _get(client, PAGE + "?days=30&list=bogus&list=ready")
    assert _checked(_parse(html)) == {"waiting": False, "ready": True, "later": False}


@pytest.mark.parametrize("raw", ["0", "abc", "99999", "-3", "3651", "", "30%0A", "%EF%BC%93%EF%BC%90"])
def test_bad_days_shows_the_error_and_no_confirm_button(client: TestClient, base: Path, raw: str) -> None:
    _seed_default(base)
    html = _get(client, PAGE + f"?days={raw}")
    page = _parse(html)
    assert "Enter a number of days from 1 to 3650." in _text(html)
    assert "Archive ticked jobs" not in page.buttons
    if raw.isalpha() or len(raw) > 3:
        assert raw not in html  # a crafted value is never echoed back


def test_nothing_old_shows_the_empty_line_and_no_confirm_button(client: TestClient, base: Path) -> None:
    seed_job(base, fingerprint="new", stage="scored", created_at=_ago(3))
    html = _get(client, PAGE)
    assert "Nothing to archive. No waiting jobs were found 30 or more days ago." in _text(html)
    assert "Archive ticked jobs" not in _parse(html).buttons


def test_post_archives_the_defaults_and_the_result_offers_undo(client: TestClient, base: Path) -> None:
    _seed_default(base)
    r = client.post(PAGE, data={"days": "30", "counted_days": "30", "list": ["waiting", "ready"]})
    assert r.status_code == 303
    location = r.headers["location"]
    assert location.startswith(PAGE + "?done=swept&batch=sweep-")
    assert _archived(base) == {"w", "r"}
    html = _get(client, location)
    text = _text(html)
    assert "Archived 2 jobs. They're in the Archived list on All jobs." in text
    page = _parse(html)
    batch = BATCH_RE.search(location).group(0)  # type: ignore[union-attr]
    assert (f"/settings/archive-old/undo/{batch}", "Undo this sweep") in page.forms
    assert 'href="/jobs/?view=archived"' in html and "See archived jobs" in text


def test_a_single_job_result_reads_in_the_singular(client: TestClient, base: Path) -> None:
    seed_job(base, fingerprint="w", stage="scored", created_at=_ago(40))
    r = client.post(PAGE, data={"days": "30", "counted_days": "30", "list": ["waiting"]})
    text = _text(_get(client, r.headers["location"]))
    assert "Archived 1 job. It's in the Archived list on All jobs." in text


def test_later_is_swept_only_when_ticked(client: TestClient, base: Path) -> None:
    _seed_default(base)
    client.post(PAGE, data={"days": "30", "counted_days": "30", "list": ["waiting", "ready"]})
    assert "l" not in _archived(base)
    r = client.post(PAGE, data={"days": "30", "counted_days": "30", "list": ["later"]})
    assert r.status_code == 303 and "done=swept" in r.headers["location"]
    assert "l" in _archived(base)


def test_post_with_no_list_writes_nothing(client: TestClient, base: Path) -> None:
    _seed_default(base)
    r = client.post(PAGE, data={"days": "30", "counted_days": "30"})
    assert r.status_code == 303
    assert "done=none_ticked" in r.headers["location"]
    assert _archived(base) == set()
    assert "Tick at least one list to archive." in _text(_get(client, r.headers["location"]))


def test_post_with_nothing_old_says_so(client: TestClient, base: Path) -> None:
    seed_job(base, fingerprint="new", stage="scored", created_at=_ago(3))
    r = client.post(PAGE, data={"days": "30", "counted_days": "30", "list": ["waiting"]})
    assert r.status_code == 303 and "done=nothing" in r.headers["location"]
    text = _text(_get(client, r.headers["location"]))
    assert "Nothing was archived. No jobs in the ticked lists were found that long ago." in text


@pytest.mark.parametrize("raw", ["", "0", "abc", "99999", "-1", "30\n", "\uff13\uff10"])
def test_post_with_bad_days_is_400(client: TestClient, base: Path, raw: str) -> None:
    _seed_default(base)
    assert client.post(PAGE, data={"days": raw, "counted_days": "30", "list": ["waiting"]}).status_code == 400
    assert _archived(base) == set()


@pytest.mark.parametrize("counted", [None, "", "abc", "7", "030x", "\uff13\uff10"])
def test_post_for_days_nobody_previewed_goes_back_to_the_preview_and_archives_nothing(
    client: TestClient, base: Path, counted: str | None
) -> None:
    _seed_default(base)
    data: dict[str, str | list[str]] = {"days": "30", "list": ["waiting", "ready"]}
    if counted is not None:
        data["counted_days"] = counted
    r = client.post(PAGE, data=data)
    assert r.status_code == 303
    assert r.headers["location"] == PAGE + "?days=30&list=waiting&list=ready"
    assert _archived(base) == set()


def test_post_with_a_changed_days_field_previews_the_new_days_first(client: TestClient, base: Path) -> None:
    _seed_default(base)
    r = client.post(PAGE, data={"days": "5", "counted_days": "30", "list": ["later"]})
    assert r.status_code == 303 and r.headers["location"] == PAGE + "?days=5&list=later"
    assert _archived(base) == set()
    preview = _parse(_get(client, r.headers["location"]))
    assert _checked(preview) == {"waiting": False, "ready": False, "later": True}
    counted = [i for i in preview.inputs if i.get("name") == "counted_days"]
    assert [i["value"] for i in counted] == ["5"]


def test_the_form_carries_the_counted_days_and_the_days_input_is_required_whole_number(
    client: TestClient, base: Path
) -> None:
    _seed_default(base)
    page = _parse(_get(client, PAGE + "?days=45"))
    counted = [i for i in page.inputs if i.get("name") == "counted_days"]
    assert [i["type"] for i in counted] == ["hidden"] and counted[0]["value"] == "45"
    days = next(i for i in page.inputs if i.get("name") == "days")
    assert "required" in days and days["step"] == "1"


def test_undo_brings_the_jobs_back_and_a_reload_shows_no_notice(client: TestClient, base: Path) -> None:
    _seed_default(base)
    done = client.post(PAGE, data={"days": "30", "counted_days": "30", "list": ["waiting", "ready"]}).headers[
        "location"
    ]
    batch = BATCH_RE.search(done).group(0)  # type: ignore[union-attr]
    r = client.post(f"{PAGE}undo/{batch}")
    assert r.status_code == 303 and r.headers["location"] == PAGE + "?done=undone"
    assert _archived(base) == set()
    assert "Undone. The jobs from that sweep are back in your lists." in _text(_get(client, r.headers["location"]))
    assert "Archived 2 jobs" not in _text(_get(client, done))
    again = client.post(f"{PAGE}undo/{batch}")
    assert again.headers["location"] == PAGE + "?done=nothing_to_undo"
    text = _text(_get(client, again.headers["location"]))
    assert "Nothing to undo. Those jobs are already back in your lists." in text


@pytest.mark.parametrize("batch", ["x", "sweep-ZZ", "sweep-" + "A" * 32, "sweep-" + "a" * 31])
def test_undo_with_a_bad_batch_is_404(client: TestClient, batch: str) -> None:
    assert client.post(f"{PAGE}undo/{batch}").status_code == 404


def test_crafted_done_and_batch_show_nothing_and_are_not_echoed(client: TestClient, base: Path) -> None:
    _seed_default(base)
    html = _get(client, PAGE + "?done=evil&batch=<script>alert(1)</script>")
    assert "evil" not in html and "<script>alert" not in html
    real = "sweep-" + "0" * 32
    text = _text(_get(client, PAGE + f"?done=swept&batch={real}"))
    assert "Archived" not in text and real not in text
    text = _text(_get(client, PAGE + "?done=swept&batch=not-a-sweep"))
    assert "Archived" not in text and "not-a-sweep" not in text


def test_the_section_is_plain_language(client: TestClient, base: Path) -> None:
    _seed_default(base)
    assert_plain(_section(_get(client, PAGE)))
    done = client.post(PAGE, data={"days": "30", "counted_days": "30", "list": ["waiting", "ready"]}).headers[
        "location"
    ]
    assert_plain(_section(_get(client, done)))
    for done_code in ("undone", "nothing_to_undo", "none_ticked", "nothing", "busy"):
        assert_plain(_section(_get(client, PAGE + f"?days=30&done={done_code}")))
    assert_plain(_section(_get(client, PAGE + "?days=0")))
