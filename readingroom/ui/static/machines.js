// machines.js — Me and my machines (readingroom/actants.py, readingroom/cleanup.py).
// Every write carries the page-only token (X-Mnem-Confirm) and is a sheet the person says yes to. The invite link is
// fetched only when asked for, and never kept by this page beyond showing it.
(function () {
  var A = (window.MM || {}).archive;
  if (!A) return;
  var base = '/api/archives/' + encodeURIComponent(A) + '/machines';
  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function clear(n) { while (n.firstChild) n.removeChild(n.firstChild); }
  function parse(r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); }
  function get(path) { return fetch(base + path).then(parse); }
  function post(path, body) {
    return fetch(base + path, { method: 'POST', headers: { 'Content-Type': 'application/json',
      'X-Mnem-Confirm': (window.MM || {}).token || '' }, body: JSON.stringify(body || {}) }).then(parse);
  }
  function err(msg) { var p = $('mm-error'); p.textContent = msg || ''; p.hidden = !msg; }
  function fields(dl, rows) {
    clear(dl);
    rows.forEach(function (r) { dl.appendChild(el('dt', 'k', r[0])); dl.appendChild(el('dd', 'mono', r[1] == null ? '—' : String(r[1]))); });
  }
  function button(text, fn, primary) {
    var b = el('button', primary ? 'btn primary' : 'btn', text); b.type = 'button';
    b.addEventListener('click', function () { b.disabled = true; fn(b); }); return b;
  }

  function sheetBox(box, title, rows, yes, go) {
    clear(box);
    box.appendChild(el('div', 'eyebrow', title));
    var dl = el('dl', 'fields'); fields(dl, rows); box.appendChild(dl);
    box.appendChild(button(yes, go, true));
  }

  function load() {
    get('').then(function (r) {
      if (!r.ok) { err(r.j.error); return; }
      var o = r.j;
      fields($('mm-me-fields'), [['nickname', o.nickname], ['address', o.short], ['identity', o.identity],
        ['person (handle)', o.handle], ['joined', o.headless ? 'headless (no invites from here)' : 'interactive']]);
      var seats = $('mm-seats'); clear(seats);
      if (!o.direct_seats.length) seats.appendChild(el('p', 'note', o.seats_note || 'This machine is directly an actant of no namespace: an invite from here would bring no seat.'));
      o.direct_seats.forEach(function (s) {
        var l = el('label', 'prof-field'); var c = el('input'); c.type = 'checkbox'; c.value = s.path; c.className = 'mm-ns';
        l.appendChild(c); l.appendChild(el('span', 'mono', ' ' + s.path)); seats.appendChild(l);
      });
      var inv = $('mm-invites'); clear(inv);
      o.invites.forEach(function (i) {
        var p = el('p', 'note', (i.kind === 'invite_actant' ? 'headless invite' : 'invite') + ' · ' + i.status +
          (i.invite_id ? ' · invite ' + i.invite_id + ' · expires ' + i.expires_at : ' · no link yet') +
          (i.cool_off_until ? ' · cool-off: no seat is made before ' + i.cool_off_until : ''));
        if (i.link_arrived) p.appendChild(button('Show the link (open it on the new machine only)', function (b) {
          post('/invites/' + encodeURIComponent(i.uuid) + '/link').then(function (x) {
            b.disabled = false; if (!x.ok) { err(x.j.error); return; }
            var code = el('code', 'mono', x.j.link); p.appendChild(el('br')); p.appendChild(code);
          });
        }));
        inv.appendChild(p);
      });
      var nl = $('mm-notice-list'); clear(nl);
      if (!o.notices.length) nl.appendChild(el('p', 'note', 'No notices.'));
      o.notices.forEach(function (n) {
        var p = el('p', 'note', n.phase === 'request'
          ? 'invite ' + n.invite_id + ' asked by ' + n.asker + ' at ' + n.at + ' (' + n.seat + ' on ' + (n.namespaces.join(', ') || 'no namespace') + ')' +
            (n.cool_off_until ? ' · no seat is made before ' + n.cool_off_until + '; any of your machines can cancel until then' : '')
          : 'invite ' + n.invite_id + ': ' + n.joiner + ' was seated at ' + n.at);
        if (n.phase === 'request') p.appendChild(button('Cancel this invite', function (b) {
          post('/cancel/plan', { invite_id: n.invite_id }).then(function (x) {
            b.disabled = false; if (!x.ok) { err(x.j.error); return; }
            var box = el('div', 'card'); p.appendChild(box);
            sheetBox(box, 'the sheet · cancel invite ' + x.j.invite_id, [['filed by', x.j.short], ['effect', x.j.effect]],
              'Yes, file the cancel', function () { post('/cancel/confirm', { digest: x.j.digest }).then(function (y) {
                if (!y.ok) { err(y.j.error); return; } window.location.reload(); }); });
          });
        }));
        nl.appendChild(p);
      });
    });
    get('/cleanup').then(function (r) {
      var box = $('mm-cleanup-list'); clear(box);
      if (!r.ok) { box.appendChild(el('p', 'note', r.j.error)); return; }
      if (!r.j.commands.length) box.appendChild(el('p', 'note', 'No cleanup commands.'));
      r.j.commands.forEach(function (c) {
        var p = el('p', 'note', 'command ' + (c.command_id || '').slice(0, 8) + ' · seq ' + c.seq + ' · ' + c.verdict + ': ' + c.reason +
          (c.acted ? ' · obeyed here: ' + c.acted.dropped + ' key entr' + (c.acted.dropped === 1 ? 'y' : 'ies') + ' dropped' : '') +
          (c.answered ? ' · answered' : c.staged ? ' · answer staged: push it from the review sheet' : ''));
        // the sheet first (§3): the books the command names and the entries that would leave, then the yes
        if (!c.answered && !c.staged && !c.acted && c.verdict === 'obey') p.appendChild(button('Look at what would be dropped', function (b) {
          post('/cleanup/' + encodeURIComponent(c.command_id) + '/plan').then(function (x) {
            b.disabled = false; if (!x.ok) { err(x.j.error); return; }
            var s = x.j, sheet = el('div', 'card'); p.appendChild(sheet);
            sheetBox(sheet, 'the sheet · key cleanup ' + s.seq, [['issued', s.issued_at], ['expires', s.expires_at],
              ['books named', s.named], ['held here, would be dropped', s.drops.map(function (d) { return d.label + ' (channel ' + d.channel + ')'; }).join(', ') || 'none'],
              ['effect', s.effect]], 'Yes, drop these keys and answer done', function () {
              post('/cleanup/' + encodeURIComponent(c.command_id) + '/obey', { digest: s.digest }).then(function (y) {
                if (!y.ok) { err(y.j.error); return; }
                var done = el('p', 'note', y.j.dropped + ' key entr' + (y.j.dropped === 1 ? 'y' : 'ies') + ' dropped; the answer is staged. ');
                var a = el('a', null, 'Push it from the review sheet'); a.href = y.j.review; done.appendChild(a); sheet.appendChild(done);
              });
            });
          });
        }, true));
        else if (!c.answered && !c.staged && c.answerable) p.appendChild(button('Answer ' + c.verdict, function () {
          post('/cleanup/' + encodeURIComponent(c.command_id) + '/answer').then(function (x) { if (!x.ok) { err(x.j.error); return; } window.location.href = x.j.review; });
        }));
        box.appendChild(p);
      });
    });
  }

  $('mm-invite-form').addEventListener('submit', function (ev) {
    ev.preventDefault(); err('');
    var ns = Array.prototype.map.call(document.querySelectorAll('.mm-ns:checked'), function (c) { return c.value; });
    post('/invite/plan', { namespaces: ns, hours: $('mm-hours').value, machine_kind: $('mm-kind').value || null }).then(function (r) {
      if (!r.ok) { err(r.j.error); return; }
      var s = r.j;
      sheetBox($('mm-invite-sheet'), 'the sheet · ' + s.kind, [['asked by', s.short], ['for', s.machine], ['seat', s.seat],
        ['namespaces', s.params.namespaces.join(', ') || 'none (a plain join)'], ['expires', s.params.expires_at],
        ['cool-off', s.cool_off], ['notices', s.notice], ['link', s.link]], 'Yes, file this ask', function () {
        post('/invite/confirm', { digest: s.digest }).then(function (x) { if (!x.ok) { err(x.j.error); return; } window.location.reload(); });
      });
    });
  });

  $('mm-confirm-form').addEventListener('submit', function (ev) {
    ev.preventDefault(); err('');
    post('/confirm/plan', { invite_id: $('mm-c-invite').value.trim(), address: $('mm-c-address').value.trim() }).then(function (r) {
      if (!r.ok) { err(r.j.error); return; }
      var s = r.j;
      sheetBox($('mm-confirm-card'), 'a machine asks to join as yours', [['invite', s.invite_id], ['person', s.handle],
        ['new address', s.short], ['confirmed by', 'this machine'], ['check', s.check]], 'Yes, this is my machine', function () {
        post('/confirm/confirm', { digest: s.digest, address: s.address }).then(function (x) { if (!x.ok) { err(x.j.error); return; } window.location.reload(); });
      });
    });
  });

  load();
})();
