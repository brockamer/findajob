// The All jobs list (#1403). Small jobs: the Copy link button (the copy itself is in
// clipboard.js, loaded first), and the current chip scrolled into view on a phone, where the chip
// row scrolls sideways. Each does nothing when its element is not on the page. The address bar is
// never written: the page URL is the only URL it holds (#1218).
(function () {
  var COPIED = 'Link copied.';
  var FAILED = "Couldn't copy the link. Copy it from the address bar.";
  var timer = null;

  function say(text) {
    var status = document.querySelector('[data-copy-status]');
    if (!status) return;
    status.textContent = text;
    if (timer) clearTimeout(timer);
    timer = setTimeout(function () {
      status.textContent = '';
      timer = null;
    }, 3000);
  }

  var button = document.querySelector('[data-copy-link]');
  if (button) {
    button.addEventListener('click', function () {
      // clipboard.js (loaded first) answers true or false; with it missing, say it did not copy.
      if (!window.findajobCopyText) {
        say(FAILED);
        return;
      }
      window.findajobCopyText(location.href).then(
        function (copied) { say(copied ? COPIED : FAILED); },
        function () { say(FAILED); }
      );
    });
  }

  var current = document.querySelector('.jchips .chip.on');
  if (current && current.scrollIntoView) {
    current.scrollIntoView({ block: 'nearest', inline: 'center' });
  }

  // The rows in flight (#1138). One poll asks for all of them: it names each row and what it shows now, the
  // running ones first and then by place in line, up to the server's limit. The answer replaces only the
  // rows that changed. A replaced row keeps its tick and the keyboard's place, and none is replaced under an
  // open sheet or menu: the next poll brings it again.
  var LIVE_LIMIT = 50;
  var focusOn = null;

  var liveRows = function () {
    var place = function (row) {
      var line = /^line-(\d+)$/.exec(row.getAttribute('data-live'));
      return line ? parseInt(line[1], 10) + 1 : 0;
    };
    return Array.prototype.slice.call(document.querySelectorAll('.jrow[data-live]'))
      .sort(function (a, b) { return place(a) - place(b); })
      .slice(0, LIVE_LIMIT)
      .map(function (row) { return row.id.slice(3) + '~' + row.getAttribute('data-live'); })
      .join(',');
  };

  document.addEventListener('htmx:configRequest', function (event) {
    if (event.target.matches && event.target.matches('[data-live-poll]')) event.detail.parameters.live = liveRows();
  });
  document.addEventListener('htmx:oobBeforeSwap', function (event) {
    var row = event.detail.target;
    focusOn = null;
    if (!row.matches('.jrow')) return;
    if (document.querySelector('dialog[open], details.menu[open]')) {
      event.detail.shouldSwap = false;
      return;
    }
    var tick = row.querySelector('.jtick');
    var next = event.detail.fragment.querySelector('.jtick');
    if (tick && next) next.checked = tick.checked;
    var active = document.activeElement;
    if (active && row.contains(active)) {
      focusOn = {
        id: row.id,
        place: active.matches('.jtick') ? '.jtick' : active.matches('button') ? 'button' : '.jtitle'
      };
    }
  });
  document.addEventListener('htmx:oobAfterSwap', function (event) {
    // htmx fires this on every row swapped so far, not only on the newest one.
    var row = event.target;
    if (!focusOn || row.id !== focusOn.id) return;
    var place = row.querySelector(focusOn.place) || row.querySelector('.jtitle');
    focusOn = null;
    if (place) place.focus({ preventScroll: true });
  });

  // Bulk actions (#1463). The words arrive in the page; this code only counts, asks and submits.
  var form = document.getElementById('bulk-form');
  if (form) {
    var shown = form.querySelector('[data-bulk-shown]');
    var allBox = form.querySelector('[data-bulk-all]');
    var bar = form.querySelector('[data-bulk-bar]');
    var counter = form.querySelector('[data-bulk-count]');
    var confirmed = form.elements.confirmed;
    var dialog = document.getElementById('bulk-confirm');
    var question = dialog ? dialog.querySelector('[data-bulk-question]') : null;
    var saved = null;

    var rows = function () {
      return Array.prototype.slice.call(document.querySelectorAll('input[name="fp"][form="bulk-form"]'));
    };
    var allMode = function () { return !!(allBox && allBox.checked); };
    var count = function () {
      return allMode() ? parseInt(form.dataset.viewTotal, 10) || 0 : document.querySelectorAll('input[name="fp"][form="bulk-form"]:checked').length;
    };
    var update = function () {
      var n = count();
      var boxes = rows();
      var ticked = boxes.filter(function (b) { return b.checked; }).length;
      if (counter) counter.textContent = String(n);
      if (bar) bar.hidden = n === 0;
      if (shown) {
        shown.checked = boxes.length > 0 && ticked === boxes.length;
        shown.indeterminate = ticked > 0 && ticked < boxes.length;
      }
    };
    var tickAll = function (on) {
      rows().forEach(function (b) { b.checked = on; });
    };

    document.addEventListener('change', function (event) {
      var t = event.target;
      if (!t || !t.matches) return;
      if (t.matches('input[name="fp"][form="bulk-form"]')) {
        if (!t.checked && allBox) allBox.checked = false;
      } else if (t === shown) {
        tickAll(shown.checked);
        if (!shown.checked && allBox) allBox.checked = false;
      } else if (t === allBox) {
        tickAll(allBox.checked);
      } else {
        return;
      }
      update();
    });

    // Enter in a tick box would submit the form with its first button, skipping the confirm.
    document.addEventListener('keydown', function (event) {
      var t = event.target;
      if (event.key === 'Enter' && t && t.type === 'checkbox' && t.form === form) event.preventDefault();
    });

    document.addEventListener('htmx:afterSwap', function () {
      if (allMode()) tickAll(true);
      update();
    });
    // After every poll: a row that was only taken off the list fires no swap event.
    document.addEventListener('htmx:afterRequest', function (event) {
      if (event.target.matches && event.target.matches('[data-live-poll]')) update();
    });

    form.addEventListener('submit', function (event) {
      var submitter = event.submitter;
      if (!submitter) return;
      var n = count();
      var action = submitter.name === 'reason' ? 'pass' : submitter.value;
      var needs = n > parseInt(form.dataset.confirmOver, 10) || (action === 'pass' && n >= parseInt(form.dataset.confirmPass, 10));
      if (needs && confirmed.value !== '1') {
        event.preventDefault();
        if (!dialog || !question || !dialog.showModal) return;
        var text = submitter.getAttribute('data-confirm') || '';
        text = text.split('{n}').join(String(n)).split('{reason}').join(submitter.value);
        question.textContent = text;
        saved = submitter;
        dialog.showModal();
        return;
      }
      // Let the post start, then freeze the form so a second click cannot send it twice.
      setTimeout(function () { form.inert = true; }, 0);
    });

    var yes = dialog ? dialog.querySelector('[data-bulk-yes]') : null;
    if (yes) {
      yes.addEventListener('click', function () {
        confirmed.value = '1';
        dialog.close();
        if (saved) form.requestSubmit(saved);
      });
    }

    var clear = form.querySelector('[data-bulk-clear]');
    if (clear) {
      clear.addEventListener('click', function () {
        tickAll(false);
        if (allBox) allBox.checked = false;
        update();
      });
    }

    // Back from the result page: the browser may restore a frozen form and old ticks.
    window.addEventListener('pageshow', function () {
      form.inert = false;
      confirmed.value = '';
      update();
    });
    update();
  }
})();
