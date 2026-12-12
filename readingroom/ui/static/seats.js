// Seat actions (mnem-archivist docs/organization-build-plan.md O17): "Seat me here", "Seat someone…" and "Leave".
// Each is a chain write signed with the person's key, so this page only STAGES it (POST …/seats/plan, which signs
// nothing), shows the sheet — what would be signed, by whom, for whom, where — and asks. Only "Confirm and sign" on
// the sheet calls …/seats/<plan>/run, sending the plan's DIGEST, so the room signs exactly the plan shown (a changed
// or stale plan signs nothing); "Cancel" discards the plan. After sending, the room reads the chain back and says
// "done" only when the seat shows there (readingroom/seats.py).
(function () {
  var enc = encodeURIComponent;

  function el(tag, attrs, kids) {
    var n = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === 'text') n.textContent = attrs[k]; else n.setAttribute(k, attrs[k]);
    });
    (kids || []).forEach(function (c) { if (c) n.appendChild(c); });
    return n;
  }
  function post(url, body) {
    return fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'},
                       body: body === undefined ? undefined : JSON.stringify(body)}).then(function (r) {
      return r.text().then(function (t) {
        var j = null;
        try { j = JSON.parse(t); } catch (e) { /* not JSON */ }
        return {ok: r.ok, status: r.status, j: j || {}};
      });
    });
  }

  function dialog() {
    var d = document.getElementById('seat-dialog');
    if (d) return d;
    d = el('dialog', {id: 'seat-dialog', class: 'dialog'});
    document.body.appendChild(d);
    return d;
  }

  function sentence(p) {
    var who = p.self ? 'you' : p.address;
    if (p.action === 'leave') return 'Leave your ' + p.seat + ' seat on ' + p.target.label;
    return 'Seat ' + who + ' as ' + p.seat + ' on ' + p.target.label;
  }

  // What the directory says the address is (readingroom/address_kinds.py): person, machine, agent, department
  // machine, or "cannot tell" (no source, unknown, conflicting, or a source that failed).
  function kindText(k) {
    if (!k) return 'cannot tell';
    if (k.kind === 'checking') return 'checking… (asking your custodian)';
    var s = k.label || 'cannot tell';
    if (k.handle) s += ' · ' + k.handle;
    if (k.owner && k.owner.department) s += ' · owner ' + k.owner.department;
    if (k.machine) s += ' · ' + k.machine;
    if (k.status && k.status !== 'active' && s.indexOf('cannot tell') !== 0) s += ' · ' + k.status;
    return s;
  }

  // The confirm sheet for a STAGED plan. Nothing has been signed when it opens.
  function sheet(archive, p, onDone) {
    var d = dialog();
    d.textContent = '';
    var note = el('p', {class: 'note mono', id: 'seat-sheet-note'});
    var go = el('button', {type: 'button', class: 'btn', id: 'seat-confirm', text: 'Confirm and sign'});
    var cancel = el('button', {type: 'button', class: 'btn secondary', id: 'seat-cancel', text: 'Cancel'});
    var rows = [['what', sentence(p)],
                ['where', p.target.kind + ' · ' + p.target.path + ' · ch' + p.channel],
                ['address', p.address],
                ['kind', kindText(p.address_kind)],
                ['seat', p.seat + (p.seat === 'actant' ? ' (read and write)' : ' (read)')],
                ['signed by', p.signer + ' (you)'],
                ['chain call', p.call.module + '.' + p.call.function],
                ['plan digest', String(p.digest || '').slice(0, 16)]];
    var t = el('table', {class: 'kv'});
    rows.forEach(function (r) { t.appendChild(el('tr', {}, [el('th', {text: r[0]}), el('td', {class: 'mono', text: r[1]})])); });
    d.appendChild(el('div', {class: 'dialog-title', text: 'Check, then sign'}));
    d.appendChild(el('p', {class: 'note', text: 'This is a chain write signed with your key. Nothing has been signed yet.'}));
    d.appendChild(t);
    (p.notes || []).forEach(function (n) { d.appendChild(el('p', {class: 'note', text: n})); });
    if (p.key_note) d.appendChild(el('p', {class: 'note', id: 'seat-key-note', text: p.key_note}));
    if (p.available === false && p.why_unavailable) {
      d.appendChild(el('p', {class: 'note warn', id: 'seat-unavailable', text: p.why_unavailable}));
      go.disabled = true;            // e.g. the relay door: nothing can be signed from here
    }
    d.appendChild(note);
    d.appendChild(el('div', {class: 'dialog-actions'}, [cancel, go]));
    var finished = null, closed = false;
    // The custodian has not answered what this address is yet: the room asks in the background, so this sheet is
    // staged again in a moment (the plan's digest covers the kind, so a plan staged while 'checking' would be stale).
    if (p.address_kind && p.address_kind.kind === 'checking' && (p._tries || 0) < 40) {
      go.disabled = true;
      note.textContent = 'checking what this address is…';
      setTimeout(function () {
        if (closed || !d.open) return;
        post('/api/archives/' + enc(archive) + '/seats/' + enc(p.id) + '/discard').then(function () {
          return post('/api/archives/' + enc(archive) + '/seats/plan', p.body);
        }).then(function (r) {
          if (closed) {                  // cancelled while staging again: discard the plan just staged
            if (r.ok && r.j.id) post('/api/archives/' + enc(archive) + '/seats/' + enc(r.j.id) + '/discard');
            return;
          }
          if (!r.ok) {
            note.className = 'note mono danger'; note.textContent = r.j.error || ('HTTP ' + r.status);
            go.hidden = true; cancel.textContent = 'Close'; finished = {refused: true};
            return;
          }
          r.j._tries = (p._tries || 0) + 1;
          sheet(archive, r.j, onDone);
        }).catch(function (e) {          // the room did not answer: re-enable the sheet (the room re-checks on confirm)
          if (closed) return;
          note.className = 'note mono warn';
          note.textContent = 'could not check this address again (' + String(e) + '); the room re-checks it when you confirm';
          go.disabled = false;
        });
      }, 3000);
    }
    cancel.addEventListener('click', function () {
      closed = true;
      if (finished) { d.close(); if (onDone) onDone(finished); return; }
      post('/api/archives/' + enc(archive) + '/seats/' + enc(p.id) + '/discard').then(function () { d.close(); });
    });
    go.addEventListener('click', function () {
      go.disabled = true;
      note.className = 'note mono'; note.textContent = 'signing… approve it if your key asks';
      post('/api/archives/' + enc(archive) + '/seats/' + enc(p.id) + '/run', {digest: p.digest}).then(function (r) {
        if (r.ok) {
          note.className = 'note mono ' + (r.j.done ? 'ok' : 'warn');
          note.textContent = r.j.note || (r.j.done ? 'done' : 'sent, not confirmed yet');
          go.hidden = true; cancel.textContent = 'Close'; finished = r.j;
          return;
        }
        note.className = 'note mono danger';
        note.textContent = r.j.error || ('The room answered HTTP ' + r.status);
        go.hidden = true; cancel.textContent = 'Close';
      });
    });
    if (!d.open) d.showModal();
  }

  // stage(archive, body, where): body = {channel, action, seat, address}; `where` is an element to say a refusal in.
  function stage(archive, body, where, onDone) {
    if (where) { where.className = 'note mono'; where.textContent = 'checking…'; }
    return post('/api/archives/' + enc(archive) + '/seats/plan', body).then(function (r) {
      if (!r.ok) {
        if (where) { where.className = 'note mono danger'; where.textContent = r.j.error || ('HTTP ' + r.status); }
        return;
      }
      if (where) where.textContent = '';
      sheet(archive, r.j, onDone);
    });
  }

  // The "Seat someone…" form: paste an address or pick one of `people`, choose actant or listener, then stage.
  function someoneForm(archive, channel, people, where) {
    var id = 'seat-people-' + channel;
    var input = el('input', {placeholder: 'paste an address, or pick one', list: id, class: 'mono', size: '52'});
    var list = el('datalist', {id: id});
    (people || []).forEach(function (p) {
      list.appendChild(el('option', {value: p.address,
                                     text: (p.seats || []).map(function (s) { return s.seat + ' on ch' + s.channel; }).join(', ')}));
    });
    var seat = el('select', {}, [el('option', {value: 'listener', text: 'listener (read)'}),
                                 el('option', {value: 'actant', text: 'actant (read and write)'})]);
    var go = el('button', {type: 'button', class: 'btn secondary', text: 'Check…'});
    go.addEventListener('click', function () {
      stage(archive, {channel: channel, action: 'seat', seat: seat.value, address: input.value.trim()}, where);
    });
    return el('span', {class: 'seat-someone'}, [input, list, seat, go]);
  }

  // actions(archive, item, people): the buttons for one namespace or book row — `item` has channel, seat,
  // can_seat. Offered only where they can be staged: seating needs an actant seat above; leaving needs a seat here.
  function actions(archive, item, people) {
    var box = el('span', {class: 'seat-actions'});
    var where = el('span', {class: 'note mono'});
    if (item.channel == null) return box;
    if (item.can_seat && !item.seat) {
      var me = el('button', {type: 'button', class: 'btn secondary', text: 'Seat me here'});
      me.addEventListener('click', function () {
        stage(archive, {channel: item.channel, action: 'seat', seat: 'actant', address: 'me'}, where);
      });
      box.appendChild(me);
    }
    if (item.can_seat) {
      var some = el('button', {type: 'button', class: 'btn secondary', text: 'Seat someone…'});
      some.addEventListener('click', function () {
        some.replaceWith(someoneForm(archive, item.channel, people, where));
      });
      box.appendChild(some);
    }
    if (item.seat) {
      var leave = el('button', {type: 'button', class: 'btn secondary', text: 'Leave'});
      leave.addEventListener('click', function () {
        stage(archive, {channel: item.channel, action: 'leave', seat: item.seat}, where);
      });
      box.appendChild(leave);
    }
    box.appendChild(where);
    return box;
  }

  function seatChip(item) {
    if (item.seat) return el('span', {class: 'chip ' + (item.seat === 'actant' ? 'ok' : ''), text: item.seat});
    return el('span', {class: 'note', text: item.seat_known ? 'no seat' : 'seat not read'});
  }

  window.rrSeats = {stage: stage, actions: actions, seatChip: seatChip, sheet: sheet};
})();
