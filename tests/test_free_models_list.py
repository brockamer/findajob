"""The shipped list of free models and its loaders (#1355).

Ids in the synthetic tests are fake (``vendorx/...``); the shipped-file tests
load the real ``config/free_models.yaml``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from findajob.llm import model_resolver as mr
from findajob.llm.model_resolver import (
    FREE_MODE_REQUIRED_ROLES,
    choosable_roles,
    load_free_fallbacks,
    load_free_models,
    load_paid_only,
    load_reasoning_off,
    parse_model_id,
)

_REPO = Path(__file__).parent.parent
_SHIPPED = _REPO / "config"
_ROLES = ("alpha", "beta", "gamma")


@pytest.fixture
def events(monkeypatch) -> list[tuple[str, dict]]:
    got: list[tuple[str, dict]] = []
    monkeypatch.setattr(mr, "log_event", lambda name, **kw: got.append((name, kw)))
    return got


@pytest.fixture
def cfg(tmp_path: Path) -> Path:
    """A tmp ``config/`` dir with three openrouter roles."""
    roles = tmp_path / "config" / "roles"
    roles.mkdir(parents=True)
    for role in _ROLES:
        (roles / f"{role}.md").write_text("---\nmodel: openrouter:vendorx/paid-model\n---\nBODY\n")
    return tmp_path / "config"


def _write(cfg: Path, body: object) -> None:
    text = body if isinstance(body, str) else yaml.safe_dump(body)
    (cfg / "free_models.yaml").write_text(text, encoding="utf-8")


# ── free_models ──────────────────────────────────────────────────────────


def test_valid_entries_load(cfg: Path, events) -> None:
    _write(cfg, {"free_models": {"alpha": "vendorx/model-a:free", "beta": "vendorx/model-b:free"}})
    assert load_free_models(config_dir=cfg) == {"alpha": "vendorx/model-a:free", "beta": "vendorx/model-b:free"}
    assert events == []


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("openrouter/free", "router"),
        ("~vendorx/model-a:free", "alias"),
        ("vendorx/model-a:beta", "variant"),
        ("vendorx/model-a", "not_free"),
        ("not an id", "shape"),
        (42, "shape"),
    ],
)
def test_refused_ids_are_skipped_with_an_event(cfg: Path, events, value: object, reason: str) -> None:
    _write(cfg, {"free_models": {"alpha": value, "beta": "vendorx/model-b:free"}})
    assert load_free_models(config_dir=cfg) == {"beta": "vendorx/model-b:free"}
    refused = [kw for name, kw in events if name == "free_model_refused"]
    assert [(kw["role"], kw["reason"]) for kw in refused] == [("alpha", reason)]


def test_a_role_that_is_not_choosable_is_refused(cfg: Path, events) -> None:
    _write(cfg, {"free_models": {"nonesuch": "vendorx/model-a:free", "alpha": "vendorx/model-a:free"}})
    assert load_free_models(config_dir=cfg) == {"alpha": "vendorx/model-a:free"}
    refused = {kw["role"]: kw["reason"] for name, kw in events if name == "free_model_refused"}
    assert refused == {"nonesuch": "not_choosable"}


def test_refusal_events_fire_once_per_file_version(cfg: Path, events) -> None:
    _write(cfg, {"free_models": {"alpha": "openrouter/free"}})
    load_free_models(config_dir=cfg)
    load_free_models(config_dir=cfg)
    assert [n for n, _ in events].count("free_model_refused") == 1


@pytest.mark.parametrize("text", [None, "free_models: [unclosed", "- a\n- b\n", "free_models: [x]\n"])
def test_a_missing_or_unreadable_file_gives_empty_and_one_event(cfg: Path, events, text: str | None) -> None:
    if text is not None:
        _write(cfg, text)
    assert load_free_models(config_dir=cfg) == {}
    assert load_free_models(config_dir=cfg) == {}
    assert [n for n, _ in events].count("free_models_unreadable") == 1


def test_a_non_utf8_file_is_unreadable(cfg: Path, events) -> None:
    (cfg / "free_models.yaml").write_bytes(b"\xff\xfe\x80")
    assert load_free_models(config_dir=cfg) == {}
    assert [n for n, _ in events].count("free_models_unreadable") == 1


def test_an_empty_file_loads_nothing_without_an_event(cfg: Path, events) -> None:
    _write(cfg, "")
    assert load_free_models(config_dir=cfg) == {}
    assert load_paid_only(config_dir=cfg) == frozenset()
    assert events == []


# ── paid_only ────────────────────────────────────────────────────────────


def test_paid_only_loads_known_roles_and_refuses_the_rest(cfg: Path, events) -> None:
    _write(cfg, {"free_models": {"alpha": "vendorx/model-a:free"}, "paid_only": ["beta", "nonesuch"]})
    assert load_paid_only(config_dir=cfg) == frozenset({"beta"})
    refused = [(kw["role"], kw["reason"]) for name, kw in events if name == "free_model_refused"]
    assert refused == [("nonesuch", "not_choosable")]
    # the paid_only list never changes resolution
    assert load_free_models(config_dir=cfg) == {"alpha": "vendorx/model-a:free"}


def test_paid_only_missing_key_is_empty(cfg: Path) -> None:
    _write(cfg, {"free_models": {"alpha": "vendorx/model-a:free"}})
    assert load_paid_only(config_dir=cfg) == frozenset()


# ── reasoning_off ────────────────────────────────────────────────────────


def test_reasoning_off_keeps_only_roles_in_free_models(cfg: Path, events) -> None:
    _write(
        cfg,
        {
            "free_models": {"alpha": "vendorx/model-a:free", "beta": "openrouter/free"},
            "reasoning_off": ["alpha", "beta", "gamma"],
        },
    )
    assert load_reasoning_off(config_dir=cfg) == frozenset({"alpha"})
    refused = {(kw["role"], kw["reason"]) for name, kw in events if name == "free_model_refused"}
    assert ("beta", "reasoning_off_not_free") in refused
    assert ("gamma", "reasoning_off_not_free") in refused


# ── fallbacks ────────────────────────────────────────────────────────────


def test_fallbacks_load(cfg: Path, events) -> None:
    _write(
        cfg,
        {
            "free_models": {"alpha": "vendorx/model-a:free"},
            "fallbacks": {"alpha": "vendorx/model-b:free"},
        },
    )
    assert load_free_fallbacks(config_dir=cfg) == {"alpha": "vendorx/model-b:free"}
    assert events == []


def test_fallbacks_are_refused_for_bad_ids_other_roles_and_the_primary(cfg: Path, events) -> None:
    _write(
        cfg,
        {
            "free_models": {"alpha": "vendorx/model-a:free", "beta": "vendorx/model-b:free"},
            "fallbacks": {
                "alpha": "vendorx/model-a:free",  # same as primary
                "gamma": "vendorx/model-c:free",  # gamma has no primary
                "beta": "vendorx/model-b",  # not free
            },
        },
    )
    assert load_free_fallbacks(config_dir=cfg) == {}
    refused = {kw["role"]: kw["reason"] for name, kw in events if name == "free_model_refused"}
    assert refused == {
        "alpha": "fallback_same_as_primary",
        "gamma": "fallback_not_free_role",
        "beta": "not_free",
    }


# ── the shipped file ─────────────────────────────────────────────────────


def test_required_roles_are_the_triage_prep_and_interview_roles() -> None:
    assert FREE_MODE_REQUIRED_ROLES == frozenset(
        {
            "job_scorer",
            "company_researcher",
            "fit_analyst",
            "briefing_writer",
            "resume_tailor",
            "resume_change_reviewer",
            "cover_letter_writer",
            "recruiter_critic",
            "outreach_drafter",
            "onboarding_interviewer",
            "voice_processor",
        }
    )


def test_shipped_file_loads_without_a_refusal(events) -> None:
    free = load_free_models(config_dir=_SHIPPED)
    load_paid_only(config_dir=_SHIPPED)
    load_reasoning_off(config_dir=_SHIPPED)
    fallbacks = load_free_fallbacks(config_dir=_SHIPPED)
    assert free
    assert events == []
    for value in [*free.values(), *fallbacks.values()]:
        parsed = parse_model_id(value)
        assert parsed is not None and parsed.free
        assert not value.startswith("openrouter/")


def test_shipped_file_covers_every_required_role_exactly_once() -> None:
    free = set(load_free_models(config_dir=_SHIPPED))
    paid = set(load_paid_only(config_dir=_SHIPPED))
    assert not free & paid, "a role is both free and paid_only"
    assert free | paid == set(FREE_MODE_REQUIRED_ROLES)
    assert (free | paid) <= set(choosable_roles(config_dir=_SHIPPED))


def test_shipped_reasoning_off_and_fallbacks_are_subsets_of_free_models() -> None:
    free = set(load_free_models(config_dir=_SHIPPED))
    raw = yaml.safe_load((_SHIPPED / "free_models.yaml").read_text(encoding="utf-8"))
    assert set(raw["reasoning_off"]) <= free
    assert set(raw["fallbacks"]) <= free
    assert set(load_reasoning_off(config_dir=_SHIPPED)) == set(raw["reasoning_off"])
    assert load_free_fallbacks(config_dir=_SHIPPED) == raw["fallbacks"]
    assert set(raw) == {"free_models", "paid_only", "fallbacks", "reasoning_off"}


def test_shipped_file_is_dated() -> None:
    first = (_SHIPPED / "free_models.yaml").read_text(encoding="utf-8").splitlines()[:6]
    assert any(ln.startswith("# verified against /api/v1/models on 20") for ln in first)


# ── how the file reaches the image ───────────────────────────────────────


def test_dockerignore_re_includes_the_list_and_not_the_flag_file() -> None:
    lines = [ln.strip() for ln in (_REPO / ".dockerignore").read_text().splitlines()]
    reincludes = [ln for ln in lines if ln.startswith("!config/")]
    assert "!config/free_models.yaml" in reincludes
    assert not any("free_mode.yaml" in ln for ln in reincludes)
    assert not any("free_mode" in ln and "free_models" not in ln for ln in reincludes)
    assert "config/*" in lines


def test_gitignore_lists_the_flag_file() -> None:
    lines = [ln.strip() for ln in (_REPO / ".gitignore").read_text().splitlines()]
    assert "config/free_mode.yaml" in lines
    assert "config/free_models.yaml" not in lines  # the vetted list is tracked
    assert not Path("free_mode.yaml").match("*.example")


# ── the conftest fixtures ────────────────────────────────────────────────


def test_free_mode_flag_file_name_is_pointed_at_an_absent_file_by_default() -> None:
    assert mr.FREE_MODELS_FILENAME == "free_models.yaml"
    assert mr.FREE_MODE_FILENAME == "free_mode.absent.yaml"


def test_pause_file_defaults_to_tmp_path_not_the_real_base(tmp_path: Path) -> None:
    from findajob.llm import free_mode

    assert free_mode._pause_path(None) == tmp_path / free_mode.PAUSE_RELPATH
    assert free_mode._pause_path(tmp_path / "x") == tmp_path / "x" / free_mode.PAUSE_RELPATH


def test_free_mode_on_writes_a_config_dir_the_loaders_read(free_mode_on: Path, events) -> None:
    assert mr.FREE_MODE_FILENAME == "free_mode.yaml"
    assert (free_mode_on / mr.FREE_MODE_FILENAME).read_text() == "enabled: true\n"
    assert choosable_roles(config_dir=free_mode_on) == ["alpha", "beta"]
    assert load_free_models(config_dir=free_mode_on) == {"alpha": "vendorx/model-a:free"}
    assert load_paid_only(config_dir=free_mode_on) == frozenset({"beta"})
    assert events == []
