// The All jobs list (#1403). Two small jobs: the Copy link button, and the current chip scrolled
// into view on a phone, where the chip row scrolls sideways. Each does nothing when its element is
// not on the page. The address bar is never written: the page URL is the only URL it holds (#1218).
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
      if (!navigator.clipboard || !navigator.clipboard.writeText) {
        say(FAILED);
        return;
      }
      navigator.clipboard.writeText(location.href).then(
        function () { say(COPIED); },
        function () { say(FAILED); }
      );
    });
  }

  var current = document.querySelector('.jchips .chip.on');
  if (current && current.scrollIntoView) {
    current.scrollIntoView({ block: 'nearest', inline: 'center' });
  }
})();
