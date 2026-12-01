// Keyboard shortcuts for the decide deck (#1402). r research, l later, p pass, right arrow skip.
// Each key presses the button already on the page: the research and later forms are submitted
// with requestSubmit(), Pass opens its reasons, and Skip follows its own link. A key does nothing
// when its element is not on the page (a card with no choices, or the end of the deck).
(function () {
  function typing(el) {
    return !!(el && el.closest && el.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"])'));
  }

  document.addEventListener('keydown', function (e) {
    if (e.defaultPrevented || e.repeat) return;
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (typing(document.activeElement) || typing(e.target)) return;
    if (document.querySelector('dialog[open]')) return;

    if (e.key === 'r' || e.key === 'l') {
      var form = document.getElementById(e.key === 'r' ? 'decide-research' : 'decide-later');
      if (!form) return;
      e.preventDefault();
      form.requestSubmit();
    } else if (e.key === 'p') {
      var pass = document.getElementById('decide-pass');
      if (!pass) return;
      e.preventDefault();
      pass.open = true;
      var chip = pass.querySelector('button');
      if (chip) chip.focus();
    } else if (e.key === 'ArrowRight') {
      var skip = document.getElementById('decide-skip');
      if (!skip || !skip.getAttribute('href')) return;
      e.preventDefault();
      location.assign(skip.href);
    }
  });

  // After a choice the server redirects with ?action_error=<code> or ?done=<code>. Take both out
  // of the address bar so a reload or a shared link does not show the notice again. Progress (n)
  // and the skipped jobs stay. The page is the same, so the URL stays the page's own (#1218).
  try {
    var url = new URL(window.location.href);
    var seen = false;
    ['action_error', 'done'].forEach(function (name) {
      if (url.searchParams.has(name)) {
        url.searchParams.delete(name);
        seen = true;
      }
    });
    if (seen) history.replaceState(null, '', url.pathname + url.search + url.hash);
  } catch (err) {
    // An old browser or a locked-down frame: leave the address as it is.
  }
})();
