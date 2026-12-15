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

  // ---- machines waiting to be admitted: the custodian's SIGNED answer, checked by the room before a row is shown ----
  function localTime(iso) {
    var t = el('time', null, iso ? new Date(iso).toLocaleString() : '—');
    if (iso) { t.dateTime = iso; t.title = iso + ' (' + (Intl.DateTimeFormat().resolvedOptions().timeZone || 'local') + ': ' + new Date(iso).toLocaleString() + ')'; }
    return t;
  }
  function ago(iso) {
    if (!iso) return '';
    var m = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 60000));
    return m < 1 ? 'just now' : m < 60 ? m + ' min ago' : Math.round(m / 60) + ' h ago';
  }
  function copyButton(text, label) {
    var b = el('button', 'btn', label || 'Copy'); b.type = 'button';
    b.addEventListener('click', function () {
      if (navigator.clipboard) navigator.clipboard.writeText(text).then(function () { b.textContent = 'Copied'; });
    });
    return b;
  }
  // the first 8 and last 4 marked three ways: bold, a thin separator, and a spoken label
  function markedAddress(addr) {
    var p = el('p', 'mono'); p.setAttribute('aria-label', 'first eight ' + addr.slice(0, 8).split('').join(' ') +
      ', last four ' + addr.slice(-4).split('').join(' '));
    p.appendChild(el('strong', null, addr.slice(0, 8))); p.appendChild(el('span', 'faint', ' … '));
    p.appendChild(el('strong', null, addr.slice(-4)));
    return p;
  }
  var waitingTries = 0, shownSig = null;
  function list_() { return $('mm-waiting-list'); }
  function loadWaiting(fresh) {
    var status = $('mm-waiting-status'), list = $('mm-waiting-list');
    get('/waiting' + (fresh ? '?fresh=1' : '')).then(function (r) {
      if (!r.ok) { status.textContent = r.j.error || 'Could not check.'; return; }
      var o = r.j;
      if (o.state === 'checking') {
        status.textContent = 'Asking your custodian…';
        if (++waitingTries < 40) setTimeout(function () { loadWaiting(false); }, 3000);
        else status.textContent = 'Your custodian has not answered yet. Use the typed form under Advanced, or check again.';
        return;
      }
      var polling = false;
      if (o.stale && waitingTries < 40) { waitingTries++; polling = true; setTimeout(function () { loadWaiting(false); }, 3000); }
      else if (!o.stale) waitingTries = 0;
      // a re-poll that changed nothing must not rebuild the list: that would wipe a half-typed last 4 and any open sheet
      var sig = JSON.stringify([o.state, o.rows, o.count, o.hidden, o.truncated]);
      var same = sig === shownSig && o.state === 'answered';
      shownSig = sig;
      if (!same) clear(list);
      list.dataset.stale = polling ? '1' : '';   // only while something is actually re-polling
      if (o.state === 'refused') { status.textContent = 'The intake says your custodian did not list machines: ' + o.why + '. (A refusal is not signed, so the room cannot tell it is genuine.)'; return; }
      if (o.state !== 'answered') {
        status.textContent = 'Could not check which machines are waiting (' + (o.why || 'cannot tell') + '). This does NOT mean none ' +
          'is waiting. Use the typed form under Advanced if you have the invite id and address.';
        return;
      }
      var checked = o.checked_at ? ' (checked ' + new Date(o.checked_at).toLocaleTimeString() + ' your time)' : '';
      if (o.stale) { checked += polling ? ' · an older answer, checking again' : ' · an older answer: press Check now'; list.style.opacity = '0.55'; } else list.style.opacity = '';
      if (!o.rows.length) {
        status.textContent = 'No machine is waiting to be admitted' + checked + '. To add a machine, ask your custodian for a machine invite or make one from this page.' +
          (o.hidden ? ' ' + o.hidden + ' you marked "It isn\'t mine" stay hidden.' : '');
        return;
      }
      var closedOnly = o.rows.every(function (r) { return CLOSED[r.state] && !r.sent; });
      status.textContent = (closedOnly ? 'No machine is waiting for you to admit' + checked + '. Recently closed ones are listed below.'
        : o.count === 0 ? 'No machine is waiting for you to admit' + checked + '. The rows below are for your information.'
        : o.count + (o.count === 1 ? ' machine is' : ' machines are') + ' waiting to be admitted' + checked + '.') +
        (o.truncated ? ' The list is cut short: ask your custodian for the rest.' : '');
      if (!same) o.rows.forEach(function (row) { list.appendChild(waitingRow(o, row)); });
    });
  }
  var CLOSED = { seated: 'joined', expired: 'the invite ended: ask your custodian for a new one',
    declined: 'declined by your custodian: ask them for a new invite if this was your machine',
    revoked: 'the invite was closed: ask your custodian for a new one' };
  function waitingRow(o, row) {
    var li = el('li', 'card');
    if (row.sent) {
      li.appendChild(el('p', null, 'Admission sent for ' + row.address_short + '. Waiting for your custodian to approve the seat.'));
      return li;
    }
    if (row.state === 'no_deposit') {
      li.appendChild(el('p', null, 'Invite ' + row.invite_id + ' is open and nobody has used it yet.'));
      return li;
    }
    if (CLOSED[row.state]) {          // a row the custodian has closed (or the person's machine has joined): history, not a request
      li.className = 'card closed';
      var c = el('p'); c.appendChild(el('span', 'faint', 'Recently closed · '));
      c.appendChild(el('strong', null, row.address_short || (row.address ? row.address.slice(0, 8) + '…' + row.address.slice(-4) : 'invite ' + row.invite_id)));
      c.appendChild(document.createTextNode(' · ' + CLOSED[row.state] + (row.nickname ? ' · calls itself ' + row.nickname + ' (its own claim)' : '')));
      li.appendChild(c);
      return li;
    }
    var h = el('p'); h.appendChild(el('strong', null, row.address.slice(0, 8))); h.appendChild(el('span', 'faint', '…'));
    h.appendChild(el('strong', null, row.address.slice(-4))); h.appendChild(document.createTextNode(' wants to join as yours'));
    li.appendChild(h);
    var full = el('p', 'mono', row.address); full.style.wordBreak = 'break-all'; li.appendChild(full);
    li.appendChild(copyButton(row.address, 'Copy address'));
    var bits = [];
    if (row.nickname) bits.push('calls itself ' + row.nickname + ' (the machine\'s own claim)');
    var meta = el('p', 'note', bits.join(' · ')); 
    meta.appendChild(document.createTextNode((bits.length ? ' · ' : '') + 'deposited ')); meta.appendChild(localTime(row.deposited_at));
    meta.appendChild(document.createTextNode(' (' + ago(row.deposited_at) + ')'));
    if (row.invite_expires_at) { meta.appendChild(document.createTextNode(' · invite ends ')); meta.appendChild(localTime(row.invite_expires_at)); }
    if (row.namespaces.length) meta.appendChild(document.createTextNode(' · would join ' + row.namespaces.join(', ')));
    meta.appendChild(document.createTextNode(row.origin === 'console' ? ' · made in the custodian\'s console' : row.origin === 'self' ? ' · made by you' : ''));
    li.appendChild(meta);
    if (row.handle_warning) li.appendChild(el('p', 'danger', row.handle_warning));
    if (row.deposits_on_invite > 1) li.appendChild(el('p', 'danger', 'This link was used by more than one machine: admit only for the one in front of you.'));
    var st = el('p', 'note'); st.setAttribute('aria-live', 'polite'); li.appendChild(st);
    var box = el('div'); li.appendChild(box);
    var texts = { held: 'Held' + (row.hold_until ? ' until ' + new Date(row.hold_until).toLocaleString() : '') + '; any of your machines can cancel.',
      admitted: 'Recorded. Your custodian approves the seat next.', seated: 'Joined' + (row.nickname ? ' as ' + row.nickname : '') + '.',
      declined: 'Declined by your custodian. Ask them for a new invite if this was your machine.',
      expired: 'The invite ended. Ask your custodian for a new one.', revoked: 'The invite was closed. Ask your custodian for a new one.' };
    if (!row.admittable) { st.textContent = texts[row.state] || ''; return li; }
    li.appendChild(el('p', 'note', 'Open Reading Room on the new machine. It shows the same first 8 and last 4 characters. If they match, admit. ' +
      'If they do not, or you did not just set up a machine, press It isn\'t mine.'));
    var lab = el('label', 'prof-field'); lab.appendChild(el('span', 'k', 'the last 4 characters the NEW machine shows'));
    var tail = el('input', 'mono'); tail.maxLength = 4; tail.autocomplete = 'off'; tail.spellcheck = false; tail.size = 6; lab.appendChild(tail); li.appendChild(lab);
    var row_ = el('div', 'btn-row'); li.appendChild(row_);
    row_.appendChild(button('Admit this address', function (b) {
      if (list_().dataset.stale) { b.disabled = false; err('This list is being checked again. Try in a moment.'); return; }
      err('Checking with your custodian before showing the sheet; this can take up to a minute…');
      post('/admit/plan', { invite_id: row.invite_id, address: row.address, last4: tail.value.trim(), deposit_uuid: row.deposit_uuid }).then(function (x) {
        b.disabled = false; if (!x.ok) { err(x.j.error); return; }
        if (!box.isConnected) { err('The list changed while this was being checked; press Admit again.'); return; }
        err('');
        clear(box);
        box.appendChild(el('div', 'eyebrow', 'the sheet · admit this address'));
        var big = markedAddress(x.j.address); big.style.fontSize = '1.4em'; box.appendChild(big);
        var f = el('p', 'mono', x.j.address); f.style.wordBreak = 'break-all'; box.appendChild(f);
        var dl = el('dl', 'fields'); fields(dl, [['person', x.j.handle], ['archive', x.j.archive], ['signed by', 'this machine (' + x.j.confirmer.slice(0, 8) + '…' + x.j.confirmer.slice(-4) + ')'],
          ['effect', 'this signs a statement from this machine; the new machine is not seated until your custodian approves the seat']]); box.appendChild(dl);
        box.appendChild(button('Sign and send my admission', function (sb) {
          post('/confirm/confirm', { digest: x.j.digest, address: x.j.address }).then(function (y) { if (!y.ok) { sb.disabled = false; err(y.j.error); return; } window.location.reload(); });
        }, true));
      });
    }, true));
    row_.appendChild(button('It isn\'t mine', function (b) {
      post('/waiting/dismiss', { invite_id: row.invite_id, address: row.address, deposit_uuid: row.deposit_uuid }).then(function (x) {
        b.disabled = false; if (!x.ok) { err(x.j.error); return; }
        clear(box); st.textContent = x.j.note; box.appendChild(copyButton(x.j.message, 'Copy message for your custodian'));
        tail.disabled = true;
      });
    }));
    row_.appendChild(button('Close the whole invite', function (b) {
      post('/cancel/plan', { invite_id: row.invite_id, reason: 'not mine: ' + row.address.slice(0, 8) + '…' + row.address.slice(-4) }).then(function (x) {
        b.disabled = false; if (!x.ok) { err(x.j.error); return; }
        clear(box); box.appendChild(el('p', 'danger', 'This also closes the door for a machine that really is yours. Your custodian would have to make a new invite.'));
        sheetBox(box, 'the sheet · close invite ' + x.j.invite_id, [['filed by', x.j.short], ['effect', x.j.effect]], 'Yes, close the whole invite', function () {
          post('/cancel/confirm', { digest: x.j.digest }).then(function (y) { if (!y.ok) { err(y.j.error); return; } window.location.reload(); }); });
      });
    }));
    return li;
  }
  $('mm-waiting-refresh').addEventListener('click', function () { waitingTries = 0; $('mm-waiting-status').textContent = 'Asking your custodian…'; loadWaiting(true); });

  load();
  loadWaiting(false);
})();
