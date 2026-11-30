"""Tests for GET + POST /settings/models/ (#1169): each role's model, in plain words.

The model list is the recorded OpenRouter fixture, patched in where the route
module looks it up. Saves write to a tmp ``base_root/config`` with a ``roles/``
tree, and the tests read the result back through the resolver, so the page is
shown to write where the resolver reads.
"""

from __future__ import annotations

import html as htmllib
import inspect
import json
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from findajob import openrouter_models
from findajob.llm import model_resolver
from findajob.metrics import config_changes
from findajob.onboarding import mark_complete
from findajob.openrouter_models import ModelInfo, ModelList
from findajob.web.app import create_app
from findajob.web.htmx_guard import require_htmx
from findajob.web.routes import router as top_router
from findajob.web.routes import settings_models
from findajob.web.routes.settings_models import cost_words, format_cost, friendly_name

REPO = Path(__file__).resolve().parent.parent
FIXTURE = REPO / "tests" / "fixtures" / "llm" / "openrouter_models_list.json"

DEEPSEEK = "deepseek/deepseek-v3.2"
SONNET = "anthropic/claude-sonnet-5.5"
OPUS = "anthropic/claude-opus-5.5"
SONAR = "perplexity/sonar-reasoning-pro"
SONAR_DEEP = "perplexity/sonar-deep-research"
FREE = "liquid/lfm-3-1.7b:free"
HAIKU = "anthropic/claude-haiku-5.5"

FREE_WARNING = "Free models may keep or learn from what you send them, and they stop after a daily limit."
NO_SEARCH_WARNING = "This model can't search the web, so company research will be weaker."
CUT_OFF_WARNING = "This model may cut off long answers for this step."
UNAVAILABLE = (
    "Can't reach OpenRouter's model list right now, so you can't pick a new model. "
    "You can still go back to the default."
)
UNREADABLE_BANNER = "Your saved choices couldn't be read, so findajob is using the defaults. Save a choice to fix this."
NO_ESTIMATE = "Cost estimates appear after your first few jobs."
CHANGES_EACH_TIME = "That id picks a different model each time. Choose one specific model."
NOT_AN_ID = "We don't have a model by that name. Pick one from the list."


def _fixture_models() -> ModelList:
    out: ModelList = {}
    for raw in json.loads(FIXTURE.read_text())["data"]:
        info = openrouter_models._parse_entry(raw)
        if info is not None:
            out[info.id] = info
    return out


def _role(
    *,
    model: str,
    label: str,
    summary: str,
    group: str,
    use_noun: str,
    max_tokens: int | None = None,
    cost_operations: str | None = None,
) -> str:
    lines = ["---", f"model: openrouter:{model}"]
    if max_tokens is not None:
        lines.append(f"max_tokens: {max_tokens}")
    lines += [f"label: {label}", f"summary: {summary}", f"group: {group}", f"use_noun: {use_noun}"]
    if cost_operations:
        lines.append(f"cost_operations: {cost_operations}")
    lines += ["---", "Body.", ""]
    return "\n".join(lines)


SYNTHETIC_ROLES = {
    "job_scorer": _role(
        model=DEEPSEEK,
        label="Job scorer",
        summary="Rates how well each new job fits you.",
        group="scoring",
        use_noun="job score",
        cost_operations="[score, rescore]",
    ),
    "company_researcher": _role(
        model=SONAR,
        label="Company researcher",
        summary="Looks up the company on the web.",
        group="research",
        use_noun="company research",
        max_tokens=16384,
    ),
    "cover_letter_writer": _role(
        model=OPUS,
        label="Cover letter writer",
        summary="Writes your cover letter.",
        group="application",
        use_noun="cover letter",
        max_tokens=4096,
    ),
    "interview_prep": _role(
        model=SONNET,
        label="Interview prep",
        summary="Prepares you for an interview with this company.",
        group="interview",
        use_noun="interview prep",
        max_tokens=16384,
    ),
    "setup_helper": _role(
        model=SONNET,
        label="Setup helper",
        summary="Helps you set up.",
        group="other",
        use_noun="setup answer",
    ),
}


class Env:
    def __init__(self, tmp_path: Path, client: TestClient, state: dict[str, Any]) -> None:
        self.base = tmp_path
        self.config = tmp_path / "config"
        self.db_path = tmp_path / "pipeline.db"
        self.client = client
        self.state = state  # {"list": ModelList | None, "fresh_calls": [bool], "hook": callable | None}

    @property
    def overrides_file(self) -> Path:
        return self.config / "model_overrides.yaml"

    def overrides(self) -> dict[str, str]:
        return model_resolver.load_overrides(config_dir=self.config)

    def set_list(self, models: ModelList | None) -> None:
        self.state["list"] = models

    def add_cost(self, operation: str, model: str, cost: float, *, tin: int = 1000, tout: int = 500) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                """INSERT INTO cost_log
                   (job_id, operation, model, input_tokens, output_tokens, cost_usd, success, logged_at)
                   VALUES (NULL, ?, ?, ?, ?, ?, 1, datetime('now', '-1 days'))""",
                (operation, model, tin, tout, cost),
            )
            conn.commit()
        finally:
            conn.close()

    def lever_rows(self) -> list[tuple[str, str, str]]:
        conn = sqlite3.connect(str(self.db_path))
        try:
            return conn.execute(
                "SELECT lever, changed_by, change_summary FROM config_changes WHERE lever='model_overrides' ORDER BY id"
            ).fetchall()
        finally:
            conn.close()

    def post(self, **form: str) -> Any:
        return self.client.post("/settings/models/", data=form)

    def page(self) -> str:
        return str(self.client.get("/settings/models/").text)

    def row(self, role: str) -> str:
        return _row_html(self.page(), role)


def _make_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, roles: dict[str, str] | None) -> Env:
    from findajob.db.migrate import apply_pending

    db_path = tmp_path / "pipeline.db"
    conn = sqlite3.connect(str(db_path))
    try:
        apply_pending(conn)
    finally:
        conn.close()
    (tmp_path / "companies").mkdir()
    mark_complete(tmp_path)
    roles_dir = tmp_path / "config" / "roles"
    if roles is None:
        shutil.copytree(REPO / "config" / "roles", roles_dir)
    else:
        roles_dir.mkdir(parents=True)
        for name, text in roles.items():
            (roles_dir / f"{name}.md").write_text(text, encoding="utf-8")

    # The shipped pricing file, as the entrypoint seeds it: the podcast voice row reads it.
    shutil.copy(REPO / "config" / "model_pricing.yaml", tmp_path / "config" / "model_pricing.yaml")

    state: dict[str, Any] = {"list": _fixture_models(), "fresh_calls": [], "hook": None}

    def fake_fetch(*, fresh: bool = False) -> ModelList | None:
        state["fresh_calls"].append(fresh)
        if state["hook"] is not None:
            state["hook"]()
        return state["list"]  # type: ignore[no-any-return]

    monkeypatch.setattr(settings_models, "fetch_models", fake_fetch)
    client = TestClient(
        create_app(companies_root=tmp_path / "companies", db_path=db_path, base_root=tmp_path),
        headers={"HX-Request": "true"},
    )
    return Env(tmp_path, client, state)


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_override_file: None) -> Env:
    return _make_env(tmp_path, monkeypatch, SYNTHETIC_ROLES)


@pytest.fixture()
def shipped_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_override_file: None) -> Env:
    return _make_env(tmp_path, monkeypatch, None)


def _text(markup: str) -> str:
    """The text a user reads in a page or partial: tags, scripts and datalists gone, whitespace collapsed."""
    markup = re.sub(r"<(script|style)\b.*?</\1>", "", markup, flags=re.S)
    markup = re.sub(r"<datalist\b.*?</datalist>", "", markup, flags=re.S)
    markup = re.sub(r"</?(?:br|p|div|li|ul|h\d|summary|button|label|details|section|form)\b[^>]*>", "\n", markup)
    text = htmllib.unescape(re.sub(r"<[^>]+>", " ", markup))
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _flat(markup: str) -> str:
    return " ".join(_text(markup).split())


def _row_html(page: str, role: str) -> str:
    m = re.search(rf'<li id="row-{role}".*?</li>', page, flags=re.S)
    assert m is not None, f"no row for {role}"
    return m.group(0)


def _total_line(page: str) -> str:
    """The sentence above the list (the page total); the podcast voice row can repeat the no-estimate text."""
    m = re.search(r'<p class="rounded border border-slate-200 bg-slate-50[^>]*>(.*?)</p>', page, flags=re.S)
    assert m is not None, "no total sentence"
    return _flat(m.group(1))


def _outside_details(markup: str) -> str:
    """The markup outside every ``<details>``; the datalist stays in, so the picker is checked too."""
    return re.sub(r"<details\b.*?</details>", "", markup, flags=re.S)


def _options(html: str) -> dict[str, str]:
    """``{option value (what the box shows): label}`` of the panel's datalist, unescaped."""
    return {
        htmllib.unescape(v): htmllib.unescape(label)
        for v, label in re.findall(r'<option value="([^"]+)" label="([^"]+)"', html)
    }


def _details_text(markup: str) -> str:
    return _flat(" ".join(re.findall(r"<details\b.*?</details>", markup, flags=re.S)))


# ── helpers: format_cost, friendly_name, cost_words ──────────────────────────


def test_format_cost_cases() -> None:
    assert format_cost(0.002) == "0.2¢"
    assert format_cost(0.0) == "0.0¢"
    assert format_cost(0.0099) == "1.0¢"
    assert format_cost(0.01) == "1¢"
    assert format_cost(0.4) == "40¢"
    assert format_cost(0.404) == "40¢"
    assert format_cost(0.996) == "$1.00"
    assert format_cost(1.1) == "$1.10"
    assert format_cost(12.345) == "$12.35"
    assert format_cost(0.995) == "$1.00"  # 99.5¢ rounds to a dollar, never "$0.99"
    assert format_cost(0.9949) == "99¢"


def _info(model_id: str, name: str, p_in: float, p_out: float) -> ModelInfo:
    return ModelInfo(
        id=model_id,
        name=name,
        input_per_mtok=p_in,
        output_per_mtok=p_out,
        context_length=None,
        max_completion_tokens=None,
        has_web_search=False,
        web_search_price_per_request=None,
    )


def test_friendly_name_strips_only_the_vendor_prefix() -> None:
    models = {
        "a/one": _info("a/one", "Anthropic: Claude Opus 5.5", 1, 1),
        "a/two": _info("a/two", "Plain Name", 1, 1),
        "a/three": _info("a/three", "Meta: Llama 4: Scout", 1, 1),
    }
    assert friendly_name("a/one", models) == "Claude Opus 5.5"
    assert friendly_name("a/two", models) == "Plain Name"
    assert friendly_name("a/three", models) == "Llama 4: Scout"
    assert friendly_name("a/missing", models) == "a/missing"
    assert friendly_name("a/one", None) == "a/one"


def test_cost_words_are_tertiles_of_blended_price_and_free_is_free() -> None:
    models = {f"v/m{i}": _info(f"v/m{i}", f"M{i}", float(i), 0.0) for i in range(1, 10)}
    models["v/free"] = _info("v/free", "Free one", 0.0, 0.0)
    words = cost_words(models)
    assert words["v/free"] == "Free"
    assert [words[f"v/m{i}"] for i in (1, 2, 3)] == ["Low cost"] * 3
    assert [words[f"v/m{i}"] for i in (4, 5, 6)] == ["Medium cost"] * 3
    assert [words[f"v/m{i}"] for i in (7, 8, 9)] == ["High cost"] * 3


def test_cost_words_blend_input_and_output_and_ties_get_one_word() -> None:
    models = {
        "v/cheap_in": _info("v/cheap_in", "A", 1.0, 10.0),  # blended 11
        "v/cheap_out": _info("v/cheap_out", "B", 10.0, 1.0),  # blended 11
        "v/dear": _info("v/dear", "C", 50.0, 50.0),  # blended 100
    }
    words = cost_words(models)
    assert words["v/cheap_in"] == words["v/cheap_out"]
    assert words["v/dear"] == "High cost"


def test_cost_words_on_the_recorded_fixture() -> None:
    words = cost_words(_fixture_models())
    assert words[HAIKU] == "Low cost"
    assert words[FREE] == "Free"
    assert words[SONAR] == "Medium cost"
    assert words["openai/gpt-6.2-astra"] == "High cost"


def test_cost_words_with_no_priced_model() -> None:
    assert cost_words({}) == {}
    assert cost_words({"v/free": _info("v/free", "F", 0.0, 0.0)}) == {"v/free": "Free"}


# ── GET /settings/models/ ────────────────────────────────────────────────────


def test_get_shows_heading_intro_nav_and_every_choosable_role(shipped_env: Env) -> None:
    resp = shipped_env.client.get("/settings/models/")
    assert resp.status_code == 200
    assert re.search(r"<h1[^>]*>\s*Models\s*</h1>", resp.text)
    assert (
        "Each step of findajob uses an AI model. You can keep the one findajob ships with, or pick another. "
        "A change applies to the next job or prep."
    ) in _flat(resp.text)
    assert re.search(r'<a href="/settings/models/"\s+aria-current="page"', resp.text)
    page = _text(resp.text)
    roles = model_resolver.choosable_roles(config_dir=shipped_env.config)
    assert len(roles) >= 15
    for role in roles:
        info = model_resolver.role_info(role, config_dir=shipped_env.config)
        assert f'id="row-{role}"' in resp.text, role
        assert info.label in page, role
        if info.summary:
            assert info.summary in page, role


def test_groups_appear_in_order_with_their_headings(env: Env) -> None:
    page = env.page()
    headings = [
        "Scoring new jobs (every job found)",
        "Researching a company (each prep)",
        "Writing your application (each prep)",
        "Interview prep (each interview)",
        "Other",
    ]
    positions = [page.index(f">{h}<") for h in headings]
    assert positions == sorted(positions)
    # each role sits under its own heading
    assert positions[0] < page.index('id="row-job_scorer"') < positions[1]
    assert positions[1] < page.index('id="row-company_researcher"') < positions[2]
    assert positions[2] < page.index('id="row-cover_letter_writer"') < positions[3]
    assert positions[3] < page.index('id="row-interview_prep"') < positions[4]
    assert positions[4] < page.index('id="row-setup_helper"')


def test_a_group_with_no_roles_shows_no_heading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_override_file: None
) -> None:
    e = _make_env(tmp_path, monkeypatch, {"job_scorer": SYNTHETIC_ROLES["job_scorer"]})
    page = e.page()
    assert "Scoring new jobs (every job found)" in page
    assert "Researching a company" not in page
    assert "Writing your application" not in page
    # The interview group holds the fixed podcast voice row even with no interview role.
    assert 'id="row-podcast_tts"' in page


def test_row_shows_friendly_name_summary_and_default_tag(env: Env) -> None:
    row = _text(env.row("cover_letter_writer"))
    assert "Cover letter writer" in row
    assert "Writes your cover letter." in row
    assert "Claude Opus 5.5" in row
    assert "Anthropic:" not in row
    assert re.search(r"\bDefault\b", row)
    assert "Your choice" not in row
    assert "Undo" not in row
    assert "Change" in row


def test_row_for_an_override_shows_your_choice_and_undo(env: Env) -> None:
    env.post(action="save", role="cover_letter_writer", model=SONNET)
    row = _text(env.row("cover_letter_writer"))
    assert "Claude Sonnet 5.5" in row
    assert "Your choice" in row
    assert "Undo" in row
    assert not re.search(r"\bDefault\b", row)


def test_unknown_id_shows_the_bare_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_override_file: None
) -> None:
    roles = {"job_scorer": SYNTHETIC_ROLES["job_scorer"].replace(DEEPSEEK, "nobody/retired-model")}
    e = _make_env(tmp_path, monkeypatch, roles)
    assert "nobody/retired-model" in _text(e.row("job_scorer"))


def test_cost_lines_by_basis_and_unit(env: Env) -> None:
    env.add_cost("score", f"openrouter:{DEEPSEEK}", 0.002)
    env.add_cost("cover_letter_writer", f"openrouter:{OPUS}", 0.40)
    env.add_cost("interview_prep", f"openrouter:{SONNET}", 1.10)
    page = env.page()
    assert "about 0.2¢ per job" in _text(_row_html(page, "job_scorer"))
    assert "about 40¢ per prep" in _text(_row_html(page, "cover_letter_writer"))
    assert "about $1.10 per interview" in _text(_row_html(page, "interview_prep"))
    researcher = _text(_row_html(page, "company_researcher"))
    assert "New, no cost history yet" in researcher
    assert "about" not in researcher
    assert "New, no cost history yet" in _text(_row_html(page, "setup_helper"))


def test_other_group_cost_unit_is_per_use(env: Env) -> None:
    env.add_cost("setup_helper", f"openrouter:{SONNET}", 0.05)
    assert "about 5¢ per use" in _text(env.row("setup_helper"))


def test_cost_line_uses_the_roles_cost_operations(env: Env) -> None:
    env.add_cost("rescore", f"openrouter:{DEEPSEEK}", 0.003)
    assert "about 0.3¢ per job" in _text(env.row("job_scorer"))


def test_cost_line_for_a_new_model_with_role_token_history_uses_rates(env: Env) -> None:
    # The role has run on another model; the saved model has not: priced at its live rates.
    env.add_cost("cover_letter_writer", f"openrouter:{OPUS}", 0.40, tin=2000, tout=1000)
    env.post(action="save", role="cover_letter_writer", model=HAIKU)
    assert "about 0.1¢ per prep" in _text(env.row("cover_letter_writer"))


def test_page_total_sums_prep_roles_and_names_the_job_cost(env: Env) -> None:
    env.add_cost("score", f"openrouter:{DEEPSEEK}", 0.002)
    env.add_cost("company_researcher", f"openrouter:{SONAR}", 0.30)
    env.add_cost("cover_letter_writer", f"openrouter:{OPUS}", 0.40)
    env.add_cost("interview_prep", f"openrouter:{SONNET}", 5.00)  # an interview role is not in the prep total
    page = _flat(env.page())
    assert "Your models cost about 70¢ per prep and 0.2¢ per job scored." in page
    assert NO_ESTIMATE not in _total_line(env.page())


def test_page_total_without_any_estimate_never_says_zero(env: Env) -> None:
    page = _flat(env.page())
    assert _total_line(env.page()) == NO_ESTIMATE
    assert "Your models cost about" not in page
    assert not re.search(r"(?:\$0\.00|0\.0¢) per", page)  # never "$0" for an unknown cost


def test_page_total_leaves_out_a_role_with_no_estimate(env: Env) -> None:
    env.add_cost("cover_letter_writer", f"openrouter:{OPUS}", 0.40)
    page = _flat(env.page())
    assert "Your models cost about 40¢ per prep." in page
    assert "per job scored" not in page


def test_no_call_score_rows_do_not_zero_the_scorer_figure_anywhere(env: Env) -> None:
    """Prefilter rejects are zero "score" rows: 6 of them beside 4 real calls leave the real figure."""
    for _ in range(6):
        env.add_cost("score", f"openrouter:{DEEPSEEK}", 0.0, tin=0, tout=0)
    for _ in range(4):
        env.add_cost("score", f"openrouter:{DEEPSEEK}", 0.002, tin=4000, tout=300)
    page = env.page()
    assert "about 0.2¢ per job" in _text(_row_html(page, "job_scorer"))
    assert "Your models cost about 0.2¢ per job scored." in _flat(page)
    # The Change panel prices another model from the real calls (4000 in, 300 out), not from zeros.
    options = _options(env.client.get("/settings/models/job_scorer/panel").text)
    assert options["Claude Haiku 5.5"] == "Claude Haiku 5.5 · Low cost · about 0.1¢ per job"
    assert "about 0.0¢" not in options["Claude Haiku 5.5"]


def test_list_unavailable_without_history(env: Env) -> None:
    env.set_list(None)
    page = env.page()
    assert "Price unavailable right now" in _text(_row_html(page, "cover_letter_writer"))
    assert _total_line(page) == NO_ESTIMATE
    assert UNAVAILABLE in _flat(page)
    # the role still shows its current model, by bare id
    assert OPUS in _text(_row_html(page, "cover_letter_writer"))


def test_list_unavailable_keeps_history_costs(env: Env) -> None:
    env.add_cost("cover_letter_writer", f"openrouter:{OPUS}", 0.40)
    env.set_list(None)
    page = env.page()
    assert "about 40¢ per prep" in _text(_row_html(page, "cover_letter_writer"))
    assert "Price unavailable right now" in _text(_row_html(page, "company_researcher"))
    assert "Your models cost about 40¢ per prep." in _flat(page)


def test_list_available_shows_no_unavailable_notice(env: Env) -> None:
    page = _flat(env.page())
    assert "Can't reach OpenRouter's model list" not in page
    assert "Price unavailable right now" not in page


def test_unreadable_overrides_file_shows_the_banner(env: Env) -> None:
    env.config.mkdir(exist_ok=True)
    env.overrides_file.write_bytes(b"\xff\xfe not yaml: [")
    assert UNREADABLE_BANNER in _flat(env.page())


def test_a_readable_or_absent_overrides_file_shows_no_banner(env: Env) -> None:
    assert "Your saved choices couldn't be read" not in _flat(env.page())
    env.post(action="save", role="cover_letter_writer", model=SONNET)
    assert "Your saved choices couldn't be read" not in _flat(env.page())
    env.overrides_file.write_text("")
    assert "Your saved choices couldn't be read" not in _flat(env.page())


def test_raw_ids_and_per_million_prices_stay_inside_details_and_advanced(env: Env) -> None:
    env.post(action="save", role="cover_letter_writer", model=SONNET)
    page = env.page()
    for role in SYNTHETIC_ROLES:
        row = _outside_details(_row_html(page, role))
        visible = _text(row)
        assert not re.search(r"\b[a-z0-9-]+/[a-z0-9._-]+\b", visible), (role, visible)
        assert "per million tokens" not in visible
        assert "data_collection" not in row
        for model_id in (OPUS, SONNET, DEEPSEEK, SONAR):
            assert model_id not in row, (role, model_id)
    panel = env.client.get("/settings/models/cover_letter_writer/panel").text
    outside = _outside_details(panel)
    for model_id in (OPUS, SONNET, DEEPSEEK, SONAR, HAIKU, FREE, "anthropic/", "perplexity/"):
        assert model_id not in outside, model_id  # the datalist is outside Details: no raw id in it either
    assert "<datalist" in outside
    assert "per million tokens" not in outside
    assert "data_collection" not in panel
    assert SONNET in _details_text(panel)
    assert "per million tokens" in _details_text(panel)


# ── warnings: each in its condition, none outside it ─────────────────────────


def test_free_model_warning_shows_for_a_free_choice_and_not_otherwise(env: Env) -> None:
    resp = env.post(action="save", role="cover_letter_writer", model=FREE)
    assert resp.status_code == 200
    assert FREE_WARNING in _flat(resp.text)
    page = env.page()
    assert FREE_WARNING in _flat(_row_html(page, "cover_letter_writer"))
    assert FREE_WARNING not in _flat(_row_html(page, "interview_prep"))
    env.post(action="save", role="cover_letter_writer", model=SONNET)
    assert FREE_WARNING not in _flat(env.page())


def test_no_web_search_warning_for_a_research_role_on_a_model_without_search(env: Env) -> None:
    env.post(action="save", role="company_researcher", model=SONNET)
    assert NO_SEARCH_WARNING in _flat(env.row("company_researcher"))
    env.post(action="save", role="company_researcher", model=SONAR_DEEP)
    assert NO_SEARCH_WARNING not in _flat(env.row("company_researcher"))
    env.post(action="save", role="cover_letter_writer", model=SONNET)
    assert NO_SEARCH_WARNING not in _flat(env.row("cover_letter_writer"))


def test_no_web_search_warning_for_a_non_research_role_whose_default_searches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_override_file: None
) -> None:
    roles = {
        "deep_looker": _role(
            model=SONAR_DEEP, label="Deep looker", summary="Looks deeply.", group="other", use_noun="deep look"
        )
    }
    e = _make_env(tmp_path, monkeypatch, roles)
    e.post(action="save", role="deep_looker", model=SONNET)
    assert NO_SEARCH_WARNING in _flat(e.row("deep_looker"))


def test_no_warnings_on_the_shipped_defaults(env: Env) -> None:
    page = _flat(env.page())
    for warning in (FREE_WARNING, NO_SEARCH_WARNING, CUT_OFF_WARNING):
        assert warning not in page


def test_cut_off_warning_when_role_max_tokens_exceeds_the_models_max(env: Env) -> None:
    # interview_prep asks for 16384; the free model's max completion is 8192.
    env.post(action="save", role="interview_prep", model=FREE)
    assert CUT_OFF_WARNING in _flat(env.row("interview_prep"))
    env.post(action="save", role="interview_prep", model=SONNET)  # 128000 fits
    assert CUT_OFF_WARNING not in _flat(env.row("interview_prep"))


def test_cut_off_check_uses_the_transports_default_when_the_role_sets_no_max_tokens(env: Env) -> None:
    # job_scorer sets no max_tokens: the transport sends 4096, which fits the free model's 8192.
    env.post(action="save", role="job_scorer", model=FREE)
    assert CUT_OFF_WARNING not in _flat(env.row("job_scorer"))


def test_without_a_list_only_the_free_warning_can_show(env: Env) -> None:
    env.post(action="save", role="interview_prep", model=FREE)
    env.set_list(None)
    page = _flat(env.page())
    assert CUT_OFF_WARNING not in page
    assert NO_SEARCH_WARNING not in page
    assert FREE_WARNING in page


# ── GET /settings/models/{role}/panel and /row ───────────────────────────────


def test_panel_has_search_options_cost_words_and_details(env: Env) -> None:
    env.add_cost("cover_letter_writer", f"openrouter:{OPUS}", 0.40, tin=2000, tout=1000)
    resp = env.client.get("/settings/models/cover_letter_writer/panel")
    assert resp.status_code == 200
    html = resp.text
    assert re.search(r'<input[^>]*\blist="models-cover_letter_writer"', html)
    assert '<datalist id="models-cover_letter_writer">' in html
    options = _options(html)
    # Each option's value is the friendly name; its label adds the cost word and the estimate.
    # Haiku has no history: 2000 in at $0.10/M plus 1000 out at $0.50/M is $0.0007 (rates basis).
    assert options["Claude Haiku 5.5"] == "Claude Haiku 5.5 · Low cost · about 0.1¢ per prep"
    # Opus has its own history: the median of its logged calls.
    assert options["Claude Opus 5.5"] == "Claude Opus 5.5 · High cost · about 40¢ per prep"
    assert options["LFM3-1.7B (free)"] == "LFM3-1.7B (free) · Free · about 0.0¢ per prep"
    assert not any("/" in value for value in options)  # no raw id is a value
    assert "Auto Router" not in " ".join(options)  # a router is not offered: a save of it is refused
    text = _flat(html)
    for phrase in ("Details", "Advanced: paste a model id", "Use this model", "Cancel"):
        assert phrase in text
    assert len(re.findall(r"<details\b(?![^>]*\bopen\b)", html)) == 2  # both collapsed


def test_panel_option_has_no_cost_when_the_role_has_no_token_history(env: Env) -> None:
    html = env.client.get("/settings/models/cover_letter_writer/panel").text
    options = _options(html)
    assert options["Claude Haiku 5.5"] == "Claude Haiku 5.5 · Low cost"
    assert options["LFM3-1.7B (free)"] == "LFM3-1.7B (free) · Free"


def test_panel_details_show_id_prices_context_and_the_search_surcharge_note(env: Env) -> None:
    searching = _details_text(env.client.get("/settings/models/company_researcher/panel").text)
    assert SONAR in searching
    assert "$2 in / $8 out per million tokens" in searching
    assert "Web searches cost extra and aren't included above." in searching
    plain = _details_text(env.client.get("/settings/models/job_scorer/panel").text)
    assert DEEPSEEK in plain
    assert "per million tokens" in plain
    assert "Web searches cost extra" not in plain  # this model lists no per-search price


def _use_button_disabled(html: str) -> bool:
    """Whether the "Use this model" button carries the ``disabled`` attribute (not a ``disabled:`` class variant)."""
    m = re.search(r"<button\b([^>]*)>\s*Use this model", html)
    assert m is not None
    return re.search(r"\sdisabled(?=[\s=>])", m.group(1)) is not None


def test_panel_with_the_list_unavailable_disables_the_save_button(env: Env) -> None:
    env.set_list(None)
    html = env.client.get("/settings/models/cover_letter_writer/panel").text
    assert UNAVAILABLE in _flat(html)
    assert _use_button_disabled(html) is True
    assert "<option " not in html


def test_panel_with_the_list_available_leaves_the_save_button_enabled(env: Env) -> None:
    html = env.client.get("/settings/models/cover_letter_writer/panel").text
    assert _use_button_disabled(html) is False
    assert "Can't reach OpenRouter's model list" not in _flat(html)


def test_panel_and_row_for_an_unknown_role_are_400(env: Env) -> None:
    for tail in ("panel", "row"):
        resp = env.client.get(f"/settings/models/no_such_role/{tail}")
        assert resp.status_code == 400
        assert "That step doesn't exist." in _flat(resp.text)


def test_row_partial_for_cancel(env: Env) -> None:
    resp = env.client.get("/settings/models/cover_letter_writer/row")
    assert resp.status_code == 200
    assert 'id="row-cover_letter_writer"' in resp.text
    assert "<datalist" not in resp.text


# ── the podcast voice row (a fixed model from config/model_pricing.yaml) ──────

TTS_UNAVAILABLE = "Podcasts aren't available right now."


def test_the_podcast_voice_row_is_read_only_and_in_the_interview_group(env: Env) -> None:
    page = env.page()
    assert page.index(">Interview prep (each interview)<") < page.index('id="row-podcast_tts"')
    assert page.index('id="row-podcast_tts"') < page.index(">Other<")
    row = _row_html(page, "podcast_tts")
    text = _text(row)
    assert "Podcast voices" in text
    assert "Turns a podcast script into spoken audio." in text
    assert "Model: Gemini 3.1 Flash" in _flat(row)
    assert "Fixed" in text
    assert "This one can't be changed." in text
    assert "Default" not in text and "Your choice" not in text
    # no control of any kind
    for needle in ("<button", "<form", "<input", "hx-post", "hx-get", "Change", "Undo", 'id="panel-'):
        assert needle not in row, needle


def test_the_podcast_voice_row_never_shows_the_raw_model_id(env: Env) -> None:
    row = _row_html(env.page(), "podcast_tts")
    assert "gemini-3.1-flash-tts-preview" not in row
    assert "gemini-3" not in row


def test_the_podcast_voice_row_shows_the_configs_name(env: Env) -> None:
    (env.config / "model_pricing.yaml").write_text(
        "direct_models:\n  podcast_tts:\n    name: Some Other Voice\n    provider: gemini\n"
        "    model: x-1\n    input_per_mtok: 1\n    output_per_mtok: 2\n"
    )
    assert "Model: Some Other Voice" in _flat(env.row("podcast_tts"))


def test_the_podcast_voice_cost_line_has_no_estimate_before_any_podcast(env: Env) -> None:
    assert NO_ESTIMATE in _flat(env.row("podcast_tts"))


def test_the_podcast_voice_cost_line_is_the_median_of_logged_podcasts_per_interview(env: Env) -> None:
    gemini = "gemini-3.1-flash-tts-preview"
    env.add_cost("podcast_tts_deep_dive", gemini, 0.04)
    env.add_cost("podcast_tts_brief", gemini, 0.02)
    env.add_cost("podcast_tts_qa_drill", gemini, 0.06)
    assert "about 4¢ per interview" in _flat(env.row("podcast_tts"))


def test_the_podcast_voice_cost_line_ignores_other_operations_and_models(env: Env) -> None:
    gemini = "gemini-3.1-flash-tts-preview"
    env.add_cost("score", gemini, 0.5)
    env.add_cost("podcast_tts_deep_dive", "some/other-model", 0.5)
    assert NO_ESTIMATE in _flat(env.row("podcast_tts"))


def test_the_podcast_voice_cost_line_does_not_need_the_model_list(env: Env) -> None:
    env.add_cost("podcast_tts_deep_dive", "gemini-3.1-flash-tts-preview", 0.04)
    env.set_list(None)
    flat = _flat(env.row("podcast_tts"))
    assert "about 4¢ per interview" in flat
    assert "Price unavailable" not in flat


def test_the_podcast_voice_row_does_not_change_the_page_total(env: Env) -> None:
    env.add_cost("podcast_tts_deep_dive", "gemini-3.1-flash-tts-preview", 0.04)
    assert "4¢" not in _flat(env.page()).split("Interview prep (each interview)")[0]


def _break_pricing(env: Env, how: str) -> None:
    path = env.config / "model_pricing.yaml"
    if how == "missing":
        path.unlink()
    elif how == "old-shape":
        path.write_text("default:\n  input_per_mtok: 1.0\nmodels: {}\n")
    elif how == "not-utf8":
        path.write_bytes(b"\xff\xfe\x00 not utf-8")
    elif how == "huge-int-rate":
        path.write_text(
            "direct_models:\n  podcast_tts:\n    name: N\n    provider: p\n    model: m\n"
            f"    input_per_mtok: {'9' * 400}\n    output_per_mtok: 2\n"
        )
    elif how == "safe-load-raises":
        path.write_text("a: 1\n")
        env_patch = pytest.MonkeyPatch()
        env_patch.setattr(model_resolver.yaml, "safe_load", _raise_value_error)
        env.state["undo"] = env_patch
    else:  # pragma: no cover
        raise AssertionError(how)


def _raise_value_error(_text: str) -> object:
    raise ValueError("boom")


@pytest.mark.parametrize("how", ["missing", "old-shape", "not-utf8", "huge-int-rate", "safe-load-raises"])
def test_an_unusable_pricing_file_replaces_the_model_line_and_the_page_still_renders(env: Env, how: str) -> None:
    _break_pricing(env, how)
    try:
        resp = env.client.get("/settings/models/")
        assert resp.status_code == 200
        page = resp.text
        # every other row still renders
        for role in SYNTHETIC_ROLES:
            assert f'id="row-{role}"' in page
        row = _row_html(page, "podcast_tts")
        flat = _flat(row)
        assert TTS_UNAVAILABLE in flat
        assert "Model:" not in flat
        assert "Fixed" not in flat
        assert "Podcast voices" in flat
        assert "<button" not in row
    finally:
        undo = env.state.get("undo")
        if undo is not None:
            undo.undo()


def test_no_error_from_direct_model_can_fail_the_page(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    def boom(_key: str, *, config_dir: Path | None = None) -> object:
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(settings_models, "direct_model", boom)
    monkeypatch.setattr(settings_models, "log_event", lambda name, **kw: events.append((name, kw)))
    resp = env.client.get("/settings/models/")
    assert resp.status_code == 200
    for role in SYNTHETIC_ROLES:
        assert f'id="row-{role}"' in resp.text
    row = _row_html(resp.text, "podcast_tts")
    assert TTS_UNAVAILABLE in _flat(row)
    assert "secret internal detail" not in resp.text
    assert any(name == "tts_row_failed" and "RuntimeError" in str(kw) for name, kw in events), events


def test_the_podcast_voice_is_not_a_choosable_role(shipped_env: Env) -> None:
    assert "podcast_tts" not in model_resolver.choosable_roles(config_dir=shipped_env.config)
    assert 'id="row-podcast_tts"' in shipped_env.page()


def test_a_post_naming_the_podcast_voice_is_refused_for_every_action(env: Env) -> None:
    before = env.overrides_file.read_bytes() if env.overrides_file.exists() else None
    for action in ("save", "clear"):
        resp = env.post(action=action, role="podcast_tts", model=SONNET)
        assert resp.status_code == 400
        assert "That step doesn't exist." in _flat(resp.text)
    after = env.overrides_file.read_bytes() if env.overrides_file.exists() else None
    assert after == before
    assert env.lever_rows() == []


def test_the_podcast_voice_has_no_panel_or_row_partial_route(env: Env) -> None:
    for tail in ("panel", "row"):
        assert env.client.get(f"/settings/models/podcast_tts/{tail}").status_code == 400


# ── POST /settings/models/ ───────────────────────────────────────────────────


def test_save_writes_where_the_resolver_reads_and_returns_the_row(env: Env) -> None:
    resp = env.post(action="save", role="cover_letter_writer", model=SONNET)
    assert resp.status_code == 200
    assert yaml.safe_load(env.overrides_file.read_text())["overrides"] == {"cover_letter_writer": SONNET}
    resolved = model_resolver.resolve("cover_letter_writer", config_dir=env.config)
    assert (resolved.api_id, resolved.source) == (SONNET, "override")
    assert 'id="row-cover_letter_writer"' in resp.text
    assert "Your choice" in _text(resp.text)


def test_save_message_names_the_use_noun_and_the_friendly_name(env: Env) -> None:
    resp = env.post(action="save", role="cover_letter_writer", model=SONNET)
    assert "Saved. The next cover letter will use Claude Sonnet 5.5." in _flat(resp.text)
    resp = env.post(action="save", role="interview_prep", model=HAIKU)
    assert "Saved. The next interview prep will use Claude Haiku 5.5." in _flat(resp.text)


def test_save_validates_against_a_fresh_list_outside_the_write_lock(env: Env) -> None:
    held_during_fetch: list[bool] = []
    env.state["hook"] = lambda: held_during_fetch.append(model_resolver._write_lock.locked())
    env.post(action="save", role="cover_letter_writer", model=SONNET)
    assert env.state["fresh_calls"][0] is True
    assert held_during_fetch and not any(held_during_fetch)


def test_save_keeps_other_roles_overrides(env: Env) -> None:
    env.post(action="save", role="cover_letter_writer", model=SONNET)
    env.post(action="save", role="interview_prep", model=HAIKU)
    assert env.overrides() == {"cover_letter_writer": SONNET, "interview_prep": HAIKU}


def test_pasted_advanced_id_wins_over_the_picker(env: Env) -> None:
    env.post(action="save", role="cover_letter_writer", model=SONNET, model_advanced=HAIKU)
    assert env.overrides() == {"cover_letter_writer": HAIKU}


def test_the_advanced_field_alone_works_and_ids_are_trimmed(env: Env) -> None:
    env.post(action="save", role="cover_letter_writer", model="", model_advanced=f"  {HAIKU}  ")
    assert env.overrides() == {"cover_letter_writer": HAIKU}


def test_save_records_one_provenance_row(env: Env) -> None:
    env.post(action="save", role="cover_letter_writer", model=SONNET)
    assert env.lever_rows() == [("model_overrides", "settings_models", f"cover_letter_writer: default → {SONNET}")]
    env.post(action="save", role="cover_letter_writer", model=HAIKU)
    assert env.lever_rows()[-1] == ("model_overrides", "settings_models", f"cover_letter_writer: {SONNET} → {HAIKU}")
    env.post(action="clear", role="cover_letter_writer")
    assert env.lever_rows()[-1] == ("model_overrides", "settings_models", f"cover_letter_writer: {HAIKU} → default")
    assert len(env.lever_rows()) == 3


def test_provenance_hash_matches_the_file_so_the_next_scan_adds_nothing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.post(action="save", role="cover_letter_writer", model=SONNET)
    monkeypatch.setattr(config_changes._paths, "BASE", str(env.base))
    conn = sqlite3.connect(str(env.db_path))
    try:
        recorded = config_changes.detect_and_record(conn)
    finally:
        conn.close()
    assert "model_overrides" not in recorded


def test_a_failed_provenance_write_emits_an_event_and_the_save_stands(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(settings_models, "log_event", lambda name, **kw: events.append((name, kw)))

    def boom(*a: object, **k: object) -> None:
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(settings_models, "record_lever", boom)
    resp = env.post(action="save", role="cover_letter_writer", model=SONNET)
    assert resp.status_code == 200
    assert "Saved. The next cover letter will use Claude Sonnet 5.5." in _flat(resp.text)
    assert env.overrides() == {"cover_letter_writer": SONNET}
    assert [n for n, _ in events] == ["config_change_record_failed"]
    assert events[0][1]["role"] == "cover_letter_writer"


def test_an_id_not_in_the_list_is_refused_and_nothing_is_written(env: Env) -> None:
    resp = env.post(action="save", role="cover_letter_writer", model="nobody/not-a-model")
    assert resp.status_code == 200
    assert "OpenRouter doesn't offer a model with that id. Check the spelling, or pick from the list." in _flat(
        resp.text
    )
    assert not env.overrides_file.exists()
    assert env.lever_rows() == []
    assert '<datalist id="models-cover_letter_writer">' in resp.text  # the panel stays open to fix it


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ("~anthropic/claude-latest", CHANGES_EACH_TIME),
        ("openrouter/auto", CHANGES_EACH_TIME),
        (f"{SONNET}:thinking", CHANGES_EACH_TIME),
        ("", NOT_AN_ID),
    ],
)
def test_n1_rejects_are_refused_before_the_list_is_read(env: Env, bad: str, message: str) -> None:
    resp = env.post(action="save", role="cover_letter_writer", model=bad)
    assert resp.status_code == 200
    assert message in _flat(resp.text)
    assert not env.overrides_file.exists()
    assert True not in env.state["fresh_calls"]  # only the cached list, for showing the row


def test_save_while_the_list_is_unavailable_is_refused(env: Env) -> None:
    env.set_list(None)
    resp = env.post(action="save", role="cover_letter_writer", model=SONNET)
    assert resp.status_code == 200
    assert UNAVAILABLE in _flat(resp.text)
    assert not env.overrides_file.exists()
    assert env.lever_rows() == []


def test_clear_works_while_the_list_is_unavailable_and_writes_an_empty_mapping(env: Env) -> None:
    env.post(action="save", role="cover_letter_writer", model=SONNET)
    env.set_list(None)
    resp = env.post(action="clear", role="cover_letter_writer")
    assert resp.status_code == 200
    assert yaml.safe_load(env.overrides_file.read_text())["overrides"] == {}
    assert model_resolver.resolve("cover_letter_writer", config_dir=env.config).source == "default"
    assert f"Saved. The next cover letter will use the default, {OPUS}." in _flat(resp.text)
    assert re.search(r"\bDefault\b", _text(resp.text))


def test_clear_message_names_the_friendly_default_when_the_list_is_available(env: Env) -> None:
    env.post(action="save", role="cover_letter_writer", model=SONNET)
    resp = env.post(action="clear", role="cover_letter_writer")
    assert "Saved. The next cover letter will use the default, Claude Opus 5.5." in _flat(resp.text)


def test_undo_in_the_row_posts_a_clear_for_that_role(env: Env) -> None:
    env.post(action="save", role="cover_letter_writer", model=SONNET)
    m = re.search(r"<button[^>]*hx-post=\"/settings/models/\"[^>]*>\s*Undo", env.row("cover_letter_writer"))
    assert m is not None
    assert "&#34;clear&#34;" in m.group(0) or '"clear"' in m.group(0)
    assert "cover_letter_writer" in m.group(0)


def test_saving_the_shipped_default_is_stored_as_a_clear(env: Env) -> None:
    env.post(action="save", role="cover_letter_writer", model=SONNET)
    resp = env.post(action="save", role="cover_letter_writer", model=OPUS)
    assert resp.status_code == 200
    assert yaml.safe_load(env.overrides_file.read_text())["overrides"] == {}
    assert re.search(r"\bDefault\b", _text(resp.text))
    assert env.lever_rows()[-1][2] == f"cover_letter_writer: {SONNET} → default"


def test_unknown_role_is_400(env: Env) -> None:
    resp = env.post(action="save", role="no_such_role", model=SONNET)
    assert resp.status_code == 400
    assert "That step doesn't exist." in _flat(resp.text)
    assert not env.overrides_file.exists()
    assert env.post(action="clear", role="no_such_role").status_code == 400
    assert env.post(action="save", role="", model=SONNET).status_code == 400


def test_a_role_that_is_not_on_openrouter_is_not_choosable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_override_file: None
) -> None:
    roles = {
        "direct_role": SYNTHETIC_ROLES["job_scorer"].replace("openrouter:", "gemini:"),
        "job_scorer": SYNTHETIC_ROLES["job_scorer"],
    }
    e = _make_env(tmp_path, monkeypatch, roles)
    assert e.post(action="save", role="direct_role", model=SONNET).status_code == 400
    assert 'id="row-direct_role"' not in e.page()


def test_an_unknown_action_is_refused_without_a_write(env: Env) -> None:
    resp = env.post(action="frobnicate", role="cover_letter_writer", model=SONNET)
    assert resp.status_code == 400
    assert "That step doesn't exist." in _flat(resp.text)
    assert not env.overrides_file.exists()


def test_post_without_hx_request_is_403(env: Env) -> None:
    resp = env.client.post(
        "/settings/models/",
        data={"action": "save", "role": "cover_letter_writer", "model": SONNET},
        headers={"HX-Request": ""},
    )
    assert resp.status_code == 403
    assert not env.overrides_file.exists()


def test_save_over_an_unreadable_file_emits_replaced_unreadable_and_clears_the_banner(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(settings_models, "log_event", lambda name, **kw: events.append((name, kw)))
    env.config.mkdir(exist_ok=True)
    env.overrides_file.write_text("overrides: [not, a, mapping]\n")
    assert UNREADABLE_BANNER in _flat(env.page())
    resp = env.post(action="save", role="cover_letter_writer", model=SONNET)
    assert resp.status_code == 200
    assert [n for n, _ in events if n == "model_overrides_replaced_unreadable"] == [
        "model_overrides_replaced_unreadable"
    ]
    assert env.overrides() == {"cover_letter_writer": SONNET}
    assert UNREADABLE_BANNER not in _flat(env.page())


def test_a_save_over_a_readable_file_emits_no_replaced_unreadable(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(settings_models, "log_event", lambda name, **kw: events.append(name))
    env.post(action="save", role="cover_letter_writer", model=SONNET)
    env.post(action="save", role="cover_letter_writer", model=HAIKU)
    assert "model_overrides_replaced_unreadable" not in events


def test_a_clear_over_an_unreadable_file_also_emits_the_event(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(settings_models, "log_event", lambda name, **kw: events.append(name))
    env.config.mkdir(exist_ok=True)
    env.overrides_file.write_bytes(b"\xff\xfe")
    env.post(action="clear", role="cover_letter_writer")
    assert "model_overrides_replaced_unreadable" in events
    assert yaml.safe_load(env.overrides_file.read_text())["overrides"] == {}


_HOSTILE_YAML = {
    "bad_date": "overrides:\n  cover_letter_writer: 2026-13-45\n",
    "huge_int": "overrides:\n  cover_letter_writer: " + "9" * 4400 + "\n",
    "deep_nesting": "overrides: " + "[" * 1500 + "]" * 1500 + "\n",
}


@pytest.mark.parametrize("name", sorted(_HOSTILE_YAML))
def test_a_file_the_yaml_loader_chokes_on_shows_the_banner_and_a_save_repairs_it(env: Env, name: str) -> None:
    env.config.mkdir(exist_ok=True)
    env.overrides_file.write_text(_HOSTILE_YAML[name])
    resp = env.client.get("/settings/models/")
    assert resp.status_code == 200
    assert UNREADABLE_BANNER in _flat(resp.text)
    resp = env.post(action="save", role="cover_letter_writer", model=SONNET)
    assert resp.status_code == 200
    assert env.overrides() == {"cover_letter_writer": SONNET}
    assert UNREADABLE_BANNER not in _flat(env.page())


def test_a_non_utf8_role_file_does_not_break_the_page_or_a_save(env: Env) -> None:
    (env.config / "roles" / "stray.md").write_bytes(b"---\nmodel: openrouter:v/m\n---\n\xff\xfe\x00")
    assert env.post(action="save", role="cover_letter_writer", model=SONNET).status_code == 200
    resp = env.client.get("/settings/models/")
    assert resp.status_code == 200
    assert 'id="row-cover_letter_writer"' in resp.text
    assert 'id="row-stray"' not in resp.text


def test_a_write_failure_is_reported_and_leaves_no_provenance_row(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(settings_models, "log_event", lambda name, **kw: events.append((name, kw)))

    def boom(*a: object, **k: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(settings_models, "set_override", boom)
    resp = env.post(action="save", role="cover_letter_writer", model=SONNET)
    assert resp.status_code == 200
    assert "Couldn't save your choice, so nothing changed. Please try again later." in _flat(resp.text)
    assert "disk full" not in resp.text  # the detail goes to the log, not the page
    assert [(n, kw["detail"]) for n, kw in events if n == "model_override_write_failed"] == [
        ("model_override_write_failed", "disk full")
    ]
    assert env.lever_rows() == []


# ── wiring ───────────────────────────────────────────────────────────────────


def test_settings_nav_lists_models_on_other_settings_pages(env: Env) -> None:
    resp = env.client.get("/settings/spend-ceiling/")
    assert 'href="/settings/models/"' in resp.text


def test_routes_are_sync_and_carry_the_htmx_gate() -> None:
    own = [r for r in settings_models.router.routes if isinstance(r, APIRoute)]
    assert own
    for route in own:
        assert not inspect.iscoroutinefunction(route.endpoint), route.path
    gated = [
        r
        for r in top_router.routes
        if isinstance(r, APIRoute)
        and r.path.startswith("/settings/models")
        and any(d.dependency is require_htmx for d in r.dependencies)
    ]
    assert gated


# ── the picker speaks in names: a submitted name maps back to an id ──────────


def _named(model_id: str, name: str, p_in: float = 1.0, p_out: float = 2.0) -> ModelInfo:
    return _info(model_id, name, p_in, p_out)


def _two_same_name_models() -> ModelList:
    lst = _fixture_models()
    lst["acme/shared-one"] = _named("acme/shared-one", "Acme: Shared Name")
    lst["globex/shared-two"] = _named("globex/shared-two", "Globex: Shared Name")
    return lst


def test_picking_an_option_by_its_friendly_name_saves_that_models_id(env: Env) -> None:
    resp = env.post(action="save", role="cover_letter_writer", model="Claude Sonnet 5.5")
    assert resp.status_code == 200
    assert env.overrides() == {"cover_letter_writer": SONNET}
    assert "Saved. The next cover letter will use Claude Sonnet 5.5." in _flat(resp.text)
    assert env.lever_rows()[-1][2] == f"cover_letter_writer: default → {SONNET}"


def test_the_name_is_trimmed_but_matched_exactly(env: Env) -> None:
    env.post(action="save", role="cover_letter_writer", model="  Claude Sonnet 5.5  ")
    assert env.overrides() == {"cover_letter_writer": SONNET}


def test_two_models_with_one_name_get_the_vendor_added_and_each_saves_its_own_id(env: Env) -> None:
    env.set_list(_two_same_name_models())
    options = _options(env.client.get("/settings/models/cover_letter_writer/panel").text)
    assert "Shared Name (Acme)" in options
    assert "Shared Name (Globex)" in options
    assert "Shared Name" not in options  # the bare, ambiguous name is not offered
    env.post(action="save", role="cover_letter_writer", model="Shared Name (Acme)")
    assert env.overrides() == {"cover_letter_writer": "acme/shared-one"}
    env.post(action="save", role="interview_prep", model="Shared Name (Globex)")
    assert env.overrides() == {"cover_letter_writer": "acme/shared-one", "interview_prep": "globex/shared-two"}


def test_the_ambiguous_bare_name_is_refused_not_guessed(env: Env) -> None:
    env.set_list(_two_same_name_models())
    resp = env.post(action="save", role="cover_letter_writer", model="Shared Name")
    assert NOT_AN_ID in _flat(resp.text)
    assert not env.overrides_file.exists()


def _same_name_same_vendor_list() -> ModelList:
    lst = _fixture_models()
    lst["acme/twin-a"] = _named("acme/twin-a", "Acme: Twin")
    lst["acme/twin-b"] = _named("acme/twin-b", "Acme: Twin")
    return lst


def test_a_pair_that_shares_name_and_vendor_is_left_out_of_the_picker(env: Env) -> None:
    env.set_list(_same_name_same_vendor_list())
    html = env.client.get("/settings/models/cover_letter_writer/panel").text
    options = _options(html)
    assert not any("Twin" in value for value in options)
    assert not any("Twin" in label for label in options.values())
    assert not re.search(r"\(\d\)", " ".join(options))  # no numbered fallback
    assert "Claude Sonnet 5.5" in options  # the rest of the list is still offered


@pytest.mark.parametrize("typed", ["Twin", "Twin (Acme)", "Acme: Twin", "Twin (Acme) (1)", "Twin (Acme) (2)"])
def test_typing_a_still_ambiguous_name_is_refused_and_changes_nothing(env: Env, typed: str) -> None:
    env.set_list(_same_name_same_vendor_list())
    env.post(action="save", role="interview_prep", model=HAIKU)
    before = env.overrides_file.read_bytes()
    resp = env.post(action="save", role="cover_letter_writer", model=typed)
    assert resp.status_code == 200
    assert NOT_AN_ID in _flat(resp.text)
    assert env.overrides_file.read_bytes() == before
    assert len(env.lever_rows()) == 1


def test_either_ambiguous_model_is_chosen_by_pasting_its_id(env: Env) -> None:
    env.set_list(_same_name_same_vendor_list())
    env.post(action="save", role="cover_letter_writer", model="", model_advanced="acme/twin-a")
    env.post(action="save", role="interview_prep", model="acme/twin-b")
    assert env.overrides() == {"cover_letter_writer": "acme/twin-a", "interview_prep": "acme/twin-b"}


def test_a_third_same_name_model_from_another_vendor_keeps_its_vendor_name(env: Env) -> None:
    lst = _same_name_same_vendor_list()
    lst["globex/twin-c"] = _named("globex/twin-c", "Globex: Twin")
    env.set_list(lst)
    options = _options(env.client.get("/settings/models/cover_letter_writer/panel").text)
    assert "Twin (Globex)" in options  # its vendor-added name is still unique
    assert not any("Acme" in v for v in options)
    env.post(action="save", role="cover_letter_writer", model="Twin (Globex)")
    assert env.overrides() == {"cover_letter_writer": "globex/twin-c"}


def test_a_pasted_id_still_saves_from_the_search_box_and_from_advanced(env: Env) -> None:
    env.post(action="save", role="cover_letter_writer", model=HAIKU)
    assert env.overrides() == {"cover_letter_writer": HAIKU}
    env.post(action="save", role="interview_prep", model="", model_advanced=SONAR)
    assert env.overrides()["interview_prep"] == SONAR


@pytest.mark.parametrize(
    ("typed", "message"),
    [
        ("Claude Opus", NOT_AN_ID),  # a prefix of a real name
        ("claude sonnet 5.5", NOT_AN_ID),  # right name, wrong case
        ("Claude Sonnet 5.5 (Anthropic)", NOT_AN_ID),  # a vendor suffix nobody added
        ("Sonnet", NOT_AN_ID),
        ("anthropic/claude-sonnet", "OpenRouter doesn't offer a model with that id."),  # a prefix of a real id
        ("ANTHROPIC/CLAUDE-SONNET-5.5", NOT_AN_ID),  # a case-folded id is not an id (ids are lower-case)
    ],
)
def test_text_that_matches_no_option_exactly_is_refused_never_mapped_to_a_near_match(
    env: Env, typed: str, message: str
) -> None:
    env.post(action="save", role="interview_prep", model=HAIKU)  # an existing choice must survive
    before = env.overrides_file.read_bytes()
    resp = env.post(action="save", role="cover_letter_writer", model=typed)
    assert resp.status_code == 200
    assert message in _flat(resp.text)
    assert env.overrides_file.read_bytes() == before
    assert len(env.lever_rows()) == 1


def test_a_listed_id_that_fails_the_id_shape_is_refused_not_saved(env: Env) -> None:
    models = _fixture_models()
    models["Vendor/Model-X"] = _info("Vendor/Model-X", "Vendor: Odd", 1.0, 2.0)
    env.set_list(models)
    resp = env.post(action="save", role="cover_letter_writer", model="", model_advanced="Vendor/Model-X")
    assert resp.status_code == 200
    assert NOT_AN_ID in _flat(resp.text)
    assert "Saved." not in _flat(resp.text)
    assert not env.overrides_file.exists()
    assert env.lever_rows() == []


def test_a_friendly_name_while_the_list_is_unavailable_is_refused_with_the_list_message(env: Env) -> None:
    env.set_list(None)
    resp = env.post(action="save", role="cover_letter_writer", model="Claude Sonnet 5.5")
    assert UNAVAILABLE in _flat(resp.text)
    assert not env.overrides_file.exists()


def test_a_router_or_variant_name_never_resolves_to_its_id(env: Env) -> None:
    lst = _fixture_models()
    lst["openrouter/auto"] = _named("openrouter/auto", "OpenRouter: Auto Router")
    env.set_list(lst)
    assert "Auto Router" not in " ".join(_options(env.client.get("/settings/models/cover_letter_writer/panel").text))
    env.post(action="save", role="cover_letter_writer", model="Auto Router")
    assert not env.overrides_file.exists()


# ── hostile names, the banner, and the clear-the-banner swap ─────────────────

HOSTILE = "<img src=x onerror=alert(1)> \"q\" 'a' & <script>x</script>"


def test_a_hostile_model_name_is_escaped_everywhere_it_is_shown(env: Env) -> None:
    lst = _fixture_models()
    lst[OPUS] = _named(OPUS, f"Anthropic: {HOSTILE}")
    lst["evil/model"] = _named("evil/model", f"Evil: {HOSTILE} two")
    env.set_list(lst)
    page = env.page()  # the default model's name shows in the row
    panel = env.client.get("/settings/models/cover_letter_writer/panel").text
    saved = env.post(action="save", role="interview_prep", model="evil/model").text
    for markup in (page, panel, saved):
        assert "<img" not in markup
        assert "<script>x" not in markup
        assert "onerror=alert(1)>" not in markup
    assert "&lt;img src=x onerror=alert(1)&gt;" in page
    assert "&lt;img" in panel
    assert any(HOSTILE in v for v in _options(panel))  # unescaping the attribute gives the name back intact


def _banner_is_empty(markup: str) -> bool:
    m = re.search(r'<div id="models-unreadable" hx-swap-oob="true">\s*</div>', markup)
    return m is not None


def test_a_successful_save_asks_the_page_to_drop_the_unreadable_banner(env: Env) -> None:
    env.config.mkdir(exist_ok=True)
    env.overrides_file.write_text("overrides: [not, a, mapping]\n")
    page = env.page()
    assert '<div id="models-unreadable">' in page
    assert UNREADABLE_BANNER in _flat(page)
    assert _banner_is_empty(env.post(action="save", role="cover_letter_writer", model=SONNET).text)
    assert _banner_is_empty(env.post(action="clear", role="cover_letter_writer").text)


def test_a_refused_save_and_a_cancel_leave_the_banner_alone(env: Env) -> None:
    assert not _banner_is_empty(env.post(action="save", role="cover_letter_writer", model="nobody/x").text)
    assert "models-unreadable" not in env.client.get("/settings/models/cover_letter_writer/row").text


# ── free mode (#1355) ────────────────────────────────────────────────────────

FREE_MODE_ID = "vendorx/model-a:free"
FREE_MODE_ON_TEXT = "free mode is on"


def _free_mode_on(env: Env, roles: dict[str, str]) -> None:
    """Turn free mode on with ``roles`` vetted, and offer their ids in the model list."""
    (env.config / "free_models.yaml").write_text(yaml.safe_dump({"free_models": roles}), encoding="utf-8")
    model_resolver.set_free_mode(True, config_dir=env.config)
    models = dict(env.state["list"])
    for mid in set(roles.values()):
        models[mid] = _info(mid, "Vendorx: Model A (free)", 0.0, 0.0)
    env.set_list(models)


def test_free_mode_rows_say_free_mode_is_on_and_others_do_not(env: Env) -> None:
    _free_mode_on(env, {"cover_letter_writer": FREE_MODE_ID})
    covered = _text(env.row("cover_letter_writer"))
    assert FREE_MODE_ON_TEXT in covered
    assert "Model A (free)" in covered
    assert not re.search(r"\bDefault\b", covered)
    assert "Your choice" not in covered
    assert "Undo" not in covered
    assert FREE_WARNING in _flat(env.row("cover_letter_writer"))
    other = _text(env.row("interview_prep"))
    assert FREE_MODE_ON_TEXT not in other
    assert re.search(r"\bDefault\b", other)
    assert FREE_WARNING not in _flat(env.row("interview_prep"))


def test_free_mode_row_over_an_override_hides_the_override_badge(env: Env) -> None:
    env.post(action="save", role="cover_letter_writer", model=SONNET)
    _free_mode_on(env, {"cover_letter_writer": FREE_MODE_ID})
    row = _text(env.row("cover_letter_writer"))
    assert FREE_MODE_ON_TEXT in row
    assert "Your choice" not in row
    assert "Claude Sonnet 5.5" not in row


def test_build_row_marks_only_the_free_mode_source(env: Env) -> None:
    _free_mode_on(env, {"cover_letter_writer": FREE_MODE_ID})
    env.post(action="save", role="interview_prep", model=HAIKU)
    page = env.page()
    assert FREE_MODE_ON_TEXT in _text(_row_html(page, "cover_letter_writer"))
    prep = _text(_row_html(page, "interview_prep"))
    assert "Your choice" in prep
    assert FREE_MODE_ON_TEXT not in prep


@pytest.mark.parametrize("field", ["model", "model_advanced"])
def test_saving_the_free_mode_model_never_writes_it_as_an_override(env: Env, field: str) -> None:
    """The page shows the free id as current; saving it back must leave the override file alone."""
    env.post(action="save", role="cover_letter_writer", model=SONNET)
    _free_mode_on(env, {"cover_letter_writer": FREE_MODE_ID})
    assert model_resolver.resolve("cover_letter_writer", config_dir=env.config).source == "free_mode"
    before = env.overrides_file.read_bytes()
    rows_before = env.lever_rows()
    value = "Model A (free)" if field == "model" else FREE_MODE_ID
    resp = env.post(action="save", role="cover_letter_writer", **{field: value})
    assert resp.status_code == 200
    assert env.overrides_file.read_bytes() == before
    assert env.overrides() == {"cover_letter_writer": SONNET}
    assert env.lever_rows() == rows_before
    model_resolver.set_free_mode(False, config_dir=env.config)
    assert model_resolver.resolve("cover_letter_writer", config_dir=env.config).api_id == SONNET


def test_saving_the_free_mode_model_with_no_override_writes_nothing(env: Env) -> None:
    _free_mode_on(env, {"cover_letter_writer": FREE_MODE_ID})
    env.post(action="save", role="cover_letter_writer", model_advanced=FREE_MODE_ID)
    assert env.overrides() == {}
    model_resolver.set_free_mode(False, config_dir=env.config)
    assert model_resolver.resolve("cover_letter_writer", config_dir=env.config).source == "default"


def test_models_page_offers_use_free_models_when_free_mode_is_off(env: Env) -> None:
    page = env.page()
    assert re.search(r'<a [^>]*href="/settings/free-mode/\?next=models"[^>]*>\s*Use free models\s*</a>', page)
    assert "Switch back to paid models" not in page
    # No direct POST that would skip the privacy label.
    assert 'action="/settings/free-mode/on"' not in page


def test_models_page_offers_switch_back_when_free_mode_is_on(env: Env) -> None:
    _free_mode_on(env, {"cover_letter_writer": FREE_MODE_ID})
    page = env.page()
    form = re.search(r'<form [^>]*action="/settings/free-mode/off".*?</form>', page, flags=re.S)
    assert form is not None
    assert 'method="post"' in form.group(0)
    assert 'name="next" value="models"' in form.group(0)
    assert "Switch back to paid models" in _text(form.group(0))
    assert "Use free models" not in _text(page)


def test_a_free_mode_row_has_no_change_control_and_other_rows_keep_it(env: Env) -> None:
    """To change a covered row's model the operator switches back to paid models first."""
    _free_mode_on(env, {"cover_letter_writer": FREE_MODE_ID})
    page = env.page()
    covered = _row_html(page, "cover_letter_writer")
    assert "/settings/models/cover_letter_writer/panel" not in covered
    assert "Change" not in _text(covered)
    other = _row_html(page, "interview_prep")
    assert "/settings/models/interview_prep/panel" in other
    assert "Change" in _text(other)
