// What the front page decides from the room's one answer, with no page in it: tested under node (tests/test_front_js.py).
(function (root) {
  'use strict';
  function strip(p) { return '/' + String(p || '/').replace(/^\/+|\/+$/g, ''); }
  function parentOf(p) { p = strip(p); return p === '/' ? null : strip(p.slice(0, p.lastIndexOf('/'))); }
  // what has no name of its own comes after everything that has
  function byName(a, b) { return !a.unnamed !== !b.unnamed ? (a.unnamed ? 1 : -1) : String(a.name).toLowerCase() < String(b.name).toLowerCase() ? -1 : 1; }

  function place(view, path) { return (view.places || []).filter(function (p) { return p.path === strip(path); })[0] || null; }
  function childrenOf(view, path) {
    return (view.places || []).filter(function (p) { return p.path !== '/' && strip(p.parent) === strip(path); }).sort(byName);
  }
  // a place's address in words: `(ch96)` is the room's own mark for a folder whose name it does not know
  function where(path) { return strip(path).replace(/\/\(ch(\d+)\)(?=\/|$)/g, '/Unnamed folder (channel $1)'); }
  // the namespaces list: every top place, and below each one only the way to the open place and what is beside it
  function treeRows(view, open) {
    var rows = [], at = strip(open);
    function walk(path, depth) {
      childrenOf(view, path).forEach(function (p) {
        rows.push({ path: p.path, name: p.name, hint: p.hint, depth: depth, open: at === p.path });
        if (at === p.path || at.indexOf(p.path + '/') === 0) walk(p.path, depth + 1);
      });
    }
    walk('/', 0);
    return rows;
  }
  function booksOf(view, uuids) { return (uuids || []).map(function (u) { return view.books[u]; }).filter(Boolean); }
  // books of a place in two lists: the ones that hold code (with the services running from it), and the rest
  function split(books) {
    function isCode(b) { return b.role === 'repo' || b.kind === 'code book' || (b.services || []).length > 0; }
    return { books: books.filter(function (b) { return !isCode(b); }), code: books.filter(isCode) };
  }
  // find by name, on this computer: names that start with the words first, then the ones that hold them
  function find(view, words, most) {
    var q = String(words || '').trim().toLowerCase();
    if (!q) return [];
    var all = (view.places || []).filter(function (p) { return p.path !== '/'; }).map(function (p) {
      return { kind: 'place', name: p.name, unnamed: p.unnamed, where: where(p.path) + (/^with /.test(p.hint || '') ? ', ' + p.hint : ''), path: p.path };
    }).concat(Object.keys(view.books || {}).map(function (u) {
      var b = view.books[u];
      return { kind: 'book', name: String(b.label || u), unnamed: b.unnamed, where: b.place ? where(b.place) : 'no folder known', path: b.place || '/', book: u };
    }));
    function rank(x) { var n = x.name.toLowerCase(), i = n.indexOf(q); return i === 0 ? 0 : i > 0 ? 1 : x.where.toLowerCase().indexOf(q) >= 0 ? 2 : 3; }
    return all.filter(function (x) { return rank(x) < 3; })
      .sort(function (a, b) { return rank(a) - rank(b) || byName(a, b); }).slice(0, most || 12);
  }
  function ago(at, now) {
    var s = now - at;
    if (s < 60) return 'just now';
    var m = Math.round(s / 60), h = Math.round(s / 3600), d = Math.round(s / 86400);
    if (m < 60) return m + (m === 1 ? ' minute ago' : ' minutes ago');
    if (h < 24) return h + (h === 1 ? ' hour ago' : ' hours ago');
    return d + (d === 1 ? ' day ago' : ' days ago');
  }
  // "Checked …" for what is shown: the oldest of the open place's books, or the whole archive's
  function checkedAt(view, uuids) {
    if (view.older_index && (uuids || []).length) {
      var times = booksOf(view, uuids).map(function (b) { return b.checked_at; });
      return times.some(function (t) { return !t; }) ? null : Math.min.apply(null, times);
    }
    return view.checked_at;
  }
  // when the page should look again, in seconds from now. The room decides whether that look asks the archive anything. Only
  // the first look comes at once: one that brought nothing new is not followed by another before the usual time
  function nextLook(view, now, looked) {
    var due = view.next_try || (view.checked_at || 0) + view.every, wait = Math.ceil(due - now) + 1;
    return due <= now && looked ? view.every : Math.min(view.every, Math.max(5, wait));
  }
  // what the custodian's new mail did, in sentences
  function newsWords(news) {
    var keys = 0, answers = 0, offers = 0;
    (news || []).forEach(function (e) {
      if (e.kind === 'keys_collected') keys += (e.books || []).length;
      else if (e.kind === 'reply' || e.kind === 'project_learned') answers++;
      else if (e.kind === 'offered') offers++;
    });
    return [keys ? (keys === 1 ? 'The key of a book came' : 'The keys of ' + keys + ' books came') + ' from your custodian. You can open ' + (keys === 1 ? 'it' : 'them') + ' now.' : null,
      answers ? (answers === 1 ? 'A request of yours was' : answers + ' requests of yours were') + ' answered. See Waiting.' : null,
      offers ? 'Your custodian shared something new with you. See Waiting.' : null].filter(Boolean);
  }
  // what the page could not read, in sentences. Never silence: an empty list and an unread one look the same.
  // whether a look now has folders to look up that were never looked up
  function unreadYet(view) {
    return !view.read_once || Object.keys(view.books || {}).some(function (u) { return view.books[u].unread === 'not yet'; });
  }
  function whyWords(b, looking) { return looking && b.unread === 'not yet' ? 'Which folder it is in is being looked up now.' : b.why; }
  function notices(view, now, looking) {
    var out = [], s = view.seats || {};
    if (view.error) out.push('The archive did not answer the last time it was asked (' + view.error + '). This is what was known before.');
    if (!view.read_once && looking) out.push('This archive is being read for the first time. Its folders show here when that is done. With many books it can take a minute.');
    else if (!view.read_once) out.push('Nothing has been read from this archive yet, so places and seats may be missing here.');
    else if (s.note) out.push('Who has a seat where could not be read: ' + s.note + '. Places come from what your custodian sent you, so one may be missing.');
    else if (s.unread_again) out.push('Seats could not all be read again' + (s.unread_why ? ': ' + s.unread_why : '') + '. The ones from ' + (s.at && now ? ago(s.at, now) : 'before') + ' are shown.');
    else if (s.all_known === false) out.push('Not every place you have a seat on could be looked up, so some may be missing' + (s.why ? ': ' + s.why : '') + '.');
    (view.problems || []).forEach(function (p) {
      if (p.indexOf('who can open what') !== 0) out.push(p.charAt(0).toUpperCase() + p.slice(1) + '. It is tried again later.');
    });
    if (view.renamed) out.push(view.renamed);
    return out;
  }
  function seatWords(p) {
    var may = p.may || {};
    if (!may.known) return 'Your seat here was not read, so nothing is claimed.';
    var can = [];
    if (may.read) can.push('read everything below');
    if (may.write) can.push('write to the books below');
    if (may.seat_below) can.push('seat people on a place or book below');
    if (may.manage_listeners) can.push('add or remove readers here');
    if (may.seat_here) can.push('seat people here');
    return can.length ? 'You can ' + can.join(', ') + '.' : 'You have no seat here: you can see it. A seat comes from someone above, or from the custodian.';
  }
  // where to land: the place last worked in, else the person's own folder, else the list of places (D1)
  function landing(view, last) {
    if (last && (strip(last) === '/' || place(view, last))) return strip(last);
    var own = view.your_folder;
    return own && own.state === 'ready' && place(view, own.path) ? strip(own.path) : '/';
  }
  // where a browser that has not been here starts: the joined archive with the most books, and the first of equals
  function firstArchive(rows) {
    var joined = rows.filter(function (a) { return a.step === 'done'; });
    return (joined.length ? joined : rows).reduce(function (best, a) { return (a.books || 0) > (best.books || 0) ? a : best; }).name;
  }
  function href(archive, at) {
    var q = [];
    ['panel', 'book', 'folder', 'file'].forEach(function (k) { if (at[k]) q.push(k + '=' + encodeURIComponent(at[k])); });
    var p = strip(at.path);
    if (p === '/' && !q.length) q.push('all=1');       // the bare address opens where the person last worked
    return '/front/' + encodeURIComponent(archive) + (p === '/' ? '' : p.split('/').map(encodeURIComponent).join('/')) + (q.length ? '?' + q.join('&') : '');
  }

  var api = { where: where, unreadYet: unreadYet, whyWords: whyWords, strip: strip, parentOf: parentOf, place: place, childrenOf: childrenOf, treeRows: treeRows, booksOf: booksOf, split: split,
              find: find, ago: ago, checkedAt: checkedAt, nextLook: nextLook, newsWords: newsWords, notices: notices, seatWords: seatWords, landing: landing, firstArchive: firstArchive, href: href };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.rrFrontModel = api;
})(typeof window !== 'undefined' ? window : this);
