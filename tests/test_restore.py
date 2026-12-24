"""Tests for the restore module (#841)."""

from __future__ import annotations

import io
import stat
import tarfile
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from findajob.web.restore import MAX_UPLOAD_BYTES, restore_from_tarball, validate_tarball
from tests.conftest import init_test_db


def _make_real_db_bytes() -> bytes:
    """Create a real SQLite DB with the production schema applied."""
    with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
        init_test_db(Path(tmp.name))
        return Path(tmp.name).read_bytes()


def _make_tarball(**overrides: bytes | None) -> bytes:
    """Build a minimal valid backup tarball. Override or omit entries via kwargs."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        entries: dict[str, bytes] = {
            "state/data/pipeline.db": _make_real_db_bytes(),
            "state/data/.onboarding-complete": b"2026-05-24T00:00:00Z\n",
            "state/data/.env": b"OPENROUTER_API_KEY=sk-test\n",
            "state/config/prefilter_rules.yaml": b"rules: []\n",
        }
        entries.update({k: v for k, v in overrides.items() if v is not None})
        for k, v in overrides.items():
            if v is None and k in entries:
                del entries[k]

        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class TestValidateTarball:
    def test_valid_tarball(self) -> None:
        assert validate_tarball(io.BytesIO(_make_tarball())) is None

    def test_rejects_non_gzip(self) -> None:
        err = validate_tarball(io.BytesIO(b"not a tarball"))
        assert err is not None
        assert "valid" in err.lower()

    def test_rejects_missing_db(self) -> None:
        raw = _make_tarball(**{"state/data/pipeline.db": None})
        err = validate_tarball(io.BytesIO(raw))
        assert err is not None
        assert "pipeline.db" in err

    def test_rejects_missing_sentinel(self) -> None:
        raw = _make_tarball(**{"state/data/.onboarding-complete": None})
        err = validate_tarball(io.BytesIO(raw))
        assert err is not None
        assert ".onboarding-complete" in err

    def test_rejects_no_state_prefix(self) -> None:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            data = b"hello"
            info = tarfile.TarInfo(name="data/pipeline.db")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        err = validate_tarball(io.BytesIO(buf.getvalue()))
        assert err is not None
        assert "state/" in err

    def test_rejects_oversized(self, tmp_path: Path) -> None:
        # A sparse file: the size check reads the length, not the bytes.
        big = tmp_path / "big.tar.gz"
        with big.open("wb") as fh:
            fh.seek(MAX_UPLOAD_BYTES)
            fh.write(b"x")
        with big.open("rb") as fh:
            err = validate_tarball(fh)
        assert err is not None
        assert "large" in err.lower()


class TestRestoreFromTarball:
    def test_happy_path(self, tmp_path: Path) -> None:
        base = tmp_path / "base"
        base.mkdir()
        (base / "data").mkdir()

        raw = _make_tarball()
        result = restore_from_tarball(io.BytesIO(raw), base)

        assert result.success is True
        assert (base / "data" / "pipeline.db").exists()
        assert (base / "data" / ".onboarding-complete").exists()
        assert (base / "data" / ".env").exists()
        assert (base / "config" / "prefilter_rules.yaml").exists()

    def test_env_permissions_fixed(self, tmp_path: Path) -> None:
        base = tmp_path / "base"
        base.mkdir()

        raw = _make_tarball()
        result = restore_from_tarball(io.BytesIO(raw), base)
        assert result.success is True

        env_path = base / "data" / ".env"
        mode = env_path.stat().st_mode
        assert mode & stat.S_IRUSR
        assert mode & stat.S_IWUSR
        assert not (mode & stat.S_IRGRP)
        assert not (mode & stat.S_IROTH)

    def test_secret_files_are_owner_only_while_staged(self, tmp_path: Path) -> None:
        """Secrets must be 0600 from extraction on, not only after the final chmod."""
        import os
        import shutil
        from unittest.mock import patch

        base = tmp_path / "base"
        base.mkdir()
        seen: dict[str, int] = {}
        real_move = shutil.move

        def spy(src: str, dst: str) -> object:
            if Path(src).name in (".env", "gmail.json"):
                seen[Path(src).name] = stat.S_IMODE(os.stat(src).st_mode)
            return real_move(src, dst)

        raw = _make_tarball(**{"state/config/gmail.json": b'{"app_password": "x"}'})
        old = os.umask(0o022)
        try:
            with patch("findajob.web.restore.shutil.move", side_effect=spy):
                result = restore_from_tarball(io.BytesIO(raw), base)
        finally:
            os.umask(old)
        assert result.success is True
        assert seen == {".env": 0o600, "gmail.json": 0o600}

    def test_replaces_existing_state(self, tmp_path: Path) -> None:
        base = tmp_path / "base"
        data = base / "data"
        data.mkdir(parents=True)
        (data / "old_file.txt").write_text("old content")

        raw = _make_tarball()
        result = restore_from_tarball(io.BytesIO(raw), base)
        assert result.success is True
        assert not (data / "old_file.txt").exists()
        assert (data / "pipeline.db").exists()

    def test_keeps_existing_secrets_when_tarball_has_none(self, tmp_path: Path) -> None:
        """Backups carry no secrets, and restore replaces data/ and config/ wholesale.

        Without the carry-forward, restoring onto a running instance deletes its
        data/.env -- the API keys and the Basic Auth pair written by onboarding --
        and Basic Auth is off after the next restart.
        """
        base = tmp_path / "base"
        (base / "data").mkdir(parents=True)
        (base / "config").mkdir()
        env = b"OPENROUTER_API_KEY=sk-live\nFINDAJOB_AUTH_USER=u\nFINDAJOB_AUTH_PASS=p\n"
        (base / "data" / ".env").write_bytes(env)
        (base / "config" / "gmail.json").write_bytes(b'{"app_password": "live"}')

        raw = _make_tarball(**{"state/data/.env": None})
        result = restore_from_tarball(io.BytesIO(raw), base)

        assert result.success is True
        assert (base / "data" / ".env").read_bytes() == env
        assert (base / "config" / "gmail.json").read_bytes() == b'{"app_password": "live"}'
        assert (base / "config" / "prefilter_rules.yaml").exists()
        for kept in (base / "data" / ".env", base / "config" / "gmail.json"):
            assert stat.S_IMODE(kept.stat().st_mode) == 0o600
        assert [p.name for p in (base / "data").iterdir() if p.name.startswith(".restore-")] == []

    def test_secrets_in_an_older_backup_still_restore(self, tmp_path: Path) -> None:
        """Backups made before secrets were left out still carry data/.env; it wins."""
        base = tmp_path / "base"
        (base / "data").mkdir(parents=True)
        (base / "data" / ".env").write_bytes(b"OPENROUTER_API_KEY=sk-live\n")

        result = restore_from_tarball(io.BytesIO(_make_tarball()), base)

        assert result.success is True
        assert (base / "data" / ".env").read_bytes() == b"OPENROUTER_API_KEY=sk-test\n"

    def test_onboarding_keys_in_an_older_backup_are_cleared(self, tmp_path: Path) -> None:
        """An older backup's DB holds the source's API keys in onboarding_sessions.

        Left in place, the target's onboarding would offer them as already
        collected and write them into the target's data/.env.
        """
        import sqlite3

        from tests.conftest import seed_stored_keys

        with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
            init_test_db(Path(tmp.name))
            seed_stored_keys(Path(tmp.name), openrouter="sk-or-v1-SOURCE", rapidapi="SOURCE-RAPID")
            db_bytes = Path(tmp.name).read_bytes()

        base = tmp_path / "base"
        base.mkdir()
        result = restore_from_tarball(io.BytesIO(_make_tarball(**{"state/data/pipeline.db": db_bytes})), base)

        assert result.success is True
        c = sqlite3.connect(base / "data" / "pipeline.db")
        rows = c.execute(
            "SELECT user_openrouter_key, user_rapidapi_key, user_gemini_api_key FROM onboarding_sessions"
        ).fetchall()
        c.close()
        assert rows == [(None, None, None)]

    def test_a_backups_prep_queue_is_emptied(self, tmp_path: Path) -> None:
        """An old backup must not start paid work: held rows and rows in line both go (#1523)."""
        import sqlite3

        with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
            init_test_db(Path(tmp.name))
            c = sqlite3.connect(tmp.name)
            c.execute("INSERT INTO prep_queue (job_id, action) VALUES ('a', 'research')")
            c.execute("INSERT INTO prep_queue (job_id, action, hold_reason) VALUES ('b', 'redo', 'budget')")
            c.commit()
            c.close()
            db_bytes = Path(tmp.name).read_bytes()

        base = tmp_path / "base"
        base.mkdir()
        result = restore_from_tarball(io.BytesIO(_make_tarball(**{"state/data/pipeline.db": db_bytes})), base)

        assert result.success is True
        c = sqlite3.connect(base / "data" / "pipeline.db")
        count = c.execute("SELECT COUNT(*) FROM prep_queue").fetchone()[0]
        c.close()
        assert count == 0

    def test_tarball_without_config_leaves_target_config_alone(self, tmp_path: Path) -> None:
        base = tmp_path / "base"
        (base / "config").mkdir(parents=True)
        (base / "config" / "gmail.json").write_bytes(b'{"app_password": "live"}')
        (base / "config" / "prefilter_rules.yaml").write_bytes(b"rules: [live]\n")

        raw = _make_tarball(**{"state/data/.env": None, "state/config/prefilter_rules.yaml": None})
        result = restore_from_tarball(io.BytesIO(raw), base)

        assert result.success is True
        assert (base / "config" / "gmail.json").read_bytes() == b'{"app_password": "live"}'
        assert (base / "config" / "prefilter_rules.yaml").read_bytes() == b"rules: [live]\n"

    def test_rejects_path_traversal(self, tmp_path: Path) -> None:
        base = tmp_path / "base"
        base.mkdir()

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, data in [
                ("state/data/pipeline.db", b"db"),
                ("state/data/.onboarding-complete", b"ts\n"),
                ("state/../../../etc/passwd", b"pwned"),
            ]:
                info = tarfile.TarInfo(name=name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))

        result = restore_from_tarball(io.BytesIO(buf.getvalue()), base)
        assert result.success is False
        assert "unsafe" in (result.error or "").lower()

    def test_rejects_symlink_relative_escape(self, tmp_path: Path) -> None:
        base = tmp_path / "base"
        base.mkdir()

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, data in [
                ("state/data/pipeline.db", _make_real_db_bytes()),
                ("state/data/.onboarding-complete", b"ts\n"),
            ]:
                info = tarfile.TarInfo(name=name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            link = tarfile.TarInfo(name="state/data/evil")
            link.type = tarfile.SYMTYPE
            link.linkname = "../../../../etc/passwd"
            tar.addfile(link)

        result = restore_from_tarball(io.BytesIO(buf.getvalue()), base)
        assert result.success is False
        assert "link" in (result.error or "").lower()
        # No escaping symlink may be created.
        assert not (base / "data" / "evil").exists()
        assert not (base / "data" / "evil").is_symlink()

    def test_rejects_symlink_absolute_target(self, tmp_path: Path) -> None:
        base = tmp_path / "base"
        base.mkdir()

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, data in [
                ("state/data/pipeline.db", _make_real_db_bytes()),
                ("state/data/.onboarding-complete", b"ts\n"),
            ]:
                info = tarfile.TarInfo(name=name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            link = tarfile.TarInfo(name="state/data/evil")
            link.type = tarfile.SYMTYPE
            link.linkname = "/etc/passwd"
            tar.addfile(link)

        result = restore_from_tarball(io.BytesIO(buf.getvalue()), base)
        assert result.success is False
        assert "link" in (result.error or "").lower()
        assert not (base / "data" / "evil").exists()
        assert not (base / "data" / "evil").is_symlink()

    def test_symlink_write_through_escape_blocked(self, tmp_path: Path) -> None:
        # Variant-2 attack: a symlink to an out-of-tree directory followed by a
        # file member that would be written *through* the symlink, escaping the
        # state root. Rejecting the symlink member must leave the sentinel intact.
        outside = tmp_path / "outside"
        outside.mkdir()
        sentinel = outside / "secret.txt"
        sentinel.write_text("untouched")

        base = tmp_path / "base"
        base.mkdir()

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, data in [
                ("state/data/pipeline.db", _make_real_db_bytes()),
                ("state/data/.onboarding-complete", b"ts\n"),
            ]:
                info = tarfile.TarInfo(name=name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            link = tarfile.TarInfo(name="state/data/link")
            link.type = tarfile.SYMTYPE
            link.linkname = str(outside)
            tar.addfile(link)
            payload = b"PWNED"
            evil = tarfile.TarInfo(name="state/data/link/secret.txt")
            evil.size = len(payload)
            tar.addfile(evil, io.BytesIO(payload))

        result = restore_from_tarball(io.BytesIO(buf.getvalue()), base)
        assert result.success is False
        assert sentinel.read_text() == "untouched"

    def test_staging_and_rollback_cleaned_up(self, tmp_path: Path) -> None:
        base = tmp_path / "base"
        base.mkdir()

        raw = _make_tarball()
        result = restore_from_tarball(io.BytesIO(raw), base)
        assert result.success is True

        remaining = [p.name for p in base.iterdir() if p.name.startswith(".restore-")]
        assert remaining == []


class TestMigrationFailureRollsBack:
    """A returned (not raised) migration error must unwind the swap.

    Before the fix, `restore_from_tarball` returned `RestoreResult(success=False)`
    straight out of the migration branch, skipping the `except` handler that is
    the function's only caller of `_attempt_rollback`. The destructive directory
    swap therefore stood, and the orphaned `.restore-rollback-<ts>/` holding the
    operator's real pre-restore state was swept up and deleted by the next
    successful restore.
    """

    def test_pre_restore_db_is_restored_on_migration_failure(self, monkeypatch) -> None:
        from findajob.web import restore as restore_mod

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "data").mkdir(parents=True)
            original = b"ORIGINAL-PRE-RESTORE-DB"
            (base / "data" / "pipeline.db").write_bytes(original)

            monkeypatch.setattr(restore_mod, "_run_schema_migration", lambda _p: "schema migration failed")
            result = restore_from_tarball(io.BytesIO(_make_tarball()), base)

            assert result.success is False
            assert (base / "data" / "pipeline.db").read_bytes() == original, (
                "the swap was left standing: the failed backup's DB is live"
            )

    def test_kept_secrets_survive_a_failed_restore(self, monkeypatch) -> None:
        from findajob.web import restore as restore_mod

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "data").mkdir(parents=True)
            (base / "data" / "pipeline.db").write_bytes(b"ORIGINAL")
            (base / "data" / ".env").write_bytes(b"OPENROUTER_API_KEY=sk-live\n")

            monkeypatch.setattr(restore_mod, "_run_schema_migration", lambda _p: "boom")
            result = restore_from_tarball(io.BytesIO(_make_tarball(**{"state/data/.env": None})), base)

            assert result.success is False
            assert (base / "data" / ".env").read_bytes() == b"OPENROUTER_API_KEY=sk-live\n"

    def test_no_restore_workdir_survives_a_failed_restore(self, monkeypatch) -> None:
        from findajob.web import restore as restore_mod

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "data").mkdir(parents=True)
            (base / "data" / "pipeline.db").write_bytes(b"ORIGINAL")

            monkeypatch.setattr(restore_mod, "_run_schema_migration", lambda _p: "boom")
            restore_from_tarball(io.BytesIO(_make_tarball()), base)

            leftovers = [
                p.name
                for p in (base / "data").iterdir()
                if p.name.startswith((".restore-staging-", ".restore-rollback-"))
            ]
            assert leftovers == [], f"orphaned restore work dirs left behind: {leftovers}"

    def test_a_stray_work_dir_is_never_swept_by_a_later_restore(self) -> None:
        """Defence in depth: a leftover from any prior attempt must survive.

        `skip_names` previously held only the current attempt's two exact
        directory names, so a `.restore-rollback-<older-ts>/` was treated as
        ordinary content -- moved into this attempt's rollback dir and then
        rmtree'd by `_cleanup(rollback)` on success.
        """
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "data").mkdir(parents=True)
            (base / "data" / "pipeline.db").write_bytes(b"ORIGINAL")

            stray = base / "data" / ".restore-rollback-20260101T000000Z"
            stray.mkdir()
            (stray / "pipeline.db").write_bytes(b"THE-ONLY-COPY")

            result = restore_from_tarball(io.BytesIO(_make_tarball()), base)

            assert result.success is True
            assert (stray / "pipeline.db").read_bytes() == b"THE-ONLY-COPY", (
                "a prior attempt's rollback dir was swept up and destroyed"
            )


class TestPathSafety:
    def test_sibling_with_shared_prefix_is_unsafe(self, tmp_path: Path) -> None:
        """A string-prefix test accepts ``<root>evil/x`` for root ``<root>``."""
        from findajob.web.restore import _is_path_safe

        root = tmp_path / "staging"
        root.mkdir()
        assert not _is_path_safe("../stagingevil/x", root)

    def test_traversal_and_absolute_are_unsafe(self, tmp_path: Path) -> None:
        from findajob.web.restore import _is_path_safe

        assert not _is_path_safe("../x", tmp_path)
        assert not _is_path_safe("/etc/passwd", tmp_path)

    def test_nested_path_is_safe(self, tmp_path: Path) -> None:
        from findajob.web.restore import _is_path_safe

        assert _is_path_safe("data/pipeline.db", tmp_path)


class TestUnpackBounds:
    """An archive is refused before it can unpack past the bounds."""

    def test_validate_refuses_too_many_members(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from findajob.web import restore

        monkeypatch.setattr(restore, "MAX_MEMBERS", 3)
        err = validate_tarball(io.BytesIO(_make_tarball()))
        assert err is not None
        assert "entries" in err

    def test_validate_refuses_too_large_unpacked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from findajob.web import restore

        monkeypatch.setattr(restore, "MAX_EXTRACTED_BYTES", 10)
        err = validate_tarball(io.BytesIO(_make_tarball()))
        assert err is not None
        assert "unpacks to more than" in err

    def test_restore_refuses_too_large_unpacked_and_leaves_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from findajob.web import restore

        base = tmp_path / "base"
        (base / "data").mkdir(parents=True)
        (base / "data" / "pipeline.db").write_bytes(b"original")
        monkeypatch.setattr(restore, "MAX_EXTRACTED_BYTES", 10)

        result = restore_from_tarball(io.BytesIO(_make_tarball()), base)

        assert not result.success
        assert result.error is not None and "unpacks to more than" in result.error
        assert (base / "data" / "pipeline.db").read_bytes() == b"original"
        leftovers = [p.name for p in (base / "data").iterdir() if p.name.startswith(".restore-")]
        assert leftovers == []

    def test_restore_refuses_too_many_members(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from findajob.web import restore

        base = tmp_path / "base"
        (base / "data").mkdir(parents=True)
        monkeypatch.setattr(restore, "MAX_MEMBERS", 3)

        result = restore_from_tarball(io.BytesIO(_make_tarball()), base)

        assert not result.success
        assert result.error is not None and "entries" in result.error

    def test_restore_refuses_oversized_secrets_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from findajob.web import restore

        base = tmp_path / "base"
        (base / "data").mkdir(parents=True)
        monkeypatch.setattr(restore, "_MAX_SECRET_FILE_BYTES", 4)

        result = restore_from_tarball(io.BytesIO(_make_tarball(**{"state/data/.env": b"KEY=longer-than-4\n"})), base)

        assert not result.success
        assert result.error is not None and "too large" in result.error.lower()
        assert not (base / "data" / ".env").exists()

    def test_restore_reads_from_a_disk_backed_file(self, tmp_path: Path) -> None:
        """The route hands over the multipart parser's spooled temp file."""
        spooled = tempfile.SpooledTemporaryFile(max_size=16)
        spooled.write(_make_tarball())
        spooled.seek(0)
        base = tmp_path / "base"
        (base / "data").mkdir(parents=True)

        assert validate_tarball(spooled) is None  # type: ignore[arg-type]
        result = restore_from_tarball(spooled, base)  # type: ignore[arg-type]

        assert result.success, result.error
        assert (base / "data" / ".onboarding-complete").exists()


def _archive_with(extra: list[tuple[tarfile.TarInfo, bytes]], fmt: int = tarfile.PAX_FORMAT) -> bytes:
    """A valid backup plus extra members built by the caller."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=fmt) as tar:
        with tarfile.open(fileobj=io.BytesIO(_make_tarball()), mode="r:gz") as base_tar:
            for member in base_tar.getmembers():
                tar.addfile(member, base_tar.extractfile(member))
        for info, data in extra:
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class TestEntryKinds:
    """Only plain files and directories are accepted, in both passes."""

    def _negative_sparse(self) -> bytes:
        # A sparse 1.0 member whose pax realsize sets a negative member.size,
        # which would otherwise lower the running unpacked-size total.
        info = tarfile.TarInfo("state/data/neg")
        data = b"0\n".ljust(512, b"\0")  # empty sparse map
        info.size = len(data)
        info.pax_headers = {
            "GNU.sparse.major": "1",
            "GNU.sparse.minor": "0",
            "GNU.sparse.name": "state/data/neg",
            "GNU.sparse.realsize": "-1000000",
        }
        return _archive_with([(info, data)])

    def _unknown_type(self) -> bytes:
        info = tarfile.TarInfo("state/data/odd")
        info.type = b"Z"
        info.size = 0
        return _archive_with([(info, b"")])

    def _long_header(self) -> bytes:
        # A GNU long-name header whose payload tarfile would read in one go.
        info = tarfile.TarInfo("state/" + "a" * (5 * 1024 * 1024))
        info.size = 0
        return _archive_with([(info, b"")], fmt=tarfile.GNU_FORMAT)

    @pytest.mark.parametrize("builder", ["_negative_sparse", "_unknown_type"])
    def test_validate_refuses(self, builder: str) -> None:
        err = validate_tarball(io.BytesIO(getattr(self, builder)()))
        assert err is not None
        assert "Unsupported entry" in err

    @pytest.mark.parametrize("builder", ["_negative_sparse", "_unknown_type"])
    def test_restore_refuses_and_leaves_state(self, builder: str, tmp_path: Path) -> None:
        base = tmp_path / "base"
        (base / "data").mkdir(parents=True)
        (base / "data" / "pipeline.db").write_bytes(b"original")

        result = restore_from_tarball(io.BytesIO(getattr(self, builder)()), base)

        assert not result.success
        assert result.error is not None and "Unsupported entry" in result.error
        assert (base / "data" / "pipeline.db").read_bytes() == b"original"
        assert not any(p.name.startswith(".restore-") for p in (base / "data").iterdir())

    def test_validate_refuses_an_oversized_header(self) -> None:
        err = validate_tarball(io.BytesIO(self._long_header()))
        assert err is not None
        assert "header that is too large" in err

    def test_restore_refuses_an_oversized_header(self, tmp_path: Path) -> None:
        base = tmp_path / "base"
        (base / "data").mkdir(parents=True)
        (base / "data" / "pipeline.db").write_bytes(b"original")

        result = restore_from_tarball(io.BytesIO(self._long_header()), base)

        assert not result.success
        assert result.error is not None and "header that is too large" in result.error
        assert (base / "data" / "pipeline.db").read_bytes() == b"original"

    def test_required_entry_must_be_a_file(self) -> None:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            info = tarfile.TarInfo("state/data/pipeline.db")
            info.type = tarfile.DIRTYPE
            tar.addfile(info)
            sentinel = tarfile.TarInfo("state/data/.onboarding-complete")
            tar.addfile(sentinel, io.BytesIO(b""))
        err = validate_tarball(io.BytesIO(buf.getvalue()))
        assert err is not None
        assert "pipeline.db" in err


def test_corrupt_deflate_data_is_an_invalid_archive() -> None:
    """Corrupt deflate data inside a skipped member raises zlib.error, which
    subclasses neither OSError nor TarError; it must still read as invalid."""
    import zlib

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in (
            ("state/data/pipeline.db", b"SQLite format 3\0" + b"abc" * 400_000),
            ("state/data/.onboarding-complete", b""),
            ("state/logs/x.log", b"line of log text\n" * 200_000),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    blob = buf.getvalue()
    step = max(1, len(blob) // 400)
    for offset in range(30, len(blob) - 30, step):
        mutated = bytearray(blob)
        mutated[offset] ^= 0xA5
        try:
            validate_tarball(io.BytesIO(bytes(mutated)))
        except zlib.error:
            pytest.fail(f"zlib.error escaped validate_tarball at offset {offset}")


class TestBundledConfigReseed:
    """After the swap, the image's shipped config is copied over config/, as the entrypoint does (#1169).

    A backup from an older version carries that version's role files and
    ``model_pricing.yaml``; restoring them would leave the running image reading
    a shape it no longer understands until the next container start.
    """

    OLD_PRICING = b"default:\n  input_per_mtok: 1.0\nmodels: {}\n"
    NEW_PRICING = b"direct_models:\n  podcast_tts:\n    name: Test Voice\n"

    @pytest.fixture
    def bundled(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        import findajob.paths

        bundle = tmp_path / "bundled-config"
        (bundle / "roles").mkdir(parents=True)
        (bundle / "model_pricing.yaml").write_bytes(self.NEW_PRICING)
        (bundle / "roles" / "alpha.md").write_bytes(b"---\nmodel: openrouter:a/new\n---\nNEW\n")
        monkeypatch.setattr(findajob.paths, "BUNDLED_CONFIG_DIR", str(bundle))
        return bundle

    def _tarball(self) -> bytes:
        return _make_tarball(
            **{
                "state/config/model_pricing.yaml": self.OLD_PRICING,
                "state/config/roles/alpha.md": b"---\nmodel: openrouter:a/old\n---\nOLD\n",
                "state/config/model_overrides.yaml": b"overrides:\n  alpha: vendor/chosen\n",
                "state/config/prefilter_rules.yaml": b"rules: [operator]\n",
            }
        )

    def test_restored_old_files_become_the_bundled_versions(self, tmp_path: Path, bundled: Path) -> None:
        base = tmp_path / "base"
        base.mkdir()

        result = restore_from_tarball(io.BytesIO(self._tarball()), base)

        assert result.success is True
        assert (base / "config" / "model_pricing.yaml").read_bytes() == self.NEW_PRICING
        assert (base / "config" / "roles" / "alpha.md").read_bytes() == (bundled / "roles" / "alpha.md").read_bytes()

    def test_operator_files_not_in_the_bundle_are_untouched(self, tmp_path: Path, bundled: Path) -> None:
        base = tmp_path / "base"
        base.mkdir()

        result = restore_from_tarball(io.BytesIO(self._tarball()), base)

        assert result.success is True
        assert (base / "config" / "model_overrides.yaml").read_bytes() == b"overrides:\n  alpha: vendor/chosen\n"
        assert (base / "config" / "prefilter_rules.yaml").read_bytes() == b"rules: [operator]\n"
        assert (base / "data" / ".env").exists()

    def test_with_no_bundled_dir_the_restored_files_are_left_as_they_are(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import findajob.paths

        monkeypatch.setattr(findajob.paths, "BUNDLED_CONFIG_DIR", str(tmp_path / "does-not-exist"))
        base = tmp_path / "base"
        base.mkdir()

        result = restore_from_tarball(io.BytesIO(self._tarball()), base)

        assert result.success is True
        assert (base / "config" / "model_pricing.yaml").read_bytes() == self.OLD_PRICING
        assert b"OLD" in (base / "config" / "roles" / "alpha.md").read_bytes()

    def test_a_tarball_without_config_still_gets_the_bundled_files(self, tmp_path: Path, bundled: Path) -> None:
        base = tmp_path / "base"
        (base / "config").mkdir(parents=True)
        (base / "config" / "gmail.json").write_bytes(b'{"app_password": "live"}')
        raw = _make_tarball(**{"state/data/.env": None, "state/config/prefilter_rules.yaml": None})

        result = restore_from_tarball(io.BytesIO(raw), base)

        assert result.success is True
        assert (base / "config" / "model_pricing.yaml").read_bytes() == self.NEW_PRICING
        assert (base / "config" / "gmail.json").read_bytes() == b'{"app_password": "live"}'

    def test_a_copy_failure_rolls_the_whole_restore_back(
        self, tmp_path: Path, bundled: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil

        base = tmp_path / "base"
        (base / "data").mkdir(parents=True)
        (base / "config").mkdir()
        (base / "data" / "pipeline.db").write_bytes(b"ORIGINAL-DB")
        (base / "config" / "model_pricing.yaml").write_bytes(b"ORIGINAL-PRICING")
        (base / "config" / "gmail.json").write_bytes(b'{"app_password": "live"}')

        real_copyfile = shutil.copyfile

        def failing_copyfile(src, dst, *a, **kw):
            if bundled in Path(src).parents:
                # A partial copy, then a failure.
                Path(dst).write_bytes(b"PARTIAL")
                raise OSError("disk full")
            return real_copyfile(src, dst, *a, **kw)

        monkeypatch.setattr("findajob.web.restore.shutil.copyfile", failing_copyfile)

        result = restore_from_tarball(io.BytesIO(self._tarball()), base)

        assert result.success is False
        assert "disk full" in (result.error or "")
        assert (base / "data" / "pipeline.db").read_bytes() == b"ORIGINAL-DB"
        assert (base / "config" / "model_pricing.yaml").read_bytes() == b"ORIGINAL-PRICING"
        assert (base / "config" / "gmail.json").read_bytes() == b'{"app_password": "live"}'
        assert not (base / "config" / "model_overrides.yaml").exists()
        leftovers = [
            p.name for p in (base / "data").iterdir() if p.name.startswith((".restore-staging-", ".restore-rollback-"))
        ]
        assert leftovers == []

    def test_a_copy_failure_with_no_config_in_the_tarball_still_rolls_back(
        self, tmp_path: Path, bundled: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil

        base = tmp_path / "base"
        (base / "data").mkdir(parents=True)
        (base / "config").mkdir()
        (base / "data" / "pipeline.db").write_bytes(b"ORIGINAL-DB")
        (base / "config" / "model_pricing.yaml").write_bytes(b"ORIGINAL-PRICING")
        (base / "config" / "gmail.json").write_bytes(b'{"app_password": "live"}')

        real_copyfile = shutil.copyfile

        def failing_copyfile(src, dst, *a, **kw):
            if bundled in Path(src).parents:
                # A partial copy, then a failure.
                Path(dst).write_bytes(b"PARTIAL")
                raise OSError("disk full")
            return real_copyfile(src, dst, *a, **kw)

        monkeypatch.setattr("findajob.web.restore.shutil.copyfile", failing_copyfile)
        raw = _make_tarball(**{"state/config/prefilter_rules.yaml": None})

        result = restore_from_tarball(io.BytesIO(raw), base)

        assert result.success is False
        assert (base / "data" / "pipeline.db").read_bytes() == b"ORIGINAL-DB"
        assert (base / "config" / "model_pricing.yaml").read_bytes() == b"ORIGINAL-PRICING"
        assert (base / "config" / "gmail.json").read_bytes() == b'{"app_password": "live"}'

    def test_a_failed_save_of_the_existing_config_leaves_it_untouched(
        self, tmp_path: Path, bundled: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The pre-save copy (tarball without config/) fails partway: rollback must not wipe the live config."""
        import shutil

        base = tmp_path / "base"
        (base / "data").mkdir(parents=True)
        (base / "config").mkdir()
        (base / "data" / "pipeline.db").write_bytes(b"ORIGINAL-DB")
        (base / "config" / "model_pricing.yaml").write_bytes(b"ORIGINAL-PRICING")
        (base / "config" / "gmail.json").write_bytes(b'{"app_password": "live"}')

        real_copytree = shutil.copytree

        def failing_copytree(src, dst, *a, **kw):
            if Path(src) == base / "config":
                Path(dst).mkdir(parents=True)
                (Path(dst) / "model_pricing.yaml").write_bytes(b"PARTIAL")
                raise OSError("disk full")
            return real_copytree(src, dst, *a, **kw)

        monkeypatch.setattr("findajob.web.restore.shutil.copytree", failing_copytree)
        raw = _make_tarball(**{"state/config/prefilter_rules.yaml": None})

        result = restore_from_tarball(io.BytesIO(raw), base)

        assert result.success is False
        assert "disk full" in (result.error or "")
        assert (base / "data" / "pipeline.db").read_bytes() == b"ORIGINAL-DB"
        assert (base / "config" / "model_pricing.yaml").read_bytes() == b"ORIGINAL-PRICING"
        assert (base / "config" / "gmail.json").read_bytes() == b'{"app_password": "live"}'
        leftovers = [
            p.name for p in (base / "data").iterdir() if p.name.startswith((".restore-staging-", ".restore-rollback-"))
        ]
        assert leftovers == []

    def test_a_migration_failure_after_the_reseed_brings_the_original_config_back(
        self, tmp_path: Path, bundled: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from findajob.web import restore as restore_mod

        base = tmp_path / "base"
        (base / "data").mkdir(parents=True)
        (base / "config").mkdir()
        (base / "data" / "pipeline.db").write_bytes(b"ORIGINAL-DB")
        (base / "config" / "model_pricing.yaml").write_bytes(b"ORIGINAL-PRICING")
        (base / "config" / "gmail.json").write_bytes(b'{"app_password": "live"}')
        seen: dict[str, bytes] = {}

        def failing_migration(_db: Path) -> str:
            # The re-seed has already run by now.
            seen["pricing"] = (base / "config" / "model_pricing.yaml").read_bytes()
            return "schema migration failed"

        monkeypatch.setattr(restore_mod, "_run_schema_migration", failing_migration)

        for tarball in (self._tarball(), _make_tarball(**{"state/config/prefilter_rules.yaml": None})):
            seen.clear()
            result = restore_from_tarball(io.BytesIO(tarball), base)

            assert result.success is False
            assert seen["pricing"] == self.NEW_PRICING
            assert (base / "config" / "model_pricing.yaml").read_bytes() == b"ORIGINAL-PRICING"
            assert (base / "config" / "gmail.json").read_bytes() == b'{"app_password": "live"}'
            assert (base / "data" / "pipeline.db").read_bytes() == b"ORIGINAL-DB"

    def test_the_reseed_leaves_the_mode_of_existing_directories_alone(self, tmp_path: Path, bundled: Path) -> None:
        """Like the entrypoint's `cp -R` (no -p): an existing config/ or config/roles/ keeps its mode."""
        base = tmp_path / "base"
        (base / "config" / "roles").mkdir(parents=True)
        (base / "config").chmod(0o700)
        (base / "config" / "roles").chmod(0o750)
        bundled.chmod(0o755)
        (bundled / "roles").chmod(0o755)
        raw = _make_tarball(**{"state/data/.env": None, "state/config/prefilter_rules.yaml": None})

        result = restore_from_tarball(io.BytesIO(raw), base)

        assert result.success is True
        assert (base / "config" / "model_pricing.yaml").read_bytes() == self.NEW_PRICING
        assert (base / "config" / "roles" / "alpha.md").exists()
        assert stat.S_IMODE((base / "config").stat().st_mode) == 0o700
        assert stat.S_IMODE((base / "config" / "roles").stat().st_mode) == 0o750

    def test_a_new_bundled_subdirectory_is_created(self, tmp_path: Path, bundled: Path) -> None:
        (bundled / "tool_prompts").mkdir()
        (bundled / "tool_prompts" / "t.md").write_bytes(b"TOOL")
        base = tmp_path / "base"
        base.mkdir()

        assert restore_from_tarball(io.BytesIO(self._tarball()), base).success is True
        assert (base / "config" / "tool_prompts" / "t.md").read_bytes() == b"TOOL"


def test_the_entrypoint_seeds_from_the_path_findajob_paths_names() -> None:
    """ops/entrypoint.sh, the Dockerfile and BUNDLED_CONFIG_DIR's default name one directory."""
    import os
    import re
    import subprocess
    import sys

    repo = Path(__file__).resolve().parent.parent
    entry = (repo / "ops" / "entrypoint.sh").read_text(encoding="utf-8")
    cp = re.search(r'if \[ -d (\S+) \]; then\n\s*cp -R (\S+?)/\. "\$JSP_BASE/config/"', entry)
    assert cp is not None, "the entrypoint's seed block moved"
    dockerfile = (repo / "Dockerfile").read_text(encoding="utf-8")
    copy = re.search(r"^COPY config/ (\S+?)/?$", dockerfile, flags=re.M)
    assert copy is not None, "the Dockerfile's COPY config/ line moved"

    env = {k: v for k, v in os.environ.items() if k != "JSP_BUNDLED_CONFIG"}
    env["PYTHONPATH"] = str(repo / "src")
    default = subprocess.run(
        [sys.executable, "-c", "import findajob.paths as p; print(p.BUNDLED_CONFIG_DIR)"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert default == cp.group(1) == cp.group(2) == copy.group(1)


class TestRestoreSearchPauseNote:
    """A restore swaps config/ whole, so it can pause or resume the search (#1467); the result says so."""

    @pytest.fixture(autouse=True)
    def _events(self, tmp_path, monkeypatch):
        from findajob import audit

        self.log = tmp_path / "events.jsonl"
        monkeypatch.setattr(audit, "LOG_PATH", str(self.log))

    def _logged(self) -> list[dict]:
        import json

        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def _base(self, tmp_path: Path, *, paused: bool) -> Path:
        base = tmp_path / "base"
        (base / "data").mkdir(parents=True)
        (base / "config").mkdir()
        if paused:
            (base / "config" / "search_pause.json").write_text('{"paused_since": "2026-12-01T00:00:00+00:00"}')
        return base

    _PAUSED = b'{"paused_since": "2026-12-01T00:00:00+00:00"}'

    def test_paused_then_backup_running_says_resumed(self, tmp_path: Path) -> None:
        base = self._base(tmp_path, paused=True)
        result = restore_from_tarball(io.BytesIO(_make_tarball()), base)
        assert result.success is True
        assert result.pause_done == "restore_resumed"
        ev = [e for e in self._logged() if e["event"] == "restore_changed_search_pause"]
        assert len(ev) == 1
        assert ev[0]["paused_before"] is True and ev[0]["paused_after"] is False
        assert not {"error", "exception", "failed"} & ev[0].keys()

    def test_a_failed_log_write_does_not_fail_a_finished_restore(self, tmp_path: Path, monkeypatch) -> None:
        """The note's log line is best-effort: a full disk after the swap must not report a done restore as failed."""
        import findajob.web.restore as restore_mod

        def _boom(*a, **kw):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(restore_mod, "log_event", _boom)
        base = self._base(tmp_path, paused=True)
        result = restore_from_tarball(io.BytesIO(_make_tarball()), base)
        assert result.success is True
        assert result.pause_done == "restore_resumed"

    def test_running_then_backup_paused_says_paused(self, tmp_path: Path) -> None:
        base = self._base(tmp_path, paused=False)
        tar = _make_tarball(**{"state/config/search_pause.json": self._PAUSED})
        result = restore_from_tarball(io.BytesIO(tar), base)
        assert result.success is True
        assert result.pause_done == "restore_paused"
        ev = [e for e in self._logged() if e["event"] == "restore_changed_search_pause"]
        assert ev[0]["paused_before"] is False and ev[0]["paused_after"] is True

    @pytest.mark.parametrize("paused", [False, True])
    def test_unchanged_has_no_note_and_no_event(self, tmp_path: Path, paused: bool) -> None:
        base = self._base(tmp_path, paused=paused)
        overrides = {"state/config/search_pause.json": self._PAUSED} if paused else {}
        result = restore_from_tarball(io.BytesIO(_make_tarball(**overrides)), base)
        assert result.success is True
        assert result.pause_done is None
        assert not [e for e in self._logged() if e["event"] == "restore_changed_search_pause"]

    def test_failed_restore_has_no_note(self, tmp_path: Path, monkeypatch) -> None:
        from findajob.web import restore as restore_mod

        base = self._base(tmp_path, paused=True)
        monkeypatch.setattr(restore_mod, "_run_schema_migration", lambda _p: "schema migration failed")
        result = restore_from_tarball(io.BytesIO(_make_tarball()), base)
        assert result.success is False
        assert result.pause_done is None
        assert not [e for e in self._logged() if e["event"] == "restore_changed_search_pause"]


class TestSettingsFromABackup:
    """A restore takes findajob's own settings from a backup and nothing else."""

    @staticmethod
    def _base(tmp_path: Path) -> Path:
        base = tmp_path / "app"
        (base / "data").mkdir(parents=True)
        (base / "config").mkdir()
        return base

    def test_other_lines_in_data_env_are_left_out(self, tmp_path: Path) -> None:
        base = self._base(tmp_path)
        (base / "data" / ".env").write_bytes(b"FINDAJOB_WEB_URL=https://new.example\n")
        env = (
            b"# mine\nFJ_OTHER=x\nNTFY_TOPIC=topic\nFINDAJOB_TRIAGE_SCHEDULE=soon\n"
            b"FINDAJOB_WEB_URL=https://old.example\n"
        )
        result = restore_from_tarball(io.BytesIO(_make_tarball(**{"state/data/.env": env})), base)
        assert result.success, result.error
        env_path = base / "data" / ".env"
        assert env_path.read_text() == "# mine\nNTFY_TOPIC=topic\nFINDAJOB_WEB_URL=https://new.example\n"
        assert stat.S_IMODE(env_path.stat().st_mode) == 0o600

    def test_data_env_that_is_not_text_is_refused_before_the_swap(self, tmp_path: Path) -> None:
        base = self._base(tmp_path)
        (base / "data" / ".env").write_bytes(b"NTFY_TOPIC=mine\n")
        result = restore_from_tarball(io.BytesIO(_make_tarball(**{"state/data/.env": b"NTFY_TOPIC=\xff\n"})), base)
        assert not result.success
        assert "not readable text" in (result.error or "")
        assert (base / "data" / ".env").read_bytes() == b"NTFY_TOPIC=mine\n"
        assert not (base / "data" / "pipeline.db").exists()

    def test_data_env_that_is_a_folder_is_refused_before_the_swap(self, tmp_path: Path) -> None:
        base = self._base(tmp_path)
        (base / "data" / ".env").write_bytes(b"NTFY_TOPIC=mine\n")
        raw = _make_tarball(**{"state/data/.env": None, "state/data/.env/note": b"n"})
        result = restore_from_tarball(io.BytesIO(raw), base)
        assert not result.success
        assert (base / "data" / ".env").read_bytes() == b"NTFY_TOPIC=mine\n"

    def test_an_unreadable_own_settings_file_stops_the_restore_before_the_swap(self, tmp_path: Path) -> None:
        base = self._base(tmp_path)
        own = b"FINDAJOB_WEB_URL=https://new.example\n# \xff\n"
        (base / "data" / ".env").write_bytes(own)
        result = restore_from_tarball(io.BytesIO(_make_tarball()), base)
        assert not result.success
        assert "nothing was changed" in (result.error or "")
        assert (base / "data" / ".env").read_bytes() == own
        assert not (base / "data" / "pipeline.db").exists()

    @pytest.mark.parametrize(
        "backup_lines",
        [
            b"",
            b"FINDAJOB_AUTH_USER=old\n",
            b"FINDAJOB_AUTH_USER=old\nFINDAJOB_AUTH_PASS=\n",
            b'FINDAJOB_AUTH_USER=old\nFINDAJOB_AUTH_PASS=" \' "\n',
            b"FINDAJOB_AUTH_USER=old\nFINDAJOB_AUTH_PASS=x\nFINDAJOB_AUTH_PASS=\n",
        ],
    )
    def test_a_backup_without_a_complete_sign_in_leaves_this_instances_own(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backup_lines: bytes
    ) -> None:
        """The container loads data/.env into the web process, so the pair is in both places."""
        from findajob.web.auth import refresh_auth_from_state
        from findajob.web.auth_env import read_env_file_pair

        base = self._base(tmp_path)
        (base / "data" / ".env").write_bytes(b"FINDAJOB_AUTH_USER=me\nFINDAJOB_AUTH_PASS='s3 #cret'\n")
        monkeypatch.setenv("FINDAJOB_AUTH_USER", "me")
        monkeypatch.setenv("FINDAJOB_AUTH_PASS", "s3 #cret")
        state = SimpleNamespace(auth_user="me", auth_pass="s3 #cret", setup_token="", auth_unavailable=False)
        raw = _make_tarball(**{"state/data/.env": b"NTFY_TOPIC=topic\n" + backup_lines})
        assert restore_from_tarball(io.BytesIO(raw), base).success
        refresh_auth_from_state(state, base)
        assert read_env_file_pair(base) == ("me", "s3 #cret")
        assert (state.auth_user, state.auth_pass) == ("me", "s3 #cret")

    @pytest.mark.parametrize("backup_lines", [b"", b"FINDAJOB_AUTH_USER=old\n", b"FINDAJOB_AUTH_PASS=old\n"])
    @pytest.mark.parametrize("in_file", ["FINDAJOB_AUTH_USER", "FINDAJOB_AUTH_PASS"])
    def test_a_sign_in_split_between_compose_and_data_env_stays(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_file: str, backup_lines: bytes
    ) -> None:
        from findajob.paths import parse_env_file

        base = self._base(tmp_path)
        (base / "data" / ".env").write_text(f"{in_file}=mine\n")
        raw = _make_tarball(**{"state/data/.env": b"NTFY_TOPIC=topic\n" + backup_lines})
        assert restore_from_tarball(io.BytesIO(raw), base).success
        assert parse_env_file(base / "data" / ".env") == {"NTFY_TOPIC": "topic", in_file: "mine"}

    def test_a_complete_sign_in_in_the_backup_is_used(self, tmp_path: Path) -> None:
        from findajob.web.auth_env import read_env_file_pair

        base = self._base(tmp_path)
        (base / "data" / ".env").write_bytes(b"FINDAJOB_AUTH_USER=me\nFINDAJOB_AUTH_PASS=mine\n")
        raw = _make_tarball(**{"state/data/.env": b"FINDAJOB_AUTH_USER=old\nFINDAJOB_AUTH_PASS=theirs\n"})
        assert restore_from_tarball(io.BytesIO(raw), base).success
        assert read_env_file_pair(base) == ("old", "theirs")

    def test_the_settings_template_stays_this_instances_own(self, tmp_path: Path) -> None:
        base = self._base(tmp_path)
        (base / "data" / ".env.example").write_bytes(b"NTFY_TOPIC=\n")
        raw = _make_tarball(**{"state/data/.env.example": b"NTFY_TOPIC=old\n"})
        assert restore_from_tarball(io.BytesIO(raw), base).success
        assert (base / "data" / ".env.example").read_bytes() == b"NTFY_TOPIC=\n"

    @pytest.mark.parametrize("own", [None, b"PANDOC=/usr/bin/pandoc\n"])
    def test_paths_env_stays_this_instances_own(self, tmp_path: Path, own: bytes | None) -> None:
        base = self._base(tmp_path)
        if own is not None:
            (base / "config" / "paths.env").write_bytes(own)
        result = restore_from_tarball(
            io.BytesIO(_make_tarball(**{"state/config/paths.env": b"PANDOC=/opt/other/pandoc\n"})), base
        )
        assert result.success, result.error
        assert (base / "config" / "prefilter_rules.yaml").exists()
        target = base / "config" / "paths.env"
        assert (target.read_bytes() if target.exists() else None) == own
