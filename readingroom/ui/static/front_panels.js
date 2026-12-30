// The front page's Waiting and Settings. Waiting is drawn from what this computer knows. Settings is a list of closed
// sections: each reads when it is opened, and not before. A request is filed only by the form's own button.
(function () {
  'use strict';
  var F = window.rrFront, M = window.rrFrontModel, el = F.el, enc = encodeURIComponent;
  function p(text, cls) { return el('p', { class: cls || 'note', text: text }); }
  function link(href, text) { return el('a', { href: href, text: text }); }
  function when(at) {
    if (at == null || at === '') return '';
    var d = new Date(typeof at === 'number' ? at * 1000 : at);
    return isNaN(d.getTime()) ? String(at) : d.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
  }
  function form(fields) { var fd = new FormData(); Object.keys(fields).forEach(function (k) { if (fields[k] != null) fd.append(k, fields[k]); }); return { method: 'POST', body: fd }; }
  function room(path, opts) {          // a question about this computer, not about one archive
    return fetch(path, opts).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) { return { ok: r.ok, j: r.ok ? j : { error: j.error || 'The room answered HTTP ' + r.status + '.' } }; });
    }).catch(function () { return { ok: false, j: { error: 'Your Reading Room did not answer. It may have been closed.' } }; });
  }

  // what kinds of request are called, for a person
  var ASKS = { create_book: 'A new book', create_namespace: 'A new namespace', grant_balance: 'MAI', archive: 'Archive', activate: 'Make active again',
               grant_read: 'To read a book', grant_write: 'To write to a book', deploy_service: 'To run a service', link_domain: 'A web address',
               message: 'A message', connect_drive: 'mnemdrive', connect_book: 'Access to a book', discover: 'What you may join' };
  function askName(kind) { return ASKS[kind] || String(kind || 'A request').replace(/_/g, ' '); }

  // ---------------------------------------------------------------- Waiting
  F.panels.waiting = function (host) {
    var keyRows = el('div');        // kept from one drawing to the next: trying two keys can take minutes
    function draw() {
      var v = F.view(), w = v.waiting, A = F.archive(), was = host.querySelector('details[open]');
      host.textContent = '';
      host.appendChild(el('h1', { text: 'Waiting' }));
      section(host, 'Not saved yet', w.unsaved.map(function (u) {
        return row(link('/review/' + enc(A) + '/' + enc(u.book), u.label), u.readable === false ? 'Could not be read' : u.count + (u.count === 1 ? ' file' : ' files'),
                   'Look at them, then save them to the archive.', 'unsaved');
      }));
      section(host, 'Answers for you', w.answers.map(function (m) {
        var note = el('span', { class: 'note', role: 'status' }), b = F.button('Mark as read', function () {
          window.busy.wrap(b, F.api('/mailbox/read', form({ uuids: m.uuid, lane: m.lane || '' }))).then(function (r) {
            if (r.ok) F.redraw().then(function () { host.focus({ preventScroll: true }); }); else note.textContent = ' ' + r.j.error;
          });
        });
        return row(link('/mailbox/' + enc(A), m.title || askName(m.kind)), when(m.at), el('span', {}, [m.preview ? m.preview + ' ' : null, m.uuid ? b : null, note]));
      }));
      var keys = el('div');
      if ((v.different_keys || []).length) {
        keys.appendChild(p(window.rrGrantWords.differentWords(v.different_keys, true)));
        keys.appendChild(keyRows);
        window.rrKeySwitch.show(keyRows, A, v.different_keys, function () { F.look(true); });
      }
      if ((v.v1_grants || []).length) keys.appendChild(p(window.rrGrantWords.v1Words(v.v1_grants)));
      if (keys.firstChild) { host.appendChild(el('h2', { text: 'Keys to look at' })); host.appendChild(keys); }
      section(host, 'With your custodian', w.asks.map(function (a) {
        return row(a.label || askName(a.kind) + (a.target ? ': ' + a.target : ''), statusWords(a), 'Asked ' + (when(a.filed_at) || 'earlier') + '. Your custodian decides.');
      }));
      if (!host.querySelector('h2')) host.appendChild(p(v.read_once && !v.error && !v.problems.length ? 'Nothing is waiting.' : 'Nothing that this room knows of. Not everything could be read.'));
      if (w.settled.length) {
        host.appendChild(el('details', { class: 'f-details', open: !!was }, [el('summary', { text: 'Answered requests' }), el('ul', { class: 'f-rows' }, w.settled.map(settledRow))]));
      }
      host.appendChild(el('p', { class: 'note' }, [link('/mailbox/' + enc(A), 'All your messages')]));
    }
    var drawn = '';
    function shown() { var v = F.view(); return JSON.stringify([v.waiting, v.different_keys, v.v1_grants, v.read_once, !!v.error, v.problems.length]); }
    draw(); drawn = shown();
    F.onView = function () {
      if (shown() === drawn) return;          // a look without news leaves the page, and the keyboard, alone
      var f = document.activeElement, inside = f !== host && host.contains(f);
      if (keyRows.contains(f)) return;        // drawn at the first look after the keyboard has left them
      drawn = shown();
      if (!inside) return draw();
      var name = f.tagName === 'SUMMARY' ? 'details summary' : null;
      draw();                                 // the keyboard stays on this page, on the same line where there is one
      (name && host.querySelector(name) || host).focus({ preventScroll: true });
    };
  };
  function section(host, title, rows) {
    if (!rows.length) return;
    host.appendChild(el('h2', { text: title })); host.appendChild(el('ul', { class: 'f-rows' }, rows));
  }
  function row(name, state, more, cls) {
    return el('li', {}, [el('span', { class: 'name' }, [name]), el('span', { class: 'state ' + (cls || ''), text: state }), more ? el('div', { class: 'more' }, [more]) : null]);
  }
  function statusWords(a) {
    return a.status === 'pending' ? 'Waiting for an answer' : a.status === 'in_progress' ? 'Being done' : a.status === 'anchoring' ? 'Being sent'
      : a.status === 'done' ? 'Done' : a.status === 'rejected' ? 'Refused' : a.status === 'failed' ? 'It failed'
      : a.status === 'answered' ? 'Answered' : a.status === 'closed' ? 'Closed' : 'Not read back yet';
  }
  function settledRow(a) {
    var host = /^[a-z0-9.-]+$/i.test(a.host || '') ? el('a', { href: 'https://' + a.host, target: '_blank', rel: 'noopener noreferrer', text: a.host }) : null;
    return row(a.label || askName(a.kind) + (a.target ? ': ' + a.target : ''), statusWords(a), el('span', {}, [host, host && a.response ? ' ' : null, a.response ? String(a.response) : null, !host && !a.response ? 'Asked ' + when(a.filed_at) : null]));
  }

  // ---------------------------------------------------------------- Settings: closed sections
  F.panels.settings = function (host) {
    var at = F.at(), fill = F.prefill;
    F.prefill = null;
    host.appendChild(el('h1', { text: 'Settings' }));
    [['you', 'You in this archive', you], ['computer', 'This computer and its mailbox', computer], ['archives', 'Other archives on this computer', vault],
     ['door', 'How this room reaches the chain', door], ['archived', 'Archived books and namespaces', archived],
     ['request', 'File a request by hand', function (b) { return ask(b, fill); }], ['message', 'Write to your custodian', function (b) { return ask(b, { ask: 'message' }); }],
     ['requestbook', 'Where your requests are kept', requestBook], ['more', 'More pages', more]].forEach(function (s) {
      var body = el('div', { class: 'f-set' }), d = el('details', { class: 'f-details', id: 'f-set-' + s[0] }, [el('summary', { text: s[1] }), body]);
      // read again when it is opened again, if it could not be read
      function open() { if (d.open && (!body.firstChild || body.querySelector('[data-unread]'))) s[2](body); }
      d.addEventListener('toggle', open);
      host.appendChild(d);
      if (at.folder === s[0] || (fill && s[0] === 'request')) { d.open = true; open(); d.scrollIntoView({ block: 'nearest' }); }
    });
  };
  // the request form, filled in, on the page that is open: nothing else on it is touched
  function fillIn(fill) {
    var d = document.getElementById('f-set-request');
    if (!d) { F.prefill = fill; F.go({ path: F.at().path, panel: 'settings', folder: 'request' }); return; }
    ask(d.querySelector('.f-set'), fill);
    d.open = true; d.scrollIntoView({ block: 'start' });
    d.querySelector('summary').focus({ preventScroll: true });
  }
  F.fillIn = fillIn;
  function unread(host, why, again) {
    host.appendChild(el('p', { class: 'note danger', 'data-unread': true, text: why }));
    if (again) host.appendChild(el('p', {}, [F.button('Try again', again)]));
  }
  // a section's read: a line while it runs, then what it found, or why not
  function reading(host, promise, draw, again) {
    host.textContent = ''; host.appendChild(window.busy.node('Reading…'));
    return promise.then(function (r) {
      host.textContent = '';
      if (!r.ok) { unread(host, 'This could not be read: ' + r.j.error, again); return; }
      draw(r.j);
    });
  }

  function you(host) {
    var A = F.archive();
    reading(host, room('/api/join/' + enc(A) + '/state'), function (st) {
      host.appendChild(el('p', {}, ['You are ', el('strong', { text: String(st.identity || 'nobody yet').split('--')[0] }), '. ', st.step && st.step !== 'done' ? link('/join?archive=' + enc(A), 'Go on with the join') : null]));
      if (st.address) host.appendChild(el('p', {}, ['Your address: ', window.chainText.address(st.address)]));
      var out = el('span', { class: 'note', role: 'status' }), b = F.button('Check that others can write to you', function () {      // this one asks the chain
        window.busy.wrap(b, room('/api/join/' + enc(A) + '/principal-channel')).then(function (r) {
          out.textContent = ' ' + (!r.ok ? r.j.error : !r.j.known ? 'Could not check' + (r.j.note ? ': ' + r.j.note : '.') : r.j.set ? 'They can: your own book is on channel ' + r.j.channel + '.' : 'They cannot yet. ' + (r.j.note || 'Tell your custodian.'));
        });
      });
      host.appendChild(el('p', {}, [b, out]));
      host.appendChild(el('p', {}, [link('/profile/' + enc(A), 'Your profile'), ' · ', link('/me/' + enc(A) + '/machines', 'Your machines'), ' · ', link('/settings', 'Your addresses'), ' · ', link('/room/' + enc(A), 'Your lists and starred books')]));
    }, function () { you(host); });
  }

  function computer(host) {
    var A = F.archive(), box = el('section', { 'aria-label': 'This computer’s mailbox' }), out = el('span', { class: 'note', role: 'status' });
    host.textContent = ''; host.appendChild(box);
    window.rrMachineMail.mount(box).load(A).then(function (r) {
      if (!r) return;
      if (!r.ok) { var said = el('div'); unread(said, 'This computer’s mailbox could not be read: ' + r.j.error, function () { computer(host); }); host.insertBefore(said, box); }
      else if (box.hidden) host.insertBefore(p('Nothing to set up for this computer’s mailbox.'), box);
    });
    var b = F.button('Look for machines waiting to be let in', function () {
      window.busy.wrap(b, F.api('/machines/waiting')).then(function (r) {
        out.textContent = ' ' + (!r.ok ? r.j.error : r.j.state !== 'answered' ? 'It could not be read' + (r.j.note ? ': ' + r.j.note : '.') : r.j.count ? r.j.count + ' waiting. Open “Your machines” to let them in.' : 'None is waiting.');
      });
    });
    host.appendChild(el('p', {}, [b, out]));
    host.appendChild(el('p', {}, [link('/me/' + enc(A) + '/machines', 'Your machines')]));
  }

  function vault(host, first) {
    reading(host, room('/api/vault/archives'), function (j) {
      if (first && j.archives.length) host.appendChild(el('h2', { text: 'On this computer' }));
      if (!first && !j.archives.length) host.appendChild(p('Every archive this computer holds is already in the list at the top left.'));
      j.archives.forEach(function (a) {
        a.identities.forEach(function (v) {
          var note = el('span', { class: 'note', role: 'status', text: ' ' + (a.local ? 'runs on this computer' : a.endpoints_known ? 'hosted' : 'its address is not known yet') });
          var b = F.button('Add ' + a.archive + ' as ' + v.label, function () {
            var aside = v.status && v.status !== 'active';        // one that was set aside is taken back only on purpose
            if (aside && !window.confirm(v.label + ' was set aside on this computer (' + v.status + '). Add it anyway?')) return;
            window.busy.wrap(b, room('/api/archives/' + enc(a.archive) + '/identities/adopt', form({ identity: v.identity, allow_retired: aside ? '1' : null }))).then(function (r) {
              if (r.ok) location.href = '/front/' + enc(a.archive); else note.textContent = ' ' + r.j.error;
            });
          });
          host.appendChild(el('p', {}, [b, note]));
        });
      });
    }, function () { vault(host, first); }).then(function () { if (!first) host.appendChild(el('p', {}, [link('/join', 'Join another archive')])); });
  }
  F.noArchive = function (body) {      // a room with no archive yet
    vault(body.appendChild(el('div')), true);
    pages(body.appendChild(el('div', {}, [el('h2', { text: 'Other pages' })])), ANYWHERE);
  };

  function door(host) {
    return reading(host, F.api('/settings'), function (d) {
      var note = el('p', { class: 'note', role: 'status', text: 'In use: ' + (d.chain_door === 'rpc' ? 'the node' : 'the relay') + (d.explicit ? '.' : ', the usual one here.') + (d.rpc_private ? ' The node’s address works only inside its own network.' : '') });
      var set = el('fieldset', {}, [el('legend', { class: 'sr-only', text: 'How this room reaches the chain' })]);
      [['relay', 'The relay', d.relay_url, d.relay_url && !d.relay_token ? 'You have no token for it yet, so reading will be refused.' : null], ['rpc', 'The node itself', d.rpc, null]].forEach(function (o) {
        var i = el('input', { type: 'radio', name: 'chain_door', value: o[0], disabled: !o[2] });
        i.checked = d.chain_door === o[0];
        i.addEventListener('change', function () {
          window.busy.wrap(set, F.api('/settings', form({ chain_door: o[0] }))).then(function (r) {
            if (!r.ok) { note.textContent = r.j.error; note.className = 'note danger'; set.querySelector('[value=' + d.chain_door + ']').checked = true; return; }
            door(host).then(function () { var now = host.querySelector('input:checked'); if (now) now.focus(); });
            F.look(true);
          });
        });
        set.appendChild(el('div', {}, [el('label', {}, [i, ' ' + o[1] + ' ', el('span', { class: 'mono note', text: o[2] || 'this archive has none' })]), o[3] ? p(o[3]) : null]));
      });
      host.appendChild(set); host.appendChild(note);
    }, function () { door(host); });
  }

  function archived(host) {
    var at = F.at();
    reading(host, F.api('/front/archived?path=' + enc(at.path)), function (d) {
      host.appendChild(p(at.path === '/' ? 'In all of ' + F.archive() + '.' : 'Under ' + window.rrFrontModel.where(at.path) + '.'));
      var rows = (d.namespaces || []).map(function (n) { return archivedRow('namespace', n.path, window.rrFrontModel.where(n.path), n, n.activate); })
        .concat((d.books || []).map(function (b) { return archivedRow('book', b.uuid, b.label || b.uuid, b, true); }));
      if (rows.length) host.appendChild(el('ul', { class: 'f-rows' }, rows)); else if (!d.note && !(d.unread || []).length) host.appendChild(p('Nothing is archived here.'));
      if ((d.unread || []).length) unread(host, 'What is archived could not be read yet in: ' + d.unread.map(window.rrFrontModel.where).join(', ') + '.');
      if (d.note) host.appendChild(p(d.note));
    }, function () { archived(host); });
  }
  function archivedRow(scope, key, name, a, may) {
    var open = scope === 'book' ? link('/browse/' + enc(F.archive()) + '/' + enc(key), name) : link('/n/' + enc(F.archive()) + key.split('/').map(enc).join('/'), name);
    var b = may ? F.button('Make active again…', function () {       // opens the form, filled in; nothing is filed from here
      fillIn({ ask: 'activate', scope: scope, key: key });
    }) : null;
    return row(open, a.archived_at ? 'Archived ' + when(a.archived_at) : 'Archived', el('span', {}, [(scope === 'book' && a.namespace ? 'In ' + a.namespace + (a.channel == null ? '' : ', channel ' + a.channel) + '. ' : '') + (a.reason || 'No reason was recorded.') + ' ', b]));
  }

  function requestBook(host) {
    reading(host, F.api('/request-book'), function (d) {
      var book = el('input', { name: 'book', required: true, 'aria-label': 'Book', placeholder: 'book', value: d.book || d.uuid || '' });
      var ch = el('input', { name: 'channel', required: true, inputmode: 'numeric', 'aria-label': 'Channel', placeholder: 'channel', value: d.channel == null ? '' : d.channel });
      var note = el('span', { class: 'note', role: 'status' }), go = el('button', { class: 'secondary', text: 'Save' });
      var f = el('form', {}, [p('The book your requests go into. Your custodian tells you which; it rarely changes.'), book, ' ', ch, ' ', go, ' ', note]);
      f.addEventListener('submit', function (e) {
        e.preventDefault();
        window.busy.wrap(go, F.api('/request-book', form({ book: book.value.trim(), channel: ch.value.trim() }))).then(function (r) { note.textContent = r.ok ? 'Saved.' : r.j.error; });
      });
      host.appendChild(f);
      (d.candidates || []).forEach(function (c) { host.appendChild(p('Known here: ' + (c.label || 'request book') + ', ' + (c.uuid || c.book) + ', channel ' + c.channel)); });
      host.appendChild(p('This page looks for answers every minute while a request waits, and every 5 minutes otherwise.'));
    }, function () { requestBook(host); });
  }

  var ANYWHERE = [['/drafts', 'Drafts'], ['/making', 'Making'], ['/keep', 'Kept versions'], ['/settings', 'Your addresses'], ['/old', 'The old front page, until the next release']];
  function pages(host, list) { host.appendChild(el('ul', {}, list.map(function (x) { return el('li', {}, [link(x[0], x[1])]); }))); }
  function more(host) {
    var a = '/' + enc(F.archive());
    pages(host, ANYWHERE.slice(0, 3).concat([['/services', 'Services'], ['/feed' + a, 'Feed'], ['/over' + a, 'What changed'],
      ['/filed', 'What your AI has filed'], ['/start', 'Start a research session'], ['/inbox-automation', 'Inbox automation'], ['/usage' + a, 'Usage'], ['/nfts' + a, 'Your NFTs'],
      ['/n' + a, 'All namespaces on one page'], ['/n' + a + '/design', 'Design folders'], ['/wizards' + a, 'Set up namespaces with your chat'], ['/mailbox' + a, 'Mailbox'], ['/room' + a, 'Your lists'], ['/settings', 'Your addresses'],
      ['/old?archive=' + enc(F.archive()), 'The old front page, until the next release']]));
  }

  // ---------------------------------------------------------------- a request, by hand (and a message)
  var UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
  var NS = /^(\/(?![0-9]+(\/|$))[a-z0-9][a-z0-9-]*){1,8}$/, NS_SHAPE = 'A namespace is written like /team/events: small letters, digits and dashes.';
  // each kind: its fields [name, label, more], and what is sent for them: {target, params, amount} or a sentence saying what is wrong
  var KINDS = {
    create_book: { fields: [['name', 'Name of the book'], ['namespace', 'Namespace it goes in', { list: 'f-ns' }], ['purpose', 'What it is for', { optional: true }], ['drive', 'Connect it to mnemdrive', { box: true, only: 'drive' }]],
      make: function (v, c) {
        if (!NS.test(v.namespace)) return NS_SHAPE;
        if (!c.words.create_book_project_optional) return 'This archive still asks for a project with every book, which this room no longer files. Ask your custodian to update the archive.';
        return { target: v.name, params: Object.assign({ namespace: v.namespace }, v.purpose ? { purpose: v.purpose } : {}, v.drive ? { drive: true } : {}) };
      } },
    create_namespace: { fields: [['path', 'Its path', { list: 'f-ns' }], ['display', 'Its name'], ['sealed', 'Sealed: people above it do not get in by themselves', { box: true }], ['admin', 'Make me an admin of it', { box: true }]],
      make: function (v) { return NS.test(v.path) ? { target: v.path, params: { display: v.display, sealed: v.sealed, admin: v.admin } } : NS_SHAPE; } },
    grant_balance: { fields: [['mai', 'How many MAI', { inputmode: 'decimal' }]],
      make: function (v, c) {
        var n = window.mai.toPlancks(v.mai);
        return !n ? 'Write a number above nothing, such as 2 or 0.5.' : !c.address ? 'This room has no address for you in this archive yet. Finish joining first.' : { target: c.address, amount: n };
      } },
    grant_read: { fields: [['book', 'Which book', { book: true }]], make: function (v) { return UUID.test(v.book) ? { target: v.book } : 'Choose the book, or give its full number.'; } },
    grant_write: { fields: [['book', 'Which book', { book: true }]], make: function (v) { return UUID.test(v.book) ? { target: v.book } : 'Choose the book, or give its full number.'; } },
    deploy_service: { fields: [['name', 'Name of the service'], ['code', 'Its code book', { book: 'code' }], ['kind', 'Kind', { choose: 'service_kinds' }]],
      make: function (v, c) {
        var b = c.view.books[v.code];
        if (!/^[a-z]([a-z0-9-]{0,47}[a-z0-9])?$/.test(v.name)) return 'A service name starts with a letter and has only small letters, digits and dashes.';
        if (!b || b.kind !== 'code book' || b.channel == null) return 'Choose a code book this room knows the channel of.';
        if (!b.project_uuid) return 'This room does not know the project of that code book, and a service without it is never reported back to you. Ask your custodian to share it.';
        if (b.services_known === false) return 'What runs from that book could not be read, so a second one could be started by mistake. Press Refresh, or ask your custodian.';
        if (b.services.length) return 'A service already runs from that book: ' + b.services.map(function (s) { return s.service; }).join(', ') + '.';
        if (!v.kind) return 'Choose the kind of service.';
        return { target: v.name, params: { service_kind: v.kind, code_book: b.uuid, code_channel: b.channel, project_uuid: b.project_uuid } };
      } },
    link_domain: { fields: [['host', 'The first part of the address'], ['apex', 'Under', { choose: 'apexes' }], ['service', 'For which service', { choose: 'services' }]],
      make: function (v, c) {
        if (!/^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$/.test(v.host)) return 'Use small letters, digits and dashes.';
        if (!v.apex) return 'No web address has been shared with you. Ask your custodian which you may use.';
        if (!v.service && Object.keys(c.view.books).some(function (u) { return c.view.books[u].services_known === false; })) return 'Your services could not all be read, so none can be chosen. Press Refresh, or ask your custodian.';
        if (!v.service) return 'You have no service running that an address could lead to.';
        var h = v.host + '.' + v.apex;
        return { target: h, params: { host: h, resource_id: v.service, resource_kind: 'service', tier: 'testnet' } };
      } },
    archive: { life: true }, activate: { life: true },
    message: { fields: [['subject', 'Subject'], ['body', 'Your message', { long: true }]], make: function (v) { return { target: v.subject, params: { body: v.body } }; } },
  };
  ['archive', 'activate'].forEach(function (k) {
    KINDS[k].fields = [['scope', 'What', { choose: 'scopes' }], ['key', 'Its namespace path, or the book’s number'], ['reason', 'Why (your namespace’s members read it)', { max: 500 }]];
    KINDS[k].make = function (v) {
      if (v.scope === 'book' && !UUID.test(v.key)) return 'Give the book’s full number. It is in the book’s Details.';
      if (v.scope === 'namespace' && !NS.test(v.key)) return NS_SHAPE;
      var out = { scope: v.scope, reason: v.reason }; out[v.scope === 'book' ? 'book_uuid' : 'path'] = v.key;
      return { target: v.key, params: out };
    };
  });
  F.kinds = KINDS;

  function ask(host, fill) {
    var A = F.archive(), message = fill && fill.ask === 'message', n = host.asked = (host.asked || 0) + 1;
    host.textContent = ''; host.appendChild(window.busy.node('Reading…'));
    var none = { ok: true, j: {} };             // a message needs only to know who writes it
    Promise.all([message ? none : room('/api/requests/vocabulary?archive=' + enc(A)), F.api('/identities'), message ? none : room('/api/join/' + enc(A) + '/state'), message ? { ok: true, j: {} } : F.api('/drive?about=0')]).then(function (r) {
      if (n !== host.asked) return;           // another form was asked for since
      host.textContent = '';
      var bad = r.slice(0, 3).filter(function (x) { return !x.ok; })[0];
      if (bad || !r[1].j.active) { unread(host, bad ? 'The form cannot be shown: ' + bad.j.error : 'Choose who you are in this archive first, at the top of the page.', function () { ask(host, fill); }); return; }
      var c = { words: r[0].j, identity: r[1].j.active, address: r[2].j.address || '', drive: !!(r[3].ok && r[3].j.url && r[3].j.connect_supported), view: F.view() };
      draw(host, c, fill, message);
    });
  }
  function choices(c, which) {
    if (which === 'scopes') return [['book', 'A book'], ['namespace', 'A namespace']];
    if (which === 'service_kinds') return (c.words.service_kinds || []).map(function (k) { return [k, k]; });
    if (which === 'apexes') return ((c.view.offered || {}).apexes || []).map(function (a) { return [a, a]; });
    var out = [];
    Object.keys(c.view.books).forEach(function (u) { (c.view.books[u].services || []).forEach(function (s) { if (s.provider_ref) out.push([s.provider_ref, s.service || s.provider_ref]); }); });
    return out;
  }
  function draw(host, c, fill, message) {
    var known = Object.keys(KINDS).filter(function (k) { return k !== 'message' && (!c.words.kinds || c.words.kinds.indexOf(k) >= 0); });
    var kind = el('select', { 'aria-label': 'What you ask for' }, known.map(function (k) { return el('option', { value: k, text: ASKS[k] }); }));
    var box = el('div', { class: 'f-fields' }), note = el('p', { class: 'note', role: 'status' }), send = el('button', { text: message ? 'Send to your custodian' : 'File this request' });
    var inputs = {}, label = el('input', {}), why = el('textarea', { rows: 2 }), reply = el('input', {});
    function field(text, input) { return el('label', { class: 'f-field' }, [el('span', { text: text }), input]); }
    function paint() {
      box.textContent = ''; inputs = {};
      KINDS[message ? 'message' : kind.value].fields.forEach(function (f) {
        var o = f[2] || {}, i;
        if (o.only === 'drive' && !c.drive) return;
        if (o.box) { i = el('input', { type: 'checkbox', name: f[0] }); box.appendChild(el('label', { class: 'f-tick' }, [i, ' ' + f[1]])); inputs[f[0]] = i; return; }
        if (o.choose) { i = el('select', { name: f[0] }, choices(c, o.choose).map(function (x) { return el('option', { value: x[0], text: x[1] }); })); if (o.choose === 'service_kinds') i.value = 'worker'; }
        else if (o.book) i = el('select', { name: f[0] }, [el('option', { value: '', text: 'Choose a book' })].concat(Object.keys(c.view.books).filter(function (u) { return o.book === true || c.view.books[u].kind === 'code book'; })
          .map(function (u) { var b = c.view.books[u]; return el('option', { value: u, text: (b.label || 'A book') + ' (' + (b.place ? window.rrFrontModel.where(b.place) : 'no folder known') + ', ' + u.slice(0, 8) + ')' }); })));
        else i = el(o.long ? 'textarea' : 'input', { name: f[0], required: !o.optional, maxlength: o.max, list: o.list, inputmode: o.inputmode, rows: o.long ? 4 : null });
        inputs[f[0]] = i; box.appendChild(field(f[1] + (o.optional ? ' (if you like)' : ''), i));
      });
      // "in the place you came from", which the person can still change
      var here = F.at().path;
      if (!message && here !== '/') { set('namespace', here); set('path', here + '/'); }
    }
    function set(name, value) { if (inputs[name] && value) inputs[name].value = value; }
    kind.addEventListener('change', paint);
    if (fill && known.indexOf(fill.ask) >= 0) kind.value = fill.ask;
    paint();
    if (fill && !message) {
      set('namespace', fill.namespace); set('scope', fill.scope); set('key', fill.key); set('book', fill.key); set('code', fill.key);
      if (fill.ask === 'create_namespace') set('path', fill.namespace && fill.namespace !== '/' ? String(fill.namespace).replace(/\/+$/, '') + '/' : '/');
    }
    var f = el('form', { class: 'f-hand' }, [message ? null : field('What you ask for', kind), box,
      el('datalist', { id: 'f-ns' }, (c.words.namespaces || []).map(function (n) { return el('option', { value: n }); })),
      message ? null : field('A short name for this request (if you like)', label), message ? null : field('Why you ask, in your own words (if you like)', why),
      field('Answers an earlier request (its number, if any)', reply),
      p('You ask as ' + c.identity.split('--')[0] + '. Your custodian decides; the answer shows under Waiting.'), el('p', {}, [send]), note]);
    f.addEventListener('submit', function (e) {
      e.preventDefault();
      var v = {}, k = message ? 'message' : kind.value;
      Object.keys(inputs).forEach(function (n) { v[n] = inputs[n].type === 'checkbox' ? inputs[n].checked : inputs[n].value.trim(); });
      note.className = 'note danger';
      var empty = KINDS[k].fields.filter(function (x) { return !(x[2] || {}).optional && !(x[2] || {}).box && !(x[2] || {}).choose && !v[x[0]]; })[0];
      var ready = empty ? 'Fill in: ' + empty[1] + '.' : KINDS[k].make(v, c);
      if (typeof ready === 'string') { note.textContent = ready; return; }
      window.busy.wrap(send, F.api('/requests', form({ identity: c.identity, kind: k, target: ready.target, params: ready.params ? JSON.stringify(ready.params) : '', amount: ready.amount || '',
        label: message ? '' : label.value.trim(), description: message ? '' : why.value.trim(), in_reply_to: reply.value.trim() }))).then(function (r) {
        if (!r.ok) { note.textContent = r.j.error; return; }
        note.className = 'note ok';
        note.textContent = (message ? 'Sent.' : 'Filed.') + (r.j.continued_from ? ' It goes on from an earlier request that was already answered.' : '') + ' Your custodian’s answer will show under Waiting.' + (r.j.uuid ? ' Its number, if you ask something about it later: ' + r.j.uuid + '.' : '');
        window.dispatchEvent(new Event('rr-filed'));       // the bar at the bottom looks now
        paint(); why.value = label.value = reply.value = '';
        F.redraw();
      });
    });
    host.appendChild(f);
  }
})();
