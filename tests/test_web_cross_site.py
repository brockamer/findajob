"""Cross-site request rejection on the findajob web UI.

Browsers replay HTTP Basic Auth on cross-site form posts and ``fetch``
calls, so an internet-exposed instance behind ``BasicAuthMiddleware`` is
only as safe as its cross-site request check. ``CrossSiteRequestMiddleware``
rejects state-changing requests (POST, PUT, PATCH, DELETE) that a browser
marks as coming from another site.

Canary tests: the auth-enabled cases pin the middleware order (cross-site
check *inside* the auth gate). If anyone reorders middleware in ``app.py``
and either gate stops firing, these fail. Removing or weakening these
tests requires a deliberate review.
"""

from __future__ import annotations

import base64
import logging
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from tests.conftest import init_test_db

TRIAGE = "/board/trigger-triage"
EVIL = "https://evil.example"


def _build_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from findajob import audit

    db_path = tmp_path / "pipeline.db"
    init_test_db(db_path)
    (tmp_path / "companies").mkdir()
    (tmp_path / "logs").mkdir()
    (tmp_path / "data").mkdir(exist_ok=True)
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "logs" / "pipeline.jsonl"))
    mark_complete(tmp_path)
    return create_app(companies_root=tmp_path / "companies", db_path=db_path, base_root=tmp_path)


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.delenv("FINDAJOB_AUTH_USER", raising=False)
    monkeypatch.delenv("FINDAJOB_AUTH_PASS", raising=False)
    return TestClient(_build_app(tmp_path, monkeypatch), follow_redirects=False)


@pytest.fixture()
def auth_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("FINDAJOB_AUTH_USER", "tester")
    monkeypatch.setenv("FINDAJOB_AUTH_PASS", "s3cret-token-xyz")
    return TestClient(_build_app(tmp_path, monkeypatch), follow_redirects=False)


def _basic(user: str, pw: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode("ascii")


def _post_triage(client: TestClient, **headers: str):
    """POST the dashboard triage trigger with Popen stubbed; return (response, popen)."""
    with patch("subprocess.Popen") as popen:
        resp = client.post(TRIAGE, headers=headers)
    return resp, popen


# --- Acceptance criteria ---------------------------------------------------


def test_cross_site_origin_post_is_rejected_without_state_change(client: TestClient) -> None:
    resp, popen = _post_triage(client, Origin=EVIL)
    assert resp.status_code == 403
    assert "cross-site" in resp.text.lower()
    popen.assert_not_called()


def test_same_origin_post_succeeds(client: TestClient) -> None:
    resp, popen = _post_triage(client, Origin="http://testserver")
    assert resp.status_code == 303
    popen.assert_called_once()


# --- Sec-Fetch-Site is authoritative when the browser sends it -------------


def test_sec_fetch_site_cross_site_is_rejected_even_with_matching_origin(client: TestClient) -> None:
    headers = {"Sec-Fetch-Site": "cross-site", "Origin": "http://testserver"}
    resp, popen = _post_triage(client, **headers)
    assert resp.status_code == 403
    popen.assert_not_called()


def test_sec_fetch_site_same_site_is_rejected(client: TestClient) -> None:
    """A sibling subdomain is not this app; no legitimate flow posts from one."""
    resp, popen = _post_triage(client, **{"Sec-Fetch-Site": "same-site"})
    assert resp.status_code == 403
    popen.assert_not_called()


def test_sec_fetch_site_none_is_allowed(client: TestClient) -> None:
    """``none`` is a user-initiated navigation (typed URL, bookmark), not a page."""
    resp, popen = _post_triage(client, **{"Sec-Fetch-Site": "none"})
    assert resp.status_code == 303
    popen.assert_called_once()


def test_sec_fetch_site_same_origin_wins_over_a_host_rewritten_by_a_proxy(client: TestClient) -> None:
    """A reverse proxy that rewrites ``Host`` to its upstream name must not lock
    the operator out: the browser's own same-origin verdict is authoritative."""
    headers = {"Sec-Fetch-Site": "same-origin", "Origin": "https://findajob.example.com"}
    resp, popen = _post_triage(client, **headers)
    assert resp.status_code == 303
    popen.assert_called_once()


# --- Origin fallback for browsers without Sec-Fetch-Site -------------------


def test_null_origin_is_rejected(client: TestClient) -> None:
    """``Origin: null`` is what a cross-origin redirect chain or a sandboxed
    frame sends — exactly the shapes a CSRF page produces."""
    resp, popen = _post_triage(client, Origin="null")
    assert resp.status_code == 403
    popen.assert_not_called()


def test_origin_host_compare_is_case_insensitive(client: TestClient) -> None:
    resp, popen = _post_triage(client, Origin="HTTP://TestServer")
    assert resp.status_code == 303
    popen.assert_called_once()


def test_origin_host_compare_ignores_port(client: TestClient) -> None:
    """Basic Auth is not replayed across ports, and default-port elision
    differs between proxies; the hostname is the boundary we compare."""
    resp, popen = _post_triage(client, Origin="http://testserver:8090")
    assert resp.status_code == 303
    popen.assert_called_once()


def test_ipv6_origin_matches_bracketed_host(client: TestClient) -> None:
    headers = {"Origin": "http://[::1]:8090", "Host": "[::1]:8090"}
    resp, popen = _post_triage(client, **headers)
    assert resp.status_code == 303
    popen.assert_called_once()


def test_x_forwarded_host_is_accepted_as_the_expected_host(client: TestClient) -> None:
    """Behind a proxy that rewrites ``Host`` but forwards the original, an
    older browser (Origin only, no Sec-Fetch-Site) still gets through."""
    headers = {
        "Origin": "https://findajob.example.com",
        "X-Forwarded-Host": "findajob.example.com, proxy.internal",
    }
    resp, popen = _post_triage(client, **headers)
    assert resp.status_code == 303
    popen.assert_called_once()


def test_origin_mismatching_both_host_and_forwarded_host_is_rejected(client: TestClient) -> None:
    headers = {"Origin": EVIL, "X-Forwarded-Host": "findajob.example.com"}
    resp, popen = _post_triage(client, **headers)
    assert resp.status_code == 403
    popen.assert_not_called()


def test_no_browser_headers_is_allowed(client: TestClient) -> None:
    """Scripts, curl and the test client send neither header; they are not
    a browser replaying credentials and must keep working."""
    resp, popen = _post_triage(client)
    assert resp.status_code == 303
    popen.assert_called_once()


# --- Scope: methods and paths ----------------------------------------------


def test_get_with_cross_site_origin_is_unaffected(client: TestClient) -> None:
    resp = client.get("/board/dashboard", headers={"Origin": EVIL})
    assert resp.status_code != 403


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
def test_other_unsafe_methods_are_covered_before_routing(client: TestClient, method: str) -> None:
    """The check runs before routing, so it covers methods no route uses today."""
    resp = client.request(method, "/no/such/route", headers={"Origin": EVIL})
    assert resp.status_code == 403


def test_cross_site_delete_of_connections_leaves_the_file_in_place(client: TestClient, tmp_path: Path) -> None:
    target = tmp_path / "data" / "connections.csv"
    target.write_text("First Name,Last Name,Company,Position\n")
    resp = client.post("/settings/connections/remove", headers={"Origin": EVIL})
    assert resp.status_code == 403
    assert target.exists()


def test_rejection_is_logged_with_the_request_shape(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="findajob.web.middleware.cross_site"):
        _post_triage(client, Origin=EVIL)
    msgs = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert any("POST" in m and TRIAGE in m and EVIL in m for m in msgs), msgs


# --- Middleware order canaries (auth gate outside, cross-site check inside) --


def test_cross_site_post_with_valid_credentials_is_rejected(auth_client: TestClient) -> None:
    """The attack this middleware exists for: the browser replays Basic Auth
    on a cross-site post. Auth passes; the cross-site check must not."""
    headers = {"Origin": EVIL, "Authorization": _basic("tester", "s3cret-token-xyz")}
    resp, popen = _post_triage(auth_client, **headers)
    assert resp.status_code == 403
    popen.assert_not_called()


def test_cross_site_post_without_credentials_gets_the_auth_challenge_first(auth_client: TestClient) -> None:
    resp, popen = _post_triage(auth_client, Origin=EVIL)
    assert resp.status_code == 401
    popen.assert_not_called()


def test_same_origin_post_with_valid_credentials_succeeds(auth_client: TestClient) -> None:
    headers = {"Origin": "http://testserver", "Authorization": _basic("tester", "s3cret-token-xyz")}
    resp, popen = _post_triage(auth_client, **headers)
    assert resp.status_code == 303
    popen.assert_called_once()


# --- Every job-page action rejects a cross-site post (#1401) -----------------

# The job page's unsafe routes: the inventory of the plan, as a literal so that an empty
# or partial collection from the app fails. Each is paired with the stage a job must be
# in for the action to succeed, so a rejection that left the row alone is the middleware's
# doing and not a refusal by the action.
JOB_ROUTE_STAGES: dict[str, str] = {
    "research": "scored",
    "later": "scored",
    "pass": "scored",
    "write": "briefing_ready",
    "applied": "materials_drafted",
    "undo-applied": "applied",
    "redo-drafts": "materials_drafted",
    "redo-research": "briefing_ready",
    "interview": "applied",
    "interview-research": "interview",
    "offer": "interview",
    "they-passed": "applied",
    "withdrew": "applied",
    "withdrew-backup": "applied",
    "undo-interview": "interview",
    "bring-back": "waitlisted",
    "bring-back-research": "waitlisted",
    "back-in-play": "withdrawn_fallback",
    "undo-pass": "rejected",
    "pass-reason": "rejected",
    "undo-they-passed": "not_selected",
    "they-passed-reason": "not_selected",
    "different-job": "not_selected",
    "undo-withdrew": "withdrawn",
    "keep-as-backup": "withdrawn",
    "keep": "manual_review",
    "unarchive": "applied",
    "leave-queue": "scored",
    "hide-like-this": "scored",
    "notes": "scored",
    "posting": "applied",
    "accepted": "offer",
    "not-accepted": "offer",
}
EXPECTED_JOB_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/jobs/{fingerprint}/research"),
        ("POST", "/jobs/{fingerprint}/later"),
        ("POST", "/jobs/{fingerprint}/pass"),
        ("POST", "/jobs/{fingerprint}/write"),
        ("POST", "/jobs/{fingerprint}/applied"),
        ("POST", "/jobs/{fingerprint}/undo-applied"),
        ("POST", "/jobs/{fingerprint}/redo-drafts"),
        ("POST", "/jobs/{fingerprint}/redo-research"),
        ("POST", "/jobs/{fingerprint}/interview"),
        ("POST", "/jobs/{fingerprint}/interview-research"),
        ("POST", "/jobs/{fingerprint}/offer"),
        ("POST", "/jobs/{fingerprint}/score-fine"),
        ("POST", "/jobs/{fingerprint}/they-passed"),
        ("POST", "/jobs/{fingerprint}/withdrew"),
        ("POST", "/jobs/{fingerprint}/withdrew-backup"),
        ("POST", "/jobs/{fingerprint}/undo-interview"),
        ("POST", "/jobs/{fingerprint}/bring-back"),
        ("POST", "/jobs/{fingerprint}/bring-back-research"),
        ("POST", "/jobs/{fingerprint}/back-in-play"),
        ("POST", "/jobs/{fingerprint}/undo-pass"),
        ("POST", "/jobs/{fingerprint}/pass-reason"),
        ("POST", "/jobs/{fingerprint}/undo-they-passed"),
        ("POST", "/jobs/{fingerprint}/they-passed-reason"),
        ("POST", "/jobs/{fingerprint}/different-job"),
        ("POST", "/jobs/{fingerprint}/undo-withdrew"),
        ("POST", "/jobs/{fingerprint}/keep-as-backup"),
        ("POST", "/jobs/{fingerprint}/keep"),
        ("POST", "/jobs/{fingerprint}/unarchive"),
        ("POST", "/jobs/{fingerprint}/leave-queue"),
        ("POST", "/jobs/{fingerprint}/hide-like-this"),
        ("POST", "/jobs/{fingerprint}/notes"),
        ("POST", "/jobs/{fingerprint}/posting"),
        ("POST", "/jobs/{fingerprint}/accepted"),
        ("POST", "/jobs/{fingerprint}/not-accepted"),
        # Not a stage action: it tidies the posting text. Its cross-site test is in test_web_posting_tidy_route.py.
        ("POST", "/jobs/{fingerprint}/posting/tidy"),
    }
)
# score-fine keeps a learned score (#1391); it changes no stage.
_NOT_STAGE_ACTIONS = frozenset({"/jobs/{fingerprint}/posting/tidy", "/jobs/{fingerprint}/score-fine"})
_HTMX_JOB_ROUTES = frozenset({"undo-applied"})
_UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}


def _job_app(base: Path):
    return create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)


def test_the_job_page_has_exactly_the_expected_unsafe_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The middleware answers before routing, so a route that does not exist would also
    "reject" a cross-site post. This pins the routes the test below posts to."""
    from fastapi.routing import APIRoute

    from tests.job_page_seed import make_base

    app = _job_app(make_base(tmp_path, monkeypatch))
    found = {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute) and route.path.startswith("/jobs/{fingerprint}/")
        for method in route.methods & _UNSAFE
    }
    assert found == EXPECTED_JOB_ROUTES
    assert {p.rsplit("/", 1)[1] for _, p in EXPECTED_JOB_ROUTES if p not in _NOT_STAGE_ACTIONS} == set(JOB_ROUTE_STAGES)


def test_the_job_list_has_exactly_three_unsafe_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The All jobs list writes the row choices of a chip (#1403), applies one action to many jobs
    (#1463) and starts the jobs held in the prep queue (#1523). Any other
    unsafe route under ``/jobs/`` that is not a job action is new and needs this
    test, the guard inventory and a cross-site test."""
    from fastapi.routing import APIRoute

    from tests.job_page_seed import make_base

    app = _job_app(make_base(tmp_path, monkeypatch))
    found = {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute)
        and route.path.startswith("/jobs/")
        and not route.path.startswith("/jobs/{fingerprint}/")
        for method in route.methods & _UNSAFE
    }
    assert found == {("POST", "/jobs/view-prefs"), ("POST", "/jobs/bulk"), ("POST", "/jobs/start-waiting")}


def _seed_for_route(base: Path, route: str) -> None:
    """A job at the state ``route`` would succeed from, plus the target ``different-job`` names."""
    import sqlite3

    from tests.job_page_seed import add_stage, make_folder, seed_job

    # Bring back needs an archived job, so a refusal that left the row alone is the middleware's doing.
    cols: dict[str, Any] = {"archived_at": "2026-03-11T10:00:00+00:00"} if route == "unarchive" else {}
    if route == "posting":  # a save needs a missing posting and a kept briefing
        folder = make_folder(base, "Lakeside_Ops", {"briefing.md": "Notes."})
        cols = {"raw_jd_text": None, "prep_folder_path": str(folder)}
    if route == "redo-research":  # it needs research to replace, or the action itself would refuse
        folder = make_folder(base, "Lakeside_Ops", {"briefing.md": "Notes."})
        cols = {"prep_folder_path": str(folder)}
    job_id = seed_job(base, fingerprint="fp", stage=JOB_ROUTE_STAGES[route], **cols)
    seed_job(base, fingerprint="other", stage="applied", title="Dock Supervisor")
    if route == "leave-queue":  # there is a row to take out only if one is added first
        conn = sqlite3.connect(base / "pipeline.db")
        try:
            conn.execute("INSERT INTO prep_queue (job_id, action) VALUES (?, 'research')", (job_id,))
            conn.commit()
        finally:
            conn.close()
    if route == "not-accepted":  # there is a mark to take back only if one is written first
        conn = sqlite3.connect(base / "pipeline.db")
        try:
            conn.execute(
                "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_by) "
                "VALUES (?, 'offer_accepted', '0', '1', 'user')",
                (job_id,),
            )
            conn.commit()
        finally:
            conn.close()
    # The undo routes restore the stage the audit trail says came before.
    prior = {
        "undo-applied": "materials_drafted",
        "undo-interview": "applied",
        "back-in-play": "applied",
        "undo-they-passed": "applied",
        "undo-withdrew": "applied",
    }.get(route)
    if prior is None:
        return
    add_stage(base, job_id, prior, old="scored", at="2026-03-12 15:00:00")
    if route == "undo-applied":
        # Inside the 30-second window: the SQL clock, as the apply route writes it.
        conn = sqlite3.connect(base / "pipeline.db")
        try:
            conn.execute(
                "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at, changed_by) "
                "VALUES (?, 'stage', ?, 'applied', datetime('now'), 'user')",
                (job_id, prior),
            )
            conn.commit()
        finally:
            conn.close()
    else:
        add_stage(base, job_id, JOB_ROUTE_STAGES[route], old=prior, at="2026-03-13 15:00:00")


# Every route once with choice=title (the field only "hide-like-this" reads), and that route
# again with choice=describe, so the profile snapshot is at risk as well as the rules file.
_CROSS_SITE_CASES = [(route, "title") for route in sorted(JOB_ROUTE_STAGES)] + [("hide-like-this", "describe")]


@pytest.mark.parametrize(("route", "choice"), _CROSS_SITE_CASES, ids=[f"{r}-{c}" for r, c in _CROSS_SITE_CASES])
def test_every_job_page_post_rejects_cross_site(
    route: str, choice: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cross-site post to a job action changes nothing: 403, the rows and the audit
    trail as they were, no feedback, no subprocess, and no rule written."""
    import sqlite3

    from findajob import actions, config_loader, search_pause
    from tests.job_page_seed import make_base

    base = make_base(tmp_path, monkeypatch)
    monkeypatch.setattr(actions, "BASE", str(base))
    rules = base / "config" / "prefilter_rules.yaml"
    profile = base / "candidate_context" / "profile.md"
    profile.parent.mkdir(exist_ok=True)
    rules.write_text("hard_rejects:\n  operator_added: []\n")
    profile.write_text("## Target Role(s)\nOperations\n\n## Excluded Categories\nNone yet.\n")
    monkeypatch.setattr(config_loader, "_RULES_PATH", rules)
    monkeypatch.setattr(config_loader, "_PROFILE_PATH", profile)

    _seed_for_route(base, route)

    def snapshot() -> tuple[object, ...]:
        conn = sqlite3.connect(base / "pipeline.db")
        try:
            tables = ("jobs", "audit_log", "feedback_log", "background_tasks", "notes_history", "prep_queue")
            rows = tuple(tuple(map(tuple, conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall())) for t in tables)
        finally:
            conn.close()
        return (*rows, rules.read_bytes(), profile.read_bytes(), search_pause.state(base).paused)

    before = snapshot()
    # The accept sheet's digest of the open applications, so a same-site post would succeed.
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    try:
        seen = actions.applications_digest(actions.open_applications(conn, "id-fp"))
    finally:
        conn.close()
    headers = {"Origin": EVIL, "Sec-Fetch-Site": "cross-site"}
    if route in _HTMX_JOB_ROUTES:
        headers["HX-Request"] = "true"  # so the 403 is the middleware's, not the HTMX gate's
    data = {
        "target_fingerprint": "other",
        "reason": "Not a good fit",
        "choice": choice,
        "pattern": r"\bdock\s+supervisor\b",
        "sentence": "Night shifts",
        "notes": "Written by another site",
        "pause_search": "1",
        "withdraw": "1",
        "archive_waiting": "1",
        "seen": seen,
        "posting": "A posting written by another site, long enough to be saved as the job description.",
    }
    with patch("subprocess.Popen") as popen:
        resp = TestClient(_job_app(base), follow_redirects=False).post(f"/jobs/fp/{route}", data=data, headers=headers)

    assert resp.status_code == 403
    assert "cross-site" in resp.text.lower()
    assert snapshot() == before
    popen.assert_not_called()


@pytest.mark.parametrize("route", ["research", "later", "pass", "hide-like-this"])
def test_decide_choices_reject_cross_site(route: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The decide deck posts to these four routes with ``next=decide``; a cross-site post still
    changes nothing: 403, rows and audit trail as they were, no feedback, no subprocess, no rule."""
    import sqlite3

    from findajob import actions, config_loader
    from tests.job_page_seed import make_base

    base = make_base(tmp_path, monkeypatch)
    monkeypatch.setattr(actions, "BASE", str(base))
    rules = base / "config" / "prefilter_rules.yaml"
    profile = base / "candidate_context" / "profile.md"
    profile.parent.mkdir(exist_ok=True)
    rules.write_text("hard_rejects:\n  operator_added: []\n")
    profile.write_text("## Target Role(s)\nOperations\n\n## Excluded Categories\nNone yet.\n")
    monkeypatch.setattr(config_loader, "_RULES_PATH", rules)
    monkeypatch.setattr(config_loader, "_PROFILE_PATH", profile)

    _seed_for_route(base, route)

    def snapshot() -> tuple[object, ...]:
        conn = sqlite3.connect(base / "pipeline.db")
        try:
            tables = ("jobs", "audit_log", "feedback_log", "background_tasks")
            rows = tuple(tuple(map(tuple, conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall())) for t in tables)
        finally:
            conn.close()
        return (*rows, rules.read_bytes(), profile.read_bytes())

    before = snapshot()
    data = {
        "next": "decide",
        "n": "3",
        "skip": ["aa11", "bb22"],
        "reason": "Not relevant",
        "choice": "title",
        "pattern": r"\bdock\s+supervisor\b",
        "sentence": "Night shifts",
    }
    headers = {"Origin": EVIL, "Sec-Fetch-Site": "cross-site"}
    with patch("subprocess.Popen") as popen:
        resp = TestClient(_job_app(base), follow_redirects=False).post(f"/jobs/fp/{route}", data=data, headers=headers)

    assert resp.status_code == 403
    assert "cross-site" in resp.text.lower()
    assert "location" not in resp.headers
    assert snapshot() == before
    popen.assert_not_called()


def test_decide_search_now_rejects_cross_site(client: TestClient) -> None:
    """The decide deck's Search now posts ``next=decide`` to the triage trigger; cross-site, nothing runs."""
    headers = {"Origin": EVIL, "Sec-Fetch-Site": "cross-site"}
    with patch("subprocess.Popen") as popen:
        resp = client.post(TRIAGE, data={"next": "decide"}, headers=headers)
    assert resp.status_code == 403
    assert "cross-site" in resp.text.lower()
    assert "location" not in resp.headers
    popen.assert_not_called()


def test_the_archive_sweep_has_exactly_two_unsafe_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The sweep page (#1466) posts to the page itself and to its undo. The test below posts to both."""
    from fastapi.routing import APIRoute

    from tests.job_page_seed import make_base

    app = _job_app(make_base(tmp_path, monkeypatch))
    found = {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute) and route.path.startswith("/settings/archive-old/")
        for method in route.methods & _UNSAFE
    }
    assert found == {("POST", "/settings/archive-old/"), ("POST", "/settings/archive-old/undo/{batch}")}


@pytest.mark.parametrize("path", ["/settings/archive-old/", "/settings/archive-old/undo/sweep-" + "a" * 32])
def test_the_archive_sweep_posts_reject_cross_site(path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cross-site, neither the sweep nor its undo runs: the archived marks are the same before and after."""
    import sqlite3

    from tests.job_page_seed import make_base, seed_job

    base = make_base(tmp_path, monkeypatch)
    seed_job(base, fingerprint="old", stage="scored", created_at="2020-01-01 00:00:00")
    seed_job(
        base,
        fingerprint="back",
        stage="scored",
        archived_at="2026-03-11T10:00:00+00:00",
        archive_batch="sweep-" + "a" * 32,
    )

    def snapshot() -> list[tuple[object, ...]]:
        conn = sqlite3.connect(base / "pipeline.db")
        try:
            return conn.execute("SELECT fingerprint, archived_at, archive_batch FROM jobs ORDER BY id").fetchall()
        finally:
            conn.close()

    before = snapshot()
    headers = {"Origin": EVIL, "Sec-Fetch-Site": "cross-site"}
    resp = TestClient(_job_app(base), follow_redirects=False).post(
        path, data={"days": "30", "list": ["waiting", "ready", "later"]}, headers=headers
    )
    assert resp.status_code == 403
    assert "cross-site" in resp.text.lower()
    assert "location" not in resp.headers
    assert snapshot() == before


def test_archiving_closed_jobs_has_exactly_two_unsafe_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#1485: the click and its undo. The test below posts to both."""
    from fastapi.routing import APIRoute

    from tests.job_page_seed import make_base

    app = _job_app(make_base(tmp_path, monkeypatch))
    found = {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute) and route.path.startswith("/archive-closed/")
        for method in route.methods & _UNSAFE
    }
    assert found == {("POST", "/archive-closed/"), ("POST", "/archive-closed/undo/{batch}")}


@pytest.mark.parametrize("path", ["/archive-closed/", "/archive-closed/undo/closed-" + "a" * 32])
def test_the_closed_jobs_posts_reject_cross_site(path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cross-site, neither runs: the jobs and the audit log are the same before and after."""
    import sqlite3

    from findajob.list_digest import list_digest
    from tests.job_page_seed import add_posting_check, make_base, seed_job

    base = make_base(tmp_path, monkeypatch)
    gone = seed_job(base, fingerprint="gone", stage="scored")
    add_posting_check(base, gone, missed="2026-03-11 08:00:00", closed="2026-03-11 08:00:00")
    seed_job(
        base,
        fingerprint="back",
        stage="scored",
        archived_at="2026-03-11T10:00:00+00:00",
        archive_batch="closed-" + "a" * 32,
    )

    def snapshot() -> tuple[list[tuple[object, ...]], list[tuple[object, ...]]]:
        conn = sqlite3.connect(base / "pipeline.db")
        try:
            return (
                conn.execute("SELECT fingerprint, archived_at, archive_batch FROM jobs ORDER BY id").fetchall(),
                conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall(),
            )
        finally:
            conn.close()

    before = snapshot()
    headers = {"Origin": EVIL, "Sec-Fetch-Site": "cross-site"}
    resp = TestClient(_job_app(base), follow_redirects=False).post(
        path, data={"seen": list_digest([gone])}, headers=headers
    )
    assert resp.status_code == 403
    assert "cross-site" in resp.text.lower()
    assert "location" not in resp.headers
    assert snapshot() == before


def test_the_start_waiting_post_rejects_cross_site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cross-site, no held row is released. The same post from the page does release it."""
    import sqlite3

    from findajob.llm import free_mode
    from tests.job_page_seed import make_base, seed_job

    base = make_base(tmp_path, monkeypatch)
    monkeypatch.setattr(free_mode, "credit_used_up", lambda kinds: False)
    job_id = seed_job(base, fingerprint="one", stage="scored", company="Lakeside Supply")
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute("INSERT INTO prep_queue (job_id, action, hold_reason) VALUES (?, 'research', 'budget')", (job_id,))
        conn.commit()
    finally:
        conn.close()

    def snapshot() -> list[list[tuple[object, ...]]]:
        conn = sqlite3.connect(base / "pipeline.db")
        try:
            return [
                conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()  # noqa: S608
                for table in ("jobs", "audit_log", "prep_queue")
            ]
        finally:
            conn.close()

    before = snapshot()
    client = TestClient(_job_app(base), follow_redirects=False)
    resp = client.post("/jobs/start-waiting", headers={"Origin": EVIL, "Sec-Fetch-Site": "cross-site"})
    assert resp.status_code == 403
    assert "cross-site" in resp.text.lower()
    assert "location" not in resp.headers
    assert snapshot() == before

    resp = client.post("/jobs/start-waiting", headers={"Origin": "http://testserver"})
    assert resp.status_code == 303
    assert snapshot()[2] != before[2]


def test_the_bulk_post_rejects_cross_site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cross-site, the bulk route runs nothing: jobs, audit_log and feedback_log are the same, no process starts."""
    import sqlite3

    from tests.job_page_seed import make_base, seed_job

    base = make_base(tmp_path, monkeypatch)
    seed_job(base, fingerprint="one", stage="scored", company="Lakeside Supply")
    seed_job(base, fingerprint="two", stage="waitlisted", company="Lakeside Supply")

    def snapshot() -> list[list[tuple[object, ...]]]:
        conn = sqlite3.connect(base / "pipeline.db")
        try:
            return [
                conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()  # noqa: S608
                for table in ("jobs", "audit_log", "feedback_log")
            ]
        finally:
            conn.close()

    before = snapshot()
    headers = {"Origin": EVIL, "Sec-Fetch-Site": "cross-site"}
    with patch("subprocess.Popen") as popen:
        resp = TestClient(_job_app(base), follow_redirects=False).post(
            "/jobs/bulk",
            data={"view": "all", "all": "1", "reason": "Not relevant", "confirmed": "1"},
            headers=headers,
        )
    assert resp.status_code == 403
    assert "cross-site" in resp.text.lower()
    assert "location" not in resp.headers
    assert snapshot() == before
    popen.assert_not_called()
