// Surface htmx 4xx/5xx and network errors as a transient toast.
// Without this, htmx silently no-ops on non-2xx responses, which manifests
// as buttons/dropdowns that appear to do nothing — see #361 (mobile Chrome
// stall on Applied → Not Selected). The toast lives in base.html.
document.body.addEventListener('htmx:responseError', function (evt) {
  var status = evt.detail.xhr.status;
  var path = evt.detail.requestConfig && evt.detail.requestConfig.path;
  var toast = document.getElementById('htmx-error-toast');
  if (toast) {
    // A refused launch (402 spend ceiling, 409 free-mode pause or paid-models-only
    // step) carries a sentence for the user in the JSON `detail`; show that.
    var detail = null;
    if (status === 402 || status === 409) {
      try {
        var body = JSON.parse(evt.detail.xhr.responseText);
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
