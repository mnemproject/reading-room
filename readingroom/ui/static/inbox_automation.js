// inbox_automation.js — every agent's processor (its name, cadence, wallets, last run, the person's settings), the
// blocked list, the room's own run, the prompts to paste into Claude, and what waits.
(function () {
  var $ = function (id) { return document.getElementById(id); };
  var base = '/api/inbox-automation';
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function api(path, opts) {
    return fetch(path, opts).then(function (r) { return r.text().then(function (t) { var j; try { j = JSON.parse(t); } catch (e) { j = { error: t }; } return { ok: r.ok, j: j }; }); })
      .catch(function (e) { return { ok: false, j: { error: String(e && e.message || e) } }; });
  }
  function post(path, fields) { var fd = new FormData(); Object.keys(fields || {}).forEach(function (k) { fd.append(k, fields[k]); }); return api(path, { method: 'POST', body: fd }); }
  function when(s) { if (!s) return '—'; var d = new Date(s); return isNaN(d) ? String(s) : d.toLocaleString(); }
  function say(t) { $('ia-say').textContent = t || ''; }
  function fact(k, v) {
    var f = el('div', 'field'); f.appendChild(el('span', 'k', k));
    f.appendChild(el('span', 'v mono left wrap', v == null || v === '' ? '—' : String(v))); f.appendChild(el('span')); return f;
  }

  function hdr(ident) { return { 'X-Room-Identity': ident }; }
  function walletName(s, addr) {
    var hit = (s.processors || []).filter(function (p) { return p.address === addr; })[0];
    return hit ? (hit.name || hit.identity) : addr;
  }

  // THE PERSON'S settings for one processor: the target card for its principal book is shown first, and the write
  // carries its fingerprint (the room refuses it otherwise). The change is STAGED there for the person to push.
  function personSave(p, fields, out) {
    out.textContent = 'reading the target…';
    api('/api/archives/' + encodeURIComponent(p.archive) + '/mailbox', { headers: hdr(p.identity) }).then(function (m) {
      var book = m.ok && m.j.principal && m.j.principal.book;
      if (!book) { out.textContent = (m.j && m.j.error) || 'no principal book known for this agent'; return; }
      var base = '/api/archives/' + encodeURIComponent(p.archive) + '/books/' + encodeURIComponent(book);
      api(base + '/target-card', { headers: hdr(p.identity) }).then(function (c) {
        if (!c.ok) { out.textContent = c.j.error || 'no target card'; return; }
        if (!window.confirm((c.j.markdown || '') + '\n\nStage this change to ' + (p.name || p.identity) + "'s processor?")) { out.textContent = ''; return; }
        var fd = new FormData(); Object.keys(fields).forEach(function (k) { fd.append(k, fields[k]); });
        var h = hdr(p.identity); h['X-Mnem-Target'] = c.j.fingerprint;
        api(base + '/inbox-processor/settings', { method: 'POST', body: fd, headers: h }).then(function (r) {
          if (!r.ok) { out.textContent = r.j.error || 'not saved'; return; }
          out.textContent = r.j.changed ? 'staged — review and push it in ' + (r.j.staged && r.j.staged.review || 'the review sheet') : 'nothing changed';
          load();
        });
      });
    });
  }

  function wallets(s, p, field) {
    var box = el('span', 'ia-row');
    (s.processors || []).forEach(function (o) {
      if (o.error || o.archive !== p.archive || o.identity === p.identity) return;
      var l = el('label', 'ia-row'), c = el('input'); c.type = 'checkbox'; c.value = o.address; c.dataset.field = field;
      c.checked = (p[field] || []).indexOf(o.address) >= 0;
      l.appendChild(c); l.appendChild(el('span', '', o.name || o.identity)); box.appendChild(l);
    });
    if (!box.childNodes.length) box.appendChild(el('span', 'faint', 'no other agent in this archive'));
    return box;
  }

  function procCard(s, p) {
    var d = el('div', 'ia-proc');
    if (p.error) { d.appendChild(el('div', 'mono', p.archive + ' · ' + p.identity + ' — ' + p.error)); return d; }
    d.appendChild(el('div', '', (p.name ? p.name : '(unnamed: its agent names it)') + ' — ' + p.archive + ' · ' + p.identity));
    d.appendChild(el('div', 'mono faint', p.address || ''));
    d.appendChild(el('div', 'mono', (p.enabled ? 'on, every ' + p.every_hours + ' h' : 'off') + ' · push ' + (p.push ? 'on' : 'off') +
      ' · last run ' + (p.last_run ? when(p.last_run.at) : '—') + (p.enabled ? ' · next ' + when(p.next_run_at) : '')));
    d.appendChild(el('div', 'mono', 'scans: ' + ((p.scanning || []).map(function (w) {
      return walletName(s, w.address) + (w.consent ? (w.may_act ? ' (may act)' : ' (read and route)') : ' (not consenting)');
    }).join(', ') || 'only its own inbox')));
    if (p.staged) d.appendChild(el('div', 'mono faint', 'record staged ' + when(p.staged.at) + ' in its principal book — push it from the review sheet'));
    var f = el('div', 'ia-row'), en = el('input'), pu = el('input'), ev = el('input');
    en.type = 'checkbox'; en.checked = !!p.enabled; pu.type = 'checkbox'; pu.checked = !!p.push;
    ev.type = 'number'; ev.min = 1; ev.max = 24; ev.value = p.every_hours || 2;
    var l1 = el('label', 'ia-row'); l1.appendChild(en); l1.appendChild(el('span', '', 'on')); f.appendChild(l1);
    var l2 = el('label', 'ia-row mono'); l2.appendChild(el('span', '', 'every')); l2.appendChild(ev); l2.appendChild(el('span', '', 'h')); f.appendChild(l2);
    var l3 = el('label', 'ia-row'); l3.appendChild(pu); l3.appendChild(el('span', '', 'pushes work for requests routed to it')); f.appendChild(l3);
    d.appendChild(f);
    var sb = el('div', 'ia-row'); sb.appendChild(el('span', 'eyebrow', 'scanned by')); var sbw = wallets(s, p, 'scanned_by'); sb.appendChild(sbw); d.appendChild(sb);
    var ma = el('div', 'ia-row'); ma.appendChild(el('span', 'eyebrow', 'may act for it')); var maw = wallets(s, p, 'may_act_for'); ma.appendChild(maw); d.appendChild(ma);
    var bar = el('div', 'ia-row'), save = el('button', '', 'Stage these settings'), out = el('span', 'mono note');
    save.type = 'button';
    save.addEventListener('click', function () {
      var pick = function (w, field) { return Array.prototype.filter.call(w.querySelectorAll('input[data-field="' + field + '"]'), function (c) { return c.checked; }).map(function (c) { return c.value; }).join(','); };
      personSave(p, { enabled: en.checked ? '1' : '0', push: pu.checked ? '1' : '0', every_hours: ev.value,
                      scanned_by: pick(sbw, 'scanned_by'), may_act_for: pick(maw, 'may_act_for') }, out);
    });
    var cp = el('button', '', 'Copy its prompt'); cp.type = 'button';
    cp.addEventListener('click', function () {
      api('/api/archives/' + encodeURIComponent(p.archive) + '/inbox-processor', { headers: hdr(p.identity) }).then(function (r) {
        if (!r.ok) { out.textContent = r.j.error || 'unavailable'; return; }
        $('ia-prompt').textContent = r.j.prompt || '';
        copy();
      });
    });
    bar.appendChild(save); bar.appendChild(cp); bar.appendChild(out); d.appendChild(bar);
    return d;
  }

  function render(s) {
    $('ia-blocked').value = (s.blocked || []).join('\n');
    $('ia-prompt').textContent = s.prompt || '';
    var facts = $('ia-facts'); facts.textContent = '';
    var on = (s.processors || []).filter(function (p) { return p.enabled; }).length;
    facts.appendChild(fact('processors', (s.processors || []).length + ' · ' + on + ' on'));
    facts.appendChild(fact('last run', s.last_run_at ? when(s.last_run_at) + (s.last_run ? ' · ' + s.last_run.effects + ' applied' + (s.last_run.errors ? ' · ' + s.last_run.errors + ' inbox(es) failed' : '') : '') : '—'));
    facts.appendChild(fact('next run', s.next_run_at ? when(s.next_run_at) : '—'));
    if (s.migration) facts.appendChild(fact('migrated', when(s.migration.at) + ' from one room-wide schedule · ' + ((s.migration.staged || []).length) + ' record(s) staged, none pushed'));
    var box = $('ia-procs'); box.textContent = '';
    (s.processors || []).forEach(function (p) { box.appendChild(procCard(s, p)); });
    if (!(s.processors || []).length) box.appendChild(el('div', 'faint', 'This room holds no identity yet.'));
    var ul = $('ia-inboxes'); ul.textContent = '';
    (s.inboxes || []).forEach(function (b) {
      var li = el('li'); li.appendChild(el('span', '', b.archive + ' · ' + b.identity)); li.appendChild(el('span', 'faint', '  ' + (b.address || ''))); ul.appendChild(li);
    });
    if (!(s.inboxes || []).length) ul.appendChild(el('li', 'faint', 'This room holds no identity yet.'));
  }

  function loadTasks() {
    $('ia-tasks-note').textContent = 'reading every inbox…';
    api(base + '/tasks').then(function (r) {
      var ul = $('ia-tasks'); ul.textContent = '';
      if (!r.ok) { $('ia-tasks-note').textContent = r.j.error || 'unavailable'; return; }
      var t = r.j, extra = [];
      if (t.blocked) extra.push(t.blocked + ' from blocked senders left in your inbox');
      if (t.not_main) extra.push('requests and email of ' + t.not_main + ' inbox(es) left to your main machine');
      if (t.quarantined) extra.push(t.quarantined + ' quarantined');
      if (t.unreadable) extra.push(t.unreadable + ' envelope(s) would not open');
      var failed = (t.inboxes || []).filter(function (b) { return b.error; });
      if (failed.length) extra.push(failed.length + ' inbox(es) unreadable: ' + failed.map(function (b) { return b.archive + ' · ' + b.identity + ' — ' + b.error; }).join('; '));
      $('ia-tasks-note').textContent = (t.count ? t.count + ' task(s).' : 'Nothing waiting.') + (extra.length ? ' ' + extra.join(' · ') + '.' : '');
      (t.tasks || []).forEach(function (k) {
        var li = el('li');
        li.appendChild(el('div', 'mono faint', k.archive + ' · ' + k.identity + (k.routed ? ' · routed here by ' + k.routed.length + ' processor(s)' : '') + ' · ' + (k.kind === 'relay' ? 'routed ' + (k.request_kind || 'request') : k.kind === 'machine' ? 'message' : 'email') + ' · from ' + (k.kind === 'machine' ? k.from_machine : k.from || '?') + (k.kind === 'email' ? ' (not verified)' : '') + ' · ' + when(k.at) + (k.may_push ? '' : ' · staged for you')));
        li.appendChild(el('div', '', k.subject || '(no subject)'));
        if (k.previous) li.appendChild(el('div', 'mono faint', 'last run: ' + k.previous.outcome + (k.previous.note ? ' — ' + k.previous.note : '')));
        ul.appendChild(li);
      });
    });
  }

  function load() { return api(base).then(function (r) { if (r.ok) render(r.j); else say(r.j.error || 'unavailable'); }); }

  $('ia-form').addEventListener('submit', function (ev) {
    ev.preventDefault(); say('saving…');
    post(base, { blocked: $('ia-blocked').value })
      .then(function (r) { if (r.ok) { render(r.j); say('saved'); loadTasks(); } else say(r.j.error || 'not saved'); });
  });
  $('ia-run').addEventListener('click', function () {
    say('the room is reading every inbox…');
    post(base + '/run', {}).then(function (r) {
      if (!r.ok) { say(r.j.error || 'run failed'); return; }
      say(r.j.busy ? 'a run is already going' : 'applied ' + r.j.effects + ' item(s)' + (r.j.errors ? ', ' + r.j.errors + ' inbox(es) failed' : ''));
      load(); loadTasks();
    });
  });
  function copy() {
    var text = $('ia-prompt').textContent;
    var done = function () { $('ia-copied').textContent = 'copied'; setTimeout(function () { $('ia-copied').textContent = ''; }, 2000); };
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(done, function () { select(); });
    else select();
    function select() { var r = document.createRange(); r.selectNodeContents($('ia-prompt')); var s = window.getSelection(); s.removeAllRanges(); s.addRange(r); $('ia-copied').textContent = 'selected — press ⌘C'; }
  }
  $('ia-copy').addEventListener('click', copy);

  load().then(loadTasks);
})();
