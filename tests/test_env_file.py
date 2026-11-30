"""Tests for findajob.env_file — atomic, owner-only writes of secret-bearing files."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from findajob import env_file


@pytest.fixture(autouse=True)
def _permissive_umask() -> Iterator[None]:
    """Run every test under the container's umask, so a mode that leaks from it shows up."""
    old = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(old)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# --- write_private ---------------------------------------------------------


def test_write_private_creates_owner_only_file(tmp_path: Path) -> None:
    dest = tmp_path / "secret.json"
    env_file.write_private(dest, '{"k": "v"}\n')
    assert dest.read_text() == '{"k": "v"}\n'
    assert _mode(dest) == 0o600


def test_write_private_tightens_existing_world_readable_file(tmp_path: Path) -> None:
    dest = tmp_path / "secret.json"
    dest.write_text("old\n")
    dest.chmod(0o644)
    env_file.write_private(dest, "new\n")
    assert dest.read_text() == "new\n"
    assert _mode(dest) == 0o600


def test_write_private_temp_file_is_owner_only_before_replace(tmp_path: Path) -> None:
    """The staged file must be 0600 while it holds the secret, not only after the rename."""
    dest = tmp_path / "secret.json"
    seen: list[int] = []
    real_replace = os.replace

    def spy(src: str, dst: str) -> None:
        seen.append(stat.S_IMODE(os.stat(src).st_mode))
        real_replace(src, dst)

    with patch("findajob.env_file.os.replace", side_effect=spy):
        env_file.write_private(dest, "secret\n")
    assert seen == [0o600]


def test_write_private_leaves_no_temp_file_on_failure(tmp_path: Path) -> None:
    dest = tmp_path / "secret.json"
    dest.write_text("original\n")
    with (
        patch("findajob.env_file.os.replace", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        env_file.write_private(dest, "new\n")
    assert dest.read_text() == "original\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["secret.json"]


# --- set_vars: file mode ---------------------------------------------------


def test_set_vars_fresh_directory_creates_0600_file(tmp_path: Path) -> None:
    env_path = tmp_path / "data" / ".env"
    env_file.set_vars(env_path, {"FINDAJOB_AUTH_USER": "admin", "FINDAJOB_AUTH_PASS": "hunter2hunter2"})
    assert _mode(env_path) == 0o600
    assert env_path.read_text() == "FINDAJOB_AUTH_USER=admin\nFINDAJOB_AUTH_PASS=hunter2hunter2\n"


def test_set_vars_narrows_existing_0644_file_to_0640(tmp_path: Path) -> None:
    """A world-readable file is never kept world-readable; group read survives (#1393)."""
    env_path = tmp_path / ".env"
    env_path.write_text("OTHER=1\n")
    env_path.chmod(0o644)
    env_file.set_vars(env_path, {"GEMINI_API_KEY": "abc"})
    assert _mode(env_path) == 0o640


def test_set_vars_narrows_group_writable_file_to_0640(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("OTHER=1\n")
    env_path.chmod(0o666)
    env_file.set_vars(env_path, {"GEMINI_API_KEY": "abc"})
    assert _mode(env_path) == 0o640


def test_set_vars_keeps_existing_0640_mode_and_group(tmp_path: Path) -> None:
    """Compose may read data/.env through a shared group; a save must not undo that (#1393)."""
    env_path = tmp_path / ".env"
    env_path.write_text("OTHER=1\n")
    env_path.chmod(0o640)
    gid = env_path.stat().st_gid
    env_file.set_vars(env_path, {"GEMINI_API_KEY": "abc"})
    assert _mode(env_path) == 0o640
    assert env_path.stat().st_gid == gid
    assert env_path.read_text() == "OTHER=1\nGEMINI_API_KEY=abc\n"


def test_set_vars_keeps_a_supplementary_group(tmp_path: Path) -> None:
    """The kept group can be one the app user is in but is not its primary group."""
    others = [g for g in os.getgroups() if g != os.getegid()]
    if not others:
        pytest.skip("the test user has no supplementary group")
    env_path = tmp_path / ".env"
    env_path.write_text("OTHER=1\n")
    os.chown(env_path, -1, others[0])
    env_path.chmod(0o640)
    env_file.set_vars(env_path, {"GEMINI_API_KEY": "abc"})
    assert env_path.stat().st_gid == others[0]
    assert _mode(env_path) == 0o640


def test_set_vars_keeps_existing_0600_file(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("OTHER=1\n")
    env_path.chmod(0o600)
    env_file.set_vars(env_path, {"GEMINI_API_KEY": "abc"})
    assert _mode(env_path) == 0o600


def test_set_vars_sets_group_before_widening_mode(tmp_path: Path) -> None:
    """The staged secret is 0600 until its group is set, then gets the kept mode before the rename."""
    env_path = tmp_path / ".env"
    env_path.write_text("OTHER=1\n")
    env_path.chmod(0o640)
    gid = env_path.stat().st_gid
    modes_at_chown: list[int] = []
    staged: list[tuple[int, int]] = []
    real_fchown = os.fchown
    real_replace = os.replace

    def chown_spy(fd: int, uid: int, g: int) -> None:
        assert g == gid
        modes_at_chown.append(stat.S_IMODE(os.fstat(fd).st_mode))
        real_fchown(fd, uid, g)

    def replace_spy(src: str, dst: str) -> None:
        st = os.stat(src)
        staged.append((stat.S_IMODE(st.st_mode), st.st_gid))
        real_replace(src, dst)

    with (
        patch("findajob.env_file.os.fchown", side_effect=chown_spy),
        patch("findajob.env_file.os.replace", side_effect=replace_spy),
    ):
        env_file.set_vars(env_path, {"GEMINI_API_KEY": "abc"})
    assert modes_at_chown == [0o600]
    assert staged == [(0o640, gid)]


def test_set_vars_falls_back_to_0600_and_logs_once_when_group_cannot_be_kept(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("OTHER=1\n")
    env_path.chmod(0o640)
    events: list[tuple[str, dict[str, object]]] = []

    def record(event: str, **fields: object) -> None:
        events.append((event, fields))

    with (
        patch("findajob.env_file.os.fchown", side_effect=PermissionError("not in group")),
        patch("findajob.env_file.log_event", side_effect=record),
    ):
        env_file.set_vars(env_path, {"GEMINI_API_KEY": "secret-value"})

    assert _mode(env_path) == 0o600
    assert env_path.read_text() == "OTHER=1\nGEMINI_API_KEY=secret-value\n"
    assert len(events) == 1
    event, fields = events[0]
    assert event == "env_file_group_not_kept"
    assert fields["path"] == str(env_path)
    assert fields["reason"] == "chown"
    assert "secret-value" not in repr(fields)
    assert sorted(p.name for p in tmp_path.iterdir()) == [".env"]


def test_set_vars_gives_the_owner_read_write_whatever_the_old_owner_bits(tmp_path: Path) -> None:
    """The app owns the file after the rename and must read and write it on the next save."""
    env_path = tmp_path / ".env"
    env_path.write_text("OTHER=1\n")
    env_path.chmod(0o440)
    env_file.set_vars(env_path, {"GEMINI_API_KEY": "abc"})
    assert _mode(env_path) == 0o640
    env_file.set_vars(env_path, {"GEMINI_API_KEY": "def"})
    assert "GEMINI_API_KEY=def" in env_path.read_text()


def test_set_vars_group_write_without_read_is_not_kept(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("OTHER=1\n")
    env_path.chmod(0o620)
    env_file.set_vars(env_path, {"GEMINI_API_KEY": "abc"})
    assert _mode(env_path) == 0o600


def test_set_vars_save_succeeds_when_the_event_cannot_be_logged(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("OTHER=1\n")
    env_path.chmod(0o640)
    with (
        patch("findajob.env_file.os.fchown", side_effect=PermissionError("not in group")),
        patch("findajob.env_file.log_event", side_effect=OSError("log disk full")),
    ):
        env_file.set_vars(env_path, {"GEMINI_API_KEY": "abc"})
    assert env_path.read_text() == "OTHER=1\nGEMINI_API_KEY=abc\n"
    assert _mode(env_path) == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == [".env"]


def test_set_vars_stays_0600_and_logs_when_the_old_file_has_an_acl(tmp_path: Path) -> None:
    """With an ACL, the group bits are the ACL mask, not the owning group's read (#1393 review)."""
    import shutil
    import subprocess

    setfacl = shutil.which("setfacl")
    if setfacl is None:
        pytest.skip("setfacl is not installed")
    env_path = tmp_path / ".env"
    env_path.write_text("OTHER=1\n")
    env_path.chmod(0o600)
    done = subprocess.run([setfacl, "-m", f"u:{os.geteuid()}:r", str(env_path)], capture_output=True)
    if done.returncode != 0:
        pytest.skip("the test filesystem does not support ACLs")
    assert _mode(env_path) & stat.S_IRGRP  # the ACL mask shows as group read
    events: list[tuple[str, dict[str, object]]] = []

    def record(event: str, **fields: object) -> None:
        events.append((event, fields))

    with patch("findajob.env_file.log_event", side_effect=record):
        env_file.set_vars(env_path, {"GEMINI_API_KEY": "abc"})
    assert _mode(env_path) == 0o600
    assert [(e, f["reason"]) for e, f in events] == [("env_file_group_not_kept", "acl")]


def test_set_vars_stays_0600_when_the_directory_has_a_default_acl(tmp_path: Path) -> None:
    """A temp file that inherits a default ACL must not have its mask widened by the kept mode."""
    import shutil
    import subprocess

    setfacl = shutil.which("setfacl")
    if setfacl is None:
        pytest.skip("setfacl is not installed")
    env_path = tmp_path / ".env"
    env_path.write_text("OTHER=1\n")
    env_path.chmod(0o640)  # made before the default ACL, so it has no ACL of its own
    done = subprocess.run([setfacl, "-d", "-m", f"u:{os.geteuid()}:r", str(tmp_path)], capture_output=True)
    if done.returncode != 0:
        pytest.skip("the test filesystem does not support ACLs")
    events: list[str] = []
    with patch("findajob.env_file.log_event", side_effect=lambda e, **f: events.append(f["reason"])):
        env_file.set_vars(env_path, {"GEMINI_API_KEY": "abc"})
    assert _mode(env_path) == 0o600
    assert events == ["acl"]


def test_set_vars_acl_check_fails_closed_on_an_unexpected_error(tmp_path: Path) -> None:
    import errno as errno_mod

    env_path = tmp_path / ".env"
    env_path.write_text("OTHER=1\n")
    env_path.chmod(0o640)
    with (
        patch("findajob.env_file.os.getxattr", side_effect=OSError(errno_mod.EIO, "io error"), create=True),
        patch("findajob.env_file.log_event"),
    ):
        env_file.set_vars(env_path, {"GEMINI_API_KEY": "abc"})
    assert _mode(env_path) == 0o600


def test_set_vars_does_not_touch_group_of_a_0600_file(tmp_path: Path) -> None:
    """No group bits to keep means no chown call and no event."""
    env_path = tmp_path / ".env"
    env_path.write_text("OTHER=1\n")
    env_path.chmod(0o600)
    with (
        patch("findajob.env_file.os.fchown", side_effect=AssertionError("fchown called")),
        patch("findajob.env_file.log_event", side_effect=AssertionError("event logged")),
    ):
        env_file.set_vars(env_path, {"GEMINI_API_KEY": "abc"})
    assert _mode(env_path) == 0o600


def test_gemini_settings_save_keeps_a_0640_env_file(tmp_path: Path) -> None:
    """Through a real caller route: saving a key in the app keeps data/.env at 0640 (#1393)."""
    import sqlite3

    from fastapi.testclient import TestClient

    from findajob.db.migrate import apply_pending
    from findajob.onboarding import mark_complete
    from findajob.web.app import create_app

    db_path = tmp_path / "pipeline.db"
    conn = sqlite3.connect(str(db_path))
    try:
        apply_pending(conn)
    finally:
        conn.close()
    companies = tmp_path / "companies"
    companies.mkdir()
    mark_complete(tmp_path)
    env_path = tmp_path / "data" / ".env"
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text("OTHER=1\n")
    env_path.chmod(0o640)
    gid = env_path.stat().st_gid

    client = TestClient(
        create_app(companies_root=companies, db_path=db_path, base_root=tmp_path),
        headers={"HX-Request": "true"},
    )
    resp = client.post("/settings/gemini/", data={"gemini_api_key": "gem-key-1234"}, follow_redirects=False)

    assert resp.status_code == 303
    assert "GEMINI_API_KEY=gem-key-1234" in env_path.read_text()
    assert _mode(env_path) == 0o640
    assert env_path.stat().st_gid == gid


# --- set_vars: value and key validation -----------------------------------


@pytest.mark.parametrize("bad", ["a\nINJECTED=1", "a\rINJECTED=1", "a b", "a\x85b", "a\x00b"])
def test_set_vars_rejects_line_breaks_and_nul(tmp_path: Path, bad: str) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("KEEP=1\n")
    with pytest.raises(ValueError, match="FINDAJOB_AUTH_PASS"):
        env_file.set_vars(env_path, {"FINDAJOB_AUTH_PASS": bad})
    assert env_path.read_text() == "KEEP=1\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == [".env"]


def test_set_vars_validates_every_value_before_writing(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    with pytest.raises(ValueError):
        env_file.set_vars(env_path, {"GOOD": "ok", "BAD": "x\ny"})
    assert not env_path.exists()


@pytest.mark.parametrize("bad_key", ["", "1ABC", "A B", "A=B", "# A", "A\nB"])
def test_set_vars_rejects_invalid_keys(tmp_path: Path, bad_key: str) -> None:
    with pytest.raises(ValueError):
        env_file.set_vars(tmp_path / ".env", {bad_key: "v"})


def test_check_value_accepts_ordinary_secrets() -> None:
    env_file.check_value("K", "p@ss w0rd=with#symbols'\"")


# --- set_vars: merge semantics --------------------------------------------


def test_set_vars_replaces_existing_key_and_keeps_other_lines(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("# header comment\nOPENROUTER_API_KEY=or\n\nGEMINI_API_KEY=old\nNTFY_TOPIC=t\n")
    env_file.set_vars(env_path, {"GEMINI_API_KEY": "new"})
    assert env_path.read_text() == ("# header comment\nOPENROUTER_API_KEY=or\n\nGEMINI_API_KEY=new\nNTFY_TOPIC=t\n")


def test_set_vars_appends_missing_key(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("A=1")  # no trailing newline
    env_file.set_vars(env_path, {"B": "2"})
    assert env_path.read_text() == "A=1\nB=2\n"


def test_set_vars_matches_keys_exactly_and_ignores_comments(tmp_path: Path) -> None:
    """A comment that mentions the key, or a key that shares its prefix, is left alone."""
    env_path = tmp_path / ".env"
    original = (
        "# FINDAJOB_AUTH_PASS is written by the onboarding auth step\n"
        "# FINDAJOB_AUTH_PASS=\n"
        "FINDAJOB_AUTH_PASS_HINT=keep-me\n"
        "FINDAJOB_AUTH_PASS=old\n"
    )
    env_path.write_text(original)
    env_file.set_vars(env_path, {"FINDAJOB_AUTH_PASS": "new-password"})
    assert env_path.read_text() == (
        "# FINDAJOB_AUTH_PASS is written by the onboarding auth step\n"
        "# FINDAJOB_AUTH_PASS=\n"
        "FINDAJOB_AUTH_PASS_HINT=keep-me\n"
        "FINDAJOB_AUTH_PASS=new-password\n"
    )


def test_set_vars_matches_keys_the_way_the_loader_reads_them(tmp_path: Path) -> None:
    """``KEY = value`` with spaces is the same key to paths.load_env, so it is replaced."""
    env_path = tmp_path / ".env"
    env_path.write_text("  GEMINI_API_KEY = old\n")
    env_file.set_vars(env_path, {"GEMINI_API_KEY": "new"})
    assert env_path.read_text() == "GEMINI_API_KEY=new\n"


def test_set_vars_collapses_duplicate_definitions(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("K=1\nOTHER=x\nK=2\n")
    env_file.set_vars(env_path, {"K": "3"})
    assert env_path.read_text() == "K=3\nOTHER=x\n"


def test_set_vars_none_removes_key(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("GEMINI_API_KEY=old\nOTHER=x\n")
    env_file.set_vars(env_path, {"GEMINI_API_KEY": None})
    assert env_path.read_text() == "OTHER=x\n"


def test_set_vars_none_for_absent_key_is_a_no_op_on_content(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("OTHER=x\n")
    env_file.set_vars(env_path, {"GEMINI_API_KEY": None})
    assert env_path.read_text() == "OTHER=x\n"
