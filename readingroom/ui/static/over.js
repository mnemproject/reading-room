// What changed since you last looked, by namespace (GET …/over reads this computer and marks nothing). "Check for changes"
// starts the feed's own background sync. Only "I have seen this" moves the mark, to exactly what is on the page.
(function () {
  'use strict';
  var A = window.OVER.archive, enc = encodeURIComponent, api = '/api/archives/' + enc(A), mark = null, asked = 0, watching = true, filling = false;
  var $ = function (id) { return document.getElementById(id); };
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function get(url, body, post) {
    return fetch(url, post || body ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) } : {}).then(function (r) {
      return r.json().catch(function () { return { error: 'The room gave no readable answer.' }; }).then(function (j) { return { ok: r.ok, j: j }; });
    }).catch(function () { return { ok: false, j: { error: 'The room did not answer.' } }; });
  }
  function n(x, one, many) { return x.toLocaleString() + ' ' + (x === 1 ? one : many || one + 's'); }
  function day(iso) { var d = new Date(iso); return isNaN(d) ? iso || '' : d.toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }); }
  function counts(b) {
    return [['added', 'added'], ['modified', 'changed'], ['removed', 'removed']].filter(function (x) { return b[x[0]]; })
      .map(function (x) { return b[x[0]].toLocaleString() + ' ' + x[1]; }).join(', ');
  }
  function shortName(w) { w = String(w || ''); return /^[1-9A-HJ-NP-Za-km-z]{40,}$/.test(w) ? w.slice(0, 6) + '…' + w.slice(-4) : w; }
  function book(b) {
    var box = el('div', 'over-book'), h = el('h3'), a = el('a', null, b.label), ul = el('ul');
    a.href = '/browse/' + enc(A) + '/' + enc(b.book); h.appendChild(a);
    h.appendChild(el('span', 'over-meta', ' · channel ' + b.channel + ' · ' + n(b.commits, 'save') + (counts(b) ? ' · ' + counts(b) : '') + (b.starts_here ? ' · new book' : '')));
    box.appendChild(h);
    b.lines.forEach(function (l) {
      var li = el('li', null, l.title || '(no message)');
      li.appendChild(el('span', 'over-meta', ' · ' + (l.commits > 1 ? n(l.commits, 'time') + ' since ' + day(l.first_at) + ', last ' : '') + day(l.at) + (l.who ? ' · ' + shortName(l.who) : '') + (counts(l) ? ' · ' + counts(l) : '')));
      ul.appendChild(li);
    });
    if (b.more_lines) ul.appendChild(el('li', 'over-meta', 'and ' + n(b.more_lines, 'other kind') + ' of change'));
    box.appendChild(ul);
    return box;
  }
  function draw(d) {
    var host = $('o-list'), t = d.totals, notes = [];
    host.textContent = ''; mark = d.mark;
    $('o-totals').textContent = (d.first && !$('o-since').value ? 'Your first look here: the last 7 days. ' : 'Since ' + day(d.since) + ': ') +
      (t.commits ? (d.cut.length ? 'at least ' : '') + n(t.commits, 'save') + ' in ' + n(t.books, 'book') + (counts(t) ? ' (' + counts(t) + ')' : '') + '.' : 'nothing changed in the books you can open.');
    if (!d.places_known) notes.push('Which folder each book is in has not been looked up yet. Open the folders page once.');
    if (d.lost) notes.unshift('The record of what you had seen could not be read, so this starts again from the last 7 days. Something you never saw may be older than that.');
    if (d.unlisted) notes.push(n(d.unlisted, 'book') + ' with changes left out: archived, or no longer in your folders.');
    if (d.quiet) notes.push(n(d.quiet, 'save') + ' of the archive\'s own notes and updates left out.');
    d.earlier.forEach(function (e) { notes.push(e.label + ': ' + n(e.commits, 'older save') + ' not listed.'); });
    if (d.no_key.length) notes.push('Not read, because you have no key: ' + d.no_key.join(', ') + '.');
    if (d.cut.length) {
      var more = el('p', null, 'Not everything is counted yet: this room has not read every save of ' + d.cut.map(function (c) { return c.label; }).join(', ') + '. '), go = el('button', 'secondary', 'Read the rest');
      go.addEventListener('click', function () {
        var to = d.cut.slice(), short = []; filling = true; ready();
        window.busy.wrap(go, (function next() {
          var c = to.shift();
          if (!c) return Promise.resolve();
          return get(api + '/over/fill', { book: c.book, since: c.since }).then(function (r) { if (!r.ok || r.j.left) short.push(c.label); return next(); });
        })()).then(function () { filling = false; $('o-note').textContent = short.length ? 'Not all of it could be read: ' + short.join(', ') + '.' : ''; look(); });
      });
      more.appendChild(go); host.appendChild(more);
    }
    d.namespaces.forEach(function (s) {
      var box = el('section', 'over-ns'); box.appendChild(el('h2', null, s.path || 'In no namespace'));
      s.books.forEach(function (b) { box.appendChild(book(b)); });
      host.appendChild(box);
    });
    notes.forEach(function (x) { host.appendChild(el('p', 'over-meta', x)); });
    ready();
  }
  // never while the first check runs: what it is about to bring would be marked as seen without being shown
  function ready() { $('o-seen').hidden = !mark || watching || filling; }
  function look() {
    var me = ++asked, since = $('o-since').value;
    return get(api + '/over' + (since ? '?since=' + enc(new Date(since + 'T00:00').toISOString().slice(0, 19) + 'Z') : '')).then(function (r) {
      if (me !== asked) return;
      if (r.ok) draw(r.j); else { $('o-note').textContent = r.j.error; $('o-seen').hidden = true; }
    });
  }
  function unread(e) {
    if (!e) return 'This archive was not checked.';
    if (e.state === 'error') return 'This archive could not be checked: ' + e.error;
    var bad = Object.keys(e.books || {}).filter(function (b) { return /^unreachable|truncated/.test(e.books[b]); }).length;
    return bad ? n(bad, 'book') + ' could not be read, or not in full. The list below may be missing changes.' : 'Checked just now.';
  }
  function check() {
    if (watching) return;
    run();
  }
  function run() {
    watching = true; ready(); window.busy.on($('o-check'), 'checking…');
    function end(text) { watching = false; window.busy.off($('o-check')); $('o-note').textContent = text; look(); }
    get('/api/feed/sync', null, true).then(function tick(r) {
      if (!r.ok) return end(r.j.error);
      if (r.j.running) return setTimeout(function () { get('/api/feed/sync').then(tick); }, 2500);
      end(unread((r.j.archives || {})[A]));
    });
  }
  function custodian() {
    var on = $('o-cust').checked, host = $('o-custodian');
    host.hidden = !on; $('o-ask-full').hidden = true; $('o-ask-said').textContent = '';
    if (!on) return;
    host.textContent = 'Reading…';
    get(api + '/over/custodian').then(function (r) {
      host.textContent = ''; host.appendChild(el('h2', null, 'For the custodian'));
      if (!r.ok) { host.appendChild(el('p', null, r.j.error)); return; }
      var h = r.j.health;
      host.appendChild(el('p', null, !h ? 'The chain\'s health could not be read.' : h.ok ? 'The chain is healthy' + (h.chain_head ? ', at block ' + h.chain_head.toLocaleString() : '') + '.' : 'The chain needs a look: ' + (h.reason || 'its index says it is not well') + '.'));
      if (r.j.loose.length) {
        host.appendChild(el('p', null, n(r.j.loose.length, 'book') + ' in no namespace, or whose place could not be read:'));
        var ul = el('ul'); r.j.loose.forEach(function (b) { ul.appendChild(el('li', null, b.label + ' · channel ' + b.channel + (b.unread ? ' · place not read' : ''))); }); host.appendChild(ul);
      }
      host.appendChild(el('p', null, 'Requests and joins waiting on you are in your custodian console. The request below has your AI list the ones it can read.'));
    });
  }
  $('o-check').addEventListener('click', check);
  $('o-since').addEventListener('change', look);
  $('o-seen').addEventListener('click', function () {
    window.busy.wrap($('o-seen'), get(api + '/over/seen', mark)).then(function (r) { $('o-note').textContent = r.ok ? 'Marked. The next look starts from here.' : r.j.error; if (r.ok) look(); });
  });
  var KEY = 'over-custodian:' + A;
  try { $('o-cust').checked = localStorage.getItem(KEY) === '1'; } catch (e) { /* remembered only where the browser lets it */ }
  $('o-cust').addEventListener('change', function () { try { localStorage.setItem(KEY, this.checked ? '1' : '0'); } catch (e) { /* same */ } custodian(); });
  $('o-ask').addEventListener('click', function () {
    window.busy.wrap($('o-ask'), get(api + '/front/ask?what=' + ($('o-cust').checked ? 'custodian_update' : 'changed'))).then(function (r) {
      var said = $('o-ask-said');
      if (!r.ok) { said.textContent = r.j.error; return; }
      $('o-ask-text').textContent = r.j.text; $('o-ask-full').hidden = false;
      (navigator.clipboard ? navigator.clipboard.writeText(r.j.text) : Promise.reject()).then(function () { said.textContent = 'Copied.'; },
        function () { $('o-ask-full').open = true; said.textContent = 'It could not be copied for you. Select the text and copy it.'; });
    });
  });
  custodian(); look().then(run);
})();
