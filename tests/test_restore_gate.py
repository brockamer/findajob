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
from findajob.web.restore import RestoreResult, restore_from_tarball, validate_tarball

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


def _upload(client: TestClient, payload: bytes) -> object:
    return client.post(
        "/onboarding/restore/upload",
        data={"setup_token": client.app.state.setup_token},  # type: ignore[attr-defined]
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

        with TestClient(_app(base), follow_redirects=False) as client:
            result: dict[str, int] = {}
            worker = threading.Thread(target=lambda: result.update(status=_upload(client, payload).status_code))  # type: ignore[attr-defined]
            worker.start()
            try:
                assert started.wait(timeout=10), "restore never started"
                before = sorted(p.name for p in (base / "data").iterdir())
                read = client.get("/board/dashboard")
                write = client.post("/settings/gemini", data={"gemini_api_key": "x"})
                health = client.get("/healthz")
                after = sorted(p.name for p in (base / "data").iterdir())
            finally:
                release.set()
                worker.join(timeout=15)

            # Once the restore is over the gate is down again.
            later = client.get("/healthz")
            assert client.app.state.restore_gate.active is False  # type: ignore[attr-defined]

        assert read.status_code == 503
        assert read.headers["retry-after"] == "30"
        assert "restore from backup is in progress" in read.text.lower()
        assert write.status_code == 503
        assert before == after
        assert not (base / "data" / ".env").exists()
        assert health.status_code == 200
        assert later.status_code == 200
        assert result.get("status") == 303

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
        assert "scheduled job or a prep run is running" in r.text  # type: ignore[attr-defined]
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

    @pytest.mark.parametrize(
        "script",
        [
            "triage.py",
            "watchdog.py",
            "notify.py",
            "discover_companies.py",
            "detect_rejections.py",
            "prep_application.py",
            "interview_prep.py",
            "run_speculative_research.py",
        ],
    )
    def test_every_state_touching_entry_script_holds_the_lock(self, script: str) -> None:
        source = (REPO_ROOT / "scripts" / script).read_text()
        main_block = source.split('if __name__ == "__main__":', 1)[1]
        assert main_block.lstrip().splitlines()[1].strip().startswith("with state_job("), script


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

        assert validate_tarball(io.BytesIO(payload)) == (
            "Archive is damaged or incomplete: it has data past a broken entry or after its end."
        )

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


def _drive_upload(app: object, *, content_length: int | None, total_chunks: int = 1000) -> tuple[int, int]:
    """Send a restore upload through the whole ASGI stack and count body reads.

    TestClient reads a streamed body in full before the app sees it, so it
    cannot show where reading stopped.  Returns (status, chunks received).
    """
    import asyncio

    chunks_read = 0

    async def receive() -> dict[str, object]:
        nonlocal chunks_read
        chunks_read += 1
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
