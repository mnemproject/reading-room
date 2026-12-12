// The room page (lists plan, L2): the principal book as lists. Reads /api/archives/<a>/room once and draws each
// list as a card that opens where the server said (a stored list at its folder in browse; a derived list on the
// page that already shows its data). Nothing here writes.
(function () {
  var $ = function (id) { return document.getElementById(id); };
  var archive = (window.ROOM || {}).archive || '';
  var MAX_ROWS = 8;

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  function chip(text, cls) { return el('span', 'chip' + (cls ? ' ' + cls : ''), text); }
  function link(href, text) {
    if (!href) return el('span', 'faint', text);
    var a = el('a', 'hash', text); a.href = href; return a;
  }

  function card(list) {
    var c = el('section', 'room-card');
    var h = el('h3'); h.appendChild(link(list.href, list.label)); c.appendChild(h);
    var meta = el('div', 'meta mono');
    var bits = [];
    if (list.role) bits.push(list.role);
    if (list.view) bits.push(list.view + ' view');
    if (list.count != null) bits.push((list.at_least ? 'at least ' : '') + list.count + (list.count === 1 ? ' item' : ' items'));
    meta.textContent = bits.join(' · ');
    if (list.unread) { meta.appendChild(document.createTextNode(' ')); meta.appendChild(chip((list.at_least ? 'at least ' : '') + list.unread + ' unread', 'pending')); }
    if (list.staged) { meta.appendChild(document.createTextNode(' ')); meta.appendChild(chip('staged, not pushed', 'pending')); }
    if (list.incomplete) { meta.appendChild(document.createTextNode(' ')); meta.appendChild(chip('mailbox read incomplete', 'warn')); }
    c.appendChild(meta);
    if (list.state === 'partial' && list.note) c.appendChild(el('div', 'err mono', list.note));
    if (list.state === 'error') {
      // a read that failed is said as a failure, never drawn as an empty list
      c.appendChild(el('div', 'err mono', 'could not read: ' + (list.error || 'unknown error')));
      return c;
    }
    var items = list.items || [];
    if (!items.length) {
      if (list.state === 'partial') return c;            // counts only, already said as "at least"
      c.appendChild(el('div', 'empty', list.empty || (list.kind === 'stored' ? 'open the folder to see what is in it' : 'none yet')));
      return c;
    }
    var ul = el('ul');
    items.slice(0, MAX_ROWS).forEach(function (it) {
      var li = el('li');
      if (it.error) { li.appendChild(el('span', 'err mono', it.path + ': ' + it.error)); ul.appendChild(li); return; }
      li.appendChild(link(it.href, it.label || it.path || it.uuid));
      if (it.staged) { li.appendChild(document.createTextNode(' ')); li.appendChild(chip('staged', 'pending')); }
      if (it.starred) { li.appendChild(document.createTextNode(' ★')); }
      if (!it.href && it.uri) { li.appendChild(document.createTextNode(' ')); li.appendChild(chip('not held here', 'warn')); }
      ul.appendChild(li);
    });
    c.appendChild(ul);
    if (items.length > MAX_ROWS) {
      var more = el('div', 'meta'); more.appendChild(link(list.href, '… and ' + (items.length - MAX_ROWS) + ' more'));
      c.appendChild(more);
    }
    return c;
  }

  function load() {
    var note = $('room-note');
    note.textContent = ''; note.appendChild(window.busy ? window.busy.node('reading your room…') : el('span', '', 'reading…'));
    fetch('/api/archives/' + encodeURIComponent(archive) + '/room').then(function (r) {
      return r.json().then(function (j) { return { ok: r.ok, j: j }; });
    }).then(function (r) {
      note.textContent = '';
      if (!r.ok) { note.className = 'note mono danger'; note.textContent = r.j.error || 'could not read the room'; return; }
      var j = r.j;
      if (j.stored_error) { note.className = 'note mono danger'; note.textContent = 'your lists could not be read: ' + j.stored_error; }
      var stored = $('room-stored'); stored.textContent = '';
      (j.lists || []).forEach(function (l) { stored.appendChild(card(l)); });
      var derived = $('room-derived'); derived.textContent = '';
      (j.derived || []).forEach(function (l) { derived.appendChild(card(l)); });
      var anyStaged = (j.lists || []).some(function (l) {
        return l.staged || (l.items || []).some(function (it) { return it.staged; });
      });
      if (anyStaged && j.review) { $('room-review').href = j.review; $('room-review').hidden = false; }
    }).catch(function (e) {
      note.className = 'note mono danger'; note.textContent = 'Could not reach the room: ' + String((e && e.message) || e);
    });
  }
  var start = $('tl-start');
  if (start) start.addEventListener('submit', function (ev) {
    ev.preventDefault();
    var out = $('tl-start-note'); out.textContent = 'staging…';
    var f = new FormData(start);
    fetch('/api/archives/' + encodeURIComponent(archive) + '/room/timeline', { method: 'POST', body: new URLSearchParams(f) })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (r) {
        if (!r.ok) { out.className = 'danger'; out.textContent = r.j.error || 'refused'; return; }
        out.className = ''; out.textContent = 'staged ' + r.j.path + ' — not pushed. ';
        var a = el('a', '', 'review →'); a.href = '/review/' + encodeURIComponent(archive) + '/' + encodeURIComponent(r.j.book); out.appendChild(a);
        load();
      }).catch(function (e) { out.className = 'danger'; out.textContent = String((e && e.message) || e); });
  });
  load();
})();
