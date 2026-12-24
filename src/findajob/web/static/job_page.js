// Helpers for the job page (#1400). Loaded as a plain script so it runs before
// the layout's deferred Alpine starts.
//
// Each helper returns a promise that resolves to null on success, or to the
// sentence to show the user when it failed.
window.jobPage = {
  // Shown when the inline editor cannot load a document. Kept here so the apostrophe stays out
  // of the single-quoted Alpine attribute that uses it.
  LOAD_FAILED: "This document didn't load. Reload the page to try again.",

  // Shown when a copy did not happen.
  COPY_FAILED: "Copy didn't work.",

  // Put text on the clipboard through clipboard.js (loaded first by the page), which also works
  // on a plain-http host. Resolves to null when copied, or to the sentence to show when not.
  // With the helper missing, nothing is copied and the user sees the same sentence.
  copyText: function (text) {
    if (!window.findajobCopyText) return Promise.resolve(window.jobPage.COPY_FAILED);
    return Promise.resolve()
      .then(function () { return window.findajobCopyText(text); })
      .then(function (copied) { return copied ? null : window.jobPage.COPY_FAILED; })
      .catch(function () { return window.jobPage.COPY_FAILED; });
  },

  // Fetch a text file and copy it, byte for byte.
  copyUrl: function (url) {
    return fetch(url, { credentials: 'same-origin' })
      .then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.text();
      })
      .then(function (text) { return window.jobPage.copyText(text); })
      .catch(function () { return window.jobPage.COPY_FAILED; });
  },

  // True while a text box on the page holds text that a reload would lose: a document being edited,
  // the notes, a pasted posting. An open document editor counts until Cancel, also after a save,
  // because its text is put in by script and the box itself starts empty.
  unsaved: function () {
    return Array.prototype.some.call(document.querySelectorAll('textarea'), function (box) {
      return box.value !== box.defaultValue;
    });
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

// After an action the server redirects to ?done=<code> (the "Marked as applied" toast, the
// "hidden" notice) or ?action_error=<code> (a refusal notice). Take both out of the address bar
// so a reload or a shared link does not show them again. An accepted offer's result parameters
// (acc_*, #1468) go too, so a reload does not replay the celebration. The page is the same, so
// the URL stays the page's own (no hx-push-url, #1218).
(function () {
  try {
    var url = new URL(window.location.href);
    var seen = false;
    var names = ['done', 'action_error'];
    url.searchParams.forEach(function (value, name) {
      if (name.indexOf('acc_') === 0) names.push(name);
    });
    names.forEach(function (name) {
      if (url.searchParams.has(name)) {
        url.searchParams.delete(name);
        seen = true;
      }
    });
    if (!seen) return;
    history.replaceState(null, '', url.pathname + url.search + url.hash);
  } catch (e) {
    // An old browser or a locked-down frame: leave the address as it is.
  }
})();

// The flashcard viewer on the job page (#1400), a copy of the one inline in
// templates/materials/folder.html. A global function, because Alpine evaluates
// x-data="flashcardViewer(...)" in the global scope.
function flashcardViewer(cards) {
  return {
    allCards: cards,
    filteredCards: cards,
    currentIndex: 0,
    flipped: false,
    activeTag: 'all',
    isFullscreen: false,
    allTags: [...new Set(cards.flatMap(function (c) { return c.tags || []; }))].sort(),
    get currentCard() {
      return this.filteredCards[this.currentIndex] || { front: '', back: '', tags: [] };
    },
    filterCards() {
      if (this.activeTag === 'all') {
        this.filteredCards = this.allCards;
      } else {
        const tag = this.activeTag;
        this.filteredCards = this.allCards.filter(function (c) { return (c.tags || []).includes(tag); });
      }
      this.currentIndex = 0;
      this.flipped = false;
    },
    shuffle() {
      const arr = [...this.filteredCards];
      for (let i = arr.length - 1; i > 0; i--) {
        const j = Math.floor(Math.random() * (i + 1));
        [arr[i], arr[j]] = [arr[j], arr[i]];
      }
      this.filteredCards = arr;
      this.currentIndex = 0;
      this.flipped = false;
    },
    flip() { this.flipped = !this.flipped; },
    next() {
      if (this.currentIndex < this.filteredCards.length - 1) {
        this.currentIndex++;
        this.flipped = false;
      }
    },
    prev() {
      if (this.currentIndex > 0) {
        this.currentIndex--;
        this.flipped = false;
      }
    },
    toggleFullscreen() { this.isFullscreen = !this.isFullscreen; },
    handleKey(e) {
      if (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA' || e.target.tagName === 'SELECT') return;
      if (e.key === 'ArrowRight') this.next();
      else if (e.key === 'ArrowLeft') this.prev();
      else if (e.key === ' ') { e.preventDefault(); this.flip(); }
      else if (e.key === 'Escape' && this.isFullscreen) this.toggleFullscreen();
    }
  };
}
