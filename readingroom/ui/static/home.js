// Home: archives → books (live anchor info) → requests.
(function () {
  var $ = function (id) { return document.getElementById(id); };
  var current = null;

  function parse(r) {
    return r.text().then(function (t) {
      var j; try { j = JSON.parse(t); } catch (e) { j = { error: t || ('HTTP ' + r.status) }; }
      return { ok: r.ok, j: j };
    });
  }

  function td(child) {
    var el = document.createElement('td');
    if (typeof child === 'string') el.textContent = child; else if (child) el.appendChild(child);
    return el;
  }

  function chip(text, cls) {
    var el = document.createElement('span');
    el.className = 'chip' + (cls ? ' ' + cls : ''); el.textContent = text;
    return el;
  }

  // say(): the one place an outcome or a refusal is written into the page. `cls` picks the register.
  // a table body waiting on the server: one row that says so, rather than an empty table that looks
  // like an answer ("you hold no books") when it is only a question still in flight.
  function spanRow(tb, cols, cls, child) {
    tb.textContent = '';
    var tr = document.createElement('tr'), cell = document.createElement('td');
    cell.colSpan = cols; cell.className = cls;
    if (typeof child === 'string') cell.textContent = child; else cell.appendChild(child);
    tr.appendChild(cell); tb.appendChild(tr);
  }
  function loadingRow(tb, cols, label) { spanRow(tb, cols, 'faint', window.busy.node(label)); }
  function errorRow(tb, cols, msg) { spanRow(tb, cols, 'danger', msg); }

  function loadArchives() {
    var box = $('archives'); box.textContent = ''; box.appendChild(window.busy.node('reading your archives…'));
    fetch('/api/archives').then(parse).then(function (r) {
      var box = $('archives'); box.textContent = '';
      if (!r.ok || !r.j.length) {
        box.textContent = r.ok ? 'No archives yet — join one first.' : (r.j.error || 'error');
        return;
      }
      r.j.forEach(function (a) {
        var b = document.createElement('button');
        b.className = 'secondary';
        // the identity the room acts as on this archive — its books are the count shown
        b.textContent = a.name + (a.identity ? ' · as ' + a.identity.split('--')[0] : '') + ' · ' +
                        a.books + ' book(s) · ' + a.step;
        if (a.identity) b.title = 'acting as ' + a.identity +
          (a.identities && a.identities.length > 1 ? ' — switch from the “as …” control at the top' : '');
        b.addEventListener('click', function () { select(a.name); });
        box.appendChild(b);
      });
      // ?archive= keeps the selection across the reload a switch of identity makes
      var want = new URLSearchParams(location.search).get('archive');
      var named = want && r.j.filter(function (a) { return a.name === want; })[0];
      if (named) select(named.name);
      else if (r.j.length === 1) select(r.j[0].name);
    }).catch(function (e) {
      // a spinner with nothing behind it is worse than an error: the transport can drop (the server
      // restarted, the tunnel closed) and the loader must always end somewhere legible.
      box.textContent = 'Could not reach the room: ' + String((e && e.message) || e);
    });
  }

  // ON THIS MACHINE: archives the vault holds that the room does not (arann's own archive among them).
  // Adding one is the same adopt the identity switcher's "Add from vault" does.
  function loadVaultArchives() {
    var sec = $('vault-archives'), list = $('vault-archive-list');
    if (!sec) return;
    fetch('/api/vault/archives').then(parse).then(function (r) {
      list.textContent = '';
      var rows = (r.ok && r.j.archives) || [];
      sec.hidden = !rows.length;
      rows.forEach(function (a) {
        a.identities.forEach(function (v) {
          var row = document.createElement('div'); row.className = 'vault-archive';
          var b = document.createElement('button'); b.className = 'secondary'; b.type = 'button';
          b.textContent = 'Add ' + a.archive + ' · as ' + v.label;
          var where = a.local ? 'runs on this machine' : (a.endpoints_known ? 'hosted' : 'no endpoints in the vault yet');
          var meta = document.createElement('span'); meta.className = 'faint mono';
          meta.textContent = ' ' + where + (a.endpoints.rpc ? ' · chain ' + a.endpoints.rpc : '');
          b.title = 'add ' + v.identity + ' from the operator vault and act as it on ' + a.archive;
          b.addEventListener('click', function () {
            // one that was set aside is taken back only on purpose, as the identity switcher asks
            var aside = v.status && v.status !== 'active';
            if (aside && !window.confirm(v.identity + ' is ' + v.status + ' in the vault. Add it anyway?')) return;
            b.disabled = true;
            var fd = new FormData(); fd.append('identity', v.identity);
            if (aside) fd.append('allow_retired', '1');
            fetch('/api/archives/' + encodeURIComponent(a.archive) + '/identities/adopt', { method: 'POST', body: fd })
              .then(parse).then(function (res) {
                if (!res.ok) { b.disabled = false; meta.textContent = ' ' + (res.j.error || 'could not add'); return; }
                location.href = '/old?archive=' + encodeURIComponent(a.archive);
              });
          });
          row.appendChild(b); row.appendChild(meta); list.appendChild(row);
        });
      });
    }).catch(function () { sec.hidden = true; });
  }

  // THE BOOKS TABS (organization plan O11): Active is the namespace listing, which leaves archived books and
  // namespaces out; Archived asks /api/archives/<a>/archived ONLY when its tab is clicked (archived.js), never on load.
  var machineMail = window.rrMachineMail.mount($('machine-mail'));
  var bookTab = 'active';
  var openArchivedBooks = window.rrArchived.mount({archive: function () { return current; },
                                                   path: function () { return '/'; },
                                                   panel: $('holdings-archived'),
                                                   shown: function () { return bookTab === 'archived'; }});
  function showBookTab(tab) {
    bookTab = tab;
    document.querySelectorAll('#book-tabs button').forEach(function (b) {
      b.setAttribute('aria-selected', String(b.dataset.btab === tab));
    });
    $('holdings-active').hidden = tab === 'archived';
    $('holdings-archived').hidden = tab !== 'archived';
    if (tab === 'archived') openArchivedBooks();     // the archived read: made on this click only
  }
  document.querySelectorAll('#book-tabs button').forEach(function (b) {
    b.addEventListener('click', function () { showBookTab(b.dataset.btab); });
  });

  function select(name) {
    current = name;
    showBookTab('active');
    window.rrArchive = name; window.dispatchEvent(new Event('rr-archive'));   // the spine follows the selection
    $('arch-title').textContent = name;
    window.rrGrantWords.show($('v1-grants-note'), []);
    $('feed-link').href = '/feed/' + encodeURIComponent(name);
    $('mail-link').href = '/mailbox/' + encodeURIComponent(name);
    $('machines-link').href = '/me/' + encodeURIComponent(name) + '/machines';
    // machines waiting to be admitted: shown only from a verified answer with something waiting. No badge means "none
    // known", never "none": the panel on the machines page says when the lane could not be read.
    var mb = $('machines-badge'); mb.hidden = true;
    fetch('/api/archives/' + encodeURIComponent(name) + '/machines/waiting').then(function (r) { return r.ok ? r.json() : null; }).then(function (o) {
      if (current !== name || !o || o.state !== 'answered' || !o.count) return;
      mb.textContent = o.count + (o.count === 1 ? ' machine waiting to be admitted' : ' machines waiting to be admitted');
      mb.href = '/me/' + encodeURIComponent(name) + '/machines'; mb.hidden = false;
    }).catch(function () {});
    $('ns-link').href = '/n/' + encodeURIComponent(name);
    if (window.rrLoadNamespaceChoices) window.rrLoadNamespaceChoices(name);
    $('usage-link').href = '/usage/' + encodeURIComponent(name);
    $('nfts-link').href = '/nfts/' + encodeURIComponent(name);
    $('room-link').href = '/room/' + encodeURIComponent(name);
    // the mailbox badge: unread envelopes, and whether the principal book's root moved since the operator
    // last looked. `for=<archive>` is checked on arrival — switching archives mid-flight would otherwise
    // paint the previous archive's count under the new one's name.
    // the badge is the loader for its own read: the poll walks the principal book's lanes and unseals
    // each leaf, which is seconds, and a badge that simply appears late reads as a badge that was wrong.
    var badge = $('mail-badge'); badge.hidden = false;
    badge.textContent = ''; badge.appendChild(window.busy.node('checking your mailbox…'));
    var want = name;
    // THE ROOM READS THE MAIL FIRST. `apply` walks the lanes when the principal book's root moved, acts
    // on what arrived (a new project's books learned, keys collected, coordinates offered) on the room's
    // OWN cursor, and hands back the human's unread/changed untouched — so the holdings below are drawn
    // after the effects, not before, and a reader never has to open the inbox for the page to catch up.
    fetch('/api/archives/' + encodeURIComponent(name) + '/mailbox/apply', { method: 'POST' }).then(parse).then(function (r) {
      if (current !== want) return;
      badge.textContent = '';
      if (!r.ok) { badge.textContent = 'mailbox unavailable'; loadBooks(); return; }
      var parts = []; if (r.j.unread) parts.push(r.j.unread + ' unread'); if (r.j.changed) parts.push('inbox changed');
      badge.textContent = parts.join(' · '); badge.hidden = !parts.length;
      var fx = r.j.effects || [];
      if (fx.length) {
        var said = fx.map(function (e) {
          return e.kind === 'project_learned' ? 'learned project ' + e.project + ' (' + e.books.length + ' book(s))'
               : e.kind === 'keys_collected' ? 'collected ' + e.books.length + ' key(s)'
               : e.kind === 'offered' ? 'new coordinates offered' : e.kind === 'reply' ? 'a reply from your custodian' : e.kind;
        });
        say('holdings', 'applied ' + fx.length + ' new item(s) from your mailbox: ' + said.join('; '), 'ok');
      }
      loadBooks();
    }).catch(function (e) {
      if (current !== want) return;
      badge.textContent = 'mailbox unavailable'; loadBooks();
    });
    $('archive-detail').hidden = false;
    machineMail.load(name);
    // a new archive starts a new baseline: nothing seen yet, so its first read raises no dialog
    clearTimeout(pollTimer); pollTimer = null; pollSeconds = null; seen = null; anyOpen = false;
    $('requests-poll').textContent = '';
    loadYou(); loadRequests(); loadDoor(); loadPoll(); loadFormIdentity();
  }

  // the identity the request form files as — read per archive, sent with every ask, compared by the room
  function loadFormIdentity() {
    var want = current, field = $('req-identity');
    field.value = '';
    return fetch('/api/archives/' + encodeURIComponent(want) + '/identities').then(parse).then(function (r) {
      if (current !== want) return;
      field.value = (r.ok && r.j && typeof r.j.active === 'string') ? r.j.active : '';
    }).catch(function () { if (current === want) field.value = ''; });
  }

  // who is sitting here: the minted address, and whether the chain can REACH it. `principal_channel`
  // is the on-chain binding every inbound lane (a reply, a relay, a curated share) resolves first; unset,
  // the custodian's console blames an "unverified principal" for a record that is fine. Said here, once.
  function loadYou() {
    var you = $('you'), want = current;
    you.textContent = ''; you.appendChild(window.busy.node('reading who you are here…'));
    // the state is cheap (disk); reachability is the CHAIN's answer (`/principal-channel`, tri-state:
    // set / unset / could not ask). The cached bind outcome is not used here — a seat bound by the CLI
    // leaves no file in this room, and "not reachable" over a bound seat was the wrong claim.
    var q = function (path) {
      return fetch('/api/join/' + encodeURIComponent(current) + path).then(parse).catch(function (e) {
        return { ok: false, j: { error: String((e && e.message) || e) } };
      });
    };
    q('/state').then(function (r) {
      if (current !== want) return;
      you.textContent = '';
      if (!r.ok) { you.textContent = r.j.error || 'could not read the join state'; return; }
      var st = r.j;
      you.appendChild(document.createTextNode('you are '));
      if (st.identity) {
        var lab = document.createElement('strong'); lab.textContent = st.identity.split('--')[0];
        lab.title = st.identity; you.appendChild(lab); you.appendChild(document.createTextNode(' · '));
      }
      if (st.address) you.appendChild(window.chainText.address(st.address)); else you.appendChild(document.createTextNode('(no identity minted)'));
      // a grant_balance ask funds the asker's own address: the form reads it from here
      if ($('req-identity')) $('req-identity').dataset.address = st.address || '';
      you.appendChild(document.createTextNode(' · ' + (st.step || '')));
      var prof = document.createElement('a'); prof.className = 'hash'; prof.href = '/profile/' + encodeURIComponent(current);
      prof.textContent = 'profile →'; you.appendChild(document.createTextNode(' · ')); you.appendChild(prof);
      if (st.step !== 'done') return;
      var reach = document.createElement('span'); reach.appendChild(window.busy.node('asking the chain…'));
      you.appendChild(document.createTextNode(' · ')); you.appendChild(reach);
      q('/principal-channel').then(function (p) {
        if (current !== want) return;
        reach.textContent = '';
        var pc = p.ok ? p.j : null;
        if (!pc || !pc.known) {
          reach.textContent = 'could not check whether others can write to you';
          reach.title = (pc && pc.note) || (p.j && p.j.error) || '';
          return;
        }
        if (pc.set) {
          reach.appendChild(document.createTextNode('principal book on '));
          reach.appendChild(window.chainText.channel(pc.channel));
          reach.appendChild(document.createTextNode(' '));
          reach.appendChild(chip('reachable', 'ok'));
        } else {
          reach.appendChild(chip('not reachable — principal channel unset', 'danger'));
          reach.title = pc.note || '';
        }
      });
    });
  }

  // the chain door: public RPC (direct) or the relay — a per-archive setting
  function loadDoor() {
    var note = $('door-note');
    note.textContent = ''; note.appendChild(window.busy.node('reading the chain door…'));
    return fetch('/api/archives/' + encodeURIComponent(current) + '/settings').then(parse).then(function (r) {
      var form = $('chain-door-form');
      note.textContent = '';
      if (!r.ok) { note.textContent = r.j.error || 'could not read the chain door'; return; }
      var d = r.j;
      form.chain_door.value = d.chain_door;
      var rpcOpt = form.querySelector('input[value="rpc"]'), relOpt = form.querySelector('input[value="relay"]');
      rpcOpt.disabled = !d.rpc; relOpt.disabled = !d.relay_url;
      $('door-rpc').textContent = d.rpc ? d.rpc : '(this deployment publishes no node RPC)';
      $('door-relay').textContent = d.relay_url ? (d.relay_url + (d.relay_token ? '' : ' — no token issued; reads will 401')) : '(this deployment publishes no relay)';
      note.textContent = 'in use: ' + (d.chain_door === 'rpc' ? (d.rpc_private ? 'node RPC' : 'public RPC') : 'relay') + (d.explicit ? '' : ' (default)') + (d.rpc_private ? ' — the node RPC is a private address, reachable only from inside its network' : '');
    }).catch(function (e) { note.textContent = 'could not read the chain door: ' + String((e && e.message) || e); });
  }
  $('chain-door-form').addEventListener('change', function (e) {
    if (e.target.name !== 'chain_door') return;
    var fd = new FormData(); fd.append('chain_door', e.target.value);
    // the radios themselves are the control here, so the whole form goes busy: switching the door
    // re-dials the chain, and a second radio pressed mid-switch would race the first.
    var form = $('chain-door-form');
    window.busy.wrap(form,
      fetch('/api/archives/' + encodeURIComponent(current) + '/settings', { method: 'POST', body: fd }).then(parse),
      { label: 'switching the chain door…', note: 'door-note' })
      .then(function (r) {
        if (!r.ok) { $('door-note').textContent = r.j.error || 'refused'; loadDoor(); return; }
        loadDoor(); loadBooks();
      })
      .catch(function (err) { $('door-note').textContent = String((err && err.message) || err); loadDoor(); });
  });

  // GROUPED THE WAY AN OPERATOR THINKS: projects, then the books under them. What is knowable is narrow
  // and the rendering must not exceed it — a whoami project entry names no books, and a vault book record
  // carries a purpose and no project — so books nothing has told us about are grouped by that purpose
  // under a heading that says the project is NOT RECORDED rather than implying there is none. The one
  // authority for "this book belongs to that project" is a curated books-scope share, and a book placed
  // by one says so on its row.
  // The deploy ask needs two things nothing else on the row needs: a NAME for the service (it is the
  // ask's `target`, and the request uuid is seeded from it, so two services from one code book stay two
  // asks) and a KIND. So it reveals a small form rather than filing on click like the access asks.
  function deployAsk(bk, note) {
    var b = document.createElement('button');
    b.type = 'button'; b.className = 'secondary'; b.textContent = 'ask to deploy';
    b.addEventListener('click', function () {
      if (b.nextSibling && b.nextSibling.className === 'deploy-form') {
        b.parentNode.removeChild(b.nextSibling); return;
      }
      var form = document.createElement('span');
      form.className = 'deploy-form';
      var name = document.createElement('input');
      name.type = 'text'; name.className = 'mono'; name.placeholder = 'service name';
      // a sensible default the operator can overwrite: the book's own label, slugged
      name.value = String(bk.label || '').toLowerCase().replace(/[^a-z0-9]+/g, '-')
        .replace(/^-+|-+$/g, '').slice(0, 40) || 'service';
      var kind = document.createElement('select');
      // THE VOCABULARY IS THE VALIDATOR'S, never this file's. A hand-written list here shipped `web`,
      // `worker`, `api` — and only `worker` is in `content.service.SERVICE_KINDS`. `build_cloudrun_service`
      // refuses the others, but only AFTER `gcloud run deploy` has run, so a typo'd vocabulary leaves a
      // LIVE service with no record. Empty until the vocabulary answers, so nothing can be filed blind.
      (serviceKinds || []).forEach(function (k) {
        var o = document.createElement('option'); o.value = k; o.textContent = k;
        // PRE-SELECT `worker`, never the tuple's first entry. `SERVICE_KINDS` begins `validator`, and the
        // console classifies validator/archive/rpc/bootnode/light as VM-class services with janitor
        // stop/start and an always-on lifecycle — so an operator who accepts the default would have an
        // ordinary service recorded and governed as a chain node. `worker` is the toolbox's own default.
        if (k === 'worker') o.selected = true;
        kind.appendChild(o);
      });
      if (!(serviceKinds || []).length) {
        note.className = 'note mono danger';
        note.textContent = 'the service-kind vocabulary has not loaded — reload before filing';
        return;
      }
      var go = document.createElement('button');
      go.type = 'button'; go.className = 'secondary'; go.textContent = 'file';
      go.addEventListener('click', function () {
        var want = String(name.value || '').trim();
        if (!want) { note.className = 'note mono danger'; note.textContent = 'name the service'; return; }
        // checked HERE because the next check is gcloud's, and by then the ask has been filed, approved
        // and acted on. A name must start with a letter and hold only lowercase letters, digits and
        // hyphens — the shape Cloud Run accepts.
        if (!/^[a-z]([a-z0-9-]{0,47}[a-z0-9])?$/.test(want)) {
          note.className = 'note mono danger';
          note.textContent = 'a service name starts with a letter and holds only lowercase letters, '
            + 'digits and hyphens';
          return;
        }
        var fd = new FormData();
        fd.append('kind', 'deploy_service');
        fd.append('target', want);
        // NO `platform`: absent means Cloud Run, which is the only platform the room files. Naming it
        // would be the same value with an extra way to be wrong.
        // FOUR params, and three of them are load-bearing in a way the room cannot see:
        //  · code_book + code_channel — `deploy_service` refuses a book uuid without its channel ("a book
        //    uuid does not locate its content"), and the archivist's own pair check does NOT fire for a
        //    cloud_run ask (it sits inside the app_engine branch), so an ask missing it files cleanly and
        //    dies at the custodian's hand with nothing said to the operator.
        //  · project_uuid — `DeploymentDeliverer` refuses to deliver a record without it, so without it
        //    the deploy SUCCEEDS and the operator is never told; the row could never show the service,
        //    and the "already running" gate below could never close.
        fd.append('params', JSON.stringify({
          service_kind: kind.value, code_book: bk.uuid, code_channel: bk.channel,
          project_uuid: bk.project_uuid,
        }));
        window.busy.wrap(go, fetch('/api/archives/' + encodeURIComponent(current) + '/requests',
                                   { method: 'POST', body: fd }).then(parse), { label: 'filing…' })
          .then(function (r) {
            note.className = 'note mono ' + (r.ok ? 'ok' : 'danger');
            note.textContent = r.ok
              ? ('filed ' + String(r.j.uuid || '').slice(0, 8) + ' · your custodian decides; the service '
                 + 'appears on this row once they deploy it')
              : (r.j.error || r.j.detail || 'refused');
            // the toggle may have closed the form while the POST was in flight — a filing that SUCCEEDED
            // must never render as "Cannot read properties of null"
            if (r.ok) { if (form.parentNode) form.parentNode.removeChild(form); loadRequests(); }
          })
          .catch(function (e) { note.className = 'note mono danger'; note.textContent = String((e && e.message) || e); });
      });
      form.appendChild(name); form.appendChild(kind); form.appendChild(go);
      b.parentNode.insertBefore(form, b.nextSibling);
      name.focus();
    });
    return b;
  }

  // BIND A HOST — only where there is something to bind. `link_domain` takes the EXISTING deployment's
  // `provider_ref` as its `resource_id`, so this control cannot exist before a service does; that is the
  // same reason it is `link_domain` and not `expose_service` (which would deploy AND bind, spending money
  // the operator already spent).
  function bindAsk(bk, dep, note) {
    var b = document.createElement('button');
    b.type = 'button'; b.className = 'secondary'; b.textContent = 'bind a host';
    b.addEventListener('click', function () {
      if (b.nextSibling && b.nextSibling.className === 'bind-form') {
        b.parentNode.removeChild(b.nextSibling); return;
      }
      var form = document.createElement('span');
      form.className = 'bind-form';
      if (!offeredApexes.length) {
        // NOT "no apexes are offered" — the room cannot know that. It knows none has been SHARED here.
        var none = document.createElement('span'); none.className = 'note mono';
        none.textContent = 'no apex has been shared with you — ask your custodian which you may use';
        form.appendChild(none);
        b.parentNode.insertBefore(form, b.nextSibling);
        return;
      }
      var label = document.createElement('input');
      label.type = 'text'; label.className = 'mono'; label.placeholder = 'host label';
      var apex = document.createElement('select');
      offeredApexes.forEach(function (a) {
        var o = document.createElement('option'); o.value = a; o.textContent = '.' + a; apex.appendChild(o);
      });
      var go = document.createElement('button');
      go.type = 'button'; go.className = 'secondary'; go.textContent = 'file';
      go.addEventListener('click', function () {
        var lab = String(label.value || '').trim().toLowerCase();
        if (!/^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$/.test(lab)) {
          note.className = 'note mono danger';
          note.textContent = 'a host label is letters, digits and hyphens, starting and ending with one';
          return;
        }
        // THE FULL FQDN, never a bare label. The offer is granted per-APEX, so a label alone would leave
        // fulfilment guessing which of several offered apexes was meant — the validator says exactly that
        // and refuses. `target` must EQUAL the host: the target is in the request's uuid seed, so a free
        // target would file the same ask twice as two indistinguishable rows.
        var host = lab + '.' + apex.value;
        var fd = new FormData();
        fd.append('kind', 'link_domain');
        fd.append('target', host);
        // `tier` stays testnet. A mainnet binding is PERMANENT — no re-map, no retire, no demote — and is
        // walled off from any standing rule for that reason; it is not a room control.
        fd.append('params', JSON.stringify({
          host: host, resource_id: dep.provider_ref, resource_kind: 'service', tier: 'testnet',
        }));
        window.busy.wrap(go, fetch('/api/archives/' + encodeURIComponent(current) + '/requests',
                                   { method: 'POST', body: fd }).then(parse), { label: 'filing…' })
          .then(function (r) {
            note.className = 'note mono ' + (r.ok ? 'ok' : 'danger');
            // WHETHER THE HOST IS FREE IS ANSWERED BY THE REFUSAL, never guessed at here: the room cannot
            // see other operators' bindings, and a page that could would be an enumeration oracle.
            note.textContent = r.ok
              ? ('filed ' + String(r.j.uuid || '').slice(0, 8) + ' · ' + host + ' — your custodian decides; '
                 + 'if the host is taken their answer says so')
              : (r.j.error || r.j.detail || 'refused');
            if (r.ok) { if (form.parentNode) form.parentNode.removeChild(form); loadRequests(); }
          })
          .catch(function (e) { note.className = 'note mono danger'; note.textContent = String((e && e.message) || e); });
      });
      form.appendChild(label); form.appendChild(apex); form.appendChild(go);
      b.parentNode.insertBefore(form, b.nextSibling);
      label.focus();
    });
    return b;
  }

  function bookRow(bk, extra) {
    var tr = document.createElement('tr');
    var open = document.createElement('a');
    open.className = 'hash';
    open.href = '/browse/' + encodeURIComponent(current) + '/' + encodeURIComponent(bk.uuid);
    open.textContent = bk.label || bk.uuid;
    var nameCell = td(open);
    if (window.rrStar && bk.held !== false && bk.channel != null) {
      nameCell.insertBefore(document.createTextNode(' '), open);
      nameCell.insertBefore(window.rrStar.button(current, bk.uuid, window.rrStar.stateIn(starred, bk.uuid), null),
                            nameCell.firstChild);
    }
    tr.appendChild(nameCell);
    tr.appendChild(td(bk.channel != null ? window.chainText.channel(bk.channel) : '—'));
    var meta = document.createElement('span');
    if (bk.role) meta.appendChild(chip(bk.role));
    if (bk.held === false) meta.appendChild(chip('not held', 'pending'));
    else meta.appendChild(chip(bk.has_key ? 'key held' : 'no key', bk.has_key ? 'ok' : 'warn'));
    // NEWLY GRANTED to the identity acting here — until it is opened, or the badge is dismissed
    if (bk.new) {
      var nb = chip('new', 'ok');
      nb.title = 'just granted to this identity — open the book, or click to dismiss';
      nb.style.cursor = 'pointer';
      nb.addEventListener('click', function () {
        fetch('/api/archives/' + encodeURIComponent(current) + '/books/' + encodeURIComponent(bk.uuid) + '/seen',
              { method: 'POST' }).then(function (r) { if (r.ok) nb.remove(); })
          .catch(function () { /* the badge stays; it is news, not state */ });
      });
      meta.appendChild(nb);
    }
    // WHAT THIS CODE BOOK IS RUNNING. The custodian's record is in the custodian's inventory, which the
    // operator holds no key for; this is the copy `DeploymentDeliverer` sealed into their own book, so
    // the endpoint here is the operator's own to read. Drawn on the row because the row is where the
    // question is asked — "this code, is it up, and where?".
    // A row the namespace service has already answered for (`services` present) shows ONLY those copies: they are
    // gated on a seat the chain proved, so a removed seat hides the service. The older project-keyed read below is
    // for rows that carry no answer.
    var dep = bk.services === undefined && bk.project_uuid ? running[bk.project_uuid + '/' + bk.uuid] : null;
    if (bk.services !== undefined && window.rrServices && bk.role !== 'volume') {
      var sl = window.rrServices.list(bk);
      if (sl.firstChild) { meta.appendChild(document.createTextNode(' ')); meta.appendChild(sl); }
    }
    if (dep && !dep.unreadable) {
      var st = String(dep.status || 'unknown');
      meta.appendChild(chip(st, st === 'running' ? 'ok' : (st === 'stopped' ? 'warn' : 'pending')));
      if (dep.endpoint) {
        var live = document.createElement('a');
        live.className = 'hash';
        live.href = dep.endpoint;
        live.target = '_blank';
        // an operator's service is a third party to this page — never hand it the referrer or a window
        // handle back into the room
        live.rel = 'noopener noreferrer';
        live.textContent = String(dep.endpoint).replace(/^https?:\/\//, '');
        live.title = 'open ' + dep.endpoint;
        meta.appendChild(document.createTextNode(' '));
        meta.appendChild(live);
      }
    } else if (dep && dep.unreadable) {
      // NEVER silently absent: a delivered record this key cannot open is a fact the operator needs,
      // because the remedy (ask the custodian to redeliver) is theirs and is invisible otherwise.
      meta.appendChild(chip('service unreadable', 'warn'));
    }
    // IS IT ON THE DRIVE — only when a drive is set for this archive, and read lazily, one status per row
    // as it comes into view (the room keeps each for a minute)
    if (driveInfo.url && bk.held !== false && bk.channel != null) meta.appendChild(driveMark(bk, tr));
    tr.appendChild(td(meta));
    // THE ASK LIVES ON THE ROW. A grant is about one book, and the book is right here — so the two
    // access asks file with THIS uuid as target and nothing typed. `ask read` when the key is not held;
    // `ask write` unless the vault already records a writing role. Filing wears the loader and says the
    // outcome in the row, since a push-and-anchor takes seconds and a refusal must land where it was asked.
    var asks = document.createElement('span'); asks.className = 'row-asks';
    var writer = bk.role === 'operator' || bk.role === 'actant' || bk.role === 'writer';
    var askNote = document.createElement('span'); askNote.className = 'note mono';
    function ask(kind, label) {
      var b = document.createElement('button'); b.type = 'button'; b.className = 'secondary'; b.textContent = label;
      b.addEventListener('click', function () {
        var fd = new FormData(); fd.append('kind', kind); fd.append('target', bk.uuid);
        window.busy.wrap(b, fetch('/api/archives/' + encodeURIComponent(current) + '/requests', { method: 'POST', body: fd }).then(parse),
                         { label: 'filing…' }).then(function (r) {
          askNote.className = 'note mono ' + (r.ok ? 'ok' : 'danger');
          askNote.textContent = r.ok ? ('filed ' + String(r.j.uuid || '').slice(0, 8) + ' · your custodian decides')
                                     : (r.j.error || r.j.detail || 'refused');
          if (r.ok) loadRequests();
        }).catch(function (e) { askNote.className = 'note mono danger'; askNote.textContent = String((e && e.message) || e); });
      });
      return b;
    }
    if (!bk.has_key) asks.appendChild(ask('grant_read', 'ask read'));
    // what a person seldom needs folds away: the room often cannot tell that they may already write, so a button beside
    // every book read as something still to do
    var more = document.createElement('details'); more.className = 'row-more';
    var moreHead = document.createElement('summary');
    moreHead.className = 'note'; moreHead.textContent = 'more';
    more.appendChild(moreHead);
    if (!writer) more.appendChild(ask('grant_write', 'ask write'));
    // ASK TO DEPLOY — a CODE book only, and only while nothing is running from it. A second deploy over
    // a live service is a REDEPLOY, which is a different act with a different blast radius, so it is not
    // reachable by the control that means "there is nothing here yet". The room FILES; the custodian
    // decides and their toolbox performs — this button spends nobody's money by pressing it.
    if (dep && !dep.unreadable && dep.provider_ref) {
      asks.appendChild(bindAsk(bk, dep, askNote));
    }
    if (bk.kind === 'code book' && bk.project_uuid && bk.channel != null && runningKnown && !dep) {
      asks.appendChild(deployAsk(bk, askNote));
    } else if (bk.kind === 'code book' && bk.project_uuid && bk.channel != null && !runningKnown) {
      // "we could not look" is NOT "nothing is deployed" — and it must not be silence either, or the
      // control vanishing reads as the feature being absent rather than as a read that failed.
      var stale = document.createElement('span'); stale.className = 'note mono';
      stale.textContent = 'cannot tell what is running here — reload before asking for a deploy';
      asks.appendChild(stale);
    } else if (bk.kind === 'code book' && (!bk.project_uuid || bk.channel == null)) {
      // SAY WHY IT IS ABSENT. A book's project is unknown until a books-scope share teaches it, and
      // without the project uuid a deploy cannot be delivered back or even be checked for "already
      // running" — so the control is withheld. Silence here reads as the feature being missing.
      var why = document.createElement('span'); why.className = 'note mono';
      why.textContent = bk.project_uuid
        ? 'deploy needs this book’s channel — it is not recorded here'
        : 'deploy needs this book’s project — ask your custodian to share it';
      more.appendChild(why);
    }
    if (more.children.length > 1) asks.appendChild(more);
    asks.appendChild(askNote);
    tr.appendChild(td(asks));
    var anchorCell = td(bk.held === false ? '—' : window.busy.node('reading…'));
    tr.appendChild(anchorCell);
    if (extra) { var note = td(extra); note.className = 'note'; tr.appendChild(note); }
    if (bk.held === false) return tr;     // an offered book: nothing of it is held, so no head to read
    // each row's anchor is its own index read — the row spins on its own rather than holding the whole
    // table back, and it must not be left spinning if that read never answers
    fetch('/api/archives/' + encodeURIComponent(current) + '/books/' +
          encodeURIComponent(bk.uuid) + '/head').then(parse).catch(function (e) {
      return { ok: false, j: { error: String((e && e.message) || e) } };
    }).then(function (h) {
      anchorCell.textContent = '';
      var head = h.j.head || {}, root = h.j.root_kuri || head.root_kuri;     // the first push: the index may not have it yet
      if (h.ok && root) {
        anchorCell.appendChild(window.chainText.kuri(root, bk.channel));
        if (head.anchored_block != null) {
          anchorCell.appendChild(document.createTextNode(' '));
          anchorCell.appendChild(window.chainText.block(head.anchored_block));
        }
      } else if (h.ok && h.j.empty) {
        anchorCell.appendChild(chip('empty · nothing anchored yet', 'warn'));
      } else {
        anchorCell.textContent = (h.j && h.j.error) || 'unreachable';
      }
    });
    return tr;
  }

  // a project-level ask filed from the group head: join THIS project, or ask which books live under it.
  // The coordinates are the ones the whoami or a curated share carried — nothing here is guessed.
  function projectAsk(kind, target, params, label, note) {
    var b = document.createElement('button'); b.type = 'button'; b.className = 'secondary'; b.textContent = label;
    b.addEventListener('click', function () {
      var fd = new FormData(); fd.append('kind', kind); fd.append('target', target || '');
      if (params) fd.append('params', JSON.stringify(params));
      window.busy.wrap(b, fetch('/api/archives/' + encodeURIComponent(current) + '/requests', { method: 'POST', body: fd }).then(parse),
                       { label: 'filing…' }).then(function (r) {
        note.className = 'note mono ' + (r.ok ? 'ok' : 'danger');
        note.textContent = r.ok ? ('filed ' + String(r.j.uuid || '').slice(0, 8) + ' · your custodian decides; the answer arrives in your mailbox')
                                : (r.j.error || r.j.detail || 'refused');
        if (r.ok) loadRequests();
      }).catch(function (e) { note.className = 'note mono danger'; note.textContent = String((e && e.message) || e); });
    });
    return b;
  }

  function group(title, sub, books, extraOf, roles, actions) {
    var box = document.createElement('section');
    box.className = 'holding-group';
    var h = document.createElement('div'); h.className = 'holding-head';
    var name = document.createElement('strong'); name.textContent = title; h.appendChild(name);
    // the operator's ROLES on the project, as the whoami states them — one chip each, because a role
    // is a grant with a name (owner, committer, data-viewer …) and a comma-joined string read as prose
    (roles || []).forEach(function (r) { h.appendChild(chip(r, 'role')); });
    if (sub) { var s2 = document.createElement('span'); s2.className = 'note'; s2.textContent = sub; h.appendChild(s2); }
    if (actions && actions.length) {
      var acts = document.createElement('span'); acts.className = 'head-asks';
      actions.forEach(function (a) { acts.appendChild(a); });
      h.appendChild(acts);
    }
    box.appendChild(h);
    if (!books.length) {
      var p = document.createElement('p'); p.className = 'note';
      p.textContent = 'no books here yet';
      box.appendChild(p);
      return box;
    }
    var t = document.createElement('table'), tb = document.createElement('tbody');
    t.appendChild(tb);
    books.forEach(function (bk) { tb.appendChild(bookRow(bk, extraOf ? extraOf(bk) : null)); });
    box.appendChild(t);
    return box;
  }

  // A KEY SEALED TO YOU IS NOT YET A KEY YOU HOLD. The custodian's fulfilment files the grant into your
  // principal book; this unwraps it into the room's keyring. Tried once per load when a held book still
  // reads `no key`, so a granted seat turns into `key held` without a CLI step; the outcome is said in the
  // holdings note rather than silently changing a chip.
  function showDifferentKeys(books) {
    window.rrGrantWords.showDifferent($('different-key-note'), books, true);
    window.rrKeySwitch.show($('different-key-rows'), current, books, function () { loadBooks(false); });
  }
  var collecting = false;
  function collectKeys() {
    if (collecting) return Promise.resolve();
    collecting = true;
    var want = current;
    return fetch('/api/archives/' + encodeURIComponent(current) + '/collect-keys', { method: 'POST' }).then(parse)
      .then(function (r) {
        collecting = false;
        if (current !== want || !r.ok) return;
        showDifferentKeys(r.j.different_key);
        var got = (r.j.collected || []).length, errs = Object.keys(r.j.errors || {});
        if (got) { say('holdings', 'collected ' + got + ' key(s) your custodian sealed to you', 'ok'); loadBooks(false); }
        else if (errs.length) say('holdings', 'a delivered key did not unwrap: ' + errs.map(function (b) { return b.slice(0, 8) + ' — ' + r.j.errors[b]; }).join('; '), true);
      }).catch(function () { collecting = false; });
  }

  // WHAT IS RUNNING, keyed "<project_uuid>/<code_book>". Fetched BESIDE the holdings rather than inside
  // them: the holdings call is the page's spine, and a deployments read walks a tree and opens a leaf per
  // service — folding it in would make every load wait on it, and a failure there would cost the whole
  // book list. Absent or failed, the rows simply draw without a service line.
  var running = {};
  //: the apexes a domains share has told this operator about — the ONLY way the offered set reaches
  //: them, since offering is recorded in the custodian's own inventory. Empty means "none shared with
  //: you", which is a different fact from "none offered", and the control says so.
  var offeredApexes = [];
  //: whether the last deployments read ANSWERED. `{}` means two different things — "nothing is deployed"
  //: and "we could not look" — and the deploy control must treat them oppositely: offer on the first,
  //: withhold on the second. Conflated, one flaky read plus a new service name is a SECOND live service.
  var runningKnown = false;
  var serviceKinds = [];

  function loadDeployments() {
    return fetch('/api/archives/' + encodeURIComponent(current) + '/deployments').then(parse)
      .then(function (r) { running = (r.ok && r.j) || {}; runningKnown = !!r.ok; })
      .catch(function () { running = {}; runningKnown = false; });
  }

  // THE DRIVE, per archive: whether a URL is set (no marker and no "connect it" box without one) and whether
  // this room's archivist can file `connect_drive`. `about=0`: the drive itself is not asked here.
  var driveInfo = { url: null, connect: false };
  function loadDriveSetting() {
    return fetch('/api/archives/' + encodeURIComponent(current) + '/drive?about=0').then(parse)
      .then(function (r) {
        driveInfo = { url: (r.ok && r.j && r.j.url) || null, connect: !!(r.ok && r.j && r.j.connect_supported) };
      })
      .catch(function () { driveInfo = { url: null, connect: false }; })
      .then(function () { syncRequestForm(); });
  }
  // the word for a row: on / connecting / off (and asked, while an ask waits on the custodian)
  function driveMarkWord(st) {
    var s = st && st.state, waiting = !!(st && st.asked && st.asked.waiting);
    if (s === 'on') return ['on mnemdrive', 'ok'];
    if (s === 'key_pending') return ['mnemdrive: connecting', 'pending'];
    if (s === 'off') return [waiting ? 'mnemdrive: asked' : 'not on mnemdrive', waiting ? 'pending' : ''];
    return null;
  }
  function driveMark(bk, row) {
    var m = chip('', 'drive-mark'); m.hidden = true;
    var want = current, done = false;
    function load() {
      if (done) return; done = true;
      fetch('/api/archives/' + encodeURIComponent(want) + '/books/' + encodeURIComponent(bk.uuid) + '/drive/status')
        .then(parse).then(function (r) {
          var w = r.ok ? driveMarkWord(r.j) : null;
          if (!w || want !== current) return;
          m.textContent = w[0]; m.className = 'chip drive-mark' + (w[1] ? ' ' + w[1] : ''); m.hidden = false;
        }).catch(function () { /* no marker: the row is still the row */ });
    }
    if ('IntersectionObserver' in window) {
      var io = new IntersectionObserver(function (entries) {
        if (entries.some(function (e) { return e.isIntersecting; })) { io.disconnect(); load(); }
      });
      setTimeout(function () { io.observe(row); }, 0);
    } else load();
    return m;
  }

  // STARRED BOOKS (lists plan, L2): the set, read once per draw. A failed read (null) or a star record that could
  // not be read draws the toggle as a disabled "?" — unknown, never a hollow ☆ that could star a book twice
  var starred = null;
  function loadStarred() {
    var want = current;
    starred = null;           // never another archive's set while this one is read (a quick A → B → C switch)
    if (!window.rrStar) return Promise.resolve();
    return window.rrStar.load(want).then(function (s) { if (current === want) starred = s; });
  }

  function loadVocabulary() {
    return fetch('/api/requests/vocabulary').then(parse)
      .then(function (r) { serviceKinds = (r.ok && r.j && r.j.service_kinds) || []; })
      .catch(function () { serviceKinds = []; });
  }

  function loadBooks(tryCollect) {
    var host = $('holdings'), want = current;
    host.textContent = ''; host.appendChild(window.busy.node('reading the books you hold…'));
    Promise.all([
      fetch('/api/archives/' + encodeURIComponent(current) + '/holdings').then(parse).catch(function (e) {
        return { ok: false, j: { error: String((e && e.message) || e) } };
      }),
      // never `.catch`-less and never blocking: `loadDeployments` swallows its own failure to `{}`, so a
      // deployments outage draws rows without a service line instead of an error where the books go
      loadDeployments(),
      loadVocabulary(),
      loadDriveSetting(),
      loadStarred(),
    ]).then(function (both) {
      var r = both[0];
      host.textContent = '';
      if (!r.ok) {
        var err = document.createElement('p'); err.className = 'note danger mono';
        err.textContent = r.j.error || 'could not read your holdings';
        host.appendChild(err);
        return;
      }
      var h = r.j;
      offeredApexes = (h.offered && h.offered.apexes) || [];
      $('holdings-note').textContent = '';          // `h.note` explains the grouping by project, which this page no longer has
      if (current === want) window.rrGrantWords.show($('v1-grants-note'), h.v1_for_born_native);
      if (current === want) showDifferentKeys(h.different_key);
      if (window.rrYourFolder && $('your-folder')) window.rrYourFolder.render($('your-folder'), h.your_folder);
      // any held book without its key → one collection attempt (a re-render after it, never a loop)
      if (tryCollect !== false) {
        var keyless = [].concat.apply([], (h.projects || []).map(function (p) { return p.books || []; })
                                          .concat((h.in_namespace || []).map(function (g) { return g.books || []; }))
                                          .concat((h.ungrouped || []).map(function (g) { return g.books || []; })))
          .some(function (bk) { return bk.has_key === false; });
        if (keyless) collectKeys();
      }
      // BOOKS BY NAMESPACE (organization plan O17: no roles, no projects as a grouping). `by_namespace` is the same
      // tree /n/ reads: each group a namespace, each row the person's own SEAT (actant or listener) read from the
      // chain, and archived books and namespaces left out (O11) — the Archived tab lists them, only when clicked.
      var bn = h.by_namespace;
      if (!bn) {
        var miss = document.createElement('p'); miss.className = 'note danger mono';
        miss.textContent = 'could not group your books by namespace' + (h.by_namespace_error ? ': ' + h.by_namespace_error : '');
        host.appendChild(miss);
        bn = { groups: [], unread: [] };
      }
      if (bn.source === 'records' && bn.note) {
        var src = document.createElement('p'); src.className = 'note';
        // said ONCE for the whole list; the groups and rows below do not repeat it
        src.id = 'chain-unread';
        src.textContent = 'These books are listed from what your custodian sent you, so one may be missing. Your seat ' +
                          'on each is not shown: ' + bn.note + '.';
        host.appendChild(src);
      }
      // THE HOME LISTS THE NAMESPACES YOU ARE SEATED IN, starred first (design: namespaces-and-services §1, §3). A
      // namespace is a place that holds namespaces and books; a seat on it covers everything below, so its page
      // (`/n/…`) is the working view. A star is a record in your principal book (staged, not pushed).
      // WHICH FOLDERS YOU ARE SEATED ON is the chain's to say: not asked, or not to the end, is unknown, never "none"
      var sd = bn.seated || {};
      if (sd.known === false && !(bn.source === 'records' && bn.note)) {
        var su = document.createElement('p'); su.className = 'note'; su.id = 'seated-unknown';
        su.textContent = 'This page could not look up all the folders your address is seated on, so some may be missing' +
                         (sd.why && sd.why !== bn.note ? ': ' + sd.why : '') + '.';
        host.appendChild(su);
      }
      if (!(bn.groups || []).length && !(bn.unconfirmed || []).length && bn.source !== 'records' && sd.known !== false) {
        var none = document.createElement('p'); none.className = 'note';
        none.textContent = 'You are not seated in any namespace in this archive yet. A namespace shows here once an ' +
                           'invite or the custodian seats your address on it.';
        host.appendChild(none);
      }
      if (bn.starred_known === false && (bn.groups || []).length) {
        var sk = document.createElement('p'); sk.className = 'note';
        sk.textContent = 'Your stars could not be read, so nothing is sorted by them and the star buttons are off.';
        host.appendChild(sk);
      }
      (bn.groups || []).forEach(function (g) {
        var actions = [];
        var nl = document.createElement('a'); nl.className = 'hash';
        nl.href = '/n/' + encodeURIComponent(current) + g.path.split('/').map(encodeURIComponent).join('/') + (g.path === '/design' ? '/' : '');
        nl.textContent = 'open the namespace →';
        actions.push(nl);
        if (g.ask_key) {
          var kl = document.createElement('a'); kl.className = 'hash';
          kl.href = '/browse/' + encodeURIComponent(current) + '/' + encodeURIComponent(g.ask_key);
          kl.textContent = 'ask for its key →';
          actions.push(kl);
        }
        var counts = g.counts || {};
        var sub = (counts.namespaces ? counts.namespaces + ' namespace' + (counts.namespaces === 1 ? '' : 's') + ' below' : '');
        if (g.ask_key && g.named === false) sub = 'nobody told this room its name; your custodian can send it with the key' + (sub ? ' · ' + sub : '');
        if (g.ask_key) sub = (sub ? sub + ' · ' : '') + "Your custodian's software must be new enough to send folder keys. Until it is, the request waits with them.";
        var box = group('namespace · ' + g.path, sub,
                        g.books || [], function (bk) { return bk.seat ? 'your seat: ' + bk.seat : (bk.seat_known ? 'no seat' : ''); },
                        [], actions);
        var gh = box.firstChild;
        if (g.seat) { gh.insertBefore(chip('your seat: ' + g.seat, g.seat === 'actant' ? 'ok' : ''), gh.children[1] || null); }
        if (window.rrStar && g.named !== false && g.channel != null) {
          var note = document.createElement('span'); note.className = 'note mono';
          gh.insertBefore(window.rrStar.namespaceButton(current, g.path, bn.starred_known === false ? null : !!g.starred, note),
                          gh.children[1] || null);
          gh.appendChild(note);
        }
        host.appendChild(box);
      });
      // SEATS NOT CONFIRMED: a record or an invite names these, the chain did not say you hold a seat. No seat chip, no star.
      (bn.unconfirmed || []).forEach(function (u) {
        var al = document.createElement('a'); al.className = 'hash';
        al.href = '/n/' + encodeURIComponent(current) + u.path.split('/').map(encodeURIComponent).join('/') + (u.path === '/design' ? '/' : '');
        al.textContent = 'open the namespace →';
        // nobody asked the chain (`records`): the line above says so, and nothing here is in doubt. When the chain WAS
        // read and did not say you hold a seat, that is this group's own news.
        var unasked = bn.source === 'records' && !!bn.note;
        host.appendChild(group((unasked ? 'namespace · ' : 'seat not confirmed · ') + u.path,
                               u.invited_as ? 'an invite named this namespace (as ' + u.invited_as + ')' :
                                              (unasked ? '' : 'the chain could not be read for the books here'),
                               u.books || [], function (bk) { return bk.why || ''; }, [], [al]));
      });
      if ((bn.other || []).length) {
        host.appendChild(group('other books you hold', 'a seat on the book, not on its namespace — or in no namespace',
                               bn.other, function (bk) { return bk.why || ''; }));
      }
      if ((bn.unread || []).length) {
        host.appendChild(group('namespace not known', 'no record says which namespace these books are in',
                               bn.unread, function (bk) {
                                 if (bk.why === 'its channel is not known') return bk.why;      // a missing record, not the chain
                                 return bk.why && bk.why !== bn.note ? 'the chain could not be read for this book: ' + bk.why : '';
                               }));
      }
      // what was SHARED with you and is not held: shown apart, so the listing never implies possession
      var off = h.offered || {};
      var ob = $('offered-body'), any = false;
      ob.textContent = '';
      (off.books || []).forEach(function (b) {
        if (b.held) return;
        any = true;
        var row = document.createElement('p'); row.className = 'note mono';
        row.appendChild(document.createTextNode('book '));
        row.appendChild(chip('not held', 'pending'));
        row.appendChild(document.createTextNode(' ' + (b.purpose ? b.purpose + ' · ' : '') + b.book_uuid +
                                                (b.channel_id != null ? ' · ch' + b.channel_id : '')));
        ob.appendChild(row);
      });
      $('offered').hidden = !any;
      $('offered-mail').href = '/mailbox/' + encodeURIComponent(current);
    });
  }

  // THE STATUS CHECK: every `pollSeconds` (the archive's setting; 0 = off) the table is re-read quietly, but
  // only while some ask is still OPEN — each read is a shallow clone of the request book. `seen` remembers
  // each ask's last state so a pending → settled transition raises the dialog exactly once.
  var pollTimer = null, pollSeconds = null, seen = null, anyOpen = false;

  function reqKey(e) { return e.uuid || e.path; }
  function reqState(e) {
    return e.settled ? 'settled'
         : e.status_source === 'live' || e.status_source === 'pending-anchor' ? 'open' : 'unknown';
  }

  function noticeSettled(list) {
    var before = seen, fresh = [];
    seen = {};
    list.forEach(function (e) {
      var k = reqKey(e), s = reqState(e);
      // a momentarily unreadable ask keeps what we last knew, or open → unknown → settled goes unsaid
      seen[k] = s === 'unknown' && before && before[k] ? before[k] : s;
      if (before && before[k] === 'open' && s === 'settled') fresh.push(e);
    });
    anyOpen = list.some(function (e) { return reqState(e) === 'open'; });
    if (fresh.length) showSettled(fresh);
  }

  function showSettled(list) {
    var d = $('request-done-dialog'), ul = $('request-done-list');
    if (!d.open) ul.textContent = '';          // still open from an earlier check: add to it, don't replace
    list.forEach(function (e) {
      var li = document.createElement('li');
      li.appendChild(chip(e.status, e.status === 'rejected' || e.status === 'failed' ? 'danger' : 'ok'));
      li.appendChild(document.createTextNode(' ' + e.kind + (e.target ? ' · ' + e.target : '') +
                                             (e.response ? ' — ' + e.response : '')));
      ul.appendChild(li);
    });
    var n = ul.children.length;
    $('request-done-title').textContent = n === 1 ? 'A request you filed was answered'
                                                  : n + ' requests you filed were answered';
    if (!d.open) d.showModal();
  }
  $('request-done-dialog').addEventListener('close', function () {
    if (this.returnValue === 'update' && current) select(current);
    this.returnValue = '';
  });

  function schedulePoll() {
    clearTimeout(pollTimer); pollTimer = null;
    if (pollSeconds === null) return;          // the setting has not been read yet
    var line = $('requests-poll');
    if (!pollSeconds) { line.textContent = 'automatic status check off — turn it on in request book settings'; return; }
    if (!anyOpen) { line.textContent = 'nothing pending · checks every ' + pollSeconds + ' s once you file an ask'; return; }
    line.textContent = 'checking pending asks every ' + pollSeconds + ' s';
    var want = current;
    pollTimer = setTimeout(function () {
      if (current !== want) return;
      if (document.hidden) { schedulePoll(); return; }   // a background tab does not clone for nobody
      loadRequests(true);
    }, pollSeconds * 1000);
  }

  function loadPoll() {
    var want = current;
    return fetch('/api/archives/' + encodeURIComponent(current) + '/request-poll').then(parse).then(function (r) {
      if (current !== want) return;
      if (!r.ok) { say('request-poll-form', r.j.error || 'could not read the check interval', true); return; }
      pollSeconds = r.j.seconds; $('request-poll-seconds').value = r.j.seconds;
      schedulePoll();
    }).catch(function () {});
  }

  // `quiet`: the status check's own re-read — no loading row, and a failed read keeps the table it had
  function loadRequests(quiet) {
    var tb = $('requests'), want = current;
    if (!quiet) loadingRow(tb, 4, 'reading the asks you have filed…');
    return fetch('/api/archives/' + encodeURIComponent(current) + '/requests').then(parse).then(function (r) {
      if (current !== want) return;
      if (!r.ok && quiet) { schedulePoll(); return; }
      var list = r.ok ? r.j : [];
      noticeSettled(list);
      schedulePoll();
      tb.textContent = '';
      list.forEach(function (e) {
        var tr = document.createElement('tr');
        tr.appendChild(td(e.filed_at || ''));
        tr.appendChild(td(e.kind));
        // THE HOST THE ASK WON, where there is one. `fulfil_link_domain` writes `{host, root_domain,
        // resource_id, dns_record_id}` into the leaf's `result` — the schema calls it "the requester's
        // window" — and it is the ONLY place the operator learns the name their service now answers on:
        // the delivered deployment record carries no host at all. Without this the row reads `done` and
        // the operator goes looking through their mailbox for a name they were already told.
        var targetCell = td(e.target);
        var bound = e.result && e.result.host;
        if (bound) {
          var a = document.createElement('a');
          a.className = 'hash';
          a.href = 'https://' + bound;
          a.target = '_blank';
          a.rel = 'noopener noreferrer';
          a.textContent = bound;
          targetCell.appendChild(document.createTextNode(' → '));
          targetCell.appendChild(a);
        }
        tr.appendChild(targetCell);
        var live = e.status_source === 'live';
        // an ask still inside its anchoring window is not UNKNOWN — the room recorded it and is
        // counting down to the anchor on the foot bar. Calling that "not read back" reads as a fault
        // about a filing the operator made seconds ago.
        var pendingAnchor = e.status_source === 'pending-anchor';
        tr.appendChild(td(chip(live ? e.status
                               : pendingAnchor ? 'filed · anchoring'
                               : 'unknown (not read back)',
                               live && e.status === 'done' ? 'ok'
                               : live && e.status === 'rejected' ? 'danger'
                               : live || pendingAnchor ? '' : 'warn')));
        tb.appendChild(tr);
      });
    }).catch(function (e) { errorRow(tb, 4, 'Could not read your requests: ' + String((e && e.message) || e)); });
  }

  // Filing is the slowest act on this page — a kilai push into the request book and a real chain anchor,
  // seconds of it — so the submit button wears the spinner and the form's own note says what is
  // happening, then what happened. Reported INLINE and never with alert(): an embedded browser pane does
  // not show alert() at all, so a refusal (the most informative thing the server says) looked to the
  // operator like the button doing nothing. That was a live report, not a theory.
  // say(): the ONE place an outcome or a refusal is written into a form's note. `form` is the form's id;
  // its note is `<form>-note` or, for a `…-form` id, the `…-note` beside it (`request-form` → `request-note`).
  // `tone` is `true` for a refusal or a class name (`ok`). THERE WAS A SECOND `say(el, msg, cls)` in this
  // file: function declarations hoist and the later one wins, so every element-form call silently
  // resolved `$(element + '-note')` to null and wrote nothing — a refusal the page claimed to show.
  function say(form, msg, tone) {
    var box = $(form + '-note') || $(form.replace(/-form$/, '-note'));
    if (!box) return;
    box.textContent = msg || '';
    box.className = 'note mono' + (tone === true ? ' danger' : tone ? ' ' + tone : '');
    box.hidden = !msg;
  }
  function wire(formId, path, after, opts) {
    opts = opts || {};
    var form = $(formId), btn = window.busy.submitOf(form);
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      say(formId, opts.label || 'filing…', false);
      window.busy.wrap(btn, fetch('/api/archives/' + encodeURIComponent(current) + path,
                                  { method: 'POST', body: new FormData(e.target) }).then(parse),
                       { label: opts.label })
        .then(function (r) {
          if (!r.ok) { say(formId, r.j.error || r.j.detail || 'refused', true); return; }
          // not every wired form FILES something — the request-book form just records coordinates, and
          // "filed  · ok" with an empty uuid and a double space was the giveaway
          say(formId, r.j.uuid ? ('filed ' + r.j.uuid.slice(0, 8) + ' · ' + (r.j.push || 'ok'))
                               : (opts.done || 'saved'), false);
          after(r);
        })
        .catch(function (err) { say(formId, String((err && err.message) || err), true); });
    });
  }


  // the request form shows only the fields the chosen kind can use. The kinds it files are namespace and book
  // asks (create_book, create_namespace, grant_balance, archive, activate); the old project asks and the
  // discovery ask are no longer filed from here — the room still READS them in the history and inbox.
  // The closed vocabulary comes from the validators that will refuse anything else, so the form can never
  // drift from what build_request accepts
  // one uuid shape for every form that has to tell a uuid from a name
  var UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
  // a namespace path as the archivist names one (app_registry.validate_namespace_path): /seg[/seg…], at most 8,
  // lowercase [a-z0-9-], none all digits — checked here so a typo is refused before the chain is dialled
  var NS_PATH = /^(\/(?![0-9]+(\/|$))[a-z0-9][a-z0-9-]*){1,8}$/;
  var NS_SHAPE = 'a namespace is a path like /team or /team/events — lowercase letters, digits and dashes';
  // /n/ pages link here with ?ask=<kind>&namespace=<path> ("New namespace", "New book"): the form
  // opens on that kind with the namespace filled in, and nothing is filed until the person submits it
  function prefillFromLink() {
    var q = new URLSearchParams(location.search), ask = q.get('ask'), ns = q.get('namespace') || '';
    var f = $('request-form');
    if (!ask || !f) return;
    var opt = Array.prototype.filter.call(f.kind.options, function (o) { return o.value === ask && !o.disabled; })[0];
    if (!opt) return;
    f.kind.value = ask;
    if (ask === 'create_book') $('req-cb-namespace').value = ns;
    if (ask === 'create_namespace') $('req-cn-path').value = ns && ns !== '/' ? ns.replace(/\/+$/, '') + '/' : '/';
    // the Archived tab's "Activate" (archived.js): the book or namespace is filled in, the reason is the person's
    if (LC_KINDS.indexOf(ask) >= 0) {
      $('req-lc-scope').value = q.get('scope') === 'namespace' ? 'namespace' : 'book';
      $('req-lc-key').value = q.get('key') || '';
    }
    syncRequestForm();
    f.scrollIntoView({ block: 'start' });
  }

  var CB = ['req-cb-label', 'req-cb-namespace', 'req-cb-purpose'];
  var CN = ['req-cn-path', 'req-cn-display'];
  // archive / activate a BOOK or a NAMESPACE (organization plan O17, archivist R3): target = the book uuid or the
  // namespace path; params exactly {scope, book_uuid | path, reason}
  var LC_KINDS = ['archive', 'activate'];
  var LC = ['req-lc-scope', 'req-lc-key', 'req-lc-reason'];
  // D7: a book in a namespace may belong to no project — but only where the vendored validator accepts it.
  // The vocabulary asks the validator; until it says yes, the project stays required on this form.
  var cbProjectOptional = false;
  // the namespaces records have named on THIS archive: the pickers' choices (a typed path is still accepted)
  window.rrLoadNamespaceChoices = function (archive) {
    fetch('/api/requests/vocabulary?archive=' + encodeURIComponent(archive)).then(parse).then(function (r) {
      var list = $('req-ns-list'); list.textContent = '';
      ((r.ok && r.j.namespaces) || []).forEach(function (ns) {
        var o = document.createElement('option'); o.value = ns; list.appendChild(o);
      });
    }).catch(function () {});
  };
  fetch('/api/requests/vocabulary').then(parse).then(function (r) {
    if (!r.ok) return;
    cbProjectOptional = r.j.create_book_project_optional === true;
    // create_namespace is offered only when the validator that will judge it knows the kind
    var cnOpt = $('req-kind-create-namespace');
    var knowsCn = (r.j.kinds || []).indexOf('create_namespace') >= 0;
    cnOpt.hidden = !knowsCn; cnOpt.disabled = !knowsCn;
    // archive / activate, likewise: only when the vendored validator knows them (archivist R3)
    [['archive', 'req-kind-archive'], ['activate', 'req-kind-activate']].forEach(function (k) {
      var knows = (r.j.kinds || []).indexOf(k[0]) >= 0;
      $(k[1]).hidden = !knows; $(k[1]).disabled = !knows;
    });
    syncRequestForm();
    prefillFromLink();
  }).catch(function () {});

  function syncRequestForm() {
    var f = $('request-form'), kind = f.kind.value;
    var cb = kind === 'create_book', gb = kind === 'grant_balance', cn = kind === 'create_namespace';
    var lc = LC_KINDS.indexOf(kind) >= 0;
    var target = $('req-target'), params = $('req-params');
    // `hidden` is presentational — only `disabled` keeps a control OUT of the submission, and a field
    // the chosen kind cannot use must not ride in a governance record even inertly
    function show(node, on) { node.hidden = !on; node.disabled = !on; }
    show(target, false);                       // every kind here derives its target from its own fields
    CB.forEach(function (id) { show($(id), cb); });
    show($('req-gb-mai'), gb); $('req-gb-mai').required = gb;
    $('req-amount').disabled = !gb;            // machine-filled from the MAI field on submit; never typed
    CN.forEach(function (id) { show($(id), cn); });
    LC.forEach(function (id) { show($(id), lc); $(id).required = lc; });
    $('req-lc-note').hidden = !lc;
    ['req-cn-sealed', 'req-cn-admin'].forEach(function (id) { $(id).disabled = !cn; });
    ['req-cn-sealed-row', 'req-cn-admin-row', 'req-cn-note'].forEach(function (id) { $(id).hidden = !cn; });
    $('req-cn-path').required = cn; $('req-cn-display').required = cn;
    $('req-cb-label').required = cb;
    $('req-cb-namespace').required = cb;      // a book is placed by its namespace; there is no project to name
    $('req-cb-noproject-note').hidden = !(cb && cbProjectOptional);
    $('req-cb-project-required-note').hidden = !(cb && !cbProjectOptional);
    // "Connect it to the drive" only where it can mean something: a drive is set and connect_drive is known
    var drv = cb && !!driveInfo.url && driveInfo.connect;
    $('req-cb-drive-row').hidden = !drv; $('req-cb-drive').disabled = !drv; $('req-cb-drive-note').hidden = !drv;
    if (!drv) $('req-cb-drive').checked = false;
    // `params` is the PAYLOAD, not an input this kind cannot use: the form fills it from the kind's own
    // fields, so it is hidden but must stay ENABLED — a disabled control is left out of the FormData.
    params.hidden = true; params.disabled = false;
    target.required = false;
    target.placeholder = kind === 'message' ? 'subject' : kind === 'grant_read' || kind === 'grant_write' ? 'book uuid to read/write' : 'target';
    params.placeholder = kind === 'message' ? 'params JSON — {"body": "your message"}' : 'params JSON (optional)';
  }
  $('request-form').kind.addEventListener('change', syncRequestForm);
  syncRequestForm();
  $('request-form').addEventListener('submit', function (e) {
    var f = e.target;
    if (f.kind.value === 'grant_balance') {
      var mai = f.gb_mai.value.trim(), plancks = window.mai.toPlancks(mai);
      var mine = ($('req-identity').dataset.address || '').trim();
      function stop(msg) { e.preventDefault(); e.stopImmediatePropagation(); say('request-form', msg, true); }
      if (!plancks) return stop('how many MAI — a number above nothing, such as 2 or 0.5 (at most 12 decimal places)');
      if (!mine) return stop('this room has no address for you on this archive yet — finish joining first');
      f.amount.value = plancks; f.amount.disabled = false;
      f.target.value = mine; f.target.disabled = false;
      f.gb_mai.disabled = true;
      setTimeout(function () { f.amount.value = ''; syncRequestForm(); }, 0);
      return;
    }
    if (f.kind.value === 'create_book') {
      // the NAME is the subject (target); the NAMESPACE is where the book goes (params.namespace). No project is
      // named: projects are replaced by namespaces. The drive box adds `drive: true`. Only what was chosen is sent,
      // and the knob fields leave the submission. An archive whose validator still demands a project
      // (`cbProjectOptional` false) is told so rather than filed a book it would refuse.
      var bookName = f.cb_label.value.trim(), purpose = f.cb_purpose.value.trim(), cq = {};
      var cbNs = f.cb_namespace.value.trim();
      function cbRefuse(msg) { e.preventDefault(); e.stopImmediatePropagation(); say('request-form', msg, true); }
      if (!bookName) return cbRefuse('a new book needs a name — it is the subject of the ask');
      if (!cbNs) return cbRefuse('a new book names the namespace it goes in — e.g. /team');
      if (!NS_PATH.test(cbNs)) return cbRefuse(NS_SHAPE);
      if (!cbProjectOptional) return cbRefuse('this archive still asks every book for a project, which this room no longer files — ask your custodian to update the archive');
      cq.namespace = cbNs;
      if (purpose) cq.purpose = purpose;
      if (!$('req-cb-drive').disabled && $('req-cb-drive').checked) {
        // a book on mnemdrive is an ask in someone's name: the room checks it is still the one this page read
        if (!$('req-identity').value) {
          e.preventDefault(); e.stopImmediatePropagation();
          say('request-form', 'could not tell which identity this room acts as — reload the page, then ask again', true);
          return;
        }
        cq.drive = true;
      }
      f.params.value = JSON.stringify(cq); f.target.value = bookName; f.target.disabled = false;
      CB.forEach(function (id) { $(id).disabled = true; }); $('req-cb-drive').disabled = true;
      setTimeout(function () { f.params.value = ''; $('req-cb-drive').checked = false; syncRequestForm(); }, 0);
      return;
    }
    if (f.kind.value === 'create_namespace') {
      // target = the new path; params are EXACTLY {display, sealed, admin} — the validator's closed set
      var cnPath = f.cn_path.value.trim(), cnName = f.cn_display.value.trim();
      function cnRefuse(msg) { e.preventDefault(); e.stopImmediatePropagation(); say('request-form', msg, true); }
      if (!NS_PATH.test(cnPath)) return cnRefuse(NS_SHAPE);
      if (!cnName) return cnRefuse('a namespace needs a name people read — e.g. Team events');
      f.params.value = JSON.stringify({ display: cnName, sealed: $('req-cn-sealed').checked, admin: $('req-cn-admin').checked });
      f.target.value = cnPath; f.target.disabled = false;
      CN.forEach(function (id) { $(id).disabled = true; });
      $('req-cn-sealed').disabled = true; $('req-cn-admin').disabled = true;
      setTimeout(function () { f.params.value = ''; $('req-cn-sealed').checked = false; $('req-cn-admin').checked = false; syncRequestForm(); }, 0);
      return;
    }
    if (LC_KINDS.indexOf(f.kind.value) >= 0) {
      // target = the book uuid or the namespace path; params EXACTLY {scope, book_uuid | path, reason} — the
      // validator's closed set. The reason is kept in the history and the namespace's members read it.
      var lcScope = f.lc_scope.value, lcKey = f.lc_key.value.trim(), lcWhy = f.lc_reason.value.trim();
      function lcRefuse(msg) { e.preventDefault(); e.stopImmediatePropagation(); say('request-form', msg, true); }
      if (lcScope === 'book' && !UUID.test(lcKey)) return lcRefuse('name the book by its uuid');
      if (lcScope === 'namespace' && !NS_PATH.test(lcKey)) return lcRefuse(NS_SHAPE);
      if (!lcWhy) return lcRefuse('say why — the reason is kept, and the namespace\'s members read it');
      if (lcWhy.length > 500) return lcRefuse('a reason is at most 500 characters');
      var lcParams = { scope: lcScope, reason: lcWhy };
      if (lcScope === 'book') lcParams.book_uuid = lcKey; else lcParams.path = lcKey;
      f.params.value = JSON.stringify(lcParams);
      f.target.value = lcKey; f.target.disabled = false;
      LC.forEach(function (id) { $(id).disabled = true; });
      setTimeout(function () { f.params.value = ''; syncRequestForm(); }, 0);
      return;
    }
  }, true);   // capture: the DOM dispatches the target node in BOTH passes and filters by the capture
              // flag, so this runs before wire()'s bubbling handler reads the FormData — by spec, not
              // by registration order
  // `continued_from`: the server found this exact question already SETTLED and filed it anew IN REPLY
  // TO that one — the thread continues rather than overwriting a decision. Said out loud, because the
  // ask then lands under a DIFFERENT uuid than the one the operator was looking at.
  function continued(r) {
    var from = r && r.j && r.j.continued_from;
    return from ? ' — filed as a new question continuing ' + String(from).slice(0, 8) + '…' : '';
  }
  wire('request-form', '/requests', function (r) {
    // the custodian decides — say so, so the operator does not wait at the page for an answer that
    // arrives in the mailbox. The ask is DURABLE here and its anchor is scheduled, not done: the foot
    // bar carries that half, and `rr-filed` sends it to look now instead of on its next poll.
    say('request-form', 'filed ' + String((r.j && r.j.uuid) || '').slice(0, 8) +
        ' — your custodian decides; their answer arrives in your mailbox' + continued(r), 'ok');
    window.dispatchEvent(new Event('rr-filed'));
    loadRequests();
  }, { label: 'filing…', note: 'request-note', done: 'filed' });
  // correspondence: subject is the ask's target, the body rides in params — the CLI's own shape for
  // `--kind message`. Captured BEFORE wire() reads the FormData, like the request form's own handlers.
  $('message-form').addEventListener('submit', function (e) {
    var f = e.target;
    f.target.value = f.subject.value.trim(); f.params.value = JSON.stringify({ body: f.body.value.trim() });
    f.subject.disabled = true; f.body.disabled = true;
    setTimeout(function () { f.subject.disabled = false; f.body.disabled = false; f.params.value = ''; f.target.value = ''; }, 0);
  }, true);
  wire('message-form', '/requests', function (r) {
    say('message-form', 'sent ' + String((r.j && r.j.uuid) || '').slice(0, 8) +
        ' — your custodian reads it; the reply arrives in your mailbox' + continued(r), 'ok');
    $('message-form').body.value = ''; $('message-form').subject.value = '';
    loadRequests();
  }, { label: 'sending…' });
  wire('request-book-form', '/request-book', function () { loadRequests(); },
       { label: 'saving…', note: 'request-book-note', done: 'request book set' });
  wire('request-poll-form', '/request-poll', function (r) {
    pollSeconds = r.j.seconds;
    say('request-poll-form', pollSeconds ? 'saved — pending asks are checked every ' + pollSeconds + ' s'
                                         : 'saved — automatic status check off', 'ok');
    schedulePoll();
  }, { label: 'saving…' });
  loadArchives();
  loadVaultArchives();
})();
