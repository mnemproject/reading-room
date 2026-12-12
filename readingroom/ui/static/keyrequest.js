// keyrequest.js — keys on request (readingroom/keyrequests.py). When the address this room acts as holds a SEAT on
// this book and the room holds no KEY, the book cannot be read until the custodian answers a `request_keys` request
// filed from that address. This panel says so and offers the request as a sheet; nothing is filed without the
// person's yes. It then shows the status (with the custodian's reason when there is one) and, when the request is
// delivered, the room has already collected the key: the page reloads to open the book.
(function () {
  var B = window.BROWSE || {}, panel = document.getElementById('key-panel');
  if (!panel || !B.archive || !B.book) return;
  var POLL_MS = 15000, timer = null;
  function api(tail) {
    return '/api/archives/' + encodeURIComponent(B.archive) + '/books/' + encodeURIComponent(B.book) + '/keys' + (tail || '');
  }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function parse(r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); }
  function clear() { while (panel.firstChild) panel.removeChild(panel.firstChild); }
  function stop() { if (timer) { clearInterval(timer); timer = null; } }
  function row(dl, k, v) { dl.appendChild(el('dt', 'faint', k)); dl.appendChild(el('dd', 'mono', v)); }

  function show(head, lines, state) {
    clear();
    panel.hidden = false;
    panel.setAttribute('data-state', state);
    panel.appendChild(el('strong', null, head));
    lines.forEach(function (l) { panel.appendChild(el('p', 'note', l)); });
  }

  function askSheet(s) {
    var sh = s.sheet || {}, again = s.state === 'refused';
    if (again && s.final) {
      show('The custodian declined this key', [(s.why || '') + ' This refusal is final, so asking again would be refused too. ' +
        'Ask the custodian, or an actant above the book, if it should change.'], 'refused_final');
      return;
    }
    show(again ? 'The custodian declined this key' : 'You have a seat here, but not the key',
         [(again ? (s.why || '') + ' ' : '') +
          'Your seat on this book is on the chain; the key arrives when your custodian answers a request from this ' +
          'address. Each machine asks for itself. Asking is a chain write signed with your key, so nothing is ' +
          'filed until you say so.'], s.state);
    var dl = el('dl', 'kv');
    row(dl, 'asking as', (sh.identity || '') + ' · ' + (sh.address || ''));
    row(dl, 'book', (sh.label ? sh.label + ' · ' : '') + sh.book + ' (channel ' + sh.channel + ')');
    row(dl, 'your seat', sh.seat);
    row(dl, 'request', 'request_keys ' + JSON.stringify(sh.params));
    panel.appendChild(dl);
    var go = el('button', 'primary', again ? 'Ask again' : 'Ask for the key'); go.type = 'button';
    var err = el('p', 'danger'); err.hidden = true;
    go.addEventListener('click', function () {
      go.disabled = true;
      fetch(api('/request'), { method: 'POST', headers: { 'Content-Type': 'application/json' },
                               body: JSON.stringify({ digest: sh.digest }) })
        .then(parse).then(function (r) {
          if (!r.ok) { err.textContent = r.j.error || 'not filed'; err.hidden = false; go.disabled = false; return; }
          load();
        }).catch(function (e) { err.textContent = String(e); err.hidden = false; go.disabled = false; });
    });
    panel.appendChild(go);
    panel.appendChild(err);
  }

  function render(s) {
    stop();
    if (s.state === 'has_key') {
      if (!panel.hidden && panel.getAttribute('data-state') && panel.getAttribute('data-state') !== 'has_key') {
        window.location.reload();     // the key just arrived: open the book
      }
      panel.hidden = true; return;
    }
    if (s.state === 'ask' || s.state === 'refused') { askSheet(s); return; }
    if (s.state === 'pending') {
      show('Key requested', ['Your request is with your custodian — ' + (s.why || '') + '. This page checks again ' +
        'and opens the book when the key arrives.'], 'pending');
      timer = setInterval(load, POLL_MS);
      return;
    }
    if (s.state === 'delivered') {
      show('Key delivered', [s.why || 'The custodian delivered the key; collecting it.'], 'delivered');
      timer = setInterval(load, POLL_MS);
      return;
    }
    if (s.state === 'no_seat') { show('No seat on this book', [s.why || ''], 'no_seat'); return; }
    show('The key cannot be checked', [s.why || 'the chain could not be read'], 'unknown');
  }

  function load() {
    fetch(api()).then(parse).then(function (r) {
      if (!r.ok) { show('The key cannot be checked', [r.j.error || ''], 'unknown'); return; }
      render(r.j);
    }).catch(function () { /* offline: leave the panel as it is */ });
  }
  load();
})();
