"""The Archived chip offers Undo for each archive sweep (#1466, Task 4). Every job here is fictional."""

from __future__ import annotations

from datetime import date
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions, config_loader
from findajob.web import job_story
from findajob.web.app import create_app
from tests.job_page_seed import make_base, seed_job
from tests.plain_copy import assert_plain

A = "sweep-" + "a" * 32
B = "sweep-" + "b" * 32
C = "closed-" + "c" * 32


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr(job_story, "today_local", lambda tz=None, now=None: date(2026, 3, 12))


@pytest.fixture(autouse=True)
def _default_reasons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", tmp_path / "config" / "reject_reasons.yaml")


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def client(base: Path) -> TestClient:
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, follow_redirects=False)


def _seed(base: Path) -> None:
    """Sweep A: two jobs on Mar 10. Sweep B: one job on Mar 11. One job archived on its own."""
    seed_job(base, fingerprint="a1", archived_at="2026-03-10T10:00:00+00:00", archive_batch=A)
    seed_job(base, fingerprint="a2", archived_at="2026-03-10T10:00:00+00:00", archive_batch=A)
    seed_job(base, fingerprint="b1", archived_at="2026-03-11T09:00:00+00:00", archive_batch=B)
    seed_job(base, fingerprint="solo", archived_at="2026-03-11T12:00:00+00:00")
    seed_job(base, fingerprint="live", stage="scored")


class _Sweeps(HTMLParser):
    """The text and post-form actions of each ``jsweep`` line, and the links to the sweep page inside ``jsweeps``."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[dict[str, object]] = []
        self.links: list[tuple[str, str]] = []
        self.anchors_anywhere: list[str] = []
        self._divs: list[str] = []  # the class of each open div, innermost last
        self._line: dict[str, object] | None = None
        self._href: str | None = None
        self._link_text = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "div":
            kind = "jsweep" if "jsweep" in classes else "jsweeps" if "jsweeps" in classes else ""
            self._divs.append(kind)
            if kind == "jsweep":
                self._line = {"text": "", "forms": []}
        if tag == "form" and self._line is not None:
            forms = self._line["forms"]
            assert isinstance(forms, list)
            forms.append(a.get("action"))
        if tag == "a" and (a.get("href") or "").startswith("/settings/archive-old/"):
            self.anchors_anywhere.append(a["href"] or "")
            if "jsweeps" in self._divs:
                self._href, self._link_text = a.get("href"), ""

    def handle_data(self, data: str) -> None:
        if self._line is not None:
            self._line["text"] = str(self._line["text"]) + data
        if self._href is not None:
            self._link_text += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join(self._link_text.split())))
            self._href = None
        if tag == "div" and self._divs:
            if self._divs.pop() == "jsweep" and self._line is not None:
                self.lines.append(self._line)
                self._line = None


def _sweeps(html: str) -> _Sweeps:
    parser = _Sweeps()
    parser.feed(html)
    return parser


def _get(client: TestClient, url: str) -> str:
    r = client.get(url)
    assert r.status_code == 200, (url, r.status_code)
    return r.text


def test_the_archived_chip_shows_one_line_per_sweep_newest_first(client: TestClient, base: Path) -> None:
    _seed(base)
    html = _get(client, "/jobs/?view=archived&show=none")
    lines = _sweeps(html).lines
    texts = [" ".join(str(line["text"]).split()) for line in lines]
    assert len(lines) == 2
    assert texts[0].startswith("1 job archived on Mar 11") and "Undo this sweep" in texts[0]
    assert texts[1].startswith("2 jobs archived on Mar 10") and "Undo this sweep" in texts[1]
    assert [line["forms"] for line in lines] == [
        [f"/settings/archive-old/undo/{B}"],
        [f"/settings/archive-old/undo/{A}"],
    ]
    assert "solo" not in " ".join(texts)


def test_other_chips_and_the_rows_fragment_show_no_sweep_line(client: TestClient, base: Path) -> None:
    _seed(base)
    for url in ("/jobs/?view=all&show=none", "/jobs/?show=none"):
        assert _sweeps(_get(client, url)).lines == [], url
    rows = client.get("/jobs/rows?view=archived&show=none", headers={"HX-Request": "true"})
    assert rows.status_code == 200
    assert "archived on" not in rows.text and "Undo this sweep" not in rows.text


def test_the_line_goes_after_undo_and_counts_drop_with_a_single_bring_back(client: TestClient, base: Path) -> None:
    _seed(base)
    assert client.post(f"/settings/archive-old/undo/{A}").status_code == 303
    lines = _sweeps(_get(client, "/jobs/?view=archived&show=none")).lines
    assert [" ".join(str(line["text"]).split()).split(" · ")[0] for line in lines] == ["1 job archived on Mar 11"]


def test_no_sweeps_means_no_line(client: TestClient, base: Path) -> None:
    seed_job(base, fingerprint="solo", archived_at="2026-03-11T12:00:00+00:00")
    assert _sweeps(_get(client, "/jobs/?view=archived&show=none")).lines == []


def test_the_page_is_plain_language(client: TestClient, base: Path) -> None:
    _seed(base)
    assert_plain(_get(client, "/jobs/?view=archived&show=none"))


def test_the_date_is_in_the_stack_time_zone(client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "Pacific/Auckland")  # 22:00 UTC on Mar 10 is Mar 11 in Auckland (UTC+13)
    seed_job(base, fingerprint="z", archived_at="2026-03-10T22:00:00+00:00", archive_batch="sweep-" + "c" * 32)
    lines = _sweeps(_get(client, "/jobs/?view=archived&show=none")).lines
    assert " ".join(str(lines[0]["text"]).split()).startswith("1 job archived on Mar 11")


def test_a_sweep_from_another_year_names_the_year(client: TestClient, base: Path) -> None:
    seed_job(base, fingerprint="old", archived_at="2025-12-30T10:00:00+00:00", archive_batch=A)
    lines = _sweeps(_get(client, "/jobs/?view=archived&show=none")).lines
    assert " ".join(str(lines[0]["text"]).split()).startswith("1 job archived on Dec 30, 2025")


def test_the_archived_chip_links_to_the_sweep_page(client: TestClient, base: Path) -> None:
    """With no sweep at all the chip still offers Archive old jobs; no other chip does, in the list block."""
    seed_job(base, fingerprint="solo", archived_at="2026-03-11T12:00:00+00:00")
    seed_job(base, fingerprint="live", stage="scored")
    on = _sweeps(_get(client, "/jobs/?view=archived&show=none"))
    assert on.lines == [] and on.links == [("/settings/archive-old/", "Archive old jobs")]
    for url in ("/jobs/?view=all&show=none", "/jobs/?show=none"):
        assert _sweeps(_get(client, url)).links == [], url
    seed_job(base, fingerprint="a1", archived_at="2026-03-10T10:00:00+00:00", archive_batch=A)
    both = _sweeps(_get(client, "/jobs/?view=archived&show=none"))
    assert len(both.lines) == 1 and both.links == [("/settings/archive-old/", "Archive old jobs")]


# ── closed-jobs archives (#1485) ──────────────────────────────────────────────


def test_a_closed_jobs_archive_sits_in_date_order_with_its_own_undo(client: TestClient, base: Path) -> None:
    _seed(base)
    # Between the two sweeps in time.
    seed_job(base, fingerprint="c1", archived_at="2026-03-10T15:00:00+00:00", archive_batch=C)
    seed_job(base, fingerprint="c2", archived_at="2026-03-10T15:00:00+00:00", archive_batch=C)

    lines = _sweeps(_get(client, "/jobs/?view=archived&show=none")).lines

    assert [line["forms"] for line in lines] == [
        [f"/settings/archive-old/undo/{B}"],
        [f"/archive-closed/undo/{C}"],
        [f"/settings/archive-old/undo/{A}"],
    ]
    texts = [" ".join(str(line["text"]).split()) for line in lines]
    assert texts[1] == "2 closed jobs archived on Mar 10 · Undo"
    assert texts[0].endswith("Undo this sweep") and texts[2].endswith("Undo this sweep")


def test_one_closed_job_reads_in_the_singular_and_the_line_goes_after_undo(client: TestClient, base: Path) -> None:
    seed_job(base, fingerprint="c1", archived_at="2026-03-10T15:00:00+00:00", archive_batch=C)
    lines = _sweeps(_get(client, "/jobs/?view=archived&show=none")).lines
    assert [" ".join(str(line["text"]).split()) for line in lines] == ["1 closed job archived on Mar 10 · Undo"]

    response = client.post(f"/archive-closed/undo/{C}")

    assert response.status_code == 303
    assert response.headers["location"] == "/next/?done=closed_undone&n=1"
    assert _sweeps(_get(client, "/jobs/?view=archived&show=none")).lines == []
