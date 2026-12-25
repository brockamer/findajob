// src/findajob/web/static/onboarding-stream.js
//
// SSE consumer for the onboarding interview chat (#740, extended #755).
//
// Replaces HTMX's request/response cycle for /onboarding/interview/turn with
// a streaming fetch that consumes Server-Sent Events from
// POST /onboarding/interview/turn-stream. As the LLM emits FILE blocks over
// 60-180s, each <<<END FILE: name>>> close marker arrives as an SSE
// "captured" event and renders a transient chip in #stream-progress; the
// final "finish" event delivers the rendered assistant bubble plus the
// progress-row + finalize-block data.
//
// #755 kickoff path: when the chat container carries
// data-kickoff-pending="true" (server-rendered when history is empty), the
// init() handler auto-fires a POST to /turn-stream with the kickoff message
// read from data-kickoff-message. The kickoff turn flows through the same
// consumeStream / handleFinish path as a user turn — same persistence,
// same UI updates. Error paths discriminate on data.kind:
//   - kickoff_failed → render a "Retry greeting" affordance (not the
//     generic banner) so the user has a clear recovery action
//   - kickoff_replay → silently reload (the kickoff already fired in
//     another tab; the page's GET handler now renders the greeting from
//     persisted history)
//   - free_paused (#1355; on the kickoff turn it arrives as kickoff_failed
//     with original_kind free_paused) → the server's sentence alone, with no
//     "Something went wrong" / "Could not start" heading: nothing failed.
//     A pre-stream 402 carries the same case as the X-Findajob-Toast-Detail
//     response header, set only on a free-mode refusal.
//
// XSS posture: every string-interpolated value passes through escapeHtml(),
// encodeURIComponent(), or Number()-coercion. The only raw HTML accepted is
// data.assistant_html, which the server pre-renders via render_chat_assistant_html()
// — same trust contract as templates/onboarding/_turn_bubble.html's
// `{{ rendered_content | safe }}`. All HTML insertion goes through replaceHtml()
// which clears textContent first then uses insertAdjacentHTML, never raw
// innerHTML assignment.
//
// DRIFT GUARD: the bubble markup below mirrors templates/onboarding/_turn_bubble.html.
// If that template changes structure (classes, wrappers), update renderUserBubble
// and renderAssistantBubble here too.

(function () {
  function escapeHtml(s) {
    return (s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  // Clears any existing content via textContent, then injects html via
  // insertAdjacentHTML. Callers must pass HTML built from escapeHtml-sanitized
  // inputs (or server-rendered trusted HTML for the assistant bubble).
  function replaceHtml(el, html) {
    if (!el) return;
    el.textContent = '';
    if (html) el.insertAdjacentHTML('afterbegin', html);
  }

  function clearEl(el) {
    if (el) el.textContent = '';
  }

  function renderUserBubble(text) {
    return ''
      + '<div class="rounded p-3 bg-blue-50 border border-blue-200" data-role="user">'
      +   '<div class="text-xs uppercase tracking-wide text-slate-500 mb-1">user</div>'
      +   '<div class="whitespace-pre-wrap text-sm">' + escapeHtml(text) + '</div>'
      + '</div>';
  }

  function renderAssistantBubble(safeHtml) {
    return ''
      + '<div class="rounded p-3 bg-slate-50 border border-slate-200" data-role="assistant">'
      +   '<div class="text-xs uppercase tracking-wide text-slate-500 mb-1">assistant</div>'
      +   '<div class="prose prose-sm max-w-none text-sm">' + (safeHtml || '') + '</div>'
      + '</div>';
  }

  function renderProgressRow(data) {
    var captured = Number(data.captured_count) || 0;
    var required = Number(data.required_count) || 0;
    var cost = Number(data.cumulative_cost_usd) || 0;
    var html = ''
      + '<span class="inline-flex items-center px-2 py-1 rounded bg-slate-100 border"'
      +       ' data-captured-count="' + captured + '"'
      +       ' data-required-count="' + required + '">'
      +   'Captured ' + captured + ' of ' + required + ' required blocks'
      + '</span>'
      + '<span class="inline-flex items-center px-2 py-1 rounded bg-slate-100 border"'
      +       ' data-cumulative-cost-usd="' + cost.toFixed(4) + '"'
      +       ' title="Sum of OpenRouter\'s reported per-turn cost. Matches your OpenRouter dashboard.">'
      +   '$' + cost.toFixed(2) + ' spent'
      + '</span>';
    if (data.finalize_ready) {
      html += '<span class="text-green-700 font-medium">Everything is captured. Finalize is below the last message.</span>';
    }
    return html;
  }

  function renderFinalizeBlock(data, sessionId) {
    if (!data.finalize_ready) return '';
    var keyHint = data.keys_collected
      ? '<p class="text-xs text-green-900">Using OpenRouter key from Step 1 '
        + '(<code>***' + escapeHtml(data.openrouter_last4 || '') + '</code>).</p>'
      : '';
    return ''
      + '<h2 class="font-semibold text-green-900">Finalize onboarding</h2>'
      + '<p class="text-sm text-green-900">'
      +   'All required blocks have been emitted. Click Finalize and we\'ll verify '
      +   'your OpenRouter key and write your config files.'
      + '</p>'
      + keyHint
      + '<form action="/onboarding/interview/' + encodeURIComponent(sessionId) + '/finalize"'
      +       ' method="post" hx-boost="false" class="space-y-2">'
      +   '<button type="submit" class="px-4 py-2 bg-green-700 text-white rounded hover:bg-green-800">Finalize</button>'
      + '</form>';
  }

  function renderErrorBanner(message) {
    return ''
      + '<div class="border border-red-300 bg-red-50 text-red-900 px-4 py-3 rounded">'
      +   '<p class="font-medium">Something went wrong</p>'
      +   '<p class="text-sm mt-1 whitespace-pre-wrap">' + escapeHtml(message) + '</p>'
      +   '<p class="text-xs mt-2 text-red-700">You can keep typing to retry — the previous turn is preserved.</p>'
      + '</div>';
  }

  // #1355: a free-mode pause or refusal. The sentence says what happened and
  // what to do, so it is shown alone, with no failure heading.
  function renderFreeModeNotice(message) {
    return ''
      + '<div class="border border-amber-300 bg-amber-50 text-amber-900 px-4 py-3 rounded">'
      +   '<p class="text-sm whitespace-pre-wrap">' + escapeHtml(message) + '</p>'
      + '</div>';
  }

  // The marker a free-mode 402 carries (web/launch_refusal.py TOAST_DETAIL_HEADER).
  var FREE_MODE_HEADER = 'X-Findajob-Toast-Detail';

  // Pre-stream HTTP error → an Error carrying the server's `detail` and, for a
  // free-mode refusal, freeMode = true.
  function preStreamError(resp) {
    var freeMode = resp.headers.get(FREE_MODE_HEADER) === '1';
    function make(text) {
      var err = new Error(text);
      err.freeMode = freeMode;
      return err;
    }
    return resp.json().then(function (j) {
      throw make((j && j.detail) || ('HTTP ' + resp.status));
    }, function () {
      throw make('HTTP ' + resp.status);
    });
  }

  // #755: kickoff-specific failure UX. Distinct from renderErrorBanner so
  // the user has an explicit recovery action (button) rather than a hint
  // to "keep typing" (which doesn't apply when there's no greeting yet to
  // continue from). Amber styling instead of red — less alarming for what
  // is often a transient cold-model issue.
  // freeMode (#1355): leave out the heading; the Retry button stays.
  function renderKickoffRetry(message, freeMode) {
    return ''
      + '<div class="border border-amber-300 bg-amber-50 text-amber-900 px-4 py-3 rounded">'
      +   (freeMode ? '' : '<p class="font-medium">Could not start the interview</p>')
      +   '<p class="text-sm ' + (freeMode ? '' : 'mt-1 ') + 'whitespace-pre-wrap">' + escapeHtml(message) + '</p>'
      +   '<button type="button" data-kickoff-retry'
      +     ' class="mt-2 px-3 py-1 bg-amber-600 text-white rounded hover:bg-amber-700 disabled:opacity-60 text-sm">'
      +     'Retry greeting'
      +   '</button>'
      + '</div>';
  }

  function appendCapturedChip(progressEl, name) {
    var chip = document.createElement('span');
    chip.className = 'inline-flex items-center px-2 py-1 rounded bg-amber-50 border border-amber-200 text-xs text-amber-900';
    chip.textContent = '📄 ' + name + ' captured';
    progressEl.appendChild(chip);
  }

  function setFormDisabled(form, disabled) {
    var controls = form.querySelectorAll('button, textarea');
    Array.prototype.forEach.call(controls, function (el) {
      el.disabled = disabled;
    });
  }

  // ── Where the page stands (#1120) ─────────────────────────────────────────
  // The page scrolls, not a box in it. A reader at its end is followed; one who
  // has scrolled up is never moved. Only their own scrolling changes that: text
  // added below them fires no scroll event.
  var following = true;

  function pageEnd() {
    return document.documentElement.scrollHeight - window.innerHeight;
  }

  function atEnd() {
    return pageEnd() - window.scrollY < 16;
  }

  function toEnd() {
    window.scrollTo(0, pageEnd());
    following = true;
    notice('');
  }

  function keepEnd() {
    if (following) toEnd();
  }

  // The start of a message, so that a long reply is read from its top.
  function toTopOf(selector) {
    var el = document.querySelector(selector);
    if (!el) return;
    window.scrollTo(0, el.getBoundingClientRect().top + window.scrollY - 16);
    following = atEnd();
    notice('');
  }

  // One line in the reply form, for a reader who has scrolled up: what arrived, and where it is.
  // An empty text takes it away.
  var noticeTarget = '';

  function notice(text, target) {
    var el = document.getElementById('reply-notice');
    if (!el) return;
    noticeTarget = text ? target : '';
    el.textContent = text;
    el.hidden = !text;
  }

  function noticeClicked() {
    var el = document.querySelector(noticeTarget);
    if (!el) return;
    toTopOf(noticeTarget);  // takes the notice away, and the focus with it
    el.tabIndex = -1;
    el.focus({ preventScroll: true });
  }

  var REPLY = '#messages > :last-child';
  var PROBLEM = '#error-slot > *';

  function showReply(wasFollowing) {
    if (wasFollowing) toTopOf(REPLY);
    else notice('A new reply is below. Show it.', REPLY);
  }

  function showProblem() {
    if (!document.querySelector(PROBLEM)) return;
    if (following) toTopOf(PROBLEM);
    else notice('There is a problem below. Show it.', PROBLEM);
  }

  function setUpPage(form) {
    var field = form.querySelector('textarea[name="message"]');
    var grip = document.getElementById('reply-grip');
    var root = document.documentElement;

    // Every link and form here is a full load. This script starts once per load, so a page that
    // htmx puts back (the Back button) would be without it. This runs before htmx reads the page.
    document.body.setAttribute('hx-boost', 'false');

    window.addEventListener('scroll', function () {
      following = atEnd();
      var target = noticeTarget && document.querySelector(noticeTarget);
      if (target && target.getBoundingClientRect().top < form.getBoundingClientRect().top - 24) notice('');
    }, { passive: true });
    document.getElementById('reply-notice').addEventListener('click', noticeClicked);
    // The Tab key can reach a link or a button that stands behind the form.
    document.addEventListener('focusin', function (e) {
      if (form.contains(e.target)) return;
      requestAnimationFrame(function () {
        var hidden = e.target.getBoundingClientRect().bottom + 8 - form.getBoundingClientRect().top;
        if (hidden > 0 && e.target.offsetHeight < 200) window.scrollBy(0, hidden);
      });
    });

    // A phone's keyboard covers the bottom of the window without changing its height.
    var visual = window.visualViewport;
    function measure() {
      var covered = Math.max(0, window.innerHeight - visual.height - visual.offsetTop);
      root.style.setProperty('--keyboard', (visual.scale > 1.01 ? 0 : Math.round(covered)) + 'px');
      root.style.setProperty('--visible', Math.round(visual.height * visual.scale) + 'px');
    }
    if (visual) {
      visual.addEventListener('resize', function () { measure(); keepEnd(); });
      visual.addEventListener('scroll', measure);
      measure();
    }
    // The form grew (the field was dragged taller, or a line wrapped): the last message stays in sight.
    if (window.ResizeObserver) new ResizeObserver(keepEnd).observe(form);

    function setHeight(px) {
      var most = parseFloat(getComputedStyle(field).maxHeight) || px;
      field.style.height = Math.round(Math.max(48, Math.min(most, px))) + 'px';
      grip.setAttribute('aria-valuemax', Math.round(most));
      grip.setAttribute('aria-valuenow', field.offsetHeight);
    }
    if (grip) {
      grip.setAttribute('aria-valuemin', 48);
      grip.setAttribute('aria-valuenow', field.offsetHeight);
      grip.addEventListener('pointerdown', function (e) {
        var startY = e.clientY;
        var startHeight = field.offsetHeight;
        function move(ev) { setHeight(startHeight + startY - ev.clientY); }
        function stop() {
          grip.removeEventListener('pointermove', move);
          grip.removeEventListener('pointerup', stop);
          grip.removeEventListener('pointercancel', stop);
        }
        e.preventDefault();
        grip.setPointerCapture(e.pointerId);
        grip.addEventListener('pointermove', move);
        grip.addEventListener('pointerup', stop);
        grip.addEventListener('pointercancel', stop);
      });
      grip.addEventListener('keydown', function (e) {
        if (e.key !== 'ArrowUp' && e.key !== 'ArrowDown') return;
        e.preventDefault();
        setHeight(field.offsetHeight + (e.key === 'ArrowUp' ? 24 : -24));
      });
    }

    // Open at the newest message, or at a problem the page has to show, which stands below it.
    // Once more after load, when the styles have settled.
    // An empty chat is followed from the start, for the first greeting.
    var open = document.querySelector(PROBLEM) ? function () { toTopOf(PROBLEM); }
      : document.querySelector(REPLY) ? function () { toTopOf(REPLY); } : keepEnd;
    if ('scrollRestoration' in history) history.scrollRestoration = 'manual';
    open();
    window.addEventListener('load', function () { requestAnimationFrame(open); });
  }

  // Parse buffered SSE bytes into {events, remaining}. Each event is delimited
  // by '\n\n'. Each event has zero or more 'event: type' and 'data: line' fields.
  function parseSseBuffer(buffer) {
    var events = [];
    var idx;
    while ((idx = buffer.indexOf('\n\n')) >= 0) {
      var raw = buffer.slice(0, idx);
      buffer = buffer.slice(idx + 2);
      var lines = raw.split('\n');
      var eventType = 'message';
      var dataLines = [];
      for (var i = 0; i < lines.length; i++) {
        var line = lines[i];
        if (line.indexOf('event: ') === 0) {
          eventType = line.slice('event: '.length).trim();
        } else if (line.indexOf('data: ') === 0) {
          dataLines.push(line.slice('data: '.length));
        }
      }
      if (dataLines.length) {
        try {
          var data = JSON.parse(dataLines.join('\n'));
          events.push({ event: eventType, data: data });
        } catch (e) {
          // Malformed JSON — skip but don't abort the stream.
        }
      }
    }
    return { events: events, remaining: buffer };
  }

  function attachHandler(form) {
    var endpoint = form.getAttribute('data-stream-endpoint');
    if (!endpoint) return;

    form.addEventListener('submit', function (e) {
      e.preventDefault();
      var textarea = form.querySelector('textarea[name="message"]');
      var sessionInput = form.querySelector('input[name="session_id"]');
      if (!textarea || !sessionInput) return;
      var message = textarea.value;
      var sessionId = sessionInput.value;
      if (!message.trim()) return;

      var messagesEl = document.getElementById('messages');
      var streamProgressEl = document.getElementById('stream-progress');
      var progressRowEl = document.getElementById('progress-row');
      var finalizeEl = document.getElementById('finalize-block');
      var errorSlotEl = document.getElementById('error-slot');
      var thinkingEl = document.getElementById('turn-thinking');

      clearEl(streamProgressEl);
      clearEl(errorSlotEl);
      if (thinkingEl) thinkingEl.style.display = 'flex';
      setFormDisabled(form, true);
      toEnd();  // they sent a message: show that it is being answered

      var fd = new FormData();
      fd.append('session_id', sessionId);
      fd.append('message', message);

      fetch(endpoint, { method: 'POST', body: fd, credentials: 'same-origin' })
        .then(function (resp) {
          if (!resp.ok) {
            // Pre-stream HTTP errors (402/404/503) — body is JSON with `detail`.
            return preStreamError(resp);
          }
          return consumeStream(resp.body, {
            form: form,
            textarea: textarea,
            sessionId: sessionId,
            message: message,
            messagesEl: messagesEl,
            streamProgressEl: streamProgressEl,
            progressRowEl: progressRowEl,
            finalizeEl: finalizeEl,
            errorSlotEl: errorSlotEl,
            thinkingEl: thinkingEl,
          });
        })
        .catch(function (err) {
          if (thinkingEl) thinkingEl.style.display = 'none';
          clearEl(streamProgressEl);
          var text = (err && err.message) || 'Request failed.';
          replaceHtml(errorSlotEl, err && err.freeMode ? renderFreeModeNotice(text) : renderErrorBanner(text));
          setFormDisabled(form, false);
          showProblem();
        });
    });
  }

  function consumeStream(body, ctx) {
    var reader = body.getReader();
    var decoder = new TextDecoder('utf-8');
    var buffer = '';
    var firstTerminalEventSeen = false;

    function pump() {
      return reader.read().then(function (result) {
        if (result.done) {
          if (!firstTerminalEventSeen) {
            if (ctx.thinkingEl) ctx.thinkingEl.style.display = 'none';
            clearEl(ctx.streamProgressEl);
            replaceHtml(ctx.errorSlotEl, renderErrorBanner('Stream ended without a final response. Please retry.'));
            setFormDisabled(ctx.form, false);
            showProblem();
          }
          return;
        }
        buffer += decoder.decode(result.value, { stream: true });
        var parsed = parseSseBuffer(buffer);
        buffer = parsed.remaining;
        for (var i = 0; i < parsed.events.length; i++) {
          var evt = parsed.events[i];
          if (evt.event === 'captured') {
            if (ctx.streamProgressEl) appendCapturedChip(ctx.streamProgressEl, evt.data.name || '?');
            keepEnd();
          } else if (evt.event === 'finish') {
            handleFinish(evt.data, ctx);
            firstTerminalEventSeen = true;
          } else if (evt.event === 'error') {
            handleError(evt.data, ctx);
            firstTerminalEventSeen = true;
          }
        }
        return pump();
      });
    }

    return pump();
  }

  function handleFinish(data, ctx) {
    var wasFollowing = following;
    if (ctx.messagesEl) {
      ctx.messagesEl.insertAdjacentHTML('beforeend', renderUserBubble(data.user_message || ctx.message));
      ctx.messagesEl.insertAdjacentHTML('beforeend', renderAssistantBubble(data.assistant_html || ''));
    }
    replaceHtml(ctx.progressRowEl, renderProgressRow(data));
    if (ctx.finalizeEl) {
      replaceHtml(ctx.finalizeEl, renderFinalizeBlock(data, ctx.sessionId));
      ctx.finalizeEl.className = data.finalize_ready
        ? 'border border-green-300 bg-green-50 rounded p-4 space-y-3 mt-4'
        : '';
    }
    clearEl(ctx.streamProgressEl);
    clearEl(ctx.errorSlotEl);
    if (ctx.thinkingEl) ctx.thinkingEl.style.display = 'none';
    ctx.textarea.value = '';
    setFormDisabled(ctx.form, false);
    showReply(wasFollowing);
  }

  function handleError(data, ctx) {
    showError(data, ctx);
    showProblem();
  }

  function showError(data, ctx) {
    var kind = data && data.kind;

    if (kind === 'kickoff_replay') {
      // #755: the kickoff was already fired (e.g. another tab won the
      // race, or the user navigated back/forward mid-stream). The page's
      // GET handler will now render the greeting from persisted history;
      // silent reload is the simplest path to the correct state.
      window.location.reload();
      return;
    }

    if (kind === 'kickoff_failed') {
      // #755: the kickoff LLM call errored. Show the retry-greeting
      // affordance instead of the generic "keep typing" banner —
      // there's no greeting yet to continue from.
      replaceHtml(ctx.errorSlotEl, renderKickoffRetry(data.message || 'Greeting failed.', data.original_kind === 'free_paused'));
      clearEl(ctx.streamProgressEl);
      if (ctx.thinkingEl) ctx.thinkingEl.style.display = 'none';
      if (ctx.form) setFormDisabled(ctx.form, false);
      return;
    }

    if (kind === 'free_paused') {
      // #1355: a free-mode pause mid-turn. The sentence alone; the textarea keeps its text.
      replaceHtml(ctx.errorSlotEl, renderFreeModeNotice(data.message || ''));
      clearEl(ctx.streamProgressEl);
      if (ctx.thinkingEl) ctx.thinkingEl.style.display = 'none';
      setFormDisabled(ctx.form, false);
      return;
    }

    replaceHtml(ctx.errorSlotEl, renderErrorBanner(data.message || 'The turn failed.'));
    clearEl(ctx.streamProgressEl);
    if (ctx.thinkingEl) ctx.thinkingEl.style.display = 'none';
    // Keep the textarea contents so the user can edit + retry.
    setFormDisabled(ctx.form, false);
  }

  // #755: auto-fire the kickoff turn against /turn-stream when the chat
  // page loads with data-kickoff-pending="true". Reuses consumeStream +
  // handleFinish so the kickoff renders identically to a user turn (user
  // bubble "Begin the interview." + assistant greeting). The server-side
  // /turn-stream guard catches the rare second-tab race; the kickoff_failed
  // discriminator in the SSE error event routes us to the retry affordance.
  function autoFireKickoff() {
    var container = document.querySelector('[data-kickoff-pending="true"]');
    if (!container) return;

    var sessionId = container.getAttribute('data-session-id');
    var kickoffMessage = container.getAttribute('data-kickoff-message');
    if (!sessionId || !kickoffMessage) return;

    var messagesEl = document.getElementById('messages');
    var streamProgressEl = document.getElementById('stream-progress');
    var progressRowEl = document.getElementById('progress-row');
    var finalizeEl = document.getElementById('finalize-block');
    var errorSlotEl = document.getElementById('error-slot');
    var thinkingEl = document.getElementById('turn-thinking');
    // Reuse the user-turn form for disabled-state semantics: if the user
    // tries to submit a real turn while the kickoff is in flight, the form
    // is already disabled and a textarea/button race is avoided.
    var form = document.querySelector('form[data-stream-endpoint]');

    clearEl(streamProgressEl);
    clearEl(errorSlotEl);
    if (thinkingEl) thinkingEl.style.display = 'flex';
    if (form) setFormDisabled(form, true);
    toEnd();

    var fd = new FormData();
    fd.append('session_id', sessionId);
    fd.append('message', kickoffMessage);

    fetch('/onboarding/interview/turn-stream', { method: 'POST', body: fd, credentials: 'same-origin' })
      .then(function (resp) {
        if (!resp.ok) {
          return preStreamError(resp);
        }
        return consumeStream(resp.body, {
          form: form,
          textarea: form ? form.querySelector('textarea[name="message"]') : null,
          sessionId: sessionId,
          message: kickoffMessage,
          messagesEl: messagesEl,
          streamProgressEl: streamProgressEl,
          progressRowEl: progressRowEl,
          finalizeEl: finalizeEl,
          errorSlotEl: errorSlotEl,
          thinkingEl: thinkingEl,
        });
      })
      .catch(function (err) {
        if (thinkingEl) thinkingEl.style.display = 'none';
        clearEl(streamProgressEl);
        // Pre-stream HTTP errors (502/503/network) — treat as kickoff_failed
        // since the user is still in the kickoff phase. The retry button
        // re-fires through this same function.
        replaceHtml(errorSlotEl, renderKickoffRetry((err && err.message) || 'Kickoff failed.', !!(err && err.freeMode)));
        if (form) setFormDisabled(form, false);
        showProblem();
      });
  }

  function attachKickoffRetryHandler() {
    document.addEventListener('click', function (e) {
      var btn = e.target && e.target.closest ? e.target.closest('[data-kickoff-retry]') : null;
      if (!btn) return;
      e.preventDefault();
      btn.disabled = true;
      autoFireKickoff();
    });
  }

  function init() {
    var forms = document.querySelectorAll('form[data-stream-endpoint]');
    Array.prototype.forEach.call(forms, attachHandler);
    if (forms.length) setUpPage(forms[0]);
    attachKickoffRetryHandler();
    autoFireKickoff();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
