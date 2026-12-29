// Under the notice "your custodian sent a different key": one row a book, with a button that asks the room which of the
// two keys opens it, and a second one, only when it is the custodian's alone, that switches to it. The room tries both again
// before it changes anything.
//   rrKeySwitch.show(host, archive, books, onSwitched)
(function () {
  'use strict';
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function call(archive, book, verb, method) {
    return fetch('/api/archives/' + encodeURIComponent(archive) + '/books/' + encodeURIComponent(book) + '/' + verb, { method: method })
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) { return { ok: r.ok, j: j }; }); })
      .catch(function () { return { ok: false, j: { error: 'the room did not answer' } }; });
  }
  function row(archive, book, onSwitched) {
    var p = el('p', 'key-switch-row'), name = el('span', 'mono', book.slice(0, 8)), check = el('button', 'secondary', 'Check the keys');
    var use = el('button', '', 'Use your custodian\u2019s key'), note = el('span', 'note');
    check.type = use.type = 'button'; use.hidden = true; note.setAttribute('role', 'status');
    check.setAttribute('aria-label', 'Check which key opens ' + book.slice(0, 8));
    check.addEventListener('click', function () {
      use.hidden = true; note.textContent = '';
      window.busy.wrap(check, call(archive, book, 'key-check', 'GET'), { label: 'trying both keys, this can take a few minutes\u2026' }).then(function (r) {
        note.textContent = r.ok ? window.rrGrantWords.checkWords(r.j) : (r.j.error || 'the keys could not be compared');
        use.hidden = !(r.ok && r.j.opens === 'delivered' && !r.j.busy);
      });
    });
    use.addEventListener('click', function () {
      window.busy.wrap(use, call(archive, book, 'use-delivered-key', 'POST'), { label: 'trying both keys again, then switching\u2026' }).then(function (r) {
        use.hidden = true;
        if (!r.ok) { note.textContent = r.j.error || 'the key was not switched'; return; }
        check.hidden = true;
        note.textContent = 'Switched. The keyring from before is kept as ' + r.j.backup + '.';
        if (onSwitched) onSwitched(r.j);
      });
    });
    [name, check, use, note].forEach(function (n) { p.appendChild(n); p.appendChild(document.createTextNode(' ')); });
    p.dataset.book = book;
    return p;
  }
  // drawn again only for what changed, so an answer on the page outlives the reload that follows it
  function show(host, archive, books, onSwitched) {
    var want = books || [];
    if (host.dataset.archive !== archive) { host.textContent = ''; host.dataset.archive = archive; }
    var have = {};
    Array.prototype.slice.call(host.children).forEach(function (r) {
      var done = r.firstElementChild.nextElementSibling.hidden;
      if (want.indexOf(r.dataset.book) < 0 && !done) r.remove(); else if (want.indexOf(r.dataset.book) >= 0 && done) r.remove(); else have[r.dataset.book] = true;
    });
    want.forEach(function (b) { if (!have[b]) host.appendChild(row(archive, b, onSwitched)); });
    host.hidden = !host.children.length;
  }
  window.rrKeySwitch = { show: show };
})();
