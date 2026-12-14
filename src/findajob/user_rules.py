"""The title rules in ``prefilter_rules.yaml``, and the one gate that removes any of them.

A user rule is a pattern in ``hard_rejects.operator_added``: the category the "Hide jobs like
this" paths write (:func:`title_rules`). :func:`all_title_rules` lists every category, and
:func:`request_remove_title_rule` removes a rule from any of them, whatever wrote it. A rule in
``auto_added`` that has an applied proposal goes through ``findajob.filter_proposals`` so the
proposal's history stays straight.

Every add and every removal leaves one ``config_changes`` row, so the rule's history shows who
changed it: ``user_hide_rule`` for an add, ``user_rule_undo`` for a removal. No FastAPI imports.
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from findajob import config_loader, filter_proposals, title_rule_audit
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


@dataclass(frozen=True)
class TitleRule:
    """One title rule of any category: ``id`` from :func:`rule_id`, its ``category`` and stripped ``pattern``."""

    id: str
    category: str
    pattern: str


@dataclass(frozen=True)
class TitleRuleRemoval:
    """What :func:`request_remove_title_rule` did: ``status`` and how many good matches came back."""

    status: Literal["done", "gone"]
    restored: int = 0


def _rule_id(pattern: str) -> str:
    return hashlib.sha256(pattern.encode()).hexdigest()[:16]


def rule_id(category: str, pattern: str) -> str:
    """The opaque id of a rule. ``operator_added`` keeps the pattern-only hash, so old Undo links work."""
    if category == CATEGORY:
        return _rule_id(pattern)
    return hashlib.sha256(f"{len(category)}:{category}:{pattern}".encode()).hexdigest()[:16]


def all_title_rules() -> list[TitleRule]:
    """Every pattern in ``hard_rejects``, in file order: stripped, empty entries skipped, deduped per category.

    ``context_suppressors`` is not a category here. A missing file or ``hard_rejects`` reads as no
    rules; a YAML error raises ``ConfigError``.
    """
    hard_rejects = config_loader._read_rules_mapping().get("hard_rejects") or {}
    if not isinstance(hard_rejects, dict):
        return []
    out: list[TitleRule] = []
    for category, patterns in hard_rejects.items():
        if not isinstance(category, str) or not isinstance(patterns, list):
            continue
        stripped = dict.fromkeys(p.strip() for p in patterns if isinstance(p, str))
        out.extend(TitleRule(rule_id(category, p), category, p) for p in stripped if p)
    return out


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


def request_remove_title_rule(conn: sqlite3.Connection, rule_id: str) -> TitleRuleRemoval:
    """Remove the title rule with ``rule_id`` (any category); the one gate every removal passes.

    Re-reads the rules, so an id that is no longer there answers ``"gone"``; so does a
    ``ConfigError`` from the remover (the rule left between the read and the write, or the file
    cannot be read as rules). The write lock (``BEGIN IMMEDIATE``, unless a transaction is already
    open) is taken before the rules file changes, so a ``sqlite3.OperationalError`` from it, like an
    ``OSError`` from the remover, propagates with nothing changed and the user can retry. An
    ``auto_added`` rule with an applied proposal is removed through
    ``filter_proposals.revert_proposal_count``, which takes the lock and writes its own history row.
    After any other rule is removed, its checked good matches come back inside that lock
    (``title_rule_audit.after_rule_removed``); any error there or in the commit rolls
    back the restore, is logged as ``title_rule_restore_failed`` and counts as none restored (the
    rule is still gone). Then one ``config_changes`` row records the removal; a failure to write
    that row is logged as ``user_rule_provenance_failed`` and the answer is still ``"done"``.
    No path leaves a transaction open.
    """
    try:
        rules = all_title_rules()
    except ConfigError:
        return TitleRuleRemoval("gone")
    rule = next((r for r in rules if r.id == rule_id), None)
    if rule is None:
        return TitleRuleRemoval("gone")
    if rule.category == "auto_added":
        proposal_id = filter_proposals.applied_proposal_id(conn, rule.pattern)
        if proposal_id is not None:
            count = filter_proposals.revert_proposal_count(conn, proposal_id)
            return TitleRuleRemoval("gone") if count is None else TitleRuleRemoval("done", count)
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")  # the lock comes before the file changes; a failure leaves nothing changed
    try:
        config_loader.remove_prefilter_title_pattern(rule.pattern, rule.category)
    except ConfigError:
        conn.rollback()
        return TitleRuleRemoval("gone")
    except OSError:
        conn.rollback()
        raise
    restored = 0
    try:
        restored = title_rule_audit.after_rule_removed(conn, rule.category, rule.pattern)
        conn.commit()
    except Exception as exc:  # noqa: BLE001 - the rule is already gone; nothing may skip its history row
        conn.rollback()
        restored = 0
        log_event("title_rule_restore_failed", category=rule.category, error=type(exc).__name__)
    summary = (
        f"removed your title rule: {rule.pattern}"
        if rule.category == CATEGORY
        else f"removed a {rule.category} title rule: {rule.pattern}"
    )
    _record(conn, "prefilter_rules", REMOVED_BY, summary)
    return TitleRuleRemoval("done", restored)


def request_keep_title_rule(conn: sqlite3.Connection, rule_id: str) -> Literal["done", "gone"]:
    """Record that the user keeps the rule ``rule_id`` (any category); its flag clears until new checks arrive."""
    try:
        rules = all_title_rules()
    except ConfigError:
        return "gone"
    rule = next((r for r in rules if r.id == rule_id), None)
    if rule is None:
        return "gone"
    key = title_rule_audit.rule_key(rule.category, rule.pattern)
    title_rule_audit.record_decision(conn, key, "kept", now=datetime.now(UTC))
    conn.commit()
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
