"""GET + POST /settings/models/ — the operator picks each role's AI model (#1169).

The page lists every choosable role grouped by what it does, with the model in
use and a cost per use. "Change" opens an inline panel (an HTMX GET) with a
search box over OpenRouter's model list. A save validates the id, then checks it
against a fresh copy of the list, then writes ``config/model_overrides.yaml``
through :func:`findajob.llm.model_resolver.set_override`: the page writes where
the resolver reads, and the next LLM call in any process uses the new model.

Rules the handlers keep:

- Sync ``def`` routes. The list is fetched BEFORE the resolver's write lock is
  taken (``set_override`` takes it), so a slow fetch never blocks other saves.
- A save that sets a model is refused when the list is unavailable (fail
  closed); Clear still works then, because it needs no guess.
- Warnings (a ``:free`` model, a research role on a model that cannot search,
  a ``max_tokens`` above the model's limit) never refuse a save.
- A save equal to the default is stored as a clear.
- Every save or clear adds one ``config_changes`` row; a failure to write it
  emits ``config_change_record_failed`` and does not fail the save.
- A model findajob calls outside OpenRouter (the podcast voice) is shown as a
  read-only "Fixed" row from ``config/model_pricing.yaml``. It has no Change
  button, no panel and no route: it is not in ``choosable_roles()``, so a POST
  naming it is refused like any other step that does not exist.
- Raw ids, per-million prices and context sizes appear only under "Details" and
  "Advanced"; the rest of the page speaks in names and cost per use.
- Free mode (#1355) never writes ``model_overrides.yaml``. A row free mode covers
  shows the free model and "free mode is on" in place of the Default or Your
  choice tag. A save of that row's own free id (the model the row shows) writes
  nothing, so the operator's override, if any, applies again when free mode is off.
"""

from __future__ import annotations

import re
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, Response

from findajob.audit import log_event
from findajob.cost_rollups import UseEstimate, role_use_estimate, role_use_estimates
from findajob.db import connect
from findajob.llm.free_mode import KIND_ROLES
from findajob.llm.model_resolver import (
    GROUPS,
    RoleInfo,
    choosable_roles,
    default_model,
    direct_model,
    free_mode_enabled,
    overrides_unreadable,
    parse_model_id,
    reject_reason,
    resolve,
    role_info,
    role_max_tokens,
    set_override,
)
from findajob.llm.openrouter import DEFAULT_MAX_TOKENS
from findajob.llm.tts import PODCAST_FORMATS, PODCASTS_UNAVAILABLE_MESSAGE
from findajob.metrics.config_changes import record_lever
from findajob.openrouter_models import ModelInfo, ModelList, fetch_models

router = APIRouter(prefix="/settings/models", tags=["settings"])

CHANGED_BY = "settings_models"

# ── user-facing text (approved wording) ──────────────────────────────────────

GROUP_HEADINGS = {
    "scoring": "Scoring new jobs (every job found)",
    "research": "Researching a company (each prep)",
    "application": "Writing your application (each prep)",
    "interview": "Interview prep (each interview)",
    "other": "Other",
}
GROUP_UNITS = {
    "scoring": "per job",
    "research": "per prep",
    "application": "per prep",
    "interview": "per interview",
    "other": "per use",
}
_PREP_GROUPS = ("research", "application")

MSG_NO_ESTIMATE = "Cost estimates appear after your first few jobs."
MSG_NOT_OFFERED = "OpenRouter doesn't offer a model with that id. Check the spelling, or pick from the list."
MSG_MOVING_TARGET = "That id picks a different model each time. Choose one specific model."
MSG_NOT_AN_ID = "We don't have a model by that name. Pick one from the list."
MSG_LIST_UNAVAILABLE = (
    "Can't reach OpenRouter's model list right now, so you can't pick a new model. "
    "You can still go back to the default."
)
MSG_FREE = "Free models may keep or learn from what you send them, and they stop after a daily limit."
MSG_STILL_PAID = (
    "Free models are on. These steps still use paid models: {steps}. "
    "They don't run when your OpenRouter account has no credit."
)
MSG_GOOGLE_BILLS = "Google bills the podcast voices separately."
MSG_NO_SEARCH = "This model can't search the web, so company research will be weaker."
MSG_CUT_OFF = "This model may cut off long answers for this step."
MSG_UNREADABLE = "Your saved choices couldn't be read, so findajob is using the defaults. Save a choice to fix this."
MSG_NO_SUCH_ROLE = "That step doesn't exist."
MSG_WRITE_FAILED = "Couldn't save your choice, so nothing changed. Please try again later."
MSG_PRICE_UNAVAILABLE = "Price unavailable right now"
MSG_NO_HISTORY = "New, no cost history yet"
# The podcast voice row (a fixed model: read from config/model_pricing.yaml, not choosable).
TTS_KEY = "podcast_tts"
TTS_GROUP = "interview"
TTS_TITLE = "Podcast voices"
TTS_SUMMARY = "Turns a podcast script into spoken audio."
TTS_FIXED_TAG = "Fixed"
TTS_FIXED_NOTE = "This one can't be changed."
MSG_TTS_UNAVAILABLE = PODCASTS_UNAVAILABLE_MESSAGE

_VENDOR_PREFIX = re.compile(r"^[^:]+:\s+")


# ── small helpers (unit-tested) ──────────────────────────────────────────────


def format_cost(usd: float) -> str:
    """A cost in the page's words: ``0.2¢`` below a cent, whole cents below a dollar, else ``$1.10``."""
    if usd < 0.01:
        return f"{usd * 100:.1f}¢"
    cents = round(usd * 100)
    if cents < 100:
        return f"{cents}¢"
    return f"${max(usd, 1.0):.2f}"  # 99.5¢ and up rounds to a dollar, never "$0.99"


def friendly_name(api_id: str, models: ModelList | None) -> str:
    """The list's name for ``api_id`` without its leading ``Vendor: `` prefix; the bare id when unknown."""
    info = models.get(api_id) if models is not None else None
    if info is None:
        return api_id
    stripped = _VENDOR_PREFIX.sub("", info.name, count=1)
    return stripped or info.name


def _vendor_label(api_id: str, models: ModelList) -> str:
    """The vendor as the list names it ("Anthropic"), else the id's vendor part, capitalised."""
    m = re.match(r"^([^:]+):\s+", models[api_id].name)
    return m.group(1).strip() if m else api_id.split("/", 1)[0].replace("-", " ").title()


def display_names(models: ModelList) -> dict[str, str]:
    """``{id: the name the picker shows and a save accepts}`` for every model a save could pick.

    The friendly name; when two offered models share one, each gets its vendor
    added ("Claude Opus 5.5 (Anthropic)"). Models whose name is still shared
    after that are left out entirely: no name is offered or accepted for them,
    and they are chosen by pasting their id under Advanced. (A suffix such as
    "(2)" would follow the list's order, which can change between the panel's
    cached list and the save's fresh one.) Models a save would refuse (routers,
    aliases, variants) are left out too, so a name can never resolve to one of them.
    """
    offered = [mid for mid in models if reject_reason(mid) is None]
    base = {mid: friendly_name(mid, models) for mid in offered}
    counts = Counter(base.values())
    names = {mid: f"{n} ({_vendor_label(mid, models)})" if counts[n] > 1 else n for mid, n in base.items()}
    again = Counter(names.values())
    return {mid: name for mid, name in names.items() if again[name] == 1}


def resolve_pick(text: str, models: ModelList) -> str | None:
    """The model id a submitted picker or Advanced value means, or ``None``.

    Exact match only, after the caller's ``strip()``: the text is an id in the
    list, or it is exactly one of :func:`display_names`. No case folding, no
    prefix or fuzzy matching: an unmatched value is never mapped to a nearby model.
    A listed id the resolver would not accept (it fails the id parse) is no pick.
    """
    if text in models and reject_reason(text) is None:
        return text
    for mid, name in display_names(models).items():
        if name == text:
            return mid
    return None


def cost_words(models: ModelList) -> dict[str, str]:
    """``{model id: "Free" | "Low cost" | "Medium cost" | "High cost"}`` from the live prices.

    The blended price is input plus output per million tokens. A model at 0 is
    ``Free``; the rest are split into thirds by how many priced models are
    strictly cheaper, so equal prices always get the same word. No quality
    judgement, no curated list.
    """
    blended = {mid: m.input_per_mtok + m.output_per_mtok for mid, m in models.items()}
    priced = sorted(p for p in blended.values() if p > 0)
    n = len(priced)
    words: dict[str, str] = {}
    for mid, price in blended.items():
        if price <= 0:
            words[mid] = "Free"
            continue
        cheaper = sum(1 for p in priced if p < price)
        share = cheaper / n
        words[mid] = "Low cost" if share < 1 / 3 else "Medium cost" if share < 2 / 3 else "High cost"
    return words


def _unit(group: str) -> str:
    return GROUP_UNITS.get(group, "per use")


def _cost_text(estimate: UseEstimate, models: ModelList | None, unit: str) -> str:
    if estimate.usd is not None and estimate.basis in ("history", "rates"):
        return f"about {format_cost(estimate.usd)} {unit}"
    if models is None:
        return MSG_PRICE_UNAVAILABLE
    return MSG_NO_HISTORY


def _total_sentence(rows: list[Row]) -> str:
    """The sentence above the list; a role with no estimate is left out of its sum."""
    prep = [r.estimate.usd for r in rows if r.group in _PREP_GROUPS and r.estimate.usd is not None]
    job = next((r.estimate.usd for r in rows if r.role == "job_scorer"), None)
    parts: list[str] = []
    if prep:
        parts.append(f"{format_cost(sum(prep))} per prep")
    if job is not None:
        parts.append(f"{format_cost(job)} per job scored")
    if not parts:
        return MSG_NO_ESTIMATE
    return "Your models cost about " + " and ".join(parts) + "."


def _still_paid_sentence(rows: list[Row]) -> str | None:
    """While free mode is on: which steps on the page still cost money, by their names there (#1430).

    Only steps that findajob starts (``free_mode.KIND_ROLES``), the writing-sample step of setup, which
    has no launch of its own, and the podcast voices: a role file that
    nothing calls costs nothing, and free mode skips the posting tidier (``posting_tidy.available``).
    """
    started = frozenset().union(*KIND_ROLES.values()) | {"voice_processor", TTS_KEY}
    paid = [r for r in rows if r.paid and not r.model_unavailable and r.role in started]
    if not paid:
        return None
    said = MSG_STILL_PAID.format(steps=", ".join(r.label for r in paid))
    return f"{said} {MSG_GOOGLE_BILLS}" if any(r.role == TTS_KEY for r in paid) else said


def _warnings(
    info: RoleInfo, api_id: str, default_id: str | None, models: ModelList | None, max_tokens: int
) -> list[str]:
    """Warnings for an operator's choice. Never refusals; none for the shipped default."""
    out: list[str] = []
    parsed = parse_model_id(api_id)
    if parsed is not None and parsed.free:
        out.append(MSG_FREE)
    chosen = models.get(api_id) if models is not None else None
    if chosen is None:
        return out
    default_info = models.get(default_id) if models is not None and default_id is not None else None
    searches = info.group == "research" or (default_info is not None and default_info.has_web_search)
    if searches and not chosen.has_web_search:
        out.append(MSG_NO_SEARCH)
    if chosen.max_completion_tokens is not None and max_tokens > chosen.max_completion_tokens:
        out.append(MSG_CUT_OFF)
    return out


# ── view data ────────────────────────────────────────────────────────────────


@dataclass
class Row:
    role: str
    group: str
    estimate: UseEstimate
    label: str
    summary: str
    model_name: str
    is_override: bool
    cost_text: str
    warnings: list[str]
    message: tuple[str, str] | None  # ("ok" | "error", text)
    panel: dict[str, Any] | None
    fixed: bool = False  # a model the operator cannot change: no Change, Undo or panel
    fixed_tag: str = ""
    fixed_note: str = ""
    model_unavailable: str = ""  # replaces the Model line when a fixed model's entry is unusable
    paid: bool = True  # the model in use costs money; False for a ``:free`` id
    free_mode: bool = False  # free mode covers this role: the model shown is its vetted free id (#1355)


def _config_dir(request: Request) -> Path:
    return Path(request.app.state.base_root) / "config"


def _estimate(conn: Any, info: RoleInfo, log_id: str, api_id: str, models: ModelList | None) -> UseEstimate:
    return role_use_estimate(conn, operations=info.cost_operations, log_model=log_id, api_id=api_id, models=models)


def _build_row(
    request: Request,
    conn: Any,
    role: str,
    models: ModelList | None,
    *,
    message: tuple[str, str] | None = None,
    open_panel: bool = False,
) -> Row:
    config_dir = _config_dir(request)
    info = role_info(role, config_dir=config_dir)
    resolved = resolve(role, config_dir=config_dir)
    default_id = default_model(role, config_dir=config_dir)
    estimate = _estimate(conn, info, resolved.log_id, resolved.api_id, models)
    is_override = resolved.source == "override"
    free_mode = resolved.source == "free_mode"
    parsed = parse_model_id(resolved.api_id)
    max_tokens = role_max_tokens(role, config_dir=config_dir) or DEFAULT_MAX_TOKENS
    warnings = _warnings(info, resolved.api_id, default_id, models, max_tokens) if is_override or free_mode else []
    return Row(
        role=role,
        group=info.group,
        estimate=estimate,
        label=info.label,
        summary=info.summary,
        model_name=friendly_name(resolved.api_id, models),
        is_override=is_override,
        free_mode=free_mode,
        paid=parsed is None or not parsed.free,
        cost_text=_cost_text(estimate, models, _unit(info.group)),
        warnings=warnings,
        message=message,
        panel=_build_panel(conn, info, resolved.api_id, resolved.log_id, models) if open_panel else None,
    )


def _build_tts_row(conn: Any, config_dir: Path, models: ModelList | None) -> Row:
    """The read-only podcast voice row. Never raises: an unusable entry replaces the Model line."""
    operations = tuple(f"podcast_tts_{fmt}" for fmt in PODCAST_FORMATS)
    try:
        entry = direct_model(TTS_KEY, config_dir=config_dir)
    except Exception as exc:  # the row must never fail the page, whatever the file holds
        log_event("tts_row_failed", error=f"{type(exc).__name__}: {exc}"[:300])
        entry = None
    # cost_log.model holds the bare Gemini id for these rows. The model is not on
    # OpenRouter's list, so only the history basis can price it.
    estimate = (
        role_use_estimate(conn, operations=operations, log_model=entry.model, api_id=entry.model, models=models)
        if entry is not None
        else UseEstimate(usd=None, basis="none")
    )
    if estimate.usd is not None and estimate.basis == "history":
        cost_text = f"about {format_cost(estimate.usd)} {_unit(TTS_GROUP)}"
    else:
        cost_text = MSG_NO_ESTIMATE
    return Row(
        role=TTS_KEY,
        group=TTS_GROUP,
        estimate=estimate,
        label=TTS_TITLE,
        summary=TTS_SUMMARY,
        model_name=entry.name if entry is not None else "",
        is_override=False,
        cost_text=cost_text,
        warnings=[],
        message=None,
        panel=None,
        fixed=True,
        fixed_tag=TTS_FIXED_TAG,
        fixed_note=TTS_FIXED_NOTE,
        model_unavailable="" if entry is not None else MSG_TTS_UNAVAILABLE,
    )


def _details(api_id: str, models: ModelList | None) -> dict[str, Any]:
    """What goes under "Details": the exact id, the price per million tokens, the context size."""
    info: ModelInfo | None = models.get(api_id) if models is not None else None
    out: dict[str, Any] = {"id": api_id, "prices": None, "context": None, "web_search_extra": False}
    if info is not None:
        out["prices"] = f"{_dollars(info.input_per_mtok)} in / {_dollars(info.output_per_mtok)} out per million tokens"
        out["context"] = info.context_length
        out["web_search_extra"] = info.web_search_price_per_request is not None
    return out


def _dollars(value: float) -> str:
    text = f"{value:.2f}".rstrip("0").rstrip(".") if value >= 1 else f"{value:.3f}".rstrip("0").rstrip(".")
    return f"${text or '0'}"


def _build_panel(conn: Any, info: RoleInfo, api_id: str, log_id: str, models: ModelList | None) -> dict[str, Any]:
    panel: dict[str, Any] = {"role": info.role, "list_ok": models is not None, "options": [], "details": None}
    panel["details"] = _details(api_id, models)
    if models is None:
        return panel
    unit = _unit(info.group)
    words = cost_words(models)
    estimates = role_use_estimates(conn, operations=info.cost_operations, models=models)
    options: list[dict[str, str]] = []
    for mid, name in display_names(models).items():
        label = f"{name} · {words[mid]}"
        est = estimates[mid]
        if est.usd is not None:
            label += f" · about {format_cost(est.usd)} {unit}"
        options.append({"name": name, "label": label})
    panel["options"] = options
    return panel


def _render(request: Request, name: str, context: dict[str, Any], status_code: int = 200) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(
        request=request, name=name, context=context, status_code=status_code
    )


def _no_such_role(request: Request) -> HTMLResponse:
    return _render(request, "settings/_models_error.html", {"message": MSG_NO_SUCH_ROLE}, 400)


def _open_db(request: Request) -> Any:
    return closing(connect(request.app.state.db_path, timeout=30))


# ── GET ──────────────────────────────────────────────────────────────────────


@router.get("/", response_class=HTMLResponse)
def get_models(request: Request) -> HTMLResponse:
    config_dir = _config_dir(request)
    models = fetch_models()
    roles = choosable_roles(config_dir=config_dir)
    with _open_db(request) as conn:
        rows = [_build_row(request, conn, r, models) for r in roles]
        rows.append(_build_tts_row(conn, config_dir, models))
    groups = [
        {"heading": GROUP_HEADINGS[g], "rows": [r for r in rows if r.group == g]}
        for g in GROUPS
        if any(r.group == g for r in rows)
    ]
    return _render(
        request,
        "settings/models.html",
        {
            "groups": groups,
            "total": _total_sentence(rows),
            "list_unavailable": models is None,
            "unavailable_message": MSG_LIST_UNAVAILABLE,
            "unreadable": overrides_unreadable(config_dir=config_dir),
            "unreadable_message": MSG_UNREADABLE,
            "free_mode_on": free_mode_enabled(config_dir),
            "still_paid": _still_paid_sentence(rows) if free_mode_enabled(config_dir) else None,
        },
    )


@router.get("/{role}/panel", response_class=HTMLResponse)
def get_panel(request: Request, role: str) -> HTMLResponse:
    config_dir = _config_dir(request)
    if role not in choosable_roles(config_dir=config_dir):
        return _no_such_role(request)
    models = fetch_models()
    info = role_info(role, config_dir=config_dir)
    resolved = resolve(role, config_dir=config_dir)
    with _open_db(request) as conn:
        panel = _build_panel(conn, info, resolved.api_id, resolved.log_id, models)
    return _render(
        request,
        "settings/_models_panel.html",
        {"panel": panel, "unavailable_message": MSG_LIST_UNAVAILABLE},
    )


@router.get("/{role}/row", response_class=HTMLResponse)
def get_row(request: Request, role: str) -> HTMLResponse:
    config_dir = _config_dir(request)
    if role not in choosable_roles(config_dir=config_dir):
        return _no_such_role(request)
    models = fetch_models()
    with _open_db(request) as conn:
        row = _build_row(request, conn, role, models)
    return _render_row(request, row)


def _render_row(request: Request, row: Row, *, clear_banner: bool = False) -> HTMLResponse:
    return _render(
        request,
        "settings/_models_row.html",
        {"row": row, "unavailable_message": MSG_LIST_UNAVAILABLE, "clear_banner": clear_banner},
    )


# ── POST ─────────────────────────────────────────────────────────────────────


def _record(request: Request, role: str, old: str | None, new: str | None) -> None:
    summary = f"{role}: {old or 'default'} → {new or 'default'}"
    try:
        with _open_db(request) as conn:
            record_lever(
                conn,
                "model_overrides",
                changed_by=CHANGED_BY,
                change_summary=summary,
                base=Path(request.app.state.base_root),
            )
    except Exception as exc:  # provenance must never fail the save
        log_event("config_change_record_failed", lever="model_overrides", role=role, error=type(exc).__name__)


@router.post("/", response_class=HTMLResponse)
def post_models(
    request: Request,
    action: str = Form(default="save"),
    role: str = Form(default=""),
    model: str = Form(default=""),
    model_advanced: str = Form(default=""),
) -> Response:
    """Save one role's model (``action=save``) or return it to the shipped default (``action=clear``)."""
    config_dir = _config_dir(request)
    if role not in choosable_roles(config_dir=config_dir):
        return _no_such_role(request)
    if action not in ("save", "clear"):
        return _render(request, "settings/_models_error.html", {"message": MSG_NO_SUCH_ROLE}, 400)

    def show(
        models: ModelList | None, message: tuple[str, str] | None, *, open_panel: bool, clear_banner: bool = False
    ) -> HTMLResponse:
        with _open_db(request) as conn:
            row = _build_row(request, conn, role, models, message=message, open_panel=open_panel)
        return _render_row(request, row, clear_banner=clear_banner)

    info = role_info(role, config_dir=config_dir)
    default_id = default_model(role, config_dir=config_dir)
    new_id: str | None = None
    models: ModelList | None
    if action == "clear":
        models = fetch_models()
    else:
        text = (model_advanced or "").strip() or (model or "").strip()
        reason = reject_reason(text)
        if not text:
            return show(fetch_models(), ("error", MSG_NOT_AN_ID), open_panel=True)
        if reason in ("alias", "router", "variant"):
            return show(fetch_models(), ("error", MSG_MOVING_TARGET), open_panel=True)
        # Fetched with no lock held: set_override takes the resolver's write lock itself.
        models = fetch_models(fresh=True)
        if models is None:
            return show(None, ("error", MSG_LIST_UNAVAILABLE), open_panel=True)
        chosen = resolve_pick(text, models)
        if chosen is None:
            # Neither a listed id nor exactly a shown name. Text that is not id-shaped was no id at all.
            problem = MSG_NOT_AN_ID if reason == "shape" else MSG_NOT_OFFERED
            return show(models, ("error", problem), open_panel=True)
        resolved = resolve(role, config_dir=config_dir)
        if resolved.source == "free_mode" and chosen == resolved.api_id:
            # #1355: the row shows free mode's own id. Saving it back is no change, and
            # writing it would turn a free-mode id into a lasting override.
            log_event("model_override_free_mode_id_skipped", role=role)
            return show(models, None, open_panel=False)
        new_id = None if chosen == default_id else chosen

    try:
        change = set_override(role, new_id, config_dir=config_dir)
    except OSError as exc:
        log_event("model_override_write_failed", role=role, error=type(exc).__name__, detail=str(exc)[:200])
        return show(models, ("error", MSG_WRITE_FAILED), open_panel=action == "save")
    if change.replaced_unreadable:
        log_event("model_overrides_replaced_unreadable", role=role)
    _record(request, role, change.previous, new_id)

    if new_id is None:
        shown = friendly_name(default_id or "", models)
        text = f"Saved. The next {info.use_noun} will use the default, {shown}."
    else:
        text = f"Saved. The next {info.use_noun} will use {friendly_name(new_id, models)}."
    return show(models, ("ok", text), open_panel=False, clear_banner=True)
