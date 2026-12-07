"""#1512: postings on the decide card and the job page, and ``POST /jobs/{fingerprint}/posting/tidy``.

The model is never called here: ``posting_tidy.complete`` is replaced, and a GET page render
must never reach it.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

from findajob import config_loader, posting_format, posting_tidy
from findajob.llm.openrouter import CompletionResult, LLMSpendCeilingExceeded
from findajob.web import job_story
from tests.job_page_seed import client_for, make_base, seed_job
from tests.plain_copy import assert_plain
from tests.test_posting_fixtures import NAMES, read

HX = {"HX-Request": "true"}
RAW = read("greenhouse_json", ".txt")
TIDY = read("greenhouse_json", ".tidy.md")
FP = "pt1"


@pytest.fixture(autouse=True)
def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import date

    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.delenv("FINDAJOB_LEARNED_ADJUSTMENT", raising=False)
    monkeypatch.setattr(job_story, "today_local", lambda tz=None, now=None: date(2026, 3, 20))
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", tmp_path / "config" / "reject_reasons.yaml")
    monkeypatch.setattr(config_loader, "_RULES_PATH", tmp_path / "config" / "prefilter_rules.yaml")
    monkeypatch.setattr(config_loader, "_PROFILE_PATH", tmp_path / "candidate_context" / "profile.md")
    config_loader._reset_cache()


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def offered(monkeypatch: pytest.MonkeyPatch) -> None:
    """A key is set and free mode is off: the clean-up may be offered."""
    monkeypatch.setattr(posting_tidy, "available", lambda: True)


class _Model:
    def __init__(self, text: str | BaseException) -> None:
        self.text = text
        self.calls = 0

    def __call__(self, role: str, prompt: str, **kw: object) -> CompletionResult:
        self.calls += 1
        if isinstance(self.text, BaseException):
            raise self.text
        return CompletionResult(
            text=self.text,
            prompt_tokens=900,
            completion_tokens=400,
            cached_tokens=0,
            cost_usd=0.0003,
            generation_id="g1",
            model="openrouter:vendor/small",
            finish_reason="stop",
        )


def _model(monkeypatch: pytest.MonkeyPatch, text: str | BaseException) -> _Model:
    fake = _Model(text)
    monkeypatch.setattr(posting_tidy, "complete", fake)
    return fake


def _row(base: Path, fp: str = FP) -> sqlite3.Row:
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM jobs WHERE fingerprint = ?", (fp,)).fetchone()
    finally:
        conn.close()


def _opening_tags(html: str) -> list[str]:
    """The opening tag of every details that asks for a tidy."""
    return re.findall(r"<details[^>]*hx-post[^>]*>", html)


def _decide(base: Path) -> str:
    r = client_for(base).get("/decide/")
    assert r.status_code == 200, r.text[:300]
    return r.text


def _job(base: Path) -> str:
    r = client_for(base).get(f"/jobs/{FP}/")
    assert r.status_code == 200, r.text[:300]
    return r.text


def _body(html: str) -> str:
    m = re.search(r'<div class="posting-body">.*?</div>', html, re.DOTALL)
    assert m is not None
    return m.group(0)


# ── the card and the job page: the plain layout ────────────────────────────────


def test_the_card_shows_the_posting_as_headings_and_lists_with_the_original_behind_show_original(base: Path) -> None:
    seed_job(base, fingerprint=FP, raw_jd_text=RAW)
    html = _decide(base)
    body = _body(html)
    assert "<h3>" in body and "<li>" in body and "<p>" in body
    original = re.search(r'<details class="posting-original">.*?</details>', html, re.DOTALL)
    assert original is not None
    assert "Show original" in original.group(0) and "Hide original" in original.group(0)
    pre = re.search(r'<pre class="posting"[^>]*>(.*?)</pre>', original.group(0), re.DOTALL)
    assert pre is not None
    import html as html_lib

    assert html_lib.unescape(pre.group(1)) == RAW.strip()


def test_the_job_page_shows_the_same_layout_and_copy_keeps_the_untouched_text(base: Path) -> None:
    seed_job(base, fingerprint=FP, raw_jd_text=RAW)
    html = _job(base)
    assert "<h3>" in _body(html) and "<li>" in _body(html)
    assert "Show original" in html
    pre = re.search(r'<pre class="posting" id="posting-text">(.*?)</pre>', html, re.DOTALL)
    assert pre is not None
    import html as html_lib

    assert html_lib.unescape(pre.group(1)) == RAW.strip()
    assert "document.getElementById('posting-text')" in html


@pytest.mark.parametrize("name", NAMES)
def test_every_fixture_renders_plainly_on_both_pages(base: Path, name: str) -> None:
    seed_job(base, fingerprint=FP, raw_jd_text=read(name, ".txt"))
    assert_plain(_decide(base))
    assert_plain(_job(base))


def test_hostile_text_never_becomes_markup_on_either_page(base: Path) -> None:
    seed_job(base, fingerprint=FP, raw_jd_text=read("html_fallback", ".txt"))
    for html in (_decide(base), _job(base)):
        body = _body(html)
        assert "<script" not in body and "<iframe" not in body and "onclick" not in body and "onerror" not in body
        assert "javascript:" not in body


# ── when the clean-up is offered ───────────────────────────────────────────────


def test_with_a_valid_cache_the_tidied_html_shows_and_nothing_is_offered(base: Path, offered: None) -> None:
    seed_job(base, fingerprint=FP, raw_jd_text=RAW, jd_clean_md=TIDY, jd_clean_key=posting_format.cache_key(RAW))
    for html in (_decide(base), _job(base)):
        assert "hx-post" not in html
        assert "findajob tidied the layout and removed website menus and buttons." in html
        assert "Tidying this posting" not in html
        assert "<h3>" in _body(html)


def test_with_no_cache_and_the_clean_up_available_the_details_ask_once_on_open(base: Path, offered: None) -> None:
    seed_job(base, fingerprint=FP, raw_jd_text=RAW)
    card, job = _decide(base), _job(base)
    assert 'id="decide-posting"' in _opening_tags(card)[0]
    for html in (card, job):
        [tag] = _opening_tags(html)
        assert f'hx-post="/jobs/{FP}/posting/tidy"' in tag
        assert 'hx-trigger="toggle once"' in tag
        assert 'hx-target="find .posting-body"' in tag
        assert "Tidying this posting…" in html


def test_no_offer_without_a_key_or_in_free_mode_or_for_a_short_or_synthetic_posting(
    base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_job(base, fingerprint=FP, raw_jd_text=RAW)
    monkeypatch.setattr(posting_tidy, "available", lambda: False)
    assert "hx-post" not in _decide(base) and "hx-post" not in _job(base)
    monkeypatch.setattr(posting_tidy, "available", lambda: True)
    seed_job(base, fingerprint="short", raw_jd_text="Coordinate weekly deliveries across two warehouses.")
    seed_job(base, fingerprint="syn", raw_jd_text=RAW, synthetic=1, stage="scored")
    for fp in ("short", "syn"):
        r = client_for(base).get(f"/jobs/{fp}/")
        assert r.status_code == 200 and "hx-post" not in r.text


def test_free_mode_offers_nothing_through_the_real_check(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """available() itself: a key is set, free mode is on, and the role has no vetted free model."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test")
    seen: list[str] = []
    monkeypatch.setattr(posting_tidy, "free_mode_enabled", lambda: True)
    monkeypatch.setattr(
        posting_tidy, "resolve", lambda role: (seen.append(role), type("R", (), {"source": "role"})())[1]
    )
    seed_job(base, fingerprint=FP, raw_jd_text=RAW)
    assert "hx-post" not in _decide(base)
    assert seen == ["posting_formatter"]


def test_a_page_render_never_calls_the_model(base: Path, offered: None, monkeypatch: pytest.MonkeyPatch) -> None:
    model = _model(monkeypatch, AssertionError("a GET called the model"))
    seed_job(base, fingerprint=FP, raw_jd_text=RAW)
    _decide(base)
    _job(base)
    assert model.calls == 0


def test_a_tried_posting_is_not_offered_again(base: Path, offered: None) -> None:
    seed_job(base, fingerprint=FP, raw_jd_text=RAW, jd_clean_key=posting_format.cache_key(RAW))
    assert "hx-post" not in _decide(base) and "hx-post" not in _job(base)


# ── the route ──────────────────────────────────────────────────────────────────


def test_without_hx_request_the_route_answers_403_and_claims_nothing(
    base: Path, offered: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = _model(monkeypatch, TIDY)
    seed_job(base, fingerprint=FP, raw_jd_text=RAW)
    r = client_for(base).post(f"/jobs/{FP}/posting/tidy")
    assert r.status_code == 403
    assert model.calls == 0 and _row(base)["jd_clean_key"] is None


def test_a_cross_site_post_is_rejected_and_nothing_is_claimed(
    base: Path, offered: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = _model(monkeypatch, TIDY)
    seed_job(base, fingerprint=FP, raw_jd_text=RAW)
    r = client_for(base).post(f"/jobs/{FP}/posting/tidy", headers={**HX, "Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client_for(base).post(f"/jobs/{FP}/posting/tidy", headers={**HX, "Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    assert model.calls == 0 and _row(base)["jd_clean_key"] is None


def test_an_unknown_job_is_404(base: Path, offered: None) -> None:
    assert client_for(base).post("/jobs/nope/posting/tidy", headers=HX).status_code == 404


def test_success_answers_200_with_the_fragment_then_204_for_a_second_call(
    base: Path, offered: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = _model(monkeypatch, TIDY)
    seed_job(base, fingerprint=FP, raw_jd_text=RAW)
    client = client_for(base)
    first = client.post(f"/jobs/{FP}/posting/tidy", headers=HX)
    assert first.status_code == 200
    assert first.text.lstrip().startswith('<div class="posting-body">')
    assert "<h3>" in first.text and "findajob tidied the layout" in first.text
    assert "<html" not in first.text and "<details" not in first.text
    assert _row(base)["jd_clean_md"] == TIDY.strip()
    # The copy is cached, so a second call is answered from it with no new call.
    second = client.post(f"/jobs/{FP}/posting/tidy", headers=HX)
    assert second.status_code == 200 and second.text == first.text
    assert model.calls == 1


def test_a_reject_answers_204_keeps_the_claim_and_a_second_call_makes_no_call(
    base: Path, offered: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = _model(monkeypatch, "## Invented heading\n\nWords the posting never had.")
    seed_job(base, fingerprint=FP, raw_jd_text=RAW)
    client = client_for(base)
    r = client.post(f"/jobs/{FP}/posting/tidy", headers=HX)
    assert r.status_code == 204 and r.content == b""
    assert client.post(f"/jobs/{FP}/posting/tidy", headers=HX).status_code == 204
    assert model.calls == 1
    row = _row(base)
    assert row["jd_clean_md"] is None and row["jd_clean_key"] == posting_format.cache_key(RAW)


def test_a_release_answers_204_and_frees_the_claim(base: Path, offered: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _model(monkeypatch, LLMSpendCeilingExceeded(ceiling_usd=5.0, current_sum_usd=5.0))
    seed_job(base, fingerprint=FP, raw_jd_text=RAW)
    assert client_for(base).post(f"/jobs/{FP}/posting/tidy", headers=HX).status_code == 204
    assert _row(base)["jd_clean_key"] is None


def test_a_short_synthetic_or_unavailable_posting_answers_204_with_no_call(
    base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = _model(monkeypatch, TIDY)
    seed_job(base, fingerprint=FP, raw_jd_text=RAW)
    monkeypatch.setattr(posting_tidy, "available", lambda: False)
    assert client_for(base).post(f"/jobs/{FP}/posting/tidy", headers=HX).status_code == 204
    monkeypatch.setattr(posting_tidy, "available", lambda: True)
    seed_job(base, fingerprint="short", raw_jd_text="Coordinate weekly deliveries across two warehouses.")
    seed_job(base, fingerprint="syn", raw_jd_text=RAW, synthetic=1)
    for fp in ("short", "syn"):
        assert client_for(base).post(f"/jobs/{fp}/posting/tidy", headers=HX).status_code == 204
    assert model.calls == 0


def test_the_fragment_is_the_same_body_a_reload_renders(
    base: Path, offered: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _model(monkeypatch, TIDY)
    seed_job(base, fingerprint=FP, raw_jd_text=RAW)
    client = client_for(base)
    fragment = client.post(f"/jobs/{FP}/posting/tidy", headers=HX).text
    assert fragment.strip() in _decide(base)
    assert_plain(fragment)


def test_a_changed_posting_is_offered_again(base: Path, offered: None) -> None:
    seed_job(
        base,
        fingerprint=FP,
        raw_jd_text=RAW + "\nOne more line.",
        jd_clean_md=TIDY,
        jd_clean_key=posting_format.cache_key(RAW),
    )
    html = _decide(base)
    assert f'hx-post="/jobs/{FP}/posting/tidy"' in html and "findajob tidied" not in html
