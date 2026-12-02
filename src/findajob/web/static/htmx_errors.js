// Surface htmx 4xx/5xx and network errors as a transient toast.
// Without this, htmx silently no-ops on non-2xx responses, which manifests
// as buttons/dropdowns that appear to do nothing — see #361 (mobile Chrome
// stall on Applied → Not Selected). The toast lives in base.html.

// A request sent from inside an open modal <dialog> (a sheet) fails behind the modal and its
// backdrop, where the toast cannot be seen. Close that dialog first so the toast shows.
// A GET (a typeahead search inside a sheet) leaves the sheet open: the person's work is still there.
function closeDialogOf(evt) {
  var cfg = evt.detail && evt.detail.requestConfig;
  if (cfg && typeof cfg.verb === 'string' && cfg.verb.toLowerCase() === 'get') return;
  var el = evt.target;
  var dialog = el && el.closest ? el.closest('dialog[open]') : null;
  if (dialog && typeof dialog.close === 'function') dialog.close();
}
document.body.addEventListener('htmx:responseError', function (evt) {
  closeDialogOf(evt);
  var status = evt.detail.xhr.status;
  var path = evt.detail.requestConfig && evt.detail.requestConfig.path;
  var toast = document.getElementById('htmx-error-toast');
  if (toast) {
    // A refused launch carries a sentence for the user in the JSON `detail`: a 402 (spend
    // ceiling) always, a 409 only when the server marks it (free-mode refusals). Every other
    // 409 detail is internal wording and keeps the generic toast.
    var detail = null;
    var xhr = evt.detail.xhr;
    var showDetail = status === 402 ||
      (status === 409 && xhr.getResponseHeader('X-Findajob-Toast-Detail') === '1');
    if (showDetail) {
      try {
        var body = JSON.parse(xhr.responseText);
        if (body && typeof body.detail === 'string' && body.detail) detail = body.detail;
      } catch (e) { /* not JSON: use the generic text */ }
    }
    toast.textContent = detail || 'Request failed (' + status + '): ' + (path || 'unknown');
    toast.classList.remove('hidden');
    setTimeout(function () {
      toast.classList.add('hidden');
    }, 6000);
  }
  console.error('htmx response error', status, path, evt.detail.xhr.responseText);
});

document.body.addEventListener('htmx:sendError', function (evt) {
  closeDialogOf(evt);
  var path = evt.detail.requestConfig && evt.detail.requestConfig.path;
  var toast = document.getElementById('htmx-error-toast');
  if (toast) {
    toast.textContent = 'Network error: ' + (path || 'unknown');
    toast.classList.remove('hidden');
    setTimeout(function () {
      toast.classList.add('hidden');
    }, 6000);
  }
  console.error('htmx send error', path);
});
