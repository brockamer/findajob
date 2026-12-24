"""Tests for the POST /materials/{fp}/files/{filename} edit-and-save route (#210)."""

from __future__ import annotations

import os
import sqlite3
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions, audit, prep_queue, prep_queue_worker
from findajob.llm import free_mode
from findajob.onboarding import mark_complete
from findajob.web.app import create_app


def _build_pipeline_db(db_path: Path) -> None:
    from findajob.db.migrate import apply_pending

    conn = sqlite3.connect(db_path)
    try:
        apply_pending(conn)
    finally:
        conn.close()


def _seed_job(
    conn: sqlite3.Connection,
    *,
    fingerprint: str,
    stage: str,
    prep_folder_path: str,
    job_id: str | None = None,
    company: str = "Acme Corp",
    title: str = "Senior Ops",
) -> str:
    job_id = job_id or fingerprint.replace("fp", "id")
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path) "
        "VALUES (?, ?, 'https://example.com', ?, ?, 'test', ?, ?)",
        (job_id, fingerprint, title, company, stage, prep_folder_path),
    )
    conn.commit()
    return job_id


@pytest.fixture()
def pandoc_calls(monkeypatch) -> list[tuple]:
    """Capture render_md_to_docx invocations from the materials route."""
    calls: list[tuple] = []

    def _stub(md_path, docx_path, *, has_yaml_frontmatter: bool = False) -> None:
        calls.append((str(md_path), str(docx_path), has_yaml_frontmatter))
        # Touch the docx so file_serve / subsequent .is_file() checks see it.
        Path(docx_path).write_bytes(b"FAKE-DOCX")

    monkeypatch.setattr("findajob.web.routes.materials.render_md_to_docx", _stub)
    return calls


@pytest.fixture()
def client_factory(tmp_path: Path, monkeypatch):
    """Build a TestClient with a real DB + on-disk materials folder for a given job."""
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))

    def _make(
        *,
        fingerprint: str = "fp_edit",
        stage: str = "materials_drafted",
        folder_name: str = "Acme_Eng_2026-05-13_120000",
        files: dict[str, str] | None = None,
    ) -> TestClient:
        companies = tmp_path / "companies"
        companies.mkdir(exist_ok=True)
        folder = companies / folder_name
        folder.mkdir(exist_ok=True)
        for name, body in (files or {}).items():
            (folder / name).write_text(body, encoding="utf-8")

        db_path = tmp_path / "pipeline.db"
        if not db_path.exists():
            _build_pipeline_db(db_path)

        conn = sqlite3.connect(db_path)
        _seed_job(conn, fingerprint=fingerprint, stage=stage, prep_folder_path=str(folder))
        conn.close()

        mark_complete(tmp_path)
        app = create_app(companies_root=companies, db_path=db_path, base_root=tmp_path)
        client = TestClient(app, headers={"HX-Request": "true"})
        client._folder = folder
        client._fingerprint = fingerprint
        return client

    return _make


# ─── happy paths ─────────────────────────────────────────────────────────────


def test_save_cover_letter_writes_md_and_regens_docx(client_factory, pandoc_calls):
    client = client_factory(
        files={
            "Candidate Cover - Acme - Senior Ops - 20260513-120000.md": "OLD",
            "Candidate Cover - Acme - Senior Ops - 20260513-120000.docx": "OLD-DOCX",
        },
    )
    md_name = "Candidate Cover - Acme - Senior Ops - 20260513-120000.md"

    resp = client.post(
        f"/materials/{client._fingerprint}/files/{md_name}",
        data={"content": "NEW COVER BODY"},
    )

    assert resp.status_code == 200, resp.text
    assert "Saved " in resp.text and md_name in resp.text
    assert (client._folder / md_name).read_text() == "NEW COVER BODY"
    assert len(pandoc_calls) == 1
    md_path, docx_path, yaml = pandoc_calls[0]
    assert md_path == str(client._folder / md_name)
    assert docx_path.endswith(".docx")
    assert yaml is False  # cover letter does NOT use YAML frontmatter


def test_save_briefing_passes_yaml_frontmatter_flag(client_factory, pandoc_calls):
    client = client_factory(
        files={
            "Candidate Briefing - Acme - Senior Ops - 20260513-120000.md": "OLD",
            "Candidate Briefing - Acme - Senior Ops - 20260513-120000.docx": "OLD-DOCX",
        },
    )
    md_name = "Candidate Briefing - Acme - Senior Ops - 20260513-120000.md"

    resp = client.post(
        f"/materials/{client._fingerprint}/files/{md_name}",
        data={"content": "---\ntitle: x\n---\n\n# Body"},
    )

    assert resp.status_code == 200
    _md, _docx, yaml = pandoc_calls[0]
    assert yaml is True


def test_save_resume_linkifies_contact_info(client_factory, pandoc_calls):
    client = client_factory(
        files={
            "Candidate Resume - Acme - Senior Ops - 20260513-120000.md": "OLD",
            "Candidate Resume - Acme - Senior Ops - 20260513-120000.docx": "OLD-DOCX",
        },
    )
    md_name = "Candidate Resume - Acme - Senior Ops - 20260513-120000.md"
    raw_content = "Jordan Smith\njordan@example.com  •  linkedin.com/in/jordansmith"

    resp = client.post(
        f"/materials/{client._fingerprint}/files/{md_name}",
        data={"content": raw_content},
    )

    assert resp.status_code == 200
    on_disk = (client._folder / md_name).read_text()
    assert "[jordan@example.com](mailto:jordan@example.com)" in on_disk
    assert "[linkedin.com/in/jordansmith](https://linkedin.com/in/jordansmith)" in on_disk


def test_one_shot_bak_created_on_first_edit(client_factory, pandoc_calls):
    client = client_factory(
        files={
            "Candidate Cover - Acme - Senior Ops - 20260513-120000.md": "ORIGINAL",
            "Candidate Cover - Acme - Senior Ops - 20260513-120000.docx": "OLD-DOCX",
        },
    )
    md_name = "Candidate Cover - Acme - Senior Ops - 20260513-120000.md"

    client.post(f"/materials/{client._fingerprint}/files/{md_name}", data={"content": "EDIT 1"})
    client.post(f"/materials/{client._fingerprint}/files/{md_name}", data={"content": "EDIT 2"})

    bak = client._folder / f"{md_name}.bak"
    assert bak.exists()
    assert bak.read_text() == "ORIGINAL"  # First edit's pre-edit content; not overwritten.


def test_docx_absent_skips_regen(client_factory, pandoc_calls):
    """Resume Changes / Review Checklist have no .docx companion — save succeeds, no pandoc."""
    client = client_factory(
        files={
            "Candidate Resume Changes - Acme - Senior Ops - 20260513-120000.md": "OLD",
        },
    )
    md_name = "Candidate Resume Changes - Acme - Senior Ops - 20260513-120000.md"

    resp = client.post(
        f"/materials/{client._fingerprint}/files/{md_name}",
        data={"content": "NEW DIFF"},
    )

    assert resp.status_code == 200
    assert (client._folder / md_name).read_text() == "NEW DIFF"
    assert pandoc_calls == []


def test_pandoc_binary_missing_saves_md_and_surfaces_error(client_factory, monkeypatch):
    """Real codepath: render_md_to_docx raises FileNotFoundError when PANDOC
    points at a missing binary. The route must catch it (not 500) and surface
    the infra error in the partial. Caught a real bug during Step E smoke."""
    client = client_factory(
        files={
            "Candidate Cover - Acme - Senior Ops - 20260513-120000.md": "OLD",
            "Candidate Cover - Acme - Senior Ops - 20260513-120000.docx": "OLD-DOCX",
        },
    )
    md_name = "Candidate Cover - Acme - Senior Ops - 20260513-120000.md"

    # Point findajob.prep.docx_render at a non-existent pandoc binary so the
    # real subprocess.run raises FileNotFoundError. This exercises the real
    # codepath, not a mock — the mock-based test_pandoc_failure variant below
    # only covers the CalledProcessError branch.
    monkeypatch.setattr("findajob.prep.docx_render.PANDOC", "/nonexistent/pandoc")

    resp = client.post(
        f"/materials/{client._fingerprint}/files/{md_name}",
        data={"content": "NEW CONTENT"},
    )

    assert resp.status_code == 200
    assert 'data-outcome="error"' in resp.text
    assert ".docx regen failed" in resp.text
    assert "pandoc binary not found" in resp.text
    # .md was still saved despite the missing binary
    assert (client._folder / md_name).read_text() == "NEW CONTENT"


def test_pandoc_failure_saves_md_and_surfaces_error(client_factory, monkeypatch):
    client = client_factory(
        files={
            "Candidate Cover - Acme - Senior Ops - 20260513-120000.md": "OLD",
            "Candidate Cover - Acme - Senior Ops - 20260513-120000.docx": "OLD-DOCX",
        },
    )
    md_name = "Candidate Cover - Acme - Senior Ops - 20260513-120000.md"

    def _fail(*_a, **_kw):
        raise subprocess.CalledProcessError(
            returncode=99, cmd=["/usr/bin/pandoc"], stderr=b"pandoc: weird input on line 12"
        )

    monkeypatch.setattr("findajob.web.routes.materials.render_md_to_docx", _fail)

    resp = client.post(
        f"/materials/{client._fingerprint}/files/{md_name}",
        data={"content": "NEW CONTENT"},
    )

    assert resp.status_code == 200
    assert 'data-outcome="error"' in resp.text
    assert ".docx regen failed" in resp.text
    assert "pandoc: weird input on line 12" in resp.text
    # .md was still saved despite the pandoc failure
    assert (client._folder / md_name).read_text() == "NEW CONTENT"


# ─── validation rejections ───────────────────────────────────────────────────


def test_reject_snapshot_filename(client_factory, pandoc_calls):
    """Snapshots are read-only audit artifacts."""
    client = client_factory(
        files={
            "Candidate Resume - Acme - Senior Ops - 20260513-120000.md": "live",
            "Candidate Resume - Acme - Senior Ops - 20260513-120000.applied-2026-05-13.md": "snapshot",
        },
    )
    snap = "Candidate Resume - Acme - Senior Ops - 20260513-120000.applied-2026-05-13.md"

    resp = client.post(
        f"/materials/{client._fingerprint}/files/{snap}",
        data={"content": "ATTEMPTED EDIT"},
    )

    assert resp.status_code == 403
    assert (client._folder / snap).read_text() == "snapshot"  # untouched


def test_reject_bak_filename(client_factory, pandoc_calls):
    client = client_factory(
        files={
            "Candidate Resume - Acme - Senior Ops - 20260513-120000.md": "live",
            "Candidate Resume - Acme - Senior Ops - 20260513-120000.md.bak": "backup",
        },
    )
    bak = "Candidate Resume - Acme - Senior Ops - 20260513-120000.md.bak"

    resp = client.post(
        f"/materials/{client._fingerprint}/files/{bak}",
        data={"content": "ATTEMPTED"},
    )

    assert resp.status_code == 400  # .bak doesn't end in .md → fails the .md gate first


def test_reject_non_md_extension(client_factory, pandoc_calls):
    client = client_factory(
        files={"Candidate Resume - Acme - Senior Ops - 20260513-120000.docx": "binary"},
    )

    resp = client.post(
        f"/materials/{client._fingerprint}/files/Candidate Resume - Acme - Senior Ops - 20260513-120000.docx",
        data={"content": "nope"},
    )

    assert resp.status_code == 400


def test_reject_unclassified_md(client_factory, pandoc_calls):
    """random.md doesn't match any _GROUP_RULES substring."""
    client = client_factory(files={"random.md": "x"})

    resp = client.post(
        f"/materials/{client._fingerprint}/files/random.md",
        data={"content": "y"},
    )

    assert resp.status_code == 403


def test_reject_when_stage_prep_in_progress(client_factory, pandoc_calls):
    client = client_factory(
        stage="prep_in_progress",
        files={"Candidate Cover - Acme - Senior Ops - 20260513-120000.md": "ORIGINAL"},
    )
    md_name = "Candidate Cover - Acme - Senior Ops - 20260513-120000.md"

    resp = client.post(
        f"/materials/{client._fingerprint}/files/{md_name}",
        data={"content": "RACE"},
    )

    assert resp.status_code == 409
    assert (client._folder / md_name).read_text() == "ORIGINAL"


def test_reject_at_briefing_ready_while_a_prep_task_runs(client_factory, pandoc_calls):
    """Phase B under ``--phase=all`` runs while the row sits at briefing_ready."""
    name = "Candidate Cover - Acme - Senior Ops - 20260513-120000.md"
    client = client_factory(stage="briefing_ready", files={name: "ORIGINAL"})
    conn = sqlite3.connect(client._folder.parent.parent / "pipeline.db")
    conn.execute(
        "INSERT INTO background_tasks (job_id, kind, status) "
        "SELECT id, 'prep_phase_b', 'running' FROM jobs WHERE fingerprint=?",
        (client._fingerprint,),
    )
    conn.commit()
    conn.close()

    resp = client.post(f"/materials/{client._fingerprint}/files/{name}", data={"content": "RACE"})

    assert resp.status_code == 409
    assert resp.json()["detail"] == "prep is regenerating this folder; try again in a few minutes"
    assert (client._folder / name).read_text() == "ORIGINAL"
    assert pandoc_calls == []


def test_save_at_briefing_ready_with_no_prep_task(client_factory, pandoc_calls):
    name = "Candidate Cover - Acme - Senior Ops - 20260513-120000.md"
    client = client_factory(stage="briefing_ready", files={name: "ORIGINAL"})

    resp = client.post(f"/materials/{client._fingerprint}/files/{name}", data={"content": "EDITED"})

    assert resp.status_code == 200, resp.text
    assert (client._folder / name).read_text() == "EDITED"


def test_404_on_unknown_fingerprint(client_factory, pandoc_calls):
    client = client_factory(files={"Candidate Cover - Acme - Senior Ops - 20260513-120000.md": "x"})

    resp = client.post(
        "/materials/fp_unknown/files/Candidate Cover - Acme - Senior Ops - 20260513-120000.md",
        data={"content": "y"},
    )

    assert resp.status_code == 404


def test_path_traversal_rejected(client_factory, pandoc_calls):
    client = client_factory(files={"Candidate Cover - Acme - Senior Ops - 20260513-120000.md": "x"})

    # Backslash path-traversal attempt — FastAPI route matches verbatim filename
    resp = client.post(
        f"/materials/{client._fingerprint}/files/..%2Fevil.md",
        data={"content": "y"},
    )

    # Will be rejected by classify (Other) or by relative_to guard — either path is fine.
    assert resp.status_code in (400, 403, 404)
    # No file written outside the folder
    assert not (client._folder.parent.parent / "evil.md").exists()


def test_atomic_write_leaves_no_tmp_on_success(client_factory, pandoc_calls):
    client = client_factory(
        files={
            "Candidate Cover - Acme - Senior Ops - 20260513-120000.md": "OLD",
            "Candidate Cover - Acme - Senior Ops - 20260513-120000.docx": "OLD-DOCX",
        },
    )
    md_name = "Candidate Cover - Acme - Senior Ops - 20260513-120000.md"

    resp = client.post(
        f"/materials/{client._fingerprint}/files/{md_name}",
        data={"content": "NEW"},
    )

    assert resp.status_code == 200
    leftover_tmps = [p for p in os.listdir(client._folder) if p.endswith(".tmp")]
    assert leftover_tmps == []


# ─── an edit while a Redo waits in the prep queue (#1523) ─────────────────────

COVER = "Candidate Cover - Acme - Senior Ops - 20260513-120000.md"
TOOK_OUT = "Saved. findajob took this job out of the queue, so your changes are kept."
NO_WORD = f"{TOOK_OUT} The Word copy could not be updated, so save again to try once more."
BUSY = "findajob is busy right now. Try again in a minute."
POSTING = "Coordinate weekly deliveries across two warehouses and keep the stock records current."


def _db(client: TestClient) -> sqlite3.Connection:
    conn = sqlite3.connect(client._folder.parent.parent / "pipeline.db")
    conn.row_factory = sqlite3.Row
    return conn


def _enqueue(client: TestClient, action: str = "redo", hold: str | None = None) -> int:
    """Queue the client's job, with a posting so that a Redo could really run. Returns the row's id."""
    conn = _db(client)
    try:
        conn.execute("UPDATE jobs SET raw_jd_text=? WHERE fingerprint=?", (POSTING, client._fingerprint))
        cur = conn.execute(
            "INSERT INTO prep_queue (job_id, action, hold_reason) SELECT id, ?, ? FROM jobs WHERE fingerprint=?",
            (action, hold, client._fingerprint),
        )
        conn.commit()
        assert cur.lastrowid
        return cur.lastrowid
    finally:
        conn.close()


def _queue(client: TestClient) -> list[tuple[str, str | None]]:
    conn = _db(client)
    try:
        return [(r["action"], r["hold_reason"]) for r in conn.execute("SELECT * FROM prep_queue ORDER BY id")]
    finally:
        conn.close()


def _save(client: TestClient, name: str = COVER, **data: str):
    return client.post(f"/materials/{client._fingerprint}/files/{name}", data={"content": "EDITED", **data})


@pytest.fixture()
def wakes(monkeypatch: pytest.MonkeyPatch) -> list[None]:
    calls: list[None] = []
    monkeypatch.setattr(prep_queue_worker, "wake", lambda: calls.append(None))
    return calls


@pytest.fixture()
def launches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """A queue pass can run: this tree, no budget or credit stop, and a prep that is recorded, never started."""
    calls: list[list[str]] = []

    class _FakePopen:
        pid = 99999

        def __init__(self, args, **_kw):
            calls.append(args)

    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr("findajob.spend_ceiling.check_launch_gate", lambda _db: None)
    monkeypatch.setattr(free_mode, "credit_used_up", lambda _kinds: False)
    monkeypatch.setattr(free_mode, "launch_refusal", lambda _kind: None)
    return calls


@pytest.mark.parametrize("next_name", ["job", ""], ids=["job-page", "classic-page"])
@pytest.mark.parametrize("hold", [None, "budget"], ids=["in-line", "held"])
def test_a_save_takes_the_waiting_redo_out_and_says_so(
    client_factory, pandoc_calls, wakes, hold: str | None, next_name: str
):
    client = client_factory(files={COVER: "OLD"})
    _enqueue(client, hold=hold)

    resp = _save(client, next=next_name)

    assert resp.status_code == 200, resp.text
    assert TOOK_OUT in resp.text and 'data-outcome="success"' in resp.text
    assert COVER not in resp.text and "UTC" not in resp.text
    assert _queue(client) == [] and len(wakes) == 1
    assert (client._folder / COVER).read_text() == "EDITED"

    again = _save(client, next=next_name)
    assert "out of the queue" not in again.text and len(wakes) == 1


@pytest.mark.parametrize("next_name", ["job", ""], ids=["job-page", "classic-page"])
def test_a_save_that_takes_the_redo_out_says_when_the_word_copy_failed(
    client_factory, wakes, monkeypatch, next_name: str
):
    client = client_factory(files={COVER: "OLD", COVER.replace(".md", ".docx"): "OLD-DOCX"})
    _enqueue(client)

    def _fail(*_a, **_kw):
        raise subprocess.CalledProcessError(returncode=1, cmd=["pandoc"], stderr=b"pandoc: boom")

    monkeypatch.setattr("findajob.web.routes.materials.render_md_to_docx", _fail)
    resp = _save(client, next=next_name)

    assert NO_WORD in resp.text and 'data-outcome="error"' in resp.text
    assert "pandoc" not in resp.text
    assert _queue(client) == [] and (client._folder / COVER).read_text() == "EDITED"


@pytest.mark.parametrize(
    ("name", "status"),
    [
        ("random.md", 403),
        ("Candidate Cover - Acme - Missing.md", 404),
        (COVER.replace(".md", ".docx"), 400),
        (COVER.replace(".md", ".applied-2026-05-13.md"), 403),
    ],
)
def test_a_refused_save_keeps_the_row(client_factory, pandoc_calls, wakes, name: str, status: int):
    client = client_factory(files={COVER: "OLD", "random.md": "x"})
    _enqueue(client)
    assert _save(client, name).status_code == status
    assert _queue(client) == [("redo", None)] and wakes == []


@pytest.mark.parametrize("action", ["write", "research", "bring_back"])
def test_another_queued_action_stays_and_the_text_is_todays(client_factory, pandoc_calls, wakes, action: str):
    client = client_factory(stage="briefing_ready", files={COVER: "OLD"})
    _enqueue(client, action)
    assert f"Saved {COVER} at " in _save(client).text
    assert "Saved." in _save(client, next="job").text
    assert _queue(client) == [(action, None)] and wakes == []


@pytest.mark.parametrize("step", ["entry", "remove"])
def test_a_redo_that_claims_after_the_first_check_refuses_the_save(
    client_factory, pandoc_calls, wakes, monkeypatch, step: str
):
    """The first running check passed; then the run claimed the job, just before the row is read or just
    before it is removed. Only the second check can see it."""
    client = client_factory(files={COVER: "OLD"})
    _enqueue(client)
    real = getattr(prep_queue, step)

    def _claimed_first(db, job_id, **kw):
        other = _db(client)
        try:
            other.execute("UPDATE jobs SET stage='prep_in_progress' WHERE id=?", (job_id,))
            other.commit()
        finally:
            other.close()
        return real(db, job_id, **kw)

    monkeypatch.setattr(prep_queue, step, _claimed_first)
    resp = _save(client)

    assert resp.status_code == 409
    assert resp.json()["detail"] == "prep is regenerating this folder; try again in a few minutes"
    assert (client._folder / COVER).read_text() == "OLD"
    assert not (client._folder / f"{COVER}.bak").exists() and wakes == []


def test_a_locked_database_refuses_the_save_and_keeps_the_row(client_factory, pandoc_calls, wakes, monkeypatch):
    client = client_factory(files={COVER: "OLD"})
    _enqueue(client)

    def _locked(*_a, **_kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(prep_queue, "remove", _locked)
    for next_name in ("job", ""):
        resp = _save(client, next=next_name)
        assert resp.status_code == 200 and BUSY in resp.text and 'data-outcome="error"' in resp.text
    assert (client._folder / COVER).read_text() == "OLD"
    assert _queue(client) == [("redo", None)] and wakes == []


def test_a_save_with_no_redo_queued_never_writes_to_the_queue(client_factory, pandoc_calls, monkeypatch):
    """A save must not start to fail on a busy database for a job that is not queued."""

    def _boom(*_a, **_kw):
        raise AssertionError("the queue was written")

    monkeypatch.setattr(prep_queue, "remove", _boom)
    client = client_factory(files={COVER: "OLD"})
    assert _save(client).status_code == 200


def test_a_pass_with_no_save_deletes_the_drafts(client_factory, launches):
    """The control for the next two tests: this set-up does run the Redo."""
    client = client_factory(files={COVER: "OLD"})
    _enqueue(client)
    db = _db(client)
    try:
        assert actions.start_queued_preps(db).started == ("id_edit",)
    finally:
        db.close()
    assert not client._folder.exists() and len(launches) == 1


def test_a_pass_after_the_save_deletes_nothing(client_factory, pandoc_calls, launches):
    client = client_factory(files={COVER: "OLD"})
    _enqueue(client)
    _save(client)
    db = _db(client)
    try:
        assert actions.start_queued_preps(db) == actions.QueuePass()
    finally:
        db.close()
    assert (client._folder / COVER).read_text() == "EDITED" and launches == []


def test_a_pass_that_read_the_row_before_the_save_deletes_nothing(client_factory, pandoc_calls, launches):
    client = client_factory(files={COVER: "OLD"})
    queue_id = _enqueue(client)
    _save(client)
    db = _db(client)
    try:
        assert actions.request_regenerate(db, client._fingerprint, queue_id=queue_id).outcome == "lost_race"
    finally:
        db.close()
    assert (client._folder / COVER).read_text() == "EDITED" and launches == []
