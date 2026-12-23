"""User-rule provenance and the remove gate (#1406).

``findajob.user_rules`` lists the title rules a user added (``hard_rejects.operator_added``),
removes one through a single gate, and records each add and removal as a ``config_changes``
row. The adds come from "Hide jobs like this" on the job page and from the board's exclusion
form; both are driven here through their routes.
"""

from __future__ import annotations

import re
import sqlite3
import typing
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from findajob import config_loader, paths, user_rules
from findajob.config_loader import ConfigError
from findajob.web.app import create_app
from tests.job_page_seed import make_base, seed_job

AUTO = r"\bfront\s+desk\b"
SPAM = r"\bwork\s+from\s+home\b"
MINE_A = r"\boperations\s+coordinator\b"
MINE_B = r"\boffice\s+manager\b"

RULES_TEXT = f"""hard_rejects:
  spam:
    - '{SPAM}'
  auto_added:
    - '{AUTO}'
  operator_added:
    - '{MINE_A}'
    - '{MINE_B}'
"""

PROFILE_TEXT = "## Target Role(s)\nOperations\n\n## Excluded Categories\nNone yet.\n"


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A base dir whose rules file, profile and ``paths.BASE`` all point into tmp_path."""
    monkeypatch.setattr(paths, "BASE", str(tmp_path))
    monkeypatch.setattr(config_loader, "_RULES_PATH", tmp_path / "config" / "prefilter_rules.yaml")
    monkeypatch.setattr(config_loader, "_PROFILE_PATH", tmp_path / "candidate_context" / "profile.md")
    config_loader._reset_cache()
    root = make_base(tmp_path, monkeypatch)
    profile = tmp_path / "candidate_context" / "profile.md"
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text(PROFILE_TEXT)
    return root


@pytest.fixture()
def rules(base: Path) -> Path:
    path = base / "config" / "prefilter_rules.yaml"
    path.write_text(RULES_TEXT)
    return path


@pytest.fixture()
def conn(base: Path) -> typing.Iterator[sqlite3.Connection]:
    c = sqlite3.connect(base / "pipeline.db")
    c.row_factory = sqlite3.Row
    yield c
    c.close()


@pytest.fixture()
def client(base: Path) -> TestClient:
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, follow_redirects=False, headers={"HX-Request": "true"})


def _changes(base: Path) -> list[sqlite3.Row]:
    c = sqlite3.connect(base / "pipeline.db")
    c.row_factory = sqlite3.Row
    try:
        return c.execute("SELECT lever, changed_by, change_summary FROM config_changes ORDER BY id").fetchall()
    finally:
        c.close()


def _operator_added(rules: Path) -> list[str]:
    return (yaml.safe_load(rules.read_text()) or {}).get("hard_rejects", {}).get("operator_added", [])


# ── listing ────────────────────────────────────────────────────────────────────


def test_title_rules_lists_operator_added_only(rules: Path) -> None:
    assert [r.pattern for r in user_rules.title_rules()] == [MINE_A, MINE_B]


def test_title_rules_is_empty_without_a_file_or_category(base: Path) -> None:
    assert user_rules.title_rules() == []
    (base / "config" / "prefilter_rules.yaml").write_text(f"hard_rejects:\n  auto_added:\n    - '{AUTO}'\n")
    assert user_rules.title_rules() == []


def test_the_id_is_sixteen_hex_characters_and_stable(rules: Path) -> None:
    first = user_rules.title_rules()
    second = user_rules.title_rules()
    assert first == second
    assert all(re.fullmatch(r"[0-9a-f]{16}", r.id) for r in first)
    assert len({r.id for r in first}) == 2
    assert all(r.pattern not in r.id for r in first)


# ── the remove gate ────────────────────────────────────────────────────────────


def test_remove_deletes_the_pattern_records_one_row_and_keeps_other_categories(
    base: Path, rules: Path, conn: sqlite3.Connection
) -> None:
    rule = user_rules.title_rules()[0]
    assert user_rules.request_remove_title_rule(conn, rule.id).status == "done"
    data = yaml.safe_load(rules.read_text())["hard_rejects"]
    assert data["operator_added"] == [MINE_B]
    assert data["auto_added"] == [AUTO] and data["spam"] == [SPAM]
    rows = _changes(base)
    assert [(r["lever"], r["changed_by"], r["change_summary"]) for r in rows] == [
        ("prefilter_rules", "user_rule_undo", f"removed your title rule: {MINE_A}")
    ]


def test_a_second_remove_and_an_unknown_id_are_gone_and_record_nothing(
    base: Path, rules: Path, conn: sqlite3.Connection
) -> None:
    rule = user_rules.title_rules()[0]
    assert user_rules.request_remove_title_rule(conn, rule.id).status == "done"
    assert user_rules.request_remove_title_rule(conn, rule.id).status == "gone"
    assert user_rules.request_remove_title_rule(conn, "0123456789abcdef").status == "gone"
    assert len(_changes(base)) == 1


def test_the_pattern_only_hash_of_an_auto_added_rule_is_not_its_id(
    base: Path, rules: Path, conn: sqlite3.Connection
) -> None:
    auto_id = user_rules._rule_id(AUTO)
    assert user_rules.request_remove_title_rule(conn, auto_id).status == "gone"
    assert AUTO in rules.read_text()
    assert _changes(base) == []


@pytest.mark.parametrize(
    "error,status", [(config_loader.RuleNotFound, "gone"), (ConfigError, "not_saved")], ids=["gone", "unreadable"]
)
def test_what_a_config_error_from_the_remover_answers(
    base: Path,
    rules: Path,
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    error: type[Exception],
    status: str,
) -> None:
    def refuse(*_a: object, **_kw: object) -> typing.NoReturn:
        raise error("no")

    monkeypatch.setattr(config_loader, "remove_prefilter_title_pattern", refuse)
    assert user_rules.request_remove_title_rule(conn, user_rules.title_rules()[0].id).status == status
    assert _changes(base) == []
    assert not conn.in_transaction


def test_an_os_error_from_the_remover_propagates_and_records_nothing(
    base: Path, rules: Path, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_kw: object) -> typing.NoReturn:
        raise OSError("disk")

    monkeypatch.setattr(config_loader, "remove_prefilter_title_pattern", boom)
    with pytest.raises(OSError):
        user_rules.request_remove_title_rule(conn, user_rules.title_rules()[0].id)
    assert _changes(base) == []
    assert MINE_A in rules.read_text()
    assert not conn.in_transaction


def test_a_non_sqlite_error_in_the_restore_still_removes_and_records(
    base: Path, rules: Path, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_kw: object) -> typing.NoReturn:
        raise RuntimeError("odd")

    monkeypatch.setattr(user_rules.title_rule_audit, "after_rule_removed", boom)
    result = user_rules.request_remove_title_rule(conn, user_rules.title_rules()[0].id)
    assert (result.status, result.restored) == ("done", 0)
    assert MINE_A not in rules.read_text()
    assert [x["changed_by"] for x in _changes(base)] == ["user_rule_undo"]
    assert not conn.in_transaction


def test_a_failed_history_write_on_undo_still_answers_done(
    base: Path, rules: Path, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_kw: object) -> typing.NoReturn:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(user_rules, "record_lever", boom)
    rule = user_rules.title_rules()[0]
    assert user_rules.request_remove_title_rule(conn, rule.id).status == "done"
    assert MINE_A not in rules.read_text() and MINE_B in rules.read_text()
    assert _changes(base) == []
    events = (base / "events.jsonl").read_text()
    assert "user_rule_provenance_failed" in events and "database is locked" not in events
    assert user_rules.request_remove_title_rule(conn, rule.id).status == "gone"


def test_a_padded_hand_edited_rule_is_listed_stripped_and_can_be_undone(
    base: Path, rules: Path, conn: sqlite3.Connection
) -> None:
    padded = r"\bdock\s+supervisor\b"
    rules.write_text(f"hard_rejects:\n  operator_added:\n    - '  {padded} '\n    - '   '\n    - '{MINE_A}'\n")
    listed = user_rules.title_rules()
    assert [r.pattern for r in listed] == [padded, MINE_A]
    assert listed[0].id == user_rules._rule_id(padded)
    assert user_rules.request_remove_title_rule(conn, listed[0].id).status == "done"
    assert [r.pattern for r in user_rules.title_rules()] == [MINE_A]
    assert [x["changed_by"] for x in _changes(base)] == ["user_rule_undo"]


def test_a_padded_copy_of_a_rule_is_listed_once_and_one_undo_removes_both(
    base: Path, rules: Path, conn: sqlite3.Connection
) -> None:
    rules.write_text(f"hard_rejects:\n  operator_added:\n    - ' {MINE_A} '\n    - '{MINE_A}'\n")
    listed = user_rules.title_rules()
    assert [r.pattern for r in listed] == [MINE_A]
    assert user_rules.request_remove_title_rule(conn, listed[0].id).status == "done"
    assert user_rules.title_rules() == []
    assert MINE_A not in rules.read_text()


# ── Hide jobs like this (job page) ─────────────────────────────────────────────


def _hide(client: TestClient, **data: str):
    return client.post("/jobs/fp/hide-like-this", data=data)


def test_hiding_by_title_records_one_user_hide_rule_row(client: TestClient, base: Path) -> None:
    (base / "config" / "prefilter_rules.yaml").write_text("hard_rejects:\n  operator_added: []\n")
    seed_job(base, stage="scored")
    r = _hide(client, choice="title", pattern=MINE_A)
    assert r.headers["location"] == "/jobs/fp/?done=hidden#actions"
    rows = _changes(base)
    assert [(x["lever"], x["changed_by"], x["change_summary"]) for x in rows] == [
        ("prefilter_rules", "user_hide_rule", f"added your title rule: {MINE_A}")
    ]
    assert [x.pattern for x in user_rules.title_rules()] == [MINE_A]


def test_hiding_a_title_that_is_already_a_rule_records_nothing(client: TestClient, base: Path, rules: Path) -> None:
    seed_job(base, stage="scored")
    r = _hide(client, choice="title", pattern=f"  {MINE_A}  ")
    assert r.headers["location"] == "/jobs/fp/?done=hidden#actions"
    assert _changes(base) == []


@pytest.mark.parametrize("pattern", ["(unclosed", "a|", ""])
def test_a_failed_title_add_records_nothing(client: TestClient, base: Path, rules: Path, pattern: str) -> None:
    seed_job(base, stage="scored")
    before = rules.read_text()
    r = _hide(client, choice="title", pattern=pattern)
    assert "action_error=" in r.headers["location"]
    assert _changes(base) == [] and rules.read_text() == before


def test_a_write_error_on_title_add_records_nothing(
    client: TestClient, base: Path, rules: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_kw: object) -> typing.NoReturn:
        raise OSError("read-only")

    monkeypatch.setattr("tempfile.mkstemp", boom)
    seed_job(base, stage="scored")
    r = _hide(client, choice="title", pattern=r"\bdock\s+supervisor\b")
    assert r.headers["location"] == "/jobs/fp/?action_error=hide_failed#actions"
    assert _changes(base) == []


def test_hiding_by_description_records_one_profile_row(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored")
    r = _hide(client, choice="describe", sentence="Night shifts\nin a   warehouse")
    assert r.headers["location"] == "/jobs/fp/?done=hidden#actions"
    rows = _changes(base)
    assert [(x["lever"], x["changed_by"], x["change_summary"]) for x in rows] == [
        ("profile", "user_hide_rule", "added your exclusion: Night shifts in a warehouse")
    ]


def test_hiding_a_sentence_already_there_records_nothing(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored")
    _hide(client, choice="describe", sentence="Night shifts in a warehouse")
    again = _hide(client, choice="describe", sentence="Night shifts in a warehouse")
    assert again.headers["location"] == "/jobs/fp/?done=hidden#actions"
    assert len(_changes(base)) == 1


def test_a_failed_provenance_write_keeps_the_success_answer(
    client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (base / "config" / "prefilter_rules.yaml").write_text("hard_rejects:\n  operator_added: []\n")

    def boom(*_a: object, **_kw: object) -> typing.NoReturn:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(user_rules, "record_lever", boom)
    seed_job(base, stage="scored")
    r = _hide(client, choice="title", pattern=MINE_A)
    assert r.headers["location"] == "/jobs/fp/?done=hidden#actions"
    assert [x.pattern for x in user_rules.title_rules()] == [MINE_A]
    assert _changes(base) == []
    events = (base / "events.jsonl").read_text()
    assert "user_rule_provenance_failed" in events and "database is locked" not in events


# ── the board's exclusion form ─────────────────────────────────────────────────


def _exclude(client: TestClient, **data: str):
    return client.post("/board/jobs/fp/exclude", data=data)


def test_exclude_by_title_records_one_user_hide_rule_row(client: TestClient, base: Path) -> None:
    (base / "config" / "prefilter_rules.yaml").write_text("hard_rejects:\n  operator_added: []\n")
    seed_job(base, stage="scored")
    r = _exclude(client, locus="title", pattern=f" {MINE_B} ")
    assert r.status_code == 200
    rows = _changes(base)
    assert [(x["lever"], x["changed_by"], x["change_summary"]) for x in rows] == [
        ("prefilter_rules", "user_hide_rule", f"added your title rule: {MINE_B}")
    ]


def test_exclude_by_title_of_an_existing_rule_or_a_bad_pattern_records_nothing(
    client: TestClient, base: Path, rules: Path
) -> None:
    seed_job(base, stage="scored")
    assert _exclude(client, locus="title", pattern=MINE_A).status_code == 200  # duplicate: the form shows an error
    assert _exclude(client, locus="title", pattern="(unclosed").status_code == 200
    assert _exclude(client, locus="title", pattern="").status_code == 200
    assert _changes(base) == []


def test_exclude_by_jd_records_one_profile_row_and_a_duplicate_records_none(client: TestClient, base: Path) -> None:
    seed_job(base, stage="scored")
    assert _exclude(client, locus="jd", entry="Night shifts in a warehouse").status_code == 200
    assert _exclude(client, locus="jd", entry="Night shifts in a warehouse").status_code == 200
    rows = _changes(base)
    assert [(x["lever"], x["changed_by"], x["change_summary"]) for x in rows] == [
        ("profile", "user_hide_rule", "added your exclusion: Night shifts in a warehouse")
    ]


def test_exclude_with_a_failed_write_records_nothing(client: TestClient, base: Path) -> None:
    (base / "candidate_context" / "profile.md").write_text("## Identity\nA person.\n")  # no Excluded Categories
    seed_job(base, stage="scored")
    assert _exclude(client, locus="jd", entry="Night shifts").status_code == 200
    assert _changes(base) == []
