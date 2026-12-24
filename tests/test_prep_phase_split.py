"""#691 — Tests for the briefing-first gate split of ``_run_prep``.

Three contract tests:

1. ``_run_prep_phase_a`` runs only stages 1-3 (company_researcher,
   briefing_writer, fit_analyst) and transitions stage to
   ``briefing_ready`` with ``fit_score``/``probability_score`` written
   to the DB; writes ``briefing.md`` to the prep folder.
2. ``_run_prep_phase_b`` re-reads the briefing from disk + scores from
   DB on entry, runs stages 4-7 (resume_tailor through outreach), and
   transitions to ``materials_drafted``.
3. ``_run_prep_phase_b`` on subprocess failure resets stage to
   ``briefing_ready`` (NOT ``scored``), preserving the briefing folder
   so the operator can retry Phase B without re-paying Phase A.

The refactor of ``_run_prep`` itself takes args explicitly rather than
reading ``sys.argv`` — without that change these tests would have to
shell out, which makes mocking impractical.
"""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from findajob.prep.orchestrator import PrepNotApplied

SCHEMA = """
CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    fingerprint TEXT UNIQUE NOT NULL,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    company TEXT NOT NULL,
    location TEXT DEFAULT '',
    source TEXT NOT NULL DEFAULT 'test',
    raw_jd_text TEXT,
    relevance_score INTEGER,
    stage TEXT DEFAULT 'discovered',
    stage_updated TEXT,
    apply_flag INTEGER DEFAULT 0,
    reject_reason TEXT DEFAULT '',
    prep_folder_path TEXT,
    fit_score REAL,
    probability_score REAL,
    updated_at TEXT DEFAULT (datetime('now')),
    synthetic INTEGER NOT NULL DEFAULT 0,
    speculative_briefing_folder TEXT
);

CREATE TABLE audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    field_changed TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    changed_at TEXT DEFAULT (datetime('now')),
    changed_by TEXT DEFAULT 'system'
);

CREATE TABLE background_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    started_at TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running' CHECK(status IN ('running', 'succeeded', 'failed', 'paused')),
    error_message TEXT,
    pid INTEGER
);
"""

JOB_ID = "phase-test-1"
FP = "fp-phase-test-1"
COMPANY = "Acme Lab Services"
TITLE = "Director of Lab Services"
URL = "https://example.com/job/1"

FAKE_JD = "We are looking for a Director with 10+ years experience..."
FAKE_PROFILE = "# Profile\n\n20 years operations.\n\nFile prefix: TST\n"
FAKE_MASTER_RESUME = "# Resume\n\nHistory here.\n"

# fit_analyst fake output must satisfy _fit_analysis_is_complete:
#   - contains "Fit Matrix"
#   - splittable on "## 🎯 Probability Assessment"
#   - has at least one ":NN%" on each side
FAKE_FIT_ANALYSIS = "## Fit Matrix\n- Skills: 80%\n- Domain: 70%\n\n## 🎯 Probability Assessment\n- Interview: 60%\n"

# Briefing must end with an "Overall Recommendation" heading per rec_re.
FAKE_BRIEFING = "# Briefing\n\nBody content.\n\n## Overall Recommendation: Apply with Reservations\n"


def _fake_run_role(role: str, _prompt: str, **_kwargs) -> str:
    """Stand-in for ``findajob.llm.role_runner.run_role`` — returns
    role-appropriate content so the orchestrator's parsing succeeds."""
    return {
        "company_researcher": "Raw research text.",
        "briefing_writer": FAKE_BRIEFING,
        "fit_analyst": FAKE_FIT_ANALYSIS,
        "resume_tailor": "# Resume\n\n" + "x" * 600,  # > MIN_BYTES (500)
        "resume_change_reviewer": "## Changes\n- swapped headline",
        "cover_letter_writer": "Dear Hiring Manager,\n\n" + "x" * 600,
        "recruiter_critic": "## Critique\n- Strong opening.",
        "outreach_drafter": "Hi {name},\n\nReaching out.",
    }.get(role, f"Fake output for {role}")


@pytest.fixture()
def isolated_base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Stand up a self-contained BASE directory tree with profile.md +
    master_resume.md + an empty companies/ dir. Repoint the orchestrator's
    module-level BASE / DB_PATH / PROFILE_PATH / MASTER_RESUME_PATH at it."""
    candidate = tmp_path / "candidate_context"
    candidate.mkdir()
    (candidate / "profile.md").write_text(FAKE_PROFILE)
    (candidate / "master_resume.md").write_text(FAKE_MASTER_RESUME)
    (tmp_path / "companies").mkdir()
    (tmp_path / "data").mkdir()
    db_path = tmp_path / "data" / "pipeline.db"

    # Build the DB before pointing orchestrator at it
    conn = sqlite3.connect(str(db_path))
    conn.executescript(SCHEMA)
    conn.close()

    import findajob.prep.orchestrator as orch

    monkeypatch.setattr(orch, "BASE", str(tmp_path))
    monkeypatch.setattr(orch, "DB_PATH", str(db_path))
    monkeypatch.setattr(orch, "PROFILE_PATH", str(candidate / "profile.md"))
    monkeypatch.setattr(orch, "MASTER_RESUME_PATH", str(candidate / "master_resume.md"))
    return tmp_path


@pytest.fixture()
def mocked_orchestrator(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub out the I/O surfaces inside the orchestrator: LLM calls,
    docx rendering, ntfy, voice samples, find_contacts subprocess, and
    the scripts/diag/validate_resume.py informational call."""
    import findajob.prep.orchestrator as orch

    monkeypatch.setattr(orch, "run_role", _fake_run_role)
    monkeypatch.setattr(orch, "render_md_to_docx", lambda *args, **kwargs: None)
    monkeypatch.setattr(orch, "_add_cover_letter_spacing", lambda *args, **kwargs: None)
    monkeypatch.setattr(orch, "_linkify_contact_info", lambda s: s)
    monkeypatch.setattr(orch, "ntfy_send", lambda *args, **kwargs: None)
    monkeypatch.setattr(orch, "load_voice_samples", lambda: "")
    monkeypatch.setattr(orch, "read_file_prefix", lambda: "TST")
    monkeypatch.setattr(orch, "quarantine_stale_prep_folders", lambda *args, **kwargs: None)

    # Short-circuit any subprocess.run inside the orchestrator (find_contacts,
    # validate_resume informational check). Return a stand-in CompletedProcess.
    real_subprocess_run = subprocess.run

    def _fake_subprocess_run(cmd, *args, **kwargs):
        # Only short-circuit calls FROM the orchestrator's own subprocess.run.
        # find_contacts.py is the one with check=True.
        if isinstance(cmd, list) and len(cmd) > 1 and "find_contacts.py" in str(cmd[1]):
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=b"", stderr=b"")
        if isinstance(cmd, list) and len(cmd) > 1 and "validate_resume.py" in str(cmd[1]):
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=b"", stderr=b"")
        # Fall through to real for anything else (shouldn't be reached during the test)
        return real_subprocess_run(cmd, *args, **kwargs)

    monkeypatch.setattr(orch.subprocess, "run", _fake_subprocess_run)


@pytest.fixture()
def isolate_event_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    log_path = tmp_path / "pipeline.jsonl"
    monkeypatch.setattr("findajob.audit.LOG_PATH", str(log_path))
    return log_path


@pytest.fixture()
def real_quarantine(isolated_base: Path, mocked_orchestrator: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo ``mocked_orchestrator``'s stub, for the tests about which folders are moved."""
    import findajob.prep.orchestrator as orch
    from findajob.prep.quarantine import quarantine_stale_prep_folders

    monkeypatch.setattr(orch, "quarantine_stale_prep_folders", quarantine_stale_prep_folders)
    conn = sqlite3.connect(str(isolated_base / "data" / "pipeline.db"))
    conn.execute("CREATE TABLE speculative_requests (id INTEGER PRIMARY KEY, status TEXT, briefing_folder TEXT)")
    conn.commit()
    conn.close()


def _seed_job(db_path: str, stage: str = "prep_in_progress") -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, raw_jd_text) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (JOB_ID, FP, URL, TITLE, COMPANY, "test", stage, FAKE_JD),
    )
    conn.commit()
    conn.close()


def _read_job(db_path: str) -> sqlite3.Row:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT stage, prep_folder_path, fit_score, probability_score FROM jobs WHERE id=?",
        (JOB_ID,),
    ).fetchone()
    conn.close()
    return row


# ═══════════════════════════════════════════════════════════════════════════
# Phase A — stops at briefing_ready, writes fit/prob scores + briefing.md
# ═══════════════════════════════════════════════════════════════════════════


def test_phase_a_transitions_to_briefing_ready(isolated_base, mocked_orchestrator, isolate_event_log) -> None:
    """Phase A runs stages 1-3 and exits with stage=briefing_ready."""
    from findajob.prep.orchestrator import _run_prep_phase_a

    _seed_job(str(isolated_base / "data" / "pipeline.db"))

    _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    row = _read_job(str(isolated_base / "data" / "pipeline.db"))
    assert row["stage"] == "briefing_ready", f"Phase A must transition to briefing_ready, got stage={row['stage']!r}"
    assert row["prep_folder_path"], "Phase A must write prep_folder_path"
    assert row["fit_score"] is not None, "Phase A must write fit_score"
    assert row["probability_score"] is not None, "Phase A must write probability_score"


@pytest.mark.parametrize("sibling_at", ["prep_in_progress", "running_task"])
def test_two_jobs_with_the_same_company_and_title_keep_their_own_folders(
    isolated_base, mocked_orchestrator, real_quarantine, isolate_event_log, monkeypatch, sibling_at
) -> None:
    """#1523: the queue can start both in the same second, and a run's folder isn't on its job until it ends."""
    from datetime import datetime

    import findajob.prep.orchestrator as orch

    class _OneSecond(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 2, 3, 4, 59, tzinfo=tz)

    monkeypatch.setattr(orch, "datetime", _OneSecond)
    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    conn = sqlite3.connect(db_path)
    stage = "prep_in_progress" if sibling_at == "prep_in_progress" else "briefing_ready"
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, stage) VALUES ('other', 'fp-other', 'u', ?, ?, ?)",
        (TITLE, COMPANY, stage),
    )
    if sibling_at == "running_task":
        conn.execute("INSERT INTO background_tasks (job_id, kind) VALUES ('other', 'prep')")
    conn.commit()
    conn.close()
    companies = isolated_base / "companies"
    same_second = companies / "Acme Lab Services_Director_of_Lab_2026-01-02_030459"
    earlier = companies / "Acme Lab Services_Director_of_Lab_2026-01-02_030100"
    for folder in (same_second, earlier):
        folder.mkdir()
        (folder / "theirs.txt").write_text("the other job's")

    orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    assert _read_job(db_path)["prep_folder_path"].endswith("_2026-01-02_030500")
    for folder in (same_second, earlier):
        assert [f.name for f in folder.iterdir()] == ["theirs.txt"]


def test_a_longer_title_with_the_same_start_keeps_its_folder(
    isolated_base, mocked_orchestrator, real_quarantine, isolate_event_log
) -> None:
    """A run for "Program Manager" matches the folder of "Program Manager II", which is in prep."""
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, stage) "
        "VALUES ('other', 'fp-other', 'u', 'Program Manager II', ?, 'prep_in_progress')",
        (COMPANY,),
    )
    conn.commit()
    conn.close()
    theirs = isolated_base / "companies" / "Acme Lab Services_Program_Manager_II_2026-01-02_030100"
    theirs.mkdir()

    orch._run_prep_phase_a(COMPANY, "Program Manager", URL, JOB_ID)

    assert theirs.is_dir()


def test_an_abandoned_folder_is_still_moved_away(
    isolated_base, mocked_orchestrator, real_quarantine, isolate_event_log
) -> None:
    import findajob.prep.orchestrator as orch

    _seed_job(str(isolated_base / "data" / "pipeline.db"))
    old = isolated_base / "companies" / "Acme Lab Services_Director_of_Lab_2025-01-02_030100"
    old.mkdir()

    orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    assert not old.exists()
    assert (isolated_base / "companies" / ".stale" / old.name).is_dir()


def test_phase_a_projection_event_prices_a_cold_model_from_the_live_list(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """#1169 N3: the orchestrator hands the live model list to the projection and
    logs how many roles had no history on their current model."""
    import findajob.prep.orchestrator as orch
    from findajob.llm.model_resolver import resolve
    from findajob.openrouter_models import ModelInfo
    from findajob.prep.cost_projection import PREP_ROLES

    db_path = str(isolated_base / "data" / "pipeline.db")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE cost_log (id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, operation TEXT, model TEXT, "
        "input_tokens INTEGER, output_tokens INTEGER, cost_usd REAL, success INTEGER, logged_at TEXT)"
    )
    conn.execute(
        "INSERT INTO cost_log (job_id, operation, model, input_tokens, output_tokens, cost_usd, success, logged_at) "
        "VALUES (NULL, 'company_researcher', 'openrouter:vendor-x/elsewhere', 1000, 1000, 0.5, 1, datetime('now'))"
    )
    conn.commit()
    conn.close()
    _seed_job(db_path)
    live = {
        api_id: ModelInfo(api_id, api_id, 2.0, 10.0, None, None, False, None)
        for api_id in (resolve(r).api_id for r in PREP_ROLES)
    }
    monkeypatch.setattr(orch, "fetch_models", lambda: live)

    orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    (event,) = [e for e in _events(isolate_event_log) if e["event"] == "prep_cost_projection"]
    assert event["projected_cost_usd"] == pytest.approx(1000 * 2.0 / 1e6 + 1000 * 10.0 / 1e6)
    assert event["n_roles_with_history"] == 0
    assert event["n_roles_without_history_for_model"] == len(PREP_ROLES)


def test_phase_a_writes_briefing_md_to_disk(isolated_base, mocked_orchestrator, isolate_event_log) -> None:
    """Phase A writes a briefing.md (or {Prefix} Briefing - ... .md) to
    the prep folder — Phase B reads from that file on entry."""
    from findajob.prep.orchestrator import _run_prep_phase_a

    _seed_job(str(isolated_base / "data" / "pipeline.db"))

    _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    row = _read_job(str(isolated_base / "data" / "pipeline.db"))
    folder = Path(row["prep_folder_path"])
    assert folder.exists(), f"prep folder must exist: {folder}"
    briefing_files = list(folder.glob("*Briefing*.md")) + list(folder.glob("briefing.md"))
    assert briefing_files, f"no briefing markdown found in {folder}; contents: {list(folder.iterdir())}"
    assert "Overall Recommendation" in briefing_files[0].read_text(), (
        "briefing must contain the Overall Recommendation heading"
    )


# ═══════════════════════════════════════════════════════════════════════════
# Phase B — reads from disk + DB, transitions to materials_drafted
# ═══════════════════════════════════════════════════════════════════════════


def test_phase_b_transitions_to_materials_drafted(isolated_base, mocked_orchestrator, isolate_event_log) -> None:
    """Phase B re-reads briefing from disk and DB-stored scores, runs
    stages 4-7, and exits with stage=materials_drafted."""
    from findajob.prep.orchestrator import _run_prep_phase_a, _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)

    # Phase A produces the briefing folder + DB state Phase B needs
    _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)
    assert _read_job(db_path)["stage"] == "briefing_ready"

    # Phase B picks up from briefing_ready
    _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    row = _read_job(db_path)
    assert row["stage"] == "materials_drafted", (
        f"Phase B must transition to materials_drafted, got stage={row['stage']!r}"
    )

    # Phase B should have produced resume.md and cover.md alongside the briefing
    folder = Path(row["prep_folder_path"])
    md_files = {p.name for p in folder.glob("*.md")}
    assert any("Resume" in f for f in md_files), f"no Resume*.md in {md_files}"
    assert any("Cover" in f or "cover" in f for f in md_files), f"no cover letter in {md_files}"


# ═══════════════════════════════════════════════════════════════════════════
# #1222 — Phase A resumes an existing briefing instead of re-running
# ═══════════════════════════════════════════════════════════════════════════

_PHASE_A_ROLES = ("company_researcher", "briefing_writer", "fit_analyst")


def _seed_job_with_briefing(base: Path, *, briefing: bool = True) -> Path:
    """A claimed (prep_in_progress) job whose prep folder already holds a
    briefing — e.g. reactivate-and-prep of a job waitlisted after Phase A."""
    folder = base / "companies" / "Acme_Lab_Services_Dir_Lab_2026-10-01_120000"
    folder.mkdir()
    if briefing:
        (folder / "TST Briefing - Acme Lab Services - Director - 20261001-120000.md").write_text(FAKE_BRIEFING)
    db_path = str(base / "data" / "pipeline.db")
    _seed_job(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE jobs SET prep_folder_path=?, fit_score=72, probability_score=60 WHERE id=?",
        (str(folder), JOB_ID),
    )
    conn.commit()
    conn.close()
    return folder


def _no_phase_a_llm(role: str, prompt: str, **kwargs) -> str:
    if role in _PHASE_A_ROLES:
        raise AssertionError(f"Phase A must not re-run {role} when a briefing exists")
    return _fake_run_role(role, prompt, **kwargs)


def _events(log_path: Path) -> list[dict]:
    import json

    if not log_path.exists():
        return []
    return [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]


def test_phase_a_resumes_existing_briefing_without_rerunning(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    import findajob.prep.orchestrator as orch

    monkeypatch.setattr(orch, "run_role", _no_phase_a_llm)
    sent: list[dict] = []
    monkeypatch.setattr(orch, "ntfy_send", lambda *a, **kw: sent.append(kw))
    folder = _seed_job_with_briefing(isolated_base)
    db_path = str(isolated_base / "data" / "pipeline.db")

    orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    row = _read_job(db_path)
    assert row["stage"] == "briefing_ready"
    assert row["prep_folder_path"] == str(folder)
    assert row["fit_score"] == 72, "the stored Phase A scores must survive"
    assert [p.name for p in (isolated_base / "companies").iterdir()] == [folder.name], "no new prep folder"
    names = [e["event"] for e in _events(isolate_event_log)]
    assert "briefing_resurfaced" in names
    assert "prep_started" not in names
    assert "prep_cost_projection" not in names
    conn = sqlite3.connect(db_path)
    audit = conn.execute("SELECT old_value, new_value FROM audit_log WHERE job_id=?", (JOB_ID,)).fetchall()
    conn.close()
    assert audit == [("prep_in_progress", "briefing_ready")]
    assert [kw.get("kind") for kw in sent] == ["prep_briefing_ready"]


def test_phase_a_without_briefing_in_folder_runs_normally(
    isolated_base, mocked_orchestrator, isolate_event_log
) -> None:
    """A tracked folder with no briefing (e.g. a partial run) is not a resume point."""
    from findajob.prep.orchestrator import _run_prep_phase_a

    old = _seed_job_with_briefing(isolated_base, briefing=False)

    _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    row = _read_job(str(isolated_base / "data" / "pipeline.db"))
    assert row["stage"] == "briefing_ready"
    assert row["prep_folder_path"] != str(old), "Phase A ran and wrote its own folder"
    assert "prep_started" in [e["event"] for e in _events(isolate_event_log)]


def test_full_chain_after_resume_drafts_materials_without_phase_a(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """reactivate-and-prep launches --phase=all; with a briefing on disk the
    chain skips Phase A and Phase B still drafts the materials."""
    import findajob.prep.orchestrator as orch

    monkeypatch.setattr(orch, "run_role", _no_phase_a_llm)
    folder = _seed_job_with_briefing(isolated_base)
    db_path = str(isolated_base / "data" / "pipeline.db")
    monkeypatch.setattr(orch.sys, "argv", ["prep_application.py", "--", COMPANY, TITLE, URL, JOB_ID])

    orch._run_prep()

    row = _read_job(db_path)
    assert row["stage"] == "materials_drafted"
    assert row["prep_folder_path"] == str(folder)
    assert any("Resume" in p.name for p in folder.glob("*.md"))


# ═══════════════════════════════════════════════════════════════════════════
# Phase B failure path — resets to briefing_ready, NOT scored
# ═══════════════════════════════════════════════════════════════════════════


def test_phase_b_failure_resets_to_briefing_ready(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """When a Phase B subprocess raises CalledProcessError, the
    orchestrator must reset stage to ``briefing_ready`` (NOT ``scored``)
    so the operator can retry Phase B without re-paying Phase A.

    Critical contract: the existing ``_handle_prep_subprocess_failure``
    resets to ``scored``; Phase B must take a different recovery path.
    """
    import findajob.prep.orchestrator as orch
    from findajob.prep.orchestrator import _run_prep_phase_a, _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)

    _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)
    assert _read_job(db_path)["stage"] == "briefing_ready"

    # Make the find_contacts subprocess fail to simulate a Phase B subprocess crash
    real_subprocess_run = orch.subprocess.run

    def _failing_subprocess_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) > 1 and "find_contacts.py" in str(cmd[1]):
            raise subprocess.CalledProcessError(returncode=1, cmd=cmd, stderr=b"simulated find_contacts crash")
        return real_subprocess_run(cmd, *args, **kwargs)

    monkeypatch.setattr(orch.subprocess, "run", _failing_subprocess_run)

    with pytest.raises(SystemExit):
        _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    row = _read_job(db_path)
    assert row["stage"] == "briefing_ready", (
        f"Phase B failure must reset to briefing_ready (not scored), got {row['stage']!r}. "
        "The folder contains the briefing; operator should be able to retry without re-paying Phase A."
    )
    # prep_folder_path must remain set so the operator's retry surfaces the same briefing
    assert row["prep_folder_path"], "prep_folder_path must NOT be nulled on Phase B failure"
    assert Path(row["prep_folder_path"]).exists(), "briefing folder must remain on disk after Phase B failure"


# ═══════════════════════════════════════════════════════════════════════════
# CLI --phase flag dispatch — main() routes to the right phase helper
# ═══════════════════════════════════════════════════════════════════════════


def test_main_phase_a_dispatches_only_phase_a(monkeypatch, isolated_base) -> None:
    """``prep_application.py <args> --phase=a`` calls only ``_run_prep_phase_a``."""
    import findajob.prep.orchestrator as orch

    calls: list[str] = []
    monkeypatch.setattr(orch, "_run_prep_phase_a", lambda *a, **kw: calls.append("a") or True)
    monkeypatch.setattr(orch, "_run_prep_phase_b", lambda *a, **kw: calls.append("b"))
    monkeypatch.setattr(orch, "load_env", lambda: None)
    monkeypatch.setattr(orch, "writeback_subprocess", lambda *a, **kw: _NullContext())
    monkeypatch.setattr(
        "sys.argv",
        ["prep_application.py", COMPANY, TITLE, URL, JOB_ID, "--phase=a"],
    )

    orch.main()
    assert calls == ["a"], f"expected only Phase A to run, got {calls}"


def test_main_phase_b_dispatches_only_phase_b(monkeypatch, isolated_base) -> None:
    """``prep_application.py <args> --phase=b`` calls only ``_run_prep_phase_b``."""
    import findajob.prep.orchestrator as orch

    calls: list[str] = []
    monkeypatch.setattr(orch, "_run_prep_phase_a", lambda *a, **kw: calls.append("a") or True)
    monkeypatch.setattr(orch, "_run_prep_phase_b", lambda *a, **kw: calls.append("b"))
    monkeypatch.setattr(orch, "load_env", lambda: None)
    monkeypatch.setattr(orch, "writeback_subprocess", lambda *a, **kw: _NullContext())
    monkeypatch.setattr(
        "sys.argv",
        ["prep_application.py", COMPANY, TITLE, URL, JOB_ID, "--phase=b"],
    )

    orch.main()
    assert calls == ["b"], f"expected only Phase B to run, got {calls}"


def test_main_default_runs_phase_a_then_phase_b(monkeypatch, isolated_base) -> None:
    """No ``--phase`` flag (legacy callers like cron) runs the full chain."""
    import findajob.prep.orchestrator as orch

    calls: list[str] = []
    monkeypatch.setattr(orch, "_run_prep_phase_a", lambda *a, **kw: calls.append("a") or True)
    monkeypatch.setattr(orch, "_run_prep_phase_b", lambda *a, **kw: calls.append("b"))
    monkeypatch.setattr(orch, "load_env", lambda: None)
    monkeypatch.setattr(orch, "writeback_subprocess", lambda *a, **kw: _NullContext())
    monkeypatch.setattr(
        "sys.argv",
        ["prep_application.py", COMPANY, TITLE, URL, JOB_ID],
    )

    orch.main()
    assert calls == ["a", "b"], f"default must run Phase A then B, got {calls}"


def test_main_phase_all_explicit_runs_full_chain(monkeypatch, isolated_base) -> None:
    """``--phase=all`` is explicit alias for the default."""
    import findajob.prep.orchestrator as orch

    calls: list[str] = []
    monkeypatch.setattr(orch, "_run_prep_phase_a", lambda *a, **kw: calls.append("a") or True)
    monkeypatch.setattr(orch, "_run_prep_phase_b", lambda *a, **kw: calls.append("b"))
    monkeypatch.setattr(orch, "load_env", lambda: None)
    monkeypatch.setattr(orch, "writeback_subprocess", lambda *a, **kw: _NullContext())
    monkeypatch.setattr(
        "sys.argv",
        ["prep_application.py", COMPANY, TITLE, URL, JOB_ID, "--phase=all"],
    )

    orch.main()
    assert calls == ["a", "b"], f"--phase=all must run Phase A then B, got {calls}"


class _NullContext:
    """Minimal context-manager stand-in for ``writeback_subprocess``."""

    def __enter__(self):
        return None  # writeback_subprocess yields the task id, None without a launcher

    def __exit__(self, *args):
        return False


def test_phase_b_validation_failure_resets_to_briefing_ready(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """When Phase B's Step-7 validation fails (resume_md or cover_md
    under MIN_BYTES=500), the orchestrator must take the same recovery
    path as a subprocess crash: reset stage to ``briefing_ready`` (NOT
    ``scored``) and preserve the briefing folder.

    Without this routing, a partial-LLM-output prep would silently roll
    back to ``scored`` and the operator would re-pay Phase A on retry.
    """
    import findajob.prep.orchestrator as orch
    from findajob.prep.orchestrator import _run_prep_phase_a, _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)

    _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)
    assert _read_job(db_path)["stage"] == "briefing_ready"

    # Stub run_role to return a too-short resume — validation will fail
    # because the file size < MIN_BYTES (500).
    def _short_resume_run_role(role: str, prompt: str, **kwargs) -> str:
        if role == "resume_tailor":
            return "# Resume\n\nTiny."  # < 500 bytes
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _short_resume_run_role)

    # A handled failure exits non-zero so the run's task is recorded failed (#1343).
    with pytest.raises(SystemExit) as excinfo:
        _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)
    assert excinfo.value.code == 1

    row = _read_job(db_path)
    assert row["stage"] == "briefing_ready", f"validation failure must reset to briefing_ready, got {row['stage']!r}"
    assert row["prep_folder_path"], "prep_folder_path must be preserved on validation failure"
    assert Path(row["prep_folder_path"]).exists(), "briefing folder must remain on disk"


# ═══════════════════════════════════════════════════════════════════════════
# #956 — spend-ceiling / DB-error mid-prep: reset + notify, never strand
# ═══════════════════════════════════════════════════════════════════════════


def test_phase_a_spend_ceiling_resets_to_scored_and_notifies(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """#956: a spend-ceiling breach mid-Phase-A must roll stage back to
    ``scored`` immediately and fire a prep_failure ntfy — not leave the job
    stranded in ``prep_in_progress`` for up to 60 minutes until the watchdog.

    The Phase A handler caught only ``CalledProcessError``;
    ``LLMSpendCeilingExceeded`` (correctly NOT an ``OpenRouterError``, so
    run_role re-raises it) fell through uncaught."""
    import findajob.prep.orchestrator as orch
    from findajob.llm.openrouter import LLMSpendCeilingExceeded
    from findajob.prep.orchestrator import _run_prep_phase_a

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)  # stage=prep_in_progress

    ntfy_calls: list[dict] = []
    monkeypatch.setattr(orch, "ntfy_send", lambda *a, **kw: ntfy_calls.append(kw))

    def _ceiling_run_role(role: str, prompt: str, **kwargs) -> str:
        raise LLMSpendCeilingExceeded(ceiling_usd=50.0, current_sum_usd=55.0)

    monkeypatch.setattr(orch, "run_role", _ceiling_run_role)

    with pytest.raises(SystemExit):
        _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    row = _read_job(db_path)
    assert row["stage"] == "scored", (
        f"ceiling mid-Phase-A must reset to scored, got {row['stage']!r} "
        "(stranded in prep_in_progress means the 60-min watchdog is the only recovery)"
    )
    assert ntfy_calls, "a prep_failure ntfy must fire on a ceiling breach"
    assert any(kw.get("kind") == "prep_failure" for kw in ntfy_calls)


def test_phase_b_spend_ceiling_resets_to_briefing_ready_and_notifies(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """#956: a spend-ceiling breach mid-Phase-B must roll stage back to
    ``briefing_ready`` (preserving the briefing folder for retry) and fire a
    prep_failure ntfy — never strand the job in ``prep_in_progress``.

    Phase B is entered here at ``prep_in_progress`` to mirror the
    /continue-prep route, which claims the slot before spawning Phase B."""
    import sqlite3 as _sqlite3

    import findajob.prep.orchestrator as orch
    from findajob.llm.openrouter import LLMSpendCeilingExceeded
    from findajob.prep.orchestrator import _run_prep_phase_a, _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)

    # Phase A produces the briefing folder + DB scores Phase B reads on entry.
    _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)
    assert _read_job(db_path)["stage"] == "briefing_ready"

    # Simulate /continue-prep claiming the slot before Phase B runs.
    claim = _sqlite3.connect(db_path)
    claim.execute("UPDATE jobs SET stage='prep_in_progress' WHERE id=?", (JOB_ID,))
    claim.commit()
    claim.close()

    ntfy_calls: list[dict] = []
    monkeypatch.setattr(orch, "ntfy_send", lambda *a, **kw: ntfy_calls.append(kw))

    def _ceiling_on_resume(role: str, prompt: str, **kwargs) -> str:
        if role == "resume_tailor":
            raise LLMSpendCeilingExceeded(ceiling_usd=50.0, current_sum_usd=60.0)
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _ceiling_on_resume)

    with pytest.raises(SystemExit):
        _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    row = _read_job(db_path)
    assert row["stage"] == "briefing_ready", (
        f"ceiling mid-Phase-B must reset to briefing_ready, got {row['stage']!r} "
        "(never stranded in prep_in_progress; briefing preserved for retry without re-paying Phase A)"
    )
    assert row["prep_folder_path"], "briefing folder must be preserved on a ceiling breach"
    assert Path(row["prep_folder_path"]).exists(), "briefing folder must remain on disk"
    assert any(kw.get("kind") == "prep_failure" for kw in ntfy_calls)


def test_phase_a_db_error_resets_to_scored_and_notifies(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """#956 (defensive): a raw ``sqlite3.OperationalError`` surfacing from the
    spend-ceiling gate (pipeline.db missing/half-initialized) mid-prep must be
    caught and recovered like a ceiling breach — reset to ``scored`` + notify —
    not crash uncaught and strand the job. The gate is fail-closed by design
    (DB errors propagate); the orchestrator is the layer that recovers."""
    import sqlite3 as _sqlite3

    import findajob.prep.orchestrator as orch
    from findajob.prep.orchestrator import _run_prep_phase_a

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)

    ntfy_calls: list[dict] = []
    monkeypatch.setattr(orch, "ntfy_send", lambda *a, **kw: ntfy_calls.append(kw))

    def _db_error_run_role(role: str, prompt: str, **kwargs) -> str:
        raise _sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(orch, "run_role", _db_error_run_role)

    with pytest.raises(SystemExit):
        _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    row = _read_job(db_path)
    assert row["stage"] == "scored", f"DB error mid-Phase-A must reset to scored, got {row['stage']!r}"
    assert any(kw.get("kind") == "prep_failure" for kw in ntfy_calls)


def test_phase_a_post_success_db_error_does_not_revert_or_false_notify(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """#956 regression: the new `except sqlite3.OperationalError` wraps the
    whole Phase A body, including the post-commit write_audit. If a transient
    OperationalError fires AFTER stage was committed to briefing_ready, the job
    must NOT be mislabeled as a failure — stage stays briefing_ready (the reset
    is guarded on prep_in_progress) and NO prep_failure ntfy fires (prep
    actually succeeded)."""
    import sqlite3 as _sqlite3

    import findajob.prep.orchestrator as orch
    from findajob.prep.orchestrator import _run_prep_phase_a

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)

    ntfy_calls: list[dict] = []
    monkeypatch.setattr(orch, "ntfy_send", lambda *a, **kw: ntfy_calls.append(kw))

    # Raise OperationalError on the post-commit briefing_ready audit write only.
    real_write_audit = orch.write_audit

    def _failing_write_audit(conn, job_id, field, old, new, *a, **kw):
        if new == "briefing_ready":
            raise _sqlite3.OperationalError("database is locked")
        return real_write_audit(conn, job_id, field, old, new, *a, **kw)

    monkeypatch.setattr(orch, "write_audit", _failing_write_audit)

    with pytest.raises(SystemExit):
        _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    row = _read_job(db_path)
    assert row["stage"] == "briefing_ready", (
        f"a post-success OperationalError must not revert the committed stage, got {row['stage']!r}"
    )
    assert not any(kw.get("kind") == "prep_failure" for kw in ntfy_calls), (
        "prep actually succeeded — no prep_failure ntfy should fire on a post-commit hiccup"
    )


def test_phase_b_post_success_db_error_does_not_revert_or_false_notify(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """#956 regression: the strongest case — Phase B commits materials_drafted
    BEFORE its post-commit write_audit. A transient OperationalError on that
    audit write must NOT revert the completed application to briefing_ready
    (the unguarded reset would have) and must NOT fire a misleading
    prep_failure ntfy."""
    import sqlite3 as _sqlite3

    import findajob.prep.orchestrator as orch
    from findajob.prep.orchestrator import _run_prep_phase_a, _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)

    _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)
    assert _read_job(db_path)["stage"] == "briefing_ready"

    ntfy_calls: list[dict] = []
    monkeypatch.setattr(orch, "ntfy_send", lambda *a, **kw: ntfy_calls.append(kw))

    real_write_audit = orch.write_audit

    def _failing_write_audit(conn, job_id, field, old, new, *a, **kw):
        if new == "materials_drafted":
            raise _sqlite3.OperationalError("database is locked")
        return real_write_audit(conn, job_id, field, old, new, *a, **kw)

    monkeypatch.setattr(orch, "write_audit", _failing_write_audit)

    with pytest.raises(SystemExit):
        _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    row = _read_job(db_path)
    assert row["stage"] == "materials_drafted", (
        f"a post-success OperationalError must not revert materials_drafted, got {row['stage']!r}"
    )
    assert not any(kw.get("kind") == "prep_failure" for kw in ntfy_calls), (
        "prep actually succeeded — no prep_failure ntfy should fire on a post-commit hiccup"
    )


# ═══════════════════════════════════════════════════════════════════════════
# #1098 — marked master-resume sections
# ═══════════════════════════════════════════════════════════════════════════

MARKED_QUOTE = "Turned a struggling night shift into the steadiest team in the building."
MARKED_MASTER = FAKE_MASTER_RESUME + f'\n## Selected Quotes\n*(not for submitted resumes)*\n- "{MARKED_QUOTE}"\n'


def _run_both_phases_recording(
    base: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    master: str | None = None,
    tailor_output: str | None = None,
) -> list[tuple[str, str, dict]]:
    """Run Phase A then Phase B with a run_role stand-in that records every
    call as ``(role, prompt, kwargs)``."""
    import findajob.prep.orchestrator as orch

    if master is not None:
        (base / "candidate_context" / "master_resume.md").write_text(master)
    calls: list[tuple[str, str, dict]] = []

    def _recording(role: str, prompt: str, **kwargs) -> str:
        calls.append((role, prompt, kwargs))
        if role == "resume_tailor" and tailor_output is not None:
            return tailor_output
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _recording)
    _seed_job(str(base / "data" / "pipeline.db"))
    orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)
    orch._run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)
    return calls


def _call(calls: list[tuple[str, str, dict]], role: str) -> tuple[str, str, dict]:
    return next(c for c in calls if c[0] == role)


def _checklist_text(base: Path) -> str:
    folder = Path(_read_job(str(base / "data" / "pipeline.db"))["prep_folder_path"])
    return next(folder.glob("Review Checklist - *.md")).read_text()


def test_tailor_prefix_excludes_marked_section(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    calls = _run_both_phases_recording(isolated_base, monkeypatch, master=MARKED_MASTER)

    tailor_prefix = _call(calls, "resume_tailor")[2]["cached_prefix"]
    assert "History here." in tailor_prefix
    assert "steadiest team" not in tailor_prefix


def test_cover_letter_prefix_extends_tailor_prefix_and_has_marked_text(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    calls = _run_both_phases_recording(isolated_base, monkeypatch, master=MARKED_MASTER)

    tailor_prefix = _call(calls, "resume_tailor")[2]["cached_prefix"]
    cover_prefix = _call(calls, "cover_letter_writer")[2]["cached_prefix"]
    assert cover_prefix.startswith(tailor_prefix), "the cover letter must keep the tailor's cache prefix"
    assert "steadiest team" in cover_prefix


def test_briefing_writer_still_gets_marked_section(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    calls = _run_both_phases_recording(isolated_base, monkeypatch, master=MARKED_MASTER)

    assert "steadiest team" in _call(calls, "briefing_writer")[2]["cached_prefix"]


def test_no_marker_keeps_phase_b_prefixes_unchanged(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    calls = _run_both_phases_recording(isolated_base, monkeypatch)

    expected = (
        f"CANDIDATE PROFILE:\n{FAKE_PROFILE}\n\nMASTER RESUME:\n{FAKE_MASTER_RESUME}\n\n"
        f"Company: {COMPANY}\nTitle: {TITLE}\n\nJD:\n{FAKE_JD}\n\n---\n\n"
    )
    assert _call(calls, "resume_tailor")[2]["cached_prefix"] == expected
    assert _call(calls, "cover_letter_writer")[2]["cached_prefix"] == expected + "---\n\n"


def test_copied_marked_text_is_logged_high_and_in_checklist(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    leaked = "# Resume\n\n## Summary\nTurned a struggling night shift into the steadiest team.\n" + "x" * 600
    _run_both_phases_recording(isolated_base, monkeypatch, master=MARKED_MASTER, tailor_output=leaked)

    events = [e for e in _events(isolate_event_log) if e.get("event") == "resume_marked_content"]
    assert len(events) == 1, events
    assert events[0]["severity"] == "HIGH"
    assert events[0]["count"] == 1
    checklist = _checklist_text(isolated_base)
    assert "Fix before sending" in checklist
    assert "steadiest team" in checklist


def test_clean_resume_logs_no_marked_content_event(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    _run_both_phases_recording(isolated_base, monkeypatch, master=MARKED_MASTER)

    assert not [e for e in _events(isolate_event_log) if e.get("event") == "resume_marked_content"]
    assert "Fix before sending" not in _checklist_text(isolated_base)


def test_checklist_points_to_key_gaps_for_requirements_the_letter_leaves_out(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    _run_both_phases_recording(isolated_base, monkeypatch, master=MARKED_MASTER)

    checklist = _checklist_text(isolated_base)
    assert "Read Key Gaps in the briefing, if it has any: the cover letter leaves them out" in checklist
    assert "fill any [MISSING: ...] placeholders" in checklist


def _resume_text(base: Path) -> str:
    folder = Path(_read_job(str(base / "data" / "pipeline.db"))["prep_folder_path"])
    return next(p for p in folder.glob("* Resume - *.md") if " Resume Changes - " not in p.name).read_text()


def test_invented_education_is_removed_and_logged(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """#1224 criterion 5: the master resume has no Education section, so one
    in the tailored resume was invented and is removed before the file is written."""
    invented = (
        "# Resume\n\n## Summary\nHistory here.\n\n"
        "## Education\n[MISSING: degree, institution, and year if applicable]\n\n"
        "## Certifications\n- Forklift\n" + "x" * 600
    )
    _run_both_phases_recording(isolated_base, monkeypatch, tailor_output=invented)

    resume = _resume_text(isolated_base)
    assert "## Education" not in resume
    assert "[MISSING: degree" not in resume
    assert "## Certifications" in resume
    events = [e for e in _events(isolate_event_log) if e.get("event") == "resume_education_invented_removed"]
    assert len(events) == 1, events


def test_education_from_master_is_kept(isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch) -> None:
    master = "# Resume\n\nHistory here.\n\n## Education\nB.A., Example University\n"
    tailored = "# Resume\n\n## Summary\nHistory here.\n\n## Education\nB.A., Example University\n" + "x" * 600
    _run_both_phases_recording(isolated_base, monkeypatch, master=master, tailor_output=tailored)

    assert "## Education\nB.A., Example University" in _resume_text(isolated_base)
    assert not [e for e in _events(isolate_event_log) if e.get("event") == "resume_education_invented_removed"]


def test_unrecognized_marker_is_logged(isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch) -> None:
    master = "# Resume\n\n## Experience\n- Ran the night shift.\n- This line is not for submitted resumes.\n"
    _run_both_phases_recording(isolated_base, monkeypatch, master=master)

    events = [e for e in _events(isolate_event_log) if e.get("event") == "master_resume_marker_unrecognized"]
    assert len(events) == 1, events


# ═══════════════════════════════════════════════════════════════════════════
# #1099 — the change reviewer gets a computed diff; its quotes are checked
# ═══════════════════════════════════════════════════════════════════════════


def test_reviewer_gets_kept_master_and_line_diff(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    calls = _run_both_phases_recording(isolated_base, monkeypatch, master=MARKED_MASTER)

    prompt = _call(calls, "resume_change_reviewer")[1]
    assert "LINE DIFF:\n" in prompt
    assert "SECTION ORDER IN MASTER:" in prompt
    assert "steadiest team" not in prompt


def test_fabricated_claim_is_marked_and_counted(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    import json

    import findajob.prep.orchestrator as orch

    fabricated = json.dumps({"added": [{"text": "certified forklift trainer", "section": "Summary", "reason": "JD"}]})

    def _reviewer_fabricates(role: str, prompt: str, **kwargs) -> str:
        if role == "resume_change_reviewer":
            return fabricated
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _reviewer_fabricates)
    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)
    orch._run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    folder = Path(_read_job(db_path)["prep_folder_path"])
    changes = next(folder.glob("* Resume Changes - *.md")).read_text()
    assert '[UNVERIFIED] "certified forklift trainer"' in changes
    events = [e for e in _events(isolate_event_log) if e.get("event") == "change_report_checked"]
    assert len(events) == 1, events
    assert (events[0]["claims"], events[0]["unsupported"], events[0]["parse_failed"]) == (1, 1, False)


# ═══════════════════════════════════════════════════════════════════════════
# #1142 — an unexpected error in main() resets by phase, not always to scored
# ═══════════════════════════════════════════════════════════════════════════


def _claim_prep_slot(db_path: str) -> None:
    import sqlite3 as _sqlite3

    claim = _sqlite3.connect(db_path)
    claim.execute("UPDATE jobs SET stage='prep_in_progress' WHERE id=?", (JOB_ID,))
    claim.commit()
    claim.close()


def _run_main_expecting_oserror(monkeypatch, phase_flag: str) -> None:
    import findajob.prep.orchestrator as orch

    monkeypatch.setattr(orch, "load_env", lambda: None)
    monkeypatch.setattr(orch, "writeback_subprocess", lambda *a, **kw: _NullContext())
    monkeypatch.setattr("sys.argv", ["prep_application.py", COMPANY, TITLE, URL, JOB_ID, phase_flag])
    with pytest.raises(OSError):
        orch.main()


def test_main_unexpected_error_in_phase_b_resets_to_briefing_ready(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)
    _claim_prep_slot(db_path)

    def _disk_error_on_resume(role: str, prompt: str, **kwargs) -> str:
        if role == "resume_tailor":
            raise OSError("simulated disk error")
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _disk_error_on_resume)
    _run_main_expecting_oserror(monkeypatch, "--phase=b")

    row = _read_job(db_path)
    assert row["stage"] == "briefing_ready", row["stage"]
    assert row["prep_folder_path"], "the briefing folder must stay linked"
    assert Path(row["prep_folder_path"]).exists()
    assert [e for e in _events(isolate_event_log) if e.get("event") == "prep_failed"]


def test_main_unexpected_error_in_phase_a_resets_to_scored(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    _claim_prep_slot(db_path)

    def _disk_error_on_research(role: str, prompt: str, **kwargs) -> str:
        if role == "company_researcher":
            raise OSError("simulated disk error")
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _disk_error_on_research)
    _run_main_expecting_oserror(monkeypatch, "--phase=a")

    assert _read_job(db_path)["stage"] == "scored"
    assert [e for e in _events(isolate_event_log) if e.get("event") == "prep_failed"]


def test_main_unexpected_error_in_phase_b_of_full_run_keeps_briefing(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """In --phase=all, Phase B runs at briefing_ready (Phase A committed it),
    so the guarded Phase B reset is a no-op and the briefing stays linked."""
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    _claim_prep_slot(db_path)

    def _disk_error_on_resume(role: str, prompt: str, **kwargs) -> str:
        if role == "resume_tailor":
            raise OSError("simulated disk error")
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _disk_error_on_resume)
    _run_main_expecting_oserror(monkeypatch, "--phase=all")

    row = _read_job(db_path)
    assert row["stage"] == "briefing_ready", row["stage"]
    assert row["prep_folder_path"]
    assert Path(row["prep_folder_path"]).exists()


def test_full_run_skips_phase_b_when_phase_a_fails(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """--phase=all: a Phase A failure (here, no usable JD) already reset the job
    and sent one failure notice and exited 1, so Phase B must not run and send a
    second missing-folder one (#1142, #1343)."""
    import sqlite3 as _sqlite3

    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    conn = _sqlite3.connect(db_path)
    conn.execute("UPDATE jobs SET raw_jd_text='' WHERE id=?", (JOB_ID,))
    conn.commit()
    conn.close()

    ntfy_calls: list[dict] = []
    monkeypatch.setattr(orch, "ntfy_send", lambda *a, **kw: ntfy_calls.append(kw))
    phase_b_calls: list[tuple] = []
    monkeypatch.setattr(orch, "_run_prep_phase_b", lambda *a, **kw: phase_b_calls.append(a))
    monkeypatch.setattr(orch, "load_env", lambda: None)
    monkeypatch.setattr(orch, "writeback_subprocess", lambda *a, **kw: _NullContext())
    monkeypatch.setattr("sys.argv", ["prep_application.py", COMPANY, TITLE, URL, JOB_ID, "--phase=all"])

    with pytest.raises(SystemExit) as excinfo:
        orch.main()

    assert excinfo.value.code == 1
    assert phase_b_calls == []
    assert [kw.get("kind") for kw in ntfy_calls] == ["prep_failure"]
    assert _read_job(db_path)["stage"] == "scored"


def _launch_task_env(db_path: str, monkeypatch, *, kind: str = "prep") -> int:
    """Insert a running background_tasks row and expose it as the launcher does."""
    from findajob.background_tasks import TASK_ID_ENV_VAR, record_start

    conn = sqlite3.connect(db_path)
    task_id = record_start(conn, job_id=JOB_ID, kind=kind)
    conn.close()
    monkeypatch.setenv(TASK_ID_ENV_VAR, str(task_id))
    return task_id


def test_main_records_a_handled_phase_a_failure_as_failed(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """A Phase A run that resets the job (here, no usable JD) and exits must be
    recorded ``failed``, not ``succeeded`` (#1343)."""
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE jobs SET raw_jd_text='' WHERE id=?", (JOB_ID,))
    conn.commit()
    conn.close()
    task_id = _launch_task_env(db_path, monkeypatch)
    _capture_ntfy(monkeypatch)
    monkeypatch.setattr(orch, "load_env", lambda: None)
    monkeypatch.setattr("sys.argv", ["prep_application.py", COMPANY, TITLE, URL, JOB_ID, "--phase=a"])

    with pytest.raises(SystemExit) as excinfo:
        orch.main()

    assert excinfo.value.code == 1
    assert _read_job(db_path)["stage"] == "scored"
    assert _task_status(db_path, task_id) == "failed"


def test_main_records_a_handled_phase_b_failure_as_failed(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """Phase B validation failure resets to briefing_ready and must record the run failed (#1343)."""
    import findajob.prep.orchestrator as orch
    from findajob.prep.orchestrator import _run_prep_phase_a

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)
    assert _read_job(db_path)["stage"] == "briefing_ready"

    def _short_resume_run_role(role: str, prompt: str, **kwargs) -> str:
        if role == "resume_tailor":
            return "# Resume\n\nTiny."
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _short_resume_run_role)
    task_id = _launch_task_env(db_path, monkeypatch, kind="prep_phase_b")
    _capture_ntfy(monkeypatch)
    monkeypatch.setattr(orch, "load_env", lambda: None)
    monkeypatch.setattr("sys.argv", ["prep_application.py", COMPANY, TITLE, URL, JOB_ID, "--phase=b"])

    with pytest.raises(SystemExit) as excinfo:
        orch.main()

    assert excinfo.value.code == 1
    assert _read_job(db_path)["stage"] == "briefing_ready"
    assert _task_status(db_path, task_id) == "failed"


def test_main_error_before_dispatch_still_resets(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """The old shim also caught an error from ``load_env``; moving the catch
    into ``main()`` must not leave such a job stuck at prep_in_progress."""
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    _claim_prep_slot(db_path)

    def _boom() -> None:
        raise OSError("simulated unreadable .env")

    monkeypatch.setattr(orch, "load_env", _boom)
    monkeypatch.setattr(orch, "writeback_subprocess", lambda *a, **kw: _NullContext())
    monkeypatch.setattr("sys.argv", ["prep_application.py", COMPANY, TITLE, URL, JOB_ID, "--phase=a"])
    with pytest.raises(OSError):
        orch.main()

    assert _read_job(db_path)["stage"] == "scored"


def test_prep_shim_has_no_stage_reset_logic() -> None:
    shim = Path(__file__).resolve().parents[1] / "scripts" / "prep_application.py"
    text = shim.read_text()
    assert "reset_prep" not in text
    assert "connect(" not in text


# ═══════════════════════════════════════════════════════════════════════════
# #1141 — a finishing prep must not clobber a row the operator moved mid-run
# ═══════════════════════════════════════════════════════════════════════════


def _set_stage_when_role_runs(monkeypatch, db_path: str, role_name: str, **cols: str) -> None:
    """Make ``run_role`` update the jobs row when ``role_name`` runs — the
    stand-in for an operator action (or a watchdog reset) landing mid-prep."""
    import findajob.prep.orchestrator as orch

    def _run_role(role: str, prompt: str, **kwargs) -> str:
        if role == role_name:
            conn = sqlite3.connect(db_path)
            sets = ", ".join(f"{col}=?" for col in cols)
            conn.execute(f"UPDATE jobs SET {sets} WHERE id=?", (*cols.values(), JOB_ID))
            conn.commit()
            conn.close()
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _run_role)


def _capture_ntfy(monkeypatch) -> list[str]:
    import findajob.prep.orchestrator as orch

    titles: list[str] = []
    monkeypatch.setattr(orch, "ntfy_send", lambda title, *a, **k: titles.append(title))
    return titles


def _stage_audit_targets(db_path: str) -> list[str]:
    conn = sqlite3.connect(db_path)
    rows = conn.execute("SELECT new_value FROM audit_log WHERE job_id=? AND field_changed='stage'", (JOB_ID,))
    targets = [r[0] for r in rows]
    conn.close()
    return targets


@pytest.mark.parametrize("moved_to", ["rejected", "waitlisted"])
def test_phase_a_discards_its_result_when_the_row_moved_mid_run(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch, moved_to
) -> None:
    from findajob.prep.orchestrator import _run_prep_phase_a

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    _set_stage_when_role_runs(monkeypatch, db_path, "fit_analyst", stage=moved_to)
    ntfy = _capture_ntfy(monkeypatch)

    with pytest.raises(PrepNotApplied):
        _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    row = _read_job(db_path)
    assert row["stage"] == moved_to
    assert row["prep_folder_path"] is None, "a discarded Phase A must not point the row at its folder"
    assert "briefing_ready" not in _stage_audit_targets(db_path)
    assert not any(t.startswith("Briefing ready") for t in ntfy)


@pytest.mark.parametrize("moved_to", ["rejected", "waitlisted"])
def test_phase_b_in_phase_all_keeps_a_reject_that_landed_mid_run(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch, moved_to
) -> None:
    """``--phase=all`` runs Phase B on a ``briefing_ready`` row, so the web
    routes cannot refuse the move. The final write is what must hold."""
    from findajob.prep.orchestrator import _run_prep_phase_a, _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    assert _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID) is True
    moved_folder = str(isolated_base / "companies" / f"_{moved_to}" / "moved")
    _set_stage_when_role_runs(
        monkeypatch, db_path, "cover_letter_writer", stage=moved_to, prep_folder_path=moved_folder
    )
    ntfy = _capture_ntfy(monkeypatch)

    with pytest.raises(PrepNotApplied):
        _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    row = _read_job(db_path)
    assert row["stage"] == moved_to
    assert row["prep_folder_path"] == moved_folder, "the folder must stay where the operator's move put it"
    assert "materials_drafted" not in _stage_audit_targets(db_path)
    assert not any(t.startswith("Drafts ready") for t in ntfy)


def test_phase_b_does_not_flip_a_row_the_watchdog_reset(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """A ``--phase=b`` run starts at ``prep_in_progress``. If the watchdog
    resets the row to ``briefing_ready`` mid-run, the late finish is stale."""
    from findajob.prep.orchestrator import _run_prep_phase_a, _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    assert _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID) is True
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE jobs SET stage='prep_in_progress' WHERE id=?", (JOB_ID,))  # the Continue-prep claim
    conn.commit()
    conn.close()
    _set_stage_when_role_runs(monkeypatch, db_path, "cover_letter_writer", stage="briefing_ready")

    with pytest.raises(PrepNotApplied):
        _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    assert _read_job(db_path)["stage"] == "briefing_ready"
    assert "materials_drafted" not in _stage_audit_targets(db_path)


def test_phase_b_failure_does_not_revive_a_rejected_row(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """The Phase B failure reset is guarded the same way as the success write."""
    import findajob.prep.orchestrator as orch
    from findajob.prep.orchestrator import _run_prep_phase_a, _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    assert _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID) is True
    real_run = orch.subprocess.run

    def _reject_then_crash(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) > 1 and "find_contacts.py" in str(cmd[1]):
            conn = sqlite3.connect(db_path)
            conn.execute("UPDATE jobs SET stage='rejected' WHERE id=?", (JOB_ID,))
            conn.commit()
            conn.close()
            raise subprocess.CalledProcessError(returncode=1, cmd=cmd)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(orch.subprocess, "run", _reject_then_crash)

    with pytest.raises(SystemExit):
        _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    assert _read_job(db_path)["stage"] == "rejected"


@pytest.mark.parametrize("stage", ["scored", "rejected", "waitlisted"])
def test_phase_a_refuses_a_row_that_was_never_claimed(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch, stage
) -> None:
    """Phase A spends nothing on a row that is not ``prep_in_progress`` — its
    final write would be discarded anyway."""
    import findajob.prep.orchestrator as orch
    from findajob.prep.orchestrator import _run_prep_phase_a

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path, stage=stage)
    roles: list[str] = []
    monkeypatch.setattr(orch, "run_role", lambda role, *a, **k: roles.append(role) or "")

    with pytest.raises(PrepNotApplied):
        _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    assert roles == []
    assert _read_job(db_path)["stage"] == stage


@pytest.mark.parametrize("stage", ["scored", "rejected", "waitlisted", "materials_drafted"])
def test_phase_b_refuses_an_unexpected_entry_stage(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch, stage
) -> None:
    import findajob.prep.orchestrator as orch
    from findajob.prep.orchestrator import _run_prep_phase_a, _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    assert _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID) is True
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE jobs SET stage=? WHERE id=?", (stage, JOB_ID))
    conn.commit()
    conn.close()
    roles: list[str] = []
    monkeypatch.setattr(orch, "run_role", lambda role, *a, **k: roles.append(role) or "")

    with pytest.raises(PrepNotApplied):
        _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    assert roles == []
    assert _read_job(db_path)["stage"] == stage


def test_phase_b_failure_leaves_a_row_a_second_run_claimed(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """A ``--phase=all`` Phase B starts at ``briefing_ready``. If Continue prep
    or Regenerate claims the row for a second run and this run then fails,
    its reset must not knock the second run's ``prep_in_progress`` back."""
    import findajob.prep.orchestrator as orch
    from findajob.prep.orchestrator import _run_prep_phase_a, _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    assert _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID) is True
    real_run = orch.subprocess.run

    def _claimed_then_crash(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) > 1 and "find_contacts.py" in str(cmd[1]):
            conn = sqlite3.connect(db_path)
            conn.execute("UPDATE jobs SET stage='prep_in_progress' WHERE id=?", (JOB_ID,))
            conn.commit()
            conn.close()
            raise subprocess.CalledProcessError(returncode=1, cmd=cmd)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(orch.subprocess, "run", _claimed_then_crash)
    ntfy = _capture_ntfy(monkeypatch)

    with pytest.raises(SystemExit):
        _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    assert _read_job(db_path)["stage"] == "prep_in_progress"
    assert not any(t.startswith("Prep failed") for t in ntfy)


def test_main_unexpected_error_in_phase_b_of_full_run_leaves_a_second_runs_claim(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """#1141: a --phase=all run's Phase B is at briefing_ready. If a second run
    claims the row and this run then hits an unexpected error, recovery must
    not reset the second run's prep_in_progress."""
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)

    def _claimed_then_disk_error(role: str, prompt: str, **kwargs) -> str:
        if role == "resume_tailor":
            _claim_prep_slot(db_path)  # Continue prep for a second run
            raise OSError("simulated disk error")
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _claimed_then_disk_error)
    _run_main_expecting_oserror(monkeypatch, "--phase=all")

    assert _read_job(db_path)["stage"] == "prep_in_progress"


# ═══════════════════════════════════════════════════════════════════════════
# #1319 — the run token: an old run's terminal write must not land on a newer
# run's claim
# ═══════════════════════════════════════════════════════════════════════════


def _start_task(db_path: str, kind: str = "prep") -> int:
    from findajob.background_tasks import record_start

    conn = sqlite3.connect(db_path)
    try:
        return record_start(conn, job_id=JOB_ID, kind=kind)
    finally:
        conn.close()


def _task_status(db_path: str, task_id: int) -> str:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT status FROM background_tasks WHERE id=?", (task_id,)).fetchone()[0]
    finally:
        conn.close()


def _reap_and_reflag(db_path: str, old_task: int, *, start_new_task: bool) -> int | None:
    """The watchdog fails the old task and resets the job; the operator
    re-flags it (a new claim); optionally the new run records its task."""
    from findajob.actions import reset_prep_to_scored
    from findajob.background_tasks import record_failed

    conn = sqlite3.connect(db_path)
    try:
        record_failed(conn, old_task, "reaped")
        assert reset_prep_to_scored(conn, JOB_ID, reason="watchdog")
        conn.execute("UPDATE jobs SET stage='prep_in_progress' WHERE id=?", (JOB_ID,))
        conn.commit()
    finally:
        conn.close()
    return _start_task(db_path) if start_new_task else None


def test_phase_a_final_write_after_a_reflag_claim_affects_no_rows(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    old_task = _start_task(db_path)
    new_task: list[int | None] = []

    def _run_role(role: str, prompt: str, **kwargs) -> str:
        if role == "fit_analyst":
            new_task.append(_reap_and_reflag(db_path, old_task, start_new_task=True))
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _run_role)

    with pytest.raises(PrepNotApplied):
        orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID, task_id=old_task)

    row = _read_job(db_path)
    assert row["stage"] == "prep_in_progress"
    assert row["prep_folder_path"] is None
    assert "briefing_ready" not in _stage_audit_targets(db_path)
    assert new_task[0] is not None
    assert _task_status(db_path, new_task[0]) == "running"


def test_phase_a_reaped_run_is_blocked_before_the_new_task_row_exists(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """The window between the re-flag's claim and its ``record_start``: the
    reaped run's own task is already ``failed``, so its write is refused."""
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    old_task = _start_task(db_path)

    def _run_role(role: str, prompt: str, **kwargs) -> str:
        if role == "fit_analyst":
            _reap_and_reflag(db_path, old_task, start_new_task=False)
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _run_role)

    with pytest.raises(PrepNotApplied):
        orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID, task_id=old_task)

    row = _read_job(db_path)
    assert row["stage"] == "prep_in_progress"
    assert row["prep_folder_path"] is None
    assert "briefing_ready" not in _stage_audit_targets(db_path)


def test_phase_a_with_its_own_running_task_still_lands(isolated_base, mocked_orchestrator, isolate_event_log) -> None:
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    task = _start_task(db_path)

    assert orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID, task_id=task) is True
    assert _read_job(db_path)["stage"] == "briefing_ready"


def test_phase_all_phase_b_write_is_dropped_after_flag_for_prep_resumes_the_briefing(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """While a ``--phase=all`` run is in Phase B (row at ``briefing_ready``),
    Flag for Prep claims it, and the new run's Phase A resume writes
    ``briefing_ready`` again. The stage matches the old run's guard, so only
    the run token keeps its late ``materials_drafted`` write out."""
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    old_task = _start_task(db_path)
    assert orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID, task_id=old_task) is True
    ntfy = _capture_ntfy(monkeypatch)

    def _run_role(role: str, prompt: str, **kwargs) -> str:
        if role == "cover_letter_writer":
            _claim_prep_slot(db_path)
            _start_task(db_path)  # the newer run's task row
            conn = sqlite3.connect(db_path)
            conn.execute("UPDATE jobs SET stage='briefing_ready' WHERE id=?", (JOB_ID,))  # its Phase A resume
            conn.commit()
            conn.close()
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _run_role)

    with pytest.raises(PrepNotApplied):
        orch._run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID, task_id=old_task)

    assert _read_job(db_path)["stage"] == "briefing_ready"
    assert "materials_drafted" not in _stage_audit_targets(db_path)
    assert not any(t.startswith("Drafts ready") for t in ntfy)


def test_phase_all_phase_b_write_is_refused_after_the_watchdog_failed_its_task(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """A run whose task is not ``running`` never writes: the watchdog failed this
    ``--phase=all`` run's task mid-Phase B, so its result is refused and the job
    stays at ``briefing_ready``."""
    import findajob.prep.orchestrator as orch
    from findajob.background_tasks import record_failed

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    old_task = _start_task(db_path)
    assert orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID, task_id=old_task) is True
    ntfy = _capture_ntfy(monkeypatch)

    def _run_role(role: str, prompt: str, **kwargs) -> str:
        if role == "cover_letter_writer":
            conn = sqlite3.connect(db_path)
            record_failed(conn, old_task, "reaped")
            conn.close()
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _run_role)

    with pytest.raises(PrepNotApplied):
        orch._run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID, task_id=old_task)

    assert _read_job(db_path)["stage"] == "briefing_ready"
    assert "materials_drafted" not in _stage_audit_targets(db_path)
    assert not any(t.startswith("Drafts ready") for t in ntfy)
    assert _task_status(db_path, old_task) == "failed"


def test_phase_all_phase_b_failure_reset_is_refused_once_its_task_failed(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """The failure reset obeys the same rule: a reaped run's task is ``failed``,
    so it neither resets the row, writes an audit row, nor sends a failure notice."""
    import findajob.prep.orchestrator as orch
    from findajob.background_tasks import record_failed

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path, stage="briefing_ready")
    old_task = _start_task(db_path)
    conn = sqlite3.connect(db_path)
    record_failed(conn, old_task, "reaped")
    ntfy = _capture_ntfy(monkeypatch)

    result = orch._handle_phase_b_failure(
        conn, JOB_ID, COMPANY, TITLE, "validation_failed", expected_stage="briefing_ready", task_id=old_task
    )
    conn.close()

    assert result is False
    assert _stage_audit_targets(db_path) == []
    assert not any(t.startswith("Prep failed") for t in ntfy)


def test_phase_b_alone_write_is_blocked_once_its_task_was_reaped(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """``--phase=b`` enters at ``prep_in_progress``: a reaped run's task is
    ``failed``, so its late write is refused even before a newer task exists."""
    import findajob.prep.orchestrator as orch
    from findajob.actions import reset_prep_to_briefing_ready
    from findajob.background_tasks import record_failed

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    assert orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID) is True
    _claim_prep_slot(db_path)  # the Continue-prep claim
    old_task = _start_task(db_path, kind="prep_phase_b")

    def _run_role(role: str, prompt: str, **kwargs) -> str:
        if role == "cover_letter_writer":
            conn = sqlite3.connect(db_path)
            record_failed(conn, old_task, "reaped")
            reset_prep_to_briefing_ready(conn, JOB_ID, reason="watchdog")
            conn.close()
            _claim_prep_slot(db_path)  # a second Continue-prep, no task row yet
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _run_role)

    with pytest.raises(PrepNotApplied):
        orch._run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID, task_id=old_task)

    assert _read_job(db_path)["stage"] == "prep_in_progress"
    assert "materials_drafted" not in _stage_audit_targets(db_path)


def test_phase_a_failure_reset_leaves_a_newer_runs_claim(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """An old Phase A that hits the spend ceiling after the job was reaped and
    re-flagged must not reset the new run's ``prep_in_progress`` claim."""
    import findajob.prep.orchestrator as orch
    from findajob.llm.openrouter import LLMSpendCeilingExceeded

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    old_task = _start_task(db_path)
    ntfy = _capture_ntfy(monkeypatch)

    def _run_role(role: str, prompt: str, **kwargs) -> str:
        if role == "fit_analyst":
            _reap_and_reflag(db_path, old_task, start_new_task=True)
            raise LLMSpendCeilingExceeded(ceiling_usd=50.0, current_sum_usd=55.0)
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _run_role)

    with pytest.raises(SystemExit):
        orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID, task_id=old_task)

    assert _read_job(db_path)["stage"] == "prep_in_progress"
    assert not any(t.startswith("Prep failed") for t in ntfy)


def test_phase_a_subprocess_failure_reset_leaves_a_newer_runs_claim(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    old_task = _start_task(db_path)
    _capture_ntfy(monkeypatch)

    def _run_role(role: str, prompt: str, **kwargs) -> str:
        if role == "fit_analyst":
            _reap_and_reflag(db_path, old_task, start_new_task=True)
            raise subprocess.CalledProcessError(returncode=1, cmd=["pandoc"])
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _run_role)

    with pytest.raises(SystemExit):
        orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID, task_id=old_task)

    assert _read_job(db_path)["stage"] == "prep_in_progress"


def test_phase_b_failure_reset_leaves_a_newer_runs_claim(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """A ``--phase=b`` run that fails after its task was reaped and Continue
    prep was clicked again must not reset the new run's claim."""
    import findajob.prep.orchestrator as orch
    from findajob.actions import reset_prep_to_briefing_ready
    from findajob.background_tasks import record_failed
    from findajob.llm.openrouter import LLMSpendCeilingExceeded

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    assert orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID) is True
    _claim_prep_slot(db_path)
    old_task = _start_task(db_path, kind="prep_phase_b")
    ntfy = _capture_ntfy(monkeypatch)

    def _run_role(role: str, prompt: str, **kwargs) -> str:
        if role == "cover_letter_writer":
            conn = sqlite3.connect(db_path)
            record_failed(conn, old_task, "reaped")
            reset_prep_to_briefing_ready(conn, JOB_ID, reason="watchdog")
            conn.close()
            _claim_prep_slot(db_path)
            _start_task(db_path, kind="prep_phase_b")
            raise LLMSpendCeilingExceeded(ceiling_usd=50.0, current_sum_usd=60.0)
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _run_role)

    with pytest.raises(SystemExit):
        orch._run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID, task_id=old_task)

    assert _read_job(db_path)["stage"] == "prep_in_progress"
    assert not any(t.startswith("Prep failed") for t in ntfy)


def test_main_unexpected_error_leaves_a_newer_runs_claim(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """The recovery in ``main()`` reads the run token from the environment."""
    import findajob.prep.orchestrator as orch
    from findajob.background_tasks import TASK_ID_ENV_VAR

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    old_task = _start_task(db_path)
    monkeypatch.setenv(TASK_ID_ENV_VAR, str(old_task))

    def _run_role(role: str, prompt: str, **kwargs) -> str:
        if role == "fit_analyst":
            _reap_and_reflag(db_path, old_task, start_new_task=True)
            raise OSError("simulated disk error")
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _run_role)
    monkeypatch.setattr(orch, "load_env", lambda: None)
    monkeypatch.setattr("sys.argv", ["prep_application.py", COMPANY, TITLE, URL, JOB_ID, "--phase=a"])

    with pytest.raises(OSError):
        orch.main()

    assert _read_job(db_path)["stage"] == "prep_in_progress"


def test_resume_of_a_stale_run_leaves_a_newer_runs_claim(isolated_base, mocked_orchestrator, isolate_event_log) -> None:
    """Phase A's resume (#1222) moves ``prep_in_progress`` to ``briefing_ready``;
    a reaped run must not do that to a newer run's claim."""
    from findajob.actions import resurface_briefing
    from findajob.background_tasks import record_failed

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    import findajob.prep.orchestrator as orch

    assert orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID) is True
    _claim_prep_slot(db_path)  # row at prep_in_progress with a briefing folder
    old_task = _start_task(db_path)
    conn = sqlite3.connect(db_path)
    record_failed(conn, old_task, "reaped")
    conn.close()
    _start_task(db_path)  # the newer run

    conn = sqlite3.connect(db_path)
    try:
        assert resurface_briefing(conn, JOB_ID, from_stage="prep_in_progress", task_id=old_task) is False
        assert resurface_briefing(conn, JOB_ID, from_stage="prep_in_progress") is True  # no token: stage-only guard
    finally:
        conn.close()


# ═══════════════════════════════════════════════════════════════════════════
# #1319 — a run that does not apply exits 3 and is recorded failed
# ═══════════════════════════════════════════════════════════════════════════


def _run_main_with_task(
    monkeypatch, db_path: str, task_id: int, phase_flag: str
) -> pytest.ExceptionInfo[SystemExit] | None:
    """Run ``main()`` with the real writeback context and the launcher's env var."""
    import findajob.prep.orchestrator as orch
    from findajob.background_tasks import TASK_ID_ENV_VAR

    monkeypatch.setenv(TASK_ID_ENV_VAR, str(task_id))
    monkeypatch.setattr(orch, "load_env", lambda: None)
    monkeypatch.setattr("sys.argv", ["prep_application.py", COMPANY, TITLE, URL, JOB_ID, phase_flag])
    try:
        orch.main()
    except SystemExit as exc:
        return exc  # type: ignore[return-value]
    return None


def _task_error(db_path: str, task_id: int) -> str:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT error_message FROM background_tasks WHERE id=?", (task_id,)).fetchone()[0] or ""
    finally:
        conn.close()


def test_main_records_a_refused_run_as_failed(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path, stage="scored")
    task = _start_task(db_path)

    exc = _run_main_with_task(monkeypatch, db_path, task, "--phase=a")

    assert exc is not None
    assert exc.code == 3
    assert _task_status(db_path, task) == "failed"
    assert "prep_not_claimed" in _task_error(db_path, task)
    assert _read_job(db_path)["stage"] == "scored"


def test_main_records_a_discarded_run_as_failed(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    task = _start_task(db_path)
    _set_stage_when_role_runs(monkeypatch, db_path, "fit_analyst", stage="rejected")

    exc = _run_main_with_task(monkeypatch, db_path, task, "--phase=a")

    assert exc is not None
    assert exc.code == 3
    assert _task_status(db_path, task) == "failed"
    assert "prep_result_discarded" in _task_error(db_path, task)
    assert _read_job(db_path)["stage"] == "rejected"


def test_main_records_a_discarded_phase_b_of_a_full_run_as_failed(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    task = _start_task(db_path)
    _set_stage_when_role_runs(monkeypatch, db_path, "cover_letter_writer", stage="rejected")

    exc = _run_main_with_task(monkeypatch, db_path, task, "--phase=all")

    assert exc is not None
    assert exc.code == 3
    assert "prep_result_discarded: phase=b" in _task_error(db_path, task)
    assert _task_status(db_path, task) == "failed"


def test_main_records_a_completed_run_as_succeeded(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    task = _start_task(db_path)

    assert _run_main_with_task(monkeypatch, db_path, task, "--phase=all") is None

    assert _read_job(db_path)["stage"] == "materials_drafted"
    assert _task_status(db_path, task) == "succeeded"


def test_prep_not_applied_exits_three_and_names_the_event() -> None:
    exc = PrepNotApplied("prep_not_claimed", phase="a", stage="scored")
    assert isinstance(exc, SystemExit)
    assert exc.code == 3
    assert str(exc) == "prep_not_claimed: phase=a stage=scored"


# ── free-mode pause (#1355) ────────────────────────────────────────────────
#
# A pause is not a failure: the job resets as it does after one (Phase A to
# scored, Phase B to briefing_ready), but prep writes no .failed_prep sentinel,
# sends no prep_failure notice, logs no failure event and exits 4 so the task
# is recorded "paused".


def _free_pause(reason: str = "daily_cap", role: str = "fit_analyst"):
    from findajob.llm.openrouter import FreeModelsPaused

    return FreeModelsPaused(reason=reason, role=role)


def _capture_ntfy_calls(monkeypatch) -> list[tuple[str, str, str]]:
    import findajob.prep.orchestrator as orch

    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(orch, "ntfy_send", lambda title, body, **kw: calls.append((title, body, kw.get("kind", ""))))
    return calls


def _raise_pause_in_role(monkeypatch, role_name: str, exc) -> None:
    import findajob.prep.orchestrator as orch

    def _run_role(role: str, prompt: str, **kwargs) -> str:
        if role == role_name:
            raise exc
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _run_role)


def _assert_no_failure_record(base: Path, ntfy_calls, events: list[dict]) -> None:
    assert not list(base.rglob(".failed_prep")), "a pause must not write the failure sentinel"
    assert not list(base.rglob(".failed_subprocess"))
    kinds = [k for _t, _b, k in ntfy_calls]
    assert "prep_failure" not in kinds, kinds
    names = {e.get("event") for e in events}
    assert not names & {"prep_failed", "prep_runtime_failed", "prep_phase_b_failed", "prep_subprocess_failed"}, names


@pytest.mark.parametrize("reason", ["daily_cap", "model_unavailable", "busy"])
def test_phase_a_free_pause_resets_to_scored_without_failing(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch, reason
) -> None:
    from findajob.background_tasks import PAUSED_EXIT_CODE
    from findajob.llm import free_mode
    from findajob.prep.orchestrator import _run_prep_phase_a

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    ntfy_calls = _capture_ntfy_calls(monkeypatch)
    exc = _free_pause(reason)
    _raise_pause_in_role(monkeypatch, "fit_analyst", exc)

    with pytest.raises(SystemExit) as excinfo:
        _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    assert excinfo.value.code == PAUSED_EXIT_CODE == 4
    assert excinfo.value.__cause__ is exc
    assert _read_job(db_path)["stage"] == "scored"
    events = _events(isolate_event_log)
    _assert_no_failure_record(isolated_base, ntfy_calls, events)
    assert [(k, b) for _t, b, k in ntfy_calls] == [("prep_paused", free_mode.message_for(exc))]
    assert [e for e in events if e.get("event") == "prep_paused"][0]["reason"] == reason


def test_phase_b_free_pause_resets_to_briefing_ready_without_failing(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    from findajob.background_tasks import PAUSED_EXIT_CODE
    from findajob.llm import free_mode
    from findajob.prep.orchestrator import _run_prep_phase_a, _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)
    claim = sqlite3.connect(db_path)
    claim.execute("UPDATE jobs SET stage='prep_in_progress' WHERE id=?", (JOB_ID,))
    claim.commit()
    claim.close()
    ntfy_calls = _capture_ntfy_calls(monkeypatch)
    exc = _free_pause("daily_cap", role="cover_letter_writer")
    _raise_pause_in_role(monkeypatch, "cover_letter_writer", exc)

    with pytest.raises(SystemExit) as excinfo:
        _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    assert excinfo.value.code == PAUSED_EXIT_CODE
    row = _read_job(db_path)
    assert row["stage"] == "briefing_ready"
    assert row["prep_folder_path"] and Path(row["prep_folder_path"]).exists(), "the briefing folder is kept"
    events = _events(isolate_event_log)
    _assert_no_failure_record(isolated_base, ntfy_calls, events)
    assert [(k, b) for _t, b, k in ntfy_calls] == [("prep_paused", free_mode.message_for(exc))]
    assert any(e.get("event") == "prep_paused" for e in events)


def _to_phase_b_entry(isolated_base, db_path: str) -> None:
    from findajob.prep.orchestrator import _run_prep_phase_a

    _seed_job(db_path)
    _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)
    claim = sqlite3.connect(db_path)
    claim.execute("UPDATE jobs SET stage='prep_in_progress' WHERE id=?", (JOB_ID,))
    claim.commit()
    claim.close()


def _find_contacts_exits(monkeypatch, returncode: int) -> None:
    """Make the find_contacts subprocess exit with ``returncode`` (check=True raises)."""
    import findajob.prep.orchestrator as orch

    real = orch.subprocess.run

    def _run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) > 1 and "find_contacts.py" in str(cmd[1]):
            raise subprocess.CalledProcessError(returncode, cmd, output=b"", stderr=b"boom")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(orch.subprocess, "run", _run)


@pytest.mark.parametrize("pause_active", [True, False])
def test_find_contacts_exit_4_pauses_phase_b_without_failing(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch, pause_active
) -> None:
    """The contacts step reports a free-model pause with exit code 4. Prep reads it
    as a pause (daily cap while a pause is recorded, otherwise busy), never as a
    subprocess failure."""
    from datetime import UTC, datetime, timedelta

    from findajob.llm import free_mode
    from findajob.prep.orchestrator import _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _to_phase_b_entry(isolated_base, db_path)
    ntfy_calls = _capture_ntfy_calls(monkeypatch)
    if pause_active:
        free_mode.record_pause(datetime.now(UTC) + timedelta(hours=3), "outreach_drafter", base=isolated_base)
    monkeypatch.setattr("findajob.paths.BASE", str(isolated_base))
    _find_contacts_exits(monkeypatch, 4)

    with pytest.raises(SystemExit) as excinfo:
        _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    assert excinfo.value.code == 4
    assert _read_job(db_path)["stage"] == "briefing_ready"
    events = _events(isolate_event_log)
    _assert_no_failure_record(isolated_base, ntfy_calls, events)
    [(_t, body, kind)] = ntfy_calls
    assert kind == "prep_paused"
    if pause_active:
        assert body == free_mode.message_for(free_mode.active_pause(base=isolated_base))
    else:
        assert body == free_mode.BUSY_SENTENCE


def test_find_contacts_other_exit_codes_still_fail_phase_b(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    from findajob.prep.orchestrator import _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _to_phase_b_entry(isolated_base, db_path)
    ntfy_calls = _capture_ntfy_calls(monkeypatch)
    _find_contacts_exits(monkeypatch, 1)

    with pytest.raises(SystemExit) as excinfo:
        _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    assert excinfo.value.code == 1
    assert _read_job(db_path)["stage"] == "briefing_ready"
    assert [k for _t, _b, k in ntfy_calls] == ["prep_failure"]


def test_phase_b_pause_leaves_a_row_that_moved_on_alone_and_stays_quiet(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """The reset keeps its guards: a row an operator rejected mid-run is not revived, and
    no pause notice is sent for a reset that did not happen."""
    from findajob.prep.orchestrator import _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _to_phase_b_entry(isolated_base, db_path)
    ntfy_calls = _capture_ntfy_calls(monkeypatch)

    def _reject_then_pause(role: str, prompt: str, **kwargs) -> str:
        if role == "resume_tailor":
            c = sqlite3.connect(db_path)
            c.execute("UPDATE jobs SET stage='rejected' WHERE id=?", (JOB_ID,))
            c.commit()
            c.close()
            raise _free_pause("busy", role="resume_tailor")
        return _fake_run_role(role, prompt, **kwargs)

    import findajob.prep.orchestrator as orch

    monkeypatch.setattr(orch, "run_role", _reject_then_pause)

    with pytest.raises(SystemExit) as excinfo:
        _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    assert excinfo.value.code == 4
    assert _read_job(db_path)["stage"] == "rejected"
    assert ntfy_calls == []


def _spy_recovery(monkeypatch) -> list[str]:
    import findajob.prep.orchestrator as orch

    called: list[str] = []
    monkeypatch.setattr(orch, "_recover_from_unhandled_exception", lambda *a, **k: called.append("recover"))
    return called


@pytest.mark.parametrize(
    ("flag", "role_name", "task_kind", "expected_stage"),
    [
        ("--phase=a", "company_researcher", "prep", "scored"),
        ("--phase=b", "resume_tailor", "prep_phase_b", "briefing_ready"),
        ("--phase=all", "briefing_writer", "prep", "scored"),
        ("--phase=all", "recruiter_critic", "prep", "briefing_ready"),
    ],
)
def test_main_records_a_free_pause_as_paused_not_failed(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch, flag, role_name, task_kind, expected_stage
) -> None:
    """main() lets the SystemExit(4) through: no unhandled-exception recovery, no
    prep_failed event, and the task row reads paused with the user's sentence."""
    import findajob.prep.orchestrator as orch
    from findajob.llm import free_mode

    db_path = str(isolated_base / "data" / "pipeline.db")
    if flag == "--phase=b":
        _to_phase_b_entry(isolated_base, db_path)
        # Phase B launched by /continue-prep: the row stays claimed at prep_in_progress.
    else:
        _seed_job(db_path)
    task_id = _launch_task_env(db_path, monkeypatch, kind=task_kind)
    ntfy_calls = _capture_ntfy_calls(monkeypatch)
    recovered = _spy_recovery(monkeypatch)
    exc = _free_pause("daily_cap", role=role_name)
    _raise_pause_in_role(monkeypatch, role_name, exc)
    monkeypatch.setattr(orch, "load_env", lambda: None)
    monkeypatch.setattr("sys.argv", ["prep_application.py", COMPANY, TITLE, URL, JOB_ID, flag])

    with pytest.raises(SystemExit) as excinfo:
        orch.main()

    assert excinfo.value.code == 4
    assert recovered == [], "a pause must not reach _recover_from_unhandled_exception"
    assert _read_job(db_path)["stage"] == expected_stage
    assert _task_status(db_path, task_id) == "paused"
    conn = sqlite3.connect(db_path)
    message = conn.execute("SELECT error_message FROM background_tasks WHERE id=?", (task_id,)).fetchone()[0]
    conn.close()
    assert message == free_mode.message_for(exc)
    _assert_no_failure_record(isolated_base, ntfy_calls, _events(isolate_event_log))


@pytest.mark.parametrize("reason", ["no_credit", "model_unavailable"])
def test_contacts_pause_reason_crosses_the_subprocess_boundary(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch, reason
) -> None:
    """#1409: a contacts child that pauses for a reason with no pause file (no_credit) must
    reach the task row and the notification as that reason, not as ``busy``."""
    import findajob.prep.orchestrator as orch
    from findajob.background_tasks import PAUSED_EXIT_CODE, pause_reason_line
    from findajob.llm import free_mode
    from findajob.prep.orchestrator import _run_prep_phase_a, _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    assert _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID) is True
    claim = sqlite3.connect(db_path)
    claim.execute("UPDATE jobs SET stage='prep_in_progress' WHERE id=?", (JOB_ID,))
    claim.commit()
    claim.close()
    real_run = orch.subprocess.run

    def _contacts_pauses(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) > 1 and "find_contacts.py" in str(cmd[1]):
            raise subprocess.CalledProcessError(
                returncode=PAUSED_EXIT_CODE, cmd=cmd, stderr=("noise\n" + pause_reason_line(reason) + "\n").encode()
            )
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(orch.subprocess, "run", _contacts_pauses)
    monkeypatch.setattr(free_mode, "active_pause", lambda *a, **k: None)
    ntfy_calls = _capture_ntfy_calls(monkeypatch)

    with pytest.raises(SystemExit) as excinfo:
        _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    assert excinfo.value.code == PAUSED_EXIT_CODE
    assert [(k, b) for _t, b, k in ntfy_calls] == [("prep_paused", free_mode.message_for(_free_pause(reason)))]
    assert [e for e in _events(isolate_event_log) if e.get("event") == "prep_paused"][0]["reason"] == reason


def test_contacts_pause_without_a_reason_line_keeps_the_old_fallback(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    import findajob.prep.orchestrator as orch
    from findajob.background_tasks import PAUSED_EXIT_CODE
    from findajob.llm import free_mode
    from findajob.prep.orchestrator import _run_prep_phase_a, _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    assert _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID) is True
    claim = sqlite3.connect(db_path)
    claim.execute("UPDATE jobs SET stage='prep_in_progress' WHERE id=?", (JOB_ID,))
    claim.commit()
    claim.close()
    real_run = orch.subprocess.run

    def _contacts_pauses(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) > 1 and "find_contacts.py" in str(cmd[1]):
            raise subprocess.CalledProcessError(returncode=PAUSED_EXIT_CODE, cmd=cmd, stderr=b"")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(orch.subprocess, "run", _contacts_pauses)
    monkeypatch.setattr(free_mode, "active_pause", lambda *a, **k: None)
    _capture_ntfy_calls(monkeypatch)

    with pytest.raises(SystemExit):
        _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    assert [e for e in _events(isolate_event_log) if e.get("event") == "prep_paused"][0]["reason"] == "busy"


# ═══════════════════════════════════════════════════════════════════════════
# #1424 — Phase B with no research folder returns the job to scored, once
# ═══════════════════════════════════════════════════════════════════════════

_MISSING_FOLDER_BODY = (
    "Its research folder is missing, so the drafts could not start. "
    "Open the job from All jobs and choose Research it to run the research again."
)


def _seed_missing_folder_job(db_path: str, stage: str, folder: str | None) -> None:
    _seed_job(db_path, stage=stage)
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE jobs SET prep_folder_path=? WHERE id=?", (folder, JOB_ID))
    conn.commit()
    conn.close()


@pytest.mark.parametrize("entry_stage", ["prep_in_progress", "briefing_ready"])
@pytest.mark.parametrize("folder", [None, "gone"])
def test_phase_b_missing_folder_resets_to_scored_with_one_notice(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch, entry_stage, folder
) -> None:
    from findajob.prep.orchestrator import _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    folder = str(isolated_base / "companies" / "Acme_Gone") if folder else None
    _seed_missing_folder_job(db_path, entry_stage, folder)
    task_id = _launch_task_env(db_path, monkeypatch)
    ntfy_calls = _capture_ntfy_calls(monkeypatch)

    with pytest.raises(SystemExit) as excinfo:
        _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID, task_id=task_id)

    assert excinfo.value.code == 1
    row = _read_job(db_path)
    assert (row["stage"], row["prep_folder_path"]) == ("scored", None)
    assert [(t, b, k) for t, b, k in ntfy_calls] == [
        (f"Prep failed: {COMPANY} — {TITLE}", _MISSING_FOLDER_BODY, "prep_failure")
    ]
    assert _stage_audit_targets(db_path) == ["scored"]
    (event,) = [e for e in _events(isolate_event_log) if e["event"] == "prep_phase_b_missing_folder"]
    assert event["outdir"] == (folder or "(empty)")


def test_phase_b_missing_folder_leaves_a_job_a_newer_run_claimed(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """The run token: a newer prep task owns the job, so the old run resets nothing and sends nothing."""
    from findajob.background_tasks import record_start
    from findajob.prep.orchestrator import _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_missing_folder_job(db_path, "prep_in_progress", None)
    old_task = _launch_task_env(db_path, monkeypatch)
    conn = sqlite3.connect(db_path)
    record_start(conn, job_id=JOB_ID, kind="prep")
    conn.close()
    ntfy_calls = _capture_ntfy_calls(monkeypatch)

    with pytest.raises(SystemExit):
        _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID, task_id=old_task)

    assert _read_job(db_path)["stage"] == "prep_in_progress"
    assert ntfy_calls == []
    assert _stage_audit_targets(db_path) == []


def test_phase_b_missing_folder_sends_no_notice_when_the_reset_raises(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """A job that did not move must not be told to research it again."""
    import findajob.prep.orchestrator as orch
    from findajob.prep.orchestrator import _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_missing_folder_job(db_path, "prep_in_progress", None)
    task_id = _launch_task_env(db_path, monkeypatch)
    ntfy_calls = _capture_ntfy_calls(monkeypatch)

    def _boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(orch, "reset_prep_to_scored", _boom)

    with pytest.raises(SystemExit) as excinfo:
        _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID, task_id=task_id)

    assert excinfo.value.code == 1
    assert ntfy_calls == []
    assert _read_job(db_path)["stage"] == "prep_in_progress"
    assert [e["error"] for e in _events(isolate_event_log) if e["event"] == "prep_reset_failed"] == [
        "OperationalError: database is locked"
    ]


# ═══════════════════════════════════════════════════════════════════════════
# #1625 — no briefing text: the drafts run stops before its first paid call
# ═══════════════════════════════════════════════════════════════════════════

_BRIEFING_FILE = "TST Briefing - Acme Lab Services - Director - 20261001-120000.md"
_DRAFT_FILE = "TST Resume - Acme Lab Services - Director - 20261001-120000.md"


def _no_llm(role: str, *args, **kwargs) -> str:
    raise AssertionError(f"{role} was paid for")


def _run_drafts_only(orch, db_path: str, monkeypatch, stage: str) -> list[tuple[str, str, str]]:
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE jobs SET stage=? WHERE id=?", (stage, JOB_ID))
    conn.commit()
    conn.close()
    task_id = _launch_task_env(db_path, monkeypatch, kind="prep_phase_b")
    monkeypatch.setattr(orch, "run_role", _no_llm)
    ntfy_calls = _capture_ntfy_calls(monkeypatch)
    with pytest.raises(SystemExit) as excinfo:
        orch._run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID, task_id=task_id)
    assert excinfo.value.code == 1
    return ntfy_calls


@pytest.mark.parametrize("entry_stage", ["prep_in_progress", "briefing_ready"])
@pytest.mark.parametrize("text", [None, "", " \n"])
@pytest.mark.parametrize("drafts", [False, True])
def test_phase_b_without_briefing_text_stops_unpaid_with_one_notice(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch, entry_stage, text, drafts
) -> None:
    import findajob.prep.orchestrator as orch

    folder = _seed_job_with_briefing(isolated_base, briefing=False)
    db_path = str(isolated_base / "data" / "pipeline.db")
    if text is not None:
        (folder / _BRIEFING_FILE).write_text(text)
    if drafts:
        (folder / _DRAFT_FILE).write_text("Earlier draft.")
    before = sorted(p.name for p in folder.iterdir())

    ntfy_calls = _run_drafts_only(orch, db_path, monkeypatch, entry_stage)

    row = _read_job(db_path)
    assert (row["stage"], row["prep_folder_path"]) == ("scored", None)
    body = orch._NO_RESEARCH_BODY + (f" {orch._EARLIER_DRAFTS_KEPT}" if drafts else "")
    assert ntfy_calls == [(f"Prep failed: {COMPANY} — {TITLE}", body, "prep_failure")]
    assert sorted(p.name for p in folder.iterdir()) == before, "nothing is deleted"
    (event,) = [e for e in _events(isolate_event_log) if e["event"] == "prep_phase_b_no_briefing"]
    assert event["research"] == "missing"


def test_phase_b_with_an_unreadable_briefing_stops_unpaid_and_keeps_the_research(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    import findajob.prep.orchestrator as orch

    folder = _seed_job_with_briefing(isolated_base, briefing=False)
    (folder / _BRIEFING_FILE).write_bytes(b"\xff\xfe not UTF-8")
    db_path = str(isolated_base / "data" / "pipeline.db")

    ntfy_calls = _run_drafts_only(orch, db_path, monkeypatch, "prep_in_progress")

    row = _read_job(db_path)
    assert (row["stage"], row["prep_folder_path"]) == ("briefing_ready", str(folder))
    body = orch._drafts_failed_body("subprocess_failed")
    assert ntfy_calls == [(f"Prep failed: {COMPANY} — {TITLE}", body, "prep_failure")]


def _seed_outreach_job(base: Path, merged: bytes) -> Path:
    """An approved outreach job: its folder holds ``merged`` and a copy of the approved research."""
    folder = _seed_job_with_briefing(base, briefing=False)
    (folder / _BRIEFING_FILE).write_bytes(merged)
    (folder / "briefing.md").write_text(FAKE_BRIEFING)
    approved = base / "companies" / "Acme_Lab_Services_SPECULATIVE_2026-09-30_120000"
    approved.mkdir()
    (approved / "briefing.md").write_text(FAKE_BRIEFING)
    conn = sqlite3.connect(str(base / "data" / "pipeline.db"))
    conn.execute("UPDATE jobs SET synthetic=1, speculative_briefing_folder=? WHERE id=?", (approved.name, JOB_ID))
    conn.commit()
    conn.close()
    return folder


@pytest.mark.parametrize(("merged", "stage"), [(b" \n", "scored"), (b"\xff\xfe", "briefing_ready")])
def test_phase_b_of_an_outreach_job_tells_a_blank_briefing_from_an_unreadable_one(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch, merged, stage
) -> None:
    import findajob.prep.orchestrator as orch

    folder = _seed_outreach_job(isolated_base, merged)
    db_path = str(isolated_base / "data" / "pipeline.db")

    ntfy_calls = _run_drafts_only(orch, db_path, monkeypatch, "prep_in_progress")

    row = _read_job(db_path)
    kept = stage == "briefing_ready"
    assert (row["stage"], row["prep_folder_path"]) == (stage, str(folder) if kept else None)
    body = orch._drafts_failed_body("subprocess_failed") if kept else orch._NO_RESEARCH_BODY
    assert [(b, k) for _t, b, k in ntfy_calls] == [(body, "prep_failure")]


def test_the_full_run_of_an_outreach_job_with_a_blank_briefing_reuses_the_approved_research(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    import findajob.prep.orchestrator as orch

    old = _seed_outreach_job(isolated_base, b"")
    roles: list[str] = []

    def _recording(role: str, prompt: str, **kwargs) -> str:
        roles.append(role)
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _recording)
    ntfy_calls = _capture_ntfy_calls(monkeypatch)
    monkeypatch.setattr(orch.sys, "argv", ["prep_application.py", "--", COMPANY, TITLE, URL, JOB_ID])

    orch._run_prep()

    row = _read_job(str(isolated_base / "data" / "pipeline.db"))
    assert row["stage"] == "materials_drafted"
    assert row["prep_folder_path"] != str(old)
    assert "fit_analyst" in roles and not {"company_researcher", "briefing_writer"} & set(roles)
    assert "prep_failure" not in [kind for _t, _b, kind in ntfy_calls]


def test_the_full_run_researches_a_job_whose_briefing_is_empty(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """ "Bring back and research" launches both phases: research first, then the drafts, no failure notice."""
    import findajob.prep.orchestrator as orch

    old = _seed_job_with_briefing(isolated_base, briefing=False)
    (old / _BRIEFING_FILE).write_text("")
    db_path = str(isolated_base / "data" / "pipeline.db")
    roles: list[str] = []

    def _recording(role: str, prompt: str, **kwargs) -> str:
        roles.append(role)
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _recording)
    ntfy_calls = _capture_ntfy_calls(monkeypatch)
    monkeypatch.setattr(orch.sys, "argv", ["prep_application.py", "--", COMPANY, TITLE, URL, JOB_ID])

    orch._run_prep()

    row = _read_job(db_path)
    assert row["stage"] == "materials_drafted"
    assert row["prep_folder_path"] != str(old)
    assert roles.index("company_researcher") < roles.index("resume_tailor")
    assert "prep_failure" not in [kind for _t, _b, kind in ntfy_calls]


# ═══════════════════════════════════════════════════════════════════════════
# #1478 — one rewrite when the cover letter reads as machine-written
# ═══════════════════════════════════════════════════════════════════════════

_TROPE_LETTER = (
    "# Co | Role\n\n**Co Hiring Team**\n\n**Re: Role**\n\n---\n\n"
    "The audit wasn't a formality. It was the whole job. "
    + "I ran the depot for four years. " * 30
    + "\n\nPat Example\n"
)
_PLAIN_LETTER = "# Co | Role\n\n**Co Hiring Team**\n\n**Re: Role**\n\n---\n\n" + "I ran the depot for four years. " * 30


def _run_with_cover_outputs(base: Path, monkeypatch: pytest.MonkeyPatch, outputs: list[str]) -> list[tuple[str, str]]:
    import findajob.prep.orchestrator as orch

    queue = list(outputs)
    calls: list[tuple[str, str]] = []

    def _recording(role: str, prompt: str, **kwargs) -> str:
        if role == "cover_letter_writer":
            calls.append((role, prompt))
            return queue.pop(0)
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _recording)
    _seed_job(str(base / "data" / "pipeline.db"))
    orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)
    orch._run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)
    return calls


def _cover_and_flags(base: Path) -> tuple[str, list[Path]]:
    folder = Path(_read_job(str(base / "data" / "pipeline.db"))["prep_folder_path"])
    cover = next(p for p in folder.glob("*Cover*.md"))
    return cover.read_text(), sorted(folder.glob(".*.voice.json"))


def test_plain_cover_letter_is_written_once_with_no_flag(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    calls = _run_with_cover_outputs(isolated_base, monkeypatch, [_PLAIN_LETTER])
    assert len(calls) == 1
    _text, flags = _cover_and_flags(isolated_base)
    assert flags == []


def test_cover_letter_with_a_banned_shape_is_rewritten_once_naming_the_sentence(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    calls = _run_with_cover_outputs(isolated_base, monkeypatch, [_TROPE_LETTER, _PLAIN_LETTER])
    assert len(calls) == 2
    assert "REWRITE REQUEST" not in calls[0][1]
    assert "REWRITE REQUEST" in calls[1][1]
    assert "The audit wasn't a formality." in calls[1][1]
    text, flags = _cover_and_flags(isolated_base)
    assert "wasn't a formality" not in text
    assert flags == []
    events = [e["event"] for e in _events(isolate_event_log)]
    assert "cover_letter_voice_retry" in events
    assert "cover_letter_voice_flagged" not in events


def test_sentences_left_after_the_rewrite_are_flagged_for_the_job_page(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    from findajob.prep.letter_voice import remaining_flagged_lines

    calls = _run_with_cover_outputs(isolated_base, monkeypatch, [_TROPE_LETTER, _TROPE_LETTER])
    assert len(calls) == 2, "only one rewrite, never a loop"
    text, flags = _cover_and_flags(isolated_base)
    assert len(flags) == 1
    assert "voice.json" not in text, "the flag never goes into the letter"
    folder = flags[0].parent
    cover = next(folder.glob("*Cover*.md"))
    assert remaining_flagged_lines(cover) == ["The audit wasn't a formality."]
    assert "cover_letter_voice_flagged" in [e["event"] for e in _events(isolate_event_log)]


def test_a_failed_rewrite_keeps_the_first_draft(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    _run_with_cover_outputs(isolated_base, monkeypatch, [_TROPE_LETTER, ""])
    text, flags = _cover_and_flags(isolated_base)
    assert "wasn't a formality" in text
    assert len(flags) == 1


def test_a_rewrite_with_more_hits_or_no_heading_keeps_the_first_draft(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    worse = _TROPE_LETTER.replace("I ran the depot", "Training wasn't a session. It was a loop. I ran the depot", 1)
    _run_with_cover_outputs(isolated_base, monkeypatch, [_TROPE_LETTER, worse])
    text, _flags = _cover_and_flags(isolated_base)
    assert "It was a loop" not in text
    assert "cover_letter_voice_rewrite_kept_first" in [e["event"] for e in _events(isolate_event_log)]


def test_a_rewrite_that_is_not_a_letter_keeps_the_first_draft(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    _run_with_cover_outputs(isolated_base, monkeypatch, [_TROPE_LETTER, "Sorry, I can't help with that."])
    text, _flags = _cover_and_flags(isolated_base)
    assert "wasn't a formality" in text


# ═══════════════════════════════════════════════════════════════════════════
# #1495 — a cut-off answer is never saved as a finished document
# ═══════════════════════════════════════════════════════════════════════════


def _incomplete_for(*roles: str):
    """A run_role stand-in that raises for ``roles`` and checks they asked for the retry."""
    from findajob.llm.role_runner import RoleOutputIncomplete

    def _run_role(role: str, prompt: str, **kwargs) -> str:
        if role in roles:
            assert kwargs.get("retry_truncated") is True, f"{role} must ask for the retry"
            raise RoleOutputIncomplete(role, "truncated")
        return _fake_run_role(role, prompt, **kwargs)

    return _run_role


def _drafts_in(folder: str) -> list[str]:
    return sorted(p.name for p in Path(folder).iterdir() if "Resume" in p.name or "Cover" in p.name)


_CUT_OFF_BODIES = {
    "resume_tailor": (
        "Your résumé could not be finished. Your research is kept. "
        "Open the job and choose Finish my drafts to try again."
    ),
    "cover_letter_writer": (
        "Your cover letter could not be finished. Your research is kept. "
        "Open the job and choose Finish my drafts to try again."
    ),
}


def _start_phase_b(db_path: str, monkeypatch, phase_flag: str) -> int:
    """Seed the job, run Phase A, claim the row the way ``phase_flag`` expects; return the task id."""
    from findajob.prep.orchestrator import _run_prep_phase_a

    _seed_job(db_path)
    if phase_flag == "--phase=b":
        _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)
        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE jobs SET stage='prep_in_progress' WHERE id=?", (JOB_ID,))
        conn.commit()
        conn.close()
        return _launch_task_env(db_path, monkeypatch, kind="prep_phase_b")
    _claim_prep_slot(db_path)
    return _launch_task_env(db_path, monkeypatch, kind="prep")


@pytest.mark.parametrize("phase_flag", ["--phase=b", "--phase=all"])
@pytest.mark.parametrize("role", ["resume_tailor", "cover_letter_writer"])
def test_cut_off_resume_or_cover_letter_fails_the_drafts_without_saving_them(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch, phase_flag, role
) -> None:
    """The job returns to briefing_ready with its briefing, the run is recorded failed, the
    cut-off document is not in the folder (a cut résumé also stops the cover letter), the
    user gets exactly one plain notice, and the job page reads "Your drafts stopped before
    they finished." (#1495, #1499)."""
    import findajob.prep.orchestrator as orch
    from findajob.web.job_actions import LINE_DRAFTS_STOPPED, interrupted_prep

    db_path = str(isolated_base / "data" / "pipeline.db")
    task_id = _start_phase_b(db_path, monkeypatch, phase_flag)
    sent: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(orch, "ntfy_send", lambda *a, **kw: sent.append((a, kw)))
    monkeypatch.setattr(orch, "run_role", _incomplete_for(role))
    monkeypatch.setattr(orch, "load_env", lambda: None)
    monkeypatch.setattr("sys.argv", ["prep_application.py", COMPANY, TITLE, URL, JOB_ID, phase_flag])

    with pytest.raises(SystemExit) as exit_info:
        orch.main()
    assert exit_info.value.code == 1

    failures = [(a, kw) for a, kw in sent if kw.get("kind") == "prep_failure"]
    assert len(failures) == 1, sent
    (title, body), _kw = failures[0]
    assert title == f"Prep failed: {COMPANY} — {TITLE}"
    assert body == _CUT_OFF_BODIES[role]
    for leak in (role, "token", "truncated"):
        assert leak not in body

    row = _read_job(db_path)
    assert row["stage"] == "briefing_ready"
    assert row["prep_folder_path"] and Path(row["prep_folder_path"]).exists()
    assert _task_status(db_path, task_id) == "failed"
    if role == "resume_tailor":
        assert _drafts_in(row["prep_folder_path"]) == []
    else:
        assert not [n for n in _drafts_in(row["prep_folder_path"]) if "Cover" in n]
    conn = sqlite3.connect(db_path)
    try:
        assert interrupted_prep(conn, JOB_ID, "briefing_ready", True) == "drafts"
    finally:
        conn.close()
    assert LINE_DRAFTS_STOPPED == "Your drafts stopped before they finished."


def test_cut_off_draft_after_the_row_moved_sends_no_notice(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """A row an operator rejected while the run was working is left alone: the guarded
    reset does not land, so no notice goes out and the stage stays rejected (#1499)."""
    import findajob.prep.orchestrator as orch
    from findajob.llm.role_runner import RoleOutputIncomplete

    db_path = str(isolated_base / "data" / "pipeline.db")
    _start_phase_b(db_path, monkeypatch, "--phase=b")
    sent: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(orch, "ntfy_send", lambda *a, **kw: sent.append((a, kw)))

    def _run_role(role: str, prompt: str, **kwargs) -> str:
        if role == "resume_tailor":
            other = sqlite3.connect(db_path)
            other.execute("UPDATE jobs SET stage='rejected' WHERE id=?", (JOB_ID,))
            other.commit()
            other.close()
            raise RoleOutputIncomplete(role, "truncated")
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _run_role)
    monkeypatch.setattr(orch, "load_env", lambda: None)
    monkeypatch.setattr("sys.argv", ["prep_application.py", COMPANY, TITLE, URL, JOB_ID, "--phase=b"])

    with pytest.raises(SystemExit) as exit_info:
        orch.main()
    assert exit_info.value.code == 1

    assert [kw.get("kind") for _a, kw in sent if kw.get("kind") == "prep_failure"] == []
    assert _read_job(db_path)["stage"] == "rejected"


def test_cut_off_draft_whose_reset_raises_sends_no_notice(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """A reset that raises (a locked database) did not land, so the notice's "Your research
    is kept" would be false: nothing is sent, ``prep_reset_failed`` is logged, and the row
    waits at prep_in_progress for the watchdog (#1499)."""
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _start_phase_b(db_path, monkeypatch, "--phase=b")
    sent: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(orch, "ntfy_send", lambda *a, **kw: sent.append((a, kw)))
    monkeypatch.setattr(orch, "run_role", _incomplete_for("resume_tailor"))
    monkeypatch.setattr(orch, "load_env", lambda: None)

    def _locked(*_a, **_kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(orch, "prep_run_guard", _locked)
    monkeypatch.setattr("sys.argv", ["prep_application.py", COMPANY, TITLE, URL, JOB_ID, "--phase=b"])

    with pytest.raises(SystemExit) as exit_info:
        orch.main()
    assert exit_info.value.code == 1

    assert [kw for _a, kw in sent if kw.get("kind") == "prep_failure"] == []
    assert _read_job(db_path)["stage"] == "prep_in_progress"
    (event,) = [e for e in _events(isolate_event_log) if e["event"] == "prep_reset_failed"]
    assert event["reason"] == "output_incomplete:resume_tailor"


def test_cut_off_cover_letter_rewrite_keeps_the_first_draft(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """The voice rewrite (#1478) still cut off keeps the first draft and prep finishes."""
    import findajob.prep.orchestrator as orch
    from findajob.llm.role_runner import RoleOutputIncomplete
    from findajob.prep.orchestrator import _run_prep_phase_a, _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)
    first = "# Cover letter\n\nDear Hiring Manager,\n\n" + "y" * 600
    calls: list[str] = []

    def _run_role(role: str, prompt: str, **kwargs) -> str:
        if role == "cover_letter_writer":
            calls.append(role)
            if len(calls) == 2:
                raise RoleOutputIncomplete(role, "truncated")
            return first
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _run_role)
    monkeypatch.setattr(orch, "find_ai_cadence", lambda text: [SimpleNamespace(kind="x")] if text == first else [])
    monkeypatch.setattr(orch, "revision_note", lambda hits: "Rewrite these.")
    monkeypatch.setattr(orch, "write_flag", lambda *a, **k: None)
    monkeypatch.setattr(orch, "flagged_sentences", lambda hits: hits)

    _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    row = _read_job(db_path)
    assert row["stage"] == "materials_drafted"
    assert len(calls) == 2
    cover = [p for p in Path(row["prep_folder_path"]).iterdir() if "Cover" in p.name and p.suffix == ".md"]
    assert len(cover) == 1 and cover[0].read_text() == first


def test_cut_off_critique_is_left_out_and_prep_finishes(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """A recruiter critique still cut off writes no file; the application is still drafted."""
    import findajob.prep.orchestrator as orch
    from findajob.prep.orchestrator import _run_prep_phase_a, _run_prep_phase_b

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    _run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)
    monkeypatch.setattr(orch, "run_role", _incomplete_for("recruiter_critic"))

    _run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    row = _read_job(db_path)
    assert row["stage"] == "materials_drafted"
    names = [p.name for p in Path(row["prep_folder_path"]).iterdir()]
    assert not [n for n in names if "Critique" in n or "critique" in n]
    assert [n for n in names if "Resume" in n]


# ── #1447: each failure path sends its plain-language notice ──
# The agreed text itself is pinned in test_prep_failure_notices.py; these tests
# pin that each path sends the right one, and none of the old internal detail.


def _failure_bodies(calls: list[tuple[str, str, str]]) -> list[str]:
    return [body for _title, body, kind in calls if kind == "prep_failure"]


def test_phase_a_subprocess_failure_sends_the_plain_error_body(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    calls = _capture_ntfy_calls(monkeypatch)
    exc = subprocess.CalledProcessError(7, ["/usr/bin/pandoc", "in.md"])
    conn = sqlite3.connect(db_path)
    orch._handle_prep_subprocess_failure(conn, JOB_ID, COMPANY, TITLE, str(isolated_base / "companies" / "x"), exc)
    conn.close()

    assert _failure_bodies(calls) == [orch._research_failed_body("subprocess_failed")]
    assert "pandoc" not in calls[0][1] and "7" not in calls[0][1]


@pytest.mark.parametrize("reason", ["spend_ceiling", "db_error"])
def test_phase_a_runtime_failure_sends_its_plain_body(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch, reason
) -> None:
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    calls = _capture_ntfy_calls(monkeypatch)
    conn = sqlite3.connect(db_path)
    orch._handle_prep_runtime_failure(
        conn, JOB_ID, COMPANY, TITLE, str(isolated_base / "companies" / "x"), reason=reason
    )
    conn.close()

    assert _failure_bodies(calls) == [orch._research_failed_body(reason)]


def test_phase_a_without_a_description_sends_the_plain_body(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE jobs SET raw_jd_text='' WHERE id=?", (JOB_ID,))
    conn.commit()
    conn.close()
    calls = _capture_ntfy_calls(monkeypatch)

    with pytest.raises(SystemExit):
        orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    assert _failure_bodies(calls) == [orch._research_failed_body("jd_unavailable")]


@pytest.mark.parametrize(
    ("remove", "profile", "resume"),
    [
        (["profile.md"], True, False),
        (["master_resume.md"], False, True),
        (["profile.md", "master_resume.md"], True, True),
    ],
)
def test_phase_a_with_missing_candidate_files_names_only_what_is_missing(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch, remove, profile, resume
) -> None:
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    for name in remove:
        (isolated_base / "candidate_context" / name).unlink()
    calls = _capture_ntfy_calls(monkeypatch)

    with pytest.raises(SystemExit):
        orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    assert _failure_bodies(calls) == [orch._missing_files_body(profile=profile, resume=resume)]
    assert str(isolated_base) not in calls[0][1]


def test_phase_a_validation_failure_sends_the_plain_body(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)

    def _run_role(role: str, prompt: str, **kwargs) -> str:
        if role == "briefing_writer":
            return "# Briefing\n\nNo verdict here.\n"
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _run_role)
    calls = _capture_ntfy_calls(monkeypatch)

    with pytest.raises(SystemExit):
        orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    assert _failure_bodies(calls) == [orch._research_failed_body("validation_failed")]


@pytest.mark.parametrize(
    "reason",
    ["jd_unavailable", "validation_failed", "spend_ceiling", "db_error", "subprocess_failed:pandoc", "other"],
)
def test_phase_b_failure_sends_its_plain_body(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch, reason
) -> None:
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    calls = _capture_ntfy_calls(monkeypatch)
    conn = sqlite3.connect(db_path)
    assert orch._handle_phase_b_failure(conn, JOB_ID, COMPANY, TITLE, reason, expected_stage="prep_in_progress")
    conn.close()

    assert _failure_bodies(calls) == [orch._drafts_failed_body(reason)]


def _phase_b_entered(db_path: str) -> None:
    """Run Phase A, then claim the job for Phase B the way /continue-prep does."""
    import findajob.prep.orchestrator as orch

    assert orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID) is True
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE jobs SET stage='prep_in_progress' WHERE id=?", (JOB_ID,))
    conn.commit()
    conn.close()


def _spend_ceiling_error():
    from findajob.llm.openrouter import LLMSpendCeilingExceeded

    return LLMSpendCeilingExceeded(ceiling_usd=50.0, current_sum_usd=55.0)


def _db_error():
    return sqlite3.OperationalError("unable to open database file")


@pytest.mark.parametrize(("make_error", "reason"), [(_spend_ceiling_error, "spend_ceiling"), (_db_error, "db_error")])
def test_a_real_phase_a_failure_sends_the_body_for_its_cause(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch, make_error, reason
) -> None:
    """The reason each call site passes must be a key of the body table (#1447)."""
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)

    def _run_role(role: str, prompt: str, **kwargs) -> str:
        raise make_error()

    monkeypatch.setattr(orch, "run_role", _run_role)
    calls = _capture_ntfy_calls(monkeypatch)

    with pytest.raises(SystemExit):
        orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    assert _failure_bodies(calls) == [orch._RESEARCH_FAILED_BODIES[reason]]


@pytest.mark.parametrize(("make_error", "reason"), [(_spend_ceiling_error, "spend_ceiling"), (_db_error, "db_error")])
def test_a_real_phase_b_failure_sends_the_body_for_its_cause(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch, make_error, reason
) -> None:
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    _phase_b_entered(db_path)

    def _run_role(role: str, prompt: str, **kwargs) -> str:
        if role == "resume_tailor":
            raise make_error()
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _run_role)
    calls = _capture_ntfy_calls(monkeypatch)

    with pytest.raises(SystemExit):
        orch._run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    assert _failure_bodies(calls) == [orch._DRAFTS_FAILED_BODIES[reason]]


def test_a_real_phase_b_validation_failure_sends_its_body(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    _phase_b_entered(db_path)

    def _run_role(role: str, prompt: str, **kwargs) -> str:
        if role == "cover_letter_writer":
            return "Too short."
        return _fake_run_role(role, prompt, **kwargs)

    monkeypatch.setattr(orch, "run_role", _run_role)
    calls = _capture_ntfy_calls(monkeypatch)

    with pytest.raises(SystemExit):
        orch._run_prep_phase_b(COMPANY, TITLE, URL, JOB_ID)

    assert _failure_bodies(calls) == [orch._DRAFTS_FAILED_BODIES["validation_failed"]]


def test_phase_a_subprocess_failure_sends_nothing_when_the_job_moved(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch
) -> None:
    """A job the user rejected mid-run is not reset, so it is not told to research again (#1447)."""
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path, stage="rejected")
    calls = _capture_ntfy_calls(monkeypatch)
    conn = sqlite3.connect(db_path)
    orch._handle_prep_subprocess_failure(
        conn,
        JOB_ID,
        COMPANY,
        TITLE,
        str(isolated_base / "companies" / "x"),
        subprocess.CalledProcessError(1, ["pandoc"]),
    )
    conn.close()

    assert _failure_bodies(calls) == []
    assert _read_job(db_path)["stage"] == "rejected"


@pytest.mark.parametrize("path", ["jd", "missing", "validation"])
def test_phase_a_inline_failures_send_nothing_when_the_reset_missed(
    isolated_base, mocked_orchestrator, isolate_event_log, monkeypatch, path
) -> None:
    import findajob.prep.orchestrator as orch

    db_path = str(isolated_base / "data" / "pipeline.db")
    _seed_job(db_path)
    if path == "jd":
        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE jobs SET raw_jd_text='' WHERE id=?", (JOB_ID,))
        conn.commit()
        conn.close()
    elif path == "missing":
        (isolated_base / "candidate_context" / "profile.md").unlink()
    else:
        monkeypatch.setattr(
            orch,
            "run_role",
            lambda role, prompt, **kw: "# Briefing\n" if role == "briefing_writer" else _fake_run_role(role, prompt),
        )
    monkeypatch.setattr(orch, "reset_prep_to_scored", lambda *a, **kw: False)
    calls = _capture_ntfy_calls(monkeypatch)

    with pytest.raises(SystemExit):
        orch._run_prep_phase_a(COMPANY, TITLE, URL, JOB_ID)

    assert _failure_bodies(calls) == []
    expected_event = {
        "jd": "prep_jd_unavailable",
        "missing": "prep_missing_candidate_files",
        "validation": "prep_validation_failed",
    }[path]
    assert expected_event in [e["event"] for e in _events(isolate_event_log)]  # the intended branch ran
