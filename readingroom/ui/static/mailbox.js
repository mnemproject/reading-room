// mailbox.js — the operator's incoming correspondence, read off their principal book. The list is every
// envelope with its read state; the reading pane opens one with the key the join minted. The root of the
// principal book is the change signal: the page polls it and the banner says when it moved.
(function () {
  var A = window.MAILBOX.archive;
  var $ = function (id) { return document.getElementById(id); };
  var base = '/api/archives/' + encodeURIComponent(A) + '/mailbox';
  var actionsBase = base + '/actions';
  var reqBase = '/api/archives/' + encodeURIComponent(A) + '/requests';
  var current = null, inbox = null;
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function api(path, opts) {
    return fetch(path, opts).then(function (r) { return r.text().then(function (t) { var j; try { j = JSON.parse(t); } catch (e) { j = { error: t }; } return { ok: r.ok, j: j, status: r.status }; }); })
      .catch(function (e) { return { ok: false, j: { error: String(e && e.message || e) }, status: 0 }; });
  }
  function post(path, fields) { var fd = new FormData(); Object.keys(fields || {}).forEach(function (k) { fd.append(k, fields[k]); }); return api(path, { method: 'POST', body: fd }); }
  function fmtTime(s) { if (!s) return ''; var d = new Date(s); return isNaN(d) ? String(s) : d.toLocaleString(); }
  function field(k, v, node) {
    var f = el('div', 'field'); f.appendChild(el('span', 'k', k));
    var vv = el('span', 'v mono left wrap'); if (node) vv.appendChild(node); else vv.textContent = v == null || v === '' ? '—' : String(v);
    f.appendChild(vv); f.appendChild(el('span')); return f;
  }
  var LANE = { response: 'reply', relay: 'routed request', discovery: 'what you may join', email: 'email', unknown: 'leaf', unreadable: 'unreadable' };

  // machines waiting to be admitted (the custodian's signed answer): shown only when something is waiting
  fetch('/api/archives/' + encodeURIComponent(A) + '/machines/waiting').then(function (r) { return r.ok ? r.json() : null; }).then(function (o) {
    if (!o || o.state !== 'answered' || !o.count) return;
    $('mb-waiting-link').textContent = o.count + (o.count === 1 ? ' machine is' : ' machines are') + ' waiting to be admitted';
    $('mb-waiting').hidden = false;
  }).catch(function () {});

  function renderList() {
    var ul = $('mail-items'); ul.textContent = '';
    var items = inbox.items || [];
    $('mail-count').textContent = inbox.unread + ' unread · ' + inbox.count;
    $('mail-empty').hidden = !!items.length;
    items.forEach(function (it) {
      var li = el('li', 'mail-item' + (it.read ? '' : ' unread') + (current && current.kuri === it.kuri ? ' on' : ''));
      var top = el('div', 'mail-item-top');
      top.appendChild(el('span', 'chip ' + (it.kind === 'response' ? 'ok' : it.kind === 'email' ? '' : it.kind === 'discovery' ? 'pending' : 'warn'), LANE[it.kind] || it.lane));
      if (it.status) top.appendChild(el('span', 'chip', it.status));
      top.appendChild(el('span', 'mail-when mono', fmtTime(it.at)));
      li.appendChild(top);
      li.appendChild(el('div', 'mail-title', it.title || it.uuid));
      if (it.preview) li.appendChild(el('div', 'mail-preview', it.preview));
      // the loading mark rides on the ITEM, not on the <li>: open() re-renders the list before it
      // reads the envelope, so a class put on the clicked element would be thrown away immediately.
      if (it.loading) { li.classList.add('is-busy'); li.setAttribute('aria-busy', 'true'); }
      li.tabIndex = 0;
      li.addEventListener('click', function () { open(it); });
      li.addEventListener('keydown', function (ev) { if (ev.key === 'Enter') open(it); });
      ul.appendChild(li);
    });
  }
  function renderHead() {
    var sub = $('mail-sub'); sub.textContent = '';
    var pb = inbox.principal || {};
    sub.appendChild(document.createTextNode('principal book '));
    sub.appendChild(el('span', 'mono', (pb.book || '').slice(0, 8) + '…'));
    if (pb.channel != null) { sub.appendChild(document.createTextNode(' · channel ')); sub.appendChild(window.chainText.channel(pb.channel, String(pb.channel))); }
    sub.appendChild(document.createTextNode(' · root '));
    if (inbox.root) sub.appendChild(window.chainText.kuri(inbox.root)); else sub.appendChild(document.createTextNode(inbox.head_error || 'unavailable'));
    $('mail-banner').hidden = !inbox.changed;
  }
  function load(force) {
    return api(base + (force ? '?force=1' : '')).then(function (r) {
      if (!r.ok) { $('mail-read').textContent = ''; $('mail-read').appendChild(el('p', 'empty danger', r.j.error || 'mailbox unavailable')); return; }
      inbox = r.j; renderHead(); renderList();
    });
  }
  function open(it) {
    current = it; it.loading = true; renderList();
    var pane = $('mail-read'); pane.textContent = '';
    var opening = el('p', 'faint mono'); opening.appendChild(window.busy.node('opening the envelope — unsealing with your key…'));
    pane.appendChild(opening);
    api(base + '/item?lane=' + encodeURIComponent(it.lane) + '&kuri=' + encodeURIComponent(it.kuri) + '&path=' + encodeURIComponent(it.path)).then(function (r) {
      it.loading = false; renderList();          // the row stops spinning whether it opened or refused
      pane.textContent = '';
      if (!r.ok) { pane.appendChild(el('p', 'empty danger', r.j.error || 'could not open')); return; }
      var m = r.j, p = m.payload || {}, meta = m.meta || {};
      var head = el('header', 'mail-read-head');
      head.appendChild(el('div', 'eyebrow', LANE[m.kind] || m.lane));
      head.appendChild(el('h2', '', it.title || m.uuid));
      pane.appendChild(head);
      var facts = el('div', 'fields');
      if (m.request_uuid) facts.appendChild(field('in reply to request', m.request_uuid));
      Object.keys(meta).forEach(function (k) { if (meta[k] != null && typeof meta[k] !== 'object') facts.appendChild(field(k.replace(/_/g, ' '), typeof meta[k] === 'string' && /\d{4}-\d{2}-\d{2}T/.test(meta[k]) ? fmtTime(meta[k]) : meta[k])); });
      if (p.status) facts.appendChild(field('outcome', p.status));
      facts.appendChild(field('envelope', null, window.chainText.kuri(m.kuri)));
      facts.appendChild(field('path', m.path));
      pane.appendChild(facts);
      if (m.error) pane.appendChild(el('p', 'note danger mono', m.error));
      if (m.kind === 'response') { pane.appendChild(el('div', 'eyebrow', 'the custodian wrote')); pane.appendChild(el('pre', 'mail-body', p.response || '')); }
      else if (m.kind === 'email') { pane.appendChild(el('div', 'eyebrow', 'message')); pane.appendChild(el('pre', 'mail-body', m.text || (m.html ? '(html body — text version unavailable)' : ''))); }
      else if (m.kind === 'discovery') {
        pane.appendChild(el('div', 'eyebrow', 'shared with you · ' + (p.scope || '')));
        var t = el('table'), tb = el('tbody'); t.appendChild(tb);
        (p.shared || []).forEach(function (s) {
          var tr = el('tr');
          // a share entry the custodian wrote is data: a null or a bare string threw out of Object.keys
          // and aborted the pane mid-render, so the envelope never got marked read and said nothing
          if (!s || typeof s !== 'object') { tr.appendChild(el('td', 'mono faint', String(s))); tb.appendChild(tr); return; }
          Object.keys(s).forEach(function (k) { var td = el('td', 'mono'); td.appendChild(el('span', 'faint', k + ' ')); td.appendChild(document.createTextNode(String(s[k]))); tr.appendChild(td); }); tb.appendChild(tr);
        });
        var wrap = el('div', 'sheet-table'); wrap.appendChild(t); pane.appendChild(wrap);
      } else if (m.kind === 'relay') { pane.appendChild(el('div', 'eyebrow', 'the request')); pane.appendChild(window.chainText.jsonNode(p)); }
      renderActions(pane, it);
      pane.appendChild(el('div', 'eyebrow', 'envelope JSON')); var raw = window.chainText.jsonNode(m); raw.style.maxHeight = '260px'; pane.appendChild(raw);
      if (!it.read) post(base + '/read', { uuids: it.uuid, lane: it.lane }).then(function () { it.read = true; inbox.unread = Math.max(0, inbox.unread - 1); renderList(); $('mail-count').textContent = inbox.unread + ' unread · ' + inbox.count; });
    });
  }
  // ---------------------------------------------------------------- actions
  // An envelope is not just something to read: a curated share carries the coordinates for the ask it
  // invites, and making the operator copy them to the home page by hand is where a guessed uuid comes
  // from. Which kind answers which intent, and what params it accepts, are decided SERVER-SIDE from the
  // closed request vocabulary (`/mailbox/actions`) — the page renders what it is offered and never
  // invents a kind.
  function renderActions(pane, it) {
    var box = el('div', 'mail-actions');
    box.appendChild(el('div', 'eyebrow', 'what you can do'));
    var body = el('div', 'mail-actions-body');
    var reading = el('p', 'note'); reading.appendChild(window.busy.node('reading the coordinates…'));
    body.appendChild(reading);
    box.appendChild(body); pane.appendChild(box);
    api(actionsBase + '?lane=' + encodeURIComponent(it.lane) + '&kuri=' + encodeURIComponent(it.kuri) +
        '&path=' + encodeURIComponent(it.path || '')).then(function (r) {
      body.textContent = '';
      if (!r.ok) { body.appendChild(el('p', 'note danger mono', r.j.error || 'could not read this envelope')); return; }
      var acts = r.j.actions || [];
      if (!acts.length) {
        body.appendChild(el('p', 'note', 'Nothing to file from this one — it is a message to read.'));
        return;
      }
      acts.forEach(function (a) { body.appendChild(actionRow(a, r.j)); });
    });
  }

  var _vocab = null;
  function vocabulary() {
    // memoise only an ANSWER: caching a failed fetch would leave every later envelope's role select
    // empty for the rest of the session with nothing said — the next envelope simply asks again
    if (!_vocab) _vocab = api('/api/requests/vocabulary').then(function (r) {
      if (!r.ok || !r.j.roles) { _vocab = null; return {}; }
      return r.j;
    }).catch(function () { _vocab = null; return {}; });
    return _vocab;
  }

  function actionRow(a, ctx) {
    var row = el('div', 'mail-action');
    var head = el('div', 'mail-action-head');
    var go = el('button', 'primary', a.label); go.type = 'button';
    head.appendChild(go);
    head.appendChild(el('span', 'chip', a.kind));
    // WHERE it lands, not just what it is. The console acts on one set of kinds; the rest are answered
    // by the custodian's own loop. An operator who files a grant_read and then watches the console
    // queue is waiting on the wrong thing.
    if (a.route) head.appendChild(el('span', 'chip route-' + a.route.replace(/\s+/g, '-'), a.route));
    if (a.target) head.appendChild(el('span', 'mono faint', a.target.length > 30 ? a.target.slice(0, 27) + '…' : a.target));
    row.appendChild(head);
    if (a.note) row.appendChild(el('p', 'note', a.note));
    if (a.route_note) row.appendChild(el('p', 'note faint', a.route_note));

    // the fields this KIND genuinely needs — never a half-filled governance ask
    var form = el('div', 'mail-action-form'), inputs = {};
    (a.needs || []).forEach(function (need) {
      var lab = el('label', 'mail-need');
      lab.appendChild(el('span', 'k', need.label + (need.optional ? '' : ' *')));
      var input;
      if (need.kind === 'book' || need.kind === 'choice') {
        input = el('select');
        if (need.optional) { var blank = el('option', '', '—'); blank.value = ''; input.appendChild(blank); }
        (need.options || []).forEach(function (o) {
          var opt = el('option', '', o.label || o.uuid || String(o.value || ''));
          opt.value = o.value != null ? o.value : (o.uuid || '');
          input.appendChild(opt);
        });
        if (!(need.options || []).length) {
          input.appendChild(el('option', '', 'you hold no other book to subscribe'));
          input.disabled = true;
        }
      } else if (need.kind === 'text') {
        input = el('textarea'); input.rows = 3;
      } else if (need.kind === 'role') {
        // the role vocabulary is CLOSED (content.whoami.WHOAMI_ROLES) and the validator refuses anything
        // outside it — the old free-text hint even suggested "contributor", which is not in the set. The
        // choices come from the server so this select can never drift from what build_request accepts.
        input = el('select');
        var none = el('option', '', 'role — let the custodian decide'); none.value = ''; input.appendChild(none);
        vocabulary().then(function (v) {
          (v.roles || []).forEach(function (role) {
            var o = el('option', '', role); o.value = role; input.appendChild(o);
          });
        });
      } else {
        input = el('input');
      }
      inputs[need.name] = { el: input, need: need };
      lab.appendChild(input); form.appendChild(lab);
    });
    if ((a.needs || []).length) row.appendChild(form);
    var note = el('p', 'note mono'); row.appendChild(note);

    go.addEventListener('click', function () {
      var params = Object.assign({}, a.params || {}), body = null, missing = [];
      Object.keys(inputs).forEach(function (name) {
        var v = String(inputs[name].el.value || '').trim();
        if (!v) { if (!inputs[name].need.optional) missing.push(inputs[name].need.label); return; }
        if (name === 'body') body = v; else params[name] = v;
      });
      if (missing.length) { note.className = 'note mono danger'; note.textContent = 'still needed: ' + missing.join(', '); return; }
      if (body !== null) params.body = body;
      // filing from here is the same push-and-anchor as the home page's form, so it wears the same
      // loader rather than its own hand-rolled disable
      window.busy.wrap(go, post(reqBase, { kind: a.kind, target: a.target || '',
                      params: Object.keys(params).length ? JSON.stringify(params) : '',
                      in_reply_to: a.in_reply_to || '' }),
                       { label: 'filing…', note: note }).then(function (r) {
        if (!r.ok) { note.className = 'note mono danger'; note.textContent = r.j.error || ('refused: ' + r.status); return; }
        note.className = 'note mono ok';
        note.textContent = 'filed ' + String(r.j.uuid || '').slice(0, 8) +
                           ' — ' + (a.route_note || 'your custodian decides') + '; their answer arrives here';
        window.dispatchEvent(new Event('rr-filed'));   // the anchor is scheduled; the foot bar has it
      });
    });
    return row;
  }

  // a forced check is a chain read plus a walk of three lanes, each leaf unsealed — seconds, and the
  // operator pressed the button precisely because they are waiting for something
  $('mail-check').addEventListener('click', function () {
    window.busy.wrap($('mail-check'), load(true), { label: 'checking…' });
  });
  $('mail-ack').addEventListener('click', function () {
    window.busy.wrap($('mail-ack'), post(base + '/seen', {}), { label: 'noting…' })
      .then(function () { $('mail-banner').hidden = true; if (inbox) inbox.changed = false; });
  });
  load(false);
  // a hidden tab polls nothing: each poll is a chain read plus a lane walk, and a background tab
  // paying for that forever is a cost with no reader
  setInterval(function () { if (!document.hidden) load(false); }, 30000);
  document.addEventListener('visibilitychange', function () { if (!document.hidden) load(false); });
})();
