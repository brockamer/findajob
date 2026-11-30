"""Tests for findajob.openrouter_models (#1169).

The client reads OpenRouter's public model list (``GET /api/v1/models``) so the
Models settings page can validate a chosen id and show prices.

``tests/fixtures/llm/openrouter_models_list.json`` was recorded from the live
endpoint on 2026-11-29 and trimmed to 10 real entries with every field kept:
the six models the shipped roles default to, one Anthropic alternative
(claude-haiku-5.5), one other-vendor alternative (openai/gpt-6.2-astra), one real
``:free`` entry, and ``openrouter/auto`` (a router with ``-1`` prices and no
token limits, which the client must drop). The live list held no entry with
non-numeric prices and none without text output, so those two cases are built
in the tests from copies of real entries.

When a shipped role default changes, record the fixture again.

No test touches the network: ``urlopen`` is monkeypatched in each one, and an
autouse fixture resets the in-process cache and the fake clock.
"""

from __future__ import annotations

import copy
import http.client
import io
import json
import math
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError

import pytest

from findajob import openrouter_models as om
from findajob.llm.model_resolver import choosable_roles, default_model, parse_model_id
from findajob.openrouter_models import fetch_models, reset_cache_for_tests

FIXTURE = Path(__file__).parent / "fixtures" / "llm" / "openrouter_models_list.json"
REPO_ROLES = Path(__file__).resolve().parents[1] / "config"
_REAL_FETCH = om._fetch  # captured at import, before conftest's autouse fixture replaces it


def _fixture_body() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class _FakeResp:
    def __init__(self, body: bytes) -> None:
        self._buf = io.BytesIO(body)
        self.read_sizes: list[int | None] = []

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self, n: int | None = None) -> bytes:
        self.read_sizes.append(n)
        return self._buf.read() if n is None else self._buf.read(n)


class _Net:
    """Counts urlopen calls and serves a queue of bodies or exceptions."""

    def __init__(self, *responses: bytes | BaseException) -> None:
        self.responses = list(responses)
        self.calls = 0
        self.last_resp: _FakeResp | None = None
        self.last_timeout: float | None = None

    def __call__(self, req: object, timeout: float | None = None) -> _FakeResp:
        self.calls += 1
        self.last_timeout = timeout
        item = self.responses[min(self.calls, len(self.responses)) - 1]
        if isinstance(item, BaseException):
            raise item
        self.last_resp = _FakeResp(item)
        return self.last_resp


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    reset_cache_for_tests()
    monkeypatch.setattr(om, "_fetch", _REAL_FETCH)  # conftest stubs it for every other test
    clock = _Clock()
    monkeypatch.setattr(om, "_now", clock)

    def _no_network(*a: object, **k: object) -> None:
        raise AssertionError("a test reached the real network")

    monkeypatch.setattr(om.urllib.request, "urlopen", _no_network)
    yield clock
    reset_cache_for_tests()


def _serve(monkeypatch: pytest.MonkeyPatch, *responses: bytes | BaseException) -> _Net:
    net = _Net(*responses)
    monkeypatch.setattr(om.urllib.request, "urlopen", net)
    return net


def _entry(model_id: str) -> dict[str, Any]:
    for m in _fixture_body()["data"]:
        if m["id"] == model_id:
            return copy.deepcopy(m)
    raise KeyError(model_id)


def _body(*entries: dict[str, Any]) -> bytes:
    return json.dumps({"data": list(entries)}).encode()


# --- parsing -------------------------------------------------------------


def test_parses_fixture_prices_per_million_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, FIXTURE.read_bytes())
    models = fetch_models()
    assert models is not None
    raw = {m["id"]: m for m in _fixture_body()["data"]}
    sonnet = models["anthropic/claude-sonnet-5.5"]
    assert sonnet.input_per_mtok == float(raw[sonnet.id]["pricing"]["prompt"]) * 1e6
    assert sonnet.output_per_mtok == float(raw[sonnet.id]["pricing"]["completion"]) * 1e6
    assert sonnet.input_per_mtok == pytest.approx(2.0)
    assert sonnet.output_per_mtok == pytest.approx(10.0)
    assert sonnet.name == raw[sonnet.id]["name"]  # exactly as the list gives it
    assert sonnet.context_length == raw[sonnet.id]["context_length"]
    assert sonnet.max_completion_tokens == raw[sonnet.id]["top_provider"]["max_completion_tokens"]


def test_every_kept_fixture_entry_prices_from_its_own_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, FIXTURE.read_bytes())
    models = fetch_models()
    assert models is not None
    for raw in _fixture_body()["data"]:
        if raw["id"] not in models:
            continue
        m = models[raw["id"]]
        assert m.input_per_mtok == float(raw["pricing"]["prompt"]) * 1e6
        assert m.output_per_mtok == float(raw["pricing"]["completion"]) * 1e6


def test_router_with_negative_prices_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, FIXTURE.read_bytes())
    models = fetch_models()
    assert models is not None
    assert "openrouter/auto" not in models  # real entry: prompt/completion are "-1"
    assert "liquid/lfm-3-1.7b:free" in models  # zero is a valid price
    assert models["liquid/lfm-3-1.7b:free"].input_per_mtok == 0.0


def test_missing_max_completion_tokens_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    e = _entry("deepseek/deepseek-v3.2")
    e["top_provider"]["max_completion_tokens"] = None
    _serve(monkeypatch, _body(e))
    models = fetch_models()
    assert models is not None
    assert models["deepseek/deepseek-v3.2"].max_completion_tokens is None


def test_missing_top_provider_keeps_the_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    e = _entry("deepseek/deepseek-v3.2")
    del e["top_provider"]
    _serve(monkeypatch, _body(e))
    models = fetch_models()
    assert models is not None
    assert models["deepseek/deepseek-v3.2"].max_completion_tokens is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda e: e["pricing"].update(prompt="free"),
        lambda e: e["pricing"].update(completion=None),
        lambda e: e["pricing"].update(prompt="-0.5"),
        lambda e: e["pricing"].update(prompt="nan"),
        lambda e: e["pricing"].update(completion="inf"),
        lambda e: e["pricing"].pop("prompt"),
        lambda e: e.pop("pricing"),
        lambda e: e.update(pricing="cheap"),
        lambda e: e.update(id=None),
        lambda e: e.update(id=42),
        lambda e: e.update(id=""),
        lambda e: e["architecture"].update(output_modalities=["image"]),
        lambda e: e["architecture"].update(output_modalities=[]),
    ],
)
def test_bad_entries_are_dropped_and_good_ones_kept(monkeypatch: pytest.MonkeyPatch, mutate: Any) -> None:
    bad = _entry("anthropic/claude-haiku-5.5")
    mutate(bad)
    good = _entry("deepseek/deepseek-v3.2")
    _serve(monkeypatch, _body(bad, "not an object", None, good))  # type: ignore[arg-type]
    models = fetch_models()
    assert models is not None
    assert list(models) == ["deepseek/deepseek-v3.2"]


def test_entry_without_architecture_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    e = _entry("deepseek/deepseek-v3.2")
    del e["architecture"]
    _serve(monkeypatch, _body(e))
    models = fetch_models()
    assert models is not None and "deepseek/deepseek-v3.2" in models


def test_text_plus_image_output_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    e = _entry("openai/gpt-6.2-astra")
    e["architecture"]["output_modalities"] = ["image", "text"]
    _serve(monkeypatch, _body(e))
    models = fetch_models()
    assert models is not None and "openai/gpt-6.2-astra" in models


def test_duplicate_id_keeps_the_first(monkeypatch: pytest.MonkeyPatch) -> None:
    a = _entry("deepseek/deepseek-v3.2")
    b = _entry("deepseek/deepseek-v3.2")
    b["pricing"]["prompt"] = "0.5"
    _serve(monkeypatch, _body(a, b))
    models = fetch_models()
    assert models is not None
    assert models["deepseek/deepseek-v3.2"].input_per_mtok == pytest.approx(0.26)


def test_has_web_search_follows_supported_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, FIXTURE.read_bytes())
    models = fetch_models()
    assert models is not None
    # Only the sonar models list web_search_options. The price in
    # pricing.web_search is a per-search plugin price any model can use
    # (anthropic and google rows carry one), so it is not the signal.
    assert models["perplexity/sonar-deep-research"].has_web_search is True
    assert models["perplexity/sonar-reasoning-pro"].has_web_search is True
    for other in (
        "anthropic/claude-opus-5.5",
        "anthropic/claude-sonnet-5.5",
        "deepseek/deepseek-v3.2",
        "google/gemini-3-flash-preview",
    ):
        assert models[other].has_web_search is False, other


@pytest.mark.parametrize(
    "params, expected",
    [
        (["tools", "web_search_options"], True),
        (["tools"], False),
        ([], False),
        (None, False),
        ("web_search_options", False),  # a string is not a list of parameters
    ],
)
def test_has_web_search_edge_values(monkeypatch: pytest.MonkeyPatch, params: Any, expected: bool) -> None:
    e = _entry("deepseek/deepseek-v3.2")
    e["supported_parameters"] = params
    _serve(monkeypatch, _body(e))
    models = fetch_models()
    assert models is not None
    assert models["deepseek/deepseek-v3.2"].has_web_search is expected


def test_missing_supported_parameters_means_no_web_search(monkeypatch: pytest.MonkeyPatch) -> None:
    e = _entry("deepseek/deepseek-v3.2")
    del e["supported_parameters"]
    _serve(monkeypatch, _body(e))
    models = fetch_models()
    assert models is not None
    assert models["deepseek/deepseek-v3.2"].has_web_search is False


def test_web_search_price_per_request_is_parsed_separately(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, FIXTURE.read_bytes())
    models = fetch_models()
    assert models is not None
    assert models["perplexity/sonar-reasoning-pro"].web_search_price_per_request == 0.005
    assert models["anthropic/claude-sonnet-5.5"].web_search_price_per_request == 0.01  # priced, yet no built-in search
    assert models["deepseek/deepseek-v3.2"].web_search_price_per_request is None  # no such price key


@pytest.mark.parametrize("value", ["junk", None, "-1", "nan", "inf", [], True])
def test_unusable_web_search_price_is_none(monkeypatch: pytest.MonkeyPatch, value: Any) -> None:
    e = _entry("deepseek/deepseek-v3.2")
    e["pricing"]["web_search"] = value
    _serve(monkeypatch, _body(e))
    models = fetch_models()
    assert models is not None  # a bad optional price never drops the model
    assert models["deepseek/deepseek-v3.2"].web_search_price_per_request is None


def test_zero_web_search_price_is_kept_as_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    e = _entry("deepseek/deepseek-v3.2")
    e["pricing"]["web_search"] = "0"
    _serve(monkeypatch, _body(e))
    models = fetch_models()
    assert models is not None
    assert models["deepseek/deepseek-v3.2"].web_search_price_per_request == 0.0


# --- failure: always None ------------------------------------------------


@pytest.mark.parametrize(
    "failure",
    [
        b"<html>not json</html>",
        b"\xff\xfe\x00bad",
        b"[]",
        b"null",
        b'{"data": "nope"}',
        b'{"data": null}',
        b'{"models": []}',
        HTTPError("https://openrouter.ai/api/v1/models", 503, "down", {}, None),  # type: ignore[arg-type]
        URLError("dns"),
        TimeoutError(),
        OSError("reset"),
    ],
)
def test_failures_return_none(monkeypatch: pytest.MonkeyPatch, failure: bytes | BaseException) -> None:
    _serve(monkeypatch, failure)
    assert fetch_models() is None


def test_short_read_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """http.client.IncompleteRead is not an OSError; it must still fail closed."""

    class _Short(_FakeResp):
        def read(self, n: int | None = None) -> bytes:
            raise http.client.IncompleteRead(b"{", 100)

    def fake(req: object, timeout: float | None = None) -> _Short:
        return _Short(b"")

    monkeypatch.setattr(om.urllib.request, "urlopen", fake)
    assert fetch_models() is None


def test_overflowing_integer_price_drops_the_entry_not_the_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """float(10**400) raises OverflowError; one such entry must not fail the whole list."""
    huge = b"1" + b"0" * 400
    bad = b'{"id": "x/huge", "pricing": {"prompt": ' + huge + b', "completion": 1}}'
    good = json.dumps(_entry("deepseek/deepseek-v3.2")).encode()
    _serve(monkeypatch, b'{"data": [' + bad + b", " + good + b"]}")
    models = fetch_models()
    assert models is not None
    assert list(models) == ["deepseek/deepseek-v3.2"]


def test_overflowing_web_search_price_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    e = _entry("deepseek/deepseek-v3.2")
    e["pricing"]["web_search"] = 10**400
    _serve(monkeypatch, _body(e))
    models = fetch_models()
    assert models is not None
    assert models["deepseek/deepseek-v3.2"].web_search_price_per_request is None


def test_integer_over_the_int_string_limit_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """json.loads raises a plain ValueError for an int of more than 4300 digits, anywhere in the body."""
    entry = json.dumps(_entry("deepseek/deepseek-v3.2")).encode()
    body = b'{"junk": ' + b"9" * 5000 + b', "data": [' + entry + b"]}"
    _serve(monkeypatch, body)
    assert fetch_models() is None


@pytest.mark.parametrize("field", ["prompt", "completion"])
def test_price_that_overflows_when_scaled_to_per_million_drops_the_entry(
    monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    """float("1e305") is finite, but times 1e6 it is infinity."""
    bad = _entry("anthropic/claude-haiku-5.5")
    bad["pricing"][field] = "1e305"
    good = _entry("deepseek/deepseek-v3.2")
    _serve(monkeypatch, _body(bad, good))
    models = fetch_models()
    assert models is not None
    assert list(models) == ["deepseek/deepseek-v3.2"]


def test_huge_finite_web_search_price_is_kept_finite(monkeypatch: pytest.MonkeyPatch) -> None:
    """The per-request price is not scaled, so a finite value stays finite and never becomes inf."""
    e = _entry("deepseek/deepseek-v3.2")
    e["pricing"]["web_search"] = "1e305"
    _serve(monkeypatch, _body(e))
    models = fetch_models()
    assert models is not None
    price = models["deepseek/deepseek-v3.2"].web_search_price_per_request
    assert price is not None and math.isfinite(price)


def test_over_cap_body_returns_none_and_the_read_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    filler = "x" * (om._MAX_BYTES + 10)
    net = _serve(monkeypatch, json.dumps({"data": [], "pad": filler}).encode())
    assert fetch_models() is None
    assert net.last_resp is not None
    assert all(n is not None and n <= om._MAX_BYTES + 1 for n in net.last_resp.read_sizes)


def test_body_exactly_at_the_cap_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    prefix = b'{"data": [], "pad": "'
    suffix = b'"}'
    pad = b"x" * (om._MAX_BYTES - len(prefix) - len(suffix))
    _serve(monkeypatch, prefix + pad + suffix)
    models = fetch_models()
    assert models == {}


def test_empty_data_list_is_an_empty_list_not_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, b'{"data": []}')
    assert fetch_models() == {}


def test_request_uses_a_fixed_https_url_a_timeout_and_no_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake(req: Any, timeout: float | None = None) -> _FakeResp:
        seen["url"] = req.full_url
        seen["headers"] = {k.lower(): v for k, v in req.header_items()}
        seen["timeout"] = timeout
        return _FakeResp(b'{"data": []}')

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-not-sent")
    monkeypatch.setattr(om.urllib.request, "urlopen", fake)
    fetch_models()
    assert seen["url"] == "https://openrouter.ai/api/v1/models"
    assert seen["timeout"] == 10.0
    assert "authorization" not in seen["headers"]


def test_fetch_never_writes_to_disk(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    _serve(monkeypatch, FIXTURE.read_bytes())
    assert fetch_models() is not None
    assert list(tmp_path.iterdir()) == []


# --- cache ---------------------------------------------------------------


def test_success_is_cached_for_one_hour(monkeypatch: pytest.MonkeyPatch, _isolate: _Clock) -> None:
    net = _serve(monkeypatch, FIXTURE.read_bytes())
    first = fetch_models()
    _isolate.t += 3599
    assert fetch_models() is first
    assert net.calls == 1
    _isolate.t += 2  # now 3601 s after the fetch
    assert fetch_models() is not None
    assert net.calls == 2


def test_failure_is_cached_for_sixty_seconds(monkeypatch: pytest.MonkeyPatch, _isolate: _Clock) -> None:
    net = _serve(monkeypatch, URLError("down"), FIXTURE.read_bytes())
    assert fetch_models() is None
    _isolate.t += 59
    assert fetch_models() is None
    assert net.calls == 1
    _isolate.t += 2  # 61 s
    assert fetch_models() is not None  # retried and recovered
    assert net.calls == 2


def test_fresh_bypasses_the_cache_and_refills_it(monkeypatch: pytest.MonkeyPatch) -> None:
    net = _serve(monkeypatch, FIXTURE.read_bytes(), b'{"data": []}')
    assert fetch_models() is not None
    assert fetch_models(fresh=True) == {}
    assert net.calls == 2
    assert fetch_models() == {}  # the fresh result is what is cached now
    assert net.calls == 2


def test_fresh_after_a_cached_failure_retries_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    net = _serve(monkeypatch, URLError("down"), FIXTURE.read_bytes())
    assert fetch_models() is None
    assert fetch_models(fresh=True) is not None
    assert net.calls == 2


def test_reset_cache_forgets_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    net = _serve(monkeypatch, FIXTURE.read_bytes())
    fetch_models()
    reset_cache_for_tests()
    fetch_models()
    assert net.calls == 2


# --- the shipped defaults ------------------------------------------------


def test_every_shipped_role_default_is_in_the_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    """When a role default changes, record the fixture again (see the module docstring)."""
    _serve(monkeypatch, FIXTURE.read_bytes())
    models = fetch_models()
    assert models is not None
    roles = choosable_roles(config_dir=REPO_ROLES)
    assert roles, "no shipped roles found"
    for role in roles:
        default = default_model(role, config_dir=REPO_ROLES)
        assert default is not None, role
        assert parse_model_id(default) is not None, f"{role}: {default} is not a concrete model id"
        assert default in models, f"{role}: {default} is missing from the recorded model list"
