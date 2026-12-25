"""The All jobs list's plain copy, pinned in every chip and state (#1403, Task 8).

One rendered page per variant: each is a 200, passes ``assert_plain``, and its visible text shows the
variant's own approved words and none of another variant's. The words are written out here, not read
from the constants the page uses, so a reworded constant fails this file. Visible text is what a
person reads or hears (``tests.plain_copy.visible_text``), so a raw stage code in a ``class`` or an
``href`` is not a failure but the same code in a label, a title or an ``aria-label`` is. Every job is
fictional.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions, config_loader
from findajob.web import all_jobs, job_story
from tests.job_page_seed import add_stage, client_for, make_base, make_folder, seed_job
from tests.plain_copy import assert_plain, visible_text

HX = {"HX-Request": "true"}

ALL_SHOW = "place,pay,people,found,history,notes"

# The chip ids are the URL contract (#1404 and saved links); a rename must fail here.
CHIP_IDS = (
    "all",
    "new",
    "ready",
    "researching",
    "applied",
    "interviewing",
    "offer",
    "later",
    "backup",
    "check",
    "you-passed",
    "they-passed",
    "withdrew",
    "fair",
    "weak",
    "archived",
)

# The stage codes a user must never read. "applied" and "offer" are also plain words, so they are not here.
STAGE_CODES = (
    "discovered",
    "enriched",
    "scored",
    "manual_review",
    "briefing_ready",
    "materials_drafted",
    "prep_in_progress",
    "response_received",
    "interview",
    "not_selected",
    "withdrawn",
    "withdrawn_fallback",
    "waitlisted",
    "rejected",
)
_STAGE_CODE_RE = re.compile(r"\b(" + "|".join(STAGE_CODES) + r")\b")
# Words the redesign never shows on this page. Whole words.
_NEVER_RE = re.compile(r"\b(triage|AI notes|Flag reason|weeks? ago|Older|score_flag_reason)\b", re.IGNORECASE)
_NEVER_CASED_RE = re.compile(r"\b(Prob|Rel|Source)\b")
# A number beside "match" ("8 match", "85% match", "match: 8", "match 8").
_DIGIT_MATCH_RE = re.compile(r"\d\s*%?\s*match(?:es)?\b|\bmatch(?:es)?\b\s*[:=]?\s*\d", re.IGNORECASE)

# What the scorer wrote in a flag reason, and a raw stage word a row could leak. None is on the page in any form.
FLAG_FAILED = "Scorer timeout after 30s"
FLAG_VALIDATION = "Validation: score out of range"
FLAG_UNSURE = "Resume gap in vendor audits"
RAW_FLAGS = (FLAG_FAILED, FLAG_VALIDATION, FLAG_UNSURE)

LONG_POSTING = "Coordinate weekly deliveries across two warehouses and keep the dock schedule. " * 12

CHECK_FAILED = "findajob couldn't finish judging this one. Have a look yourself."
CHECK_UNSURE = "findajob wasn't sure about this one. Have a look yourself."
TOO_SHORT = "The posting was too short to judge."
OPEN_APPLICATION = "You have an application open at this company."


@pytest.fixture(scope="module", autouse=True)
def _module_patches(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """The clock, the zone and the reject reasons, once for the module.

    No reject_reasons.yaml: the page reads the built-in reasons, never a file on this machine.
    """
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TZ", "UTC")
        mp.setattr(job_story, "today_local", lambda tz=None, now=None: date(2026, 3, 12))
        reasons = tmp_path_factory.mktemp("reasons") / "config" / "reject_reasons.yaml"
        mp.setattr(config_loader, "_REJECT_REASONS_PATH", reasons)
        yield


def _fingerprint(base: Path) -> tuple[object, ...]:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        return (
            conn.execute("SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM jobs").fetchone(),
            conn.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM audit_log").fetchone(),
            conn.execute("SELECT COUNT(*) FROM view_prefs").fetchone(),
        )
    finally:
        conn.close()


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory, _module_patches: None) -> Iterator[Path]:
    """One read-only world for every test that only reads. A test that writes uses ``scratch``."""
    with pytest.MonkeyPatch.context() as mp:
        base = make_base(tmp_path_factory.mktemp("world"), mp)
        _seed_world(base)
        before = _fingerprint(base)
        yield base
        assert _fingerprint(base) == before, "a test wrote to the shared world"


@pytest.fixture(scope="module")
def client(world: Path) -> TestClient:
    return client_for(world)


@pytest.fixture(scope="module")
def _scratch_base(tmp_path_factory: pytest.TempPathFactory, _module_patches: None) -> Iterator[Path]:
    with pytest.MonkeyPatch.context() as mp:
        yield make_base(tmp_path_factory.mktemp("scratch"), mp)


@pytest.fixture(scope="module")
def _scratch_client(_scratch_base: Path) -> TestClient:
    return client_for(_scratch_base)


@pytest.fixture()
def scratch(_scratch_base: Path) -> Path:
    """An empty database for a test that seeds its own jobs. It is emptied before each test."""
    conn = sqlite3.connect(_scratch_base / "pipeline.db")
    try:
        conn.execute("DELETE FROM audit_log")
        conn.execute("DELETE FROM jobs")
        conn.execute("DELETE FROM prep_queue")
        conn.commit()
    finally:
        conn.close()
    return _scratch_base


@pytest.fixture()
def scratch_client(scratch: Path, _scratch_client: TestClient) -> TestClient:
    return _scratch_client


# ── the world: one job in every chip, and the jobs that are in no chip ───────────


def _seed_world(base: Path) -> None:
    """Fifteen chips' worth of fictional jobs, dated against 2026-03-12 (today in these tests)."""
    seed = seed_job
    # New: one strong, one good. Every extra is set so "Show on each row" has something to show.
    seed(
        base,
        fingerprint="n9",
        title="Dock Supervisor",
        company="Harbor Freight Co-op",
        relevance_score=9,
        strengths_alignment="Ran shipping for two sites.",
        comp_estimate="Pay band A",
        known_contacts="A. Rivera",
        user_notes="Called the dock lead.",
    )
    seed(base, fingerprint="n7", title="Night Dispatcher", company="Pier Nine Logistics", relevance_score=7)
    # Ready for you: a briefing, drafts, and a scored job that kept its briefing.
    seed(
        base,
        fingerprint="br",
        title="Route Analyst",
        company="Canal Street Freight",
        stage="briefing_ready",
        stage_updated="2026-03-09 09:00:00",
    )
    seed(
        base,
        fingerprint="md",
        title="Fleet Planner",
        company="Eastbank Carriers",
        stage="materials_drafted",
        stage_updated="2026-03-11 09:00:00",
    )
    kept = make_folder(base, "kept-briefing", {"briefing.md": "# Briefing\n"})
    seed(
        base,
        fingerprint="kp",
        title="Depot Analyst",
        company="Millrace Storage",
        relevance_score=8,
        prep_folder_path=str(kept),
    )
    # Researching.
    seed(
        base,
        fingerprint="ip",
        title="Forklift Trainer",
        company="Westgate Pallets",
        stage="prep_in_progress",
        stage_updated="2026-03-11 09:00:00",
    )
    # Applied (two stages), the same company as a Later job so the Later job reads as blocked.
    applied = seed(
        base,
        fingerprint="ap",
        title="Yard Lead",
        company="Lakeside Supply",
        stage="applied",
        stage_updated="2026-03-08 09:00:00",
    )
    add_stage(base, applied, "applied", at="2026-03-08 09:00:00", old="materials_drafted")
    seed(
        base,
        fingerprint="rr",
        title="Gate Agent",
        company="Ironbridge Haulage",
        stage="response_received",
        stage_updated="2026-03-07 09:00:00",
    )
    seed(
        base,
        fingerprint="sp",
        title="[SPEC] Outreach Lead",
        company="Quayside Imports",
        stage="applied",
        synthetic=1,
        source="web_speculative",
        stage_updated="2026-03-06 09:00:00",
    )
    seed(
        base,
        fingerprint="iv",
        title="Stores Manager",
        company="Tidewater Foods",
        stage="interview",
        stage_updated="2026-03-10 09:00:00",
    )
    seed(
        base,
        fingerprint="of",
        title="Receiving Manager",
        company="Brightwater Grocers",
        stage="offer",
        stage_updated="2026-03-11 09:00:00",
    )
    # Later: one blocked by the open application at Lakeside Supply, one free.
    seed(
        base,
        fingerprint="lt",
        title="Route Planner",
        company="Lakeside Supply",
        relevance_score=8,
        stage="waitlisted",
        stage_updated="2026-03-09 09:00:00",
    )
    seed(
        base,
        fingerprint="l2",
        title="Cold Store Lead",
        company="Frostline Storage",
        relevance_score=6,
        stage="waitlisted",
        stage_updated="2026-03-05 09:00:00",
    )
    # Backup, with the user's reason.
    seed(
        base,
        fingerprint="bk",
        title="Warehouse Lead",
        company="Northfield Depot",
        stage="withdrawn_fallback",
        reject_reason="Took another offer",
        stage_updated="2026-03-04 09:00:00",
    )
    # Check this one: too short a posting, a failed judging, an unsure one. Each carries a raw flag.
    seed(
        base,
        fingerprint="c1",
        title="Dispatch Clerk",
        company="Greenway Parcel",
        stage="manual_review",
        relevance_score=None,
        raw_jd_text="Short.",
        score_flag_reason=FLAG_VALIDATION,
    )
    seed(
        base,
        fingerprint="c2",
        title="Billing Clerk",
        company="Summit Freight",
        stage="manual_review",
        relevance_score=None,
        raw_jd_text=LONG_POSTING,
        score_flag_reason=FLAG_FAILED,
    )
    seed(
        base,
        fingerprint="c3",
        title="Vendor Auditor",
        company="Clearwater Supply",
        stage="manual_review",
        relevance_score=6,
        raw_jd_text=LONG_POSTING,
        score_flag_reason=FLAG_UNSURE,
    )
    # You passed (a renamed reason), They passed, Withdrew.
    passed = seed(
        base,
        fingerprint="yp",
        title="Floor Planner",
        company="Redfern Logistics",
        stage="rejected",
        reject_reason="Low Fit Score",
        stage_updated="2026-03-08 09:00:00",
    )
    add_stage(base, passed, "rejected", at="2026-03-08 09:00:00", old="scored")
    seed(
        base,
        fingerprint="tp",
        title="Shift Supervisor",
        company="Oakmont Foods",
        stage="not_selected",
        reject_reason="Position filled",
        stage_updated="2026-03-03 09:00:00",
    )
    seed(
        base,
        fingerprint="wd",
        title="Safety Officer",
        company="Pinecrest Supply",
        stage="withdrawn",
        reject_reason="Role changed",
        stage_updated="2026-03-02 09:00:00",
    )
    # Fair, Weak (a low score, no score, and one found a month ago).
    seed(base, fingerprint="f5", title="Stock Clerk", company="Marsh Road Depot", relevance_score=5)
    seed(base, fingerprint="f6", title="Inventory Clerk", company="Cedar Row Storage", relevance_score=6)
    seed(base, fingerprint="w3", title="Night Porter", company="Harbor Row Hotel", relevance_score=3)
    seed(base, fingerprint="wn", title="Loading Hand", company="Sandpiper Docks", relevance_score=None)
    seed(
        base,
        fingerprint="ol",
        title="Archive Clerk",
        company="Stonebridge Records",
        relevance_score=2,
        created_at="2026-02-10T14:00:00+00:00",
    )
    # In All only: not yet judged, set aside by findajob (the stored reason is "Other"), and a 7+ match
    # hidden because the same job at the same company was already applied to.
    seed(base, fingerprint="d1", title="Dock Hand", company="Foxglove Shipping", stage="discovered")
    seed(base, fingerprint="e1", title="Yard Hand", company="Alderwood Supply", stage="enriched")
    aside = seed(
        base,
        fingerprint="so",
        title="Parts Runner",
        company="Birchwood Auto",
        stage="rejected",
        reject_reason="Other",
        stage_updated="2026-03-09 09:00:00",
    )
    add_stage(base, aside, "rejected", at="2026-03-09 09:00:00", old="discovered")
    seed(
        base,
        fingerprint="ra",
        title="Receiving Clerk",
        company="Dockside Partners",
        stage="applied",
        stage_updated="2026-03-05 09:00:00",
    )
    seed(base, fingerprint="rb", title="Receiving clerk", company="Dockside Partners", relevance_score=9)
    # An archived job keeps its stage but is in no chip but Archived, and is not counted in All (#1465).
    seed(
        base,
        fingerprint="ar",
        title="Archived Picker",
        company="Larkspur Provisioning",
        stage="applied",
        stage_updated="2026-03-04 09:00:00",
        archived_at="2026-03-10T09:00:00+00:00",
    )
    # A duplicate is in no chip and is not counted in All.
    seed(base, fingerprint="du", title="Dupe Posting", company="Harbor Freight Co-op", relevance_score=9, dupe_of="n9")


# Title -> the chips it is in. A job in no status chip is in "all" alone; the duplicate is in none.
CHIP_TITLES: dict[str, tuple[str, ...]] = {
    "new": ("Dock Supervisor", "Night Dispatcher"),
    "ready": ("Route Analyst", "Fleet Planner", "Depot Analyst"),
    "researching": ("Forklift Trainer",),
    "applied": ("Yard Lead", "Gate Agent", "Outreach Lead", "Receiving Clerk"),
    "interviewing": ("Stores Manager",),
    "offer": ("Receiving Manager",),
    "later": ("Route Planner", "Cold Store Lead"),
    "backup": ("Warehouse Lead",),
    "check": ("Dispatch Clerk", "Billing Clerk", "Vendor Auditor"),
    "you-passed": ("Floor Planner",),
    "they-passed": ("Shift Supervisor",),
    "withdrew": ("Safety Officer",),
    "fair": ("Stock Clerk", "Inventory Clerk"),
    "weak": ("Night Porter", "Loading Hand", "Archive Clerk"),
    "archived": ("Archived Picker",),
}
ALL_ONLY_TITLES = ("Dock Hand", "Yard Hand", "Parts Runner", "Receiving clerk")
DUPLICATE_TITLE = "Dupe Posting"
ARCHIVED_TITLES = CHIP_TITLES["archived"]
# Every title the All chip lists: the archived job is in the Archived chip alone.
EVERY_TITLE = tuple(t for view, titles in CHIP_TITLES.items() if view != "archived" for t in titles) + ALL_ONLY_TITLES

# The count on each chip in this world (the duplicate is in none).
COUNTS = {"all": 30, **{view: len(titles) for view, titles in CHIP_TITLES.items()}}

# The phrases each chip shows on its rows, in the full row and in the compact row.
FULL_WORDS: dict[str, tuple[str, ...]] = {
    "all": (
        "findajob set this one aside 3 days ago",
        "You applied here before: Receiving Clerk.",
        "Strong match",
        "Good match",
        "Fair match",
        "Weak match",
        "Sent 6 days ago",
        "Found 30 days ago",
    ),
    "new": (
        "Strong match",
        "Good match",
        "Found 2 days ago · Ran shipping for two sites.",
        "Pay band A",
        "People you know",
        "Springfield · Hybrid",
        "Called the dock lead.",
    ),
    "ready": (
        "Briefing ready",
        "Drafts ready",
        "Researched 3 days ago",
        "Drafts written yesterday",
        "Found 2 days ago",
    ),
    "researching": ("Researching…", "Research started yesterday"),
    "applied": (
        "Applied 4 days ago",
        "Applied 5 days ago",
        "Outreach",
        "Sent 6 days ago",
        "Found 2 days ago",
    ),
    "interviewing": ("Interviewing", "Applied 2 days ago", "Found 2 days ago"),
    "offer": ("Offer", "Applied yesterday"),
    "later": (
        "Later",
        "Saved for later 3 days ago · " + OPEN_APPLICATION,
        "Saved for later 7 days ago",
        "You applied here before: Yard Lead, 4 days ago.",
    ),
    "backup": ("Backup", "Withdrew 8 days ago · Took another offer"),
    "check": ("Dispatch Clerk", TOO_SHORT, CHECK_FAILED, CHECK_UNSURE),
    "you-passed": ("You passed 4 days ago · Not a good fit",),
    "they-passed": ("They passed 9 days ago · Position filled",),
    "withdrew": ("Withdrew 10 days ago · Role changed",),
    "fair": ("Fair match", "Found 2 days ago"),
    "weak": ("Weak match", "Found 30 days ago"),
    "archived": ("Archived", "Applied 8 days ago"),
}
COMPACT_WORDS: dict[str, tuple[str, ...]] = {
    "new": ("New", "2 days ago"),
    "ready": ("Briefing ready", "Drafts ready", "3 days ago", "yesterday"),
    "researching": ("Researching…", "yesterday"),
    "applied": ("Applied", "Outreach", "4 days ago", "6 days ago"),
    "interviewing": ("Interviewing", "2 days ago"),
    "offer": ("Offer", "yesterday"),
    "later": ("Later", "3 days ago", "7 days ago"),
    "backup": ("Backup", "8 days ago"),
    "check": ("Check this one", "2 days ago"),
    "you-passed": ("You passed", "4 days ago"),
    "they-passed": ("They passed", "9 days ago"),
    "withdrew": ("Withdrew", "10 days ago"),
    "fair": ("2 days ago",),  # no pill: only the New chip's rows read "New"
    "weak": ("30 days ago",),
    "archived": ("Archived", "8 days ago"),
}
# Words that belong to another chip's rows. Each is absent from the chip named, full and compact.
OTHER_CHIPS_WORDS: dict[str, tuple[str, ...]] = {
    "new": ("Briefing ready", "Researching…", "Interviewing", "You passed", "They passed", TOO_SHORT),
    "researching": ("Briefing ready", "Drafts ready", "Applied", "Later", "You passed"),
    "interviewing": ("Offer", "Researching…", "Later", "You passed"),
    "offer": ("Interviewing", "Researching…", "Later", "You passed"),
    "backup": ("Later", "You passed", "They passed", "Researching…"),
    "you-passed": ("They passed", "Withdrew", "findajob set this one aside", "Backup"),
    "they-passed": ("You passed", "Withdrew", "findajob set this one aside", "Backup"),
    "withdrew": ("You passed", "They passed", "findajob set this one aside"),
}


def _chip_nav(html: str) -> str:
    start = html.index('aria-label="Which jobs"')
    start = html.rindex("<nav", 0, start)
    return html[start : html.index("</nav>", start)]


def _text_beyond_chips(html: str) -> str:
    """The page's visible text without the chip row, whose counts sit beside plural labels."""
    nav = _chip_nav(html)
    return visible_text(html.replace(nav, ""))


def _check_copy(html: str, where: str) -> str:
    """The page is 200-clean plain copy by every rule in the brief. Returns the visible text."""
    assert_plain(html)
    text = visible_text(html)
    beyond = _text_beyond_chips(html)
    assert not _DIGIT_MATCH_RE.search(beyond), (where, _DIGIT_MATCH_RE.search(beyond))
    assert not _STAGE_CODE_RE.search(text), (where, _STAGE_CODE_RE.search(text))
    assert not re.search(r"\b[a-z]+_[a-z_]+\b", text), (where, re.search(r"\b[a-z]+_[a-z_]+\b", text))
    assert not _NEVER_RE.search(text), (where, _NEVER_RE.search(text))
    assert not _NEVER_CASED_RE.search(text), (where, _NEVER_CASED_RE.search(text))
    for flag in RAW_FLAGS:
        assert flag not in text and flag not in html, (where, flag)
    assert not re.search(r"\b\d+(\.\d+)?\s*/\s*10\b", text), where
    return text


def _get(client: TestClient, url: str, **kw: object) -> str:
    response = client.get(url, **kw)  # type: ignore[arg-type]
    assert response.status_code == 200, (url, response.status_code)
    return response.text


# ── every chip, full and compact, with every extra on ───────────────────────────


def test_the_chip_ids_are_the_url_contract() -> None:
    assert tuple(v.id for v in all_jobs.VIEWS) == CHIP_IDS


@pytest.mark.parametrize("compact", [False, True], ids=["full", "compact"])
@pytest.mark.parametrize("view", CHIP_IDS)
def test_each_chip_shows_its_own_rows_in_plain_words(client: TestClient, view: str, compact: bool) -> None:
    url = f"/jobs/?view={view}&show={ALL_SHOW}" + ("&rows=compact" if compact else "")
    html = _get(client, url)
    _check_copy(html, url)
    text = _list_text(html)

    titles = EVERY_TITLE if view == "all" else CHIP_TITLES[view]
    for title in titles:
        assert title in text, (url, title)
    if view != "all":
        # Exclusive by construction: no other chip's job, no all-only job, and never the duplicate.
        # (The "You applied here before: <title>" extra names another job on purpose.)
        rows = re.sub(r"You applied here before: [^.]*\.", "", text)
        for title in (set(EVERY_TITLE) | set(ARCHIVED_TITLES)) - set(titles):
            assert re.search(rf"(?<![\w]){re.escape(title)}(?![\w])", rows) is None, (url, title)
    assert DUPLICATE_TITLE not in text, url
    if view != "archived":
        assert not any(t in text for t in ARCHIVED_TITLES), url

    words = (COMPACT_WORDS if compact else FULL_WORDS).get(view, ())
    for word in words:
        assert word in text, (url, word)
    for word in OTHER_CHIPS_WORDS.get(view, ()):
        assert word not in text, (url, word)

    nav = _chip_nav(html)
    assert nav.count('aria-current="true"') == 1
    assert f'class="chip on" href="/jobs/?view={view}" aria-current="true"' in nav
    if compact:
        assert 'class="extras"' not in html and 'class="story"' not in html and "match" not in _list_text(html)
        assert "Pay band A" not in text and "Called the dock lead." not in text
    else:
        assert 'class="story"' in html
    if view == "all" and not compact:
        assert "Strong match" in text and "Weak match" in text and "Good match" in text and "Fair match" in text


def _list_text(html: str) -> str:
    return visible_text(html[html.index('class="jlist"') : html.index("<dialog")])


def test_the_chip_counts_are_the_only_numbers_beside_a_chip_label(client: TestClient) -> None:
    html = _get(client, "/jobs/")
    nav = _chip_nav(html)
    for view, label in (
        ("all", "All"),
        ("new", "New"),
        ("ready", "Ready for you"),
        ("researching", "Researching"),
        ("applied", "Applied"),
        ("interviewing", "Interviewing"),
        ("offer", "Offer"),
        ("later", "Later"),
        ("backup", "Backup"),
        ("check", "Check this one"),
        ("you-passed", "You passed"),
        ("they-passed", "They passed"),
        ("withdrew", "Withdrew"),
        ("fair", "Fair matches"),
        ("weak", "Weak matches"),
        ("archived", "Archived"),
    ):
        assert f'href="/jobs/?view={view}"' in nav, view
        assert re.search(rf'>{re.escape(label)} <span class="n">{COUNTS[view]}</span>', nav), (view, label)
    # Nothing but the labels and their counts is in the row of chips.
    labels = (
        "All New Ready for you Researching Applied Interviewing Offer Later Backup Check this one "
        "You passed They passed Withdrew Fair matches Weak matches Archived"
    )
    assert re.sub(r"\s+\d+", "", visible_text(nav)) == "Which jobs " + labels


def test_every_chip_nav_is_only_labels_and_counts(client: TestClient) -> None:
    """On each chip's own page the chip row reads as labels and counts, and no chip link carries a label or title."""
    labels = "All|New|Ready for you|Researching|Applied|Interviewing|Offer|Later|Backup|Check this one"
    labels += "|You passed|They passed|Withdrew|Fair matches|Weak matches|Archived"
    exact = re.compile(rf"^Which jobs(?: (?:{labels}) \d+)+$")
    for view in CHIP_IDS:
        nav = _chip_nav(_get(client, f"/jobs/?view={view}"))
        assert exact.match(visible_text(nav)), (view, visible_text(nav))
        for tag, attrs in re.findall(r'<(a|span)((?: [\w-]+="[^"]*")*)>', nav):
            names = set(re.findall(r" ([\w-]+)=", attrs))
            assert names <= {"class", "href", "aria-current"}, (view, tag, names)


def test_a_chip_with_no_jobs_is_hidden_unless_it_is_the_current_chip(scratch: Path, scratch_client: TestClient) -> None:
    seed_job(scratch, fingerprint="one", title="Dock Supervisor", relevance_score=9)
    quiet = visible_text(_chip_nav(_get(scratch_client, "/jobs/")))
    assert quiet == "Which jobs All 1 New 1"
    for hidden in ("Backup", "Offer", "Later", "Withdrew", "Check this one", "Weak matches"):
        assert hidden not in quiet
    current = visible_text(_chip_nav(_get(scratch_client, "/jobs/?view=later")))
    assert current == "Which jobs All 1 New 1 Later 0"
    assert "Backup" not in current


def test_a_chip_carries_the_search_filters_and_sort_but_not_the_row_choices(client: TestClient) -> None:
    html = _get(client, f"/jobs/?q=dock&match=strong&sort=company&show={ALL_SHOW}&rows=compact")
    nav = _chip_nav(html)
    links = re.findall(r'href="([^"]+)"', nav)
    assert links and all(link.startswith("/jobs/?view=") for link in links)
    for link in links:
        assert "q=dock" in link and "match=strong" in link and "sort=company" in link, link
        assert "show=" not in link and "rows=" not in link, link
    _check_copy(html, "chips with a search")


# ── the story: every kind of step and detail ────────────────────────────────────


@dataclass(frozen=True)
class Story:
    name: str
    view: str
    expect: tuple[str, ...]
    absent: tuple[str, ...] = ()
    once: tuple[str, ...] = ()  # each appears exactly once


STORIES = (
    Story(
        "set-aside job shows no reason, not even Other",
        "all",
        ("Parts Runner", "findajob set this one aside 3 days ago"),
        ("· Other", "You passed 3 days ago", "Other "),
    ),
    Story(
        "a renamed reason shows in its current words",
        "you-passed",
        ("You passed 4 days ago · Not a good fit",),
        ("Low Fit Score", "findajob set this one aside"),
    ),
    Story(
        "the company passed, with the stored reason",
        "they-passed",
        ("They passed 9 days ago · Position filled",),
        ("You passed", "Withdrew"),
    ),
    Story(
        "the user withdrew, with the stored reason",
        "withdrew",
        ("Withdrew 10 days ago · Role changed",),
        ("You passed", "They passed"),
    ),
    Story(
        "a job saved for later and blocked by an open application",
        "later",
        ("Saved for later 3 days ago · " + OPEN_APPLICATION, "Saved for later 7 days ago"),
        (),
        (OPEN_APPLICATION,),
    ),
    Story(
        "a job with a kept briefing says it is ready, with no why-it-matched",
        "ready",
        ("Depot Analyst", "Briefing ready", "Found 2 days ago"),
        ("Ran shipping for two sites.",),
    ),
    Story(
        "a job found a month ago says days, never weeks",
        "weak",
        ("Archive Clerk", "Found 30 days ago"),
        ("weeks", "Older", "month"),
    ),
    Story(
        "outreach says sent, not applied",
        "applied",
        ("Outreach", "Sent 6 days ago"),
        ("[SPEC]", "Applied 6 days ago"),
    ),
    Story(
        "three check reasons, never the scorer's own words",
        "check",
        (TOO_SHORT, CHECK_FAILED, CHECK_UNSURE),
        ("Scorer", "Validation", "Resume gap", "timeout", "flag"),
    ),
    Story(
        "a 7+ match hidden by an application to the same job is in All with its pill",
        "all",
        ("Receiving clerk", "Receiving Clerk"),
        ("Dupe Posting",),
    ),
)


@pytest.mark.parametrize("story", STORIES, ids=[s.name for s in STORIES])
def test_each_story_reads_in_plain_words(client: TestClient, story: Story) -> None:
    url = f"/jobs/?view={story.view}&show={ALL_SHOW}"
    html = _get(client, url)
    _check_copy(html, url)
    text = _list_text(html)
    for word in story.expect:
        assert word in text, (story.name, word)
    for word in story.absent:
        assert word not in text, (story.name, word)
    for word in story.once:
        assert text.count(word) == 1, (story.name, word, text.count(word))


def test_a_job_findajob_set_aside_is_in_all_only_and_never_in_you_passed(client: TestClient) -> None:
    in_all = visible_text(_get(client, "/jobs/?view=all"))
    assert "Parts Runner" in in_all
    for view in CHIP_IDS[1:]:
        assert "Parts Runner" not in visible_text(_get(client, f"/jobs/?view={view}")), view


def test_other_shows_only_where_the_user_chose_it(scratch: Path, scratch_client: TestClient) -> None:
    chosen = seed_job(
        scratch,
        fingerprint="a",
        title="Chosen Close",
        stage="rejected",
        reject_reason="Other",
        stage_updated="2026-03-08 09:00:00",
    )
    add_stage(scratch, chosen, "rejected", at="2026-03-08 09:00:00", old="scored")
    aside = seed_job(
        scratch,
        fingerprint="b",
        title="Set Aside",
        stage="rejected",
        reject_reason="Other",
        stage_updated="2026-03-08 09:00:00",
    )
    add_stage(scratch, aside, "rejected", at="2026-03-08 09:00:00", old="enriched")
    html = _get(scratch_client, "/jobs/")
    text = _check_copy(html, "/jobs/")
    assert "You passed 4 days ago · Other" in text  # the user's own pick
    assert "findajob set this one aside 4 days ago" in text
    assert text.count("· Other") == 1  # not on the job findajob closed itself
    assert text.count("findajob set this one aside 4 days ago") == 1


# ── the sheets and the toolbar ──────────────────────────────────────────────────


def test_the_toolbar_and_both_sheets_say_only_approved_words(client: TestClient) -> None:
    html = _get(client, f"/jobs/?q=dock&match=strong,fair&remote=Hybrid&people=1&docs=1&show={ALL_SHOW}&rows=compact")
    text = _check_copy(html, "toolbar")
    for word in (
        "All jobs",
        "Search",
        "Search titles, companies, places and your notes",
        "Sort",
        "Best match first",
        "Newest found first",
        "Newest posted first",
        "Company A to Z",
        "Recently changed",
        "Newest applied first",
        "Filters",
        "How good a match",
        "Where you'd work",
        "Found between",
        "Applied between",
        "From",
        "To",
        "Strong match",
        "Good match",
        "Fair match",
        "Weak match",
        "Remote",
        "Hybrid",
        "On-site",
        "People you know",
        "Has documents",
        "Posting closed",
        "Show jobs",
        "Clear filters",
        "Copy link",
        "Show on each row",
        "Location",
        "Pay",
        "Found date",
        "Applied here before",
        "Your notes",
        "Compact rows",
        "One line per job, without the extras above.",
        "Save",
        "Reset view",
    ):
        assert word in text, word
    assert "<title>All jobs - findajob</title>" in html
    # The one place the old board's words could return: the sort and the sheet buttons.
    for word in ("Reset", "Apply", "Submit", "Go", "Score", "Stage", "Source", "Triage", "Relevance"):
        assert not re.search(rf"\b{word}\b(?! view)", text), word
    assert "Reset view" in text
    # Copy link's two answers are written by static script only; the page at rest says neither.
    assert "Link copied." not in text and "Couldn't copy the link" not in text
    assert "Link copied." not in html and "Couldn't copy the link" not in html


def test_the_copy_link_answers_are_in_the_static_script_in_plain_words() -> None:
    script = (Path(all_jobs.__file__).parent / "static" / "all_jobs.js").read_text(encoding="utf-8")
    assert "'Link copied.'" in script
    assert '"Couldn\'t copy the link. Copy it from the address bar."' in script
    assert not _STAGE_CODE_RE.search("Link copied. Couldn't copy the link. Copy it from the address bar.")


# ── active filters ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Filter:
    name: str
    query: str
    expect: tuple[str, ...]
    absent: tuple[str, ...] = ()
    removes: tuple[str, ...] = ()
    siblings: tuple[str, ...] = ()  # words that must not be on the strip: the same filter's other choices


FILTERS = (
    Filter(
        "search",
        "q=dock",
        ("Search: dock", "Clear all"),
        ("Search: q",),
        ("Remove Search: dock",),
        ("Strong match", "Remote", "People you know", "Found from"),
    ),
    Filter(
        "strong",
        "match=strong",
        ("Strong match", "Clear all"),
        (),
        ("Remove Strong match",),
        ("Good match", "Fair match", "Weak match", "Search:", "Remote"),
    ),
    Filter(
        "good",
        "match=good",
        ("Good match",),
        (),
        ("Remove Good match",),
        ("Strong match", "Fair match", "Weak match", "Search:", "Remote"),
    ),
    Filter(
        "fair",
        "match=fair",
        ("Fair match",),
        (),
        ("Remove Fair match",),
        ("Strong match", "Good match", "Weak match", "Search:", "Remote"),
    ),
    Filter(
        "weak",
        "match=weak",
        ("Weak match",),
        (),
        ("Remove Weak match",),
        ("Strong match", "Good match", "Fair match", "Search:", "Remote"),
    ),
    Filter("remote", "remote=Remote", ("Remote",), (), ("Remove Remote",), ("Hybrid", "On-site", "Strong match")),
    Filter("hybrid", "remote=Hybrid", ("Hybrid",), (), ("Remove Hybrid",), ("Remote", "On-site", "Strong match")),
    Filter("onsite", "remote=On-site", ("On-site",), (), ("Remove On-site",), ("Remote", "Hybrid", "Strong match")),
    Filter(
        "found from",
        "found_from=2026-03-01",
        ("Found from Mar 1",),
        ("Found until", "2026-03-01"),
        (),
        ("Found until", "Applied from", "Applied until", "Search:", "Remote", "Strong match"),
    ),
    Filter(
        "found until",
        "found_to=2026-03-30",
        ("Found until Mar 30",),
        ("Found from", "2026-03-30"),
        (),
        ("Found from", "Applied from", "Applied until", "Search:", "Remote", "Strong match"),
    ),
    Filter(
        "applied from",
        "applied_from=2026-03-02",
        ("Applied from Mar 2",),
        ("Applied until", "2026-03-02"),
        (),
        ("Applied until", "Found from", "Found until", "Search:", "Remote", "Strong match"),
    ),
    Filter(
        "applied until",
        "applied_to=2026-03-31",
        ("Applied until Mar 31",),
        ("Applied from", "2026-03-31"),
        (),
        ("Applied from", "Found from", "Found until", "Search:", "Remote", "Strong match"),
    ),
    Filter(
        "people",
        "people=1",
        ("People you know",),
        (),
        ("Remove People you know",),
        ("Has documents", "Search:", "Remote", "Strong match"),
    ),
    Filter(
        "documents",
        "docs=1",
        ("Has documents",),
        (),
        ("Remove Has documents",),
        ("People you know", "Search:", "Remote", "Strong match"),
    ),
    Filter(
        "posting closed",
        "closed=1",
        ("Posting closed",),
        (),
        ("Remove Posting closed",),
        ("Has documents", "Search:", "Remote", "Strong match"),
    ),
)


@pytest.mark.parametrize("flt", FILTERS, ids=[f.name for f in FILTERS])
def test_each_active_filter_reads_in_words(client: TestClient, flt: Filter) -> None:
    html = _get(client, f"/jobs/?view=all&{flt.query}")
    text = _check_copy(html, flt.query)
    start = html.index('class="jactive"')
    active = html[start : html.index("</div>", start)]
    active_text = visible_text(active)
    for word in flt.expect:
        assert word in active_text, (flt.name, word)
    for word in flt.absent:
        assert word not in text, (flt.name, word)
    for label in flt.removes:
        assert f'aria-label="{label}"' in active, (flt.name, label)
    assert "Clear all" in active_text
    # One chip for the one filter, and none of the same filter's other choices on the strip.
    assert active.count('<span class="chip">') == 1, (flt.name, active)
    assert active_text.count("✕") == 1
    for word in flt.siblings:
        assert word not in active_text, (flt.name, word)


def test_every_filter_at_once_is_still_plain(client: TestClient) -> None:
    query = (
        "q=dock&match=strong,good,fair,weak&remote=Remote,Hybrid,On-site&found_from=2026-03-01&found_to=2026-03-30"
        "&applied_from=2026-03-02&applied_to=2026-03-31&people=1&docs=1"
    )
    for suffix in ("", "&rows=compact"):
        url = f"/jobs/?view=all&{query}&show={ALL_SHOW}{suffix}"
        text = _check_copy(_get(client, url), url)
        for word in (
            "Search: dock",
            "Found from Mar 1",
            "Found until Mar 30",
            "Applied from Mar 2",
            "Applied until Mar 31",
        ):
            assert word in text, (url, word)
        # No job in the world has documents, so the stacked filters match none.
        assert "No jobs match." in text and "Dock Supervisor" not in text
        assert text.count("Clear filters") == 2


# ── empty states ────────────────────────────────────────────────────────────────


def test_an_empty_list_with_no_filters_says_nothing_is_here_yet(scratch: Path, scratch_client: TestClient) -> None:
    html = _get(scratch_client, "/jobs/")
    text = _check_copy(html, "/jobs/")
    assert "No jobs here yet." in text
    assert "No jobs match." not in text
    assert text.count("Clear filters") == 1  # the Filters sheet's own button, not an empty-state link
    assert "Show more" not in text
    assert text.count("No jobs here yet.") == 1


def test_every_empty_chip_says_nothing_is_here_yet(scratch: Path, scratch_client: TestClient) -> None:
    seed_job(scratch, fingerprint="x", title="Lonely Posting", stage="discovered")
    for view in CHIP_IDS:
        html = _get(scratch_client, f"/jobs/?view={view}")
        text = _check_copy(html, view)
        if view == "all":
            assert "Lonely Posting" in text and "No jobs here yet." not in text
            continue
        assert "No jobs here yet." in text, view
        assert "No jobs match." not in text, view
        assert "Lonely Posting" not in text, view
        assert "Show more" not in text, view
        assert text.count("Clear filters") == 1, view


@pytest.mark.parametrize("view", ("all", "new", "later"))
def test_a_filter_that_matches_nothing_says_so_and_offers_to_clear_it(client: TestClient, view: str) -> None:
    html = _get(client, f"/jobs/?view={view}&q=nothinglikeit&show={ALL_SHOW}")
    text = _check_copy(html, view)
    assert "No jobs match." in text
    assert text.count("Clear filters") == 2  # the empty state's link and the Filters sheet's button
    assert "No jobs here yet." not in text
    assert "Search: nothinglikeit" in text
    assert "Dock Supervisor" not in text
    link = re.search(r'<a [^>]*href="([^"]+)"[^>]*>Clear filters</a>', html[html.index("No jobs match.") :])
    assert link and link.group(1) == f"/jobs/?view={view}&amp;show={ALL_SHOW}"


# ── show more, and the rows fragment ────────────────────────────────────────────


def _seed_many(base: Path, n: int) -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        for i in range(n):
            conn.execute(
                "INSERT INTO jobs (id, fingerprint, url, source, title, company, location, stage, "
                "relevance_score, created_at, synthetic) "
                "VALUES (?, ?, ?, 'greenhouse_json', ?, 'Harbor Freight Co-op', 'Springfield', 'scored', 3, ?, 0)",
                (
                    f"id-m{i:03d}",
                    f"m{i:03d}",
                    f"https://jobs.example.test/m{i}",
                    f"Porter {i:03d}",
                    "2026-03-10T14:00:00+00:00",
                ),
            )
        conn.commit()
    finally:
        conn.close()


def test_show_more_and_the_rows_it_loads_are_plain(scratch: Path, scratch_client: TestClient) -> None:
    _seed_many(scratch, 51)
    for suffix in ("", "&rows=compact"):
        page = _get(scratch_client, f"/jobs/?view=weak&show={ALL_SHOW}{suffix}")
        text = _check_copy(page, "page" + suffix)
        assert "Show more" in text
        assert "Porter 050" in text and "Porter 000" not in text
        match = re.search(r'<button[^>]*hx-get="([^"]+)"', page)
        assert match
        fragment = _get(scratch_client, match.group(1).replace("&amp;", "&"), headers=HX)
        frag_text = visible_text(fragment)
        assert_plain(fragment)
        assert "Porter 000" in frag_text and "Porter 001" not in frag_text
        assert "Show more" not in frag_text  # the last page has no more
        assert not _STAGE_CODE_RE.search(frag_text) and not _NEVER_RE.search(frag_text)
        assert not _DIGIT_MATCH_RE.search(frag_text)
        assert "<html" not in fragment and "<title>" not in fragment


# ── the pill labels, one by one ──────────────────────────────────────────────────


PILLS = (
    ("discovered", "New"),
    ("enriched", "New"),
    ("scored", "New"),
    ("manual_review", "Check this one"),
    ("briefing_ready", "Briefing ready"),
    ("materials_drafted", "Drafts ready"),
    ("prep_in_progress", "Researching…"),
    ("applied", "Applied"),
    ("response_received", "Applied"),
    ("interview", "Interviewing"),
    ("offer", "Offer"),
    ("waitlisted", "Later"),
    ("withdrawn_fallback", "Backup"),
    ("withdrawn", "Withdrew"),
    ("not_selected", "They passed"),
    ("rejected", "You passed"),
)


def test_each_stage_has_a_plain_pill_and_never_its_code(scratch: Path, scratch_client: TestClient) -> None:
    names = [f"Sample {chr(65 + i)}" for i in range(len(PILLS))]
    for name, (stage, _) in zip(names, PILLS, strict=True):
        job = seed_job(
            scratch,
            fingerprint=f"p-{stage}",
            title=name,
            company=f"Company {name[-1]}",
            stage=stage,
            stage_updated="2026-03-09 09:00:00",
        )
        if stage == "rejected":
            add_stage(scratch, job, "rejected", at="2026-03-09 09:00:00", old="scored")
    row_re = re.compile(r'<li class="jrow[^"]*"[^>]*>.*?<a class="jtitle"[^>]*>([^<]*)</a>.*?</li>', re.S)
    for suffix in ("", "&rows=compact"):
        # Every extra but "Applied here before", whose sentence names another job's title on purpose.
        html = _get(scratch_client, f"/jobs/?view=all&show=place,pay,people,found,notes{suffix}")
        _check_copy(html, suffix)
        rows = {m.group(1): m.group(0) for m in row_re.finditer(html)}
        assert set(rows) == set(names), suffix
        for name, (stage, pill) in zip(names, PILLS, strict=True):
            row = rows[name]
            row_text = visible_text(row)
            assert pill in row_text, (stage, suffix, row_text)
            assert stage not in row_text, (stage, suffix)
            assert f">{pill}<" in row, (stage, suffix)


def test_all_jobs_row_tags_a_lowered_job_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.job_page_seed import client_for, make_base, seed_job

    base = make_base(tmp_path, monkeypatch)
    seed_job(
        base, fingerprint="low", title="Dock Supervisor", relevance_score=5, llm_relevance_score=8, scored_by="llm"
    )
    seed_job(base, fingerprint="ok", title="Night Porter", relevance_score=8, llm_relevance_score=8, scored_by="llm")
    html = client_for(base).get("/jobs/?view=all").text
    tag = "Ranked lower: looks like jobs you passed on"
    assert html.count(tag) == 1
    row = re.search(r'<li class="jrow.*?Dock Supervisor.*?</li>', html, flags=re.S)
    assert row and tag in row[0]


# ── jobs that wait to be prepped (#1523) ────────────────────────────────────────


@pytest.mark.parametrize("compact", ["", "&rows=compact"], ids=["full", "compact"])
def test_waiting_rows_and_their_lines_are_plain_copy(
    scratch: Path, scratch_client: TestClient, monkeypatch: pytest.MonkeyPatch, compact: str
) -> None:
    """Budget words only: the approved credit words name OpenRouter, which this check refuses."""
    monkeypatch.setattr(actions, "waiting_block", lambda db: None)
    conn = sqlite3.connect(scratch / "pipeline.db")
    try:
        for fp, hold in (("first", None), ("second", None), ("money", "budget")):
            job_id = seed_job(scratch, fingerprint=fp, company=f"{fp} Co", title=f"{fp} role")
            conn.execute(
                "INSERT INTO prep_queue (job_id, action, hold_reason) VALUES (?, 'research', ?)", (job_id, hold)
            )
            conn.commit()
    finally:
        conn.close()

    text = _check_copy(_get(scratch_client, f"/jobs/?view=researching{compact}"), "researching")

    for words in (
        "Starts next.",
        "Starts after 1 other.",
        "Waiting because your monthly budget ran out.",
        "There is budget again. 1 job is waiting for you to start it.",
        "Start the waiting job",
        "Take out of the queue",
    ):
        assert words in text, words
