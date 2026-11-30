// Helpers for the job page (#1400). Loaded as a plain script so it runs before
// the layout's deferred Alpine starts.
//
// Each helper returns a promise that resolves to null on success, or to the
// sentence to show the user when it failed.
window.jobPage = {
  // Fetch a text file and put it on the clipboard, byte for byte.
  copyUrl: function (url) {
    return fetch(url, { credentials: 'same-origin' })
      .then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.text();
      })
      .then(function (text) { return navigator.clipboard.writeText(text); })
      .then(function () { return null; })
      .catch(function () { return "Copy didn't work."; });
  },

  copyText: function (text) {
    return Promise.resolve()
      .then(function () { return navigator.clipboard.writeText(text); })
      .then(function () { return null; })
      .catch(function () { return "Copy didn't work."; });
  },

  // Save a file through a Blob. A plain link can be rewritten by a reverse
  // proxy (#327): it may strip Content-Disposition or change the Content-Type,
  // and the browser then shows the bytes as text. A blob URL is same-origin and
  // always saves.
  download: function (url, name) {
    return fetch(url, { credentials: 'same-origin' })
      .then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.blob();
      })
      .then(function (blob) {
        var objectUrl = URL.createObjectURL(blob);
        var a = document.createElement('a');
        a.href = objectUrl;
        a.download = name;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        setTimeout(function () { URL.revokeObjectURL(objectUrl); }, 1000);
        return null;
      })
      .catch(function () { return "Download didn't work."; });
  },
};
