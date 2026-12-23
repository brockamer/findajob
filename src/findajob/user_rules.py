"""The title rules in ``prefilter_rules.yaml``, and the one gate for each change to a rule.

A user rule is a pattern in ``hard_rejects.operator_added``: the category the "Hide jobs like
this" paths write (:func:`title_rules`). :func:`all_title_rules` lists every category, and
:func:`request_remove_title_rule` removes a rule from any of them, whatever wrote it. A rule in
``auto_added`` that has an applied proposal goes through ``findajob.filter_proposals`` so the
proposal's history stays straight. :func:`request_narrow_title_rule` gives a rule its own exceptions
and :func:`request_clear_title_rule_exceptions` takes them away again (#1537).

Every change leaves one ``config_changes`` row, so the rule's history shows who changed it:
``user_hide_rule`` for an add, ``user_rule_undo`` for a removal, ``user_rule_narrow`` and
``user_rule_narrow_undo`` for its exceptions, written in the same transaction as the change. No FastAPI
imports.

Lock order: the database write lock first, then ``config_loader``'s lock on the rules file.
"""

from __future__ import annotations

import contextlib
import hashlib
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from findajob import config_loader, filter_proposals, title_rule_audit, title_rule_narrow
from findajob.audit import log_event
from findajob.config_loader import ConfigError
from findajob.metrics.config_changes import record_lever

CATEGORY = "operator_added"
ADDED_BY = "user_hide_rule"
REMOVED_BY = "user_rule_undo"
NARROWED_BY = "user_rule_narrow"
WIDENED_BY = "user_rule_narrow_undo"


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

    status: Literal["done", "gone", "not_saved"]
    restored: int = 0


@dataclass(frozen=True)
class TitleRuleNarrowing:
    """What :func:`request_narrow_title_rule` did: ``status`` and how many good matches came back."""

    status: Literal["done", "gone", "changed", "not_saved"]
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
    ``config_loader.RuleNotFound`` from the remover (the rule left between the read and the write).
    Any other ``ConfigError``, and a file that cannot be opened or decoded, answers ``"not_saved"`` with
    nothing changed: the file cannot be read
    as rules, so the rule may still be there. The write lock (``BEGIN IMMEDIATE``, unless a transaction is already
    open) is taken before the rules file changes, so a ``sqlite3.OperationalError`` from it, like an
    ``OSError`` from the remover, propagates with nothing changed and the user can retry. An
    ``auto_added`` rule with an applied proposal is removed through
    ``filter_proposals.revert_proposal_count``, which takes the lock and writes its own history row; a
    rules file it cannot read is ``"not_saved"`` too, with nothing changed.
    After any other rule is removed, its checked good matches come back inside that lock
    (``title_rule_audit.after_rule_removed``); any error there or in the commit rolls
    back the restore, is logged as ``title_rule_restore_failed`` and counts as none restored (the
    rule is still gone). Then one ``config_changes`` row records the removal; a failure to write
    that row is logged as ``user_rule_provenance_failed`` and the answer is still ``"done"``.
    No path leaves a transaction open.
    """
    try:
        rules = all_title_rules()
    except (ConfigError, OSError, UnicodeError):
        return TitleRuleRemoval("not_saved")
    rule = next((r for r in rules if r.id == rule_id), None)
    if rule is None:
        return TitleRuleRemoval("gone")
    if rule.category == "auto_added":
        proposal_id = filter_proposals.applied_proposal_id(conn, rule.pattern)
        if proposal_id is not None:
            try:
                count = filter_proposals.revert_proposal_count(conn, proposal_id)
            except (ConfigError, UnicodeError):
                return TitleRuleRemoval("not_saved")
            return TitleRuleRemoval("gone") if count is None else TitleRuleRemoval("done", count)
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")  # the lock comes before the file changes; a failure leaves nothing changed
    try:
        config_loader.remove_prefilter_title_pattern(rule.pattern, rule.category)
    except config_loader.RuleNotFound:
        conn.rollback()
        return TitleRuleRemoval("gone")
    except (ConfigError, UnicodeError):
        conn.rollback()
        return TitleRuleRemoval("not_saved")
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


def request_keep_title_rule(conn: sqlite3.Connection, rule_id: str) -> Literal["done", "gone", "not_saved"]:
    """Record that the user keeps the rule ``rule_id`` (any category); its flag clears until new checks arrive.

    When the rule has exceptions, its checked good matches that the file now lets through come back first:
    a narrowing that was cut off after it wrote the file has not restored them, and the decision would
    retire their checks for good; only then is an open transaction refused (``RuntimeError``).
    ``not_saved``, with nothing changed: rules or exclusions that cannot be read, or, for a rule with
    exceptions, a locked database.
    """
    try:
        rules = all_title_rules()
    except (ConfigError, OSError, UnicodeError):
        return "not_saved"  # the file cannot be read, so the rule may still be there
    rule = next((r for r in rules if r.id == rule_id), None)
    if rule is None:
        return "gone"
    key = title_rule_audit.rule_key(rule.category, rule.pattern)
    try:
        narrowed = key in config_loader.load_rule_exceptions()
    except (ConfigError, UnicodeError):
        return "not_saved"  # whether good matches are still to come back cannot be told
    if narrowed:
        return _keep_narrowed_rule(conn, key)
    title_rule_audit.record_decision(conn, key, "kept", now=datetime.now(UTC))
    conn.commit()
    return "done"


def _keep_narrowed_rule(conn: sqlite3.Connection, key: title_rule_audit.Rule) -> Literal["done", "not_saved"]:
    _refuse_open_transaction(conn)
    try:
        _begin(conn)
        with config_loader._RULES_WRITE_LOCK:  # the file must not change between the re-check and the commit
            title_rule_audit.after_rule_narrowed(conn, *key, now=datetime.now(UTC))
            conn.commit()
        return "done"
    except (ConfigError, OSError, UnicodeError, sqlite3.OperationalError) as exc:
        log_event("title_rule_keep_not_saved", error=type(exc).__name__)
        return "not_saved"
    finally:
        _end(conn)


def request_narrow_title_rule(
    conn: sqlite3.Connection, rule_id: str, seen: str, *, now: datetime | None = None
) -> TitleRuleNarrowing:
    """Let titles like the rule's good matches through; the one gate that adds exceptions to a rule.

    ``seen`` is the ``Offer.id`` the user was shown. Everything happens under the database write lock and
    then the rules-file lock. ``done`` with 0 restored when the rule's exceptions already are what
    ``seen`` names (a second click); when that narrowing was cut off before it restored anything, this click
    finishes it. ``changed`` when the offer worked out now is another one or none;
    ``gone`` when the rule is not in the file. ``not_saved`` for a locked database, a rules file that
    cannot be read or written, or any failure after the write: the rule's exceptions are then put back.
    Only ``done`` changes anything. Every answer but ``not_saved`` clears the pages' offers. Refuses an open
    transaction (``RuntimeError``) and leaves none open.
    """
    _refuse_open_transaction(conn)
    result = _narrow(conn, rule_id, seen, now)
    if result.status != "not_saved":
        title_rule_narrow.clear_page_cache()
    return result


def _narrow(conn: sqlite3.Connection, rule_id: str, seen: str, now: datetime | None) -> TitleRuleNarrowing:
    try:
        _begin(conn)
        with config_loader._RULES_WRITE_LOCK:
            moment = now or datetime.now(UTC)
            rule = next((r for r in all_title_rules() if r.id == rule_id), None)
            if rule is None:
                return TitleRuleNarrowing("gone")
            key = (rule.category, rule.pattern)
            exceptions = config_loader.load_rule_exceptions()
            current = exceptions.get(key, ())

            def finish(words: Sequence[str]) -> int:
                count = title_rule_audit.after_rule_narrowed(conn, *key, now=moment)
                summary = f"narrowed {_named(rule)}; it no longer hides titles with: {', '.join(words)}"
                record_lever(conn, "prefilter_rules", changed_by=NARROWED_BY, change_summary=summary)
                return count

            if current and title_rule_narrow.exceptions_id(current) == seen:
                passing = title_rule_narrow.let_through(conn, key, current)
                if passing == "none":
                    return TitleRuleNarrowing("done")
                if passing == "some":  # a decision now would retire the new good matches unseen
                    return TitleRuleNarrowing("changed")
                # A second click, or a fresh page finishing a cut-off narrowing. The file is as it should be, so a
                # failure here has nothing to put back.
                count = finish([title_rule_narrow.pattern_word(p) or p for p in current])
                conn.commit()
                return TitleRuleNarrowing("done", count)
            offer = title_rule_narrow.offers(conn, [key], exceptions, now=moment)[key]
            if not isinstance(offer, title_rule_narrow.Offer) or offer.id != seen:
                return TitleRuleNarrowing("changed")
            words = offer.words
            restored = _change_exceptions(conn, rule, current, (*current, *offer.patterns), lambda: finish(words))
    except (ConfigError, OSError, UnicodeError, sqlite3.OperationalError) as exc:
        log_event("title_rule_narrow_not_saved", error=type(exc).__name__)
        return TitleRuleNarrowing("not_saved")
    finally:
        _end(conn)
    return TitleRuleNarrowing("not_saved") if restored is None else TitleRuleNarrowing("done", restored)


def request_clear_title_rule_exceptions(
    conn: sqlite3.Connection, rule_id: str, *, now: datetime | None = None
) -> Literal["done", "gone", "not_saved"]:
    """Undo every exception of the rule ``rule_id``, so it hides all it matches again.

    ``done`` with nothing changed when the rule has none; the other answers, the locks, the put-back, the
    pages' offers and the refusal of an open transaction are those of :func:`request_narrow_title_rule`.
    Jobs already restored are left alone. Records ``kept``, which starts the rule's checks again: a well
    narrowed rule is resting, and would otherwise hide the good titles again with nothing left to flag it.
    The exceptions are logged before they leave the file, since a hand-written one has no other copy until
    the history row is saved.
    """
    _refuse_open_transaction(conn)
    result = _clear_exceptions(conn, rule_id, now)
    if result != "not_saved":
        title_rule_narrow.clear_page_cache()
    return result


def _clear_exceptions(
    conn: sqlite3.Connection, rule_id: str, now: datetime | None
) -> Literal["done", "gone", "not_saved"]:
    try:
        _begin(conn)
        with config_loader._RULES_WRITE_LOCK:
            moment = now or datetime.now(UTC)
            rule = next((r for r in all_title_rules() if r.id == rule_id), None)
            if rule is None:
                return "gone"
            key = (rule.category, rule.pattern)
            current = config_loader.load_rule_exceptions().get(key, ())
            if not current:
                return "done"
            # As they stand in the file, so that a hand-written one can be put back from the history.
            removed = ", ".join(config_loader._yaml_scalar(p) for p in current)
            summary = f"removed the exceptions of {_named(rule)}: {removed}"

            def finish() -> int:
                config_loader._reset_cache()
                title_rule_audit.record_decision(conn, key, "kept", now=moment)
                record_lever(conn, "prefilter_rules", changed_by=WIDENED_BY, change_summary=summary)
                return 0

            log_event(
                "title_rule_exceptions_undo", category=rule.category, pattern=rule.pattern, exceptions=list(current)
            )
            saved = _change_exceptions(conn, rule, current, (), finish)
    except (ConfigError, OSError, UnicodeError, sqlite3.OperationalError) as exc:
        log_event("title_rule_narrow_not_saved", error=type(exc).__name__)
        return "not_saved"
    finally:
        _end(conn)
    return "not_saved" if saved is None else "done"


def _named(rule: TitleRule) -> str:
    kind = "your" if rule.category == CATEGORY else f"a {rule.category}"
    return f"{kind} title rule: {rule.pattern}"


def _refuse_open_transaction(conn: sqlite3.Connection) -> None:
    """Call it outside the ``try`` that ends in :func:`_end`, which would roll the caller's work back."""
    if conn.in_transaction:
        # Not ours to join: the gate's commit or rollback would end the caller's work.
        raise RuntimeError("a title-rule gate needs a connection with no open transaction")


def _begin(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")


def _end(conn: sqlite3.Connection) -> None:
    """Drop whatever was not committed."""
    if conn.in_transaction:
        with contextlib.suppress(sqlite3.Error):
            conn.rollback()


def _change_exceptions(
    conn: sqlite3.Connection,
    rule: TitleRule,
    current: Sequence[str],
    wanted: Sequence[str],
    finish: Callable[[], int],
) -> int | None:
    """Write the rule's exceptions, run ``finish`` and commit: its answer, or None when that failed.

    ``finish`` writes every database row of the change, the history row last (``record_lever`` commits).

    The caller holds the database lock and the rules-file lock. A failed write raises with the file
    unchanged. A failure after it rolls the database back, puts ``current`` back in the file and resets
    the rules cache again, since any thread may have loaded the new exceptions in between.
    """
    config_loader.set_title_rule_exceptions(rule.category, rule.pattern, wanted)
    try:
        answer = finish()
        conn.commit()
        return answer
    except Exception as exc:  # noqa: BLE001 - whatever failed, the file must match the database again
        _end(conn)
        try:
            config_loader.set_title_rule_exceptions(rule.category, rule.pattern, current, known=current)
        except (ConfigError, OSError) as second:
            log_event(
                "title_rule_put_back_failed",
                category=rule.category,
                exceptions=list(current),
                error=type(second).__name__,
            )
        finally:
            config_loader._reset_cache()
        log_event("title_rule_narrow_failed", category=rule.category, error=type(exc).__name__)
        return None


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
