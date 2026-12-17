"""The job-page note on what findajob has learned from jobs you turned down (#1337).

A job the loop would rank lower shows one plain sentence ("Similar to N jobs
you turned down.") with a "Why?" list of up to three of those jobs. The copy
shows no score, delta, share or similarity, and no technical word.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import audit
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from tests.conftest import init_test_db

pytestmark = pytest.mark.classic_pages

_BANNED = (
    re.compile(r"(?<![\w])[+\-−]\d"),
    re.compile(r"\d\.\d"),
    re.compile(r"/10"),
    re.compile(r"shadow|would-score|would score|loop|evidence|scope", re.IGNORECASE),
)


def _assert_copy_rules(text: str) -> None:
    for pattern in _BANNED:
        assert not pattern.search(text), f"copy rule {pattern.pattern!r} broken in {text!r}"


def _slice(html: str, name: str) -> str:
    """The text between the marker comments, with class attributes removed.

    Shared templates use ``shadow-sm`` classes, which the word rule would catch.
    """
    match = re.search(rf"<!-- {name} -->(.*?)<!-- /{name} -->", html, re.DOTALL)
    assert match, f"marker {name!r} not found"
    return re.sub(r'\sclass="[^"]*"', "", match.group(1))


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment)).strip()


def _evidence(status: str = "would_lower") -> dict:
    return {
        "v": 1,
        "mode": "shadow",
        "status": status,
        "role": {"R": 0.5, "A": 0.1, "share": 0.9, "n": 3, "target_role_cap": 0},
        "company": {"C": 0.0, "n": 0},
        "neighbors": [
            {"title": t, "company": c, "reason": "Skills Mismatch", "kind": "reject", "age_days": 4}
            for t, c in (
                ("Grant Writer", "Riverbend Clinic"),
                ("Grant Writer", "Copperline Utilities"),
                ("Grant Writer", "Maple Grove Schools"),
                ("Grant Writer", "Northwind Analytics"),
            )
        ],
    }


@pytest.fixture()
def folder_client(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.delenv("FINDAJOB_LEARNED_ADJUSTMENT", raising=False)

    def _make(shadow_evidence: str | None) -> TestClient:
        companies = tmp_path / "companies"
        companies.mkdir(exist_ok=True)
        folder = companies / "Acme_Eng_2026-05-13_120000"
        folder.mkdir(exist_ok=True)
        (folder / "JD - Acme - Sr Ops.txt").write_text("JD body.")

        db_path = tmp_path / "pipeline.db"
        init_test_db(db_path)
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, shadow_evidence) "
            "VALUES ('jid', 'fp', 'https://x.test', 'Grant Writer', 'Acme', 'test', 'materials_drafted', ?, ?)",
            (str(folder), shadow_evidence),
        )
        conn.commit()
        conn.close()

        mark_complete(tmp_path)
        app = create_app(companies_root=companies, db_path=db_path, base_root=tmp_path)
        return TestClient(app)

    return _make


def test_note_shows_count_and_three_examples(folder_client):
    resp = folder_client(json.dumps(_evidence())).get("/materials/fp")
    assert resp.status_code == 200
    block = _slice(resp.text, "learned-note")
    print("JOB PAGE NOTE:", _text(block))
    assert "Similar to 3 jobs you turned down." in block
    assert "<details>" in block and "<summary>Why?</summary>" in block
    assert block.count("<li>") == 3
    assert "Grant Writer at Riverbend Clinic" in block
    assert "Grant Writer at Copperline Utilities" in block
    assert "Grant Writer at Maple Grove Schools" in block
    assert "Northwind Analytics" not in block
    _assert_copy_rules(block)


def test_note_singular_for_one_job(folder_client):
    evidence = _evidence()
    evidence["role"]["n"] = 1
    evidence["neighbors"] = evidence["neighbors"][:1]
    block = _slice(folder_client(json.dumps(evidence)).get("/materials/fp").text, "learned-note")
    assert "Similar to 1 job you turned down." in block
    _assert_copy_rules(block)


def test_note_without_examples_has_no_why_list(folder_client):
    evidence = _evidence()
    evidence["neighbors"] = []
    block = _slice(folder_client(json.dumps(evidence)).get("/materials/fp").text, "learned-note")
    assert "Similar to 3 jobs you turned down." in block
    assert "<details>" not in block and "Why?" not in block


def test_example_with_a_blank_company_shows_only_the_title(folder_client):
    evidence = _evidence()
    evidence["neighbors"] = [{"title": "Charge Nurse", "company": "", "reason": "Geography", "kind": "reject"}]
    block = _slice(folder_client(json.dumps(evidence)).get("/materials/fp").text, "learned-note")
    assert "<li>Charge Nurse</li>" in block
    assert " at " not in block


def test_example_text_is_escaped(folder_client):
    evidence = _evidence()
    evidence["neighbors"][0]["title"] = "<b>Grant Writer</b>"
    html = folder_client(json.dumps(evidence)).get("/materials/fp").text
    block = _slice(html, "learned-note")
    assert "&lt;b&gt;Grant Writer&lt;/b&gt; at Riverbend Clinic" in block
    assert "<b>Grant Writer</b>" not in block


@pytest.mark.parametrize(
    "stored",
    [None, "not json", json.dumps(_evidence("below_threshold"))],
    ids=["null", "invalid-json", "below-threshold"],
)
def test_note_absent_without_would_lower_evidence(folder_client, stored):
    resp = folder_client(stored).get("/materials/fp")
    assert resp.status_code == 200
    assert "learned-note" not in resp.text
    assert "you turned down" not in resp.text


def test_note_shows_in_on_mode(folder_client, monkeypatch):
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "on")
    resp = folder_client(json.dumps(_evidence())).get("/materials/fp")
    assert "Similar to 3 jobs you turned down." in _slice(resp.text, "learned-note")


def test_note_absent_when_off(folder_client, monkeypatch):
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "off")
    resp = folder_client(json.dumps(_evidence())).get("/materials/fp")
    assert resp.status_code == 200
    assert "learned-note" not in resp.text
    assert "you turned down" not in resp.text
