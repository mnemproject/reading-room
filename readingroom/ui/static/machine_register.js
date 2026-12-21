// machine_register.js — mint this machine's own identity and register it (readingroom/machine_register.py).
// Three clicks, each its own: mint (your click), "show the sheet" (stages the bundle), and the sheet's button (pushes and
// files with the sheet's digest, signed by your root). The key never reaches this page: only the public address does.
(function () {
  var A = (window.ME || {}).archive;
  if (!A) return;
  var base = '/api/archives/' + encodeURIComponent(A) + '/machine';
  var box = document.getElementById('me-register');
  if (!box) return;
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function clear(n) { while (n.firstChild) n.removeChild(n.firstChild); }
  function parse(r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); }
  // the confirmation lives only in this rendered page: every write carries it (the server refuses one without)
  function post(path, body, extra) {
    var h = { 'Content-Type': 'application/json', 'X-Mnem-Confirm': (window.ME || {}).regToken || '' };
    if (extra) for (var k in extra) h[k] = extra[k];
    return fetch(base + path, { method: 'POST', headers: h, body: JSON.stringify(body || {}) }).then(parse);
  }
  function note(msg, bad) { var p = el('p', bad ? 'danger' : 'note', msg); box.appendChild(p); }

  // MC3: the optional description ("what this machine is good at"). It checks with the server (mnem-core's wall) as the
  // person types and shows exactly what would be sent; nothing is sent until the sheet is confirmed. All text is set with
  // textContent, never as markup.
  function describeField() {
    var wrap = el('div', 'desc');
    var lab = el('label', 'k', 'What this machine is good at (optional)'); lab.htmlFor = 'mr-good-at';
    var inp = el('input', 'mono'); inp.id = 'mr-good-at'; inp.autocomplete = 'off';
    inp.placeholder = 'e.g. testing, front end, high-end graphics';
    var help = el('p', 'note', 'Your own words, no numbers or specs, no operating system or model names, no host names. ' +
      'It is your claim, not a measurement. Exactly the text shown below is what is sent, and only when you confirm the sheet. ' +
      'No OS, model or other specs are sent.');
    var prev = el('p', 'note'); prev.setAttribute('aria-live', 'polite'); prev.id = 'mr-good-at-preview'; help.id = 'mr-good-at-help';
    inp.setAttribute('aria-describedby', 'mr-good-at-help mr-good-at-preview');
    var seq = 0, timer = null;
    function check() {
      var v = inp.value, mine = ++seq;
      if (!v.trim()) { prev.className = 'note'; prev.textContent = 'No description will be sent.'; inp.removeAttribute('aria-invalid'); return; }
      fetch(base + '/register/describe', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ good_at: v }) })
        .then(parse).then(function (r) {
          if (mine !== seq) return;
          if (r.ok && r.j.ok) {
            inp.removeAttribute('aria-invalid'); prev.className = 'note';
            // the server decides what is blank (its strip() and this page's trim() differ on a few control characters)
            prev.textContent = r.j.text == null ? 'No description will be sent.' : 'Will be sent: “' + r.j.text + '”';
          } else {
            inp.setAttribute('aria-invalid', 'true'); prev.className = 'danger';
            prev.textContent = (r.j && (r.j.refusal || r.j.error)) || 'not accepted';
          }
        }).catch(function () {
          if (mine !== seq) return;          // a late failure of an older check must not overwrite the current preview
          inp.setAttribute('aria-invalid', 'true'); prev.className = 'danger'; prev.textContent = 'could not check the wording; nothing is sent'; });
    }
    inp.addEventListener('input', function () { clearTimeout(timer); timer = setTimeout(check, 250); });
    prev.textContent = 'No description will be sent.';
    wrap.appendChild(lab); wrap.appendChild(inp); wrap.appendChild(help); wrap.appendChild(prev);
    return { node: wrap, value: function () { return inp.value.trim() ? inp.value : null; } };
  }
  function planBody(name, d) { var b = {}; if (name) b.name = name; var g = d.value(); if (g !== null) b.good_at = g; return b; }

  function sheet(s) {
    box.appendChild(el('div', 'eyebrow', 'the sheet · ' + (s.flow === 'register' ? 'register this machine' : 'add an address to this machine')));
    var dl = el('dl', 'fields');
    [['machine name', s.machine], ['new address', s.machine_address], ['signed by (root)', s.identity + ' · ' + s.address],
     ['machine ID (fingerprint)', s.fingerprint_short + '…'], ['sent', s.sends],
     ['description sent', s.good_at ? '“' + s.good_at + '”' : 'none']].forEach(function (p) {
      dl.appendChild(el('dt', 'k', p[0])); dl.appendChild(el('dd', 'mono', p[1]));
    });
    box.appendChild(dl);
    s.acts.forEach(function (a) { box.appendChild(el('p', 'note', '• ' + a)); });
    var go = el('button', 'btn primary', 'Yes, push and file this'); go.type = 'button';
    var no = el('button', 'btn', 'Discard'); no.type = 'button';
    go.addEventListener('click', function () {
      go.disabled = true;
      // the token is spent by the filing: reload for a fresh one (the page carries it)
      post('/register/confirm', { digest: s.digest }, { 'X-Mnem-Target': s.target_fingerprint }).then(function (r) {
        if (!r.ok) { go.disabled = false; note(r.j.error || 'not filed', true); return; }
        window.location.reload();
      });
    });
    no.addEventListener('click', function () { post('/register/discard').then(function (r) { if (!r.ok) note(r.j.error, true); load(); }); });
    var row = el('div', 'btn-row'); row.appendChild(go); row.appendChild(no); box.appendChild(row);
  }

  function load() {
    fetch(base + '/register').then(parse).then(function (r) {
      clear(box);
      if (!r.ok) { box.hidden = true; return; }
      var j = r.j;
      box.appendChild(el('div', 'eyebrow', 'this machine’s own identity'));
      if (j.state === 'no_machine_identity') {
        box.appendChild(el('p', 'note', 'Everyday work on this machine can use a key of its own, kept in this machine’s ' +
          'keystore. It is not a recovery-word identity: no words, no backup, and it is retired with this machine. ' +
          'Its post-quantum key comes from its own 24 PQ words, kept in this machine’s vault only and never backed ' +
          'up: no browser backup step, and its grants go to the next machine identity when it is retired. ' +
          'Your root (your recovery words) approves it.'));
        if (j.orphan) {
          note('The vault holds a machine key for this archive that this room does not hold (a mint that did not finish).');
          var ro = el('button', 'btn', 'Retire it'); ro.type = 'button';
          ro.addEventListener('click', function () { post('/retire', { click: true }).then(function (r) { if (!r.ok) note(r.j.error, true); else load(); }); });
          box.appendChild(ro); box.hidden = false; return;
        }
        if (!(j.can_mint || {}).ok) { note((j.can_mint || {}).why || 'not available here'); box.hidden = false; return; }
        var name = el('input', 'mono'); name.placeholder = 'a name for this machine, e.g. studio-mac'; name.id = 'mr-name';
        var b = el('button', 'btn', 'Mint this machine’s identity'); b.type = 'button';
        b.addEventListener('click', function () {
          b.disabled = true;
          post('/mint', { name: name.value, click: true }).then(function (m) {
            if (!m.ok) { b.disabled = false; note(m.j.error || 'not minted', true); return; }
            load();
          });
        });
        var row = el('div', 'btn-row'); row.appendChild(name); row.appendChild(b); box.appendChild(row);
      } else {
        var mi = j.machine_identity || {};
        box.appendChild(el('p', 'mono', (mi.name || '') + ' · ' + (mi.address || '')));
        if (j.state === 'minted' || j.state === 'staged' || j.state === 'refused') {
          var rt = el('button', 'btn', 'Retire this machine identity'); rt.type = 'button';
          rt.title = 'it was never registered; nothing is deleted';
          rt.addEventListener('click', function () { post('/retire', { click: true }).then(function (r) { if (!r.ok) note(r.j.error, true); else load(); }); });
          box.appendChild(rt);
        }
        if (j.plan) { sheet(j.plan); }
        else if (j.state === 'minted') {
          var nm0 = el('input', 'mono'); nm0.placeholder = 'machine name (default: ' + (mi.name || '') + ')';
          var d0 = describeField();
          var s = el('button', 'btn', 'Show what would be filed'); s.type = 'button';
          s.addEventListener('click', function () {
            post('/register/plan', planBody(nm0.value, d0)).then(function (p) { if (!p.ok) { note(p.j.error || 'not staged', true); return; } clear(box); sheet(p.j); });
          });
          var row3 = el('div', 'btn-row'); row3.appendChild(nm0); row3.appendChild(s); box.appendChild(d0.node); box.appendChild(row3);
        } else if (j.request) {
          var head = { pending: 'With your custodian', registered: 'Registered', refused: 'Refused', unknown: 'Unknown' }[j.state] || j.state;
          box.appendChild(el('strong', null, head));
          if (j.request.why) box.appendChild(el('p', 'note', j.request.why));
          if (j.activated) box.appendChild(el('p', 'note', 'This room now acts as the machine identity; your root stays held and can be chosen in the switcher to approve another machine.'));
          if (j.can_activate) {
            var act = el('button', 'btn primary', 'Act as this machine identity'); act.type = 'button';
            act.addEventListener('click', function () { post('/register/activate').then(function (r) { if (!r.ok) note(r.j.error, true); else load(); }); });
            box.appendChild(act);
          }
          if (j.state === 'refused') {
            var nm = el('input', 'mono'); nm.placeholder = 'a different machine name (optional)';
            var d1 = describeField();
            var again = el('button', 'btn', 'Show what would be filed again'); again.type = 'button';
            again.addEventListener('click', function () {
              post('/register/plan', planBody(nm.value, d1)).then(function (p) { if (p.ok) { clear(box); sheet(p.j); } else note(p.j.error, true); });
            });
            var row2 = el('div', 'btn-row'); row2.appendChild(nm); row2.appendChild(again); box.appendChild(d1.node); box.appendChild(row2);
          }
        }
      }
      box.hidden = false;
    }).catch(function () { box.hidden = true; });
  }
  load();
})();
