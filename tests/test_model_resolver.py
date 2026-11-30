"""The model resolver: operator override, else the role file's default (#1169).

Roles and ids here are synthetic. The autouse fixture in ``conftest.py`` points
the override file name at one that never exists, so each test opts in through
``real_override_file``.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from findajob.llm import model_resolver as mr
from findajob.llm.model_resolver import (
    ModelConfigError,
    ParsedModelId,
    choosable_roles,
    default_model,
    load_overrides,
    parse_model_id,
    reject_reason,
    resolve,
    set_override,
    write_overrides,
)

_REPO = Path(__file__).parent.parent


@pytest.fixture
def cfg(tmp_path: Path, real_override_file) -> Path:
    """A tmp ``config/`` dir with two openrouter roles and one direct-provider role."""
    roles = tmp_path / "config" / "roles"
    roles.mkdir(parents=True)
    (roles / "alpha.md").write_text("---\nmodel: openrouter:vendor-a/model-one\nmax_tokens: 100\n---\nBODY\n")
    (roles / "beta.md").write_text("---\nmodel: openrouter:vendor-b/model-two\n---\nBODY\n")
    (roles / "direct.md").write_text("---\nmodel: gemini:some-model\n---\nBODY\n")
    return tmp_path / "config"


@pytest.fixture
def events(monkeypatch) -> list[tuple[str, dict]]:
    got: list[tuple[str, dict]] = []
    monkeypatch.setattr(mr, "log_event", lambda name, **kw: got.append((name, kw)))
    return got


def _write(cfg: Path, text: str) -> Path:
    p = cfg / "model_overrides.yaml"
    p.write_text(text)
    return p


# ── resolve ──────────────────────────────────────────────────────────────


def test_resolve_default_when_no_file(cfg: Path) -> None:
    r = resolve("alpha", config_dir=cfg)
    assert (r.role, r.api_id, r.source) == ("alpha", "vendor-a/model-one", "default")
    assert r.log_id == "openrouter:vendor-a/model-one"


def test_resolve_override_then_default_after_clear(cfg: Path) -> None:
    _write(cfg, "overrides:\n  alpha: vendor-c/other\n")
    r = resolve("alpha", config_dir=cfg)
    assert (r.api_id, r.source) == ("vendor-c/other", "override")
    assert r.log_id == "openrouter:vendor-c/other"
    assert resolve("beta", config_dir=cfg).source == "default"

    _write(cfg, "overrides: {}\n")
    assert resolve("alpha", config_dir=cfg).api_id == "vendor-a/model-one"


def test_resolve_missing_role_raises(cfg: Path) -> None:
    with pytest.raises(ModelConfigError):
        resolve("nope", config_dir=cfg)


def test_resolve_role_without_model_line_raises(cfg: Path) -> None:
    (cfg / "roles" / "bare.md").write_text("# no frontmatter\n")
    with pytest.raises(ModelConfigError):
        resolve("bare", config_dir=cfg)


def test_default_config_dir_is_looked_up_at_call_time(tmp_path: Path, monkeypatch, real_override_file) -> None:
    base = tmp_path / "b1"
    (base / "config" / "roles").mkdir(parents=True)
    (base / "config" / "roles" / "r.md").write_text("---\nmodel: openrouter:v/one\n---\n")
    monkeypatch.setattr("findajob.paths.BASE", str(base))
    assert resolve("r").api_id == "v/one"
    base2 = tmp_path / "b2"
    (base2 / "config" / "roles").mkdir(parents=True)
    (base2 / "config" / "roles" / "r.md").write_text("---\nmodel: openrouter:v/two\n---\n")
    monkeypatch.setattr("findajob.paths.BASE", str(base2))
    assert resolve("r").api_id == "v/two"


def test_default_model_is_bare_id(cfg: Path) -> None:
    assert default_model("alpha", config_dir=cfg) == "vendor-a/model-one"
    assert default_model("nope", config_dir=cfg) is None


def test_choosable_roles_only_openrouter_defaults(cfg: Path) -> None:
    assert choosable_roles(config_dir=cfg) == ["alpha", "beta"]


# ── roles_dir ────────────────────────────────────────────────────────────


def test_roles_dir_reads_overrides_from_its_parent(cfg: Path) -> None:
    _write(cfg, "overrides:\n  alpha: vendor-c/other\n")
    r = resolve("alpha", roles_dir=cfg / "roles")
    assert (r.api_id, r.source) == ("vendor-c/other", "override")


def test_roles_dir_not_named_roles_reads_no_overrides(tmp_path: Path, real_override_file) -> None:
    d = tmp_path / "somewhere"
    d.mkdir()
    (d / "alpha.md").write_text("---\nmodel: openrouter:vendor-a/model-one\n---\n")
    (tmp_path / "model_overrides.yaml").write_text("overrides:\n  alpha: vendor-c/other\n")
    r = resolve("alpha", roles_dir=d)
    assert (r.api_id, r.source) == ("vendor-a/model-one", "default")


# ── bad overrides ────────────────────────────────────────────────────────


def test_unknown_role_and_non_openrouter_default_are_ignored_with_event(cfg: Path, events) -> None:
    _write(cfg, "overrides:\n  ghost: vendor-c/other\n  direct: vendor-c/other\n  alpha: vendor-c/ok\n")
    assert load_overrides(config_dir=cfg) == {"alpha": "vendor-c/ok"}
    ignored = {kw["role"]: kw["reason"] for name, kw in events if name == "model_override_ignored"}
    assert ignored == {"ghost": "not_choosable", "direct": "not_choosable"}


@pytest.mark.parametrize("value", ["~vendor/latest", "openrouter/free", "vendor/m:batch", "NoSlash", 5, None, ""])
def test_bad_shape_value_is_ignored(cfg: Path, events, value: object) -> None:
    _write(cfg, json.dumps({"overrides": {"alpha": value}}))
    assert load_overrides(config_dir=cfg) == {}
    assert resolve("alpha", config_dir=cfg).source == "default"
    assert any(name == "model_override_ignored" and kw["role"] == "alpha" for name, kw in events)


def test_free_suffix_is_accepted(cfg: Path) -> None:
    _write(cfg, "overrides:\n  alpha: vendor-c/other:free\n")
    assert resolve("alpha", config_dir=cfg).api_id == "vendor-c/other:free"


def test_ignored_events_fire_once_per_file_version(cfg: Path, events) -> None:
    p = _write(cfg, "overrides:\n  ghost: vendor-c/other\n")
    for _ in range(3):
        load_overrides(config_dir=cfg)
    assert [n for n, _ in events].count("model_override_ignored") == 1
    # A new file version (new mtime) reports again.
    p.write_text("overrides:\n  ghost: vendor-c/other\n")
    os.utime(p, ns=(1, p.stat().st_mtime_ns + 5_000_000_000))
    load_overrides(config_dir=cfg)
    assert [n for n, _ in events].count("model_override_ignored") == 2


@pytest.mark.parametrize("text", ["overrides: [unclosed\n", "just a string\n", "overrides: [a, b]\n", "- a\n- b\n"])
def test_unparseable_file_falls_back_to_defaults_with_event_once(cfg: Path, events, text: str) -> None:
    _write(cfg, text)
    for _ in range(3):
        assert resolve("alpha", config_dir=cfg).api_id == "vendor-a/model-one"
    assert [n for n, _ in events].count("model_overrides_unreadable") == 1


def test_empty_file_and_null_overrides_are_fine(cfg: Path, events) -> None:
    _write(cfg, "")
    assert load_overrides(config_dir=cfg) == {}
    _write(cfg, "overrides:\n")
    assert load_overrides(config_dir=cfg) == {}
    assert events == []


# ── unreadable override files ────────────────────────────────────────────


def _unreadable_events(events) -> list[str]:
    return [kw["error"] for name, kw in events if name == "model_overrides_unreadable"]


def test_non_utf8_file_means_defaults_and_one_event(cfg: Path, events) -> None:
    (cfg / "model_overrides.yaml").write_bytes(b"overrides:\n  alpha: vendor-c/x\n\xff\xfe\n")
    for _ in range(3):
        assert resolve("alpha", config_dir=cfg).api_id == "vendor-a/model-one"
    assert _unreadable_events(events) == ["UnicodeDecodeError"]
    from findajob.cost_tracking import role_model

    assert role_model("alpha", roles_dir=cfg / "roles") == "openrouter:vendor-a/model-one"


def test_set_override_writes_a_fresh_file_over_a_non_utf8_one(cfg: Path, events) -> None:
    (cfg / "model_overrides.yaml").write_bytes(b"\xff\xfe\x00garbage")
    set_override("alpha", "vendor-c/one", config_dir=cfg)
    assert load_overrides(config_dir=cfg) == {"alpha": "vendor-c/one"}
    assert resolve("alpha", config_dir=cfg).source == "override"


def test_invalid_yaml_and_non_mapping_top_level_are_reported(cfg: Path, events) -> None:
    _write(cfg, "overrides: [unclosed\n")
    assert resolve("alpha", config_dir=cfg).source == "default"
    _write(cfg, "- just\n- a list\n")
    os.utime(cfg / "model_overrides.yaml", ns=(1, 1))  # a distinct file version
    assert resolve("alpha", config_dir=cfg).source == "default"
    assert _unreadable_events(events) == ["yaml", "not_a_mapping"]


def test_a_non_utf8_role_file_breaks_only_that_role(cfg: Path, events) -> None:
    """The stray file reads like a missing role; every other role, with an override section present, works."""
    (cfg / "roles" / "stray.md").write_bytes(b"---\nmodel: openrouter:v/m\n---\n\xff\xfe\x00")
    _write(cfg, "overrides:\n  alpha: vendor-c/one\n")
    assert resolve("alpha", config_dir=cfg).api_id == "vendor-c/one"
    assert resolve("beta", config_dir=cfg).api_id == "vendor-b/model-two"
    assert mr.choosable_roles(config_dir=cfg) == ["alpha", "beta"]
    assert mr.default_model("stray", config_dir=cfg) is None
    assert mr.role_info("stray", config_dir=cfg).label == "Stray"
    with pytest.raises(ModelConfigError):
        resolve("stray", config_dir=cfg)


# Inputs that make PyYAML itself raise something other than YAMLError.
_HOSTILE_YAML = {
    "bad_date": "overrides:\n  alpha: 2026-13-45\n",
    "huge_int": "overrides:\n  alpha: " + "9" * 4400 + "\n",
    "deep_nesting": "overrides: " + "[" * 1500 + "]" * 1500 + "\n",
}


@pytest.mark.parametrize("name", sorted(_HOSTILE_YAML))
def test_any_loader_exception_means_unreadable_defaults_and_a_repairable_file(cfg: Path, events, name: str) -> None:
    _write(cfg, _HOSTILE_YAML[name])
    for _ in range(2):
        assert resolve("alpha", config_dir=cfg).api_id == "vendor-a/model-one"
        assert resolve("beta", config_dir=cfg).source == "default"
    assert mr.overrides_unreadable(config_dir=cfg) is True
    assert len(_unreadable_events(events)) == 1
    change = set_override("alpha", "vendor-c/one", config_dir=cfg)
    assert change.replaced_unreadable is True
    assert load_overrides(config_dir=cfg) == {"alpha": "vendor-c/one"}
    assert mr.overrides_unreadable(config_dir=cfg) is False


def test_non_string_override_values_from_yaml_are_ignored(cfg: Path, events) -> None:
    """A date, an int or a float under ``overrides`` is a bad entry, not a crash."""
    _write(cfg, "overrides:\n  alpha: 2026-12-01\n  beta: 5\n")
    assert load_overrides(config_dir=cfg) == {}
    assert resolve("alpha", config_dir=cfg).source == "default"
    ignored = {kw["role"]: kw["reason"] for name, kw in events if name == "model_override_ignored"}
    assert ignored == {"alpha": "shape", "beta": "shape"}
    assert mr.overrides_unreadable(config_dir=cfg) is False


def test_oserror_on_read_means_defaults_and_one_event(cfg: Path, events) -> None:
    (cfg / "model_overrides.yaml").mkdir()  # a directory where the file should be: read_text raises OSError
    for _ in range(2):
        assert resolve("alpha", config_dir=cfg).api_id == "vendor-a/model-one"
    assert _unreadable_events(events) == ["IsADirectoryError"]


# ── parse_model_id ───────────────────────────────────────────────────────


def test_parse_model_id_accepts_concrete_ids() -> None:
    assert parse_model_id("vendor-a/model-1.5_x") == ParsedModelId("vendor-a", "model-1.5_x", False)
    assert parse_model_id("vendor-a/model:free") == ParsedModelId("vendor-a", "model", True)


@pytest.mark.parametrize(
    "api_id,reason",
    [
        ("~vendor/latest", "alias"),
        ("openrouter/free", "router"),
        ("openrouter/auto", "router"),
        ("vendor/model:batch", "variant"),
        ("vendor/model:free:extra", "variant"),
        ("vendor/model:thinking", "variant"),
        ("Vendor/Model", "shape"),
        ("nodash", "shape"),
        ("a/b/c", "shape"),
        ("", "shape"),
        ("vendor/", "shape"),
        ("vendor/model\n", "shape"),
    ],
)
def test_reject_reason_codes(api_id: str, reason: str) -> None:
    assert parse_model_id(api_id) is None
    assert reject_reason(api_id) == reason


def test_reject_reason_none_for_accepted() -> None:
    assert reject_reason("vendor/model") is None
    assert reject_reason("vendor/model:free") is None


# ── write_overrides ──────────────────────────────────────────────────────


def test_write_overrides_round_trip_and_clear_keeps_file(cfg: Path) -> None:
    write_overrides({"beta": "vendor-c/two", "alpha": "vendor-c/one"}, config_dir=cfg)
    assert load_overrides(config_dir=cfg) == {"alpha": "vendor-c/one", "beta": "vendor-c/two"}
    write_overrides({}, config_dir=cfg)
    p = cfg / "model_overrides.yaml"
    assert p.exists()
    assert "overrides: {}" in p.read_text()
    assert load_overrides(config_dir=cfg) == {}


def test_write_overrides_file_mode_is_0600(cfg: Path) -> None:
    write_overrides({"alpha": "vendor-c/one"}, config_dir=cfg)
    assert ((cfg / "model_overrides.yaml").stat().st_mode & 0o777) == 0o600


def test_write_overrides_failure_leaves_old_file_and_no_temp(cfg: Path) -> None:
    write_overrides({"alpha": "vendor-c/one"}, config_dir=cfg)
    before = (cfg / "model_overrides.yaml").read_text()
    with patch.object(mr.os, "replace", side_effect=OSError("boom")), pytest.raises(OSError):
        write_overrides({"alpha": "vendor-c/two"}, config_dir=cfg)
    assert (cfg / "model_overrides.yaml").read_text() == before
    assert list(cfg.glob("*.tmp")) == []


def test_concurrent_set_override_loses_neither_change(cfg: Path) -> None:
    barrier = threading.Barrier(2)

    def _go(role: str, api_id: str) -> None:
        barrier.wait()
        for _ in range(25):
            set_override(role, api_id, config_dir=cfg)

    t1 = threading.Thread(target=_go, args=("alpha", "vendor-c/one"))
    t2 = threading.Thread(target=_go, args=("beta", "vendor-c/two"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert load_overrides(config_dir=cfg) == {"alpha": "vendor-c/one", "beta": "vendor-c/two"}


def test_set_override_none_clears_that_role_only(cfg: Path) -> None:
    write_overrides({"alpha": "vendor-c/one", "beta": "vendor-c/two"}, config_dir=cfg)
    set_override("alpha", None, config_dir=cfg)
    assert load_overrides(config_dir=cfg) == {"beta": "vendor-c/two"}
    set_override("beta", None, config_dir=cfg)
    assert (cfg / "model_overrides.yaml").exists()
    assert load_overrides(config_dir=cfg) == {}


# ── free mode (#1355) ────────────────────────────────────────────────────


def test_free_mode_on_returns_the_free_id_even_with_an_override(free_mode_on: Path, real_override_file) -> None:
    write_overrides({"alpha": "vendor-c/mine"}, config_dir=free_mode_on)
    r = resolve("alpha", config_dir=free_mode_on)
    assert (r.api_id, r.source) == ("vendorx/model-a:free", "free_mode")
    assert r.log_id == "openrouter:vendorx/model-a:free"


def test_free_mode_on_a_role_not_in_the_list_uses_override_else_default(free_mode_on: Path, real_override_file) -> None:
    assert (resolve("beta", config_dir=free_mode_on).api_id, resolve("beta", config_dir=free_mode_on).source) == (
        "vendorx/paid-model",
        "default",
    )
    write_overrides({"beta": "vendor-c/mine"}, config_dir=free_mode_on)
    r = resolve("beta", config_dir=free_mode_on)
    assert (r.api_id, r.source) == ("vendor-c/mine", "override")


def test_free_mode_off_leaves_overrides_and_defaults_unchanged(free_mode_on: Path, real_override_file) -> None:
    mr.set_free_mode(False, config_dir=free_mode_on)
    assert (resolve("alpha", config_dir=free_mode_on).api_id, resolve("alpha", config_dir=free_mode_on).source) == (
        "vendorx/paid-model",
        "default",
    )
    write_overrides({"alpha": "vendor-c/mine"}, config_dir=free_mode_on)
    r = resolve("alpha", config_dir=free_mode_on)
    assert (r.api_id, r.source) == ("vendor-c/mine", "override")


def test_free_mode_off_never_reads_the_free_list(free_mode_on: Path, events, monkeypatch) -> None:
    mr.set_free_mode(False, config_dir=free_mode_on)
    (free_mode_on / mr.FREE_MODELS_FILENAME).unlink()
    calls: list[object] = []
    monkeypatch.setattr(mr, "load_free_models", lambda **kw: calls.append(kw) or {})
    resolve("alpha", config_dir=free_mode_on)
    resolve("alpha", roles_dir=free_mode_on / "roles")
    assert calls == []
    assert [name for name, _ in events] == []


def test_free_mode_on_with_a_missing_list_reports_it_and_falls_back(free_mode_on: Path, events) -> None:
    (free_mode_on / mr.FREE_MODELS_FILENAME).unlink()
    r = resolve("alpha", config_dir=free_mode_on)
    assert (r.api_id, r.source) == ("vendorx/paid-model", "default")
    assert [name for name, _ in events] == ["free_models_unreadable"]


def test_free_mode_does_not_apply_to_a_direct_provider_role(free_mode_on: Path) -> None:
    (free_mode_on / "roles" / "direct.md").write_text("---\nmodel: gemini:some-model\n---\nBODY\n")
    (free_mode_on / mr.FREE_MODELS_FILENAME).write_text(
        "free_models:\n  direct: vendorx/model-d:free\n", encoding="utf-8"
    )
    r = resolve("direct", config_dir=free_mode_on)
    assert (r.api_id, r.source) == ("gemini:some-model", "default")


def test_free_mode_applies_through_a_roles_dir_named_roles(free_mode_on: Path) -> None:
    r = resolve("alpha", roles_dir=free_mode_on / "roles")
    assert (r.api_id, r.source) == ("vendorx/model-a:free", "free_mode")


def test_a_roles_dir_not_named_roles_reads_no_flag(free_mode_on: Path) -> None:
    other = free_mode_on / "other"
    (free_mode_on / "roles").rename(other)
    r = resolve("alpha", roles_dir=other)
    assert (r.api_id, r.source) == ("vendorx/paid-model", "default")


def test_toggling_free_mode_leaves_the_override_file_byte_identical(free_mode_on: Path, real_override_file) -> None:
    write_overrides({"alpha": "vendor-c/one", "beta": "vendor-c/two"}, config_dir=free_mode_on)
    path = free_mode_on / "model_overrides.yaml"
    before = path.read_bytes()
    mr.set_free_mode(True, config_dir=free_mode_on)
    assert resolve("alpha", config_dir=free_mode_on).source == "free_mode"
    mr.set_free_mode(False, config_dir=free_mode_on)
    assert path.read_bytes() == before
    r = resolve("alpha", config_dir=free_mode_on)
    assert (r.api_id, r.source) == ("vendor-c/one", "override")


def test_free_mode_enabled_reads_only_a_true_flag(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(mr, "FREE_MODE_FILENAME", "free_mode.yaml")
    assert mr.free_mode_enabled(tmp_path) is False  # no file
    for text, expected in [
        ("enabled: true\n", True),
        ("enabled: false\n", False),
        ("", False),
        ("enabled: yes please\n", False),
        ("enabled: 'true'\n", False),
        ("enabled: 1\n", False),
        ("- enabled\n", False),
    ]:
        (tmp_path / "free_mode.yaml").write_text(text)
        assert mr.free_mode_enabled(tmp_path) is expected, text


@pytest.mark.parametrize("content", [b"enabled: [unclosed\n", b"\xff\xfe\x00bad", b"{{{"])
def test_an_unreadable_flag_file_means_off(tmp_path: Path, monkeypatch, events, content: bytes) -> None:
    monkeypatch.setattr(mr, "FREE_MODE_FILENAME", "free_mode.yaml")
    (tmp_path / "free_mode.yaml").write_bytes(content)
    assert mr.free_mode_enabled(tmp_path) is False
    assert [name for name, _ in events] == ["free_mode_flag_unreadable"]
    assert mr.free_mode_enabled(tmp_path) is False
    assert [name for name, _ in events] == ["free_mode_flag_unreadable"]  # once per file version


def test_a_flag_path_that_is_a_directory_means_off(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(mr, "FREE_MODE_FILENAME", "free_mode.yaml")
    (tmp_path / "free_mode.yaml").mkdir()
    assert mr.free_mode_enabled(tmp_path) is False


def test_set_free_mode_writes_a_0600_file_and_off_keeps_it(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(mr, "FREE_MODE_FILENAME", "free_mode.yaml")
    path = tmp_path / "free_mode.yaml"
    mr.set_free_mode(True, config_dir=tmp_path)
    assert (path.stat().st_mode & 0o777) == 0o600
    assert yaml.safe_load(path.read_text()) == {"enabled": True}
    assert mr.free_mode_enabled(tmp_path) is True
    mr.set_free_mode(False, config_dir=tmp_path)
    assert path.exists()
    assert (path.stat().st_mode & 0o777) == 0o600
    assert yaml.safe_load(path.read_text()) == {"enabled": False}
    assert mr.free_mode_enabled(tmp_path) is False
    assert list(tmp_path.glob("*.tmp")) == []


def test_set_free_mode_failure_leaves_the_old_flag_and_no_temp(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(mr, "FREE_MODE_FILENAME", "free_mode.yaml")
    mr.set_free_mode(True, config_dir=tmp_path)
    with patch.object(mr.os, "replace", side_effect=OSError("boom")), pytest.raises(OSError):
        mr.set_free_mode(False, config_dir=tmp_path)
    assert mr.free_mode_enabled(tmp_path) is True
    assert list(tmp_path.glob("*.tmp")) == []


def test_set_free_mode_runs_under_the_write_lock(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(mr, "FREE_MODE_FILENAME", "free_mode.yaml")
    held: list[bool] = []
    real_replace = os.replace

    def _spy(src, dst):
        held.append(mr._write_lock.locked())
        real_replace(src, dst)

    monkeypatch.setattr(mr.os, "replace", _spy)
    mr.set_free_mode(True, config_dir=tmp_path)
    assert held == [True]


# ── repo hygiene (text checks, no git) ───────────────────────────────────


def test_gitignore_lists_the_override_file() -> None:
    lines = [ln.strip() for ln in (_REPO / ".gitignore").read_text().splitlines()]
    assert "config/model_overrides.yaml" in lines


def test_dockerignore_re_includes_do_not_name_the_override_file() -> None:
    lines = [ln.strip() for ln in (_REPO / ".dockerignore").read_text().splitlines()]
    reincludes = [ln for ln in lines if ln.startswith("!config/")]
    assert reincludes, "expected the deny-by-default re-include block"
    assert not any("model_overrides" in ln for ln in reincludes)
    assert "config/*" in lines


# ── the shipped roles still resolve ──────────────────────────────────────


def test_every_shipped_role_resolves_to_its_default() -> None:
    roles = sorted((_REPO / "config" / "roles").glob("*.md"))
    assert roles
    for p in roles:
        r = resolve(p.stem, roles_dir=_REPO / "config" / "roles")
        assert r.source == "default", p.stem
        assert parse_model_id(r.api_id) is not None, f"{p.stem}: shipped default {r.api_id!r} fails the id parse"


# ── overrides_unreadable / role_max_tokens (the Models page) ─────────────


@pytest.mark.parametrize(
    ("content", "unreadable"),
    [
        (None, False),  # no file
        ("", False),
        ("overrides:\n", False),
        ("overrides: {}\n", False),
        ("overrides:\n  alpha: vendor-a/model-one\n", False),
        ("overrides:\n  nobody: vendor-a/x\n", False),  # unknown role is skipped, the file is readable
        ("overrides: [a, b]\n", True),
        ("- just\n- a list\n", True),
        ("overrides: {unclosed\n", True),
        (b"\xff\xfe\x00", True),
    ],
)
def test_overrides_unreadable(cfg: Path, events, content: str | bytes | None, unreadable: bool) -> None:
    if isinstance(content, bytes):
        (cfg / "model_overrides.yaml").write_bytes(content)
    elif content is not None:
        _write(cfg, content)
    assert mr.overrides_unreadable(config_dir=cfg) is unreadable
    assert events == []  # a question about the file reports no event


def test_overrides_unreadable_agrees_with_the_loader_event(cfg: Path, events) -> None:
    _write(cfg, "overrides: [a, b]\n")
    assert mr.overrides_unreadable(config_dir=cfg) is True
    assert load_overrides(config_dir=cfg) == {}
    assert [n for n, _ in events] == ["model_overrides_unreadable"]


def test_role_max_tokens(cfg: Path) -> None:
    assert mr.role_max_tokens("alpha", config_dir=cfg) == 100
    assert mr.role_max_tokens("beta", config_dir=cfg) is None  # absent
    assert mr.role_max_tokens("missing", config_dir=cfg) is None
    (cfg / "roles" / "gamma.md").write_text("---\nmodel: openrouter:v/m\nmax_tokens: lots\n---\nB\n")
    assert mr.role_max_tokens("gamma", config_dir=cfg) is None


# ── set_override reports what it found under the lock (provenance) ───────


def test_set_override_returns_the_previous_value_and_the_unreadable_flag(cfg: Path, events) -> None:
    first = set_override("alpha", "vendor-a/model-x", config_dir=cfg)
    assert (first.previous, first.replaced_unreadable) == (None, False)
    second = set_override("alpha", "vendor-a/model-y", config_dir=cfg)
    assert (second.previous, second.replaced_unreadable) == ("vendor-a/model-x", False)
    third = set_override("alpha", None, config_dir=cfg)
    assert (third.previous, third.replaced_unreadable) == ("vendor-a/model-y", False)
    _write(cfg, "overrides: [a, b]\n")
    fourth = set_override("alpha", "vendor-a/model-z", config_dir=cfg)
    assert (fourth.previous, fourth.replaced_unreadable) == (None, True)
    assert set_override("beta", None, config_dir=cfg).replaced_unreadable is False


# ── direct_model: models called outside OpenRouter (config/model_pricing.yaml) ─


_GOOD_PRICING = """\
direct_models:
  voice:
    name: Test Voice
    provider: someprovider
    model: voice-model-1
    input_per_mtok: 1.0
    output_per_mtok: 20
"""


def _pricing(tmp_path: Path, content: str | bytes | None) -> Path:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(exist_ok=True)
    if isinstance(content, bytes):
        (cfg_dir / "model_pricing.yaml").write_bytes(content)
    elif content is not None:
        (cfg_dir / "model_pricing.yaml").write_text(content)
    return cfg_dir


def _entry_yaml(**fields: str | None) -> str:
    """A ``voice`` entry with every field valid, except as ``fields`` say (``None`` drops the field)."""
    base = {"name": "N", "provider": "p", "model": "m", "input_per_mtok": "1", "output_per_mtok": "2"}
    base.update(fields)
    lines = [f"    {k}: {v}" for k, v in base.items() if v is not None]
    return "direct_models:\n  voice:\n" + "\n".join(lines) + "\n"


class TestDirectModel:
    def test_reads_the_entry(self, tmp_path: Path) -> None:
        got = mr.direct_model("voice", config_dir=_pricing(tmp_path, _GOOD_PRICING))
        assert got == mr.DirectModel(
            name="Test Voice", provider="someprovider", model="voice-model-1", input_per_mtok=1.0, output_per_mtok=20.0
        )

    def test_the_shipped_file_has_the_tts_entry(self) -> None:
        got = mr.direct_model("podcast_tts", config_dir=_REPO / "config")
        assert got.name == "Gemini 3.1 Flash"
        assert got.provider == "gemini"
        assert got.input_per_mtok > 0 and got.output_per_mtok > 0

    def test_is_a_model_config_error(self) -> None:
        assert issubclass(mr.DirectModelUnavailable, ModelConfigError)

    def test_reads_at_call_time_with_no_cache(self, tmp_path: Path) -> None:
        cfg_dir = _pricing(tmp_path, _GOOD_PRICING)
        assert mr.direct_model("voice", config_dir=cfg_dir).model == "voice-model-1"
        (cfg_dir / "model_pricing.yaml").write_text(_GOOD_PRICING.replace("voice-model-1", "voice-model-2"))
        assert mr.direct_model("voice", config_dir=cfg_dir).model == "voice-model-2"

    @pytest.mark.parametrize(
        "content",
        [
            None,  # missing file
            b"\xff\xfe\x00bad",  # not UTF-8
            "direct_models: [unclosed\n",  # not valid YAML
            "x: !!python/object/apply:os.getcwd []\n",  # safe_load refuses it (a YAMLError)
            "[" * 5000,  # nested deeper than the parser can go: safe_load raises RecursionError
            "",  # empty
            "- a\n- b\n",  # not a mapping
            "default:\n  input_per_mtok: 1.0\nmodels: {}\n",  # the old shape
            "direct_models: []\n",  # not a mapping
            "direct_models: {}\n",  # entry missing
            "direct_models:\n  voice: text\n",  # entry is not a mapping
            _entry_yaml(name=None),
            _entry_yaml(name="''"),
            _entry_yaml(model="7"),
            _entry_yaml(input_per_mtok="'1'"),
            _entry_yaml(input_per_mtok="true"),
            _entry_yaml(output_per_mtok=".nan"),
            _entry_yaml(output_per_mtok=".inf"),
            _entry_yaml(input_per_mtok="9" * 400),  # float() raises OverflowError
            _entry_yaml(input_per_mtok="-1"),
            _entry_yaml(output_per_mtok=None),
        ],
        ids=[
            "missing-file",
            "not-utf8",
            "bad-yaml",
            "python-tag",
            "too-deeply-nested",
            "empty",
            "list",
            "old-shape",
            "section-not-a-mapping",
            "missing-entry",
            "entry-not-a-mapping",
            "no-name",
            "blank-name",
            "model-not-a-string",
            "rate-is-a-string",
            "rate-is-a-bool",
            "rate-is-nan",
            "rate-is-inf",
            "rate-is-a-huge-int",
            "rate-is-negative",
            "missing-rate",
        ],
    )
    def test_an_unusable_file_raises_the_dedicated_error(self, tmp_path: Path, content) -> None:
        cfg_dir = _pricing(tmp_path, content)
        with pytest.raises(mr.DirectModelUnavailable):
            mr.direct_model("voice", config_dir=cfg_dir)

    def test_a_too_deeply_nested_file_takes_the_recursion_error_path(self, tmp_path: Path) -> None:
        cfg_dir = _pricing(tmp_path, "[" * 5000)
        with pytest.raises(mr.DirectModelUnavailable) as caught:
            mr.direct_model("voice", config_dir=cfg_dir)
        assert isinstance(caught.value.__cause__, RecursionError)

    def test_a_huge_integer_rate_takes_the_overflow_path_and_is_unusable(self, tmp_path: Path) -> None:
        assert mr._rate(10**400) is None
        cfg_dir = _pricing(tmp_path, _entry_yaml(output_per_mtok="9" * 400))
        with pytest.raises(mr.DirectModelUnavailable):
            mr.direct_model("voice", config_dir=cfg_dir)

    def test_any_unexpected_error_while_reading_the_entry_is_the_dedicated_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg_dir = _pricing(tmp_path, _GOOD_PRICING)

        def boom(_value: object) -> float:
            raise RuntimeError("unexpected")

        monkeypatch.setattr(mr, "_rate", boom)
        with pytest.raises(mr.DirectModelUnavailable):
            mr.direct_model("voice", config_dir=cfg_dir)

    def test_a_safe_load_that_raises_a_non_yaml_error_is_turned_into_the_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg_dir = _pricing(tmp_path, _GOOD_PRICING)

        def boom(_text: str) -> object:
            raise ValueError("bad timestamp")

        monkeypatch.setattr(mr.yaml, "safe_load", boom)
        with pytest.raises(mr.DirectModelUnavailable):
            mr.direct_model("voice", config_dir=cfg_dir)

    def test_an_unreadable_path_raises_the_error(self, tmp_path: Path) -> None:
        cfg_dir = _pricing(tmp_path, None)
        (cfg_dir / "model_pricing.yaml").mkdir()  # reading a directory raises OSError
        with pytest.raises(mr.DirectModelUnavailable):
            mr.direct_model("voice", config_dir=cfg_dir)

    def test_a_direct_model_is_never_a_choosable_role(self) -> None:
        roles = choosable_roles(config_dir=_REPO / "config")
        assert "podcast_tts" not in roles
