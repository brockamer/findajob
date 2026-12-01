"""job_documents: a prep folder's files grouped into documents per step (#1400)."""

from __future__ import annotations

import json
import os
from pathlib import Path

from findajob.web import job_documents as jd
from tests.plain_copy import plain_copy_problems

CO = "Lakeside Supply"
TITLE = "Operations Coordinator"
OLD = "20260301"
NEW = "20260310"


def _n(kind: str, ts: str, ext: str) -> str:
    return f"Pat Doe {kind} - {CO} - {TITLE} - {ts}.{ext}"


def _make_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "prep"
    folder.mkdir()
    names = {
        f"JD - {CO} - {TITLE}.md": 100,
        _n("Briefing", NEW, "md"): 110,
        _n("Briefing", NEW, "docx"): 110,
        _n("Resume", OLD, "md"): 120,
        _n("Resume", OLD, "docx"): 120,
        _n("Resume", NEW, "md"): 200,
        _n("Resume", NEW, "docx"): 200,
        _n("Resume Changes", NEW, "md"): 201,
        _n("Cover", NEW, "md"): 202,
        _n("Cover", NEW, "docx"): 202,
        f"Pat Doe Outreach to Sam Rivers - {CO} - {NEW}.txt": 203,
        f"Pat Doe Outreach to Alex Chen - {CO} - {NEW}.txt": 204,
        _n("Critique", NEW, "md"): 205,
        f"Review Checklist - {CO} - {TITLE}.md": 206,
        _n("Interview Prep", NEW, "md"): 300,
        _n("Study Guide", NEW, "md"): 301,
        _n("Flashcards", NEW, "apkg"): 302,
        _n("Flashcards", NEW, "csv"): 302,
        _n("Flashcards", NEW, "json"): 302,
        "interview_prep_podcast_deep_dive.mp3": 303,
        _n("Resume", NEW, "md") + ".bak": 304,
        f"{_n('Resume', NEW, 'md')[:-3]}.applied-2026-03-12.md": 305,
        ".failed_prep": 306,
        "NOT_SELECTED_x_2026-03-01.txt": 307,
        "notes from call.pdf": 308,
    }
    for name, mtime in names.items():
        p = folder / name
        p.write_text("x", encoding="utf-8")
        os.utime(p, (mtime, mtime))
    return folder


def _docs(tmp_path: Path) -> dict[str, list[jd.Document]]:
    return jd.documents_by_step(jd.list_folder(_make_folder(tmp_path)))


def test_list_folder_returns_regular_files_only(tmp_path: Path) -> None:
    folder = _make_folder(tmp_path)
    (folder / "subdir").mkdir()
    listed = dict(jd.list_folder(folder))
    assert "subdir" not in listed
    assert listed[_n("Resume", NEW, "md")] == 200


def test_step_keys_and_order(tmp_path: Path) -> None:
    docs = _docs(tmp_path)
    assert list(docs) == ["researched", "drafts", "interviewing", "other"]
    assert [d.key for d in docs["researched"]] == ["posting", "briefing"]
    assert [d.key for d in docs["drafts"]] == [
        "resume",
        "resume_changes",
        "cover",
        "outreach:Alex Chen",
        "outreach:Sam Rivers",
        "critique",
        "checklist",
    ]
    assert [d.key for d in docs["interviewing"]] == ["interview_notes", "study_guide", "flashcards"]
    assert [d.label for d in docs["other"]] == ["notes from call.pdf"]


def test_read_and_download_names(tmp_path: Path) -> None:
    docs = _docs(tmp_path)
    by_key = {d.key: d for d in docs["researched"] + docs["drafts"] + docs["interviewing"]}
    resume = by_key["resume"]
    assert resume.read_name == _n("Resume", NEW, "md")
    assert resume.download_name == _n("Resume", NEW, "docx")
    assert [n for n, _m in resume.earlier] == [_n("Resume", OLD, "md")]
    assert resume.editable_md is True
    # no .docx: the download is the readable file
    changes = by_key["resume_changes"]
    assert changes.read_name == changes.download_name == _n("Resume Changes", NEW, "md")
    posting = by_key["posting"]
    assert posting.read_name == posting.download_name == f"JD - {CO} - {TITLE}.md"


def test_outreach_one_document_per_recipient(tmp_path: Path) -> None:
    outreach = [d for d in _docs(tmp_path)["drafts"] if d.key.startswith("outreach")]
    assert [d.recipient for d in outreach] == ["Alex Chen", "Sam Rivers"]
    assert outreach[0].read_name == f"Pat Doe Outreach to Alex Chen - {CO} - {NEW}.txt"
    assert outreach[0].download_name == outreach[0].read_name
    assert outreach[0].editable_md is False  # .txt


def test_hidden_files_absent(tmp_path: Path) -> None:
    docs = _docs(tmp_path)
    names = {
        n
        for ds in docs.values()
        for d in ds
        for n in (d.read_name, d.download_name, *(e[0] for e in d.earlier), *(x[1] for x in d.extra_downloads))
        if n
    }
    for hidden in (
        _n("Resume", NEW, "md") + ".bak",
        f"{_n('Resume', NEW, 'md')[:-3]}.applied-2026-03-12.md",
        ".failed_prep",
        "NOT_SELECTED_x_2026-03-01.txt",
        "interview_prep_podcast_deep_dive.mp3",
        _n("Flashcards", NEW, "json"),
    ):
        assert hidden not in names


def test_briefing_md_is_not_editable(tmp_path: Path) -> None:
    docs = _docs(tmp_path)
    briefing = next(d for d in docs["researched"] if d.key == "briefing")
    assert briefing.read_name == _n("Briefing", NEW, "md")
    assert briefing.editable_md is True  # a normal briefing is a prep-folder file
    spec = jd.documents_by_step([("briefing.md", 1.0)])["researched"][0]
    assert spec.read_name == "briefing.md"
    assert spec.editable_md is False


def test_flashcards_extras_and_no_read_view(tmp_path: Path) -> None:
    cards = next(d for d in _docs(tmp_path)["interviewing"] if d.key == "flashcards")
    assert cards.read_name is None
    assert cards.download_name == _n("Flashcards", NEW, "apkg")
    assert cards.extra_downloads == (("Download for Quizlet", _n("Flashcards", NEW, "csv")),)
    assert cards.editable_md is False


def test_flashcards_without_csv_have_no_extras() -> None:
    cards = jd.documents_by_step([(_n("Flashcards", NEW, "apkg"), 1.0)])["interviewing"][0]
    assert cards.extra_downloads == ()


def test_other_files_are_one_document_each_and_not_editable() -> None:
    docs = jd.documents_by_step([("b.md", 1.0), ("a.pdf", 2.0)])
    assert [(d.label, d.read_name, d.download_name, d.editable_md) for d in docs["other"]] == [
        ("a.pdf", None, "a.pdf", False),
        ("b.md", "b.md", "b.md", False),
    ]


def test_newest_stem_wins_by_mtime_and_earlier_is_newest_first() -> None:
    files = [
        (_n("Resume", "20260101", "md"), 10.0),
        (_n("Resume", "20260102", "md"), 30.0),
        (_n("Resume", "20260103", "md"), 20.0),
    ]
    resume = jd.documents_by_step(files)["drafts"][0]
    assert resume.read_name == _n("Resume", "20260102", "md")
    assert resume.earlier == ((_n("Resume", "20260103", "md"), 20.0), (_n("Resume", "20260101", "md"), 10.0))


def test_txt_is_the_read_name_when_no_md() -> None:
    doc = jd.documents_by_step([(_n("Cover", NEW, "txt"), 1.0), (_n("Cover", NEW, "docx"), 1.0)])["drafts"][0]
    assert doc.read_name == _n("Cover", NEW, "txt")
    assert doc.download_name == _n("Cover", NEW, "docx")
    assert doc.editable_md is False


def test_empty_folder_has_all_four_keys() -> None:
    docs = jd.documents_by_step([])
    assert docs == {"researched": [], "drafts": [], "interviewing": [], "other": []}
    assert jd.has_kind(docs, "drafts") is False


def test_has_kind(tmp_path: Path) -> None:
    docs = _docs(tmp_path)
    assert jd.has_kind(docs, "drafts") is True
    assert jd.has_kind(docs, "interviewing") is True
    assert jd.has_kind(docs, "nope") is False


def test_latest_flashcards_reads_the_newest_json(tmp_path: Path) -> None:
    folder = tmp_path / "f"
    folder.mkdir()
    old, new = _n("Flashcards", OLD, "json"), _n("Flashcards", NEW, "json")
    (folder / old).write_text(json.dumps([{"q": "old"}]), encoding="utf-8")
    (folder / new).write_text(json.dumps([{"q": "new"}]), encoding="utf-8")
    files = [(old, 1.0), (new, 2.0)]
    assert jd.latest_flashcards(files, folder) == [{"q": "new"}]


def test_latest_flashcards_none_when_missing_or_broken(tmp_path: Path) -> None:
    folder = tmp_path / "f"
    folder.mkdir()
    assert jd.latest_flashcards([], folder) is None
    bad = _n("Flashcards", NEW, "json")
    (folder / bad).write_text("{not json", encoding="utf-8")
    assert jd.latest_flashcards([(bad, 1.0)], folder) is None
    # listed but unreadable (file gone)
    assert jd.latest_flashcards([("x Flashcards - y.json", 1.0)], folder) is None


def test_every_label_is_plain(tmp_path: Path) -> None:
    docs = _docs(tmp_path)
    labels = [d.label for ds in docs.values() for d in ds if ds is not docs["other"]]
    labels += [x[0] for ds in docs.values() for d in ds for x in d.extra_downloads]
    assert labels
    for label in labels:
        assert plain_copy_problems(f"<p>{label}</p>") == [], label
