"""The operator-facing WARN line for dead job boards (#983, #1458).

The detection rule lives in ``findajob.fetchers.board_health`` and is tested in
``tests/test_board_health.py``.
"""

from __future__ import annotations

from findajob.notifications.health_check import _dead_slug_warning


class TestDeadSlugWarning:
    """The operator-facing WARN line — capped to the first ~5 like the other checks."""

    def test_empty_returns_none(self):
        """No dead slugs → no WARN line appended."""
        assert _dead_slug_warning([]) is None

    def test_mixed_ats_plural_line(self):
        assert _dead_slug_warning(["gem/acme", "greenhouse/acme", "workday/acme"]) == (
            "WARN: 3 job boards not found in the last search: gem/acme, greenhouse/acme, workday/acme"
        )

    def test_single_slug_line(self):
        assert (
            _dead_slug_warning(["greenhouse/acme"]) == "WARN: 1 job board not found in the last search: greenhouse/acme"
        )

    def test_lists_all_when_five_or_fewer(self):
        slugs = ["ashby/replicate", "greenhouse/openai", "lever/huggingface"]
        assert _dead_slug_warning(slugs) == (
            "WARN: 3 job boards not found in the last search: ashby/replicate, greenhouse/openai, lever/huggingface"
        )

    def test_caps_list_at_five_but_count_is_total(self):
        """>5 dead slugs: count reflects the true total, only first 5 are named."""
        slugs = [f"greenhouse/co{i}" for i in range(7)]
        msg = _dead_slug_warning(slugs)
        assert msg is not None
        assert msg.startswith("WARN: 7 job boards not found in the last search: ")
        assert "greenhouse/co0" in msg
        assert "greenhouse/co4" in msg
        assert "greenhouse/co5" not in msg
        assert "greenhouse/co6" not in msg
        listed = msg.split("last search: ", 1)[1]
        assert len(listed.split(", ")) == 5
