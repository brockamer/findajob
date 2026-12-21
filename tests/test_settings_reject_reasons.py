"""Tests for GET + POST /settings/reject-reasons/ (#490).

Covers Task 6 (GET renders current values), Task 7 (full UX — structural
presence checked via the stub/full template), and Task 8 (POST validate+save).
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from findajob import config_loader
from findajob.onboarding import mark_complete
from findajob.web.app import create_app


@pytest.fixture
def yaml_path(tmp_path: Path) -> Path:
    p = tmp_path / "reject_reasons.yaml"
    p.write_text("reasons:\n  - Skills Mismatch\n  - Geography\n")
    return p


@pytest.fixture
def client(tmp_path: Path, yaml_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    # 1. Point _REJECT_REASONS_PATH at the tmpdir YAML before create_app().
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", yaml_path)

    # 2. Minimal schema — settings routes don't query jobs/audit_log, but
    #    create_app wires the full router which may reference them transitively
    #    (e.g., the nav spend chip). Use the same minimal schema as the
    #    cache_and_chips fixture to avoid surprises.
    db = tmp_path / "pipeline.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE jobs ("
        "id TEXT PRIMARY KEY, fingerprint TEXT, title TEXT, company TEXT, "
        "stage TEXT, reject_reason TEXT, relevance_score INTEGER, "
        "fit_score REAL, probability_score REAL, interview_likelihood INTEGER, "
        "location TEXT, remote_status TEXT, known_contacts TEXT, "
        "comp_estimate TEXT, ai_notes TEXT, created_at TEXT, "
        "stage_updated TEXT, url TEXT, prep_folder_path TEXT"
        ")"
    )
    conn.execute(
        "CREATE TABLE audit_log ("
        "id INTEGER PRIMARY KEY, job_id TEXT, field_changed TEXT, "
        "old_value TEXT, new_value TEXT, changed_at TEXT, changed_by TEXT"
        ")"
    )
    conn.commit()
    conn.close()

    companies = tmp_path / "companies"
    companies.mkdir()

    # mark_complete must run BEFORE create_app so the onboarding flag is set.
    mark_complete(tmp_path)

    return TestClient(
        create_app(companies_root=companies, db_path=db, base_root=tmp_path), headers={"HX-Request": "true"}
    )


def test_get_renders_current_reasons(client: TestClient) -> None:
    """GET /settings/reject-reasons/ shows seeded reasons from the YAML."""
    resp = client.get("/settings/reject-reasons/")
    assert resp.status_code == 200
    assert "Skills Mismatch" in resp.text
    assert "Geography" in resp.text


def test_post_happy_path_writes_yaml_and_returns_partial(client: TestClient, yaml_path: Path) -> None:
    resp = client.post(
        "/settings/reject-reasons/",
        data={
            "row_count": "2",
            "reason_0": "Skills Mismatch",
            "title_signal_0": "on",
            "reason_1": "Wrong Domain",
        },
    )
    assert resp.status_code == 200
    assert "Saved" in resp.text
    body = yaml_path.read_text()
    assert "Skills Mismatch" in body
    assert "Wrong Domain" in body
    assert "title_signal_reasons" in body


def test_post_strips_empty_rows(client: TestClient, yaml_path: Path) -> None:
    """Empty rows in the form (user clicked Add but didn't type) are dropped."""
    resp = client.post(
        "/settings/reject-reasons/",
        data={
            "row_count": "3",
            "reason_0": "Real Reason",
            "reason_1": "",
            "reason_2": "  ",  # whitespace-only
        },
    )
    assert resp.status_code == 200
    assert "Saved" in resp.text
    body = yaml_path.read_text()
    assert "Real Reason" in body


def test_post_validation_error_does_not_write(client: TestClient, yaml_path: Path) -> None:
    original = yaml_path.read_text()
    resp = client.post(
        "/settings/reject-reasons/",
        data={"row_count": "1", "reason_0": "with,comma"},
    )
    assert resp.status_code == 200  # HTMX error partial returns 200
    assert "Could not save" in resp.text
    assert "comma" in resp.text.lower()
    assert yaml_path.read_text() == original  # File unchanged


def test_post_empty_after_strip_returns_validation_error(client: TestClient, yaml_path: Path) -> None:
    original = yaml_path.read_text()
    resp = client.post(
        "/settings/reject-reasons/",
        data={"row_count": "1", "reason_0": ""},
    )
    assert resp.status_code == 200
    assert "Could not save" in resp.text
    assert yaml_path.read_text() == original


def test_initial_rows_in_script_block_not_inline_x_data(client: TestClient) -> None:
    """Regression test for the Add Reason broken-on-first-deploy bug.

    The seed JSON for Alpine's `rows` array MUST live in a
    <script id="initial-rows" type="application/json"> block, NOT inline
    inside the x-data="..." attribute. tojson emits unescaped " inside
    the JSON; if that lands inline in a double-quoted x-data attribute,
    the browser closes the attribute at the first " of "text" and Alpine
    never sees addRow/removeRow — the Add Reason button does nothing.

    The script-block pattern is:
        <script id="initial-rows" type="application/json">{{ rows|tojson }}</script>
        <div x-data="{ rows: JSON.parse(document.getElementById('initial-rows').textContent), ... }">

    This test catches a regression to the broken inline form by asserting:
      1. The script block is present
      2. The x-data attribute does not contain a literal `[{` (which is
         the start of the inlined JSON array — the broken-form smoking gun)
    """
    resp = client.get("/settings/reject-reasons/")
    assert resp.status_code == 200
    body = resp.text

    # Pin: JSON seed lives in a script block.
    assert '<script id="initial-rows" type="application/json">' in body, (
        "Initial rows must be in a <script type=application/json> block, "
        "not inline in x-data — see test docstring for the bug class."
    )
    # Pin: x-data does not contain inlined JSON array.
    # Find the x-data attribute and verify no [{ in its value.
    import re

    match = re.search(r'x-data\s*=\s*"([^"]*)"', body)
    assert match, "x-data attribute not found"
    x_data_value = match.group(1)
    assert "[{" not in x_data_value, f"x-data must not contain inline JSON array. Got: {x_data_value!r}"


# ── What each reason means for what findajob learns (#1337) ──────────────────

_LEARNING_BANNED = (
    re.compile(r"(?<![\w])[+\-−]\d"),
    re.compile(r"\d\.\d"),
    re.compile(r"/10"),
    re.compile(r"shadow|would-score|would score|loop|evidence|scope", re.IGNORECASE),
)
_UNANSWERED_LINE = "Answer this so findajob knows what to learn from it."


def _question_block(html: str) -> str:
    """The text between the markers with class attributes removed (shared CSS uses ``shadow-sm``)."""
    match = re.search(r"<!-- answer-question -->(.*?)<!-- /answer-question -->", html, re.DOTALL)
    assert match, "answer-question markers not found"
    return re.sub(r'\sclass="[^"]*"', "", match.group(1))


def _initial_rows(html: str) -> list[dict]:
    match = re.search(r'<script id="initial-rows" type="application/json">(.*?)</script>', html, re.DOTALL)
    assert match
    return json.loads(match.group(1))


@pytest.fixture
def custom_reason_yaml(yaml_path: Path) -> Path:
    yaml_path.write_text("reasons:\n  - Skills Mismatch\n  - Geography\n  - Wrong Domain\n")
    return yaml_path


def test_get_asks_what_you_are_saying_no_to(client: TestClient) -> None:
    resp = client.get("/settings/reject-reasons/")
    assert resp.status_code == 200
    block = _question_block(resp.text)
    print("SETTINGS QUESTION BLOCK:", re.sub(r"\s+", " ", block))
    assert "what are you saying no to?" in block
    for label in ("The kind of job", "The company", "Just this posting"):
        assert label in block
    for value in ("role", "company", "none"):
        assert f'value="{value}"' in block
    assert ":name=\"'answer_' + i\"" in block
    for pattern in _LEARNING_BANNED:
        assert not pattern.search(block), f"copy rule {pattern.pattern!r} broken in the question block"
    assert "scope" not in resp.text.lower()
    assert "ignores" not in resp.text.lower()


def test_get_rows_carry_the_answer(client: TestClient, custom_reason_yaml: Path) -> None:
    resp = client.get("/settings/reject-reasons/")
    rows = {r["text"]: r for r in _initial_rows(resp.text)}
    assert rows["Skills Mismatch"]["answer"] == "role"
    assert rows["Geography"]["answer"] == "none"
    assert rows["Wrong Domain"]["answer"] == ""
    assert '"answer": "role"' in resp.text or '"answer":"role"' in resp.text


def test_get_explicit_entry_wins_over_default(client: TestClient, yaml_path: Path) -> None:
    yaml_path.write_text(
        "reasons:\n  - Skills Mismatch\n  - Wrong Domain\n"
        "scorer_scope:\n  Skills Mismatch: company\n  Wrong Domain: role\n"
    )
    rows = {r["text"]: r for r in _initial_rows(client.get("/settings/reject-reasons/").text)}
    assert rows["Skills Mismatch"]["answer"] == "company"
    assert rows["Wrong Domain"]["answer"] == "role"


def test_unanswered_line_shows_only_for_unanswered_reasons(client: TestClient, custom_reason_yaml: Path) -> None:
    """The line is one element bound to 'no answer yet', and only the custom reason has none."""
    resp = client.get("/settings/reject-reasons/")
    block = _question_block(resp.text)
    assert block.count(_UNANSWERED_LINE) == 1
    line_element = re.search(r"<p[^>]*>\s*" + re.escape(_UNANSWERED_LINE), block)
    assert line_element and 'x-show="!row.answer"' in line_element.group(0)
    unanswered = [r["text"] for r in _initial_rows(resp.text) if not r["answer"]]
    assert unanswered == ["Wrong Domain"]
    assert resp.text.count(_UNANSWERED_LINE) == 1  # only inside the markers


def test_add_row_starts_unanswered(client: TestClient) -> None:
    assert "answer: ''" in client.get("/settings/reject-reasons/").text


def test_get_survives_a_malformed_scorer_scope(client: TestClient, yaml_path: Path) -> None:
    yaml_path.write_text("reasons:\n  - Skills Mismatch\n  - Wrong Domain\nscorer_scope: nonsense\n")
    resp = client.get("/settings/reject-reasons/")
    assert resp.status_code == 200
    rows = {r["text"]: r for r in _initial_rows(resp.text)}
    assert rows["Skills Mismatch"]["answer"] == "role"
    assert rows["Wrong Domain"]["answer"] == ""


def test_post_writes_only_answers_that_differ_from_the_default(client: TestClient, yaml_path: Path) -> None:
    resp = client.post(
        "/settings/reject-reasons/",
        data={
            "row_count": "5",
            "reason_0": "Skills Mismatch",
            "answer_0": "company",  # differs from the default (role): written
            "reason_1": "Geography",
            "answer_1": "none",  # equals the default: not written
            "reason_2": "Wrong Domain",
            "answer_2": "role",  # custom label, no default: written
            "reason_3": "Odd One",
            # no answer_3: the reason stays out
            "reason_4": "Company Not a Fit",
            "answer_4": "company",  # equals the default: not written
        },
    )
    assert resp.status_code == 200
    assert "Saved" in resp.text
    saved = yaml.safe_load(yaml_path.read_text())
    assert saved["scorer_scope"] == {"Skills Mismatch": "company", "Wrong Domain": "role"}


def test_post_back_to_the_default_drops_an_earlier_answer(client: TestClient, yaml_path: Path) -> None:
    yaml_path.write_text("reasons:\n  - Skills Mismatch\nscorer_scope:\n  Skills Mismatch: company\n")
    resp = client.post(
        "/settings/reject-reasons/", data={"row_count": "1", "reason_0": "Skills Mismatch", "answer_0": "role"}
    )
    assert "Saved" in resp.text
    assert "scorer_scope" not in yaml.safe_load(yaml_path.read_text())
    rows = {r["text"]: r for r in _initial_rows(client.get("/settings/reject-reasons/").text)}
    assert rows["Skills Mismatch"]["answer"] == "role"  # GET still shows the default as checked


def test_post_ignores_unknown_answer_values(client: TestClient, yaml_path: Path) -> None:
    resp = client.post(
        "/settings/reject-reasons/",
        data={
            "row_count": "2",
            "reason_0": "Skills Mismatch",
            "answer_0": "everything",
            "reason_1": "Geography",
            "answer_1": "role",  # differs from the default (none)
        },
    )
    assert resp.status_code == 200
    assert "Saved" in resp.text
    assert yaml.safe_load(yaml_path.read_text())["scorer_scope"] == {"Geography": "role"}


def test_post_with_no_answers_still_passes_an_explicit_mapping(
    client: TestClient, yaml_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Always an explicit mapping (possibly empty), never None: that is what repairs a bad block."""
    seen: dict = {}
    real = config_loader.save_reject_reasons

    def spy(reasons, title_signal, scorer_scope=None):
        seen["scorer_scope"] = scorer_scope
        return real(reasons, title_signal, scorer_scope)

    monkeypatch.setattr("findajob.web.routes.settings_reject_reasons.save_reject_reasons", spy)
    yaml_path.write_text("reasons:\n  - Wrong Domain\nscorer_scope: nonsense\n")
    resp = client.post("/settings/reject-reasons/", data={"row_count": "1", "reason_0": "Wrong Domain"})
    assert "Saved" in resp.text
    assert seen["scorer_scope"] == {}
    assert "scorer_scope" not in yaml.safe_load(yaml_path.read_text())


def test_post_success_re_ranks_learned_scores_once(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """#1391: a saved edit re-ranks the learned scores; a refused save does not."""
    from findajob import actions

    calls: list[int] = []
    monkeypatch.setattr(actions, "recompute_learned_scores", lambda db: calls.append(1))
    client.post("/settings/reject-reasons/", data={"row_count": "1", "reason_0": "with,comma"})
    assert calls == []
    client.post("/settings/reject-reasons/", data={"row_count": "1", "reason_0": "Geography"})
    assert calls == [1]


def test_get_says_what_the_title_checkbox_means_and_what_it_is_not_for(client: TestClient) -> None:
    """#1559: the checkbox label and the hint under the intro, word for word, with no jargon left."""
    text = re.sub(r"\s+", " ", client.get("/settings/reject-reasons/").text)
    assert "The title itself was the problem. findajob learns to hide titles like it." in text
    assert "Not for location, pay or company." in text
    assert (
        "Tick “The title itself was the problem” only when a job's title alone tells you it's wrong for you. "
        "Not for location, pay or company."
    ) in text
    assert "title-signal" not in text
    assert "Title looked right, job wasn't" not in text


@pytest.mark.parametrize(("reason", "answer"), [("Geography", "none"), ("Company Not a Fit", "company")])
def test_a_ticked_reason_saved_with_its_default_answer_feeds_no_title_rule(
    client: TestClient, yaml_path: Path, reason: str, answer: str
) -> None:
    """Save then mine, with no stubs: an answer equal to the shipped default still counts (#1559)."""
    from findajob.analyze_feedback import _prefilter_candidates

    r = client.post(
        "/settings/reject-reasons/",
        data={"row_count": "1", "reason_0": reason, "title_signal_0": "on", "answer_0": answer},
    )
    assert r.status_code == 200 and "error" not in r.text.lower()

    rows = [{"title": t, "reject_reason": reason} for t in ("Junior Widget Lead", "Junior Widget Analyst")]
    assert _prefilter_candidates(rows, [], min_recurrences=2) == []
