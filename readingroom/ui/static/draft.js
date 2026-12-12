// One draft's workspace: a folder tree opened a level at a time, ticks + filter rounds, reorganising, collections,
// connections, the push confirmation sheet, and the history. Nothing here signs; the push sheet asks every time.
(function () {
  var D = window.DR, el = D.el, $ = function (id) { return document.getElementById(id); };
  var C = window.DRAFT, api = '/api/drafts/' + encodeURIComponent(C.id);
  var meta = {}, folder = '/', rows = [], shown = [], ticked = {}, rounds = [], last = null, dirty = false;
  var ICON = { image: 'IMG', video: 'VID', screenshot: 'SCR', audio: 'AUD', record: 'REC', file: 'FILE', dir: 'DIR' };

  // ---------------------------------------------------------------- paths + the filter
  function join(dir, name) { return (dir === '/' ? '' : dir) + '/' + name; }
  function base(p) { return p.slice(p.lastIndexOf('/') + 1); }
  function parentOf(p) { return p.slice(0, p.lastIndexOf('/')) || '/'; }
  function atOrUnder(p, q) { return q === '/' || p === q || p.indexOf(q + '/') === 0; }
  // a row stays in a round when it was ticked, sits under a ticked folder, or leads down to something ticked
  function visible(p) {
    return rounds.every(function (r) { return r.some(function (q) { return atOrUnder(p, q) || atOrUnder(q, p); }); });
  }
  function tickedList() { return Object.keys(ticked); }
  function size(n) {
    if (n === null || n === undefined) return '';
    var u = ['B', 'KB', 'MB', 'GB', 'TB'], i = 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return (i ? n.toFixed(1) : n) + ' ' + u[i];
  }
  function brief(x) {
    if (x === null || x === undefined) return '';
    if (typeof x !== 'object') return String(x);
    var s = Object.keys(x).map(function (k) {
      var v = x[k];
      var flat = Array.isArray(v) && v.length <= 3 && v.every(function (x) { return typeof x !== 'object'; });
      return k + ': ' + (flat ? v.join(', ') : Array.isArray(v) ? v.length + ' item(s)' : typeof v === 'object' && v ? JSON.stringify(v) : v);
    }).join(' · ');
    return s.length > 200 ? s.slice(0, 199) + '…' : s;
  }

  // ---------------------------------------------------------------- status line
  var countTimer = null;
  function status(text, bad) {
    var n = tickedList().length;
    clearTimeout(countTimer);
    D.say($('dr-status'), text || (n + ' ticked' + (rounds.length ? ' · filter rounds ' + rounds.length : '') +
      (dirty ? ' · not saved' : '')), bad);
    if (text || !n) return;
    countTimer = setTimeout(function () {           // a ticked folder stands for everything under it: count them
      D.getJ(api + '/under?paths=' + encodeURIComponent(tickedList().join('\n'))).then(function (r) {
        if (r.ok) $('dr-status').textContent += ' · ' + r.j.items.length + ' item(s)';
      });
    }, 300);
  }
  function setTick(p, on) { if (on) ticked[p] = true; else delete ticked[p]; dirty = true; }

  // ---------------------------------------------------------------- the tree
  function open(f) {
    return D.getJ(api + '/children?folder=' + encodeURIComponent(f)).then(function (r) {
      if (!r.ok) { if (f !== '/') return open('/'); status(D.err(r), true); return; }
      folder = r.j.folder; rows = r.j.rows || []; last = null;
      drawCrumbs(); drawRows(); drawWhat();
    });
  }

  function drawCrumbs() {
    var nav = D.clear($('dr-crumbs')), segs = folder.split('/').filter(Boolean), acc = '';
    var crumbs = [{ p: '/', t: 'top' }].concat(segs.map(function (s) { acc += '/' + s; return { p: acc, t: s }; }));
    crumbs.forEach(function (c, i) {
      if (i) nav.appendChild(document.createTextNode(' / '));
      nav.appendChild(i === crumbs.length - 1 ? el('span', { 'aria-current': 'page' }, [c.t])
        : el('button', { type: 'button', className: 'dr-link', onclick: function () { open(c.p); } }, [c.t]));
    });
  }

  function thumb(r) {
    var kind = r.t === 'dir' ? 'dir' : (r.kind || 'file');
    var icon = el('span', { className: 'dr-icon dr-k-' + kind, 'aria-hidden': 'true' }, [ICON[kind] || 'FILE']);
    var box = el('span', { className: 'dr-thumb' }, [icon]);
    if (r.t === 'item' && r.meta && r.meta.photos_id) {
      var img = el('img', { alt: '', loading: 'lazy', src: api + '/thumb?path=' + encodeURIComponent(r.path),
        onload: function () { icon.hidden = true; }, onerror: function () { img.remove(); } });
      box.insertBefore(img, icon);
    }
    if (kind === 'video' || kind === 'screenshot') box.appendChild(el('span', { className: 'dr-badge' }, [kind === 'video' ? 'video' : 'screen']));
    return box;
  }

  function drawRows() {
    var ul = D.clear($('dr-rows'));
    shown = rows.filter(function (r) { return visible(r.path); });
    if (!shown.length) ul.appendChild(el('li', { className: 'note' }, [rows.length ? 'Nothing here passes the filter.' : 'This folder is empty.']));
    shown.forEach(function (r, i) {
      var dir = r.t === 'dir';
      var detail = dir ? (r.count || 0) + ' item(s)' : ((r.meta || {}).taken_at || size(r.size));
      ul.appendChild(el('li', { className: 'dr-row' + (ticked[r.path] ? ' dr-on' : '') }, [
        el('input', { type: 'checkbox', checked: !!ticked[r.path], 'aria-label': 'Tick ' + r.name,
          onclick: function (ev) { tick(i, ev); } }),
        thumb(r),
        dir ? el('button', { type: 'button', className: 'dr-link dr-name', onclick: function () { open(r.path); } }, [r.name + '/'])
          : el('span', { className: 'dr-name', title: r.ref || '' }, [r.name]),
        el('span', { className: 'dr-detail mono' }, [detail])
      ]));
    });
    status();
  }

  // shift-click carries the last-clicked row's new state across the range between it and this row
  function tick(i, ev) {
    if (ev.shiftKey && last !== null && shown[last]) {
      var to = !!ticked[shown[last].path];
      for (var k = Math.min(last, i); k <= Math.max(last, i); k++) setTick(shown[k].path, to);
    } else {
      setTick(shown[i].path, ev.target.checked);
    }
    last = i;
    drawRows();
  }

  $('dr-all').addEventListener('click', function () { shown.forEach(function (r) { setTick(r.path, true); }); drawRows(); });
  $('dr-none').addEventListener('click', function () { shown.forEach(function (r) { setTick(r.path, false); }); drawRows(); });
  $('dr-filter').addEventListener('click', function () {
    if (!tickedList().length) { status('Tick something first: the filter keeps only what is ticked.', true); return; }
    rounds.push(tickedList()); dirty = true;
    if (!visible(folder)) open('/'); else drawRows();
  });
  $('dr-unfilter').addEventListener('click', function () {
    if (!rounds.length) { status('No filter to undo.', true); return; }
    rounds.pop(); dirty = true; drawRows();
  });
  function save() {
    return D.post(api + '/select', { ticked: tickedList().join('\n'), rounds: JSON.stringify(rounds) }).then(function (r) {
      if (!r.ok) { status(D.err(r), true); return false; }
      dirty = false; status(); history(); return true;
    });
  }
  $('dr-save').addEventListener('click', save);

  // ---------------------------------------------------------------- reorganise
  // after a layout operation the ticks and rounds follow the paths they named (or go, for a drop)
  function remap(fn) {
    var next = {};
    tickedList().forEach(function (p) { var q = fn(p); if (q) next[q] = true; });
    ticked = next;
    rounds = rounds.map(function (r) { return r.map(fn).filter(Boolean); });
    dirty = true;
  }
  function moveFn(srcs, into) {
    return function (p) {
      for (var i = 0; i < srcs.length; i++) if (atOrUnder(p, srcs[i])) return join(into, base(srcs[i])) + p.slice(srcs[i].length);
      return p;
    };
  }
  function layout(op, data, fn) {
    return D.post(api + '/' + op, data).then(function (r) {
      if (!r.ok) { status(D.err(r), true); return; }
      if (fn) remap(fn);
      open(folder); history();
    });
  }
  function needTicks() {
    var t = tickedList();
    if (!t.length) status('Tick the rows to act on first.', true);
    return t;
  }
  $('dr-mkdir').addEventListener('click', function () {
    var name = (window.prompt('New folder in ' + folder) || '').trim();
    if (name) layout('mkdir', { path: join(folder, name) });
  });
  $('dr-move').addEventListener('click', function () {
    var t = needTicks(); if (!t.length) return;
    var into = (window.prompt('Move ' + t.length + ' ticked row(s) into which draft folder?', folder) || '').trim();
    if (into) layout('move', { paths: t.join('\n'), into: into }, moveFn(t, into.replace(/\/+$/, '') || '/'));
  });
  $('dr-rename').addEventListener('click', function () {
    var t = needTicks(); if (!t.length) return;
    if (t.length !== 1) { status('Rename works on one row: tick exactly one.', true); return; }
    var name = (window.prompt('New name for ' + t[0], base(t[0])) || '').trim();
    if (name && name !== base(t[0])) {
      var to = join(parentOf(t[0]), name);
      layout('rename', { path: t[0], name: name }, function (p) { return atOrUnder(p, t[0]) ? to + p.slice(t[0].length) : p; });
    }
  });
  $('dr-drop').addEventListener('click', function () {
    var t = needTicks(); if (!t.length) return;
    if (window.confirm('Drop ' + t.length + ' ticked row(s) from this draft? The source is not touched; a pull will not bring them back.')) {
      layout('drop', { paths: t.join('\n') }, function (p) { return t.some(function (s) { return atOrUnder(p, s); }) ? null : p; });
    }
  });

  // ---------------------------------------------------------------- collections
  // a collection's current paths, its child collections' too; `seen.missing` counts members no longer in the draft
  function collItems(name, seen) {
    if (seen[name]) return Promise.resolve([]);
    seen[name] = true;
    return D.getJ(api + '/collections/' + encodeURIComponent(name)).then(function (r) {
      if (!r.ok) return [];
      seen.missing += r.j.missing || 0;
      return Promise.all((r.j.children || []).map(function (c) { return collItems(c, seen); })).then(function (lists) {
        return [].concat.apply(r.j.items || [], lists);
      });
    });
  }
  function showCollection(c) {
    var seen = { missing: 0 };
    collItems(c.name, seen).then(function (items) {
      var gone = seen.missing ? ' (' + seen.missing + ' missing)' : '';
      if (!items.length) { status('"' + (c.label || c.name) + '" holds nothing that is still in the draft' + gone + '.', true); return; }
      ticked = {}; items.forEach(function (p) { ticked[p] = true; });
      rounds.push(items); dirty = true;
      if (!visible(folder)) open('/'); else drawRows();
      if (gone) setTimeout(function () { $('dr-status').textContent += ' · "' + (c.label || c.name) + '": ' + seen.missing + ' missing'; }, 0);
    });
  }
  function drawColls() {
    var ul = D.clear($('dr-colls')), kids = D.clear($('dr-coll-kids'));
    var cs = meta.collections || [];
    if (!cs.length) ul.appendChild(el('li', { className: 'note' }, ['No collections yet.']));
    cs.forEach(function (c) {
      ul.appendChild(el('li', {}, [
        el('button', { type: 'button', className: 'dr-link', title: 'Tick and show only this collection',
          onclick: function () { showCollection(c); } }, [c.label || c.name]),
        el('span', { className: 'note' }, [' ' + c.items + ' item(s)' + (c.children.length ? ' + ' + c.children.join(', ') : '')])
      ]));
      kids.appendChild(el('option', { value: c.name }, [c.label || c.name]));
    });
  }
  $('dr-coll-form').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var f = ev.target.elements, note = $('dr-coll-note');
    var children = Array.prototype.filter.call(f.namedItem('children').options, function (o) { return o.selected; }).map(function (o) { return o.value; });
    if (!tickedList().length && !children.length) { D.say(note, 'Tick something, or pick collections it holds.', true); return; }
    D.post(api + '/collections', { name: f.namedItem('name').value, label: f.label.value, items: tickedList().join('\n'),
      children: children.join('\n') }).then(function (r) {
      if (!r.ok) { D.say(note, D.err(r), true); return; }
      D.say(note, 'Saved "' + r.j.label + '": ' + r.j.items.length + ' item(s).');
      ev.target.reset(); loadMeta(); history();
    });
  });

  // ---------------------------------------------------------------- connections
  var archives = {};
  function drawConns() {
    var ul = D.clear($('dr-conns')), sel = $('dr-push-uri'), keep = sel.value;
    D.clear(sel);
    var cs = meta.connections || [];
    if (!cs.length) ul.appendChild(el('li', { className: 'note' }, ['No connections: add where this draft goes.']));
    cs.forEach(function (c) {
      ul.appendChild(el('li', {}, [
        el('strong', {}, [c.label]), el('br'), el('span', { className: 'mono dr-uri' }, [c.uri]),
        c.last_push ? el('span', { className: 'note' }, [' · last push ' + c.last_push.at]) : null, ' ',
        el('button', { type: 'button', className: 'secondary dr-mut', disabled: C.closed, onclick: function () {
          D.post(api + '/connections/remove', { uri: c.uri }).then(function (r) {
            if (!r.ok) D.say($('dr-conn-note'), D.err(r), true); else { loadMeta(); history(); }
          });
        } }, ['Remove'])
      ]));
      sel.appendChild(el('option', { value: c.uri }, [c.label]));
    });
    if (keep) sel.value = keep;
  }
  function connUri() {
    var a = archives[$('dr-conn-arch').value], ch = $('dr-conn-book').value;
    var sub = ($('dr-conn-form').elements.sub.value || '/').trim().replace(/^\/+|\/+$/g, '');
    return a && ch ? 'metarium://' + a.endpoints.genesis + '/' + ch + '/' + sub : '';
  }
  function showUri() { $('dr-conn-uri').textContent = connUri(); }
  function loadBooks() {
    var sel = D.clear($('dr-conn-book')), a = $('dr-conn-arch').value;
    if (!a) { showUri(); return; }
    D.getJ('/api/archives/' + encodeURIComponent(a) + '/books').then(function (r) {
      (r.ok ? r.j : []).filter(function (b) { return b.channel !== null && b.channel !== undefined && b.has_key; }).forEach(function (b) {
        sel.appendChild(el('option', { value: b.channel }, [b.label + ' · ch' + b.channel]));
      });
      showUri();
    });
  }
  function loadArchives() {
    D.getJ('/api/archives').then(function (r) {
      var sel = D.clear($('dr-conn-arch'));
      (r.ok ? r.j : []).filter(function (a) { return a.identity && a.endpoints && a.endpoints.genesis; }).forEach(function (a) {
        archives[a.name] = a;
        sel.appendChild(el('option', { value: a.name }, [a.name]));
      });
      if (!sel.options.length) sel.appendChild(el('option', { value: '' }, ['no joined archive names a chain']));
      loadBooks();
    });
  }
  if (window.rrMnembyteOffer && $('dr-mnembyte-offer')) window.rrMnembyteOffer.load($('dr-mnembyte-offer'), 'save');
  $('dr-conn-arch').addEventListener('change', loadBooks);
  $('dr-conn-book').addEventListener('change', showUri);
  $('dr-conn-form').elements.sub.addEventListener('input', showUri);
  $('dr-conn-form').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var uri = connUri(), note = $('dr-conn-note');
    if (!uri) { D.say(note, 'Pick an archive and a book you hold a key for.', true); return; }
    if (/\/$/.test(uri)) { D.say(note, 'A metarium:// link names a path inside the book: give a sub-path, like /photos.', true); return; }
    D.post(api + '/connections', { uri: uri, label: ev.target.elements.label.value }).then(function (r) {
      if (!r.ok) { D.say(note, D.err(r), true); return; }
      D.say(note, 'Connected: ' + r.j.label);
      loadMeta(); history();
    });
  });

  // ---------------------------------------------------------------- push: plan → sheet → stage → confirm
  function drawWhat() {
    var sel = $('dr-push-what'), keep = sel.value;
    D.clear(sel);
    [['draft', 'the whole draft'], ['selection', 'the ticked selection'], ['folder:' + folder, 'this folder: ' + folder]]
      .concat((meta.collections || []).map(function (c) { return ['collection:' + c.name, 'collection: ' + (c.label || c.name)]; }))
      .forEach(function (o) { sel.appendChild(el('option', { value: o[0] }, [o[1]])); });
    if (keep && Array.prototype.some.call(sel.options, function (o) { return o.value === keep; })) sel.value = keep;
  }
  var plan = null;
  function pushNote(text, bad) { D.say($('dr-push-note'), text, bad); }
  function pushErr(r) {
    return r.status === 404 || r.status === 405
      ? 'Pushing from a draft is not available in this room yet (its push routes are not installed). Nothing was sent.'
      : D.err(r);
  }
  function itemText(x) { return typeof x === 'string' ? x : x.dest_path || x.path || brief(x); }
  function sheetButton(text, cls, fn) { return el('button', { type: 'button', className: cls, onclick: fn }, [text]); }
  function cancelPlan() {
    var p = plan; plan = null;
    $('dr-sheet').hidden = true;
    if (p) D.post(api + '/push/' + encodeURIComponent(p.plan_id) + '/cancel').then(function (r) {
      pushNote(r.ok ? 'Cancelled. Nothing was pushed.' : pushErr(r), !r.ok);
    });
  }
  function showPlan(p) {
    var sheet = D.clear($('dr-sheet'));
    sheet.hidden = false;
    sheet.appendChild(el('h3', {}, ['Check before anything is staged']));
    (p.books || []).forEach(function (b) {
      sheet.appendChild(el('h4', {}, [(b.label || b.book) + ' · ' + b.archive + ' → ' + b.sub_path]));
      sheet.appendChild(el('ul', { className: 'dr-list mono' }, (b.rows || []).map(function (x) {
        return el('li', {}, [x.draft_path + ' → ' + x.dest_path + ' · ' + (x.kind || '') + (x.size !== null && x.size !== undefined ? ' · ' + size(x.size) : '')]);
      })));
      if ((b.collections || []).length) {
        sheet.appendChild(el('p', { className: 'note' }, ['Collection records (' + b.collections.length + '):']));
        sheet.appendChild(el('ul', { className: 'dr-list mono' }, b.collections.map(function (c) {
          return el('li', {}, [c.dest_path + ' · ' + c.items + ' items' + (c.children.length ? ' · holds ' + c.children.join(', ') : '')]);
        })));
      }
      if ((b.held || []).length) {
        sheet.appendChild(el('p', { className: 'note' }, ['Held back (' + b.held.length + '):']));
        sheet.appendChild(el('ul', { className: 'dr-list mono danger' }, b.held.map(function (x) { return el('li', {}, [x.draft_path + ' · ' + x.why]); })));
      }
    });
    // one conversation record per chain the push touches, in that chain's principal book
    (p.conversation || []).forEach(function (c) {
      sheet.appendChild(el('h4', {}, ['Conversation record on ' + (c.archive || c.genesis.slice(0, 10) + '…') +
        (c.principal_book ? ' · principal book ch' + c.principal_channel : ' · no principal book in this room')]));
      sheet.appendChild(el('ul', { className: 'dr-list mono' }, (c.actions || []).map(function (a) {
        return el('li', {}, [a.kind + ' · ' + a.target + ' · ' + a.outcome]);
      })));
    });
    sheet.appendChild(el('div', { className: 'dr-bar' }, [
      sheetButton('Stage', 'primary', function (ev) {
        var b = ev.currentTarget; b.disabled = true;
        pushNote('staging…');
        D.post(api + '/push/' + encodeURIComponent(p.plan_id) + '/stage').then(function (r) {
          if (!r.ok) { b.disabled = false; pushNote(pushErr(r), true); return; }
          showStaged(r.j);
        });
      }),
      sheetButton('Cancel', 'secondary', cancelPlan)
    ]));
    pushNote('Nothing is staged yet.');
  }
  function showStaged(s) {
    var sheet = D.clear($('dr-sheet'));
    sheet.appendChild(el('h3', {}, ['Staged, not pushed']));
    (s.books || []).forEach(function (b) {
      sheet.appendChild(el('h4', {}, [b.book + ' · ' + b.archive + ' · ' + (b.pending || []).length + ' pending']));
      sheet.appendChild(el('ul', { className: 'dr-list mono' }, (b.pending || []).map(function (x) { return el('li', {}, [itemText(x)]); })));
      // graph coverage (E3): the graph review round runs before the push; items with none are asked about twice
      // (also when only exempt records wait on a target: "push that first" must show even with 0 items)
      var waiting = b.coverage && (b.coverage.waiting_targets || []).length;
      if (b.coverage && (b.coverage.items || waiting)) {
        sheet.appendChild(el('p', { className: 'note' + (b.coverage.without_edges || waiting ? ' danger' : '') }, ['Graph: ' + b.coverage.line]));
      }
    });
    var msg = el('input', { id: 'dr-push-msg', placeholder: 'commit message' });
    sheet.appendChild(el('label', { className: 'dr-form' }, ['Message', msg]));
    sheet.appendChild(el('div', { className: 'dr-bar' }, [
      sheetButton('Confirm and push', 'primary', function (ev) {
        var b = ev.currentTarget; b.disabled = true;
        pushNote('pushing: this signs with your key…');
        var send = function (unlinked) {
          var body = { message: msg.value };
          if (unlinked) body.confirm_unlinked = unlinked.join('\n');
          D.post(api + '/push/' + encodeURIComponent(plan.plan_id) + '/confirm', body).then(function (r) {
            // THE SOFT GATE (E3): items with no edges go only on a second confirmation naming them, this push only
            if (!r.ok && r.j && r.j.needs === 'confirm_unlinked' && !unlinked &&
                window.confirm(((r.j.coverage && r.j.coverage.line) || '') + '\n\nThese items have no edges:\n' +
                  (r.j.unlinked || []).slice(0, 20).map(function (p) { return '  ' + p; }).join('\n') +
                  '\n\nThe graph review round links each item before a push. Push them as they are? ' +
                  '(A second confirmation, for this push only.)')) {
              return send(r.j.unlinked);
            }
            if (!r.ok) { b.disabled = false; pushNote(pushErr(r), true); return; }
            showPushed(r.j);
          });
        };
        send(null);
      }),
      sheetButton('Cancel', 'secondary', cancelPlan)
    ]));
    pushNote('Read the batch above, then confirm. Cancel unstages it.');
  }
  function showPushed(res) {
    plan = null;
    var sheet = D.clear($('dr-sheet'));
    sheet.appendChild(el('h3', {}, ['Pushed']));
    sheet.appendChild(el('ul', { className: 'dr-list mono' }, (res.books || []).map(function (b) {
      return el('li', {}, [b.book + ' · ' + b.archive + ' · commit ' + b.commit + ' · head ' + brief(b.head)]);
    }).concat((res.actions || []).map(function (a) {
      return el('li', {}, ['for the conversation record · ' + a.kind + ' · ' + a.target]);
    }))));
    sheet.appendChild(el('div', { className: 'dr-bar' }, [
      sheetButton('Close draft', 'secondary', function () {
        if (window.confirm('Close this draft? It stays listed, read-only, with its history.')) {
          D.post(api + '/close').then(function (r) { if (r.ok) window.location.reload(); else pushNote(D.err(r), true); });
        }
      })
    ]));
    pushNote('Done. The commit is read back above.');
    loadMeta(); history();
  }
  $('dr-push-form').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var f = ev.target.elements;
    if (!f.uri.value) { pushNote('Add a connection first: it says where this goes.', true); return; }
    var ready = f.what.value === 'selection' && dirty ? save() : Promise.resolve(true);
    ready.then(function (ok) {
      if (!ok) return;
      pushNote('planning…');
      D.post(api + '/push/plan', { uri: f.uri.value, what: f.what.value }).then(function (r) {
        if (!r.ok) { pushNote(pushErr(r), true); return; }
        plan = r.j; showPlan(plan);
      });
    });
  });

  // ---------------------------------------------------------------- history, meta, jobs
  function history() {
    D.getJ(api + '/history').then(function (r) {
      var ol = D.clear($('dr-hist'));
      ((r.ok && r.j.history) || []).slice().reverse().forEach(function (h) {
        ol.appendChild(el('li', {}, [el('strong', {}, [h.op]), ' ' + h.at + ' ' + brief(h.args) + (h.result ? ' → ' + brief(h.result) : '')]));
      });
    });
  }
  function loadMeta() {
    return D.getJ(api).then(function (r) {
      if (!r.ok) return;
      meta = r.j; drawColls(); drawConns(); drawWhat();
    });
  }
  function watchJobs() {
    D.getJ('/api/drafts/jobs?draft=' + encodeURIComponent(C.id)).then(function (r) {
      var jobs = (r.j && r.j.jobs) || [], run = jobs.filter(function (j) { return j.state === 'running'; });
      if (run.length) { D.say($('dr-job'), 'A pull is running (started ' + run[0].started + ')…'); setTimeout(watchJobs, 2000); return; }
      var done = jobs[jobs.length - 1];
      if (done && $('dr-job').textContent) {
        D.say($('dr-job'), done.state === 'failed' ? 'The pull failed: ' + done.error : 'Pulled: ' + brief(done.result), done.state === 'failed');
        open(folder); loadMeta(); history();
      }
    });
  }

  Array.prototype.forEach.call(document.querySelectorAll('.dr-unorigin'), function (b) {
    b.addEventListener('click', function () {
      if (!window.confirm('Remove this source from the draft? Its items leave the draft; the source itself is not touched.')) return;
      D.post(api + '/origins/remove', { index: b.getAttribute('data-index') }).then(function (r) {
        if (r.ok) window.location.reload();
        else D.say($('dr-job'), r.status === 404 ? 'Removing a source is not available in this room yet.' : D.err(r), true);
      });
    });
  });

  if (C.closed) {
    Array.prototype.forEach.call(document.querySelectorAll('.dr-mut'), function (b) { b.disabled = true; });
    $('dr-reopen').addEventListener('click', function () {
      D.post(api + '/reopen').then(function (r) { if (r.ok) window.location.reload(); else D.say($('dr-job'), D.err(r), true); });
    });
  }

  loadMeta().then(function () {
    var sel = meta.selection || {};
    (sel.ticked || []).forEach(function (p) { ticked[p] = true; });
    rounds = sel.rounds || [];
    return open('/');
  });
  loadArchives(); history(); watchJobs();
})();
