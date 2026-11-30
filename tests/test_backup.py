"""Tests for the backup module (#841)."""

from __future__ import annotations

import io
import sqlite3
import tarfile
from pathlib import Path

import pytest

from findajob.env_file import SECRET_STATE_FILES
from findajob.web.backup import _should_exclude, stream_backup_tarball


@pytest.fixture
def state_tree(tmp_path: Path) -> tuple[Path, Path]:
    """Build a minimal state directory tree and return (base, db_path)."""
    base = tmp_path / "state_root"
    data = base / "data"
    data.mkdir(parents=True)

    db_path = data / "pipeline.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE test_table (id INTEGER PRIMARY KEY, val TEXT)")
    conn.execute("INSERT INTO test_table VALUES (1, 'hello')")
    conn.commit()
    conn.close()

    (data / ".env").write_text("OPENROUTER_API_KEY=sk-test\n")
    (data / ".onboarding-complete").write_text("2026-05-24T00:00:00Z\n")

    config = base / "config"
    config.mkdir()
    (config / "prefilter_rules.yaml").write_text("rules: []\n")
    (config / "gmail.json").write_text('{"app_password": "gmail-secret"}\n')
    (config / "gsheets_creds.json").write_text('{"private_key": "legacy-secret"}\n')
    (config / "gmail_token.json").write_text('{"token": "legacy-token-secret"}\n')
    (config / "ntfy_topic.txt").write_text("legacy-topic-secret\n")
    (data / ".env.abc123.tmp").write_text("OPENROUTER_API_KEY=sk-crashed-write\n")

    cc = base / "candidate_context"
    cc.mkdir()
    (cc / "profile.md").write_text("# Profile\n")

    companies = base / "companies"
    companies.mkdir()
    applied = companies / "_applied"
    applied.mkdir()
    (applied / "SomeCorp_Eng_2026-01-01_120000").mkdir()

    stale = companies / ".stale"
    stale.mkdir()
    (stale / "old_dup").write_text("stale")

    logs = base / "logs"
    logs.mkdir()
    (logs / "pipeline.jsonl").write_text('{"event": "test"}\n')

    (data / "pipeline.db-wal").write_text("wal data")
    (data / "pipeline.db-shm").write_text("shm data")
    (data / "something.bak").write_text("backup")

    return base, db_path


class TestShouldExclude:
    def test_excludes_stale_dir(self) -> None:
        assert _should_exclude("companies/.stale") is True

    def test_excludes_wal(self) -> None:
        assert _should_exclude("data/pipeline.db-wal") is True

    def test_excludes_shm(self) -> None:
        assert _should_exclude("data/pipeline.db-shm") is True

    def test_excludes_bak(self) -> None:
        assert _should_exclude("data/something.bak") is True

    def test_excludes_restore_work_dirs(self) -> None:
        """A restore's rollback dir holds copies of the secret files."""
        assert _should_exclude("data/.restore-rollback-20260101T000000Z/data/.env") is True
        assert _should_exclude("data/.restore-staging-20260101T000000Z/config/gmail.json") is True

    def test_allows_normal_files(self) -> None:
        assert _should_exclude("data/.env") is False
        assert _should_exclude("config/prefilter_rules.yaml") is False


class TestStreamBackupTarball:
    def test_produces_valid_tarball(self, state_tree: tuple[Path, Path]) -> None:
        base, db_path = state_tree
        chunks = list(stream_backup_tarball(base, db_path))
        raw = b"".join(chunks)
        assert len(raw) > 0

        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
            names = tar.getnames()
            assert "state/data/pipeline.db" in names
            assert "state/data/.onboarding-complete" in names
            assert "state/config/prefilter_rules.yaml" in names
            assert "state/candidate_context/profile.md" in names
            assert "state/logs/pipeline.jsonl" in names

    def test_excludes_transient_files(self, state_tree: tuple[Path, Path]) -> None:
        base, db_path = state_tree
        raw = b"".join(stream_backup_tarball(base, db_path))

        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
            names = tar.getnames()
            assert not any("pipeline.db-wal" in n for n in names)
            assert not any("pipeline.db-shm" in n for n in names)
            assert not any(".stale" in n for n in names)
            assert not any(".bak" in n for n in names)

    def test_leaves_out_the_connect_sign_in_record(self, state_tree: tuple[Path, Path]) -> None:
        """The short-lived Connect OpenRouter record holds a PKCE verifier."""
        base, db_path = state_tree
        (base / "data" / "openrouter_connect.json").write_text('{"s": {"verifier": "pkce-verifier-secret"}}')
        raw = b"".join(stream_backup_tarball(base, db_path))

        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
            names = tar.getnames()
            contents = b"".join(f.read() for m in tar.getmembers() if m.isfile() and (f := tar.extractfile(m)))
        assert not any("openrouter_connect" in n for n in names)
        assert b"pkce-verifier-secret" not in contents
        assert "data/openrouter_connect.json" not in SECRET_STATE_FILES

    def test_leaves_out_secret_files(self, state_tree: tuple[Path, Path]) -> None:
        """Anyone who can sign in can download a backup, so it must carry no credentials."""
        base, db_path = state_tree
        raw = b"".join(stream_backup_tarball(base, db_path))

        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
            names = tar.getnames()
            for secret_rel in SECRET_STATE_FILES:
                assert f"state/{secret_rel}" not in names
            contents = b"".join(f.read() for m in tar.getmembers() if m.isfile() and (f := tar.extractfile(m)))
        for secret in (
            b"sk-test",
            b"gmail-secret",
            b"legacy-secret",
            b"legacy-token-secret",
            b"legacy-topic-secret",
            b"sk-crashed-write",
        ):
            assert secret not in contents

    def test_db_carries_no_onboarding_keys(self, tmp_path: Path) -> None:
        """A DB from an older version holds API keys in onboarding_sessions; the backup's DB must not."""
        from tests.conftest import init_test_db, seed_stored_keys

        base = tmp_path / "base"
        (base / "data").mkdir(parents=True)
        db_path = base / "data" / "pipeline.db"
        init_test_db(db_path)
        seed_stored_keys(
            db_path,
            openrouter="sk-or-v1-DB-OPENROUTER-SECRET",
            rapidapi="DB-RAPIDAPI-SECRET",
            gemini="DB-GEMINI-SECRET",
        )

        raw = b"".join(stream_backup_tarball(base, db_path))
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
            f = tar.extractfile("state/data/pipeline.db")
            assert f is not None
            db_bytes = f.read()

        # Raw bytes, not just the columns: a plain UPDATE can leave the old values in free pages.
        for secret in (b"DB-OPENROUTER-SECRET", b"DB-RAPIDAPI-SECRET", b"DB-GEMINI-SECRET"):
            assert secret not in db_bytes
        restored = tmp_path / "restored.db"
        restored.write_bytes(db_bytes)
        c = sqlite3.connect(restored)
        rows = c.execute(
            "SELECT user_openrouter_key, user_rapidapi_key, user_gemini_api_key FROM onboarding_sessions"
        ).fetchall()
        c.close()
        assert rows == [(None, None, None)]
        # The live DB is untouched.
        c = sqlite3.connect(db_path)
        assert c.execute("SELECT user_openrouter_key FROM onboarding_sessions").fetchone() == (
            "sk-or-v1-DB-OPENROUTER-SECRET",
        )
        c.close()

    def test_db_is_consistent_backup(self, state_tree: tuple[Path, Path]) -> None:
        base, db_path = state_tree
        raw = b"".join(stream_backup_tarball(base, db_path))

        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
            db_member = tar.getmember("state/data/pipeline.db")
            f = tar.extractfile(db_member)
            assert f is not None
            db_bytes = f.read()

        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
            Path(tmp.name).write_bytes(db_bytes)
            conn = sqlite3.connect(tmp.name)
            rows = conn.execute("SELECT val FROM test_table WHERE id=1").fetchone()
            conn.close()
            assert rows == ("hello",)

    def test_tarball_top_level_is_state(self, state_tree: tuple[Path, Path]) -> None:
        base, db_path = state_tree
        raw = b"".join(stream_backup_tarball(base, db_path))

        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
            for name in tar.getnames():
                assert name.startswith("state/") or name == "state", f"Entry {name!r} does not have state/ prefix"
