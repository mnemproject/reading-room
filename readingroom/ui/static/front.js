// The front page. It draws what the room knows (GET …/front, which asks the archive nothing), then says "look again"
// (POST …/front/check), and the ROOM decides whether that asks the archive its one question. Moving between places,
// finding and pinning use what is already here. A hidden tab does not look at all.
// Other scripts add to it through window.rrFront: `panels[name](host)`, `bookFiles(host, book)`, `ask(host, place, book)`.
(function () {
  'use strict';
  var M = window.rrFrontModel, $ = function (id) { return document.getElementById(id); }, enc = encodeURIComponent;
  var A = window.FRONT.archive || '', view = null, timer = null, looking = null, queued = null, looked = false, sent = 0, shown = 0, trouble = null, noList = null, nowhere = false, news = [];
  var joining = null, JOINING = ['mint', 'deposit', 'waiting', 'register', 'rejected'];       // session.JOIN_STEPS, without the ones that are no join
  var at = { path: window.FRONT.path || '/', panel: null, book: null, folder: null, file: null };
  var F = window.rrFront = { panels: {}, bookFiles: null, ask: null, el: el, api: api, button: button, go: go, look: look,
                             redraw: function () { return load(); }, archive: function () { return A; }, view: function () { return view; },
                             at: function () { return at; }, archives: function () { return archives; } };
  var archives = [];

  function el(tag, attrs, kids) {
    var n = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (attrs[k] == null || attrs[k] === false) return;
      if (k === 'text') n.textContent = attrs[k];
      else if (k === 'on') Object.keys(attrs.on).forEach(function (e) { n.addEventListener(e, attrs.on[e]); });
      else n.setAttribute(k, attrs[k] === true ? '' : attrs[k]);
    });
    (kids || []).forEach(function (c) { if (c != null) n.appendChild(typeof c === 'string' ? document.createTextNode(c) : c); });
    return n;
  }
  function button(text, act, cls) { return el('button', { type: 'button', class: cls == null ? 'secondary' : cls, text: text, on: { click: act } }); }
  // `{ok, j}`, and never a rejection: a room that does not answer is an answer the page can show
  function api(tail, opts) {
    return fetch('/api/archives/' + enc(A) + tail, opts).then(function (r) {
      return r.text().then(function (t) {
        var j; try { j = JSON.parse(t); } catch (e) { j = null; }
        if (!j || typeof j !== 'object') return { ok: false, j: { error: 'The room answered HTTP ' + r.status + '.' } };
        return { ok: r.ok, j: r.ok ? j : Object.assign({}, j, { error: j.error || (typeof j.detail === 'string' ? j.detail : 'The room answered HTTP ' + r.status + '.') }) };
      });
    }).catch(function () { return { ok: false, j: { error: 'Your Reading Room did not answer. It may have been closed.' } }; });
  }

  // ---------------------------------------------------------------- this browser's own memory: pins, and where you were
  var KEEP = { last: 'rr.front.last.', archive: 'rr.front.archive', desk: 'rr.ns.desk.' };
  function read(key) { try { return localStorage.getItem(key); } catch (e) { return null; } }
  function write(key, v) { try { localStorage.setItem(key, v); } catch (e) { /* a private window */ } }
  function desk() {
    var d; try { d = JSON.parse(read(KEEP.desk + A)); } catch (e) { d = null; }
    d = d && typeof d === 'object' ? d : {};
    return { pinned: Array.isArray(d.pinned) ? d.pinned : [], recent: Array.isArray(d.recent) ? d.recent : [] };
  }
  function pin(path) {
    var d = desk(), i = d.pinned.indexOf(path);
    if (i >= 0) d.pinned.splice(i, 1); else d.pinned.push(path);
    write(KEEP.desk + A, JSON.stringify(d));
    side();
    return i < 0;
  }

  // ---------------------------------------------------------------- moving: the address bar follows, nothing is asked
  function link(to, attrs, kids) {
    var a = el('a', Object.assign({ href: M.href(A, to) }, attrs || {}), kids);
    a.addEventListener('click', function (e) {
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      e.preventDefault(); go(to);
    });
    return a;
  }
  F.link = link;
  function go(to, how) {
    at = { path: M.strip(to.path == null ? at.path : to.path), panel: to.panel || null, book: to.book || null, folder: to.folder || null, file: to.file || null };
    if (how !== 'back') history[how === 'replace' ? 'replaceState' : 'pushState'](null, '', M.href(A, at));
    if (!at.panel) write(KEEP.last + A, at.path);
    if (how !== 'replace') news = [];           // read where they were shown
    closeSide();
    draw();
    if (how !== 'replace') { $('f-body').focus({ preventScroll: true }); window.scrollTo(0, 0); }
    if (view && view.older_index) look(false);      // an older index is asked about the open place only
  }
  function fromAddress() {
    var q = new URLSearchParams(location.search), rest = location.pathname.split('/').slice(3), path;
    try { path = '/' + rest.map(decodeURIComponent).join('/'); } catch (e) { path = '/'; }
    return { path: M.strip(path), panel: q.get('panel'), book: q.get('book'), folder: q.get('folder'), file: q.get('file') };
  }
  window.addEventListener('popstate', function () { go(fromAddress(), 'back'); });

  // ---------------------------------------------------------------- reading
  function load() {
    var mine = ++sent;
    return api('/front').then(function (r) {
      if (mine <= shown) return;
      shown = mine;
      if (!r.ok) { if (view) said(r.j.error); else broken(r.j.error); return; }
      take(r.j);
    });
  }
  function take(v) { document.querySelector('main').classList.remove('f-broken'); view = v; trouble = null; schedule(); draw(); }
  function said(why) { trouble = why; checked(); drawNotices(); schedule(60); }       // the page stays, with one line above it
  function look(force) {
    if (!A || document.hidden || joining) return Promise.resolve();
    // one at a time. A Refresh pressed during one is not lost: it runs when that one ends, once however often it was pressed
    function next() { queued = null; return look(true); }
    if (looking) return force ? queued = queued || looking.then(next, next) : looking;
    var mine = ++sent, asked = at.path;
    looking = api('/front/check', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                 body: JSON.stringify({ force: !!force, place: at.panel ? null : at.path }) }).then(function (r) {
      looking = null; looked = true;
      if (!r.ok) { if (view) { said(r.j.error); if (M.unreadYet(view)) draw(); } else broken(r.j.error); return; }
      shown = Math.max(shown, mine);            // an answer that set out before this one is the older
      news = news.concat(M.newsWords(r.j.news)).filter(function (n, i, all) { return all.indexOf(n) === i; });
      take(r.j);
      if (view.older_index && at.path !== asked && !at.panel) look(false);       // moved meanwhile: this place was not asked about
    });
    if (view && M.unreadYet(view)) draw(); else checked();        // the rows say that it is being read, not that it was not
    return looking;
  }
  function schedule(secs) {
    clearTimeout(timer); timer = null;
    if (document.hidden || !view) return;
    timer = setTimeout(function () { look(false); }, 1000 * (secs || M.nextLook(view, Date.now() / 1000, looked)));
  }
  document.addEventListener('visibilitychange', function () {
    if (document.hidden) { clearTimeout(timer); timer = null; return; }
    if (!joining) { look(false); return; }
    fetch('/api/archives?brief=1').then(function (r) { return r.json(); }).then(function (rows) {      // finished in another tab?
      var me = rows.filter(function (a) { return a.name === A; })[0];
      if (me && me.step !== joining) location.reload();
    }).catch(function () {});
  });
  setInterval(function () { if (!document.hidden) checked(); }, 30000);      // the words only: "2 minutes ago"

  // what the page itself says at first (front.html), again: while a read runs, and when it takes long
  function opening() {
    var b = $('f-body'); b.textContent = '';
    b.appendChild(el('h1', { text: A }));
    b.appendChild(el('p', { id: 'f-opening', class: 'note', role: 'status', text: 'Reading what this room knows about ' + A + '…' }));
    long();
  }
  function long() {
    var o = $('f-opening');
    setTimeout(function () { if (o && o.isConnected) o.textContent += ' This takes longer than usual. The room, or this computer, is busy.'; }, 8000);
  }
  function broken(why) {
    if (nowhere) return;                       // no archive at all: the welcome stays
    var b = $('f-body'); b.textContent = ''; delete b.dataset.at;
    document.querySelector('main').classList.add('f-broken');       // Waiting and Settings have nothing to open
    b.appendChild(el('h1', { text: 'This archive cannot be shown' }));
    b.appendChild(el('p', { class: 'note danger', text: why }));
    b.appendChild(el('p', {}, [button('Try again', function () { if (!A) { location.reload(); return; } opening(); load().then(function () { look(false); }); })]));
    if (!A) return;
    b.appendChild(el('p', { class: 'note' }, ['If it names somebody who is not you, choose yourself at the top of this page. If you have not finished joining, ', el('a', { href: '/join?archive=' + enc(A), text: 'go on with the join' }), '. Or open ', el('a', { href: '/old?archive=' + enc(A), text: 'the old front page' }), '.']));
  }

  // ---------------------------------------------------------------- drawing
  function draw() {
    if (!view) return;
    side(); crumbs(); checked(); drawNotices();
    var b = at.book && view.books[at.book], host = $('f-body'), shown = host.dataset.at, now = JSON.stringify([at, b ? !!b.has_key : null]);
    if (at.panel || at.book) {
      // a panel or a book keeps what the person has open or typed: only its own script draws it again
      if (shown === now && host.firstChild) { if (F.onView) F.onView(b); }
      else {
        host.textContent = ''; F.onView = F.reread = null; host.dataset.at = now;
        if (at.panel) panel(host); else book(host, b);
      }
    } else {
      // the same place drawn again with news in it: keep the open details and the focus
      var openD = shown === now && host.querySelector(':scope > details[open]');
      if (openD && (openD.contains(document.activeElement) || openD.querySelector('input'))) { around(host, openD); ask(); return; }
      var held = shown === now && document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.key : null;
      host.textContent = ''; host.dataset.at = now;
      placeBody(host, !!openD);
      if (held) { var again = host.querySelector('[data-key="' + window.CSS.escape(held) + '"]'); if (again) again.focus(); }
    }
    ask();
    document.title = (at.book && view.books[at.book] ? view.books[at.book].label : at.panel ? $('f-crumbs').lastChild.textContent : at.path === '/' ? A : M.where(at.path)) + ' · mnem';
  }
  // everything new except the open details, which the person is in the middle of
  function around(host, keep) {
    var fresh = el('div'), before = true;
    placeBody(fresh, false);
    var same = fresh.querySelector(':scope > details');
    Array.prototype.slice.call(host.childNodes).forEach(function (n) { if (n !== keep || !same) n.remove(); });
    Array.prototype.slice.call(fresh.childNodes).forEach(function (n) {
      if (n === same) before = false; else host.insertBefore(n, before && same ? keep : null);
    });
  }
  function ask() {
    var host = $('f-ask');
    host.hidden = !F.ask;
    if (F.ask) F.ask(host, at.panel ? null : at.path, at.book && view.books[at.book]);
  }
  function side() {
    var f = document.activeElement, held = f && f.dataset && $('f-side').contains(f) ? f.dataset.key : null;
    var d = desk(), pins = d.pinned.slice();
    (view.places || []).forEach(function (p) { if (p.starred && pins.indexOf(p.path) < 0) pins.push(p.path); });
    pins = pins.filter(function (p) { return M.place(view, p); });
    var box = $('f-pinned'); box.textContent = '';
    pins.forEach(function (p) { box.appendChild(el('li', {}, [sideLink(p, M.place(view, p).name, 0, 'pin', M.place(view, p).hint)])); });
    $('f-pinned-box').hidden = !pins.length;
    var tree = $('f-tree'); tree.textContent = '';
    tree.appendChild(el('li', {}, [sideLink('/', 'All of ' + A, 0)]));
    M.treeRows(view, at.path).forEach(function (r) { tree.appendChild(el('li', {}, [sideLink(r.path, r.name, r.depth + 1, null, r.hint)])); });
    if (held) { var again = $('f-side').querySelector('[data-key="' + window.CSS.escape(held) + '"]'); if (again) again.focus(); }
    var n = view.waiting.count, c = $('f-waiting-count');
    c.textContent = n; c.hidden = !n; c.setAttribute('aria-label', n + (n === 1 ? ' thing needs you' : ' things need you'));
    [['f-waiting-link', 'waiting'], ['f-settings-link', 'settings']].forEach(function (x) {
      var a = $(x[0]); a.href = M.href(A, { path: at.path, panel: x[1] });
      if (at.panel === x[1]) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
      a.onclick = function (e) { if (e.metaKey || e.ctrlKey || e.shiftKey) return; e.preventDefault(); go({ path: at.path, panel: x[1] }); };
    });
  }
  function sideLink(path, name, depth, list, hint) {
    var a = link({ path: path }, { title: M.where(path), 'data-key': (list || 'side') + path, 'aria-current': !at.panel && at.path === path ? 'page' : null }, [el('span', { class: 't' }, [name, hint ? ' ' : null, hint ? el('span', { class: 'hint', text: hint }) : null])]);
    a.style.paddingLeft = (14 + depth * 12) + 'px';
    return a;
  }
  function crumbs() {
    var nav = $('f-crumbs'); nav.textContent = '';
    var steps = [[A, { path: '/' }]], segs = at.path.split('/').filter(Boolean);
    if (at.panel) steps.push([at.panel === 'waiting' ? 'Waiting' : 'Settings', null]);
    else {
      segs.forEach(function (s, i) {
        var p = '/' + segs.slice(0, i + 1).join('/'), n = M.place(view, p);
        steps.push([n ? n.name : M.where(s).slice(1), { path: p }]);
      });
      if (at.book) {
        steps.push([(view.books[at.book] || {}).label || 'A book', { path: at.path, book: at.book }]);
        (at.folder || '').split('/').filter(Boolean).forEach(function (s, i, all) {
          steps.push([s, { path: at.path, book: at.book, folder: '/' + all.slice(0, i + 1).join('/') }]);
        });
        if (at.file) steps.push([at.file.split('/').pop().replace(/\.yobj$/, ''), null]);
      }
    }
    steps.forEach(function (s, i) {
      if (i) nav.appendChild(el('span', { class: 'sep', 'aria-hidden': 'true', text: '/' }));
      nav.appendChild(i === steps.length - 1 ? el('span', { 'aria-current': 'location', text: s[0] }) : link(s[1], {}, [s[0]]));
    });
  }
  function checked() {
    var t = $('f-checked'), b = $('f-refresh');
    b.setAttribute('aria-disabled', String(!!looking));       // not `disabled`, which would throw the keyboard off it
    if (looking) { t.textContent = 'Looking for news…'; return; }
    if (!view) { t.textContent = ''; return; }
    var p = !at.panel && M.place(view, at.path), when = M.checkedAt(view, at.book ? [at.book] : p ? p.books : []);
    t.textContent = when ? 'Checked ' + M.ago(when, Date.now() / 1000) : 'Not checked yet';
  }
  function drawNotices() {
    var host = $('f-notices'), said = joining ? [] : (trouble ? [trouble + ' This is what was known before.'] : []).concat(noList || [], news, M.notices(view, Date.now() / 1000, !!looking)), was = host.dataset.said, now = JSON.stringify(said);
    if (was === now) return;
    host.dataset.said = now; host.textContent = '';
    said.forEach(function (text) { host.appendChild(el('p', { class: 'f-notice', text: text })); });
  }

  function panel(host) {
    var draws = F.panels[at.panel];
    if (draws) return draws(host);
    host.appendChild(el('p', { class: 'note', text: 'There is no such page here.' }));
  }

  // ---------------------------------------------------------------- an archive the person is still joining: nothing to read yet
  function joinBody(host) {
    host.appendChild(el('h1', { text: A }));
    host.appendChild(el('p', { text: joining === 'waiting' ? 'Your request to join is with the custodian. Your books show here when it is answered.' : joining === 'rejected' ? 'Your request to join was answered, and you are not in this archive yet.' : 'You have not finished joining this archive.' }));
    host.appendChild(el('p', {}, [el('a', { class: 'btn primary', href: '/join?archive=' + enc(A), text: joining === 'waiting' || joining === 'rejected' ? 'See how it stands' : 'Go on with the join' })]));
    var me = archives.filter(function (a) { return a.name === A; })[0], others = me ? (me.identities || []).filter(function (i) { return i !== me.identity; }) : [];
    if (others.length) host.appendChild(el('p', { class: 'note', text: 'This is about ' + String(me.identity).split('--')[0] + ', who this room acts as now. For what '
      + others.map(function (i) { return i.split('--')[0]; }).join(' or ') + ' has here, change the name at the top of this page.' }));
  }

  // ---------------------------------------------------------------- a place: folders, books, code and services
  function placeBody(host, openDetails) {
    var p = M.place(view, at.path), root = at.path === '/';
    if (joining) { joinBody(host); return; }
    if (!p && !root) {
      host.appendChild(el('h1', { text: 'No place here by that name' }));
      host.appendChild(el('p', { class: 'note', text: M.where(at.path) + ' is not among the places this room knows in ' + A + '. It may be archived, or your seat on it may have ended.' }));
      host.appendChild(el('p', {}, [link({ path: '/' }, {}, ['See all of ' + A])]));
      return;
    }
    var head = el('div', { class: 'f-head' }, [el('h1', { text: root ? A : p.name })]);
    if (!root) head.appendChild(pinButton(at.path));
    host.appendChild(head);
    if (!root) host.appendChild(details(p, openDetails));
    if (p && p.unnamed && !p.ask_key) host.appendChild(el('p', { class: 'note', text: 'This folder’s name has not reached this room (channel ' + p.channel + '). '
      + (p.seat_known && !p.seat && p.books.length ? 'You have books in it but no seat on the folder itself.' : 'No message to you has said what it is called.') }));
    if (root) yours(host);
    if (p && p.ask_key) host.appendChild(el('p', { class: 'note' }, [
      'This place’s name and books are locked: you do not have its key yet. ', el('a', { href: '/browse/' + enc(A) + '/' + enc(p.ask_key), text: 'Ask for its key' }), '.']));
    var kids = M.childrenOf(view, at.path), parts = M.split(M.booksOf(view, p ? p.books : []));
    if (kids.length) section(host, 'Folders', kids.map(folderRow));
    if (parts.books.length) section(host, 'Books', parts.books.map(bookRow));
    if (parts.code.length) section(host, 'Code and services', parts.code.map(bookRow));
    if (root && view.loose.length) outside(host);
    if (root) offered(host);
    if (!kids.length && !parts.books.length && !parts.code.length && !(root && view.loose.length)) {
      host.appendChild(el('p', { class: 'note', text: !view.read_once ? (looking ? 'Being read now.' : 'Not read yet.') : (view.seats.note || view.seats.all_known === false)
        ? 'Nothing that this room knows of. Some places could not be looked up.' : root ? 'You have no seat on any place in this archive yet. One shows here once an invite or your custodian seats you.' : 'Nothing here yet.' }));
    }
  }
  // the person's own folder: where it is, that it is being made, or that there are several
  function yours(host) {
    var y = view.your_folder || {}, at = y.state === 'several' ? y.folders : y.state === 'ready' ? [y] : [];
    if (!y.words) return;
    host.appendChild(el('p', { class: 'note' }, at.length ? [at.length > 1 ? 'Your folders: ' : 'Your folder: '].concat(at.map(function (f, i) {
      return el('span', {}, [i ? ', ' : null, link({ path: f.namespace }, {}, [f.path])]);
    })) : [y.words]));
  }
  function section(host, title, rows) { host.appendChild(el('h2', { text: title })); host.appendChild(el('ul', { class: 'f-rows' }, rows)); }
  function outside(host) {       // one reason for all of them is said once, above them
    var books = M.booksOf(view, view.loose), whys = books.map(function (b) { return b.why && M.whyWords(b, !!looking); });
    var one = whys.length > 1 && whys[0] && whys.every(function (w) { return w === whys[0]; });
    section(host, 'Books outside the folders', books.map(function (b) { return bookRow(b, one); }));
    if (one) host.insertBefore(el('p', { class: 'note', text: 'For each of these: ' + whys[0].charAt(0).toLowerCase() + whys[0].slice(1) }), host.lastChild);
  }
  function folderRow(p) {
    var inside = M.childrenOf(view, p.path).length, n = p.books.length, words = [];
    if (inside) words.push(inside + (inside === 1 ? ' folder' : ' folders'));
    if (n) words.push(n + (n === 1 ? ' book' : ' books'));
    return el('li', {}, [link({ path: p.path }, { class: 'name', 'data-key': 'p' + p.path }, [el('span', { class: 'glyph', 'aria-hidden': 'true', text: '▸' }), p.name, p.hint ? ' ' : null, p.hint ? el('span', { class: 'hint', text: p.hint }) : null]),
                         el('span', { class: 'state', text: words.join(', ') })]);
  }
  function bookRow(b, said) {
    var li = el('li', {}, [link({ path: b.place || at.path, book: b.uuid }, { class: 'name', 'data-key': 'b' + b.uuid }, [
      el('span', { class: 'glyph', 'aria-hidden': 'true', text: '▤' }), b.label || b.uuid]), stateOf(b)]);
    var more = [];
    if (b.new) more.push(el('span', { class: 'chip ok', text: 'new' }));
    if (b.why && said !== true) more.push(el('span', { text: M.whyWords(b, !!looking) }));
    if (b.unnamed) more.push(el('span', { text: 'Its name has not reached you yet.' }));
    if (b.services && b.services.length) more.push(services(b));
    if (more.length) li.appendChild(el('div', { class: 'more' }, more.reduce(function (all, n) { return all.concat(all.length ? [' ', n] : [n]); }, [])));
    return li;
  }
  // the services of a book, in words: the exact time is on hover. "As of", not "checked": it is what the custodian last wrote
  // down, and nobody asked the service itself
  function services(b) {
    var host = window.rrServices.list(b.services_told === false ? Object.assign({}, b, { services_known: true }) : b);
    Array.prototype.forEach.call(host.querySelectorAll('.service'), function (n, i) {
      var s = b.services[i], c = n.querySelector('.chip'), at = new Date(s.last_change || NaN).getTime() / 1000, exact = c.textContent, st = String(s.status || 'unknown');
      if (isNaN(at)) return;
      c.textContent = st.charAt(0).toUpperCase() + st.slice(1) + ', as of ' + M.ago(at, Date.now() / 1000);
      c.title = exact + '. ' + c.title.charAt(0).toUpperCase() + c.title.slice(1);
    });
    return host;
  }
  function stateOf(b) { return el('span', { class: 'state ' + b.state, text: b.words }); }
  function pinButton(path) {
    var on = desk().pinned.indexOf(path) >= 0, b = button('', null, 'f-pin');
    function paint() { b.textContent = on ? '★ Pinned' : '☆ Pin'; b.setAttribute('aria-pressed', String(on)); b.title = on ? 'Take it off the list on the left' : 'Keep it on the left, in this browser'; }
    b.addEventListener('click', function () { on = pin(path); paint(); });
    paint();
    return b;
  }
  function offered(host) {
    var books = ((view.offered || {}).books || []).filter(function (b) { return !b.held; });
    if (!books.length) return;
    host.appendChild(el('h2', { text: 'Shared with you' }));
    host.appendChild(el('p', { class: 'note' }, ['Books your custodian shared that you do not have yet. What to do about each is in ', el('a', { href: '/mailbox/' + enc(A), text: 'their message' }), '.']));
    host.appendChild(el('ul', { class: 'f-rows' }, books.map(function (b) {
      return el('li', {}, [el('span', { class: 'name', text: b.label || b.purpose || b.book_uuid }), el('span', { class: 'state', text: 'Not yours yet' })]);
    })));
  }

  // ---------------------------------------------------------------- Details: numbers, addresses and hashes live here
  function lines(pairs) {
    var dl = el('dl');
    pairs.forEach(function (x) { if (x[1] != null) { dl.appendChild(el('dt', { text: x[0] })); dl.appendChild(el('dd', {}, [x[1]])); } });
    return dl;
  }
  function star(b, isPlace) {
    var note = el('span', { class: 'note mono' }), on = view.stars_known ? !!b.starred : null;
    return el('span', {}, [isPlace ? window.rrStar.namespaceButton(A, b.path, on, note) : window.rrStar.button(A, b.uuid, on, note), ' ', note]);
  }
  function details(p, open) {
    var d = el('details', { class: 'f-details', open: open }, [el('summary', { text: 'Details' })]), filled = false;
    function fill() {
      if (filled) return; filled = true;
      var acts = el('span');
      d.appendChild(lines([
        ['Address', el('span', { class: 'mono', text: M.where(p.path) })],
        ['Channel', p.channel == null ? null : window.chainText.channel(p.channel)],
        ['Your seat', el('span', {}, [p.seat ? (p.seat === 'actant' ? 'You read and write' : 'You read') : p.seat_known ? 'None' : 'Not read'])],
        ['', M.seatWords(p)],
        ['Known as', p.recorded_as ? 'an older record calls it ' + p.recorded_as : null],
        ['Known from', p.invited_as ? 'an invite named it (as ' + p.invited_as + ')' : p.by_record ? 'a record, not the chain' : null],
        ['People', p.channel == null ? null : acts],
        ['Star', p.named === false || p.channel == null ? null : star(p, true)],
        ['More', el('span', {}, [el('a', { href: '/n/' + enc(A) + '/design', text: 'Design folders' }), ' · ', el('a', { href: '/wizards/' + enc(A), text: 'Set up namespaces with your chat' }),
                                  ' · ', el('a', { href: '#', text: 'Archived here', on: { click: function (e) { e.preventDefault(); go({ path: at.path, panel: 'settings', folder: 'archived' }); } } })])],
      ]));
      api('/front/place?path=' + enc(p.path)).then(function (r) {      // the people, from this computer
        acts.appendChild(r.ok ? window.rrSeats.actions(A, p, r.j.people) : el('span', { class: 'note danger', text: r.j.error }));
        if (r.ok && !acts.textContent) acts.textContent = 'Seating people here takes a seat above it.';
      });
    }
    d.addEventListener('toggle', function () { if (d.open) fill(); });
    if (open) fill();
    return d;
  }

  // ---------------------------------------------------------------- a book, open in the page
  function book(host, b) {
    if (!b) {
      host.appendChild(el('h1', { text: 'This room does not have that book' }));
      host.appendChild(el('p', { class: 'note', text: 'It may be archived, or its key may never have reached this computer.' }));
      return;
    }
    if (b.new) api('/books/' + enc(b.uuid) + '/seen', { method: 'POST' });       // opened: no longer news
    var state = stateOf(b);
    host.appendChild(el('div', { class: 'f-head' }, [el('h1', { text: b.label || b.uuid }), state,
      el('a', { class: 'btn secondary', text: 'Open full workspace', href: '/browse/' + enc(A) + '/' + enc(b.uuid) + (at.folder ? '?folder=' + enc(at.folder + '/') : '') })]));
    F.onView = function (now) {
      if (!now) return;
      var next = stateOf(now); state.replaceWith(next); state = next;
      if (F.filesView) F.filesView(now);
    };
    F.filesView = null;
    host.appendChild(bookDetails(b));
    if (b.services_told === false) host.appendChild(el('p', { class: 'note', text: 'Only people who can write in this book are told what runs from it.' }));
    else if (b.services && (b.services.length || b.services_known === false)) host.appendChild(el('p', {}, [services(b)]));
    if (!b.has_key) {
      host.appendChild(el('p', { class: 'note' }, ['You do not have this book’s key yet, so its files cannot be opened. ', el('a', { href: '/browse/' + enc(A) + '/' + enc(b.uuid), text: 'Ask for the key' }), '.']));
      return;
    }
    var files = el('div', { class: 'f-files' });
    host.appendChild(files);
    if (F.bookFiles) F.bookFiles(files, b);
  }
  function bookDetails(b) {
    var d = el('details', { class: 'f-details' }, [el('summary', { text: 'Details' })]);
    d.addEventListener('toggle', function once() {
      if (!d.open) return;
      d.removeEventListener('toggle', once);
      var saved = el('span'), drive = el('span'), seat = el('span');
      // the block it was anchored in takes a question to the index, so it is asked for by hand, never on its own
      saved.appendChild(button('Look it up', function (e) {
        window.busy.wrap(e.target, api('/books/' + enc(b.uuid) + '/head')).then(function (r) {
          var h = (r.ok && r.j.head) || {}, why = !r.ok ? r.j.error : r.j.error || h.error;
          saved.textContent = why ? 'It could not be read: ' + why : r.j.empty ? 'Nothing saved yet' : h.anchored_block != null ? '' : 'Not known';
          if (h.anchored_block != null) saved.appendChild(window.chainText.block(h.anchored_block));
        });
      }));
      seat.appendChild(document.createTextNode((b.seat ? (b.seat === 'actant' ? 'You read and write' : 'You read') : b.seat_known ? 'None of its own' : 'Not read') + ' '));
      seat.appendChild(window.rrSeats.actions(A, b, []));
      d.appendChild(lines([
        ['Book', el('span', { class: 'mono', text: b.uuid })],
        ['Channel', b.channel == null ? 'Not known' : window.chainText.channel(b.channel)],
        ['Latest version', b.root ? window.chainText.kuri(b.root, b.channel, true) : 'Not known'],
        ['Saved in block', saved],
        ['Key', b.has_key ? 'On this computer' : 'Not yet'],
        ['Your seat', seat],
        ['Purpose', b.purpose || null],
        ['Project', b.project_uuid ? el('span', { class: 'mono', text: b.project_uuid }) : null],
        ['mnemdrive', drive],
        ['Ask by hand', !F.fillIn ? null : el('span', { class: 'f-asks' }, [['grant_read', 'to read it'], ['grant_write', 'to write to it']].concat(b.kind === 'code book' ? [['deploy_service', 'to run its service'], ['link_domain', 'for a web address']] : []).map(function (x) {
          return button(x[1], function () { F.fillIn({ ask: x[0], key: b.uuid }); });       // opens the form, filled in; files nothing
        }))],
        ['Star', b.channel == null ? null : star(b, false)],
      ]));
      drive.appendChild(button('Look it up', function (e) {
        window.busy.wrap(e.target, api('/drive?about=0').then(function (r) {
          if (!r.ok || !r.j.url) return r.ok ? 'Not set up for this archive' : r.j.error;
          return api('/books/' + enc(b.uuid) + '/drive/status').then(function (s) {
            var asked = s.j.asked && s.j.asked.waiting;
            return !s.ok ? s.j.error : s.j.state === 'on' ? 'On it' : s.j.state === 'key_pending' ? 'Connecting' : s.j.state === 'off' ? (asked ? 'Asked, waiting' : 'Not on it') : 'Not known';
          });
        })).then(function (words) { drive.textContent = words; });
      }));
    });
    return d;
  }

  // ---------------------------------------------------------------- the find box
  (function () {
    var box = $('f-find'), list = $('f-found'), found = [], on = -1;
    function close() { list.hidden = true; box.setAttribute('aria-expanded', 'false'); box.removeAttribute('aria-activedescendant'); on = -1; }
    function open(x) { close(); box.value = ''; go(x.kind === 'book' ? { path: x.path, book: x.book } : { path: x.path }); }
    function mark(i) {
      on = i;
      Array.prototype.forEach.call(list.children, function (li, k) { li.setAttribute('aria-selected', String(k === on)); });
      if (on >= 0) { box.setAttribute('aria-activedescendant', 'f-found-' + on); list.children[on].scrollIntoView({ block: 'nearest' }); }
    }
    box.addEventListener('input', function () {
      found = view ? M.find(view, box.value) : [];
      list.textContent = '';
      if (!box.value.trim()) { close(); return; }
      found.forEach(function (x, i) {
        list.appendChild(el('li', { role: 'option', id: 'f-found-' + i, 'aria-selected': 'false', on: { mousedown: function (e) { e.preventDefault(); open(x); } } },
          [x.name, el('span', { class: 'where', text: (x.kind === 'book' ? 'book in ' : '') + x.where })]));
      });
      if (!found.length) list.appendChild(el('li', { class: 'note', text: view ? 'Nothing here by that name.' : 'This archive is still being read.' }));
      list.hidden = false; box.setAttribute('aria-expanded', 'true');
      if (found.length) mark(0);
    });
    box.addEventListener('keydown', function (e) {
      if (e.isComposing) return;                // Enter that ends a word in Tamil or Japanese is not the answer yet
      if (e.key === 'Escape') { close(); return; }
      if (!found.length || list.hidden) return;
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); mark((on + (e.key === 'ArrowDown' ? 1 : found.length - 1)) % found.length); }
      if (e.key === 'Enter' && on >= 0) { e.preventDefault(); open(found[on]); }
    });
    box.addEventListener('blur', close);
  })();

  // ---------------------------------------------------------------- the archive picker, the list on a phone
  function closeSide() { $('f-side').classList.remove('open'); $('f-side-open').setAttribute('aria-expanded', 'false'); }
  $('f-side-open').addEventListener('click', function () { $('f-side').classList.add('open'); this.setAttribute('aria-expanded', 'true'); $('f-side-close').focus(); });
  $('f-side-close').addEventListener('click', function () { closeSide(); $('f-side-open').focus(); });
  $('f-side').addEventListener('keydown', function (e) { if (e.key === 'Escape' && this.classList.contains('open')) { closeSide(); $('f-side-open').focus(); } });
  $('f-refresh').addEventListener('click', function () {
    F.fresh = true;                                      // the open folder's next read asks again, whatever is kept
    look(true).then(function () { if (F.fresh && at.book && F.reread && !document.hidden) F.reread(); F.fresh = false; });
  });
  $('f-archive').addEventListener('change', function () { location.href = '/front/' + enc(this.value); });

  // the rest of an older link (`/?archive=…&ask=activate&…`) goes along
  function onTo(archive, q) {
    q.delete('archive');
    location.replace('/front/' + enc(archive) + (String(q) ? '?' + q : ''));
  }
  function start() {
    var q = new URLSearchParams(location.search), kept = read(KEEP.archive), asked = q.get('archive');
    // the archive this browser last had open is opened at once. If this room no longer holds it, the list says so there
    if (!A && kept && (!asked || asked === kept)) { onTo(kept, q); return; }
    long();
    fetch('/api/archives?brief=1').then(function (r) { if (!r.ok) throw new Error(); return r.json(); }).then(function (rows) {
      archives = rows;
      var pick = $('f-archive'); pick.textContent = '';
      rows.forEach(function (a) { pick.appendChild(el('option', { value: a.name, text: a.name + (JOINING.indexOf(a.step) >= 0 ? ' (not joined yet)' : '') })); });
      if (!rows.length) {
        nowhere = true; $('f-body').textContent = ''; document.querySelector('main').classList.remove('f-broken');
        $('f-body').appendChild(el('h1', { text: 'Welcome' }));
        document.querySelector('main').classList.add('f-none');       // nothing to find, refresh or open: only the version stays
        $('f-body').appendChild(el('p', { text: 'Your Reading Room is not in an archive yet. Set it up, or go on where you stopped.' }));
        $('f-body').appendChild(el('p', {}, [el('a', { class: 'btn primary', href: '/join', text: 'Set up your Reading Room' })]));
        if (F.noArchive) F.noArchive($('f-body'));
        return;
      }
      if (!A) {
        var want = asked || kept, known = rows.some(function (a) { return a.name === want; });
        // the rest of an older link goes along, but never to another archive than it names
        onTo(known ? want : M.firstArchive(rows), asked && !known ? new URLSearchParams() : q);
        return;
      }
      var me = rows.filter(function (a) { return a.name === A; })[0], note = $('f-archive-note');
      if (!me && kept === A) { write(KEEP.archive, ''); onTo(M.firstArchive(rows), new URLSearchParams()); return; }     // gone since this browser last had it open
      if (me) write(KEEP.archive, A);
      else pick.insertBefore(el('option', { value: A, text: A }), pick.firstChild);
      pick.value = A;
      if (me && !me.books && JOINING.indexOf(me.step) >= 0) { joining = me.step; document.querySelector('main').classList.add('f-joining'); clearTimeout(timer); draw(); }
      if (me && me.identity) { note.textContent = 'You are ' + me.identity.split('--')[0]; note.title = me.identity; note.hidden = false; }
    }).catch(function () {
      if (!A) { broken('Your Reading Room did not answer. It may have been closed.'); return; }      // else the page's own read says it
      $('f-archive').textContent = ''; $('f-archive').appendChild(el('option', { value: A, text: A }));
      noList = 'The list of your archives could not be read.'; if (view) drawNotices();
    });
    if (!A) return;
    // a link from another page that opens the form filled in: `?ask=activate&scope=book&key=…`
    if (q.get('ask')) F.prefill = { ask: q.get('ask'), namespace: q.get('namespace'), scope: q.get('scope'), key: q.get('key') };
    var here = F.prefill ? Object.assign(fromAddress(), { panel: 'settings', folder: 'request' }) : fromAddress(), plain = here.path === '/' && !location.search;
    if (!plain) at = here;                      // so that "Try again", after a first read that failed, opens what was asked for
    api('/front').then(function (r) {
      if (nowhere) return;
      if (!r.ok) { broken(r.j.error); return; }
      view = r.j;
      go(plain ? { path: M.landing(view, read(KEEP.last + A)) } : here, 'replace');
      look(false);
    });
  }
  // after the scripts below this one have added their parts: a quick answer would find no Waiting to open
  document.addEventListener('DOMContentLoaded', start);
})();
