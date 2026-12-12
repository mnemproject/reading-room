// directory_profile.js — the person's directory profile (readingroom/directory_profile.py). Profile fields are
// editable; names and email are read-only (a change to them goes to the custodian). "Show what would change" STAGES
// the proposal and shows the sheet; only the sheet's button pushes and files, with the sheet's digest. The machine
// check (readingroom/machine_id.py) is shown first: a warning, never a change.
(function () {
  var A = (window.ME || {}).archive;
  if (!A) return;
  var base = '/api/archives/' + encodeURIComponent(A);
  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function clear(n) { while (n.firstChild) n.removeChild(n.firstChild); }
  function parse(r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); }
  function show(n, on) { n.hidden = !on; }
  function fmt(v) { return v == null || v === '' ? '—' : (Array.isArray(v) ? v.join(', ') : String(v)); }
  function fail(msg) { var e = $('me-error'); e.textContent = msg; show(e, true); }

  function machine() {
    fetch(base + '/machine').then(parse).then(function (r) {
      var box = $('me-machine'); clear(box);
      if (!r.ok) return;
      var c = r.j.check || {};
      box.setAttribute('data-state', c.state || 'unknown');
      box.appendChild(el('div', 'eyebrow', 'this machine · fingerprint ' + (r.j.fingerprint_short || '') + '…'));
      var head = { match: 'The directory lists your address on this machine.',
                   mismatch: 'Your address is listed on another machine.',
                   unlisted: 'No machine record lists your address.',
                   unknown: 'The machine check cannot be made here.' }[c.state] || '';
      box.appendChild(el('strong', null, head));
      if (c.why) box.appendChild(el('p', 'note', c.why));
      if (c.offer) box.appendChild(el('p', 'note', c.offer));
      show(box, true);
    }).catch(function () {});
  }

  function readonly(j) {
    var dl = $('me-readonly'); clear(dl);
    [['first name', j.names.first_name], ['last name', j.names.last_name], ['full name', j.names.full_name],
     ['email', j.email]].forEach(function (p) {
      dl.appendChild(el('dt', 'k', p[0])); dl.appendChild(el('dd', 'mono', fmt(p[1])));
    });
    $('me-custodian-note').textContent = 'Read-only here: ' + j.custodian_note + '.';
  }

  function fields(j) {
    var box = $('me-fields'); clear(box);
    j.editable.forEach(function (f) {
      if (f === 'photo') {
        var l0 = el('label', 'prof-field'); l0.appendChild(el('span', 'k', 'photo'));
        l0.appendChild(el('span', 'mono', fmt(j.profile.photo))); box.appendChild(l0); return;
      }
      var l = el('label', 'prof-field');
      l.appendChild(el('span', 'k', f));
      var big = f === 'bio' || f === 'statement' || f === 'practice';
      var i = el(big ? 'textarea' : 'input');
      i.name = f; i.id = 'me-f-' + f;
      var v = j.profile[f];
      i.value = Array.isArray(v) ? v.join(', ') : (v || '');
      if (f === 'links') i.placeholder = 'https://…, https://…';
      i.setAttribute('data-orig', i.value);
      l.appendChild(i); box.appendChild(l);
    });
  }

  function sheet(s) {
    var box = $('me-sheet'); clear(box);
    box.appendChild(el('div', 'eyebrow', 'the sheet — what your yes does'));
    var t = el('table', 'me-changes'), h = el('tr');
    ['field', 'now', 'proposed'].forEach(function (x) { h.appendChild(el('th', null, x)); });
    t.appendChild(h);
    s.changes.forEach(function (c) {
      var tr = el('tr'); tr.appendChild(el('td', 'mono', c.field));
      tr.appendChild(el('td', null, fmt(c.old))); tr.appendChild(el('td', null, c.new == null ? '(removed)' : fmt(c.new)));
      t.appendChild(tr);
    });
    box.appendChild(t);
    box.appendChild(el('p', 'note', 'Staged in your principal book: ' + s.staged.join(', ')));
    var ol = el('ol');
    s.acts.forEach(function (a) { ol.appendChild(el('li', 'mono', a)); });
    box.appendChild(ol);
    box.appendChild(el('p', 'note mono', 'digest ' + s.digest + ' · proposal sha256 ' + s.params.proposal_sha256));
    if (s.pushed) box.appendChild(el('p', 'note', 'Pushed already; your yes files the request.'));
    var go = el('button', 'primary', s.pushed ? 'Yes — file it' : 'Yes — push and file'); go.type = 'button';
    var no = el('button', null, s.pushed ? 'Drop it (nothing is filed)' : 'Discard'); no.type = 'button';
    var err = el('p', 'danger'); err.hidden = true;
    go.addEventListener('click', function () {
      go.disabled = true;
      fetch(base + '/me/confirm', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                    body: JSON.stringify({ digest: s.digest }) })
        .then(parse).then(function (r) {
          if (!r.ok) { err.textContent = r.j.error || 'not filed'; err.hidden = false; go.disabled = false; return; }
          load();
        }).catch(function (e) { err.textContent = String(e); err.hidden = false; go.disabled = false; });
    });
    no.addEventListener('click', function () {
      fetch(base + '/me/discard', { method: 'POST' }).then(function () { load(); });
    });
    var row = el('div', 'btn-row'); row.appendChild(go); row.appendChild(no);
    box.appendChild(row); box.appendChild(err);
    show(box, true);
  }

  function status(q) {
    var box = $('me-status'); clear(box);
    if (!q) { show(box, false); return; }
    box.appendChild(el('div', 'eyebrow', 'your last proposal'));
    var head = { applied: 'Applied', pending: 'Waiting', rejected: 'Declined', failed: 'Attempted and failed', unknown: 'Unknown' }[q.state] || q.state;
    box.appendChild(el('strong', null, head + (q.filed_at ? ' · filed ' + q.filed_at : '')));
    if (q.self_publish_reason) {
      box.appendChild(el('p', 'note', 'Not published automatically; it is with your custodian:'));
      box.appendChild(el('blockquote', null, q.self_publish_reason));
    } else if (q.why) {
      box.appendChild(el('p', 'note', q.why));
    }
    show(box, true);
  }

  function load() {
    $('me-error').hidden = true;
    fetch(base + '/me').then(parse).then(function (r) {
      if (!r.ok) { fail(r.j.error || 'could not read'); return; }
      var j = r.j;
      status(j.request);
      if (!j.available) { fail(j.why || 'your directory record cannot be read'); show($('me-card'), false); return; }
      $('me-handle').textContent = j.handle;
      readonly(j); fields(j); show($('me-card'), true);
      var p = j.plan;
      if (p && !p.filed) sheet(p); else show($('me-sheet'), false);
    }).catch(function (e) { fail(String(e)); });
  }

  $('me-form').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var edits = {};
    Array.prototype.forEach.call($('me-fields').querySelectorAll('input,textarea'), function (i) {
      if (i.value === i.getAttribute('data-orig')) return;
      edits[i.name] = i.name === 'links'
        ? i.value.split(',').map(function (x) { return x.trim(); }).filter(Boolean) : i.value;
    });
    var fd = new FormData();
    fd.append('edits', JSON.stringify(edits));
    var f = $('me-photo').files[0];
    if (f) fd.append('photo', f, f.name);
    $('me-note').textContent = 'staging…';
    fetch(base + '/me/plan', { method: 'POST', body: fd }).then(parse).then(function (r) {
      $('me-note').textContent = '';
      if (!r.ok) { fail(r.j.error || 'not staged'); return; }
      $('me-error').hidden = true;
      sheet(r.j);
    }).catch(function (e) { $('me-note').textContent = ''; fail(String(e)); });
  });

  machine();
  load();
})();
