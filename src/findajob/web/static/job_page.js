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
