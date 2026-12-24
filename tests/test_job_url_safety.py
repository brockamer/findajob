"""Job-URL handling: scheme allowlist, host matching, no prep-time fetch.

Covers ``findajob.urlcheck``, the Gmail anchor-to-source match, the
server-side JD fetch, manual ingest, and the prep orchestrator's short-JD path.
"""

from __future__ import annotations

import socket
import sqlite3
import subprocess
from pathlib import Path

import pytest

from findajob import urlcheck
from tests.fetch_stand_ins import FETCH_STAND_INS

_REAL_GETADDRINFO = socket.getaddrinfo  # saved before any test fakes DNS

# ── urlcheck ──


@pytest.mark.parametrize(
    "url",
    ["https://example.com/job/1", "http://example.com/job/1", "HTTPS://Example.com/x"],
)
def test_is_http_url_accepts_web_links(url: str) -> None:
    assert urlcheck.is_http_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "file:///app/data/.env",
        "ftp://example.com/x",
        "javascript:alert(1)",
        "data:text/html,hi",
        "speculative://acme/1/req",
        "https://",
        "//example.com/x",
        "example.com/x",
        "",
        None,
    ],
)
def test_is_http_url_rejects_other_schemes_and_hostless(url: object) -> None:
    assert not urlcheck.is_http_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/x",
        "https://localhost/x",
        "https://127.0.0.1/x",
        "https://10.0.0.5/x",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/x",
        "https://printer.local/x",
        "file:///etc/passwd",
    ],
)
def test_is_fetchable_url_rejects_non_https_and_internal_hosts(url: str) -> None:
    assert not urlcheck.is_fetchable_url(url)


def test_is_fetchable_url_accepts_public_https() -> None:
    assert urlcheck.is_fetchable_url("https://boards.example.com/jobs/1")
    assert urlcheck.is_fetchable_url("https://93.184.216.34/x")


def test_url_matches_compares_host_not_substring() -> None:
    assert urlcheck.url_matches("https://www.indeed.com/viewjob?jk=1", "indeed.com", "/viewjob")
    assert urlcheck.url_matches("https://indeed.com/viewjob", "indeed.com", "/viewjob")
    assert not urlcheck.url_matches("https://evil.example/?u=indeed.com/viewjob", "indeed.com", "/viewjob")
    assert not urlcheck.url_matches("https://indeed.com.evil.example/viewjob", "indeed.com", "/viewjob")
    assert not urlcheck.url_matches("https://notindeed.com/viewjob", "indeed.com", "/viewjob")
    assert not urlcheck.url_matches("https://www.indeed.com/other", "indeed.com", "/viewjob")
    assert not urlcheck.url_matches("file://indeed.com/viewjob", "indeed.com", "/viewjob")


def _fake_dns(monkeypatch: pytest.MonkeyPatch, mapping: dict[str, str]) -> None:
    def fake_getaddrinfo(host, port, *a, **k):
        if host not in mapping:
            raise OSError("no such host")
        return [(2, 1, 6, "", (mapping[host], 0))]

    monkeypatch.setattr(urlcheck.socket, "getaddrinfo", fake_getaddrinfo)


def test_resolves_to_public_rejects_dns_name_pointing_inside(monkeypatch) -> None:
    _fake_dns(
        monkeypatch, {"good.example": "93.184.216.34", "sneaky.example": "10.0.0.5", "meta.example": "169.254.169.254"}
    )
    assert urlcheck.resolves_to_public("https://good.example/x")
    assert not urlcheck.resolves_to_public("https://sneaky.example/x")
    assert not urlcheck.resolves_to_public("https://meta.example/x")
    assert not urlcheck.resolves_to_public("https://unresolvable.example/x")  # fail closed


# ── Gmail anchors ──


def _anchor_html(href: str) -> str:
    return f'<html><body><a href="{href}">Senior Widget Engineer</a><p>Acme Corp</p></body></html>'


def test_email_anchor_on_source_host_is_ingested() -> None:
    from findajob.fetchers import _extract_jobs_from_html

    jobs = _extract_jobs_from_html(_anchor_html("https://www.linkedin.com/comm/jobs/view/123456/"))
    assert [j["source"] for j in jobs] == ["gmail_linkedin"]


@pytest.mark.parametrize(
    "href",
    [
        "https://internal.example/fetch?u=linkedin.com/jobs/view/1",
        "http://10.0.0.5:8080/admin#indeed.com/viewjob",
        "https://linkedin.com.evil.example/jobs/view/1",
        "file:///app/data/.env?x=indeed.com/viewjob",
    ],
)
def test_email_anchor_whose_host_is_not_the_source_host_is_not_ingested(href: str) -> None:
    from findajob.fetchers import _extract_jobs_from_html

    assert _extract_jobs_from_html(_anchor_html(href)) == []


# ── Server-side JD fetch ──


class _FakeResponse:
    def __init__(self, status: int = 200, body: str = "", location: str | None = None) -> None:
        self.status_code = status
        self.headers = {"Location": location} if location else {}
        self._body = body.encode()
        self.encoding = "utf-8"

    @property
    def is_redirect(self) -> bool:
        return "Location" in self.headers and self.status_code in (301, 302, 303, 307, 308)

    def iter_content(self, chunk_size: int = 65536):
        yield self._body

    def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test host resolves to a public address unless a test says otherwise."""

    def fake_getaddrinfo(host, port, *a, **k):
        return [(2, 1, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(urlcheck.socket, "getaddrinfo", fake_getaddrinfo)


@pytest.fixture()
def no_subprocess(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Record subprocess.run calls; pandoc is replaced by an identity stub."""
    calls: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        calls.append(list(cmd))
        if "pandoc" in str(cmd[0]).lower() or "-t" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=kwargs.get("input", ""), stderr="")
        raise AssertionError(f"unexpected subprocess: {cmd}")

    monkeypatch.setattr("findajob.fetchers.subprocess.run", fake_run)
    return calls


def test_fetch_jd_refuses_file_url_without_any_fetch(monkeypatch, no_subprocess) -> None:
    import requests

    from findajob.fetchers import fetch_jd

    def boom(*a, **k):
        raise AssertionError("network fetch attempted")

    monkeypatch.setattr(requests.Session, "get", boom)
    monkeypatch.setattr(requests, "get", boom)

    out = fetch_jd({"source": "gmail_ziprecruiter", "url": "file:///app/data/.env"})
    assert out.startswith("[ERROR fetching JD")
    assert not any(c and c[0] == "curl" for c in no_subprocess)


def test_fetch_jd_never_shells_out_to_curl(monkeypatch, no_subprocess) -> None:

    from findajob.fetchers import fetch_jd

    monkeypatch.setattr("findajob.fetchers._get_pinned", lambda url, **k: _FakeResponse(body="<p>Real job text</p>"))
    out = fetch_jd({"source": "gmail_ziprecruiter", "url": "https://www.ziprecruiter.com/jobs/1"})
    assert "Real job text" in out
    assert not any(c and c[0] == "curl" for c in no_subprocess)


def test_fetch_jd_does_not_follow_redirect_to_internal_host(monkeypatch, no_subprocess) -> None:

    from findajob.fetchers import fetch_jd

    seen: list[str] = []

    def fake_get(url, **kwargs):
        seen.append(url)
        assert kwargs.get("allow_redirects") is False
        return _FakeResponse(302, location="https://169.254.169.254/latest/meta-data")

    monkeypatch.setattr("findajob.fetchers._get_pinned", fake_get)
    out = fetch_jd({"source": "gmail_ziprecruiter", "url": "https://www.ziprecruiter.com/jobs/1"})
    assert out.startswith("[ERROR fetching JD")
    assert seen == ["https://www.ziprecruiter.com/jobs/1"]


def test_fetch_jd_does_not_follow_redirect_to_name_resolving_inside(monkeypatch, no_subprocess) -> None:

    from findajob.fetchers import fetch_jd

    def fake_getaddrinfo(host, port, *a, **k):
        return [(2, 1, 6, "", ("10.0.0.5" if host == "sneaky.example" else "93.184.216.34", 0))]

    monkeypatch.setattr(urlcheck.socket, "getaddrinfo", fake_getaddrinfo)
    seen: list[str] = []

    def fake_get(url, **kwargs):
        seen.append(url)
        return _FakeResponse(302, location="https://sneaky.example/admin")

    monkeypatch.setattr("findajob.fetchers._get_pinned", fake_get)
    out = fetch_jd({"source": "gmail_ziprecruiter", "url": "https://www.ziprecruiter.com/jobs/1"})
    assert out.startswith("[ERROR fetching JD")
    assert seen == ["https://www.ziprecruiter.com/jobs/1"]


def test_fetch_jd_does_not_follow_redirect_to_file_scheme(monkeypatch, no_subprocess) -> None:

    from findajob.fetchers import fetch_jd

    seen: list[str] = []

    def fake_get(url, **kwargs):
        seen.append(url)
        return _FakeResponse(302, location="file:///app/data/.env")

    monkeypatch.setattr("findajob.fetchers._get_pinned", fake_get)
    out = fetch_jd({"source": "gmail_ziprecruiter", "url": "https://www.ziprecruiter.com/jobs/1"})
    assert out.startswith("[ERROR fetching JD")
    assert len(seen) == 1


def test_public_addresses_returns_vetted_addresses_or_none(monkeypatch) -> None:
    _fake_dns(monkeypatch, {"good.example": "93.184.216.34", "sneaky.example": "10.0.0.5"})
    assert urlcheck.public_addresses("https://good.example/x") == ["93.184.216.34"]
    assert urlcheck.public_addresses("https://sneaky.example/x") is None
    assert urlcheck.public_addresses("https://unresolvable.example/x") is None


def test_fetch_jd_connects_to_the_address_it_checked(monkeypatch, no_subprocess) -> None:
    """The fetch dials the address the check vetted and never resolves the host again.

    The resolver answers the first lookup with a public address and every
    later one with an internal address (DNS rebinding). The real requests /
    urllib3 path runs; only the final socket dial is replaced, so the test
    sees the address actually dialled.
    """
    import urllib3.util.connection as u3conn

    from findajob.fetchers import fetch_jd_http

    answers = iter(["93.184.216.34"])

    def rebinding_getaddrinfo(host, port, *a, **k):
        return [(2, 1, 6, "", (next(answers, "10.0.0.5"), port or 0))]

    monkeypatch.setattr(urlcheck.socket, "getaddrinfo", rebinding_getaddrinfo)
    dialled: list[tuple[str, int]] = []

    def fake_create_connection(address, *a, **k):
        dialled.append(address)
        raise OSError("test: no network")

    monkeypatch.setattr(u3conn, "create_connection", fake_create_connection)

    out = fetch_jd_http("https://jobs.example.com/posting/1")

    assert out.startswith("[ERROR fetching JD")
    assert dialled, "the fetch never reached the dial step"
    assert all(host == "93.184.216.34" for host, _port in dialled)
    assert not any(host == "10.0.0.5" for host, _port in dialled)


def test_fetch_jd_tries_the_next_checked_address_when_one_is_unreachable(monkeypatch, no_subprocess) -> None:
    """A host whose first address cannot be reached still fetches, through its
    next checked address, and no unchecked address is ever dialled."""
    import requests

    from findajob.fetchers import fetch_jd_http

    def two_addresses(host, port, *a, **k):
        return [
            (10, 1, 6, "", ("2606:2800:220:1::1", port or 0, 0, 0)),
            (2, 1, 6, "", ("93.184.216.34", port or 0)),
        ]

    monkeypatch.setattr(urlcheck.socket, "getaddrinfo", two_addresses)
    tried: list[str] = []

    def fake_get_pinned(url, *, address, **kwargs):
        tried.append(address)
        if ":" in address:
            raise requests.exceptions.ConnectionError("test: network unreachable")
        return _FakeResponse(body="<p>Real job text</p>")

    monkeypatch.setattr("findajob.fetchers._get_pinned", fake_get_pinned)

    out = fetch_jd_http("https://jobs.example.com/posting/1")

    assert "Real job text" in out
    assert tried == ["2606:2800:220:1::1", "93.184.216.34"]


def test_pinned_fetch_keeps_the_original_host_for_header_sni_and_certificate(monkeypatch) -> None:
    """Dialling an IP must not change what the server and the TLS check see."""
    import requests.adapters

    from findajob import fetchers

    seen: dict[str, object] = {}

    def fake_send(self, request, **kwargs):
        seen["url"] = request.url
        seen["host_header"] = request.headers.get("Host")
        seen["pool_kw"] = dict(self.poolmanager.connection_pool_kw)
        seen["verify"] = kwargs.get("verify")
        raise requests.exceptions.ConnectionError("test: stop before the network")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)

    with pytest.raises(requests.exceptions.ConnectionError):
        fetchers._get_pinned("https://Jobs.Example.com:8443/p?q=1", address="93.184.216.34", timeout=5)

    assert seen["url"] == "https://93.184.216.34:8443/p?q=1"
    assert seen["host_header"] == "jobs.example.com:8443"
    pool_kw = seen["pool_kw"]
    assert isinstance(pool_kw, dict)
    assert pool_kw["server_hostname"] == "jobs.example.com"
    assert pool_kw["assert_hostname"] == "jobs.example.com"
    assert seen["verify"] is not False


def test_pinned_fetch_brackets_an_ipv6_address(monkeypatch) -> None:
    import requests.adapters

    from findajob import fetchers

    seen: dict[str, object] = {}

    def fake_send(self, request, **kwargs):
        seen["url"] = request.url
        raise requests.exceptions.ConnectionError("test: stop before the network")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)

    with pytest.raises(requests.exceptions.ConnectionError):
        fetchers._get_pinned("https://jobs.example.com/p", address="2606:2800:220:1::1", timeout=5)

    assert seen["url"] == "https://[2606:2800:220:1::1]/p"


# ── Manual ingest ──


@pytest.mark.parametrize(
    "url", ["file:///app/data/.env", "javascript:alert(1)", "ftp://example.com/x", "example.com/x"]
)
def test_ingest_manual_job_rejects_non_http_url(url: str) -> None:
    from findajob.ingest import InvalidJobUrl, ingest_manual_job

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    with pytest.raises(InvalidJobUrl):
        ingest_manual_job(
            conn,
            company="Acme",
            title="Widget Engineer",
            url=url,
            raw_jd_text="x" * 80,
            source="web_manual",
        )


# ── Prep: a short stored JD is a failure, never a fetch ──

SCHEMA = """
CREATE TABLE jobs (
    id TEXT PRIMARY KEY, fingerprint TEXT UNIQUE NOT NULL, url TEXT NOT NULL,
    title TEXT NOT NULL, company TEXT NOT NULL, location TEXT DEFAULT '',
    source TEXT NOT NULL DEFAULT 'test', raw_jd_text TEXT, relevance_score INTEGER,
    stage TEXT DEFAULT 'discovered', stage_updated TEXT, apply_flag INTEGER DEFAULT 0,
    reject_reason TEXT DEFAULT '', prep_folder_path TEXT, fit_score REAL,
    probability_score REAL, updated_at TEXT DEFAULT (datetime('now')),
    synthetic INTEGER NOT NULL DEFAULT 0, speculative_briefing_folder TEXT
);
CREATE TABLE audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, field_changed TEXT NOT NULL,
    old_value TEXT, new_value TEXT, changed_at TEXT DEFAULT (datetime('now')),
    changed_by TEXT DEFAULT 'system'
);
CREATE TABLE background_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running'
);
"""
JOB_ID = "url-safety-1"


@pytest.fixture()
def prep_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import findajob.prep.orchestrator as orch

    (tmp_path / "candidate_context").mkdir()
    (tmp_path / "candidate_context" / "profile.md").write_text("# Profile\n")
    (tmp_path / "candidate_context" / "master_resume.md").write_text("# Resume\n")
    (tmp_path / "companies").mkdir()
    (tmp_path / "data").mkdir()
    db_path = tmp_path / "data" / "pipeline.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(SCHEMA)
    conn.close()

    events: list[tuple[str, dict]] = []
    ntfy: list[tuple] = []
    subprocess_calls: list = []
    monkeypatch.setattr(orch, "BASE", str(tmp_path))
    monkeypatch.setattr(orch, "DB_PATH", str(db_path))
    monkeypatch.setattr(orch, "PROFILE_PATH", str(tmp_path / "candidate_context" / "profile.md"))
    monkeypatch.setattr(orch, "MASTER_RESUME_PATH", str(tmp_path / "candidate_context" / "master_resume.md"))
    monkeypatch.setattr(orch, "log_event", lambda name, **kw: events.append((name, kw)))
    monkeypatch.setattr("findajob.actions.log_event", lambda name, **kw: events.append((name, kw)))
    monkeypatch.setattr(orch, "ntfy_send", lambda *a, **k: ntfy.append((a, k)))
    monkeypatch.setattr(orch, "read_file_prefix", lambda: "TST")
    monkeypatch.setattr(orch, "quarantine_stale_prep_folders", lambda *a, **k: None)
    monkeypatch.setattr(
        orch, "run_role", lambda *a, **k: (_ for _ in ()).throw(AssertionError("LLM call after failed JD check"))
    )
    monkeypatch.setattr(orch.subprocess, "run", lambda cmd, *a, **k: subprocess_calls.append(cmd))
    return db_path, events, ntfy, subprocess_calls


def _seed(db_path: Path, *, url: str, jd: str, stage: str, synthetic: int = 0, prep_folder: str | None = None) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, raw_jd_text, synthetic, "
        "prep_folder_path) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (JOB_ID, "fp-" + JOB_ID, url, "Widget Engineer", "Acme", "test", stage, jd, synthetic, prep_folder),
    )
    conn.commit()
    conn.close()


def _stage(db_path: Path) -> str:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute("SELECT stage FROM jobs WHERE id=?", (JOB_ID,)).fetchone()[0]
    finally:
        conn.close()


def test_phase_a_short_jd_with_file_url_fails_with_event_and_no_fetch(prep_env) -> None:
    from findajob.prep.orchestrator import _run_prep_phase_a

    db_path, events, ntfy, subprocess_calls = prep_env
    _seed(db_path, url="file:///app/data/.env", jd="too short", stage="prep_in_progress")

    with pytest.raises(SystemExit) as excinfo:
        _run_prep_phase_a("Acme", "Widget Engineer", "file:///app/data/.env", JOB_ID)

    assert excinfo.value.code == 1
    assert "prep_jd_unavailable" in [name for name, _ in events]
    assert not any(cmd and cmd[0] == "curl" for cmd in subprocess_calls)
    assert _stage(db_path) == "scored"
    assert ntfy, "operator must be told the prep failed"


def test_phase_b_short_jd_fails_with_event_and_no_fetch(prep_env, tmp_path) -> None:
    from findajob.prep.orchestrator import _run_prep_phase_b

    db_path, events, ntfy, subprocess_calls = prep_env
    folder = tmp_path / "companies" / "acme"
    folder.mkdir()
    (folder / "briefing.md").write_text("Research.")
    _seed(
        db_path,
        url="file:///app/data/.env",
        jd="too short",
        stage="prep_in_progress",
        prep_folder=str(folder),
    )

    with pytest.raises(SystemExit):
        _run_prep_phase_b("Acme", "Widget Engineer", "file:///app/data/.env", JOB_ID)

    assert "prep_jd_unavailable" in [name for name, _ in events]
    assert not any(cmd and cmd[0] == "curl" for cmd in subprocess_calls)
    assert _stage(db_path) == "briefing_ready"


@pytest.mark.parametrize("stand_in", FETCH_STAND_INS)
def test_phase_a_fetch_stand_in_fails_with_event_and_no_llm(prep_env, stand_in) -> None:
    from findajob.prep.orchestrator import _run_prep_phase_a

    db_path, events, ntfy, subprocess_calls = prep_env
    _seed(db_path, url="https://jobs.example.com/1", jd=stand_in, stage="prep_in_progress")

    with pytest.raises(SystemExit) as excinfo:
        _run_prep_phase_a("Acme", "Widget Engineer", "https://jobs.example.com/1", JOB_ID)

    assert excinfo.value.code == 1
    assert "prep_jd_unavailable" in [name for name, _ in events]
    assert _stage(db_path) == "scored"
    assert ntfy, "operator must be told the prep failed"


@pytest.mark.parametrize("stand_in", FETCH_STAND_INS)
def test_phase_b_fetch_stand_in_fails_with_event_and_no_llm(prep_env, tmp_path, stand_in) -> None:
    from findajob.prep.orchestrator import _run_prep_phase_b

    db_path, events, ntfy, subprocess_calls = prep_env
    folder = tmp_path / "companies" / "acme"
    folder.mkdir()
    (folder / "briefing.md").write_text("Research.")
    _seed(
        db_path,
        url="https://jobs.example.com/1",
        jd=stand_in,
        stage="prep_in_progress",
        prep_folder=str(folder),
    )

    with pytest.raises(SystemExit) as excinfo:
        _run_prep_phase_b("Acme", "Widget Engineer", "https://jobs.example.com/1", JOB_ID)

    assert excinfo.value.code == 1
    assert "prep_jd_unavailable" in [name for name, _ in events]
    assert _stage(db_path) == "briefing_ready"
    assert ntfy, "operator must be told the drafts stopped"


def test_posting_missing_floor_keeps_real_postings() -> None:
    from findajob.classification import posting_missing as _posting_missing

    assert not _posting_missing("We build widgets and need an engineer to lead the widget line. " * 2)
    assert _posting_missing("too short")
    assert all(_posting_missing(s) for s in FETCH_STAND_INS)


def test_phase_a_synthetic_job_with_stand_in_text_is_not_stopped_by_the_floor(prep_env) -> None:
    from findajob.prep.orchestrator import _run_prep_phase_a

    db_path, events, ntfy, subprocess_calls = prep_env
    _seed(db_path, url="", jd=FETCH_STAND_INS[4], stage="prep_in_progress", synthetic=1)

    # The harness's LLM stub raises on any call, so reaching it proves the job passed the floor.
    with pytest.raises(AssertionError, match="LLM call"):
        _run_prep_phase_a("Acme", "[SPEC] Widget Engineer", "", JOB_ID)

    assert "prep_jd_unavailable" not in [name for name, _ in events]


# ── `--` before job fields in subprocess launches ──


def test_positional_argv_strips_the_terminator_and_keeps_legacy_layout() -> None:
    from findajob.cliargs import positional_argv

    assert positional_argv(["p.py", "--phase=b", "--", "-x", "--help", "u", "id"]) == ["-x", "--help", "u", "id"]
    assert positional_argv(["p.py", "co", "ti", "u", "id", "--phase=b"]) == ["co", "ti", "u", "id", "--phase=b"]


def test_prep_launcher_puts_options_before_the_terminator_and_fields_after(monkeypatch) -> None:
    from findajob.web.routes import board_actions as ba

    captured: dict = {}

    class FakeProc:
        pid = 1

    def fake_popen(argv, **kwargs):
        captured["argv"] = argv
        return FakeProc()

    class FakeDb:
        def execute(self, *a, **k):
            return self

        def commit(self):
            pass

    monkeypatch.setattr(ba.subprocess, "Popen", fake_popen)
    monkeypatch.setattr("findajob.actions.record_start", lambda *a, **k: 7)  # the launcher now lives in actions (#1401)
    job = {"id": "j1", "company": "-Acme", "title": "--phase=b", "url": "https://example.com/j"}
    ba._launch_prep_subprocess(FakeDb(), job, kind="prep_phase_b", extra_args=("--phase=b",))

    argv = captured["argv"]
    marker = argv.index("--")
    assert argv[marker - 1] == "--phase=b"
    assert argv[marker + 1 :] == ["-Acme", "--phase=b", "https://example.com/j", "j1"]


def test_prep_main_reads_option_like_fields_as_data(monkeypatch) -> None:
    import findajob.prep.orchestrator as orch

    seen: list[tuple] = []
    monkeypatch.setattr(orch, "load_env", lambda: None)
    monkeypatch.setattr(orch, "writeback_subprocess", lambda *_: __import__("contextlib").nullcontext())
    monkeypatch.setattr(orch, "_run_prep_phase_a", lambda *a, **kw: seen.append(("a", a)))
    monkeypatch.setattr(orch, "_run_prep_phase_b", lambda *a, **kw: seen.append(("b", a)))
    monkeypatch.setattr(
        "sys.argv", ["prep_application.py", "--phase=a", "--", "-Acme", "--help", "https://example.com/j", "j1"]
    )

    orch.main()

    assert seen == [("a", ("-Acme", "--help", "https://example.com/j", "j1"))]


# ── Pinned fetch over real TLS (loopback) ──


@pytest.fixture()
def tls_server(tmp_path, monkeypatch):
    """A loopback HTTPS server with a self-signed cert for two job hosts.

    ``/start`` redirects to the second host; ``/final`` returns a page. The
    fetch trusts the cert through ``REQUESTS_CA_BUNDLE``. Each request's SNI
    and ``Host`` header are recorded.
    """
    import datetime
    import http.server
    import ssl
    import threading

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    names = ["jobs.example.com", "next.example.com"]
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )

    seen: dict[str, list[str]] = {"sni": [], "host": []}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen["host"].append(self.headers.get("Host", ""))
            if self.path == "/start":
                self.send_response(302)
                self.send_header("Location", f"https://next.example.com:{port}/final")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = b"<p>Final job text</p>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    class QuietServer(http.server.ThreadingHTTPServer):
        def handle_error(self, request, client_address):
            pass  # a client closing a streamed response early is expected here

    server = QuietServer(("127.0.0.1", 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert_path, key_path)
    ctx.sni_callback = lambda sock, name, c: seen["sni"].append(name or "")
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    # The dial resolves the IP literal; give it the real resolver back.
    monkeypatch.setattr(socket, "getaddrinfo", _REAL_GETADDRINFO)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(cert_path))
    for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    try:
        yield port, seen
    finally:
        server.shutdown()
        server.server_close()


def _loopback_public_addresses(monkeypatch) -> list[str]:
    """Let the loopback server stand in for a public host; record each check."""
    checked: list[str] = []

    def fake_public_addresses(url):
        checked.append(url)
        return ["127.0.0.1"]

    monkeypatch.setattr("findajob.fetchers.public_addresses", fake_public_addresses)
    return checked


def test_pinned_tls_fetch_verifies_the_original_name_and_repins_each_hop(monkeypatch, tls_server, no_subprocess):
    import urllib3.util.connection as u3conn

    from findajob.fetchers import fetch_jd_http

    port, seen = tls_server
    checked = _loopback_public_addresses(monkeypatch)
    real_create_connection = u3conn.create_connection
    dialled: list[tuple[str, int]] = []

    def recording_create_connection(address, *a, **k):
        dialled.append(address)
        return real_create_connection(address, *a, **k)

    monkeypatch.setattr(u3conn, "create_connection", recording_create_connection)

    out = fetch_jd_http(f"https://jobs.example.com:{port}/start")

    assert "Final job text" in out
    assert checked == [f"https://jobs.example.com:{port}/start", f"https://next.example.com:{port}/final"]
    assert dialled == [("127.0.0.1", port), ("127.0.0.1", port)]
    assert seen["sni"] == ["jobs.example.com", "next.example.com"]
    assert seen["host"] == [f"jobs.example.com:{port}", f"next.example.com:{port}"]


def test_pinned_tls_fetch_refuses_a_certificate_for_another_name(monkeypatch, tls_server, no_subprocess):
    import requests

    from findajob import fetchers

    port, _seen = tls_server
    with pytest.raises(requests.exceptions.SSLError):
        fetchers._get_pinned(f"https://other.example.com:{port}/final", address="127.0.0.1", timeout=5)


def test_pinned_tls_fetch_accepts_a_trailing_dot_host(monkeypatch, tls_server, no_subprocess):
    from findajob import fetchers

    port, seen = tls_server
    resp = fetchers._get_pinned(f"https://jobs.example.com.:{port}/final", address="127.0.0.1", timeout=5)
    assert resp.status_code == 200
    assert seen["sni"] == ["jobs.example.com"]


def test_pinned_adapter_gives_a_proxy_the_original_hostname() -> None:
    from findajob.fetchers import _HostnameAdapter

    manager = _HostnameAdapter("jobs.example.com").proxy_manager_for("http://127.0.0.1:9")
    assert manager.connection_pool_kw["server_hostname"] == "jobs.example.com"
    assert manager.connection_pool_kw["assert_hostname"] == "jobs.example.com"


def test_fetch_jd_does_not_retry_a_certificate_failure_on_another_address(monkeypatch, no_subprocess) -> None:
    import requests

    from findajob.fetchers import fetch_jd_http

    monkeypatch.setattr("findajob.fetchers.public_addresses", lambda url: ["93.184.216.34", "93.184.216.35"])
    tried: list[str] = []

    def fake_get_pinned(url, *, address, **kwargs):
        tried.append(address)
        raise requests.exceptions.SSLError("test: certificate verify failed")

    monkeypatch.setattr("findajob.fetchers._get_pinned", fake_get_pinned)

    out = fetch_jd_http("https://jobs.example.com/posting/1")

    assert out.startswith("[ERROR fetching JD")
    assert tried == ["93.184.216.34"]


def test_shared_posting_floor_is_the_one_prep_uses() -> None:
    from findajob import classification
    from findajob.prep import orchestrator

    assert classification.PREP_MIN_JD_CHARS == 50
    assert orchestrator.posting_missing is classification.posting_missing
    assert classification.posting_missing(None) and classification.posting_missing("   ")
    assert classification.posting_missing("x" * 49) and not classification.posting_missing("x" * 50)
    assert classification.posting_missing("  " + "x" * 49 + "  ")
