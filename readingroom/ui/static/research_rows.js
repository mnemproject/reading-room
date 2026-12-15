/* research_rows.js: the "what my AI has filed" listing (an extra page, /filed), read-only. It walks the data book `research` at
 * its decided layout (the timeline template the page passes in; a busy day adds an hour folder), newest first by the
 * time prefix, and shows each item's path with its date shard. Anything it finds under /timeline/ that is NOT in that layout is
 * shown too, as an "unsorted" row: nothing is silently dropped. It lists through the room's GET list route and writes nothing.
 * Text goes in through textContent only. Plain functions, so tests/research_rows_harness.js runs them under node. */
(function (root) {
  var ROOT = 'timeline';
  var LEAF = /^(\d{2})(\d{2})-([a-z0-9][a-z0-9-]*?)(?:-\d+)?\.yobj$/;
  function norm(p) { return String(p || '').replace(/^\/+/, '').replace(/\/+$/, ''); }
  function leaf(p) { return norm(p).split('/').pop(); }
  function digits(n, len) { return new RegExp('^[0-9]{' + len + '}$').test(n); }
  function realDate(y, m, d) {
    if (!digits(y, 4) || !digits(m, 2) || !digits(d, 2)) return false;
    var t = new Date(Date.UTC(+y, +m - 1, +d));
    return t.getUTCFullYear() === +y && t.getUTCMonth() === +m - 1 && t.getUTCDate() === +d;
  }
  // one path as a row. Dated only when it is exactly timeline/YYYY/MM/DD[/HH]/<leaf>.yobj with a real date and time; else unsorted.
  function parseRow(path) {
    var p = norm(path), s = p.split('/');
    var bad = { path: p, dated: false, unsorted: true, shard: '', date: '', time: '', topic: leaf(p) };
    if (s[0] !== ROOT || (s.length !== 5 && s.length !== 6)) return bad;
    var y = s[1], mo = s[2], d = s[3], hh = s.length === 6 ? s[4] : null, name = s[s.length - 1];
    if (!realDate(y, mo, d)) return bad;
    var m = LEAF.exec(name);
    if (!m) return bad;
    var hour, min;
    if (hh === null) { hour = m[1]; min = m[2]; }
    else { if (!digits(hh, 2) || +hh > 23 || +m[2] > 59) return bad; hour = hh; min = m[1]; }
    if (+hour > 23 || +min > 59) return bad;
    return { path: p, dated: true, unsorted: false, shard: y + '/' + mo + '/' + d, date: y + '-' + mo + '-' + d,
             time: hour + ':' + min, topic: m[3] };
  }
  function byNameDesc(a, b) { return a < b ? 1 : (a > b ? -1 : 0); }
  function listUrl(archive, book, folder, cursor) {
    return '/api/archives/' + encodeURIComponent(archive) + '/books/' + encodeURIComponent(book) + '/list?folder=' +
      encodeURIComponent(folder) + (cursor ? '&cursor=' + encodeURIComponent(cursor) : '');
  }
  // list(folder, cursor) -> Promise<{ok, entries, next, error}>. Walk timeline/ -> year -> month -> day [-> hour], newest first.
  // Bounded: `limit` rows in all, `perDay` rows from one day, `maxCalls` listings; every cut sets `truncated`.
  function collect(list, opts) {
    opts = opts || {};
    var limit = opts.limit || 50, perDay = opts.perDay || 200, maxUnsorted = opts.maxUnsorted || 200, maxCalls = opts.maxCalls === undefined ? 120 : opts.maxCalls;
    var calls = 0, rows = [], unsorted = [], truncated = false, error = '';
    function ls(folder) {            // every page of one folder, following next_cursor within the call budget
      var all = [];
      function page(cursor) {
        if (calls >= maxCalls) { truncated = true; return Promise.resolve(all); }
        calls++;
        return list('/' + folder + '/', cursor).then(function (r) {
          if (!r.ok) { error = r.error || 'could not list ' + folder; return all; }
          all = all.concat(r.entries || []);
          return r.next ? page(r.next) : all;
        });
      }
      return page('');
    }
    function addUnsorted(row) { if (unsorted.length < maxUnsorted) unsorted.push(row); else truncated = true; }
    function stray(e) { addUnsorted({ path: norm(e.path), dated: false, unsorted: true, shard: '', date: '', time: '', topic: leaf(e.path), folder: !!e.is_folder }); }
    function level(folder, depth) {
      if (rows.length >= limit) { truncated = true; return Promise.resolve(); }
      return ls(folder).then(function (entries) {
        if (depth < 3) {                       // timeline, year, month: only digit folders descend; the rest is unsorted
          var names = [];
          entries.forEach(function (e) {
            var n = leaf(e.path);
            if (depth === 0 && !e.is_folder && n === 'list.yobj') return;          // the timeline's own marker
            var ok = e.is_folder && digits(n, depth === 0 ? 4 : 2) && (depth !== 2 || realDate(folder.split('/')[1], folder.split('/')[2], n));
            if (ok) names.push(n); else stray(e);
          });
          names.sort(byNameDesc);
          return names.reduce(function (p, n) { return p.then(function () { return level(folder + '/' + n, depth + 1); }); }, Promise.resolve());
        }
        // a day (depth 3) or an hour inside a busy day (depth 4): leaves, newest first by their time prefix
        var leaves = [], hours = [];
        entries.forEach(function (e) {
          var n = leaf(e.path);
          if (e.is_folder && depth === 3 && digits(n, 2) && +n <= 23) hours.push(n);
          else if (e.is_folder) stray(e);
          else leaves.push(n);
        });
        // a busy day's hour folders hold the NEWER entries (they open once the day's direct entries are full): they go first
        hours.sort(byNameDesc);
        var made = 0;
        return hours.reduce(function (p, h) { return p.then(function () { return level(folder + '/' + h, 4); }); }, Promise.resolve()).then(function () {
          leaves.sort(byNameDesc).forEach(function (n) {
            var row = parseRow(folder + '/' + n);
            if (!row.dated) { addUnsorted(row); return; }
            if (made >= perDay || rows.length >= limit) { truncated = true; return; }
            made++; rows.push(row);
          });
        });
      });
    }
    return level(ROOT, 0).then(function () { return { rows: rows, unsorted: unsorted, truncated: truncated, error: error }; });
  }
  // which book to open: the one labelled exactly `research` (any case), else none: never the empty placeholder, never a guess
  function pickBook(options) {
    var live = (options || []).filter(function (o) { return o.value; });
    var exact = live.filter(function (o) { return /^research$/i.test(String(o.text || '').trim()); })[0];
    return exact ? exact.value : '';
  }
  function el(doc, tag, cls, text) { var e = doc.createElement(tag); if (cls) e.setAttribute('class', cls); if (text != null) e.textContent = text; return e; }
  // the room's browse page, opened on the item: /browse/<archive>/<book>?folder=<dir>/&select=<path>&open=1
  function browseHref(archive, book, path, isFolder) {
    var p = '/' + norm(path), dir = isFolder ? p.replace(/\/?$/, '/') : p.slice(0, p.lastIndexOf('/') + 1);
    return '/browse/' + encodeURIComponent(archive) + '/' + encodeURIComponent(book) + '?folder=' + encodeURIComponent(dir) +
      '&select=' + encodeURIComponent(p) + '&open=1';
  }
  function render(host, doc, result, opts) {
    opts = opts || {};
    host.textContent = '';
    if (result.error) host.appendChild(el(doc, 'p', 'note', result.error));
    if (!result.rows.length && !result.unsorted.length && !result.error && !result.truncated)
      host.appendChild(el(doc, 'p', null, 'Nothing is filed under /timeline/ yet.'));
    function row(r) {
      var d = el(doc, 'div', r.unsorted ? 'path-row unsorted' : 'path-row');
      d.appendChild(el(doc, 'span', 'chip', r.dated ? r.shard + (r.time ? ' ' + r.time : '') : 'unsorted: not in a date shard'));
      var b = el(doc, 'bdi', 'mono', '/' + r.path);     // <bdi>: a path with right-to-left text cannot reorder what is around it
      b.setAttribute('dir', 'ltr');
      if (opts.link) { var a = el(doc, 'a', 'hash'); a.setAttribute('href', opts.link(r)); a.appendChild(b); d.appendChild(a); }
      else d.appendChild(b);
      host.appendChild(d);
    }
    result.rows.forEach(row);
    if (result.unsorted.length) {
      host.appendChild(el(doc, 'h2', null, 'Unsorted'));
      host.appendChild(el(doc, 'p', 'note', 'These are under /timeline/ but not filed as ' + (opts.template || 'the timeline layout') + '. They are shown, not hidden.'));
      result.unsorted.forEach(row);
    }
    if (result.truncated) host.appendChild(el(doc, 'p', 'note', 'There is more. This list shows the newest items only.'));
  }
  var api = { parseRow: parseRow, collect: collect, render: render, listUrl: listUrl, realDate: realDate, browseHref: browseHref, pickBook: pickBook };
  if (typeof module !== 'undefined' && module.exports) { module.exports = api; return; }
  root.ResearchRows = api;
}(this));
