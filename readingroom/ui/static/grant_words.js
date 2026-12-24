// What the pages say when a key was collected from a v1 (not post-quantum) grant although the identity was born
// post-quantum native (`v1_for_born_native` in the holdings and the collect answer). No globals, so it is tested
// under node (module.exports) and used by home and join (window.rrGrantWords). The book works; what is wrong is how its key travelled.
(function (root) {
  'use strict';
  // books: [uuid] | null | undefined   ->   '' for none
  function v1Words(books) {
    var n = (books || []).length;
    if (!n) return '';
    return n + (n === 1 ? ' key was' : ' keys were') + ' sealed to you without post-quantum protection (v1), although ' +
      'this identity has a post-quantum key: ' + books.map(function (b) { return String(b).slice(0, 8); }).join(', ') +
      '. ' + (n === 1 ? 'The book opens' : 'The books open') + ' as usual. Tell your custodian.';
  }
  // a line of its own: shown with the words, hidden when there are none
  function show(el, books) {
    var words = v1Words(books);
    el.textContent = words;
    el.hidden = !words;
  }
  // after what a line already says; untouched when there is nothing to add
  function add(el, books) {
    var words = v1Words(books);
    if (!words) return;
    el.textContent = (!el.hidden && el.textContent ? el.textContent + ' ' : '') + words;
    el.hidden = false;
  }
  var api = { v1Words: v1Words, show: show, add: add };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.rrGrantWords = api;
})(typeof window !== 'undefined' ? window : this);
