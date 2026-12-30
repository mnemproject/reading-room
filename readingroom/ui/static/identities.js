// identities.js — the spine's identity switcher. One identity acts on an archive at a time; this names
// it on every page and lets the reader switch, start a new one, or add one the operator vault already
// holds. A switch reloads the page: every list on it was read as the previous identity.
(function () {
  var el = document.getElementById('identity-switch');
  if (!el) return;
  var pop = null, data = null, current = null;   // current: the active identity's freshly read records

  function archive() { return window.rrPageArchive ? window.rrPageArchive() : (window.rrArchive || null); }
  function base(a) { return '/api/archives/' + encodeURIComponent(a) + '/identities'; }
  function shortAddr(a) { return a && a.length > 14 ? a.slice(0, 6) + '…' + a.slice(-4) : (a || ''); }
  function node(tag, cls, text) {
    var n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n;
  }
  function post(url, fields) {
    var fd = new FormData();
    Object.keys(fields).forEach(function (k) { fd.append(k, fields[k]); });
    return fetch(url, { method: 'POST', body: fd }).then(function (r) {
      return r.json().then(function (j) { if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status)); return j; });
    });
  }

  function close() { if (pop) { pop.remove(); pop = null; } }
  // reload as the new identity, keeping the page's archive (the old front page holds its selection only in
  // memory, and a bare reload with several archives lost it — and the switcher with it)
  function reloadAs(a) {
    var u = new URL(location.href);
    if (location.pathname === '/old') u.searchParams.set('archive', a);
    location.replace(u.toString());
  }

  function open() {
    var a = archive();
    if (!a || !data) return;
    close();
    pop = node('div', 'id-pop');
    pop.setAttribute('role', 'menu');
    pop.appendChild(node('div', 'id-pop-head', 'Act on ' + a + ' as'));
    pop.appendChild(context());
    // mnem operator reads the same choice; say so when it would act as someone this page is not showing
    var op = data.operator_active, cm = data.custodian_mode;
    if (cm) {
      // CUSTODIAN MODE: the machine acts as the custodian (set with `ops/identity.py use`). The room acts as no
      // custodian, so it shows the custodian's context and waits for a switch back to one of the rows below.
      var box = node('div', 'id-note');
      box.appendChild(node('strong', null, 'Custodian mode'));
      box.appendChild(document.createTextNode(' — this machine acts as ' + (cm.label || cm.identity) + ' (' +
        shortAddr(cm.address) + '), the custodian of ' + a + '. The room acts only as an operator: choose one below.'));
      if (cm.broken) {
        box.appendChild(node('div', 'id-note-dim', 'its vault record does not validate (' + cm.broken + ')'));
      } else if (cm.inventory) {
        box.appendChild(node('div', 'id-note-dim mono', 'inventory ' + (cm.inventory.book_uuid || '?') +
          ' · ch ' + cm.inventory.channel + ' · seed ' + cm.seed_secret + ' in ' + cm.secret_project));
      }
      pop.appendChild(box);
    } else if (op && !op.held) {
      pop.appendChild(node('div', 'id-note-dim', 'mnem operator acts as ' + (op.identity || op.address) +
        ', which this room has not added — add it from the vault below to switch to it here'));
    } else if (!op && data.operator_shareable) {
      pop.appendChild(node('div', 'id-note-dim', 'mnem operator has no identity chosen for ' + a +
        ' yet — switching here chooses it'));
    } else if (!op) {
      pop.appendChild(node('div', 'id-note-dim', 'the operator vault cannot be used here, so mnem operator ' +
        'has nothing to follow for ' + a));
    }
    data.identities.forEach(function (row) {
      var b = node('button', 'id-row' + (row.active ? ' active' : ''));
      b.type = 'button';
      b.setAttribute('role', 'menuitemradio');
      b.setAttribute('aria-checked', row.active ? 'true' : 'false');
      if (window.seal && row.address) b.appendChild(window.seal.el(row.address, { size: 14 }));
      b.appendChild(node('span', 'id-label', row.label));
      b.appendChild(node('span', 'id-meta mono',
        shortAddr(row.address) + ' · ' + row.books + ' book' + (row.books === 1 ? '' : 's') +
        (row.step !== 'done' ? ' · ' + row.step : '') + (row.backup_pending ? ' · not backed up' : '') +
        (row.signer && row.signer.kind === 'extension' ? ' · in ' + (row.signer.source || 'a browser extension') : '')));
      var dir = row.directory;
      if (dir) {
        b.appendChild(node('span', 'id-meta', [dir.display_name, dir.handle ? '@' + dir.handle : null,
          dir.principal_channel != null ? 'ch ' + dir.principal_channel : null,
          (dir.emails || []).map(function (m) { return m.email + (m.confirmed ? ' ✓' : ' (pending)'); }).join(', ')
        ].filter(Boolean).join(' · ')));
      }
      var act = dir ? null : row.actant;
      if (act) {
        b.appendChild(node('span', 'id-meta', [act.display_name, act.deployment,
          act.principal_channel != null ? 'ch ' + act.principal_channel : null,
          act.environments && act.environments.length ? act.environments.length + ' project' +
            (act.environments.length === 1 ? '' : 's') : null].filter(Boolean).join(' · ')));
      }
      var names = projectsOf(row).map(function (e) { return e.label || e.project_id; });
      if (names.length) b.appendChild(node('span', 'id-meta id-projects', names.join(' · ')));
      b.title = row.identity;
      if (!row.active) b.addEventListener('click', function () {
        b.disabled = true;
        post(base(a) + '/active', { identity: row.identity })
          .then(function () { reloadAs(a); })
          .catch(function (e) { b.disabled = false; err(e); });
      });
      pop.appendChild(b);
    });
    byProject(a);
    var nw = node('a', 'id-action', 'New identity…');
    nw.href = '/join?archive=' + encodeURIComponent(a) + '&new=1&expect=' + data.identities.length;
    pop.appendChild(nw);
    var rw = node('a', 'id-action', 'I have my recovery words or backup file…');
    rw.href = '/join?archive=' + encodeURIComponent(a) + '&new=1&expect=' + data.identities.length + '&restore=1';
    rw.title = 'bring back an identity you hold on this archive, from your recovery words (12 or 24) or your encrypted backup file';
    pop.appendChild(rw);
    var ex = node('button', 'id-action', 'Use a browser extension (mnempass)…');
    ex.type = 'button';
    ex.title = 'an identity whose key stays in mnempass or another Polkadot-style browser extension';
    ex.addEventListener('click', function () { extensionFlow(a, ex); });
    pop.appendChild(ex);
    var vault = (data.vault || []).filter(function (v) { return v.adoptable && v.has_keys; });
    if (vault.length) {
      pop.appendChild(node('div', 'id-pop-head', 'Add from the operator vault'));
      vault.forEach(function (v) {
        var b = node('button', 'id-row');
        b.type = 'button';
        b.appendChild(node('span', 'id-label', v.label));
        b.appendChild(node('span', 'id-meta mono', shortAddr(v.address) +
          (v.status !== 'active' ? ' · ' + v.status : '') +
          (v.kind === 'agent' ? ' · agent (disposable, no backup by design)' : v.backed_up ? '' : ' · not backed up')));
        b.title = 'add ' + v.identity + ' to this room and act as it';
        b.addEventListener('click', function () {
          b.disabled = true;
          var fields = { identity: v.identity };
          if (v.status !== 'active') {
            if (!confirm(v.identity + ' is ' + v.status + ' in the vault. Add it anyway?')) { b.disabled = false; return; }
            fields.allow_retired = '1';
          }
          post(base(a) + '/adopt', fields).then(function () { reloadAs(a); })
            .catch(function (e) { b.disabled = false; err(e); });
        });
        pop.appendChild(b);
      });
    } else if (data.vault_error) {
      pop.appendChild(node('div', 'id-note', 'operator vault unreadable — ' + data.vault_error));
    }
    pop.appendChild(node('div', 'id-note', ''));
    document.body.appendChild(pop);
    var r = el.getBoundingClientRect();
    pop.style.top = (r.bottom + 6) + 'px';
    pop.style.left = Math.max(8, Math.min(r.left, window.innerWidth - pop.offsetWidth - 8)) + 'px';
    var first = pop.querySelector('button:not(.active), a');
    if (first) first.focus();
  }
  function err(e) { if (pop) pop.lastChild.textContent = String((e && e.message) || e); }

  // AN IDENTITY HELD IN A BROWSER EXTENSION (docs/extension-identity-plan.md, E1): the flow is wallet.js's, shared
  // with the join page; added here, the page reloads as the new identity.
  function extensionFlow(a, button) {
    var box = node('div', 'id-ext');
    button.replaceWith(box);
    window.rrWallet.connect(a, box, function () { reloadAs(a); });
  }

  function projectsOf(row) {
    var src = (row.directory && row.directory.environments && row.directory.environments.length) ? row.directory
                                                                                                 : row.actant;
    return ((src && src.environments) || []).filter(function (e) { return e && e.project_id; });
  }

  // CHOOSE BY PROJECT (C11): every project any identity here works in; choosing one switches to the identity that
  // holds it. Two identities holding it is a question for the reader, never a guess.
  function byProject(a) {
    var seen = {}, list = [];
    data.identities.forEach(function (row) {
      projectsOf(row).forEach(function (e) {
        if (!seen[e.project_id]) { seen[e.project_id] = true; list.push(e); }
      });
    });
    if (!list.length) return;
    pop.appendChild(node('div', 'id-pop-head', 'Work on a project'));
    var box = node('div', 'id-projects-box');
    list.forEach(function (e) {
      var b = node('button', 'id-row id-project');
      b.type = 'button';
      b.appendChild(node('span', 'id-label', e.label || e.project_id));
      if (e.label) b.appendChild(node('span', 'id-meta mono', e.project_id));
      b.addEventListener('click', function () { b.disabled = true; choose(a, e, '', box); });
      box.appendChild(b);
    });
    pop.appendChild(box);
  }

  function choose(a, e, identity, box) {
    var fd = new FormData();
    fd.append('project', e.project_id);
    if (identity) fd.append('identity', identity);
    fetch(base(a) + '/by-project', { method: 'POST', body: fd }).then(function (r) {
      return r.json().then(function (j) {
        if (r.ok) { reloadAs(a); return; }
        if (j.ask && j.ask.length) {
          box.textContent = '';
          box.appendChild(node('div', 'id-note', (e.label || e.project_id) + ' is held by ' + j.ask.length +
            ' identities. Which one should act on it?'));
          j.ask.forEach(function (h) {
            var b = node('button', 'id-row');
            b.type = 'button';
            b.appendChild(node('span', 'id-label', h.display_name || h.label));
            b.appendChild(node('span', 'id-meta mono', shortAddr(h.address)));
            b.title = h.identity;
            b.addEventListener('click', function () { b.disabled = true; choose(a, e, h.identity, box); });
            box.appendChild(b);
          });
          return;
        }
        box.querySelectorAll('button').forEach(function (x) { x.disabled = false; });
        err(new Error(j.error || ('HTTP ' + r.status)));
      });
    }).catch(function (e) { box.querySelectorAll('button').forEach(function (x) { x.disabled = false; }); err(e); });
  }

  // WHO THIS SEAT IS ON THIS CHAIN — the active identity's directory record (YIP-0034 `/identity.json`), as
  // its custodian sealed it into its principal book: the handle, the name, the email (confirmed or pending),
  // the principal channel and the projects. An older seat with no directory record yet shows its actant copy
  // (`/actant.yobj`) instead, and says so. The context a reader (or the next task) starts from.
  function context() {
    var box = node('div', 'id-context');
    var c = current;
    if (!c) { box.appendChild(node('div', 'id-note-dim', 'reading your directory record…')); return box; }
    var rec = c.record || { kind: c.summary ? 'actant' : null, summary: c.summary, error: c.error, note: c.note };
    var s = rec.summary;
    if (!s) {
      box.appendChild(node('div', 'id-note-dim', rec.error || rec.note || 'no directory record for this identity'));
      return box;
    }
    box.appendChild(node('div', 'id-ctx-name', s.display_name || s.handle || ''));
    if (rec.kind === 'identity') {
      box.appendChild(node('div', 'id-meta mono', [s.handle ? 'handle ' + s.handle : null,
        s.principal_channel != null ? 'principal ch ' + s.principal_channel : null,
        s.address_status && s.address_status !== 'active' ? 'address ' + s.address_status : null,
        s.status && s.status !== 'active' ? s.status : null].filter(Boolean).join(' · ')));
      (s.emails || []).forEach(function (m) {
        box.appendChild(node('div', 'id-meta mono', m.email + (m.confirmed ? ' · confirmed' : ' · pending')));
      });
      (s.projects || []).forEach(function (p) {
        box.appendChild(node('div', 'id-env', p.project_id + (p.roles.length ? ' (' + p.roles.join(', ') + ')' : '')));
      });
    } else {
      box.appendChild(node('div', 'id-meta mono', [s.deployment,
        s.genesis ? 'genesis ' + String(s.genesis).slice(0, 10) + '…' : null,
        s.principal_channel != null ? 'principal ch ' + s.principal_channel : null,
        s.role].filter(Boolean).join(' · ')));
      (s.environments || []).forEach(function (e) {
        var where = e.databook ? 'data ch ' + e.databook.channel + (e.codebook ? ' · code ch ' + e.codebook.channel : '')
                               : (e.folder ? e.folder : '');
        box.appendChild(node('div', 'id-env', (e.label ? e.label + ' — ' : '') + e.project_id +
          (e.roles.length ? ' (' + e.roles.join(', ') + ')' : '') +
          (e.default ? ' · default' : '') + (where ? ' — ' + where : '')));
      });
    }
    if (rec.stale) box.appendChild(node('div', 'id-note-dim', rec.note || 'last copy — the chain could not be read'));
    else if (rec.kind === 'actant' && rec.note) box.appendChild(node('div', 'id-note-dim', rec.note));
    return box;
  }

  function render() {
    el.textContent = '';
    var a = archive();
    if (!a || !data || !data.identities.length) { el.hidden = true; return; }
    var active = data.identities.filter(function (r) { return r.active; })[0];
    var b = node('button', 'id-switch', '');
    b.type = 'button';
    b.setAttribute('aria-haspopup', 'menu');
    b.appendChild(node('span', 'dim', 'as'));
    b.appendChild(node('span', 'id-current', active ? ((active.directory && active.directory.display_name) ||
                                                       (active.actant && active.actant.display_name) || active.label)
                                                     : 'choose an identity'));
    b.appendChild(node('span', 'dim', '▾'));
    b.title = active ? active.identity : 'several identities and none is active';
    b.addEventListener('click', function (e) { e.stopPropagation(); if (pop) close(); else open(); });
    el.appendChild(b);
    el.hidden = false;
  }

  function load() {
    var a = archive();
    if (!a) { data = null; return render(); }
    // the ACTIVE identity's records first (directory + actant): it refreshes that identity's caches when its
    // principal book moved,
    // so the row read next carries it too
    fetch('/api/archives/' + encodeURIComponent(a) + '/actant')
      .then(function (r) { return r.ok ? r.json() : null; })
      .catch(function () { return null; })
      .then(function (c) { current = c; return fetch(base(a)); })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (j) { data = j; render(); })
      .catch(function () { data = null; render(); });
  }

  document.addEventListener('click', function (e) { if (pop && !pop.contains(e.target)) close(); });
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape') close(); });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', load); else load();
  window.addEventListener('rr-archive', load);
})();
