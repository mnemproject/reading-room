// invite_address.js — Invite someone (readingroom/address_invites.py).
// Every write carries the page-only token and is a sheet the person says yes to. A link is fetched only when asked for.
(function () {
  var A = (window.IA || {}).archive;
  if (!A) return;
  var root = '/api/archives/' + encodeURIComponent(A), base = root + '/invite-address';
  var me = '';
  var WORDS = { listener: 'can read', actant: 'can read and write' };
  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function clear(n) { while (n.firstChild) n.removeChild(n.firstChild); }
  function err(msg) { var p = $('ia-error'); p.textContent = msg || ''; p.hidden = !msg; }
  function call(url, body) {
    var o = body === undefined ? {} : { method: 'POST', body: JSON.stringify(body),
      headers: { 'Content-Type': 'application/json', 'X-Mnem-Confirm': window.IA.token || '' } };
    return fetch(url, o).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .catch(function () { return { ok: false, j: { error: 'The room did not answer. Check the list below before you try again.' } }; });
  }
  function button(text, fn, primary) {
    var b = el('button', primary ? 'btn primary' : 'btn', text); b.type = 'button';
    b.addEventListener('click', function () { b.disabled = true; err(''); fn(b); }); return b;
  }
  function when(iso) { var d = new Date(iso); return isNaN(d) ? String(iso || '') : d.toLocaleString(); }
  function long(text) { var p = el('span', 'mono', text); p.style.overflowWrap = 'anywhere'; return p; }
  function facts(rows) {
    var dl = el('dl', 'fields');
    rows.forEach(function (r) { dl.appendChild(el('dt', 'k', r[0])); var dd = el('dd'); dd.appendChild(typeof r[1] === 'string' ? el('span', null, r[1]) : r[1]); dl.appendChild(dd); });
    return dl;
  }
  function copy(text, label) {
    var b = button(label, function () {
      function said(t) { b.textContent = t; b.disabled = false; }
      if (!navigator.clipboard) { said('Select the text and copy it'); return; }
      navigator.clipboard.writeText(text).then(function () { said('Copied'); }, function () { said('Select the text and copy it'); });
    });
    return b;
  }

  function row(path) {
    var l = el('label', 'prof-field'), s = el('select'); l.appendChild(el('span', 'mono', path));
    [['', 'no access'], ['listener', WORDS.listener], ['actant', WORDS.actant]].forEach(function (o) {
      var x = el('option', null, o[1]); x.value = o[0]; s.appendChild(x);
    });
    s.className = 'ia-seat'; s.dataset.path = path; l.appendChild(s); return l;
  }
  function wanted() {
    var out = [];
    document.querySelectorAll('.ia-seat').forEach(function (s) { if (s.value) out.push({ path: s.dataset.path, seat: s.value }); });
    var other = $('ia-other').value.trim();
    if (other) out.push({ path: other, seat: $('ia-other-seat').value });
    return out;
  }

  $('ia-form').addEventListener('submit', function (ev) {
    ev.preventDefault(); err('');
    var box = $('ia-sheet'); clear(box);
    call(base + '/plan', { address: $('ia-address').value.trim(), namespaces: wanted(), days: $('ia-days').value, reason: $('ia-reason').value }).then(function (r) {
      clear(box);
      if (!r.ok) { err(r.j.error); can(); return; }
      var s = r.j;
      box.appendChild(el('h3', null, 'Check this, then send it'));
      var rows = [[s.for_yourself ? 'For yourself' : 'Invite', long(s.target)],
        [s.for_yourself ? 'You get' : 'They get', s.access.map(function (a) { return a.path + ' (' + WORDS[a.seat] + ')'; }).join(', ')]];
      if (s.reason) rows.push(['Your reason', s.reason + ' (your custodian reads this, and so can anyone who reads the requests)']);
      if (!s.for_yourself) rows.push(['Link works until', when(s.params.expires_at)], ['Asked by', 'you, ' + s.short]);
      box.appendChild(facts(rows.concat([['Then', s.effect]])));
      box.appendChild(button('Send to my custodian', function (b) {
        call(base + '/confirm', { digest: s.digest }).then(function (x) {
          if (!x.ok) { b.disabled = false; err(x.j.error); can(); load(); return; }
          clear(box); box.appendChild(el('p', 'note', 'Sent. Your custodian decides next.')); $('ia-form').reset(); load();
        });
      }, true));
    });
  });
  $('ia-me').addEventListener('click', function () { $('ia-address').value = me; clear($('ia-sheet')); });
  // a sheet shows what was typed when it was made: change anything and it goes
  $('ia-form').addEventListener('input', function () { clear($('ia-sheet')); });

  function stop(t) { return /[.!?]$/.test(t) ? t : t + '.'; }
  function list_(rows) { return rows.map(function (n) { return n.path + (n.seat ? ' (' + (WORDS[n.seat] || n.seat) + ')' : ''); }).join(', '); }
  // some of it was given: never "could not be done"
  function part(i, who) {
    function of(k) { return list_(i.given.filter(function (n) { return k.indexOf(n.outcome) >= 0; })); }
    var has = of(['granted', 'already']), nokey = of(['seated_no_key']), not = of(['failed']);
    return 'Approved, but not all of it could be done. ' + [has && who + ': ' + has + '.', nokey && 'Let in, but the key was not sent: ' + nokey + '. Ask for that key.',
      not && 'Not given: ' + not + '.'].filter(Boolean).join(' ') + (not ? ' Ask again, or ask your custodian.' : '');
  }
  function state(i) {
    var who = i.for_yourself ? 'You have' : 'It has';
    if (i.outcome === 'seated') return 'Approved. ' + (i.for_yourself ? '' : 'This address was already in the archive, so there is no link. ') + who + ': ' + list_(i.given) + '.';
    if (i.outcome === 'already') return 'Nothing to change. ' + who + ' this already: ' + list_(i.given) + '.';
    if (i.joined) return 'Joined. ' + (i.has || '');
    if (i.taken_back) return 'You asked to take this back. Nobody can join through it while your custodian has that.';
    if (i.link_arrived && new Date(i.expires_at) <= new Date()) return 'The link has ended.';
    if (i.link_arrived) return 'Approved. The link works until ' + when(i.expires_at) + '.';
    if (i.status === 'rejected' || i.status === 'closed') return 'Not approved' + (i.reason ? ': ' + stop(i.reason) : '.');
    if (i.outcome === 'failed' && i.given.length) return part(i, who);
    if (i.status === 'failed') return 'Approved, but it could not be done' + (i.reason ? ': ' + stop(i.reason) : '. Ask again.');
    if (i.status === 'unknown') return 'What your custodian answered could not be read just now.';
    if (i.too_old) return 'Nobody answered within 24 hours, so this ask has ended. Ask again.';
    if (i.status === 'done') return 'Approved. The link has not reached this room yet.';
    return 'Waiting for your custodian.';
  }
  function ask(i) {
    var li = el('div', 'card'), box = el('div'); li.style.margin = '16px 0';
    li.appendChild(long(i.address)); li.appendChild(el('p', null, state(i)));
    var live = i.link_arrived && !i.joined && !i.taken_back && new Date(i.expires_at) > new Date();
    if (live) {
      var row_ = el('div', 'btn-row'); li.appendChild(row_);
      row_.appendChild(button('Show the link', function (b) {
        call(base + '/' + encodeURIComponent(i.uuid) + '/link', {}).then(function (x) {
          b.disabled = false; if (!x.ok) { err(x.j.error); return; }
          clear(box); box.appendChild(el('p', 'note', 'Send it to the person who gave you this address.')); box.appendChild(long(x.j.link));
          var r = el('div', 'btn-row'); r.appendChild(copy(x.j.link, 'Copy link')); r.appendChild(copy(x.j.message, 'Copy with a message')); box.appendChild(r);
        });
      }, true));
      row_.appendChild(button('Take it back', function (b) {
        call(root + '/machines/cancel/plan', { invite_id: i.invite_id }).then(function (x) {
          b.disabled = false; if (!x.ok) { err(x.j.error); return; }
          clear(box); box.appendChild(el('p', null, 'Take back the invite for ' + i.short + '? While your custodian has this, nobody can join through it.'));
          box.appendChild(button('Yes, take it back', function (y) {
            call(root + '/machines/cancel/confirm', { digest: x.j.digest }).then(function (z) {
              if (!z.ok) { y.disabled = false; err(z.j.error); return; }
              load();
            });
          }, true));
        });
      }));
    }
    li.appendChild(box); return li;
  }
  // the form is shown only on the archive's own yes: looked up when the page opens, and again after a refusal
  var asked = 0;
  function can() {
    var n = ++asked;
    call(base + '/can').then(function (r) {
      if (n !== asked) return;                          // a later question is on its way: its answer counts
      var yes = r.ok && r.j.can === 'yes', p = $('ia-can');
      $('ia-form').hidden = !yes; p.hidden = yes;
      if (!yes) p.textContent = (r.ok && r.j.says || 'This room could not find out whether this archive can do this.') + ' So nothing can be asked for here now.';
    });
  }
  function load() {
    call(base).then(function (r) {
      var list = $('ia-asks'); clear(list);
      if (!r.ok) { err(r.j.error); list.appendChild(el('p', 'note', 'What you asked for could not be read.')); return; }
      me = r.j.address || '';
      var ns = $('ia-ns');
      if (!ns.firstChild) r.j.namespaces.forEach(function (p) { ns.appendChild(row(p)); });
      $('ia-note').textContent = r.j.note || ''; $('ia-note').hidden = !r.j.note;
      if (!r.j.asks.length) list.appendChild(el('p', 'note', 'You have asked for nothing yet.'));
      r.j.asks.forEach(function (i) { list.appendChild(ask(i)); });
    });
  }
  can(); load();
})();
