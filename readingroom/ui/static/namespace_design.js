// The namespace designer's page (/n/<archive>/design). The draft lives in the room (readingroom/namespace_design.py) and this
// page only draws what the room answers: every rule, every reason and every word about a folder comes from there, so the
// person and their chat, editing the same draft, are told the same thing. Each edit names the revision it was made against.
(function () {
  var A = window.ND.archive, enc = encodeURIComponent, API = '/api/archives/' + enc(A) + '/namespace-designs';
  var $ = function (id) { return document.getElementById(id); };
  var D = null, picked = null, dragging = null, busy = 0, last = Promise.resolve(), q = new URLSearchParams(location.search);

  function el(tag, attrs, kids) {
    var n = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === 'text') n.textContent = attrs[k];
      else if (k === 'on') Object.keys(attrs.on).forEach(function (e) { n.addEventListener(e, attrs.on[e]); });
      else if (attrs[k] !== null && attrs[k] !== undefined) n.setAttribute(k, attrs[k]);
    });
    (kids || []).forEach(function (c) { if (c) n.appendChild(typeof c === 'string' ? document.createTextNode(c) : c); });
    return n;
  }
  function button(text, fn, cls) { return el('button', {type: 'button', class: cls || 'secondary', text: text, on: {click: fn}}); }
  function call(path, body) {
    var opt = body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)};
    return fetch(path, opt).then(function (r) {
      return r.text().then(function (t) {
        var j; try { j = JSON.parse(t); } catch (e) { j = {error: 'The room answered HTTP ' + r.status}; }
        return {ok: r.ok, status: r.status, j: j};
      });
    }, function () { return {ok: false, status: 0, j: {error: 'The room did not answer. Is it still running?'}}; });
  }
  function say(text, bad) { $('nd-say').textContent = text || ''; $('nd-say').className = 'note' + (bad ? ' danger' : ''); }
  function row(ref) { return D && D.tree.find(function (r) { return r.ref === ref; }); }
  function open() { return D && D.status === 'open'; }
  // every address in a sentence gets its name in front, where the room knows one; the address itself always stays
  function named(text) {
    return String(text).replace(/[1-9A-HJ-NP-Za-km-z]{46,49}/g, function (a) { return nameOf(a) + a; });
  }
  // in quotes, so nobody's name reads as part of the sentence
  function nameOf(a) {
    var n = Object.prototype.hasOwnProperty.call(D.names || {}, a) ? D.names[a] : null;
    return n ? '“' + n.name + '”' + (n.kind === 'machine' ? ' (machine)' : '') + ' ' : '';
  }
  function short(a) { return a.length > 16 ? a.slice(0, 6) + '…' + a.slice(-5) : a; }

  // -- one edit -----------------------------------------------------------------------------------------
  // Answers null when it was applied, else the refusal. A 409 redraws the design as it is now: somebody else changed it.
  function edit(edits) {
    busy++;                                     // one after the other: leaving the title and pressing a button is two edits
    return last = last.then(function () {
      return call(API + '/' + D.id + '/edit', {revision: D.revision, edits: [].concat(edits)});
    }).then(function (r) {
      busy--;
      if (r.ok) { say(''); draw(r.j); return null; }
      if (r.j.current) draw(r.j.current);
      return r.j;
    });
  }
  function change(edits) {
    return edit(edits).then(function (no) {
      if (no) refused(no, edits);
      var at = document.activeElement;          // the button that was pressed is gone, or in the menu that just closed
      if (!at || at === document.body || !at.getClientRects().length) focusRow(picked);
      return no;
    });
  }
  function refused(no, asked) {
    if (no.moving) { confirmMove(no.moving, asked); return; }
    if (no.blockers && no.blockers.length) return blocked(no.error, no.blockers);
    say(no.error, true);
  }

  // -- dialogs ------------------------------------------------------------------------------------------
  function dialog(title, kids, actions) {
    var d = $('nd-dialog'), f = el('form', {method: 'dialog'}, [el('p', {class: 'dialog-title', text: title})].concat(kids));
    f.appendChild(el('div', {class: 'dialog-actions'}, actions));
    d.textContent = ''; d.appendChild(f);
    d.setAttribute('aria-label', title);
    if (!d.open) d.showModal();
    return d;
  }
  $('nd-dialog').addEventListener('close', function () { focusRow(picked); });
  $('nd-sheet').addEventListener('close', function () { focusRow(picked); });

  // `build()` answers the edit, or a string saying what is missing. A refusal is said in the dialog, which stays open.
  // With `changes`, a yes that changed nothing is said: the person was told that something would happen.
  function ask(title, kids, label, build, changes) {
    var note = el('p', {class: 'note danger', role: 'alert'}), go = el('button', {type: 'submit', class: 'primary', text: label});
    var d = dialog(title, kids.concat([note]), [button('Cancel', function () { d.close(); }), go]);
    d.querySelector('form').addEventListener('submit', function (e) {
      e.preventDefault();
      var x = build();
      if (typeof x === 'string') { note.textContent = x; return; }
      go.disabled = true;
      var before = D.revision;
      edit(x).then(function (no) {
        go.disabled = false;
        // somebody else changed the design: what this dialog says is about the old one, so it is not pressed again
        if (!no || no.current) d.close();
        if (!no && changes && D.revision === before) say('Nothing was changed: the design already has it that way.', true);
        if (no && no.moving) { d.close(); confirmMove(no.moving, x); return; }
        if (no) { if (no.current) say(no.error, true); else note.textContent = no.error; }
      });
    });
    var first = d.querySelector('input:not([type=radio]), select'); if (first) first.focus();
  }
  function blocked(why, items) {
    var d = dialog('Move these first', [
      el('p', {class: 'note', text: 'This folder cannot be removed while it holds:'}),
      el('ul', {}, items.map(function (b) {
        var r = row(b.ref);
        return el('li', {}, [b.label + ' ', r && !r.can.move ? button('Move to…', function () { d.close(); moveDialog(r); }) : null,
                             r && r.can.move ? el('span', {class: 'note', text: r.can.move}) : null]);
      })), el('p', {class: 'note', text: 'Books are never deleted by a design.'})], [button('Close', function () { d.close(); }, 'primary')]);
  }
  function field(label, input) { return el('label', {class: 'field'}, [label, input]); }
  function folders(may) {
    return D.tree.filter(function (r) { return r.kind === 'namespace' && may(r); });
  }
  function addFolder(r) {
    var name = el('input', {placeholder: 'lab', autocomplete: 'off'}), show = el('input', {placeholder: 'optional, for example The Lab'});
    var seal = el('input', {type: 'checkbox'});
    ask('New folder in ' + r.label, [field('Name', name), field('Display name', show),
      el('label', {class: 'nd-pick'}, [seal, el('span', {}, ['Sealed', el('small', {text: 'people who can read the folder above do not get to read this one'})])])],
      'Add folder', function () {
        var e = {action: 'add_folder', parent: r.ref, name: name.value, display: show.value};
        if (seal.checked) e.sealed = true;
        return e;
      });
  }
  function addBook(r) {
    var name = el('input', {placeholder: 'notes', autocomplete: 'off'});
    var kind = el('select', {}, [el('option', {value: 'data', text: 'data: files and records'}), el('option', {value: 'code', text: 'code: a repository'})]);
    ask('New book in ' + r.label, [field('Name', name), field('For', kind)], 'Add book', function () {
      return {action: 'add_book', parent: r.ref, name: name.value, purpose: kind.value};
    });
  }
  function renameDialog(r) {
    var name = el('input', {autocomplete: 'off'}); name.value = r.name;
    ask('Rename ' + r.label, [field('Name', name)], 'Rename', function () { return {action: 'rename', node: r.ref, name: name.value}; });
    name.select();
  }
  function sealedWhy(r) { return r.kind === 'book' ? 'a design moves no book' : 'a folder with something in it never moves'; }
  function within(ref, top) {
    for (var r = row(ref); r; r = row(r.parent)) if (r.ref === top) return true;
    return false;
  }
  // A folder that holds something: the room says what the move does (`moving`), and it is drawn only on a yes to that.
  function movingWords(m) {
    return [el('ul', {class: 'nd-list'}, m.text.map(function (t) { return el('li', {text: t}); })),
      el('details', {}, [el('summary', {text: 'Paths that change (' + m.paths.length + ')'}), el('ul', {class: 'nd-list'}, m.paths.map(function (x) {
        return el('li', {class: 'mono', text: x.old + ' → ' + x['new']}); }))]),
      !m.items.length ? null : el('details', {}, [el('summary', {text: 'What goes along (' + m.items.length + ')'}), el('ul', {class: 'nd-list'}, m.items.map(function (x) {
        return el('li', {text: (x.kind === 'book' ? 'book ' : 'folder ') + x.label}); }))])];
  }
  function nobody(a) {
    return a.gains.length || a.loses.length || a.unknown.length ? null
      : el('p', {class: 'note', text: 'As far as this room can read, nobody gains or loses access.'});
  }
  function confirmMove(m, asked) {               // `asked`: the edit the room answered with this question, sent again as it was
    var a = m.access;
    ask('Move ' + m.old_path + ' to ' + m.new_path + '?', movingWords(m).concat([
      people('Who gains access', a.gains), people('Who loses access', a.loses),
      nobody(a),
      lines('The room could not work out', a.unknown), lines('Your custodian will check', m.checks)]), 'Move it all',
      function () { return Object.assign({}, asked, {with_contents: true}); }, true);
  }
  function moveDialog(r) {
    var all = folders(function (x) { return !x.can.add && !within(x.ref, r.ref) && x.ref !== r.parent; });
    // a real book, or a folder that holds something, never goes into a sealed folder (a new book may be made there)
    var to = all.filter(function (x) { return !(x.in_sealed && (r.full || r.kind === 'book' && r.state !== 'new')); });
    if (!to.length) { say('There is no other folder in this design that ' + r.label + ' can go in' + (all.length ? ': ' + sealedWhy(r) + ' into a sealed one.' : '.'), true); return; }
    var sel = el('select', {}, to.map(function (x) { return el('option', {value: x.ref, text: x.path}); }));
    ask('Move ' + r.label, [field('To', sel), to.length < all.length ? el('p', {class: 'note', text: 'Sealed folders are not in this list: ' + sealedWhy(r) + ' into one.'}) : ''], 'Move', function () { return {action: 'move', node: r.ref, to: sel.value}; });
  }
  function remove(r) {
    if (r.blockers.length) { blocked(r.can.remove, r.blockers); return; }
    if (r.can.remove) { say(r.label + ' cannot be removed: ' + r.can.remove + '.', true); return; }
    change({action: 'remove', node: r.ref});
  }

  // COLLEAGUES: the three presets, and the two plain seats. What is not possible here says why.
  function seatDialog(r) {
    var code = r.kind === 'book' && r.purpose === 'code', folder = r.kind === 'namespace';
    var opts = [
      ['coder', 'Coder', 'writes to this code book and reads the folder chosen below', !code ? 'choose a code book for a coder' : r.can.seat_actant],
      ['reader', 'Reader', folder ? 'reads this folder and everything in it' : 'reads this book', r.can.seat_listener],
      ['admin', 'Folder admin', 'writes to this folder and everything in it, and seats people there', !folder ? 'choose a folder for a folder admin' : r.can.seat_actant],
      ['actant', 'Writer', 'reads and writes this book', folder ? 'choose a book; on a folder this is Folder admin' : r.can.seat_actant]];
    var who = el('input', {class: 'mono', list: 'nd-people', placeholder: 'paste an address, or pick one', autocomplete: 'off'});
    var people = el('datalist', {id: 'nd-people'}, D.people.map(function (p) {
      return el('option', {value: p.address, text: (p.address === D.me ? 'you, ' : '') + nameOf(p.address) + p.seats.join(', ')}); }));
    // the book's own folder is chosen, never a wider one: reading a folder is reading everything in it
    var may = folders(function (x) { return x.path !== '/' && !x.removed && !x.can.seat_listener; });
    var own = may.some(function (x) { return x.ref === r.parent; });
    var scope = el('select', {}, (own ? [] : [el('option', {value: '', text: 'choose a folder…'})]).concat(may.map(function (x) {
      return el('option', {value: x.ref, text: x.path + (x.ref === r.parent ? ' (this book’s folder)' : '')}); })));
    scope.value = own ? r.parent : '';
    var plain = el('p', {class: 'nd-warn', role: 'status', id: 'nd-seat-plain'});
    function chosen() { return picks.map(function (p) { return p.firstChild; }).find(function (i) { return i.checked; }); }
    function tell() {
      var as = chosen(), at = row(scope.value), all = r.label + (folder ? ' and everything in it' : '');
      plain.hidden = !as;
      if (as) plain.textContent = 'They will be able to ' + {
        coder: 'read and write ' + r.label + (at ? ', and read ' + at.path + ' and everything in it.' : '. Choose the folder they also read.'),
        reader: 'read ' + all + '.', admin: 'read and write ' + all + ', and seat people there.',
        actant: 'read and write ' + r.label + '.'}[as.value];
    }
    scope.addEventListener('change', tell);
    var scoped = field('A coder also reads', scope), picks = opts.map(function (o) {
      var i = el('input', {type: 'radio', name: 'as', value: o[0]});
      i.disabled = !!o[3];
      i.addEventListener('change', function () { scoped.hidden = !code || o[0] !== 'coder'; tell(); });
      return el('label', {class: 'nd-pick' + (o[3] ? ' off' : '')}, [i, el('span', {}, [o[1], el('small', {text: o[3] || o[2]})])]);
    });
    var any = picks.map(function (p) { return p.firstChild; }).find(function (i) { return !i.disabled; });
    if (any) any.checked = true;
    scoped.hidden = !(any && any.value === 'coder');
    tell();
    ask('Seat someone on ' + r.label, [field('Who', who), people].concat(picks, [scoped, plain]), 'Add', function () {
      var as = chosen();
      if (!as) return 'Nobody can be seated here; the reasons are above.';
      var e = {node: r.ref, address: who.value.trim()};
      if (as.value === 'actant') { e.action = 'seat'; e.tier = 'actant'; return e; }
      e.action = 'preset'; e.preset = as.value;
      if (as.value === 'coder') {
        if (!scope.value) return 'Choose the folder a coder also reads.';
        e.scope = scope.value;
      }
      return e;
    });
  }

  // -- the row menu: the same acts as dragging, for a keyboard or a finger --------------------------------
  function menu(r, at) {
    var m = $('nd-menu'), folder = r.kind === 'namespace';
    function item(text, why, fn) {
      return el('button', {type: 'button', role: 'menuitem', tabindex: '-1', 'aria-disabled': why ? 'true' : null,
        on: {click: function () { if (why) return; shut(); fn(r); }}}, [text, why ? el('small', {text: why}) : null]);
    }
    var seatWhy = r.can.seat_listener && r.can.seat_actant ? r.can.seat_listener : null;
    m.textContent = '';
    [folder ? item('Add folder…', r.can.add, addFolder) : null,
     folder ? item('Add book…', r.path === '/' ? 'a book goes in a folder' : r.can.add, addBook) : null,
     r.state === 'new' ? item('Rename…', r.can.rename, renameDialog) : null,
     item('Move to…', r.can.move, moveDialog),
     item('Seat someone…', seatWhy, seatDialog),
     // a folder that holds something keeps this item live: it opens the list of what to move first
     folder || r.state === 'new' ? item('Remove', r.blockers.length ? null : r.can.remove, remove) : null
    ].forEach(function (b) { if (b) m.appendChild(b); });
    m.setAttribute('aria-label', 'Actions for ' + r.label);
    m.hidden = false;
    var box = at.getBoundingClientRect(), page = document.documentElement;      // not innerWidth: a wide top bar stretches it
    m.style.left = Math.max(8, Math.min(box.left, page.clientWidth - m.offsetWidth - 8)) + 'px';
    m.style.top = Math.max(8, Math.min(box.bottom, page.clientHeight - m.offsetHeight - 8)) + 'px';
    m.firstChild.focus();
  }
  function shut(back) { if (!$('nd-menu').hidden) { $('nd-menu').hidden = true; if (back) focusRow(picked); } }
  $('nd-menu').addEventListener('keydown', function (e) {
    var all = Array.prototype.slice.call(this.children), i = all.indexOf(document.activeElement);
    var to = {ArrowDown: (i + 1) % all.length, ArrowUp: (i + all.length - 1) % all.length, Home: 0, End: all.length - 1}[e.key];
    if (to !== undefined) { e.preventDefault(); all[to].focus(); }
    if (e.key === 'Escape' || e.key === 'Tab') { e.preventDefault(); shut(true); }
  });
  document.addEventListener('pointerdown', function (e) { if (!$('nd-menu').contains(e.target)) shut(); });

  // -- the tree -------------------------------------------------------------------------------------------
  var BADGE = {'new': ['new', 'ok'], moved: ['moved', 'pending'], removed: ['removed', 'danger']};
  function focusRow(ref) {
    var n = ref && $('nd-tree').querySelector('[data-ref="' + CSS.escape(ref) + '"]');
    if (n) n.focus();
  }
  function pick(ref, focus) {
    picked = ref;
    $('nd-tree').querySelectorAll('.nd-row').forEach(function (n) {
      var on = n.dataset.ref === ref;
      n.setAttribute('aria-selected', String(on)); n.tabIndex = on ? 0 : -1;
    });
    if (focus) focusRow(ref);
    drawPicked();
  }
  function drawRow(r) {
    var folder = r.kind === 'namespace', b = BADGE[r.state], on = open();
    var n = el('li', {class: 'nd-row ' + (folder ? 'folder' : 'book') + (r.removed ? ' removed' : ''), role: 'treeitem', 'data-ref': r.ref,
      'aria-level': r.depth + 1, 'aria-selected': 'false', 'aria-expanded': folder && r.holds ? 'true' : null, tabindex: '-1',
      draggable: on && !r.can.move ? 'true' : null, style: 'padding-left:' + (8 + r.depth * 20) + 'px'}, [
      el('span', {'aria-hidden': 'true', text: folder ? '▸' : '▤'}),
      el('span', {class: 'name'}, [folder && r.path === '/' ? A + ' (the whole archive)' : r.name || r.book_label || r.label,
        r.channel ? el('span', {class: 'where mono', text: ' ch' + r.channel}) : null,
        r.from ? el('span', {class: 'where', text: ' from ' + r.from}) : null,
        folder && r.empty === 'unknown' ? el('span', {class: 'where', text: ' may hold more than you see'}) : null,
        folder && r.unseen ? el('span', {class: 'where', text: ' holds ' + r.unseen + ' more you cannot see'}) : null]),
      r.kind === 'book' ? el('span', {class: 'chip', text: r.purpose}) : null,
      r.sealed ? el('span', {class: 'chip', text: 'sealed'}) : null,
      r.archived ? el('span', {class: 'chip', text: 'archived'}) : null,
      r.drafted.length ? el('span', {class: 'chip pending', text: '+' + r.drafted.length + (r.drafted.length === 1 ? ' person' : ' people')}) : null,
      b ? el('span', {class: 'chip ' + b[1], text: b[0]}) : null,
      r.along ? el('span', {class: 'chip', text: 'goes along'}) : null,
      on ? el('button', {type: 'button', class: 'secondary', tabindex: '-1', 'aria-label': 'Actions for ' + r.label, text: '⋯',
        on: {click: function (e) { e.stopPropagation(); pick(r.ref); menu(r, e.currentTarget); }}}) : null]);
    n.addEventListener('click', function () { pick(r.ref, true); });
    n.addEventListener('contextmenu', function (e) { if (on) { e.preventDefault(); pick(r.ref); menu(r, n); } });
    n.addEventListener('dragstart', function (e) {
      dragging = r.ref; n.classList.add('dragging'); e.dataTransfer.effectAllowed = 'move'; e.dataTransfer.setData('text/plain', r.label);
    });
    n.addEventListener('dragend', function () { dragging = null; n.classList.remove('dragging'); });
    n.addEventListener('dragover', function (e) {
      if (!dragging || !folder || within(r.ref, dragging)) return;
      e.preventDefault(); e.dataTransfer.dropEffect = r.can.add ? 'none' : 'move'; n.classList.toggle('over', !r.can.add);
    });
    n.addEventListener('dragleave', function () { n.classList.remove('over'); });
    n.addEventListener('drop', function (e) {
      e.preventDefault(); n.classList.remove('over');
      var what = dragging; dragging = null;
      if (what && !within(r.ref, what)) { picked = what; change({action: 'move', node: what, to: r.ref}); }
    });
    return n;
  }
  $('nd-tree').addEventListener('keydown', function (e) {
    var r = row(picked);
    if (!r || e.metaKey || e.ctrlKey || e.altKey || e.target.closest('button')) return;
    var i = D.tree.indexOf(r), last = D.tree.length - 1, to = null, act = null;
    if (e.key === 'ArrowDown') to = Math.min(last, i + 1);
    else if (e.key === 'ArrowUp') to = Math.max(0, i - 1);
    else if (e.key === 'Home') to = 0;
    else if (e.key === 'End') to = last;
    else if (e.key === 'ArrowLeft') to = D.tree.findIndex(function (x) { return x.ref === r.parent; });
    else if (e.key === 'ArrowRight') to = D.tree.findIndex(function (x) { return x.parent === r.ref; });
    else if (!open()) return;
    else if (e.key === 'Enter' || e.key === ' ' || e.key === 'ContextMenu') act = function () { menu(r, e.target); };
    else if (e.key === 'F2') act = function () { if (r.can.rename) say(r.can.rename, true); else renameDialog(r); };
    else if (e.key === 'm' || e.key === 'M') act = function () { if (r.can.move) say(r.label + ' cannot move: ' + r.can.move + '.', true); else moveDialog(r); };
    else if (e.key === 'Delete' || e.key === 'Backspace') act = function () { remove(r); };
    else return;
    e.preventDefault();
    if (act) act(); else if (to >= 0) pick(D.tree[to].ref, true);
  });

  function drawPicked() {
    var box = $('nd-picked'), r = row(picked);
    box.textContent = '';
    if (!r) return;
    box.appendChild(el('h3', {text: r.label}));
    if (r.kind === 'namespace') {
      var known = {yes: 'This folder is empty.', no: null, unknown: 'The room cannot tell whether this folder holds more than is drawn.'}[r.empty];
      if (known) box.appendChild(el('p', {class: 'note', text: known}));
    }
    var list = el('ul', {class: 'nd-list'});
    r.drafted.forEach(function (s) {
      list.appendChild(el('li', {}, [nameOf(s.address), el('span', {class: 'mono', title: s.address, text: short(s.address)}), ' ' + s.tier + ' ',
        el('span', {class: 'chip pending', text: 'new'}), ' ',
        open() ? button('Take back', function () { change({action: 'unseat', node: r.ref, address: s.address}); }) : null,
        s.kind && s.kind.label ? el('span', {class: 'note', text: s.kind.label === 'cannot tell' ? 'the room cannot tell what this address is' : s.kind.label}) : null]));
    });
    (r.seats || []).forEach(function (s) {
      list.appendChild(el('li', {}, [nameOf(s.address), el('span', {class: 'mono', title: s.address, text: short(s.address)}), ' ' + s.tier + (s.address === D.me ? ' (you)' : '')]));
    });
    if (r.path !== '/') box.appendChild(list.children.length ? list : el('p', {class: 'note',
      text: r.seats === null ? 'Who is seated here could not be read.' : 'Nobody is seated here directly.'}));
    if (r.seats === null && list.children.length) box.appendChild(el('p', {class: 'note', text: 'Who else is seated here could not be read.'}));
  }

  function draw(v) {
    var had = document.activeElement && document.activeElement.closest('#nd-tree');
    D = v;
    $('nd-start').hidden = true; $('nd-editor').hidden = false;
    if (!row(picked)) picked = v.tree[0].ref;
    var t = $('nd-tree'); t.textContent = '';
    v.tree.forEach(function (r) { t.appendChild(drawRow(r)); });
    pick(picked, !!had);
    [['nd-title', v.design.title], ['nd-note', v.design.note || '']].forEach(function (f) {
      if (document.activeElement !== $(f[0])) $(f[0]).value = f[1];
      $(f[0]).disabled = !open();
    });
    $('nd-keys').hidden = !open();              // a design that was sent does not change, so nothing is dragged
    $('nd-undo').disabled = !open() || !v.can_undo; $('nd-redo').disabled = !open() || !v.can_redo;
    $('nd-refresh').disabled = !open(); $('nd-discard').disabled = !open() && v.status !== 'unsure';
    $('nd-preview').hidden = !open(); $('nd-preview').disabled = !v.ops.length || !!v.problems.length;
    $('nd-state').textContent = v.role_words + '. ' + (v.ops.length === 1 ? '1 change' : v.ops.length + ' changes')
      + (open() ? ', saved on this machine' : '');
    var see = $('nd-see'); see.textContent = ''; see.hidden = !v.cannot_see.length;
    v.cannot_see.forEach(function (s) { see.appendChild(el('p', {text: s})); });
    var bad = $('nd-problems'); bad.textContent = ''; bad.hidden = !v.problems.length;
    v.problems.forEach(function (p) {
      bad.appendChild(el('p', {}, [named(p.why) + ' ', p.op && open() ? button('Take this change back', function () { change({action: 'drop', op: p.op}); }) : null]));
    });
    var ch = $('nd-changes'); ch.textContent = '';
    v.changes.forEach(function (c) {
      ch.appendChild(el('li', {}, [named(c.text) + ' ', open() ? button('Take back', function () { change({action: 'drop', op: c.op}); }) : null]));
    });
    if (!v.changes.length) ch.appendChild(el('li', {class: 'note', text: 'No changes yet.'}));
    if (v.send_error && open()) say('The last send was refused: ' + v.send_error, true);
    drawSent();
  }

  // -- preview and send -------------------------------------------------------------------------------------
  function people(title, rows) {
    return !rows.length ? null : el('div', {class: 'sheet-section'}, [el('p', {class: 'eyebrow', text: title}), el('ul', {}, rows.map(function (g) {
      return el('li', {}, [nameOf(g.address), el('span', {class: 'mono', text: g.address + (g.address === D.me ? ' (you)' : '')}), ' ' + g.text + ' ', el('small', {class: 'faint', text: '(' + g.why + ')'})]);
    }))]);
  }
  function lines(title, rows) {
    return !rows.length ? null : el('div', {class: 'nd-warn'}, [el('p', {text: title})].concat(rows.map(function (t) { return el('p', {text: named(t)}); })));
  }
  function preview() {
    $('nd-preview').disabled = true; say('Checking the design against the archive…');
    last.then(function () { return call(API + '/' + D.id + '/preview', {revision: D.revision}); }).then(function (r) {
      $('nd-preview').disabled = false; say('');
      if (!r.ok) { if (r.j.current) draw(r.j.current); refused(r.j); return; }
      sheet(r.j);
    });
  }
  function sheet(p) {
    var d = $('nd-sheet'), note = el('p', {class: 'note', role: 'alert'});
    var go = button('Send to your custodian', function () {
      go.disabled = no.disabled = true; note.className = 'note'; note.textContent = 'sending… approve it if your key asks';
      call(API + '/' + p.id + '/send', {revision: p.revision, digest: p.digest, confirm: true}).then(function (r) {
        no.disabled = false;
        if (r.ok) { d.close(); draw(r.j); say('Sent. Your custodian sees it as one request.'); return; }
        note.className = 'note danger'; note.textContent = r.j.error; no.textContent = 'Close'; go.hidden = true;
        if (r.j.current) draw(r.j.current); else load(p.id);
      });
    }, 'primary'), no = button('Not now', function () { d.close(); });
    if (!p.can_send) { go.disabled = true; note.textContent = p.why_not_send; }
    d.textContent = '';
    d.setAttribute('aria-label', 'Preview');
    d.appendChild(el('form', {method: 'dialog'}, [
      el('p', {class: 'dialog-title', text: 'Preview: ' + p.design.title}),
      el('p', {class: 'sheet-statement', text: 'One request to your custodian about ' + (p.target === '/' ? 'the whole archive' : p.target) + ' in ' + A
        + '. Nothing changes until they approve it. It is then built in this order:'}),
      p.design.note ? el('p', {class: 'note', text: p.design.note}) : null,
      el('ol', {}, p.changes.map(function (c) { return el('li', {text: named(c.text)}); })),
      p.moves.length ? el('div', {class: 'sheet-section'}, [el('p', {class: 'eyebrow', text: 'Folders that move with their contents'})].concat(p.moves.reduce(function (o, m) {
        return o.concat([el('p', {class: 'mono', text: m.old_path + ' → ' + m.new_path})], movingWords(m)); }, []))) : null,
      people('Who gains access', p.access.gains), people('Who loses access', p.access.loses),
      nobody(p.access),
      lines('The room could not work out', p.access.unknown), lines('Your custodian will check', p.cautions),
      lines('This tree may be incomplete', p.cannot_see),
      el('p', {class: 'note mono nd-digest', text: 'signed as ' + (p.signer || 'you') + ' · digest ' + p.digest}), note,
      el('div', {class: 'dialog-actions'}, [no, go])]));
    d.querySelector('form').addEventListener('submit', function (e) { e.preventDefault(); });
    if (!d.open) d.showModal();
    no.focus();
  }

  // -- after sending: where it is, and the reply's keys, one at a time ----------------------------------------
  var shown = null;
  function drawSent() {
    var box = $('nd-sent'); box.hidden = open();
    if (open()) { box.textContent = ''; shown = null; return; }
    if (D.status === 'sent') { if (shown !== D.id) { shown = D.id; reply(); } return; }
    box.textContent = ''; shown = null;
    if (D.status === 'sending') { box.appendChild(el('p', {class: 'nd-warn', text: 'This design is being sent…'})); return; }
    function settle(body) { call(API + '/' + D.id + '/settle', body).then(function (r) { if (r.ok) draw(r.j); else say(r.j.error, true); }); }
    box.appendChild(el('div', {class: 'nd-warn'}, [
      el('p', {text: 'The room was cut off while sending this design, so it does not know yet whether it was filed.'}),
      button('Check whether it was filed', function () { settle({}); })]));
  }
  function reply(fresh) {
    var id = D.id, box = $('nd-sent');
    box.textContent = ''; box.appendChild(el('p', {class: 'note', text: 'Looking for your custodian’s reply…'}));
    (fresh ? call('/api/archives/' + enc(A) + '/mailbox?force=1') : Promise.resolve()).then(function () {
      return call(API + '/' + id + '/reply');
    }).then(function (r) { if (D.id === id) drawReply(r); });
  }
  function drawReply(r, then) {
    var box = $('nd-sent'), v = r.j;
    box.textContent = '';
    box.appendChild(el('h3', {text: 'Sent'}));
    box.appendChild(el('p', {class: 'note mono', text: 'request ' + D.sent.uuid}));
    if (!r.ok) box.appendChild(el('p', {class: 'nd-bad', text: v.error}));
    if (!r.ok || !v.answered) {
      if (r.ok) box.appendChild(el('p', {text: v.note.charAt(0).toUpperCase() + v.note.slice(1) + '.'}));
      box.appendChild(button('Check again', function () { reply(true); }));
      return;
    }
    if (v.text) box.appendChild(el('p', {}, ['Your custodian answered (' + (v.request_status || 'no status') + '): ' + v.text]));
    if (v.request_status === 'rejected') box.appendChild(button('Change it and send again', function () {
      call(API + '/' + D.id + '/reopen', {}).then(function (x) { if (x.ok) draw(x.j); else say(x.j.error, true); }); }));
    if (v.note) box.appendChild(el('p', {class: 'nd-bad', text: v.note}));
    if (v.results.length) box.appendChild(el('ul', {class: 'nd-list'}, v.results.map(function (x) {
      var c = D.changes.find(function (o) { return o.op === x.id; });
      return el('li', {}, [el('span', {class: 'chip ' + ({done: 'ok', failed: 'danger'}[x.status] || ''), text: x.status || '?'}),
        ' ' + (c ? named(c.text) : String(x.op || '').replace(/_/g, ' ') + ' ' + (x.path || '')) + (x.channel && !x.place ? ' (ch' + x.channel + ')' : ''),
        x.place ? el('span', {class: 'note', text: x.place}) : null,
        x.why ? el('span', {class: 'note', text: x.why}) : null]);
    })));
    if (!v.keys.length || !v.matches) return;
    function go(body) {
      box.querySelectorAll('button').forEach(function (b) { b.disabled = true; });
      call(API + '/' + D.id + '/reply/open', body).then(function (x) { if (x.ok) drawReply(x); else { say(x.j.error, true); reply(); } });
    }
    box.appendChild(el('h3', {id: 'nd-keys-count', text: 'Book keys: ' + v.summary}));
    box.appendChild(el('ul', {class: 'nd-list'}, v.keys.map(function (k) {
      return el('li', {}, [el('span', {class: 'chip ' + {opened: 'ok', failed: 'danger', waiting: 'pending'}[k.status], text: k.status}), ' ',
        k.status === 'opened' ? el('a', {href: '/browse/' + enc(A) + '/' + enc(k.book_uuid), text: k.name || k.book_uuid}) : k.name || k.book_uuid,
        k.namespace ? ' in ' + k.namespace + ' ' : ' ',
        k.status === 'failed' ? button('Try again', function () { go({book: k.book_uuid}); }) : null,
        k.why ? el('span', {class: 'note', text: k.why}) : null]);
    })));
    if (v.keys.some(function (k) { return k.status === 'waiting'; })) box.appendChild(button('Open the keys', function () { go({}); }, 'primary'));
    if (v.keys.some(function (k) { return k.status === 'failed'; })) box.appendChild(el('p', {class: 'note',
      text: 'A key that still does not open: ask your custodian to seal it to you again (request keys).'}));
  }

  // -- starting and loading -----------------------------------------------------------------------------------
  function load(id) {
    return call(API + '/' + enc(id)).then(function (r) {
      if (!r.ok) { say(r.j.error, true); return start(); }
      history.replaceState(null, '', '?draft=' + enc(id));
      draw(r.j);
    });
  }
  function begin(base) {
    say('Reading the folders under ' + base + '…');
    return call(API, {base: base}).then(function (r) {
      if (!r.ok) { say(r.j.error, true); return; }
      say(''); history.replaceState(null, '', '?draft=' + enc(r.j.id)); draw(r.j);
    });
  }
  function start() {
    D = null; $('nd-editor').hidden = true; $('nd-start').hidden = false;
    call(API).then(function (r) {
      var list = $('nd-list'), all = (r.ok && r.j.designs) || [];
      list.textContent = ''; $('nd-list-wrap').hidden = !all.length;
      all.forEach(function (d) {
        list.appendChild(el('li', {}, d.error ? [d.error + ' ', button('Delete it', function () {
          call(API + '/' + enc(d.id) + '/discard', {}).then(start); })] : [
          el('a', {href: '?draft=' + enc(d.id), text: d.title}), ' ', el('span', {class: 'chip', text: d.status === 'open' ? 'draft' : d.status}),
          el('span', {class: 'note', text: d.base + ' · ' + d.changes + (d.changes === 1 ? ' change' : ' changes') + ' · ' + d.updated_at})]));
      });
    });
    call(API + '/bases').then(function (r) {
      var list = $('nd-bases'); list.textContent = '';
      if (!r.ok) { say(r.j.error, true); return; }
      if (r.j.source !== 'chain') {
        $('nd-bases-note').textContent = 'The chain could not be read here (' + (r.j.note || 'no reason given')
          + '), so these folders come from records only and some may be missing.';
        $('nd-bases-note').hidden = false;
      }
      r.j.bases.forEach(function (b) {
        list.appendChild(el('li', {}, [b.available ? button(b.path === '/' ? 'The whole archive' : b.path, function () { begin(b.path); }) : el('span', {class: 'mono', text: b.path}),
          el('span', {class: 'note', text: b.why || b.role_words})]));
      });
      var real = r.j.bases.some(function (b) { return b.path === '/design'; });
      $('nd-real').hidden = !real;
    });
  }

  $('nd-back').textContent = A; $('nd-back').href = '/n/' + enc(A);
  $('nd-real-link').href = '/n/' + enc(A) + '/design/';
  $('nd-undo').addEventListener('click', function () { change({action: 'undo'}); });
  $('nd-redo').addEventListener('click', function () { change({action: 'redo'}); });
  $('nd-refresh').addEventListener('click', function () { say('Reading the archive…'); change({action: 'refresh'}); });
  $('nd-preview').addEventListener('click', preview);
  $('nd-discard').addEventListener('click', function () {
    var unsure = D.status === 'unsure';
    var d = dialog('Discard this design?', [unsure ? el('p', {class: 'nd-warn', text: 'It may have been filed. Check that first: discarding takes nothing back from your custodian, and the same design sent again would be a second request.'}) : null,
      el('p', {class: 'note', text: 'The draft and its history are deleted from this machine. The archive is not touched.'})], [
      button('Keep it', function () { d.close(); }), button('Discard', function () {
        d.close();
        call(API + '/' + D.id + '/discard', unsure ? {may_be_filed: true} : {revision: D.revision}).then(function (r) {
          if (!r.ok) { if (r.j.current) draw(r.j.current); say(r.j.error, true); return; }
          history.replaceState(null, '', location.pathname); say('Discarded.'); start();
        });
      }, 'primary')]);
  });
  [['nd-title', 'title'], ['nd-note', 'note']].forEach(function (f) {
    $(f[0]).addEventListener('change', function () { var e = {action: 'describe'}; e[f[1]] = this.value; change(e); });
  });
  // the chat edits the same draft: look every few seconds, and redraw only when it changed and nothing is in the way
  function inTheWay() { return !D || busy || dragging || $('nd-dialog').open || $('nd-sheet').open || !$('nd-menu').hidden; }
  setInterval(function () {
    if (inTheWay() || document.hidden || D.status === 'sent' && !D.names_wait) return;
    var id = D.id, rev = D.revision;
    call(API + '/' + id + '?since=' + rev + (D.names_wait ? '&names=1' : '')).then(function (r) {
      if (!r.ok || inTheWay() || D.id !== id || D.revision !== rev) return;     // asked again: a dialog may have opened
      if (r.j.unchanged && r.j.status === D.status) {
        if (r.j.names && JSON.stringify([r.j.names, r.j.names_wait]) !== JSON.stringify([D.names, D.names_wait])) {
          D.names = r.j.names; D.names_wait = r.j.names_wait; draw(D);
        }
        return;
      }
      if (r.j.unchanged) { load(id); return; }
      draw(r.j); say('This design was changed somewhere else; you are seeing the newest.');
    });
  }, 3000);

  if (q.get('draft')) load(q.get('draft')); else { start(); if (q.get('base')) begin(q.get('base')); }
})();
