"""The title rules a user added themselves, and the one gate that removes one.

A user rule is a pattern in ``hard_rejects.operator_added`` of ``prefilter_rules.yaml``: the
category the "Hide jobs like this" paths write. Rules the app suggested live in ``auto_added``
and are handled by ``findajob.filter_proposals``; they never appear here.

Every add and every removal leaves one ``config_changes`` row, so the rule's history shows who
changed it: ``user_hide_rule`` for an add, ``user_rule_undo`` for a removal. No FastAPI imports.
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from typing import Literal

from findajob import config_loader
from findajob.audit import log_event
from findajob.config_loader import ConfigError
from findajob.metrics.config_changes import record_lever

CATEGORY = "operator_added"
ADDED_BY = "user_hide_rule"
REMOVED_BY = "user_rule_undo"


@dataclass(frozen=True)
class UserRule:
    """One user title rule: an opaque, stable ``id`` (16 hex characters) and its regex ``pattern``."""

    id: str
    pattern: str


def _rule_id(pattern: str) -> str:
    return hashlib.sha256(pattern.encode()).hexdigest()[:16]


def title_rules() -> list[UserRule]:
    """The patterns in ``hard_rejects.operator_added``, in file order.

    Reads that category only: ``auto_added``, ``spam`` and every other category are not user
    rules. A missing file or category reads as no rules; a YAML error raises ``ConfigError``.
    Entries that are not strings, or are empty after stripping, are skipped, and an entry that
    repeats an earlier one after stripping is listed once. A pattern is read
    stripped, as the writers store it, and the id is computed from the stripped text.
    """
    hard_rejects = config_loader._read_rules_mapping().get("hard_rejects") or {}
    patterns = hard_rejects.get(CATEGORY) if isinstance(hard_rejects, dict) else None
    if not isinstance(patterns, list):
        return []
    # Duplicates after stripping are one rule: one row, one id, and one Undo removes every copy.
    stripped = list(dict.fromkeys(p.strip() for p in patterns if isinstance(p, str)))
    return [UserRule(id=_rule_id(p), pattern=p) for p in stripped if p]


def request_remove_title_rule(conn: sqlite3.Connection, rule_id: str) -> Literal["done", "gone"]:
    """Remove the user title rule with ``rule_id``; the one gate every removal passes.

    Re-reads the rules, so an id that is no longer there answers ``"gone"``; so does a
    ``ConfigError`` from the remover (the rule left between the read and the write, or the file
    cannot be read as rules). ``OSError`` from the remover propagates: the write failed and the
    rule is still there. After the rule is removed, one ``config_changes`` row records the
    removal; a failure to write that row is logged as ``user_rule_provenance_failed`` and the
    answer is still ``"done"``, because the rule is gone.
    """
    try:
        rules = title_rules()
    except ConfigError:
        return "gone"
    rule = next((r for r in rules if r.id == rule_id), None)
    if rule is None:
        return "gone"
    try:
        config_loader.remove_prefilter_title_pattern(rule.pattern, CATEGORY)
    except ConfigError:
        return "gone"
    _record(conn, "prefilter_rules", REMOVED_BY, f"removed your title rule: {rule.pattern}")
    return "done"


def _record(conn: sqlite3.Connection, lever: str, changed_by: str, summary: str) -> None:
    try:
        record_lever(conn, lever, changed_by=changed_by, change_summary=summary)
    except (sqlite3.Error, OSError) as exc:
        # The change is already saved; its history row must not turn that into a failure.
        conn.rollback()
        log_event("user_rule_provenance_failed", lever=lever, error=type(exc).__name__)


def record_title_rule_added(conn: sqlite3.Connection, pattern: str) -> None:
    """Record that the user added the title rule ``pattern``. Call after a successful add only.

    A failure to write the row (``sqlite3.Error`` or ``OSError``) is logged as
    ``user_rule_provenance_failed`` and swallowed: it never undoes or fails the add.
    """
    _record(conn, "prefilter_rules", ADDED_BY, f"added your title rule: {pattern.strip()}")


def record_exclusion_added(conn: sqlite3.Connection, sentence: str) -> None:
    """Record that the user added the excluded-category ``sentence`` to the profile. Call after a successful add only.

    Failures are handled as in :func:`record_title_rule_added`.
    """
    _record(conn, "profile", ADDED_BY, f"added your exclusion: {' '.join(sentence.split())}")
