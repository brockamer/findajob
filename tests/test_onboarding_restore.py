"""Tests for /onboarding/restore/ route (#841)."""

from __future__ import annotations

import io
import re
import sqlite3
import tarfile
import tempfile
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.types import Receive, Scope, Send

from findajob.web import restore_proof
from findajob.web.app import create_app
from tests.conftest import init_test_db


def _make_real_db_bytes() -> bytes:
    with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
        init_test_db(Path(tmp.name))
        return Path(tmp.name).read_bytes()


def _make_valid_tarball(env: bytes = b"OPENROUTER_API_KEY=sk-test\n") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        entries = {
            "state/data/pipeline.db": _make_real_db_bytes(),
            "state/data/.onboarding-complete": b"2026-05-24T00:00:00Z\n",
            "state/data/.env": env,
            "state/config/prefilter_rules.yaml": b"rules: []\n",
        }
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _setup_token(client: TestClient) -> str:
    """The token step one asks for while no sign-in pair is set."""
    return client.app.state.setup_token  # type: ignore[attr-defined]


def _prove(client: TestClient) -> None:
    """Step one: enter the setup token; the client keeps the proof cookie."""
    r = client.post("/onboarding/restore/token", data={"setup_token": _setup_token(client)}, follow_redirects=False)
    assert r.status_code == 303


def _post_restore(client: TestClient, tarball: bytes, *, prove: bool = True, **kwargs: object) -> object:
    """Step two, after step one unless the caller signs in or has done it already."""
    if prove and "auth" not in kwargs:
        _prove(client)
    return client.post(
        "/onboarding/restore/upload",
        files={"backup_tarball": ("backup.tar.gz", io.BytesIO(tarball), "application/gzip")},
        follow_redirects=False,
        **kwargs,  # type: ignore[arg-type]
    )


@pytest.fixture
def fresh_base(tmp_path: Path) -> Path:
    """Factory-clean base — no sentinel, no data."""
    (tmp_path / "data").mkdir()
    db_path = tmp_path / "data" / "pipeline.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE _placeholder (id INTEGER)")
    conn.close()
    return tmp_path


@pytest.fixture
def onboarded_base(tmp_path: Path) -> Path:
    """Already-onboarded base — sentinel present."""
    (tmp_path / "data").mkdir()
    (tmp_path / "companies").mkdir()
    db_path = tmp_path / "data" / "pipeline.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE jobs (id INTEGER)")
    conn.close()
    (tmp_path / "data" / ".onboarding-complete").write_text("2026-05-24T00:00:00Z\n")
    return tmp_path


def _client(base: Path) -> TestClient:
    app = create_app(
        companies_root=base / "companies",
        db_path=base / "data" / "pipeline.db",
        base_root=base,
    )
    return TestClient(app, follow_redirects=False)


class TestGetRestorePage:
    def test_renders_on_fresh_stack(self, fresh_base: Path) -> None:
        client = _client(fresh_base)
        r = client.get("/onboarding/restore/")
        assert r.status_code == 200
        assert "Restore from backup" in r.text

    def test_renders_on_onboarded_stack(self, onboarded_base: Path) -> None:
        client = _client(onboarded_base)
        r = client.get("/onboarding/restore/")
        assert r.status_code == 200
        assert "already set up" in r.text.lower() or "Restore from backup" in r.text


class TestPostRestore:
    def test_fresh_stack_restore(self, fresh_base: Path) -> None:
        r = _post_restore(_client(fresh_base), _make_valid_tarball())
        assert r.status_code == 303  # type: ignore[attr-defined]
        assert r.headers["location"] == "/next/"  # type: ignore[attr-defined]
        assert (fresh_base / "data" / ".onboarding-complete").exists()
        assert (fresh_base / "data" / ".env").exists()

    def test_onboarded_stack_requires_confirm(self, onboarded_base: Path) -> None:
        r = _post_restore(_client(onboarded_base), _make_valid_tarball())
        assert r.status_code == 409  # type: ignore[attr-defined]
        assert "already" in r.text.lower() or "overwrite" in r.text.lower()  # type: ignore[attr-defined]
        # Cancel goes to Next steps, the home page (#1406), not through an old page.
        assert re.search(r'<a href="/next/"[^>]*>Cancel</a>', r.text)  # type: ignore[attr-defined]
        assert "/board/dashboard" not in r.text  # type: ignore[attr-defined]

    def test_onboarded_stack_with_confirm(self, onboarded_base: Path) -> None:
        r = _post_restore(_client(onboarded_base), _make_valid_tarball(), data={"confirm_overwrite": "yes"})
        assert r.status_code == 303  # type: ignore[attr-defined]

    def test_invalid_tarball_returns_400(self, fresh_base: Path) -> None:
        r = _post_restore(_client(fresh_base), b"not a tarball")
        assert r.status_code == 400  # type: ignore[attr-defined]
        assert "valid" in r.text.lower()  # type: ignore[attr-defined]

    def test_back_to_onboarding_link(self, fresh_base: Path) -> None:
        client = _client(fresh_base)
        r = client.get("/onboarding/restore/")
        assert "/onboarding/" in r.text


class TestSetupTokenGate:
    """A restore replaces data/, config/, candidate_context/, companies/ and
    logs/, so an upload that is not signed in needs a proof of the setup token."""

    def test_upload_without_token_is_refused(self, fresh_base: Path) -> None:
        r = _post_restore(_client(fresh_base), _make_valid_tarball(), prove=False)
        assert r.status_code == 401  # type: ignore[attr-defined]
        assert "setup token" in r.text.lower()  # type: ignore[attr-defined]
        assert not (fresh_base / "data" / ".onboarding-complete").exists()

    def test_an_upload_needs_the_proof_cookie(self, fresh_base: Path) -> None:
        client = _client(fresh_base)
        r = _post_restore(client, _make_valid_tarball(), prove=False, data={"setup_token": _setup_token(client)})
        assert r.status_code == 401  # type: ignore[attr-defined]
        assert not (fresh_base / "data" / ".onboarding-complete").exists()

    @pytest.mark.parametrize("submitted", ["not-the-token", "tökén-ünïcødé", ""])
    def test_a_wrong_token_gets_the_token_page_and_no_cookie(self, fresh_base: Path, submitted: str) -> None:
        client = _client(fresh_base)
        r = client.post("/onboarding/restore/token", data={"setup_token": submitted})
        assert r.status_code == 401
        assert (
            "That setup token is missing or incorrect. Find it in the container logs: "
            "search for FINDAJOB_SETUP_TOKEN." in r.text
        )
        assert 'name="setup_token"' in r.text
        assert "set-cookie" not in r.headers
        assert _post_restore(client, _make_valid_tarball(), prove=False).status_code == 401  # type: ignore[attr-defined]
        assert not (fresh_base / "data" / ".onboarding-complete").exists()

    def test_no_configured_token_refuses_step_one(self, fresh_base: Path) -> None:
        client = _client(fresh_base)
        client.app.state.setup_token = ""  # type: ignore[attr-defined]
        r = client.post("/onboarding/restore/token", data={"setup_token": ""})
        assert r.status_code == 401
        assert "set-cookie" not in r.headers

    @pytest.mark.parametrize(
        ("base_url", "name", "secure"),
        [
            ("http://testserver", "findajob_restore", False),
            ("https://testserver", "__Secure-findajob_restore", True),
        ],
    )
    def test_the_right_token_gets_a_scoped_cookie(
        self, fresh_base: Path, caplog: pytest.LogCaptureFixture, base_url: str, name: str, secure: bool
    ) -> None:
        client = TestClient(_client(fresh_base).app, base_url=base_url, follow_redirects=False)
        token = _setup_token(client)
        caplog.clear()  # start-up prints the token by design
        caplog.set_level("DEBUG")
        r = client.post("/onboarding/restore/token", data={"setup_token": f"  {token}  "})
        assert r.status_code == 303
        assert r.headers["location"] == "/onboarding/restore/"
        cookie = r.headers["set-cookie"]
        attributes = [part.strip().lower() for part in cookie.split(";")[1:]]
        assert cookie.startswith(f"{name}=")
        assert {"httponly", "samesite=strict", "path=/onboarding/restore", "max-age=1800"} <= set(attributes)
        assert ("secure" in attributes) is secure
        assert token not in cookie
        assert token not in r.headers["location"]
        assert token not in caplog.text
        upload = _post_restore(client, _make_valid_tarball(), prove=False)
        assert upload.status_code == 303  # type: ignore[attr-defined]
        cleared = upload.headers["set-cookie"]  # type: ignore[attr-defined]
        assert cleared.startswith(f'{name}=""')
        assert "Max-Age=0" in cleared and "Path=/onboarding/restore" in cleared
        assert ("secure" in cleared.lower()) is secure

    def test_signed_in_step_one_sets_no_cookie(self, fresh_base: Path) -> None:
        client = _client(fresh_base)
        client.app.state.auth_user = "operator"  # type: ignore[attr-defined]
        client.app.state.auth_pass = "secret"  # type: ignore[attr-defined]
        r = client.post("/onboarding/restore/token", data={"setup_token": "x"}, auth=("operator", "secret"))
        assert r.status_code == 303
        assert r.headers["location"] == "/onboarding/restore/"
        assert "set-cookie" not in r.headers

    def test_a_cross_site_token_post_is_refused(self, fresh_base: Path) -> None:
        client = _client(fresh_base)
        r = client.post(
            "/onboarding/restore/token",
            data={"setup_token": _setup_token(client)},
            headers={"Origin": "https://evil.example"},
        )
        assert r.status_code == 403
        assert "set-cookie" not in r.headers

    def test_confirm_overwrite_alone_cannot_bypass_the_gate(self, onboarded_base: Path) -> None:
        """The overwrite confirm is a form field, not an authorisation."""
        r = _post_restore(
            _client(onboarded_base), _make_valid_tarball(), prove=False, data={"confirm_overwrite": "yes"}
        )
        assert r.status_code == 401  # type: ignore[attr-defined]

    def test_the_route_checks_the_proof_itself(self, fresh_base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """With the gate out of the way, the route still refuses."""
        from findajob.web.middleware import RestoreGateMiddleware

        async def pass_through(self: RestoreGateMiddleware, scope: Scope, receive: Receive, send: Send) -> None:
            await self.app(scope, receive, send)

        monkeypatch.setattr(RestoreGateMiddleware, "__call__", pass_through)
        client = _client(fresh_base)
        now = time.time()
        for proof in (
            "",
            restore_proof.issue("another-token"),
            restore_proof.issue(_setup_token(client), now=now - 86400),
        ):
            client.cookies.clear()
            if proof:
                client.cookies.set("findajob_restore", proof)
            r = _post_restore(client, _make_valid_tarball(), prove=False)
            assert r.status_code == 401  # type: ignore[attr-defined]
            assert 'name="setup_token"' in r.text  # type: ignore[attr-defined]
            assert 'type="file"' not in r.text  # type: ignore[attr-defined]
        assert not (fresh_base / "data" / ".onboarding-complete").exists()

    def test_gate_is_skipped_once_basic_auth_is_active(self, fresh_base: Path) -> None:
        """With auth configured the middleware already gates every request."""
        client = _client(fresh_base)
        client.app.state.auth_user = "operator"  # type: ignore[attr-defined]
        client.app.state.auth_pass = "secret"  # type: ignore[attr-defined]
        # The middleware now guards every request, so authenticate as the
        # operator would.  No proof is supplied: that is the point.
        r = _post_restore(client, _make_valid_tarball(), auth=("operator", "secret"))
        assert r.status_code == 303  # type: ignore[attr-defined]

    def test_the_two_steps_in_the_page(self, fresh_base: Path) -> None:
        client = _client(fresh_base)
        first = client.get("/onboarding/restore/")
        assert first.status_code == 200
        assert (
            "First, enter your setup token. This instance has no username and password yet, so the token shows "
            "that it's yours. Find it in the container logs: search for FINDAJOB_SETUP_TOKEN." in _squashed(first.text)
        )
        assert 'action="/onboarding/restore/token"' in first.text
        assert re.search(r">\s*Continue\s*</button>", first.text)
        assert 'type="file"' not in first.text

        _prove(client)
        second = client.get("/onboarding/restore/")
        assert 'type="file"' in second.text
        assert 'name="setup_token"' not in second.text
        assert "Upload within 30 minutes, or you'll need to enter the token again." in _squashed(second.text)

    def test_an_expired_proof_shows_step_one_again(self, fresh_base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import time

        from findajob.web import restore_proof

        client = _client(fresh_base)
        _prove(client)
        later = time.time() + 3600
        monkeypatch.setattr(restore_proof, "_now", lambda: later)
        page = client.get("/onboarding/restore/")
        assert 'name="setup_token"' in page.text
        assert 'type="file"' not in page.text

    def test_a_signed_in_page_is_the_upload_form_alone(self, fresh_base: Path) -> None:
        client = _client(fresh_base)
        client.app.state.auth_user = "operator"  # type: ignore[attr-defined]
        client.app.state.auth_pass = "secret"  # type: ignore[attr-defined]
        r = client.get("/onboarding/restore/", auth=("operator", "secret"))
        assert r.status_code == 200
        assert 'type="file"' in r.text
        assert 'name="setup_token"' not in r.text
        assert "Upload within 30 minutes" not in r.text

    def test_every_restore_form_is_sent_by_the_browser_itself(self, onboarded_base: Path) -> None:
        client = _client(onboarded_base)
        pages = [client.get("/onboarding/restore/").text]
        _prove(client)
        pages.append(client.get("/onboarding/restore/").text)
        pages.append(_post_restore(client, _make_valid_tarball(), prove=False).text)  # type: ignore[attr-defined]
        for page in pages:
            forms = re.findall(r"<form[^>]*/onboarding/restore/[^>]*>", page)
            assert len(forms) == 1
            assert 'hx-boost="false"' in forms[0]


def _squashed(html: str) -> str:
    """Page text with tags dropped and runs of whitespace joined."""
    return " ".join(re.sub(r"</?code[^>]*>", "", html).split())


class TestProofIsRenewed:
    """A page that asks for the file again starts the 30 minutes over."""

    @staticmethod
    def _assert_renewed(r: object, status: int) -> None:
        assert r.status_code == status  # type: ignore[attr-defined]
        assert r.headers["set-cookie"].startswith("findajob_restore=")  # type: ignore[attr-defined]
        assert "Max-Age=1800" in r.headers["set-cookie"]  # type: ignore[attr-defined]
        assert 'name="setup_token"' not in r.text  # type: ignore[attr-defined]
        assert "Upload within 30 minutes" in r.text  # type: ignore[attr-defined]

    def test_not_on_loading_the_page(self, fresh_base: Path) -> None:
        client = _client(fresh_base)
        client.post("/onboarding/restore/token", data={"setup_token": _setup_token(client)})
        r = client.get("/onboarding/restore/")
        assert "Upload within 30 minutes" in r.text
        assert "set-cookie" not in r.headers

    def test_on_the_confirm_page(self, onboarded_base: Path) -> None:
        self._assert_renewed(_post_restore(_client(onboarded_base), _make_valid_tarball()), 409)

    def test_on_an_invalid_file(self, fresh_base: Path) -> None:
        self._assert_renewed(_post_restore(_client(fresh_base), b"not a tarball"), 400)

    def test_on_a_failed_restore(self, fresh_base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from findajob.web.restore import RestoreResult
        from findajob.web.routes import onboarding_restore

        monkeypatch.setattr(
            onboarding_restore, "restore_from_tarball", lambda *_a, **_k: RestoreResult(success=False, error="no")
        )
        self._assert_renewed(_post_restore(_client(fresh_base), _make_valid_tarball()), 500)

    def test_when_other_requests_are_still_running(self, fresh_base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from findajob.web.routes import onboarding_restore

        monkeypatch.setattr(onboarding_restore, "_DRAIN_TIMEOUT_SECONDS", 0.1)
        with _client(fresh_base) as client:
            client.app.state.restore_gate.inflight += 1  # type: ignore[attr-defined]
            try:
                r = _post_restore(client, _make_valid_tarball())
            finally:
                client.app.state.restore_gate.inflight -= 1  # type: ignore[attr-defined]
        self._assert_renewed(r, 409)

    def test_when_a_job_holds_the_state_lock(self, fresh_base: Path) -> None:
        from findajob import restore_lock

        with restore_lock.state_job("demo", fresh_base):
            r = _post_restore(_client(fresh_base), _make_valid_tarball())
        self._assert_renewed(r, 409)

    def test_not_for_a_signed_in_request(self, onboarded_base: Path) -> None:
        client = _client(onboarded_base)
        client.app.state.auth_user = "operator"  # type: ignore[attr-defined]
        client.app.state.auth_pass = "secret"  # type: ignore[attr-defined]
        r = _post_restore(client, _make_valid_tarball(), auth=("operator", "secret"))
        assert r.status_code == 409  # type: ignore[attr-defined]
        assert "set-cookie" not in r.headers  # type: ignore[attr-defined]


class TestRestoreDoesNotBlockTheServer:
    """A restore runs off the event loop, so other requests keep being served.

    One ``with TestClient(app)`` shares one event loop across threads.  A bare
    ``TestClient`` gives each request its own loop and would let ``/healthz``
    answer even while a handler blocked its loop.
    """

    def test_healthz_answers_during_a_restore(self, fresh_base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import threading

        from findajob.web.restore import RestoreResult
        from findajob.web.routes import onboarding_restore

        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def slow_restore(*_args: object, **_kwargs: object) -> RestoreResult:
            started.set()
            # On the old handler this wait ran on the event loop and blocked
            # /healthz until it timed out.  The timeout turns that into a test
            # failure instead of a deadlock.
            release.wait(timeout=10)
            finished.set()
            return RestoreResult(success=True)

        monkeypatch.setattr(onboarding_restore, "restore_from_tarball", slow_restore)

        (fresh_base / "companies").mkdir()  # /healthz reports 503 without it
        app = create_app(
            companies_root=fresh_base / "companies",
            db_path=fresh_base / "data" / "pipeline.db",
            base_root=fresh_base,
        )
        with TestClient(app, follow_redirects=False) as client:
            responses: dict[str, int] = {}
            _prove(client)

            def upload() -> None:
                r = _post_restore(client, _make_valid_tarball(), prove=False)
                responses["upload"] = r.status_code  # type: ignore[attr-defined]

            worker = threading.Thread(target=upload)
            worker.start()
            try:
                assert started.wait(timeout=10), "restore never started"
                health = client.get("/healthz")
                answered_mid_restore = not finished.is_set()
            finally:
                release.set()
                worker.join(timeout=15)

        assert health.status_code == 200
        assert answered_mid_restore, "/healthz waited for the restore to finish"
        assert responses.get("upload") == 303

    def test_a_second_restore_is_refused_while_one_runs(
        self, fresh_base: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import threading

        from findajob.web.restore import RestoreResult
        from findajob.web.routes import onboarding_restore

        started = threading.Event()
        release = threading.Event()

        def slow_restore(*_args: object, **_kwargs: object) -> RestoreResult:
            started.set()
            release.wait(timeout=10)
            return RestoreResult(success=True)

        monkeypatch.setattr(onboarding_restore, "restore_from_tarball", slow_restore)

        app = create_app(
            companies_root=fresh_base / "companies",
            db_path=fresh_base / "data" / "pipeline.db",
            base_root=fresh_base,
        )
        with TestClient(app, follow_redirects=False) as client:
            _prove(client)
            first: dict[str, int] = {}

            def upload() -> None:
                r = _post_restore(client, _make_valid_tarball(), prove=False)
                first["status"] = r.status_code  # type: ignore[attr-defined]

            worker = threading.Thread(target=upload)
            worker.start()
            try:
                assert started.wait(timeout=10), "restore never started"
                second = _post_restore(client, _make_valid_tarball(), prove=False)
            finally:
                release.set()
                worker.join(timeout=15)

        # The gate middleware refuses it before routing: every request but
        # /healthz gets 503 while a restore runs.
        assert second.status_code == 503
        assert "restore from backup is in progress" in second.text.lower()
        assert first.get("status") == 303


def test_lock_is_free_again_after_a_failed_restore(fresh_base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from findajob.web.routes import onboarding_restore

    def boom(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("restore blew up")

    monkeypatch.setattr(onboarding_restore, "restore_from_tarball", boom)
    client = TestClient(
        create_app(
            companies_root=fresh_base / "companies",
            db_path=fresh_base / "data" / "pipeline.db",
            base_root=fresh_base,
        ),
        follow_redirects=False,
        raise_server_exceptions=False,
    )
    _prove(client)

    def upload() -> int:
        return _post_restore(client, _make_valid_tarball(), prove=False).status_code  # type: ignore[attr-defined]

    assert upload() == 500
    monkeypatch.undo()
    assert upload() == 303


def test_a_lock_held_for_a_moment_does_not_refuse_the_restore(
    fresh_base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prep queue's worker holds the lock for an instant every few seconds (#1523)."""
    from findajob import restore_lock
    from findajob.web.routes import onboarding_restore

    client = _client(fresh_base)
    _prove(client)
    tries: list[int] = []
    real = restore_lock.restoring

    def _busy_twice(base: Path):
        tries.append(1)
        if len(tries) <= 2:
            raise restore_lock.StateBusy
        return real(base)

    monkeypatch.setattr(onboarding_restore.restore_lock, "restoring", _busy_twice)
    runs: list[int] = []
    real_restore = onboarding_restore.restore_from_tarball

    def _restore(*args: object, **kwargs: object):
        runs.append(1)
        return real_restore(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(onboarding_restore, "restore_from_tarball", _restore)

    r = _post_restore(client, _make_valid_tarball(), prove=False)

    assert r.status_code == 303  # type: ignore[attr-defined]
    assert (len(tries), len(runs)) == (3, 1)


def test_a_lock_freed_during_the_wait_lets_the_restore_run_once(
    fresh_base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from findajob import restore_lock
    from findajob.web.routes import onboarding_restore

    client = _client(fresh_base)
    _prove(client)
    held, runs = threading.Event(), []
    real_restore = onboarding_restore.restore_from_tarball

    def _restore(*args: object, **kwargs: object):
        runs.append(1)
        return real_restore(*args, **kwargs)  # type: ignore[arg-type]

    def _hold() -> None:
        with restore_lock.shared(fresh_base):
            held.set()
            time.sleep(0.5)

    monkeypatch.setattr(onboarding_restore, "restore_from_tarball", _restore)
    monkeypatch.setattr(onboarding_restore, "_LOCK_WAIT_SECONDS", 10.0)  # a loaded machine must not fail this
    holder = threading.Thread(target=_hold)
    holder.start()
    try:
        assert held.wait(5)
        r = _post_restore(client, _make_valid_tarball(), prove=False)
    finally:
        holder.join(5)

    assert r.status_code == 303  # type: ignore[attr-defined]
    assert runs == [1]


def test_a_lock_that_stays_held_is_still_refused_and_the_gate_opens_again(
    fresh_base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from findajob import restore_lock
    from findajob.web.routes import onboarding_restore

    client = _client(fresh_base)
    runs: list[int] = []
    monkeypatch.setattr(onboarding_restore, "restore_from_tarball", lambda *_a, **_kw: runs.append(1))
    monkeypatch.setattr(onboarding_restore, "_LOCK_WAIT_SECONDS", 0.3)

    with restore_lock.shared(fresh_base):
        r = _post_restore(client, _make_valid_tarball())

    assert r.status_code == 409  # type: ignore[attr-defined]
    assert "a prep run or a score update is running" in r.text  # type: ignore[attr-defined]
    assert runs == []
    assert client.app.state.restore_gate.active is False  # type: ignore[attr-defined]


def test_a_restore_that_fails_is_not_run_again(fresh_base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from findajob.web.restore import RestoreResult
    from findajob.web.routes import onboarding_restore

    runs: list[int] = []

    def _fails(*_args: object, **_kwargs: object) -> RestoreResult:
        runs.append(1)
        return RestoreResult(success=False, error="The backup could not be unpacked.")

    monkeypatch.setattr(onboarding_restore, "restore_from_tarball", _fails)

    r = _post_restore(_client(fresh_base), _make_valid_tarball())

    assert r.status_code == 500  # type: ignore[attr-defined]
    assert runs == [1]


def test_overwrite_confirm_page_can_be_sent_without_entering_the_token_again(onboarded_base: Path) -> None:
    client = _client(onboarded_base)
    r = _post_restore(client, _make_valid_tarball())
    assert r.status_code == 409  # type: ignore[attr-defined]
    assert 'name="confirm_overwrite"' in r.text  # type: ignore[attr-defined]
    assert 'name="setup_token"' not in r.text  # type: ignore[attr-defined]
    again = _post_restore(client, _make_valid_tarball(), prove=False, data={"confirm_overwrite": "yes"})
    assert again.status_code == 303  # type: ignore[attr-defined]


def test_pair_in_restored_env_file_is_enforced_at_once(fresh_base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_auth_env(monkeypatch)
    client = _client(fresh_base)
    assert client.get("/board/dashboard").status_code != 401
    tarball = _make_valid_tarball(b"FINDAJOB_AUTH_USER=restored\nFINDAJOB_AUTH_PASS=restored-pass-1\n")
    r = _post_restore(client, tarball)
    assert r.status_code == 303  # type: ignore[attr-defined]
    assert client.get("/board/dashboard").status_code == 401
    assert client.get("/board/dashboard", auth=("restored", "wrong-pass-1")).status_code == 401
    assert client.get("/board/dashboard", auth=("restored", "restored-pass-1")).status_code != 401
    assert client.app.state.setup_token == ""  # type: ignore[attr-defined]


def _clear_auth_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear the pair; setting it through monkeypatch first undoes direct os.environ writes."""
    for key in ("FINDAJOB_AUTH_USER", "FINDAJOB_AUTH_PASS"):
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)


@pytest.mark.parametrize(
    "env", [b"OPENROUTER_API_KEY=sk-test\n", b"FINDAJOB_AUTH_USER=half\nOPENROUTER_API_KEY=sk-test\n"]
)
def test_restore_without_a_pair_keeps_the_gate_in_force(
    fresh_base: Path, monkeypatch: pytest.MonkeyPatch, env: bytes
) -> None:
    _clear_auth_env(monkeypatch)
    client = _client(fresh_base)
    client.app.state.auth_user = "operator"  # type: ignore[attr-defined]
    client.app.state.auth_pass = "operator-pass-1"  # type: ignore[attr-defined]
    r = _post_restore(client, _make_valid_tarball(env), auth=("operator", "operator-pass-1"))
    assert r.status_code == 303  # type: ignore[attr-defined]
    assert client.get("/board/dashboard").status_code == 401
    # The next start reads the same pair from the restored data/.env.
    env_text = (fresh_base / "data" / ".env").read_text()
    assert "OPENROUTER_API_KEY=sk-test" in env_text
    restarted = _client(fresh_base)
    assert restarted.get("/board/dashboard").status_code == 401
    assert restarted.get("/board/dashboard", auth=("operator", "operator-pass-1")).status_code != 401


def _tarball_with_db(db_bytes: bytes, env: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        entries = {
            "state/data/pipeline.db": db_bytes,
            "state/data/.onboarding-complete": b"2026-05-24T00:00:00Z\n",
            "state/data/.env": env,
        }
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _db_bytes_with_unused_link() -> tuple[bytes, str]:
    """A real DB holding one unused, unexpired Gmail setup link, and its raw token."""
    from findajob import gmail_credential_links as links

    with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
        init_test_db(Path(tmp.name))
        conn = sqlite3.connect(tmp.name)
        try:
            _link_id, token = links.create_link(conn, sender_allowlist=["owner@example.com"])
        finally:
            conn.close()
        return Path(tmp.name).read_bytes(), token


_PAIR_ENV = b"FINDAJOB_AUTH_USER=restored\nFINDAJOB_AUTH_PASS=restored-pass-1\n"


def test_restore_revokes_outstanding_gmail_links(fresh_base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from findajob import gmail_credential_links as links

    _clear_auth_env(monkeypatch)
    db_bytes, token = _db_bytes_with_unused_link()
    client = _client(fresh_base)
    r = _post_restore(client, _tarball_with_db(db_bytes, _PAIR_ENV))
    assert r.status_code == 303  # type: ignore[attr-defined]

    conn = sqlite3.connect(str(fresh_base / "data" / "pipeline.db"))
    try:
        row = conn.execute("SELECT revoked_at, revoked_reason, used_at FROM gmail_credential_links").fetchall()
        assert len(row) == 1
        assert row[0][0] is not None
        assert row[0][1] == "restore"
        assert row[0][2] is None
        assert links.check(conn, token) is None
        latest = links.latest(conn)
        assert latest is not None and latest.state == "revoked"
    finally:
        conn.close()

    # The public page gives the one invalid page, with a sign-in pair now in force.
    public = TestClient(client.app, base_url="https://testserver", follow_redirects=False)
    got = public.get(f"/gmail-link/{token}")
    assert got.status_code == 404
    assert got.text == public.get("/gmail-link/" + "x" * 43).text


def test_restore_of_pre_0021_backup_still_succeeds(fresh_base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_auth_env(monkeypatch)
    with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
        init_test_db(Path(tmp.name))
        conn = sqlite3.connect(tmp.name)
        try:
            # Undo every migration after 0020 so the backup really has the v20 shape
            # (0022 and 0024 add jobs columns, 0025 adds rapidapi_quota, 0026 adds linkedin_company_waits,
            # 0027 adds dead_boards, 0028 adds title_rule_checks and title_rule_decisions, 0029 adds posting_checks,
            # 0030 adds an index on jobs.archived_at, which must go before the column,
            # 0031 adds prep_queue and its trigger on jobs, 0032 adds two more indexes on the archive columns,
            # 0034 adds a column to prep_queue, 0035 adds jobs.other_locations,
            # 0036 adds jobs.posted_at).
            conn.executescript(
                "DROP TABLE gmail_credential_links; "
                "DROP TABLE rapidapi_quota; "
                "DROP TABLE linkedin_company_waits; "
                "DROP TABLE dead_boards; "
                "DROP TABLE title_rule_checks; "
                "DROP TABLE title_rule_decisions; "
                "DROP TRIGGER prep_queue_leave; "
                "DROP TABLE prep_queue; "
                "DROP TABLE posting_checks; "
                "DROP INDEX idx_jobs_next_steps; "
                "DROP INDEX idx_jobs_closed; DROP INDEX idx_jobs_archive_batch; "
                "ALTER TABLE jobs DROP COLUMN archived_at; ALTER TABLE jobs DROP COLUMN archive_batch; "
                "ALTER TABLE jobs DROP COLUMN jd_clean_md; ALTER TABLE jobs DROP COLUMN jd_clean_key; "
                "ALTER TABLE jobs DROP COLUMN other_locations; ALTER TABLE jobs DROP COLUMN posted_at; "
                "UPDATE _meta SET value = '20' WHERE key = 'schema_version';"
            )
            conn.commit()
        finally:
            conn.close()
        old_bytes = Path(tmp.name).read_bytes()
    client = _client(fresh_base)
    r = _post_restore(client, _tarball_with_db(old_bytes, _PAIR_ENV))
    assert r.status_code == 303  # type: ignore[attr-defined]
    conn = sqlite3.connect(str(fresh_base / "data" / "pipeline.db"))
    try:
        assert conn.execute("SELECT COUNT(*) FROM gmail_credential_links").fetchone()[0] == 0
    finally:
        conn.close()


def test_failed_revoke_rolls_the_restore_back(onboarded_base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A revoke that raises must fail closed: the restore reports failure and the old DB is back."""
    from findajob import gmail_credential_links as links

    def boom(*_a: object, **_k: object) -> int:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(links, "revoke_outstanding", boom)
    db_bytes, _token = _db_bytes_with_unused_link()
    before = (onboarded_base / "data" / "pipeline.db").read_bytes()
    client = _client(onboarded_base)
    r = _post_restore(
        client,
        _tarball_with_db(db_bytes, b"OPENROUTER_API_KEY=sk-test\n"),
        data={"confirm_overwrite": "yes"},
    )
    assert r.status_code != 303  # type: ignore[attr-defined]
    assert "Schema migration failed after restore" in r.text  # type: ignore[attr-defined]
    assert (onboarded_base / "data" / "pipeline.db").read_bytes() == before


class TestRestorePauseRedirect:
    @pytest.fixture(autouse=True)
    def _isolated_log(self, tmp_path, monkeypatch):
        from findajob import audit

        monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))

    def _post(self, base: Path) -> str:
        r = _post_restore(_client(base), _make_valid_tarball())
        assert r.status_code == 303  # type: ignore[attr-defined]
        return r.headers["location"]  # type: ignore[attr-defined]

    def test_paused_then_backup_running_redirects_with_resumed(self, fresh_base: Path) -> None:
        (fresh_base / "config").mkdir()
        (fresh_base / "config" / "search_pause.json").write_text('{"paused_since": "2026-12-01T00:00:00+00:00"}')
        assert self._post(fresh_base) == "/next/?done=restore_resumed"

    def test_unchanged_redirects_plain(self, fresh_base: Path) -> None:
        assert self._post(fresh_base) == "/next/"
