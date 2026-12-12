// store_prices.js — "Your store prices" (readingroom/store_prices.py; design §11h). One row per store. "Stage"
// STAGES that store's price in the book, sending the fingerprint of the target card shown above (X-Mnem-Target);
// the push is the review sheet's, on the person's word. The amount is sent as typed ("1.99"): the server turns it
// into minor units by the currency, so no float ever carries money.
(function () {
  var S = window.SP || {};
  if (!S.archive || !S.book) return;
  var base = '/api/archives/' + encodeURIComponent(S.archive) + '/books/' + encodeURIComponent(S.book) + '/store-prices';
  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function parse(r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); }
  function fail(msg) { var e = $('sp-error'); e.textContent = msg || ''; e.hidden = !msg; }

  function row(s, rights) {
    var tr = el('tr');
    tr.appendChild(el('td', null, s.label));
    function says(v) { return v.amount + ' ' + v.currency + ' · ' + (v.rights || []).join(', ') + ' · from ' + v.effective_from; }
    var now = el('td', 'mono', s.error ? s.error : (s.set ? says(s) : 'not set'));
    (s.scheduled || []).forEach(function (v) { now.appendChild(el('div', 'faint', 'next: ' + says(v))); });
    tr.appendChild(now);
    var amt = el('input', 'sp-amount'); amt.type = 'text'; amt.inputMode = 'decimal'; amt.placeholder = '1.00';
    amt.setAttribute('aria-label', s.label + ' amount');
    if (s.set) amt.value = s.amount;
    var cur = el('input', 'sp-cur'); cur.type = 'text'; cur.maxLength = 3; cur.value = s.currency || 'USD';
    cur.setAttribute('aria-label', s.label + ' currency');
    var td = el('td'); td.appendChild(amt); tr.appendChild(td);
    td = el('td'); td.appendChild(cur); tr.appendChild(td);
    var rt = el('td', 'sp-rights'), have = s.set ? s.rights : ['save', 'port'];
    var boxes = rights.map(function (r) {
      var l = el('label'), b = el('input'); b.type = 'checkbox'; b.value = r; b.checked = have.indexOf(r) >= 0;
      l.appendChild(b); l.appendChild(document.createTextNode(' ' + r)); rt.appendChild(l); return b;
    });
    tr.appendChild(rt);
    var btn = el('button', null, 'Stage'), note = el('span', 'note mono');
    btn.type = 'button';
    btn.disabled = !S.target;
    btn.onclick = function () {
      fail('');
      var f = new FormData();
      f.append('store', s.store); f.append('amount', amt.value.trim()); f.append('currency', cur.value.trim().toUpperCase());
      boxes.forEach(function (b) { if (b.checked) f.append('rights', b.value); });
      btn.disabled = true; note.textContent = 'staging…';
      fetch(base, { method: 'POST', body: f, headers: { 'X-Mnem-Target': S.target } }).then(parse).then(function (r) {
        btn.disabled = false;
        if (!r.ok) { note.textContent = ''; fail(r.j.error || 'not staged'); return; }
        note.textContent = 'staged ' + r.j.path;
        load();
      }).catch(function (e) { btn.disabled = false; note.textContent = ''; fail(String(e)); });
    };
    td = el('td'); td.appendChild(btn); td.appendChild(document.createElement('br')); td.appendChild(note);
    tr.appendChild(td);
    return tr;
  }

  function load() {
    fetch(base).then(parse).then(function (r) {
      if (!r.ok) { fail(r.j.error || 'could not read the store prices'); return; }
      var body = $('sp-rows');
      while (body.firstChild) body.removeChild(body.firstChild);
      r.j.stores.forEach(function (s) { body.appendChild(row(s, r.j.rights)); });
    }).catch(function (e) { fail(String(e)); });
  }
  load();
})();
