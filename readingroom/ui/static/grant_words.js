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
  // `different_key`: the custodian delivered another key than the one held, and the room kept its own
  // what to do about it: `ask` your custodian, or on the home page check it there (`checkable`)
  function differentWords(books, checkable) {
    var n = (books || []).length;
    if (!n) return '';
    return 'Your custodian sent a different key for ' + (n === 1 ? 'a book' : n + ' books') + ' you already have: ' +
      books.map(function (b) { return String(b).slice(0, 8); }).join(', ') + '. The key' + (n === 1 ? '' : 's') +
      ' you had ' + (n === 1 ? 'was' : 'were') + ' kept. ' +
      (checkable ? 'Check which key opens ' + (n === 1 ? 'it.' : 'them.') : 'Ask your custodian which one is right.');
  }
  function showDifferent(el, books, checkable) {
    var words = differentWords(books, checkable);
    el.textContent = words;
    el.hidden = !words;
  }
  // the answer of a key check (`key-check`)
  function checkWords(r) {
    var n = r.counts || {}, seen = ' (' + (n.tried || 0) + (n.tried === 1 ? ' file' : ' files') + ' tried)';
    var some = (n.delivered || 0) + ' of the ' + (n.tried || 0) + (n.tried === 1 ? ' file' : ' files') + ' tried';
    switch (r.opens) {
      case 'delivered': return 'Your custodian\u2019s key opens ' + some + ' and yours opens none.' +
        (n.neither ? ' Neither key opens the other' + (n.neither === 1 ? ' one' : ' ' + n.neither) + '.' : '') +
        (n.large ? ' ' + n.large + ' large file' + (n.large === 1 ? ' was' : 's were') + ' not tried.' : '') +
        (r.busy ? ' Not yet: ' + r.busy + '.' : '');
      case 'held': return n.whole === false
        ? 'Your key opens files in this book and your custodian\u2019s opened none of those tried' + seen + ', but not all ' +
          'of the book was looked through. Your key stays. Tell your custodian.'
        : 'Your key opens this book and your custodian\u2019s does not' + seen + '. Keep yours, and tell ' +
          'your custodian that they sent the wrong key.';
      case 'mixed': return 'Each key opens some of the files' + seen + ', so switching would close files you can read now. ' +
        'Your key stays. Tell your custodian.';
      case 'neither': return 'Neither key opens the files' + seen + '. Your key stays. Tell your custodian.';
      case 'unsure': return (n.unread ? 'Some files could not be fetched' : 'The book is too large, or the archive too slow, ' +
        'to look through all of it, or most of its files are too large to try') + ', so it is not clear which key is right. ' +
        'Your key stays. ' + (n.unread ? 'Try again.' : 'Try once more: a second look gets further. If it says the same, ' +
        'ask your custodian which one is right.');
      case 'same': return 'The two keys are the same now. There is nothing to change.';
      default: return 'There is nothing sealed in this book yet to try the keys on. Your key stays. Ask your custodian ' +
        'which one is right.';
    }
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
  var api = { v1Words: v1Words, show: show, add: add, differentWords: differentWords, showDifferent: showDifferent,
    checkWords: checkWords };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.rrGrantWords = api;
})(typeof window !== 'undefined' ? window : this);
