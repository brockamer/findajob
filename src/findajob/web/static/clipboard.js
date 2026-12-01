// Copy text to the clipboard (#1403). window.findajobCopyText(text) answers a Promise<boolean>:
// true when the text was copied. navigator.clipboard.writeText is tried first. A plain-http host is
// not a secure context, so there navigator.clipboard is missing, and a browser may also refuse the
// write; both cases fall back to a temporary off-screen textarea and execCommand('copy').
(function () {
  function copyWithTextarea(text) {
    var area = document.createElement('textarea');
    var ok = false;
    // select() moves focus into the textarea; remember where it was and put it back.
    var prev = document.activeElement;
    area.value = text;
    area.setAttribute('readonly', '');
    area.style.position = 'fixed';
    area.style.top = '-1000px';
    area.style.left = '-1000px';
    document.body.appendChild(area);
    try {
      area.select();
      area.setSelectionRange(0, area.value.length);
      ok = !!document.execCommand('copy');
    } catch (err) {
      ok = false;
    } finally {
      document.body.removeChild(area);
      if (prev && document.body.contains(prev) && typeof prev.focus === 'function') {
        prev.focus();
      }
    }
    return ok;
  }

  window.findajobCopyText = function (text) {
    if (!navigator.clipboard || !navigator.clipboard.writeText) {
      return Promise.resolve(copyWithTextarea(text));
    }
    return navigator.clipboard.writeText(text).then(
      function () { return true; },
      function () { return copyWithTextarea(text); }
    );
  };
})();
