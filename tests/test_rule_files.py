"""A rule file the scorer cannot use is refused by every writer and reported when it is there (#1420)."""

from __future__ import annotations

import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import config_loader, rule_files
from findajob.rule_files import EXCLUDED_EMPLOYERS, TITLE_RULES, Problem, problem_in
from tests.job_page_seed import client_for, make_base, seed_job
from tests.plain_copy import assert_plain
from tests.test_health_check_search_pause import _run as run_health_check
from tests.test_onboarding_finalize_402 import _prepare_finalize_ready_session
from tests.test_onboarding_injector import _MIN_FILES
from tests.test_triage_free_mode import _Harness

HX = {"HX-Request": "true"}
GOOD = "hard_rejects:\n  a:\n    - 'dock'\n"
# Each compiles alone and breaks the joined set.
INLINE_FLAG = "hard_rejects:\n  a:\n    - 'crane'\n    - '(?i)dock'\n    - 'forklift'\n"
SAME_GROUP = "hard_rejects:\n  a:\n    - '(?P<x>crane)'\n  b:\n    - 'forklift'\n    - '(?P<x>dock)'\n"
BROKEN = {"inline flag": (INLINE_FLAG, "(?i)dock"), "same group": (SAME_GROUP, "(?P<x>dock)")}
BAD_LIST = "exact: []\nregex:\n  - 'Acme'\n  - '(?i)Beta'\n"

each_broken = pytest.mark.parametrize(("text", "rule"), BROKEN.values(), ids=BROKEN.keys())


@pytest.fixture()
def files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str | None, str | None], Path]:
    """Point the scorer at ``tmp_path/config`` and write the two rule files there (``None``: absent)."""
    cfg = tmp_path / "config"
    cfg.mkdir(exist_ok=True)
    monkeypatch.setattr(config_loader, "_RULES_PATH", tmp_path / TITLE_RULES)
    monkeypatch.setattr(config_loader, "_EXCLUDED_EMPLOYERS_PATH", tmp_path / EXCLUDED_EMPLOYERS)

    def write(rules: str | None = None, employers: str | None = None) -> Path:
        for name, text in ((TITLE_RULES, rules), (EXCLUDED_EMPLOYERS, employers)):
            if text is not None:
                (tmp_path / name).write_text(text, encoding="utf-8")
        config_loader._reset_cache()
        return tmp_path

    return write


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files) -> Path:
    from findajob import openrouter_credits
    from findajob.web import update_check

    monkeypatch.setattr(openrouter_credits, "credit_lookup", lambda: None)
    monkeypatch.setattr(update_check, "update_banner_state", lambda request, background_tasks: None)
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def client(base: Path) -> TestClient:
    return client_for(base)


# ── The check itself ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("text", ["", "# only a comment\n", GOOD, "hard_rejects: {}\n", "context_suppressors: []\n"])
def test_a_usable_file_has_no_problem(text: str) -> None:
    assert problem_in(TITLE_RULES, text) is None


@each_broken
def test_the_rule_that_breaks_the_joined_set_is_named(text: str, rule: str) -> None:
    assert problem_in(TITLE_RULES, text) == Problem(TITLE_RULES, entry=rule)


@pytest.mark.parametrize(
    ("text", "entry", "line"),
    [
        ("hard_rejects:\n  a: ['ok', '(', '[']\n", "(", None),
        ("hard_rejects:\n  a: ['ok']\ncontext_suppressors: ['(?P<x>a)', '(?P<x>b)', '(']\n", "(", None),
        (
            "hard_rejects:\n  a: ['ok']\nrule_exceptions:\n  - {category: a, pattern: ok, except: ['(?i)z', '(']}\n",
            "(?i)z",
            None,
        ),
        ("hard_rejects:\n  a: ['a{99999999999}']\n", "a{99999999999}", None),  # OverflowError, not re.error
        ("hard_rejects:\n  a:\n    - 'ok'\n   - bad\n", None, 4),
        ("hard_rejects:\n", None, None),
        ("hard_rejects: 'not a mapping'\n", None, None),
        ("just text\n", None, None),
        ("hard_rejects: 2026-99-99\n", None, None),  # ValueError from the YAML reader
    ],
)
def test_what_can_be_named_is_named(text: str, entry: str | None, line: int | None) -> None:
    assert problem_in(TITLE_RULES, text) == Problem(TITLE_RULES, entry=entry, line=line)


def test_the_first_breaking_rule_is_found_in_a_long_list() -> None:
    rules = [f"word{i}" for i in range(200)]
    for at in (0, 1, 99, 198, 199):
        patterns = [*rules[:at], "(?P<x>one)", *rules[at:], "(?P<x>two)", "(?P<x>three)"]
        text = "hard_rejects:\n  a:\n" + "".join(f"    - '{p}'\n" for p in patterns)
        assert problem_in(TITLE_RULES, text) == Problem(TITLE_RULES, entry="(?P<x>two)")


# Each makes the YAML reader or the regex compiler raise something other than its own error.
ODD = {
    "huge repeat": b"hard_rejects:\n  a: ['a{99999999999}']\nregex: ['a{99999999999}']\n",
    "flags that exclude each other": b"hard_rejects:\n  a: ['(?a)(?u)dock']\nregex: ['(?a)(?u)dock']\n",
    "huge repeat in a suppressor": b"hard_rejects:\n  a: ['dock']\ncontext_suppressors: ['a{99999999999}']\n",
    "excluding flags in a suppressor": b"hard_rejects:\n  a: ['dock']\ncontext_suppressors: ['(?a)(?u)x']\n",
    "impossible date": b"hard_rejects: 2026-99-99\n",
    "bad tag": b"hard_rejects: !!bool foo\n",
    "empty number": b"hard_rejects: !!int ''\n",
    "latin-1": b"hard_rejects:\n  a: ['caf\xe9']\n",
    "deep nesting": b"hard_rejects: " + b"[" * 3000,
}
PLAIN = [GOOD, INLINE_FLAG, SAME_GROUP, BAD_LIST, "hard_rejects:\n", "regex: x\n", "a: [\n", "", "\t", "\f\n", "\xa0"]


@pytest.mark.parametrize("content", [*(t.encode() for t in PLAIN), *ODD.values()])
def test_the_check_agrees_with_the_loaders_scoring_uses(files, content: bytes) -> None:
    root = files()
    for name, load in (
        (TITLE_RULES, config_loader.load_title_rules),
        (EXCLUDED_EMPLOYERS, config_loader.load_excluded_employers),
    ):
        (root / name).write_bytes(content)
        try:
            load()
            loads = True
        except config_loader.ConfigError:  # anything else fails the test: callers catch only this
            loads = False
        assert (name not in {p.file for p in rule_files.broken()}) is loads, name


@pytest.mark.parametrize("content", ODD.values(), ids=ODD.keys())
def test_an_odd_file_is_reported_everywhere_and_breaks_no_page(client, base, monkeypatch, files, content) -> None:
    (files() / TITLE_RULES).write_bytes(content)
    (base / "candidate_context").mkdir(exist_ok=True)
    (base / "candidate_context" / "profile.md").write_text("## Target Roles\n\nDock Manager\n")
    assert rule_files.CARD_TITLE in client.get("/next/").text
    for url in ("/learned/", "/board/filter-proposals/"):
        assert "can&#39;t read your title rules right now" in client.get(url).text
    assert "ERROR: findajob can't read your title rules" in run_health_check(monkeypatch, base, [])


@pytest.mark.parametrize("name", [n for n in ODD if n != "latin-1"])
def test_config_refuses_an_odd_file(client, files, name: str) -> None:
    files(GOOD)
    answer = client.post(f"/config/files/{TITLE_RULES}", data={"content": ODD[name].decode()}, headers=HX)
    assert answer.status_code == 200
    assert "Not saved, and the file hasn&#39;t changed." in answer.text
    assert config_loader._RULES_PATH.read_text() == GOOD


@pytest.mark.parametrize("pattern", ["a{99999999999}", "(?a)(?u)x"])
def test_an_odd_pattern_from_the_user_is_answered_not_a_crash(client, base, files, pattern: str) -> None:
    files(GOOD)
    seed_job(base)
    _seed_suggestion(base)
    assert client.post("/jobs/fp/hide-like-this", data={"choice": "title", "pattern": pattern}).status_code == 200
    assert client.post("/board/jobs/fp/exclude", data={"locus": "title", "pattern": pattern}, headers=HX).is_success
    answer = client.post("/board/filter-proposals/1/apply", data={"pattern": pattern}, headers=HX)
    assert answer.status_code == 200
    assert (base / TITLE_RULES).read_text() == GOOD


def test_a_suggested_rule_is_not_blamed_for_a_file_that_cannot_be_decoded(client, base, files) -> None:
    (files() / TITLE_RULES).write_bytes(ODD["latin-1"])
    _seed_suggestion(base)
    answer = client.post("/board/filter-proposals/1/apply", data={"pattern": "clerk"}, headers=HX)
    assert "it couldn&#39;t add this one" in answer.text
    with sqlite3.connect(base / "pipeline.db") as conn:
        assert conn.execute("SELECT status FROM filter_proposals").fetchone() == ("pending",)
        assert conn.execute("SELECT COUNT(*) FROM config_changes").fetchone() == (0,)


def test_a_failed_write_is_not_blamed_on_the_suggested_rule(client, base, monkeypatch, files) -> None:
    from findajob import filter_proposals

    def full(*a, **kw):
        raise OSError("disk full")

    files(GOOD)
    _seed_suggestion(base)
    monkeypatch.setattr(filter_proposals, "add_prefilter_title_pattern", full)
    with pytest.raises(OSError, match="disk full"):
        client.post("/board/filter-proposals/1/apply", data={"pattern": "clerk"}, headers=HX)


def test_a_rule_can_be_added_to_a_blank_file(files) -> None:
    files("\t")
    config_loader.add_prefilter_title_pattern("crane")
    assert config_loader.load_title_rules()[0].search("crane")


def test_the_excluded_employers_list_is_checked_too(files) -> None:
    files(GOOD, BAD_LIST)
    with pytest.raises(config_loader.ConfigError):
        config_loader.load_excluded_employers()
    assert rule_files.broken() == (Problem(EXCLUDED_EMPLOYERS, entry="(?i)Beta"),)
    assert not rule_files.title_rules_broken()


def test_missing_files_are_fine_and_unreadable_ones_are_not(files) -> None:
    root = files()
    assert rule_files.broken() == ()
    (root / TITLE_RULES).write_bytes(b"hard_rejects:\n  a: ['\xff\xfe']\n")
    (root / EXCLUDED_EMPLOYERS).mkdir()
    assert rule_files.broken() == (Problem(TITLE_RULES), Problem(EXCLUDED_EMPLOYERS))


def _seed_suggestion(base: Path) -> None:
    with sqlite3.connect(base / "pipeline.db") as conn:
        conn.execute("INSERT INTO filter_proposals (id, pattern, pattern_norm) VALUES (1, 'clerk', 'clerk')")


# ── The writers ───────────────────────────────────────────────────────────────


@each_broken
@pytest.mark.parametrize("before", [GOOD, None])
def test_config_refuses_a_broken_rule_set(client, base, files, text: str, rule: str, before: str | None) -> None:
    files(before)
    answer = client.post(f"/config/files/{TITLE_RULES}", data={"content": text}, headers=HX)
    assert answer.status_code == 200
    assert 'data-outcome="error"' in answer.text
    assert "Not saved, and the file hasn&#39;t changed. findajob can&#39;t use this rule: " in answer.text
    assert rule.replace("<", "&lt;").replace(">", "&gt;") in answer.text
    path = base / TITLE_RULES
    assert (path.read_text() if path.exists() else None) == before


def test_config_names_the_line_of_bad_yaml(client, files) -> None:
    files(GOOD)
    answer = client.post(f"/config/files/{TITLE_RULES}", data={"content": "a:\r\n  - 'b'\r\n - c\r\n"}, headers=HX)
    assert "can&#39;t read line 3." in answer.text


def test_config_refuses_a_broken_employer_list(client, base, files) -> None:
    files(GOOD, "exact: []\nregex: []\n")
    answer = client.post(f"/config/files/{EXCLUDED_EMPLOYERS}", data={"content": BAD_LIST}, headers=HX)
    assert "findajob can&#39;t use this entry: (?i)Beta" in answer.text
    assert (base / EXCLUDED_EMPLOYERS).read_text() == "exact: []\nregex: []\n"


def test_config_saves_good_rules_and_other_files_unchecked(client, base, files) -> None:
    files("hard_rejects:\n  a: ['crane']\n")
    assert config_loader.load_title_rules()[0].search("dock") is None
    assert (
        'data-outcome="success"' in client.post(f"/config/files/{TITLE_RULES}", data={"content": GOOD}, headers=HX).text
    )
    assert config_loader.load_title_rules()[0].search("dock")  # this process reads the new rules
    client.post("/config/files/config/feed_urls.txt", data={"content": "hard_rejects: ["}, headers=HX)
    assert (base / "config/feed_urls.txt").read_text() == "hard_rejects: ["


def test_the_employer_settings_refuse_entries_that_break_together(files) -> None:
    root = files(None, "exact: []\nregex: []\n")
    with pytest.raises(config_loader.ConfigError, match=r"can't use this entry: \(\?i\)Beta"):
        config_loader.save_excluded_employers((), ("Acme", "(?i)Beta"))
    with pytest.raises(config_loader.ConfigError):
        config_loader.save_excluded_employers((), ("a{99999999999}",))
    assert (root / EXCLUDED_EMPLOYERS).read_text() == "exact: []\nregex: []\n"


@each_broken
def test_the_injector_writes_nothing_and_tests_no_key(tmp_path, monkeypatch, text: str, rule: str) -> None:
    from findajob.onboarding import RulesUnusable, inject, injector

    def no_test(*a, **kw):
        raise AssertionError("a key was tested")

    monkeypatch.setattr(injector, "verify_openrouter_key", no_test)
    with pytest.raises(RulesUnusable) as refused:
        inject(tmp_path, {**_MIN_FILES, "prefilter_rules.yaml": text}, openrouter_api_key="sk-made-up")
    assert refused.value.problem.entry == rule
    assert list(tmp_path.rglob("*")) == []


def test_finishing_onboarding_says_what_to_send_and_stays_open(base, monkeypatch) -> None:
    from findajob.onboarding.session_store import get_session, update_captured_blocks
    from findajob.web.app import create_app

    # The onboarding routes keep their sessions in data/pipeline.db.
    from tests.conftest import init_test_db

    db = base / "data" / "pipeline.db"
    init_test_db(db)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-made-up")
    (base / "config" / "roles").mkdir(exist_ok=True)
    sid = _prepare_finalize_ready_session(base)
    with sqlite3.connect(db) as conn:
        update_captured_blocks(conn, sid, {**_MIN_FILES, "prefilter_rules.yaml": INLINE_FLAG})
    app = create_app(companies_root=base / "companies", db_path=db, base_root=base)
    answer = TestClient(app, follow_redirects=False).post(f"/onboarding/interview/{sid}/finalize")
    assert answer.status_code == 400
    assert "Please write prefilter_rules.yaml again. This rule doesn&#39;t work: (?i)dock" in answer.text
    assert not (base / TITLE_RULES).exists()
    session = get_session(sqlite3.connect(db), sid)
    assert session is not None and session.completed_at is None


# ── A file that is already broken ─────────────────────────────────────────────


@pytest.mark.parametrize(("rules", "employers"), [(INLINE_FLAG, None), (None, BAD_LIST), (SAME_GROUP, BAD_LIST)])
def test_triage_scores_nothing_and_says_so_once(tmp_path, monkeypatch, files, rules, employers) -> None:
    files(rules, employers)
    h = _Harness(tmp_path, monkeypatch, n_jobs=3)
    checked: list[object] = []
    monkeypatch.setattr(h.orchestrator, "_run_title_rule_audit", lambda *a: checked.append(a))

    stages, manual = h.run(monkeypatch, {})

    broken = [f for f, text in ((TITLE_RULES, rules), (EXCLUDED_EMPLOYERS, employers)) if text]
    assert h.event("scoring_skipped") == [{"reason": "rules_unreadable", "remaining": 3, "files": broken}]
    assert (h.calls, h.null_retry_calls, checked, manual) == ([], 0, [], 0)
    assert set(stages.values()) == {"enriched"}
    assert "score_error" not in h.names()
    assert h.event("pipeline_complete")[-1]["scored"] == 0

    files(GOOD, "exact: []\nregex: []\n")
    stages, _ = h.run(monkeypatch, {})
    assert sorted(h.calls) == ["j1", "j2", "j3"]
    assert "enriched" not in stages.values()


def test_rescoring_by_hand_stops_before_the_first_job(tmp_path, monkeypatch, files, capsys) -> None:
    import scripts.rescore_all as rescore_all

    files(INLINE_FLAG)
    h = _Harness(tmp_path, monkeypatch, n_jobs=1)
    monkeypatch.setattr(rescore_all, "DB_PATH", str(h.db))
    monkeypatch.setattr(rescore_all, "PROFILE_PATH", str(tmp_path / "profile.md"))
    monkeypatch.setattr(rescore_all, "score_job", lambda *a, **kw: pytest.fail("a job was scored"))
    monkeypatch.setattr(sys, "argv", ["rescore_all.py"])
    with pytest.raises(SystemExit) as stopped:
        rescore_all.main()
    assert stopped.value.code == 1
    assert TITLE_RULES in capsys.readouterr().out


@pytest.mark.parametrize(
    ("rules", "employers", "names", "fixed"),
    [
        (INLINE_FLAG, None, "your title rules", "the rules are fixed"),
        (GOOD, BAD_LIST, "your list of excluded employers", "the list is fixed"),
        (SAME_GROUP, BAD_LIST, "your title rules or your list of excluded employers", "both are fixed"),
    ],
)
def test_the_health_check_reports_it_without_a_target_role(
    tmp_path, monkeypatch, files, rules, employers, names, fixed
) -> None:
    files(rules, employers)
    sent = run_health_check(monkeypatch, tmp_path, [])
    assert (
        f"ERROR: findajob can't read {names}, so it isn't scoring new jobs. They are kept, and get scored at the "
        f"next search after {fixed}. Next steps shows what to do." in sent
    )


def test_the_health_check_is_quiet_about_good_files(tmp_path, monkeypatch, files) -> None:
    files(GOOD, "exact: []\nregex: []\n")
    assert "can't read" not in run_health_check(monkeypatch, tmp_path, [])


def test_the_card_names_the_rule_and_leaves_after_a_good_save(client, files) -> None:
    files(INLINE_FLAG)
    page = client.get("/next/").text
    assert_plain(page)
    assert rule_files.CARD_TITLE in page
    assert "It can&#39;t read your title rules, the list that hides jobs by their title." in page
    assert "The rule it can&#39;t use: “(?i)dock”. New jobs are kept" in page
    assert "If you&#39;re not sure how, ask the person who runs your findajob." in page
    assert f'href="/config/files/{TITLE_RULES}"' in page
    assert "Fix the list" not in page

    client.post(f"/config/files/{TITLE_RULES}", data={"content": SAME_GROUP}, headers=HX)
    assert rule_files.CARD_TITLE in client.get("/next/").text  # a refused save changes nothing

    client.post(f"/config/files/{TITLE_RULES}", data={"content": GOOD}, headers=HX)
    assert rule_files.CARD_TITLE not in client.get("/next/").text


def test_two_broken_files_give_one_card(client, files) -> None:
    files("hard_rejects: [\n", BAD_LIST)
    page = client.get("/next/").text
    assert_plain(page)
    assert page.count(rule_files.CARD_TITLE) == 1
    assert "by their title, or your list of excluded employers." in page
    assert "The entry it can&#39;t use: “(?i)Beta”." in page
    assert "The rule it can" not in page
    assert "after both are fixed" in page
    for name in (TITLE_RULES, EXCLUDED_EMPLOYERS):
        assert f'href="/config/files/{name}"' in page


def test_a_rule_is_shown_as_text_and_cut_when_long(client, files) -> None:
    files("hard_rejects:\n  a: ['(<script>alert(1)</script>" + "x" * 300 + "']\n")
    page = client.get("/next/").text
    assert "<script>alert(1)" not in page
    assert "&lt;script&gt;alert(1)" in page
    assert "x" * 121 not in page


@pytest.mark.parametrize("text", [INLINE_FLAG, "hard_rejects: [\n"])
@pytest.mark.parametrize("url", ["/learned/", "/board/filter-proposals/"])
def test_the_rules_pages_do_not_say_no_rules(client, files, url: str, text: str) -> None:
    files(text)
    page = client.get(url).text
    assert "findajob can&#39;t read your title rules right now. Next steps has a button to fix them." in page
    assert "No rules hide jobs yet" not in page
    assert_plain(page)
    files(GOOD)
    assert "can&#39;t read your title rules" not in client.get(url).text


def test_a_new_pattern_is_not_blamed_for_a_file_that_was_broken(client, base, files) -> None:
    files(INLINE_FLAG)
    seed_job(base)
    words = "findajob can&#39;t read your title rules, so it couldn&#39;t add this one."
    assert words in client.post("/jobs/fp/hide-like-this", data={"choice": "title", "pattern": "clerk"}).text
    assert words in client.post("/board/jobs/fp/exclude", data={"locus": "title", "pattern": "clerk"}, headers=HX).text
    assert (base / TITLE_RULES).read_text() == INLINE_FLAG
