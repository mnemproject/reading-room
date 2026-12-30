// profile.js — two records, two authorities. The whoami is the custodian's (read-only); the principal is the
// operator's, and only the fields its proof does not bind are offered for editing. A save stages the record
// through the principal book's own pipeline; the operator's key stores it on the review page.
(function () {
  var A = window.PROFILE.archive;
  var $ = function (id) { return document.getElementById(id); };
  var base = '/api/archives/' + encodeURIComponent(A) + '/profile';
  function parse(r) { return r.text().then(function (t) { var j; try { j = JSON.parse(t); } catch (e) { j = { error: t || ('HTTP ' + r.status) }; } return { ok: r.ok, j: j, status: r.status }; }); }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function say(msg, cls) { var n = $('profile-note'); n.className = 'note mono' + (cls ? ' ' + cls : ''); n.textContent = msg || ''; }
  function row(dl, k, v, node) {
    var dt = el('dt', 'k', k), dd = el('dd', 'mono');
    if (node) dd.appendChild(node); else dd.textContent = v == null || v === '' ? '—' : String(v);
    dl.appendChild(dt); dl.appendChild(dd);
  }
  var current = null;   // the profile as read — the save sends only what differs

  function render(p) {
    current = p;
    $('prof-sub').textContent = '';
    if (p.address) { $('prof-sub').appendChild(document.createTextNode('you are ')); $('prof-sub').appendChild(window.chainText.address(p.address, true)); }
    // ---- whoami
    var w = p.whoami || {}, dl = $('prof-whoami'); dl.textContent = '';
    var src = $('prof-whoami-source'); src.textContent = p.whoami_source ? (p.whoami_source === 'live' ? 'live from your principal book' : 'vault copy') : 'not available';
    src.className = 'chip ' + (p.whoami_source === 'live' ? 'ok' : p.whoami_source ? 'warn' : 'danger');
    row(dl, 'operator address', null, w.operator_address ? window.chainText.address(w.operator_address, true) : null);
    row(dl, 'principal book', null, (function () { var s = el('span'); var pb = w.principal_book || p.principal_book || {}; s.appendChild(document.createTextNode((pb.uuid || pb.book || '—') + ' · ')); if (pb.channel != null) s.appendChild(window.chainText.channel(pb.channel)); return s; })());
    row(dl, 'custodian', null, (w.custodian && w.custodian.address) ? window.chainText.address(w.custodian.address, true) : null);
    if (w.custodian && w.custodian.request_book) row(dl, 'request book', w.custodian.request_book + ' · ch ' + w.custodian.request_channel);
    if (w.deployment) { row(dl, 'deployment', w.deployment.name); row(dl, 'content index', w.deployment.content_index); row(dl, 'genesis', w.deployment.genesis); }
    row(dl, 'enc public key', w.enc_public_hex || p.enc_public);
    row(dl, 'whoami version', w.ytype_version);
    row(dl, 'updated', w.updated_at);
    if (p.whoami_root) row(dl, 'read at root', null, window.chainText.kuri(p.whoami_root));
    var pr = $('prof-projects'); pr.textContent = '';
    var projects = w.projects || [];
    if (!projects.length) pr.appendChild(el('p', 'note', 'on no projects — projects are replaced by namespaces; the namespaces you are seated in are on the front page'));
    projects.forEach(function (pj) {
      var line = el('p', 'mono'); line.appendChild(el('strong', '', pj.project_id || '?'));
      // whoami 2.2.0: the namespace the project lives in, when the custodian recorded one
      if (pj.namespace) line.appendChild(el('span', 'note', ' in ' + pj.namespace));
      (pj.roles || []).forEach(function (r) { line.appendChild(document.createTextNode(' ')); line.appendChild(el('span', 'chip role', r)); });
      if (!(pj.roles || []).length) line.appendChild(el('span', 'note', ' no role recorded'));
      pr.appendChild(line);
    });
    // ---- principal
    var rec = p.principal, fx = $('prof-fixed'); fx.textContent = '';
    var form = $('profile-form');
    if (!rec) {
      $('prof-principal-note').textContent = 'No principal record in your principal book yet — register seeds one.';
      form.hidden = true; return;
    }
    form.hidden = false;
    row(fx, 'principal id', null, rec.principal_id ? window.chainText.address(rec.principal_id, true) : null);
    row(fx, 'kind', rec.principal_kind);
    row(fx, 'uuid', rec.uuid);
    row(fx, 'enc key', rec.enc_key);
    row(fx, 'proof', (rec.proof || []).length + ' co-signature(s) over the id' + ((rec.proof || []).map(function (q) { return ' · ' + q.algo + ' by ' + String(q.signed_by || '').slice(0, 10) + '…'; }).join('')));
    row(fx, 'type', (rec.ytype || '') + ' ' + (rec.ytype_version || ''));
    if (p.principal_path) row(fx, 'path', p.principal_path);
    $('pf-display_name').value = rec.display_name || '';
    var pf = $('pf-profile'); pf.textContent = '';
    var prof = rec.profile || {}, aliases = { 'full-name': 'full_name', fullname: 'full_name', org: 'organization' };
    (p.editable.profile || []).forEach(function (f) {
      var lab = el('label', 'prof-field'); lab.appendChild(el('span', 'k', f.replace('_', ' ')));
      var input = f === 'bio' ? el('textarea') : el('input'); if (f === 'bio') input.rows = 3;
      input.name = 'profile.' + f; input.id = 'pf-p-' + f;
      var v = prof[f]; if (v == null) Object.keys(prof).forEach(function (k) { if (aliases[k] === f) v = prof[k]; });
      input.value = v || '';
      lab.appendChild(input); pf.appendChild(lab);
    });
    if (p.stray_profile_keys && p.stray_profile_keys.length) {
      pf.appendChild(el('p', 'note warn', 'your record carries ' + p.stray_profile_keys.map(function (k) { return '`' + k + '`'; }).join(', ') + ' — a key nothing reads; saving writes the field set (' + p.editable.profile.join(', ') + ')'));
    }
    var mb = rec.mailbox || {};
    $('pf-mb-deposit_endpoint').value = mb.deposit_endpoint || '';
    $('pf-mb-inbox_book_uuid').value = mb.inbox_book_uuid || '';
    $('pf-mb-accepts').value = (mb.accepts || []).join(', ');
  }

  function load() {
    return fetch(base).then(parse).then(function (r) {
      if (!r.ok) { $('prof-sub').textContent = r.j.error || 'could not read the profile'; $('profile-form').hidden = true; return; }
      render(r.j);
    }).catch(function (e) { $('prof-sub').textContent = String((e && e.message) || e); });
  }

  $('profile-form').addEventListener('submit', function (e) {
    e.preventDefault();
    if (!current || !current.principal) return;
    var rec = current.principal, edits = {}, profile = {}, mailbox = {}, changed = false;
    var dn = $('pf-display_name').value.trim();
    if (dn !== (rec.display_name || '')) { edits.display_name = dn; changed = true; }
    var prof = rec.profile || {};
    (current.editable.profile || []).forEach(function (f) {
      var v = $('pf-p-' + f).value.trim(), was = prof[f] == null ? '' : String(prof[f]);
      if (v !== was) { profile[f] = v; changed = true; }
    });
    // a stray key (full-name) is folded on save even if the canonical field is untouched
    if (current.stray_profile_keys && current.stray_profile_keys.length && !Object.keys(profile).length) {
      (current.editable.profile || []).forEach(function (f) { profile[f] = $('pf-p-' + f).value.trim(); }); changed = true;
    }
    if (Object.keys(profile).length) edits.profile = profile;
    var mb = rec.mailbox || {};
    [['deposit_endpoint', 'pf-mb-deposit_endpoint'], ['inbox_book_uuid', 'pf-mb-inbox_book_uuid']].forEach(function (pair) {
      var v = $(pair[1]).value.trim(); if (v !== (mb[pair[0]] || '')) { mailbox[pair[0]] = v; changed = true; }
    });
    var acc = $('pf-mb-accepts').value.trim(); if (acc !== (mb.accepts || []).join(', ')) { mailbox.accepts = acc; changed = true; }
    if (Object.keys(mailbox).length) edits.mailbox = mailbox;
    if (!changed) { say('nothing changed', ''); return; }
    var fd = new FormData(); fd.append('edits', JSON.stringify(edits));
    window.busy.wrap($('pf-save'), fetch(base, { method: 'POST', body: fd }).then(parse), { label: 'staging…' })
      .then(function (r) {
        if (!r.ok) { say(r.j.error || ('refused: ' + r.status), 'danger'); return; }
        if (!r.j.staged) { say(r.j.note || 'nothing changed', ''); return; }
        say('staged at ' + r.j.path + ' — review and store it with your key', 'ok');
        var rv = $('prof-review'); rv.href = r.j.review; rv.hidden = false;
      }).catch(function (e) { say(String((e && e.message) || e), 'danger'); });
  });
  load();
})();
