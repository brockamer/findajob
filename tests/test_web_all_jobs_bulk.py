"""``POST /jobs/bulk`` (#1463, Task 5): one action over many jobs, from the view's own state.

Every job here is fictional. The route reads a plain form, never lets a request reach a job the view
does not show, and answers 303 to the same list with fixed, validated result parameters.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from findajob import actions, config_loader
from findajob.web import all_jobs, job_story
from tests.job_page_seed import client_for, make_base, seed_job
from tests.plain_copy import assert_plain, visible_text


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr(job_story, "today_local", lambda tz=None, now=None: date(2026, 3, 12))


@pytest.fixture(autouse=True)
def _default_reasons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", tmp_path / "config" / "reject_reasons.yaml")


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(actions.subprocess, "Popen", MagicMock())
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def client(base: Path) -> TestClient:
    return client_for(base)


def _post(client: TestClient, **fields: Any) -> Any:
    return client.post("/jobs/bulk", data=fields, follow_redirects=False)


def _count(base: Path, where: str) -> int:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM jobs WHERE {where}").fetchone()[0])  # noqa: S608
    finally:
        conn.close()


def _seed_many(base: Path, n: int, prefix: str = "w") -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        rows = [
            (
                f"id-{prefix}{i}",
                f"{prefix}{i}",
                f"Weak Role {i}",
                "Lakeside Supply",
                "scored",
                2,
                "2026-03-10T14:00:00+00:00",
                f"https://jobs.example.test/{prefix}{i}",
            )
            for i in range(n)
        ]
        conn.executemany(
            "INSERT INTO jobs (id, fingerprint, title, company, stage, relevance_score, created_at, url, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'greenhouse_json')",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every fingerprint that reaches one of the five gates."""
    calls: list[str] = []

    def wrap(name: str) -> None:
        real: Callable[..., Any] = getattr(actions, name)

        def inner(db: Any, fp: str, *a: Any, **k: Any) -> Any:
            calls.append(fp)
            return real(db, fp, *a, **k)

        monkeypatch.setattr(actions, name, inner)

    for gate in ("request_waitlist", "request_reject", "request_withdraw", "request_archive", "request_unarchive"):
        wrap(gate)
    return calls


def test_a_mixed_batch_applies_the_rest_and_names_the_refused_job(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="a", title="Role A")
    seed_job(base, fingerprint="b", title="Role B", stage="applied")
    seed_job(base, fingerprint="c", title="Role C")
    r = _post(client, view="all", do="later", fp=["a", "b", "c"])
    assert r.status_code == 303
    assert r.headers["location"] == "/jobs/?view=all&bulk=later&bulk_n=2&bulk_skipped=1&bulk_skip=b"
    page = client.get(r.headers["location"])
    assert_plain(page.text)
    assert "Moved 2 jobs to Later. 1 skipped because it changed or findajob is working on it: Role B." in visible_text(
        page.text
    )


def test_an_already_there_job_is_counted_not_skipped(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="a", title="Role A")
    seed_job(base, fingerprint="w", title="Role W", stage="waitlisted")
    r = _post(client, view="all", do="later", fp=["a", "w"])
    assert r.headers["location"] == "/jobs/?view=all&bulk=later&bulk_n=1&bulk_already=1"
    assert "Moved 1 job to Later. 1 was already there." in visible_text(client.get(r.headers["location"]).text)


def test_a_skipped_title_is_escaped_in_the_result_line(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="a", title="<b>x</b>", stage="applied")
    r = _post(client, view="all", do="later", fp=["a"])
    html = client.get(r.headers["location"]).text
    assert "&lt;b&gt;x&lt;/b&gt;" in html
    assert "<b>x</b>" not in html


def test_select_all_reaches_past_the_first_page(base: Path, client: TestClient) -> None:
    _seed_many(base, 60)
    r = _post(client, view="weak", all="1", do="archive", confirmed="1")
    assert r.headers["location"] == "/jobs/?view=weak&bulk=archive&bulk_n=60"
    assert _count(base, "archived_at IS NOT NULL") == 60


def test_select_all_over_the_cap_changes_nothing(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_many(base, 501)
    calls = spy(monkeypatch)
    r = _post(client, view="weak", all="1", do="archive", confirmed="1")
    assert r.headers["location"] == "/jobs/?view=weak&bulk=over"
    assert calls == []
    text = visible_text(client.get(r.headers["location"]).text)
    assert "You can change up to 500 jobs at once. Narrow the view and try again." in text


def test_more_than_500_ticked_or_1200_fields_is_over_the_cap_not_a_400(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = spy(monkeypatch)
    for n in (501, 1200):
        r = _post(client, view="all", do="archive", confirmed="1", fp=[f"f{i}" for i in range(n)])
        assert (r.status_code, r.headers["location"]) == (303, "/jobs/?view=all&bulk=over")
    assert calls == []


def test_more_fields_than_the_page_can_send_is_a_400(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = spy(monkeypatch)
    r = _post(client, view="all", do="archive", confirmed="1", fp=[f"f{i}" for i in range(5200)])
    assert r.status_code == 400
    assert calls == []


def test_a_crafted_list_never_reaches_a_gate_outside_the_view(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_job(base, fingerprint="a", relevance_score=2)
    seed_job(base, fingerprint="b", relevance_score=2)
    seed_job(base, fingerprint="x", stage="applied", relevance_score=2)
    seed_job(base, fingerprint="z", relevance_score=2, archived_at="2026-03-11T10:00:00+00:00")
    calls = spy(monkeypatch)
    r = _post(client, view="weak", do="archive", fp=["a", "a", "x", "z", "nope", "../x", "q" * 65, "b"])
    assert sorted(calls) == ["a", "b"]
    loc = r.headers["location"]
    assert "bulk_n=2" in loc and "bulk_skipped=2" in loc


@pytest.mark.parametrize(
    "fields",
    [
        {"view": "later", "do": "later"},
        {"view": "researching", "do": "archive"},
        {"view": "archived", "do": "archive"},
        {"view": "applied", "reason": "Not relevant"},
        {"view": "bogus", "do": "archive", "all": "1", "confirmed": "1"},
        {"view": "bogus", "do": "later"},
        {"view": "all"},
        {"view": "all", "do": "later", "reason": "Other"},
        {"view": "all", "do": "pass"},
        {"view": "all", "reason": "Not a real reason"},
        {"view": "all", "reason": ""},
        {"view": "weak", "all": "1", "do": "archive"},
    ],
)
def test_requests_the_page_cannot_send_are_refused_with_no_write(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch, fields: dict[str, str]
) -> None:
    _seed_many(base, 60, "a")
    seed_job(base, fingerprint="a")
    calls = spy(monkeypatch)
    assert _post(client, fp=["a"], **fields).status_code == 400
    assert calls == []


def test_a_pass_of_two_needs_a_confirm_and_one_does_not(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="a")
    seed_job(base, fingerprint="b")
    r = _post(client, view="all", reason="Not relevant", fp=["a"])
    assert (r.status_code, r.headers["location"]) == (303, "/jobs/?view=all&bulk=pass&bulk_n=1")
    assert _post(client, view="all", reason="Not relevant", fp=["a", "b"]).status_code == 400
    r = _post(client, view="all", reason="Not relevant", fp=["a", "b"], confirmed="1")
    assert r.status_code == 303 and "bulk_n=" in r.headers["location"]


def test_the_pass_reason_must_be_one_of_the_users_current_chips(base: Path, client: TestClient, tmp_path: Path) -> None:
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "reject_reasons.yaml").write_text("reasons:\n  - Not relevant\n  - Too far\n")
    seed_job(base, fingerprint="a")
    assert _post(client, view="all", reason="Geography", fp=["a"]).status_code == 400
    assert _post(client, view="all", reason="Too far", fp=["a"]).status_code == 303


def test_the_list_keeps_its_view_search_filters_and_sort(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="a", title="Porter Role", relevance_score=2)
    r = _post(
        client, view="weak", q="porter", sort="company", match="weak", show="pay", rows="compact", do="later", fp=["a"]
    )
    expected = "/jobs/?view=weak&q=porter&sort=company&match=weak&show=pay&rows=compact&bulk=later"
    assert r.headers["location"].startswith(expected)


def test_the_result_survives_the_cold_load_redirect(base: Path, client: TestClient) -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        all_jobs.save_display(conn, "all", ("pay",), "")
    finally:
        conn.close()
    r = client.get("/jobs/?view=all&bulk=later&bulk_n=2&bulk_skipped=1&bulk_skip=b", follow_redirects=False)
    assert r.headers["location"] == "/jobs/?view=all&show=pay&bulk=later&bulk_n=2&bulk_skipped=1&bulk_skip=b"


def test_a_crafted_result_echoes_nothing(client: TestClient) -> None:
    html = client.get("/jobs/?view=all&show=&bulk=later&bulk_n=1&bulk_skipped=1&bulk_skip=%3Cscript%3E").text
    assert "<script>" not in html
    assert "script" not in visible_text(html)
    assert "Moved 1 job to Later." in visible_text(html)


def test_a_locked_batch_reports_the_jobs_it_did_not_try(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    for fp in "abc":
        seed_job(base, fingerprint=fp)
    monkeypatch.setattr(
        actions,
        "request_bulk",
        lambda db, action, fps, reason=None: actions.BulkResult(changed=("a",), not_tried=("b", "c")),
    )
    r = _post(client, view="all", do="later", fp=["a", "b", "c"])
    assert r.headers["location"].endswith("&bulk=later&bulk_n=1&bulk_busy=2")


def test_post_jobs_bulk_is_not_captured_by_a_job_route(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="bulk")
    assert _post(client, view="all", do="later", fp=["bulk"]).status_code == 303
