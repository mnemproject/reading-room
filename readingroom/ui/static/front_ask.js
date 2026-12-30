// "Ask your AI", at the bottom of the front page: each button copies a ready request that names this archive, place and
// book (GET …/front/ask builds the text on this computer), and shows it. Nothing is sent or filed, and no program starts.
(function () {
  'use strict';
  var F = window.rrFront, $ = function (id) { return document.getElementById(id); }, enc = encodeURIComponent, shown = null;
  // which buttons fit the place, or the book that is open
  function fits(book) {
    if (!book) return [['new_book', 'Make a new book'], ['add_files', 'Add files'], ['access', 'Ask for access'], ['invite', 'Invite someone'], ['changed', 'What changed']];
    var can = book.has_key && !(book.seat_known && book.seat === 'listener' && !book.can_seat);
    return (can ? [['add_files', 'Add files']] : [['access', 'Ask for access']]).concat([['invite', 'Invite someone']]);
  }
  F.fits = fits;
  F.ask = function (host, place, book) {
    var list = place == null ? [] : fits(book), key = JSON.stringify([place, book && book.uuid, list]);
    host.hidden = !list.length;
    if (key === shown) return;
    shown = key; host.textContent = '';
    if (!list.length) return;
    host.appendChild(F.el('span', { class: 'f-label', text: 'Ask your AI:' }));
    list.forEach(function (x) {
      var b = F.button(x[1], function () {
        var asked = key;
        window.busy.wrap(b, F.api('/front/ask?what=' + enc(x[0]) + '&place=' + enc(place) + (book ? '&book=' + enc(book.uuid) : ''))).then(function (r) { if (asked === shown) open(says(x[0], place, book), r); });       // not over another place
      });
      host.appendChild(b);
    });
  };
  // what is asked for, in one line: the text itself opens with rules for the AI, which say nothing about it
  function says(what, place, book) {
    var where = place === '/' ? F.archive() : window.rrFrontModel.where(place), name = book && (book.label || book.uuid);
    if (what === 'changed') return 'What changed in ' + F.archive();
    return what === 'new_book' ? 'Make a new book in ' + where
      : { add_files: 'Add files', access: 'Ask for access', invite: 'Invite someone' }[what] + (name ? ' to ' + name + ', in ' : what === 'add_files' ? ' in ' : ' to ') + where;
  }
  // the text is written in lines of a fixed length. Shown, each paragraph is one line that this window folds; copied, it is as written
  function flow(text) {
    return text.split('\n').reduce(function (out, line) {
      var last = out[out.length - 1];
      if (last && last.length > 60 && line.trim() && !/^\s*(\d+\.|[-*]|```|#)\s?/.test(line)) out[out.length - 1] = last.replace(/\s+$/, '') + ' ' + line.trim();
      else out.push(line);
      return out;
    }, []).join('\n');
  }
  F.flow = flow;
  var text = '';
  function open(title, r) {
    text = r.ok ? r.j.text : '';
    $('f-ask-title').textContent = title;
    $('f-ask-text').textContent = flow(text);
    $('f-ask-full').open = false;
    $('f-ask-full').hidden = $('f-ask-copy').hidden = !r.ok;
    $('f-ask-said').textContent = r.ok ? '' : 'The request could not be made: ' + r.j.error;
    $('f-ask-dialog').showModal();
    if (r.ok) copy();
  }
  function copy() {
    var said = $('f-ask-said');
    (navigator.clipboard ? navigator.clipboard.writeText(text) : Promise.reject()).then(function () {
      said.textContent = 'Copied. Paste it into Claude Code or Codex on this computer. Your AI asks you before anything is sent or saved. Nothing has been sent or filed.';
    }, function () { $('f-ask-text').textContent = text; $('f-ask-full').open = true; said.textContent = 'It could not be copied for you. Select the text below and copy it, then paste it into Claude Code or Codex on this computer. Nothing has been sent or filed.'; });
  }
  $('f-ask-copy').addEventListener('click', copy);
  $('f-ask-close').addEventListener('click', function () { $('f-ask-dialog').close(); });
})();
