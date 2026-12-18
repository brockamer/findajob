"""The restore gate: other requests, scheduled jobs and oversized or damaged
uploads are kept away from a restore while it swaps the state directories."""

from __future__ import annotations

import fcntl
import gzip
import io
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import restore_lock
from findajob.web.app import create_app
from findajob.web.backup import _should_exclude, stream_backup_tarball
from findajob.web.restore import _DAMAGED, RestoreResult, restore_from_tarball, validate_tarball

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_db_bytes(tmp: Path) -> bytes:
    import sqlite3

    fd, name = tempfile.mkstemp(suffix=".db", dir=tmp)
    os.close(fd)
    path = Path(name)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (id INTEGER)")
    conn.commit()
    conn.close()
    return path.read_bytes()


def _tar_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _valid_entries(tmp: Path) -> dict[str, bytes]:
    return {
        "state/data/pipeline.db": _make_db_bytes(tmp),
        "state/data/.onboarding-complete": b"2026-05-24T00:00:00Z\n",
        "state/config/prefilter_rules.yaml": b"rules: []\n",
    }


@pytest.fixture
def base(tmp_path: Path) -> Path:
    root = tmp_path / "base"
    (root / "data").mkdir(parents=True)
    (root / "companies").mkdir()
    return root


def _app(base: Path):  # type: ignore[no-untyped-def]
    return create_app(companies_root=base / "companies", db_path=base / "data" / "pipeline.db", base_root=base)


def _upload(client: TestClient, payload: bytes, **fields: str) -> object:
    return client.post(
        "/onboarding/restore/upload",
        data={"setup_token": client.app.state.setup_token, **fields},  # type: ignore[attr-defined]
        files={"backup_tarball": ("backup.tar.gz", io.BytesIO(payload), "application/gzip")},
    )


# --- Gate: other web requests during a restore ---------------------------------


class TestGateDuringARestore:
    """One ``with TestClient(app)`` shares one event loop across threads, so a
    request sent while the upload's worker thread is parked really is mid-restore."""

    def test_reads_and_writes_get_503_and_data_is_untouched(
        self, base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from findajob.web.routes import onboarding_restore

        started = threading.Event()
        release = threading.Event()

        def slow_restore(*_a: object, **_k: object) -> RestoreResult:
            started.set()
            release.wait(timeout=10)
            return RestoreResult(success=True)

        monkeypatch.setattr(onboarding_restore, "restore_from_tarball", slow_restore)
        payload = gzip.compress(_tar_bytes(_valid_entries(tmp_path)))
        # Onboarded, so the settings write below reaches its handler and
        # writes data/.env when no restore is running (the control at the end).
        (base / "data" / ".onboarding-complete").write_text("2026-05-24T00:00:00Z\n")

        with TestClient(_app(base), follow_redirects=False) as client:
            result: dict[str, int] = {}
            worker = threading.Thread(
                target=lambda: result.update(
                    status=_upload(client, payload, confirm_overwrite="yes").status_code  # type: ignore[attr-defined]
                )
            )
            worker.start()
            try:
                assert started.wait(timeout=10), "restore never started"
                before = sorted(p.name for p in (base / "data").iterdir())
                read = client.get("/board/dashboard")
                write = client.post("/settings/gemini/", data={"gemini_api_key": "gem-during"})
                health = client.get("/healthz")
                after = sorted(p.name for p in (base / "data").iterdir())
                env_written_mid_restore = (base / "data" / ".env").exists()
            finally:
                release.set()
                worker.join(timeout=15)

            # Once the restore is over the gate is down again, and the same
            # write goes through: the 503 above was the gate, not the route.
            later = client.get("/healthz")
            assert client.app.state.restore_gate.active is False  # type: ignore[attr-defined]
            control = client.post("/settings/gemini/", data={"gemini_api_key": "gem-after"})

        assert read.status_code == 503
        assert read.headers["retry-after"] == "30"
        assert "restore from backup is in progress" in read.text.lower()
        assert write.status_code == 503
        assert before == after
        assert not env_written_mid_restore
        assert health.status_code == 200
        assert later.status_code == 200
        assert result.get("status") == 303
        assert control.status_code == 303
        assert "gem-after" in (base / "data" / ".env").read_text()

    def test_restore_is_refused_while_another_request_is_in_flight(
        self, base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from findajob.web.routes import onboarding_restore

        called: list[bool] = []
        monkeypatch.setattr(onboarding_restore, "restore_from_tarball", lambda *_a, **_k: called.append(True))
        monkeypatch.setattr(onboarding_restore, "_DRAIN_TIMEOUT_SECONDS", 0.2)
        payload = gzip.compress(_tar_bytes(_valid_entries(tmp_path)))

        with TestClient(_app(base), follow_redirects=False) as client:
            gate = client.app.state.restore_gate  # type: ignore[attr-defined]
            gate.inflight += 1  # a request that is still running, e.g. an open stream
            try:
                r = _upload(client, payload)
            finally:
                gate.inflight -= 1
            after = client.get("/healthz")

        assert r.status_code == 409  # type: ignore[attr-defined]
        assert "did not finish in time" in r.text  # type: ignore[attr-defined]
        assert called == []
        assert gate.active is False
        assert after.status_code == 200

    def test_a_held_open_streaming_request_makes_the_restore_wait_then_refuse(
        self, base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import asyncio

        from fastapi.responses import StreamingResponse

        from findajob.web.routes import onboarding_restore

        called: list[bool] = []
        monkeypatch.setattr(onboarding_restore, "restore_from_tarball", lambda *_a, **_k: called.append(True))
        monkeypatch.setattr(onboarding_restore, "_DRAIN_TIMEOUT_SECONDS", 0.3)
        payload = gzip.compress(_tar_bytes(_valid_entries(tmp_path)))
        release = threading.Event()
        streaming = threading.Event()

        app = _app(base)

        @app.get("/test-stream")
        def held_open() -> StreamingResponse:
            async def body():  # type: ignore[no-untyped-def]
                yield b"first"
                streaming.set()
                while not release.is_set():
                    await asyncio.sleep(0.02)
                yield b"last"

            return StreamingResponse(body())

        with TestClient(app, follow_redirects=False) as client:
            got: dict[str, bytes] = {}
            reader = threading.Thread(target=lambda: got.update(body=client.get("/test-stream").content))
            reader.start()
            try:
                assert streaming.wait(timeout=10)
                assert app.state.restore_gate.inflight == 1
                r = _upload(client, payload)
            finally:
                release.set()
                reader.join(timeout=10)
            after = client.get("/healthz")

        assert r.status_code == 409  # type: ignore[attr-defined]
        assert "did not finish in time" in r.text  # type: ignore[attr-defined]
        assert called == []
        assert got["body"] == b"firstlast"  # the stream was not cut off
        assert after.status_code == 200
        assert app.state.restore_gate.inflight == 0

    def test_the_in_flight_count_returns_to_zero_after_a_route_raises(self, base: Path) -> None:
        app = _app(base)

        @app.get("/test-raise")
        def boom() -> None:
            raise RuntimeError("boom")

        with TestClient(app, raise_server_exceptions=False) as client:
            r = client.get("/test-raise")
        assert r.status_code == 500
        assert app.state.restore_gate.inflight == 0
        assert app.state.restore_gate.active is False

    def test_restore_is_refused_while_a_job_holds_the_state_lock(
        self, base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from findajob.web.routes import onboarding_restore

        called: list[bool] = []
        monkeypatch.setattr(onboarding_restore, "restore_from_tarball", lambda *_a, **_k: called.append(True))
        payload = gzip.compress(_tar_bytes(_valid_entries(tmp_path)))

        with restore_lock._locked(base, fcntl.LOCK_SH):  # a running job
            with TestClient(_app(base), follow_redirects=False) as client:
                r = _upload(client, payload)

        assert r.status_code == 409  # type: ignore[attr-defined]
        assert "a prep run or a score update is running" in r.text  # type: ignore[attr-defined]
        assert called == []


# --- Jobs: the shared side of the state lock ---------------------------------------


class TestStateJob:
    def test_a_job_runs_when_no_restore_holds_the_lock(self, base: Path) -> None:
        ran = []
        with restore_lock.state_job("demo", base):
            ran.append(True)
        assert ran == [True]

    def test_a_job_is_skipped_with_exit_0_during_a_restore(
        self, base: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        ran = []
        with restore_lock.restoring(base):
            with pytest.raises(SystemExit) as exc:
                with restore_lock.state_job("demo", base):
                    ran.append(True)
        assert exc.value.code == 0
        assert ran == []
        assert "demo: skipped, a restore from backup is in progress" in capsys.readouterr().out

    def test_jobs_share_the_lock(self, base: Path) -> None:
        with restore_lock.state_job("one", base), restore_lock.state_job("two", base):
            with pytest.raises(restore_lock.StateBusy), restore_lock.restoring(base):
                pass

    def test_the_lock_file_is_owner_only(self, base: Path) -> None:
        old = os.umask(0o022)
        try:
            with restore_lock.state_job("demo", base):
                pass
        finally:
            os.umask(old)
        mode = restore_lock.lock_path(base).stat().st_mode & 0o777
        assert mode == 0o600

    def test_an_existing_lock_file_is_made_owner_only(self, base: Path) -> None:
        lock = restore_lock.lock_path(base)
        lock.write_text("")
        lock.chmod(0o666)
        with restore_lock.state_job("demo", base):
            pass
        assert lock.stat().st_mode & 0o777 == 0o600

    def test_a_symlinked_lock_file_is_refused_and_its_target_untouched(self, base: Path, tmp_path: Path) -> None:
        target = tmp_path / "elsewhere.txt"
        target.write_text("keep")
        target.chmod(0o644)
        restore_lock.lock_path(base).symlink_to(target)
        with pytest.raises(OSError):
            with restore_lock.restoring(base):
                pass
        assert target.read_text() == "keep"
        assert target.stat().st_mode & 0o777 == 0o644

    def test_a_dangling_symlink_is_refused_and_nothing_is_created_through_it(self, base: Path, tmp_path: Path) -> None:
        absent = tmp_path / "absent.txt"
        restore_lock.lock_path(base).symlink_to(absent)
        with pytest.raises(OSError, match="not a plain lock file"):
            with restore_lock.restoring(base):
                pass
        assert not absent.exists()

    def test_root_hands_a_file_it_created_to_the_owner_of_data(
        self, base: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        chowned: list[tuple[int, int]] = []
        monkeypatch.setattr(restore_lock.os, "geteuid", lambda: 0)
        monkeypatch.setattr(restore_lock.os, "fchown", lambda _fd, uid, gid: chowned.append((uid, gid)))
        with restore_lock.state_job("demo", base):
            pass
        data = (base / "data").stat()
        assert chowned == [(data.st_uid, data.st_gid)]

    def test_root_never_chowns_an_existing_lock_file(self, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        restore_lock.lock_path(base).write_text("")
        chowned: list[tuple[int, int]] = []
        monkeypatch.setattr(restore_lock.os, "geteuid", lambda: 0)
        monkeypatch.setattr(restore_lock.os, "fchown", lambda _fd, uid, gid: chowned.append((uid, gid)))
        with restore_lock.state_job("demo", base):
            pass
        assert chowned == []

    def test_a_hard_linked_lock_file_is_refused(self, base: Path, tmp_path: Path) -> None:
        other = base / "data" / "other.txt"
        other.write_text("")
        os.link(other, restore_lock.lock_path(base))
        with pytest.raises(OSError, match="not a plain lock file"):
            with restore_lock.restoring(base):
                pass

    def test_a_restore_that_dies_leaves_no_lock_behind(self, base: Path) -> None:
        # A child takes the restore lock and exits without releasing it.
        code = (
            "import os, sys; from pathlib import Path; from findajob import restore_lock; "
            "cm = restore_lock.restoring(Path(sys.argv[1])); cm.__enter__(); os._exit(0)"
        )
        subprocess.run([sys.executable, "-c", code, str(base)], check=True, env=_child_env())
        ran = []
        with restore_lock.state_job("after", base):
            ran.append(True)
        assert ran == [True]

    def test_the_scheduled_watchdog_skips_during_a_restore(self, base: Path) -> None:
        with restore_lock.restoring(base):
            proc = subprocess.run(
                [sys.executable, str(REPO_ROOT / "scripts" / "watchdog.py")],
                env={**_child_env(), "JSP_BASE": str(base)},
                capture_output=True,
                text=True,
                timeout=60,
            )
        assert proc.returncode == 0, proc.stderr
        assert "watchdog: skipped, a restore from backup is in progress" in proc.stdout
        assert not (base / "data" / "pipeline.db").exists()
        assert not (base / "logs").exists()

    def test_every_entry_script_holds_the_lock_or_is_listed_as_exempt(self) -> None:
        """Inventory: a new script in scripts/ fails here until it is wrapped
        in state_job() or added to _NOT_WRAPPED with the reason."""
        unclassified = []
        for path in sorted((REPO_ROOT / "scripts").glob("*.py")):
            wrapped = _main_block_is_wrapped(path)
            if wrapped and path.name in _NOT_WRAPPED:
                unclassified.append(f"{path.name}: wrapped, so remove it from _NOT_WRAPPED")
            elif not wrapped and path.name not in _NOT_WRAPPED:
                unclassified.append(f"{path.name}: wrap its __main__ block in state_job() or list it")
        assert unclassified == []
        for name in _LAUNCHED_BY_SCHEDULER_OR_WEB:
            assert _main_block_is_wrapped(REPO_ROOT / "scripts" / name), name


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    return env


# --- The lock file through a restore and a backup -----------------------------------


def test_the_lock_file_stays_in_data_through_a_restore(base: Path, tmp_path: Path) -> None:
    (base / "data" / "pipeline.db").write_bytes(_make_db_bytes(tmp_path))
    with restore_lock.restoring(base):
        lock_inode = restore_lock.lock_path(base).stat().st_ino
        payload = gzip.compress(_tar_bytes(_valid_entries(tmp_path)))
        result = restore_from_tarball(io.BytesIO(payload), base)
    assert result.success, result.error
    assert restore_lock.lock_path(base).stat().st_ino == lock_inode
    assert not list((base / "data").glob(".restore-rollback-*"))


def test_a_backup_leaves_the_lock_file_out() -> None:
    assert _should_exclude("data/.restore-lock")


# --- Upload bounds -----------------------------------------------------------------


class TestUploadBounds:
    def test_a_declared_oversized_upload_is_refused_before_any_body_is_read(self, base: Path) -> None:
        app = _app(base)
        app.state.restore_gate.max_body_bytes = 10_000
        status, chunks_read = _drive_upload(app, content_length=20_000)
        assert status == 413
        assert chunks_read == 0

    def test_a_chunked_oversized_upload_is_cut_off_while_it_is_received(self, base: Path) -> None:
        app = _app(base)
        app.state.restore_gate.max_body_bytes = 10_000
        status, chunks_read = _drive_upload(app, content_length=None)
        assert status == 413
        # Reading stopped just past the limit (10 chunks of 1 KiB), not at the end.
        assert chunks_read <= 12
        assert app.state.restore_gate.upload_busy is False
        assert app.state.restore_gate.inflight == 0

    def test_a_stalled_upload_is_cut_off_and_frees_the_slot(self, base: Path) -> None:
        app = _app(base)
        app.state.restore_gate.upload_idle_seconds = 0.2
        status, chunks_read = _drive_upload(app, content_length=None, stall_after=3)
        assert status == 408
        assert chunks_read == 4  # three chunks, then the receive that stalled
        assert app.state.restore_gate.upload_busy is False
        assert app.state.restore_gate.inflight == 0

    def test_a_too_slow_upload_is_cut_off(self, base: Path) -> None:
        app = _app(base)
        app.state.restore_gate.upload_rate_grace_seconds = 0.0
        app.state.restore_gate.upload_min_bytes_per_second = 10**12
        status, chunks_read = _drive_upload(app, content_length=None)
        assert status == 408
        assert chunks_read <= 3

    def test_a_second_upload_is_refused_while_one_is_received(self, base: Path, tmp_path: Path) -> None:
        payload = gzip.compress(_tar_bytes(_valid_entries(tmp_path)))
        with TestClient(_app(base), follow_redirects=False) as client:
            gate = client.app.state.restore_gate  # type: ignore[attr-defined]
            gate.upload_busy = True
            try:
                r = _upload(client, payload)
            finally:
                gate.upload_busy = False
        assert r.status_code == 409  # type: ignore[attr-defined]
        assert "already in progress" in r.text  # type: ignore[attr-defined]

    def test_an_anonymous_oversized_upload_meets_the_auth_gate_first(self, base: Path) -> None:
        with TestClient(_app(base), follow_redirects=False) as client:
            client.app.state.auth_user = "operator"  # type: ignore[attr-defined]
            client.app.state.auth_pass = "secret"  # type: ignore[attr-defined]
            client.app.state.restore_gate.max_body_bytes = 10_000  # type: ignore[attr-defined]
            r = _upload(client, b"x" * 20_000)
        assert r.status_code == 401  # type: ignore[attr-defined]


# --- Damaged archives ----------------------------------------------------------------


class TestDamagedArchives:
    def test_a_broken_header_mid_archive_is_refused(self, tmp_path: Path) -> None:
        entries = _valid_entries(tmp_path)
        entries["state/companies/acme/notes.md"] = b"notes\n" * 100
        entries["state/candidate_context/profile.md"] = b"profile\n" * 100
        raw = bytearray(_tar_bytes(entries))
        # Find the header of the fourth member and break its checksum field.
        with tarfile.open(fileobj=io.BytesIO(bytes(raw)), mode="r:") as tar:
            offset = tar.getmembers()[3].offset
        raw[offset + 148 : offset + 156] = b"garbage!"
        # Re-gzipped, so the gzip CRC is valid: only the tar layer is damaged.
        payload = gzip.compress(bytes(raw))
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar:
            assert len(tar.getmembers()) == 3  # tarfile reads it as a shorter archive

        assert validate_tarball(io.BytesIO(payload)) == _DAMAGED

    def test_data_after_the_end_of_the_archive_is_refused(self, tmp_path: Path) -> None:
        payload = gzip.compress(_tar_bytes(_valid_entries(tmp_path)) + b"trailing junk")
        assert validate_tarball(io.BytesIO(payload)) is not None

    def test_a_bad_gzip_crc_is_refused(self, tmp_path: Path) -> None:
        payload = bytearray(gzip.compress(_tar_bytes(_valid_entries(tmp_path))))
        payload[-8] ^= 0xFF  # the CRC32 in the gzip trailer
        assert validate_tarball(io.BytesIO(bytes(payload))) == "Not a valid gzipped tar archive."

    def test_a_truncated_upload_is_refused(self, tmp_path: Path) -> None:
        payload = gzip.compress(_tar_bytes(_valid_entries(tmp_path)))
        assert validate_tarball(io.BytesIO(payload[: len(payload) - 20])) is not None

    def test_an_archive_cut_off_between_two_entries_is_refused(self, tmp_path: Path) -> None:
        entries = _valid_entries(tmp_path)
        entries["state/companies/acme/notes.md"] = b"notes\n" * 100
        raw = _tar_bytes(entries)
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
            cut = tar.getmembers()[3].offset
        # A clean gzip around a tar that stops at an entry boundary: tarfile
        # reports a clean end, and the required files are all there.
        payload = gzip.compress(raw[:cut])
        assert validate_tarball(io.BytesIO(payload)) == _DAMAGED

    def test_a_backup_whose_writer_failed_partway_is_refused(self, tmp_path: Path) -> None:
        """The real backup writer, stopped by an unreadable file, emits a valid
        gzip with no end-of-archive marker before it raises."""
        import sqlite3

        if os.geteuid() == 0:
            pytest.skip("root reads the unreadable file")
        root = tmp_path / "src"
        (root / "data").mkdir(parents=True)
        db = root / "data" / "pipeline.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE t (id INTEGER)")
        conn.commit()
        conn.close()
        (root / "data" / ".onboarding-complete").write_text("2026-05-24T00:00:00Z\n")
        (root / "companies" / "acme").mkdir(parents=True)
        blocked = root / "companies" / "acme" / "z-unreadable.md"
        blocked.write_text("x")
        blocked.chmod(0)
        chunks: list[bytes] = []
        try:
            with pytest.raises(PermissionError):
                for chunk in stream_backup_tarball(root, db):
                    chunks.append(chunk)
        finally:
            blocked.chmod(0o644)
        partial = b"".join(chunks)
        assert gzip.decompress(partial)  # the partial download is a valid gzip
        assert validate_tarball(io.BytesIO(partial)) == _DAMAGED

    def test_a_real_backup_still_validates(self, tmp_path: Path) -> None:
        import sqlite3

        root = tmp_path / "src"
        (root / "data").mkdir(parents=True)
        db = root / "data" / "pipeline.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE t (id INTEGER)")
        conn.commit()
        conn.close()
        (root / "data" / ".onboarding-complete").write_text("2026-05-24T00:00:00Z\n")
        (root / "config").mkdir()
        (root / "config" / "prefilter_rules.yaml").write_text("rules: []\n")
        raw = b"".join(stream_backup_tarball(root, db))
        assert validate_tarball(io.BytesIO(raw)) is None


def _drive_upload(
    app: object, *, content_length: int | None, total_chunks: int = 1000, stall_after: int | None = None
) -> tuple[int, int]:
    """Send a restore upload through the whole ASGI stack and count body reads.

    TestClient reads a streamed body in full before the app sees it, so it
    cannot show where reading stopped.  Returns (status, chunks received).
    """
    import asyncio

    chunks_read = 0

    async def receive() -> dict[str, object]:
        nonlocal chunks_read
        chunks_read += 1
        if stall_after is not None and chunks_read > stall_after:
            await asyncio.sleep(3600)  # the client stops sending
        if chunks_read == 1:
            # A well-formed multipart file part whose data then runs on.
            body = (
                b"--zzz\r\n"
                b'Content-Disposition: form-data; name="backup_tarball"; filename="b.tar.gz"\r\n'
                b"Content-Type: application/gzip\r\n\r\n"
            )
        else:
            body = b"y" * 1024
        return {"type": "http.request", "body": body, "more_body": chunks_read < total_chunks}

    sent: list[dict[str, object]] = []

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    headers = [(b"host", b"testserver"), (b"content-type", b"multipart/form-data; boundary=zzz")]
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/onboarding/restore/upload",
        "raw_path": b"/onboarding/restore/upload",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 1234),
        "server": ("testserver", 80),
    }
    asyncio.run(app(scope, receive, send))  # type: ignore[operator]
    start = next(m for m in sent if m["type"] == "http.response.start")
    return int(start["status"]), chunks_read  # type: ignore[call-overload]


# Scripts the scheduler or the web app launches: these must hold the lock.
_LAUNCHED_BY_SCHEDULER_OR_WEB = (
    "triage.py",
    "watchdog.py",
    "notify.py",
    "discover_companies.py",
    "detect_rejections.py",
    "prep_application.py",
    "interview_prep.py",
    "run_speculative_research.py",
)
# Scripts that are not wrapped, and why.
_NOT_WRAPPED = {
    # Container start, before the web app and the scheduler run.
    "init_db.py": "entrypoint, before any restore can run",
    "render_crontab.py": "entrypoint; writes the image-internal crontab only",
    "resolve_timezone.py": "entrypoint; reads config",
    "seed_runtime_config.py": "entrypoint, before any restore can run",
    # Run only as children of a wrapped parent, which holds the lock.
    "find_contacts.py": "child of prep_application.py",
    "analyze_feedback.py": "shim; run inside notify.py feedback-review",
    "critique_review.py": "manual CLI; /tools/ renders its output within a request",
    # Manual maintenance commands an operator runs by hand.
    "read_env_value.py": "manual troubleshooting command; reads one .env value",
    "manual_prep.py": "manual command",
    "rescore_all.py": "manual command",
    "backfill_company_tier.py": "manual one-off",
    "backfill_jd.py": "manual one-off",
    "backfill_linkedin_titles.py": "manual one-off",
    "backfill_scored_by.py": "manual one-off",
    "cleanup_reject_reasons.py": "manual one-off",
    "rename_folders.py": "manual one-off",
    "eval_learning_loop.py": "manual command; made-up data in its own scratch folder",
}


def _main_block_is_wrapped(path: Path) -> bool:
    """True when the script's ``if __name__ == "__main__":`` body is one
    ``with state_job(...):`` statement."""
    import ast

    tree = ast.parse(path.read_text())
    for node in tree.body:
        if (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name)
            and node.test.left.id == "__name__"
        ):
            if len(node.body) != 1 or not isinstance(node.body[0], ast.With):
                return False
            item = node.body[0].items[0].context_expr
            return isinstance(item, ast.Call) and isinstance(item.func, ast.Name) and item.func.id == "state_job"
    return False
