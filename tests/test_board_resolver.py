"""Tests for the dead-board slug resolver (#1473).

The anti-goal: never switch a company's feed line to ANOTHER company's board.
Every test patches ``requests.get``; none touches the network.
"""

from __future__ import annotations

import json
import re

import pytest
import requests

from findajob import audit
from findajob.fetchers import board_resolver, feed_probe
from findajob.fetchers.board_resolver import (
    SAFE_SLUG_RE,
    Resolution,
    candidates,
    normalize_name,
    resolve,
)

# Liveness (API) URLs and name URLs, written out so the tests do not borrow the module's own templates.
GH_LIVE = "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
GH_NAME = "https://boards-api.greenhouse.io/v1/boards/{slug}"
LEVER_LIVE = "https://api.lever.co/v0/postings/{slug}"
LEVER_NAME = "https://jobs.lever.co/{slug}"
ASHBY_LIVE = "https://api.ashbyhq.com/posting-api/job-board/{slug}"
ASHBY_NAME = "https://jobs.ashbyhq.com/{slug}"


class _FakeResponse:
    def __init__(self, status: int, body: dict | str) -> None:
        self.status_code = status
        self._body = body
        self.closed = False

    def json(self) -> dict:
        if isinstance(self._body, dict):
            return self._body
        raise ValueError("not json")

    @property
    def text(self) -> str:
        return self._body if isinstance(self._body, str) else json.dumps(self._body)

    def close(self) -> None:
        self.closed = True


class _Web:
    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, dict | str] | Exception] = {}
        self.default: tuple[int, dict | str] | Exception = (404, "<title>Jobs</title>")
        self.calls: list[tuple[str, dict]] = []

    def get(self, url: str, **kwargs: object) -> _FakeResponse:
        self.calls.append((url, kwargs))
        entry = self.routes.get(url, self.default)
        if isinstance(entry, Exception):
            raise entry
        return _FakeResponse(*entry)

    def urls(self) -> list[str]:
        return [u for u, _ in self.calls]


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch, tmp_path) -> _Web:
    fake = _Web()
    monkeypatch.setattr("findajob.fetchers.board_resolver.requests.get", fake.get)
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "logs" / "pipeline.jsonl"))
    return fake


def _log_events(tmp_path) -> list[dict]:
    path = tmp_path / "logs" / "pipeline.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_normalize_name() -> None:
    assert normalize_name("Acme Robotics, Inc.") == "acmerobotics"
    assert normalize_name("Acme Co. Ltd") == "acme"
    assert normalize_name("Company") == "company"
    assert normalize_name("") == ""


def test_candidates_named() -> None:
    assert candidates("Acme Robotics, Inc.", "acme-old") == ["acme-old", "acmerobotics", "acme-robotics"]
    assert candidates("Acme Robotics Labs", "acmelabs") == [
        "acmelabs",
        "acmeroboticslabs",
        "acme-robotics-labs",
        "acmerobotics",
        "acme-robotics",
    ]


def test_candidates_slug_only() -> None:
    assert candidates(None, "Acme_Robotics") == ["acme-robotics", "acmerobotics"]
    assert candidates(None, "acme") == ["acme"]


def test_candidates_keep_only_safe_slugs_and_cap_at_six() -> None:
    names = ["Zoë Café Labs", "Ünïcode Gmbh", "Widget " + "Wonderful " * 7 + "Labs", "x" * 70]
    for name in names:
        result = candidates(name, "dead-slug")
        assert len(result) <= 6
        assert all(SAFE_SLUG_RE.fullmatch(c) for c in result), result
    # A 70-character single word is not a safe slug (63 characters at most).
    assert "x" * 70 not in candidates("x" * 70, "dead-slug")
    # Six is the cap when more would qualify.
    assert len(candidates("Alpha Beta Gamma Labs", "a-b-c-d-e-f-g")) <= 6


def test_one_verified_board_is_repaired(web: _Web) -> None:
    web.routes[ASHBY_LIVE.format(slug="acmerobotics")] = (200, {"jobs": []})
    web.routes[ASHBY_NAME.format(slug="acmerobotics")] = (200, "<html><title>Acme Robotics Jobs</title></html>")
    result = resolve("Acme Robotics", "lever", "acme-old")
    assert result == Resolution(
        "repaired",
        "ashby",
        "acmerobotics",
        "https://jobs.ashbyhq.com/acmerobotics",
        "Acme Robotics",
        requests=len(web.calls),
    )
    assert LEVER_LIVE.format(slug="acme-old") not in web.urls()


def test_live_board_with_another_name_is_unverified(web: _Web) -> None:
    web.routes[GH_LIVE.format(slug="acme")] = (200, {"jobs": []})
    web.routes[GH_NAME.format(slug="acme")] = (200, {"name": "Acme Bank"})
    assert resolve("Acme", "lever", "acme-old").outcome == "unverified"


def test_two_verified_boards_are_ambiguous(web: _Web) -> None:
    web.routes[GH_LIVE.format(slug="acme")] = (200, {"jobs": []})
    web.routes[GH_NAME.format(slug="acme")] = (200, {"name": "Acme"})
    web.routes[LEVER_LIVE.format(slug="acme")] = (200, [])
    web.routes[LEVER_NAME.format(slug="acme")] = (200, "<title>Acme</title>")
    assert resolve("Acme", "ashby", "acme-old").outcome == "ambiguous"


def test_every_request_failing_is_unreachable(web: _Web) -> None:
    web.default = requests.ConnectionError("down")
    result = resolve("Acme Robotics", "lever", "acme-old")
    assert result.outcome == "unreachable"
    assert result.requests > 0


def test_no_live_candidate_is_none_found(web: _Web) -> None:
    result = resolve("Acme Robotics", "lever", "acme-old")
    assert result.outcome == "none_found"
    assert result.requests > 0


def test_failed_name_request_never_switches(web: _Web) -> None:
    # Review Focus 3: A is live and verified, B is live but its name page answers 503.
    web.routes[GH_LIVE.format(slug="acme")] = (200, {"jobs": []})
    web.routes[GH_NAME.format(slug="acme")] = (200, {"name": "Acme"})
    web.routes[ASHBY_LIVE.format(slug="acme")] = (200, {"jobs": []})
    web.routes[ASHBY_NAME.format(slug="acme")] = (503, "")
    assert resolve("Acme", "lever", "acme-old").outcome == "unreachable"


def test_name_request_raising_never_switches(web: _Web) -> None:
    web.routes[GH_LIVE.format(slug="acme")] = (200, {"jobs": []})
    web.routes[GH_NAME.format(slug="acme")] = (200, {"name": "Acme"})
    web.routes[ASHBY_LIVE.format(slug="acme")] = (200, {"jobs": []})
    web.routes[ASHBY_NAME.format(slug="acme")] = requests.Timeout("slow")
    assert resolve("Acme", "lever", "acme-old").outcome == "unreachable"


@pytest.mark.parametrize("failure", [(503, ""), requests.ConnectionError("down")])
def test_liveness_failure_next_to_a_verified_board_is_unreachable(
    web: _Web, failure: tuple[int, str] | Exception
) -> None:
    # A failed probe could hide a second board with the same name, so the verified one is not enough.
    web.routes[GH_LIVE.format(slug="acme")] = (200, {"jobs": []})
    web.routes[GH_NAME.format(slug="acme")] = (200, {"name": "Acme"})
    web.routes[ASHBY_LIVE.format(slug="acme")] = failure
    assert resolve("Acme", "lever", "acme-old").outcome == "unreachable"


def test_liveness_failure_with_only_404s_is_unreachable(web: _Web) -> None:
    # none_found uses up the one operator alert; a lookup that partly failed must not end there.
    web.routes[LEVER_LIVE.format(slug="acme")] = (429, "")
    result = resolve("Acme", "greenhouse", "acme-old")
    assert result.outcome == "unreachable"
    assert result.requests > 0


def test_ambiguous_beats_unreachable(web: _Web) -> None:
    web.routes[GH_LIVE.format(slug="acme")] = (200, {"jobs": []})
    web.routes[GH_NAME.format(slug="acme")] = (200, {"name": "Acme"})
    web.routes[LEVER_LIVE.format(slug="acme")] = (200, [])
    web.routes[LEVER_NAME.format(slug="acme")] = (200, "<title>Acme</title>")
    web.routes[ASHBY_LIVE.format(slug="acme")] = (503, "")
    assert resolve("Acme", "workday", "acme-old").outcome == "ambiguous"


def test_403_liveness_next_to_a_verified_board_is_unreachable(web: _Web) -> None:
    # Only 200 and 404 are answers: a 403 could hide a second board.
    web.routes[GH_LIVE.format(slug="acme")] = (200, {"jobs": []})
    web.routes[GH_NAME.format(slug="acme")] = (200, {"name": "Acme"})
    web.routes[ASHBY_LIVE.format(slug="acme")] = (403, "")
    assert resolve("Acme", "lever", "acme-old").outcome == "unreachable"


def test_only_403s_and_404s_is_unreachable(web: _Web) -> None:
    web.routes[LEVER_LIVE.format(slug="acme")] = (403, "")
    web.routes[GH_LIVE.format(slug="acme")] = (401, "")
    assert resolve("Acme", "ashby", "acme-old").outcome == "unreachable"


def test_403_name_page_on_a_second_live_board_is_unreachable(web: _Web) -> None:
    web.routes[GH_LIVE.format(slug="acme")] = (200, {"jobs": []})
    web.routes[GH_NAME.format(slug="acme")] = (200, {"name": "Acme"})
    web.routes[LEVER_LIVE.format(slug="acme")] = (200, [])
    web.routes[LEVER_NAME.format(slug="acme")] = (403, "<title>Acme</title>")
    assert resolve("Acme", "ashby", "acme-old").outcome == "unreachable"


def test_title_whitespace_is_stripped_before_the_ashby_suffix(web: _Web) -> None:
    web.routes[ASHBY_LIVE.format(slug="acmerobotics")] = (200, {"jobs": []})
    web.routes[ASHBY_NAME.format(slug="acmerobotics")] = (200, "<title>\n  Acme Robotics Jobs\n</title>")
    result = resolve("Acme Robotics", "lever", "acme-old")
    assert result.outcome == "repaired"
    assert result.name == "Acme Robotics"


@pytest.mark.parametrize("title", ["Acme\u200b Robotics", "Acme Robotics\u202e"])
def test_format_characters_in_a_provider_name_never_verify(web: _Web, title: str) -> None:
    web.routes[LEVER_LIVE.format(slug="acmerobotics")] = (200, [])
    web.routes[LEVER_NAME.format(slug="acmerobotics")] = (200, f"<title>{title}</title>")
    assert resolve("Acme Robotics", "greenhouse", "acme-old").outcome == "unverified"


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_blank_company_is_slug_only(web: _Web, tmp_path, blank: str) -> None:
    web.routes[LEVER_LIVE.format(slug="acmerobotics")] = (200, [])
    web.routes[LEVER_NAME.format(slug="acmerobotics")] = (200, "<title>Acme Robotics</title>")
    result = resolve(blank, "greenhouse", "acme-robotics")
    assert result.outcome == "repaired"
    assert all("acme-robotics" in u or "acmerobotics" in u for u in web.urls())
    assert _log_events(tmp_path)[0]["mode"] == "slug_only"


def test_excluded_target_is_never_probed(web: _Web) -> None:
    web.routes[ASHBY_LIVE.format(slug="acme")] = (200, {"jobs": []})
    web.routes[ASHBY_NAME.format(slug="acme")] = (200, "<title>Acme Robotics Jobs</title>")
    web.routes[GH_LIVE.format(slug="acme-robotics")] = (200, {"jobs": []})
    web.routes[GH_NAME.format(slug="acme-robotics")] = (200, {"name": "Acme Robotics"})
    # Without the exclusion both boards verify.
    assert resolve("Acme Robotics", "lever", "acme").outcome == "ambiguous"
    web.calls.clear()
    result = resolve("Acme Robotics", "lever", "acme", exclude=frozenset({("ashby", "acme")}))
    assert web.urls().count(ASHBY_LIVE.format(slug="acme")) == 0
    assert web.urls().count(ASHBY_NAME.format(slug="acme")) == 0
    assert result.outcome == "repaired"
    assert (result.kind, result.slug) == ("greenhouse", "acme-robotics")


def test_slug_only_verifies_against_the_slug_and_probes_only_slug_forms(web: _Web) -> None:
    web.routes[LEVER_LIVE.format(slug="acmerobotics")] = (200, [])
    web.routes[LEVER_NAME.format(slug="acmerobotics")] = (200, "<title>Acme Robotics</title>")
    result = resolve(None, "greenhouse", "acme-robotics")
    live_urls = [u for u, kw in web.calls if kw.get("stream") is True]
    assert live_urls
    assert all("acme-robotics" in u or "acmerobotics" in u for u in live_urls)
    assert result.outcome == "repaired"
    assert (result.kind, result.slug, result.name) == ("lever", "acmerobotics", "Acme Robotics")


def test_ashby_404_page_titled_jobs_never_verifies(web: _Web) -> None:
    web.routes[ASHBY_LIVE.format(slug="acme")] = (200, {"jobs": []})
    # The page title would match the company; only the 404 status stops it.
    web.routes[ASHBY_NAME.format(slug="acme")] = (404, "<title>Acme Jobs</title>")
    assert resolve("Acme", "lever", "acme-old").outcome == "unverified"


@pytest.mark.parametrize(
    "title",
    ["Acme\n# Robotics", "Acme &#35; Robotics", "Acme Robotics " + "x" * 60],
)
def test_unsafe_provider_name_never_verifies(web: _Web, title: str) -> None:
    # Review Focus 4: nothing unsafe is ever written to feed_urls.txt or a NOTE.
    web.routes[LEVER_LIVE.format(slug="acmerobotics")] = (200, [])
    web.routes[LEVER_NAME.format(slug="acmerobotics")] = (200, f"<title>{title}</title>")
    assert resolve("Acme Robotics", "greenhouse", "acme-old").outcome == "unverified"


def test_empty_company_key_never_verifies(web: _Web) -> None:
    # A name that normalizes to nothing must not match a name that normalizes to nothing.
    web.routes[LEVER_LIVE.format(slug="old-board")] = (200, [])
    web.routes[LEVER_NAME.format(slug="old-board")] = (200, "<title>&amp;</title>")
    assert resolve("!!!", "greenhouse", "old-board").outcome != "repaired"


def test_requests_are_bounded_and_use_the_probe_headers(web: _Web) -> None:
    company = "Alpha Beta Gamma Delta Labs"
    # Named mode yields five guesses at most (dead slug, two forms, two forms without the descriptor).
    guesses = candidates(company, "dead-slug")
    assert len(guesses) == 5
    resolve(company, "workday", "dead-slug")
    liveness = [(u, kw) for u, kw in web.calls if kw.get("stream") is True]
    assert len(liveness) == 3 * len(guesses)
    assert len(liveness) <= 18
    assert len(web.calls) <= 18
    for _url, kwargs in web.calls:
        headers = kwargs["headers"]
        assert isinstance(headers, dict)
        assert headers["User-Agent"] == feed_probe._UA
        assert kwargs["timeout"] == 8.0


def test_board_resolve_event_has_no_company_or_error_keys(web: _Web, tmp_path) -> None:
    resolve("Example Corp Robotics", "greenhouse", "widgetco")
    raw = (tmp_path / "logs" / "pipeline.jsonl").read_text()
    lines = [ln for ln in raw.splitlines() if "board_resolve" in ln]
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert set(event) == {"ts", "event", "kind", "slug", "outcome", "requests", "mode"}
    assert "Example Corp" not in lines[0]
    assert "error" not in event["event"]
    assert not {"error", "exception", "failed"} & set(event)
    assert event["mode"] == "named"
    assert len(_log_events(tmp_path)) == 1


def test_resolve_never_raises(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    def boom(url: str, **kwargs: object) -> None:
        raise ValueError("unexpected")

    monkeypatch.setattr("findajob.fetchers.board_resolver.requests.get", boom)
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "logs" / "pipeline.jsonl"))
    result = resolve("Acme Robotics", "lever", "acme-old")
    assert result.outcome == "unreachable"
    events = _log_events(tmp_path)
    assert [e["event"] for e in events] == ["board_resolve"]
    assert events[0]["outcome"] == "unreachable"


def test_constants_match_the_spec() -> None:
    assert board_resolver.MAX_CANDIDATES == 6
    assert board_resolver.TARGET_KINDS == ("greenhouse", "lever", "ashby")
    assert re.fullmatch(board_resolver.SAFE_SLUG_RE.pattern, "acme-1")
    assert board_resolver.REPAIR_URLS == {
        "greenhouse": "https://boards.greenhouse.io/{slug}",
        "lever": "https://jobs.lever.co/{slug}",
        "ashby": "https://jobs.ashbyhq.com/{slug}",
    }
