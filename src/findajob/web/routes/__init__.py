"""Aggregates all sub-module routers into a single `router` the app includes."""

from fastapi import APIRouter, Depends

from findajob.web.htmx_guard import require_htmx
from findajob.web.onboarding_guard import require_onboarding_complete
from findajob.web.routes import (
    about,
    all_jobs,
    archive_closed,
    board,
    board_actions,
    config,
    decide,
    docs,
    exclusion_rule,
    filter_proposals,
    gmail_config,
    gmail_link,
    healthz,
    ingest,
    jobs,
    landing,
    learned,
    materials,
    next_steps,
    notifications,
    onboarding,
    onboarding_connections,
    onboarding_feed_check,
    onboarding_feed_config,
    onboarding_gmail_config,
    onboarding_openrouter,
    onboarding_restore,
    onboarding_spend_ceiling,
    onboarding_timezone,
    rejections_review,
    score_check,
    settings_active_sources,
    settings_archive_old,
    settings_backup,
    settings_connections,
    settings_excluded_employers,
    settings_feed_urls,
    settings_free_mode,
    settings_gemini,
    settings_models,
    settings_reject_reasons,
    settings_search_pause,
    settings_spend_ceiling,
    settings_timezone,
    speculative,
    spending,
    tools,
    tools_actions,
    tools_critique,
    tools_logs,
    ui,
    update,
)
from findajob.web.switch_over import full_page_only, redirect_old_page

_guard = [Depends(require_onboarding_complete)]
# #1406: the old board, materials and home pages answer a GET with a 302 to the redesigned page. After
# _guard on purpose: dependencies run in order, so a fresh stack still goes to /onboarding/ first.
# FINDAJOB_CLASSIC_PAGES=1 turns it off (temporary rollback switch; #1407 removes it).
_moved = [Depends(redirect_old_page)]
# #1406: the classic layout boosts its links and forms, and htmx would swap a redesigned page under the
# classic <head>. On every router that renders ui/base.html, a boosted GET answers HX-Redirect so the
# browser loads the page in full. Not switch-gated: these pages exist with FINDAJOB_CLASSIC_PAGES=1 too.
_full_page = [Depends(full_page_only)]
# HX-Request gate for routers whose every POST is HTMX-driven (no plain
# <form> reaches them). Mixed modules apply it per route instead. The
# inventory in tests/test_web_htmx_guard.py enforces both directions.
_htmx = [Depends(require_htmx)]

router = APIRouter()
router.include_router(materials.router, dependencies=_guard + _moved)
router.include_router(healthz.router)
# #339 Task 9: landing route is now guarded so a fresh stack — where the
# user lands by typing the bare URL — redirects directly into onboarding
# instead of rendering the marketing-style landing page with no signal
# that onboarding is the next step. The redirect is exitable: once on
# /onboarding/ the user can navigate freely via the top nav to /tools/,
# /docs/, etc. The cached app.state.onboarding_complete flag makes the
# redirect zero-cost on every request after the first post-onboarding hit.
router.include_router(landing.router, dependencies=_guard + _moved)
router.include_router(board.router, dependencies=_guard + _moved)
router.include_router(update.router, dependencies=_guard)
router.include_router(board_actions.router, dependencies=_guard)
router.include_router(exclusion_rule.router, dependencies=_guard + _htmx)
router.include_router(ingest.router, dependencies=_htmx)
router.include_router(settings_reject_reasons.router, dependencies=_guard + _htmx)
router.include_router(settings_active_sources.router, dependencies=_guard + _htmx)
router.include_router(settings_archive_old.router, dependencies=_guard)
# Two plain-form POSTs (#1485), both answering 303 to Next steps.
router.include_router(archive_closed.router, dependencies=_guard)
router.include_router(settings_backup.router, dependencies=_guard)
router.include_router(settings_connections.router, dependencies=_guard)
router.include_router(settings_excluded_employers.router, dependencies=_guard + _htmx)
router.include_router(settings_feed_urls.router, dependencies=_guard + _htmx)
router.include_router(settings_free_mode.router)
router.include_router(settings_gemini.router, dependencies=_guard)
router.include_router(settings_models.router, dependencies=_guard + _htmx)
# Plain forms, so no _htmx: both POSTs are in PLAIN_FORM_ROUTES.
router.include_router(settings_search_pause.router, dependencies=_guard)
router.include_router(settings_spend_ceiling.router, dependencies=_guard + _htmx)
router.include_router(settings_timezone.router, dependencies=_guard + _htmx)
router.include_router(rejections_review.router, dependencies=_guard + _full_page)
router.include_router(filter_proposals.router, dependencies=_guard + _full_page)
router.include_router(score_check.router, dependencies=_guard + _full_page)
router.include_router(speculative.router, dependencies=_guard)
router.include_router(config.router, dependencies=_htmx)
router.include_router(gmail_config.router, dependencies=_htmx)
# #1077: the public single-use credential page. Deliberately NO dependencies: the mailbox owner
# has no sign-in here and the instance may still be in onboarding (no onboarding guard), and the
# page is a plain <form> post (no HX-Request gate). The auth middleware lets exactly this path
# shape through while a sign-in pair is in force; the cross-site middleware still covers its POST.
router.include_router(gmail_link.router)
router.include_router(tools.router)
router.include_router(tools_actions.router)
router.include_router(tools_critique.router)
router.include_router(tools_logs.router)
router.include_router(onboarding.router)
router.include_router(onboarding_feed_check.router)
router.include_router(onboarding_feed_config.router)
router.include_router(onboarding_gmail_config.router)
router.include_router(onboarding_connections.router)
router.include_router(onboarding_openrouter.router)
router.include_router(onboarding_restore.router)
router.include_router(onboarding_spend_ceiling.router)
router.include_router(onboarding_timezone.router)
router.include_router(docs.router)
router.include_router(notifications.router, dependencies=_guard)
router.include_router(ui.router, dependencies=_guard + _full_page)
router.include_router(jobs.router, dependencies=_guard + _full_page)
# The decide deck (#1402): one GET page, behind the onboarding guard like the job page.
router.include_router(decide.router, dependencies=_guard + _full_page)
# The All jobs list (#1403): GET pages plus one plain-form POST (row choices), behind the onboarding
# guard. Linked from the top bar.
router.include_router(all_jobs.router, dependencies=_guard + _full_page)
# The Next steps home (#1404): two GET routes (the page and its poll fragment), behind the onboarding
# guard. Linked from the top bar.
router.include_router(next_steps.router, dependencies=_guard + _full_page)
# The Learned page (#1405): one GET route, behind the onboarding guard. Linked from the top bar.
router.include_router(learned.router, dependencies=_guard + _full_page)
# The Spending page (#1405): one GET route, behind the onboarding guard. Linked from the Setup menu.
router.include_router(spending.router, dependencies=_guard + _full_page)
# The About page (#1406): one GET route, behind the onboarding guard. Holds the version line.
router.include_router(about.router, dependencies=_guard + _full_page)
