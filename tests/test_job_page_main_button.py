"""The job page's main button is one the server accepts (#1548).

Every case takes the form address of a button from the rendered page, POSTs it and checks that
a run of the right phase starts. LLM calls, ntfy and the launched processes are faked; a prep
run that the test needs is run in-process from the faked launch's own arguments.
"""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import findajob.prep.orchestrator as orch
from findajob import actions, config_loader, paths
from findajob.prep.briefing import has_kept_briefing
from findajob.speculative import runner
from findajob.web.routes import speculative as spec_routes
from tests.job_page_seed import client_for, make_base, make_folder, seed_job

BRIEFING = "# Briefing\n\nBody.\n\n## Overall Recommendation: Pursue\n"
FIT = "## Fit Matrix\n- Skills: 80%\n\n## 🎯 Probability Assessment\n- Interview: 60%\n"


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base = make_base(tmp_path, monkeypatch)
    (base / "candidate_context").mkdir()
    (base / "candidate_context" / "profile.md").write_text("# Profile\n")
    (base / "candidate_context" / "master_resume.md").write_text("# Resume\n")
    monkeypatch.setattr(actions, "BASE", str(base))
    monkeypatch.setattr(spec_routes, "DB_PATH", base / "pipeline.db")
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", base / "config" / "reject_reasons.yaml")
    monkeypatch.setattr(config_loader, "_RULES_PATH", base / "config" / "prefilter_rules.yaml")
    monkeypatch.setattr(config_loader, "_PROFILE_PATH", base / "candidate_context" / "profile.md")
    config_loader._reset_cache()
    return base


@pytest.fixture()
def launches(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], dict[str, str]]]:
    calls: list[tuple[list[str], dict[str, str]]] = []

    class _FakePopen:
        pid = 99999

        def __init__(self, args: list[str], **kwargs: Any) -> None:
            calls.append((args, kwargs.get("env") or {}))

    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
    return calls


@pytest.fixture()
def notices(base: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Point the prep orchestrator at ``base`` with every outward call faked; returns the ntfy bodies."""
    sent: list[str] = []
    monkeypatch.setattr(orch, "BASE", str(base))
    monkeypatch.setattr(orch, "DB_PATH", str(base / "pipeline.db"))
    monkeypatch.setattr(orch, "PROFILE_PATH", str(base / "candidate_context" / "profile.md"))
    monkeypatch.setattr(orch, "MASTER_RESUME_PATH", str(base / "candidate_context" / "master_resume.md"))
    monkeypatch.setattr(orch, "load_env", lambda: None)
    monkeypatch.setattr(orch, "ntfy_send", lambda title, body, **_kw: sent.append(body))
    monkeypatch.setattr(orch, "fetch_models", lambda *a, **kw: [])
    monkeypatch.setattr(orch, "load_voice_samples", lambda: "")
    monkeypatch.setattr(orch, "read_file_prefix", lambda: "TST")
    monkeypatch.setattr(orch, "render_md_to_docx", lambda *a, **kw: None)
    monkeypatch.setattr(orch, "_add_briefing_spacing", lambda *a, **kw: None)
    monkeypatch.setattr(orch, "run_role", lambda role, *a, **kw: FIT if role == "fit_analyst" else BRIEFING)
    return sent


@pytest.fixture()
def client(base: Path, launches: list) -> TestClient:
    return client_for(base)


def _buttons(client: TestClient, fp: str) -> list[tuple[str, str, bool]]:
    """(label, form address, is the main button) for each one-button form in the actions block."""
    page = client.get(f"/jobs/{fp}/").text
    block = page[page.index('id="actions"') :]
    block = block[: block.index("</section>")]
    found = re.findall(r'<form[^>]*action="([^"]+)"[^>]*>\s*<button([^>]*)>([^<]+)</button>', block)
    return [
        (html_lib.unescape(label).strip(), html_lib.unescape(action), bool(re.search(r"\bprimary\b", attrs)))
        for action, attrs, label in found
    ]


def _main_button(client: TestClient, fp: str) -> tuple[str, str]:
    (main,) = [(label, action) for label, action, primary in _buttons(client, fp) if primary]
    return main


def _click(client: TestClient, launches: list, action: str) -> tuple[list[str], dict[str, str]]:
    """POST a button's form; it must be accepted and start exactly one run."""
    before = len(launches)
    response = client.post(action, follow_redirects=False)
    assert response.status_code == 303
    assert "action_error" not in response.headers["location"]
    assert len(launches) == before + 1
    return launches[-1]


def _run(monkeypatch: pytest.MonkeyPatch, launch: tuple[list[str], dict[str, str]]) -> int:
    """Run the launched prep in this process; returns its exit code."""
    argv, env = launch
    monkeypatch.setenv("FINDAJOB_BG_TASK_ID", env["FINDAJOB_BG_TASK_ID"])
    monkeypatch.setattr(sys, "argv", argv[1:])
    try:
        orch.main()
    except SystemExit as exit_:
        return int(exit_.code or 0)
    return 0


def _job(base: Path, fp: str) -> sqlite3.Row:
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT stage, prep_folder_path FROM jobs WHERE fingerprint=?", (fp,)).fetchone()
    finally:
        conn.close()


def _approve_outreach_job(base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> str:
    """Speculative research (LLM faked) then the real approve route; returns the new job's fingerprint."""
    card = {
        "title": "Grant Writer",
        "description": "Write grant applications for the programme team.",
        "why_this_fits_candidate": "Ran the same work before.",
        "likely_team_or_org": "Programmes",
        "suggested_contact_type": "recruiter",
    }
    monkeypatch.setattr(
        runner, "_invoke_role", lambda role, *a, **kw: json.dumps([card]) if role == runner._SYNTH_ROLE else BRIEFING
    )
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    try:
        request_id = conn.execute(
            "INSERT INTO speculative_requests (company, status) VALUES ('Lakeside Supply', 'researching')"
        ).lastrowid
        assert request_id is not None
        conn.commit()
        runner.run_research(
            conn=conn,
            request_id=request_id,
            profile_path=base / "candidate_context" / "profile.md",
            master_resume_path=base / "candidate_context" / "master_resume.md",
            companies_dir=base / "companies",
        )
        approved = client.post(f"/speculative/approve/{request_id}", data={"keep": ["0"]}, follow_redirects=False)
        assert approved.status_code == 303
        return str(conn.execute("SELECT fingerprint FROM jobs WHERE synthetic=1").fetchone()[0])
    finally:
        conn.close()


def _has_briefing_link(client: TestClient, fp: str) -> bool:
    return re.search(r'href="/materials/[^"]*briefing[^"]*"', client.get(f"/jobs/{fp}/").text, re.I) is not None


def test_a_new_outreach_job_offers_research_and_keeps_its_briefing(
    base: Path, client: TestClient, launches: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    fp = _approve_outreach_job(base, client, monkeypatch)
    assert _has_briefing_link(client, fp)
    label, action = _main_button(client, fp)
    assert label == "Research it"
    assert "--phase=a" in _click(client, launches, action)[0]


def test_after_the_research_an_outreach_job_offers_the_drafts(
    base: Path, client: TestClient, launches: list, notices: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fp = _approve_outreach_job(base, client, monkeypatch)
    research = _click(client, launches, _main_button(client, fp)[1])
    assert _run(monkeypatch, research) == 0
    assert _job(base, fp)["stage"] == "briefing_ready"
    label, action = _main_button(client, fp)
    assert label == "Write my application"
    assert "--phase=b" in _click(client, launches, action)[0]


def test_after_failed_research_the_notice_names_the_button_and_it_works(
    base: Path, client: TestClient, launches: list, notices: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fp = _approve_outreach_job(base, client, monkeypatch)
    research = _click(client, launches, _main_button(client, fp)[1])

    def _fail(*_a: Any, **_kw: Any) -> str:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(orch, "run_role", _fail)
    assert _run(monkeypatch, research) == 1
    assert _job(base, fp)["stage"] == "scored"
    label, action = _main_button(client, fp)
    assert label == "Research it"
    assert len(notices) == 1 and f"choose {label}" in notices[0]
    assert "Research stopped before it finished." in client.get(f"/jobs/{fp}/").text
    assert _has_briefing_link(client, fp)
    assert "--phase=a" in _click(client, launches, action)[0]


def test_after_a_missing_folder_the_notice_names_the_button_and_it_works(
    base: Path, client: TestClient, launches: list, notices: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fp = _approve_outreach_job(base, client, monkeypatch)
    assert _run(monkeypatch, _click(client, launches, _main_button(client, fp)[1])) == 0
    drafts = _click(client, launches, _main_button(client, fp)[1])
    shutil.rmtree(_job(base, fp)["prep_folder_path"])
    notices.clear()
    assert _run(monkeypatch, drafts) == 1
    assert _job(base, fp)["stage"] == "scored"
    label, action = _main_button(client, fp)
    assert label == "Research it"
    assert len(notices) == 1 and f"choose {label}" in notices[0]
    assert "--phase=a" in _click(client, launches, action)[0]


def test_i_sent_it_still_works_on_a_new_outreach_job(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    fp = _approve_outreach_job(base, client, monkeypatch)
    (action,) = [action for label, action, _primary in _buttons(client, fp) if label == "I sent it"]
    response = client.post(action, follow_redirects=False)
    assert "done=applied" in response.headers["location"]
    assert _job(base, fp)["stage"] == "applied"


def test_an_ordinary_job_with_a_kept_briefing_writes_the_drafts(base: Path, client: TestClient, launches: list) -> None:
    folder = make_folder(base, "kept", {"TST Briefing - Lakeside Supply - 1.md": BRIEFING})
    seed_job(base, prep_folder_path=str(folder))
    label, action = _main_button(client, "fp")
    assert label == "Write my application"
    assert "--phase=b" in _click(client, launches, action)[0]


def test_an_ordinary_job_without_a_briefing_is_researched(base: Path, client: TestClient, launches: list) -> None:
    seed_job(base)
    assert [label for label, _a, _p in _buttons(client, "fp")][:2] == ["Research it", "Later"]
    assert "I sent it" not in [label for label, _a, _p in _buttons(client, "fp")]
    assert "--phase=a" in _click(client, launches, _main_button(client, "fp")[1])[0]


@pytest.mark.parametrize("synthetic", [0, 1])
def test_a_briefing_kept_only_as_a_word_file_offers_a_button_that_works(
    base: Path, client: TestClient, launches: list, synthetic: int
) -> None:
    """The page reads a ``.docx`` briefing; the drafts gate needs the ``.md``, so it researches again."""
    folder = make_folder(base, "word-only", {"TST Briefing - Lakeside Supply - 1.docx": "x"})
    seed_job(base, synthetic=synthetic, prep_folder_path=str(folder))
    label, action = _main_button(client, "fp")
    assert label == "Research it"
    assert "--phase=a" in _click(client, launches, action)[0]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a folder whatever its mode")
@pytest.mark.parametrize("stage", ["scored", "applied"])
def test_an_unreadable_prep_folder_leaves_the_page_up(base: Path, client: TestClient, stage: str) -> None:
    folder = make_folder(base, "locked", {"TST Briefing - Lakeside Supply - 1.md": BRIEFING})
    seed_job(base, stage=stage, prep_folder_path=str(folder))
    folder.chmod(0)
    try:
        assert client.get("/jobs/fp/").status_code == 200
        # The gate still raises: "no briefing" there would start a second paid research run.
        with pytest.raises(PermissionError):
            has_kept_briefing(str(folder))
    finally:
        folder.chmod(0o755)


def test_an_outreach_job_with_research_running_offers_no_action(base: Path, client: TestClient) -> None:
    job_id = seed_job(base, synthetic=1)
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES (?, 'prep', 'running')", (job_id,))
        conn.commit()
    finally:
        conn.close()
    assert _buttons(client, "fp") == []


def test_an_archived_outreach_job_offers_only_bring_back(base: Path, client: TestClient) -> None:
    seed_job(base, synthetic=1, archived_at="2026-03-12T15:00:00+00:00")
    assert [label for label, _a, _p in _buttons(client, "fp")] == ["Bring back"]


def test_a_duplicate_outreach_job_offers_no_action(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="first", url="https://jobs.example.test/first")
    seed_job(base, synthetic=1, dupe_of="id-first")
    assert _buttons(client, "fp") == []


def test_a_folder_stored_under_an_old_base_still_counts_as_kept(
    base: Path, client: TestClient, launches: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(paths, "BASE", str(base))
    name = "Lakeside_Supply_Grant_Writer_2026-03-10_140000"
    make_folder(base, name, {"TST Briefing - Lakeside Supply - 1.md": BRIEFING})
    seed_job(base, prep_folder_path=f"/old/layout/companies/{name}")
    label, action = _main_button(client, "fp")
    assert label == "Write my application"
    assert "--phase=b" in _click(client, launches, action)[0]
