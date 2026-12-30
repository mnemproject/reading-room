// browse.js — the archive workstation. A folder is a grid of icons: single-click selects (the context
// panel shows the object), double-click enters a folder or opens the object in the viewer. The toolbar
// acts on the selection; the windows (context panel, pending actions, messages, session info) float
// over the canvas and persist where you leave them.
//
// THE MODEL: a yObj is METADATA. With `source.ypath` it is a record ABOUT a media object stored
// content-addressed in the book — the panel shows the record, and Open / Download act on THAT media,
// fetched BY KURI with the type from `source.mime_type`. No `source` → a non-media record: metadata
// only. A raw content leaf opens/downloads itself and shows its companion record (`<leaf>.yobj`).
//
// PENDING = staged locally, not yet stored (pushed). The pending log is overlaid on the anchored
// listing: staged objects and the folders they imply are marked pending, a staged edit marks an
// anchored icon pending, a staged delete strikes it. A staged media object already sits durably in the
// store (write-through at stage time), so it opens by its content kuri before any push. A NEW FOLDER is
// staged intent: it is a place you named; it lands when you add to it and store.
(function () {
  var A = window.BROWSE.archive, B = window.BROWSE.book, W = window.rrWindows;
  var $ = function (id) { return document.getElementById(id); };
  var base = '/api/archives/' + encodeURIComponent(A) + '/books/' + encodeURIComponent(B);
  var media = '/media/' + encodeURIComponent(A) + '/' + encodeURIComponent(B);
  var folder = '/', cursor = null, selectedTile = null, selectedEntry = null, selectedContent = null;
  var panelEntry = null;   // the object the context panel is showing — see showContext
  var recordCache = {}, rootEntries = [];
  var recordReads = {}, recordGen = 0;   // loadRecord's reads in flight, by path; a refresh bumps the generation
  var listed = [];         // the open folder's entries (every page shown so far) — the viewer finds a video's subtitles here
  var pending = { adds: {}, deletes: {}, rows: [] };
  var NEWKEY = 'rr-newfolders:' + A + '/' + B;
  var session = { book: null, chain: null, head: null };

  // ------------------------------------------------------------------ helpers
  // every caller reads `.ok` and `.j.error`, so a transport failure (the server restarted mid-push,
  // the network dropped) resolves in that same shape rather than rejecting: an unhandled rejection
  // here silently skipped the caller's `.then` and left buttons disabled with nothing reported.
  function api(path, opts) {
    return fetch(path, opts).then(function (r) {
      return r.text().then(function (t) {
        var j; try { j = JSON.parse(t); } catch (e) { j = { error: t }; }
        return { ok: r.ok, j: j, status: r.status };
      });
    }).catch(function (e) { return { ok: false, j: { error: String(e && e.message || e) }, status: 0 }; });
  }
  function post(path, fields) { var fd = new FormData(); Object.keys(fields || {}).forEach(function (k) { fd.append(k, fields[k]); }); return api(path, { method: 'POST', body: fd }); }
  function leafUrl(path, dl) { return media + '?path=' + encodeURIComponent(path) + (dl ? '&download=1' : ''); }
  function contentUrl(c, dl) {
    var q = c.kuri ? 'kuri=' + encodeURIComponent(c.kuri) + '&path=' + encodeURIComponent(c.name || '')
                   : 'path=' + encodeURIComponent(c.path);
    return media + '?' + q + (dl ? '&download=1' : '') + (c.mime ? '&type_hint=' + encodeURIComponent(c.mime) : '');
  }
  function norm(p) { p = '/' + (p || '').replace(/^\/+/, ''); return p.replace(/\/+$/, '') || '/'; }
  function parentOf(p) { p = norm(p); if (p === '/') return null; return norm(p.slice(0, p.lastIndexOf('/'))); }
  function baseName(p) { return norm(p).split('/').pop(); }
  function ext(p) { var b = baseName(p); return b.indexOf('.') > 0 ? b.split('.').pop().toLowerCase() : ''; }
  function fmtSize(n) {
    if (n == null || n === '') return '';
    n = Number(n); if (n < 1024) return n + ' B';
    var u = ['KB', 'MB', 'GB', 'TB'], i = -1;
    do { n /= 1024; i++; } while (n >= 1024 && i < u.length - 1);
    return (n < 10 ? n.toFixed(1) : Math.round(n)) + ' ' + u[i];
  }
  function fmtTime(s) { if (!s) return ''; var d = new Date(s); return isNaN(d) ? String(s) : d.toLocaleString(); }
  function shortHash(k) { k = String(k || ''); return k.length > 22 ? k.slice(0, 14) + '…' + k.slice(-6) : k; }
  function inBook(ypath) { if (!ypath) return null; var pre = '/' + B; return ypath.indexOf(pre + '/') === 0 ? ypath.slice(pre.length) : ypath; }
  function kuriFromYpath(yp) { var m = /\/blake3\/[0-9a-f]{2}\/[0-9a-f]{2}\/([0-9a-f]{64})\.[a-z0-9]+$/i.exec(yp || ''); return m ? 'blake3://' + m[1].toLowerCase() : null; }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }

  var IMG = ['png', 'jpg', 'jpeg', 'gif', 'webp', 'avif'], IMG_ALL = IMG.concat(['heic', 'heif', 'tif', 'tiff', 'bmp']);
  var VID = ['mp4', 'webm', 'mov', 'm4v', 'mkv'], AUD = ['mp3', 'wav', 'ogg', 'm4a', 'flac', 'opus', 'aac'];
  var TXT = ['txt', 'md', 'csv', 'log'], REC = ['yobj', 'json', 'ytype'];
  function kindFromMime(m) {
    m = (m || '').toLowerCase().split(';')[0].trim(); if (!m) return null;
    // "no type known" says nothing: the extension decides (a `.cast` stored before the room knew its type)
    if (m === 'application/octet-stream') return null;
    if (m.indexOf('image/') === 0) return 'image'; if (m.indexOf('video/') === 0) return 'video';
    if (m.indexOf('audio/') === 0) return 'audio'; if (m.indexOf('application/pdf') === 0) return 'pdf';
    if (m.indexOf('application/x-asciicast') === 0) return 'terminal';
    if (m.indexOf('text/') === 0) return 'text'; return 'file';
  }
  function kindOf(e) {
    if (e.is_folder) return 'folder';
    var x = ext(e.path);
    if (IMG_ALL.indexOf(x) >= 0) return 'image'; if (VID.indexOf(x) >= 0) return 'video'; if (AUD.indexOf(x) >= 0) return 'audio';
    if (x === 'pdf') return 'pdf'; if (x === 'cast') return 'terminal'; if (REC.indexOf(x) >= 0) return 'record'; if (TXT.indexOf(x) >= 0) return 'text';
    return 'file';
  }
  function inlineOK(kind, mime, path) {
    if (kind === 'image') { var m = (mime || '').split(';')[0]; return m ? ['image/png', 'image/jpeg', 'image/gif', 'image/webp', 'image/avif'].indexOf(m) >= 0 : IMG.indexOf(ext(path)) >= 0; }
    return kind === 'video' || kind === 'audio' || kind === 'pdf' || kind === 'text' || kind === 'terminal';
  }
  function typeLabel(e) {
    if (e.is_folder) return 'folder';
    var t = (e.ytype || '').replace(/^\/ytypes\//, '').replace(/\/$/, '');
    if (e.staged && (!t || t === 'document')) { var k = kindOf(e); if (k !== 'file' && k !== 'record') return k; }
    return t || kindOf(e);
  }
  function ytypeName(y) { return (y || '').replace(/^\/ytypes\//, '').replace(/\/$/, ''); }
  // the media a record points at, if any. `stagedLeaf` — when the media leaf itself is staged, its
  // bytes are in the store under the pending action's content kuri (the tree path is not anchored yet)
  function contentOf(rec) {
    var src = rec && rec.source;
    if (!src || !(src.ypath || src.kuri)) return null;
    var mime = (src.mime_type || rec.mime_type || '').trim();
    var path = inBook(src.ypath);
    var kuri = src.kuri || kuriFromYpath(src.ypath);
    var stagedLeaf = path && pending.adds[norm(path)];
    if (!kuri && stagedLeaf && stagedLeaf.kuri) kuri = stagedLeaf.kuri;
    var kind = kindFromMime(mime) || kindOf({ path: path || '' });
    return { path: path, kuri: kuri, mime: mime, kind: kind, name: baseName(path || ''), open: inlineOK(kind, mime, path),
             staged: !!stagedLeaf, size: rec.file_size_bytes != null ? rec.file_size_bytes : rec.size };
  }
  // `kuri` is the leaf's address from the INDEX listing row: with it the server reads the record straight
  // from the store — no chain-root read, no tree walk (the index IS the path→kuri lookup)
  function withKuri(kuri) { return kuri ? '&kuri=' + encodeURIComponent(kuri) : ''; }
  function loadRecord(path, kuri) {
    path = norm(path);
    var st = pending.adds[path];
    if (st && st.record) return Promise.resolve({ rec: st.record, error: null, staged: true });
    if (recordCache[path]) return Promise.resolve(recordCache[path]);
    // one read per path at a time: the bookmark page asks for the same record from its hero, its subtitles and its
    // files table at once, and they share the request in flight
    if (recordReads[path]) return recordReads[path];
    var gen = recordGen;
    recordReads[path] = api(base + '/record?path=' + encodeURIComponent(path) + withKuri(kuri)).then(function (r) {
      var rec = (r.ok && r.j && typeof r.j === 'object' && !r.j.error) ? r.j : null;
      var out = { rec: rec, error: rec ? null : (r.j && (r.j.error || r.j.detail)) || null };
      if (gen === recordGen) { recordCache[path] = out; delete recordReads[path]; }   // a refresh since: answer, keep nothing
      return out;
    });
    return recordReads[path];
  }

  // ------------------------------------------------------------------ glyphs (flat, currentColor)
  function glyph(kind) {
    var ns = 'http://www.w3.org/2000/svg', s = document.createElementNS(ns, 'svg');
    s.setAttribute('viewBox', '0 0 40 40'); s.setAttribute('class', 'glyph'); s.setAttribute('aria-hidden', 'true');
    function add(tag, attrs) { var n = document.createElementNS(ns, tag); Object.keys(attrs).forEach(function (k) { n.setAttribute(k, attrs[k]); }); s.appendChild(n); return n; }
    if (kind === 'folder') { add('rect', { x: 4, y: 8, width: 32, height: 26, fill: 'currentColor' }); add('rect', { x: 4, y: 5, width: 14, height: 5, fill: 'currentColor' }); return s; }
    // a page for every object; the mark inside says what kind
    add('path', { d: 'M9 3h16l7 7v27H9z', fill: 'none', stroke: 'currentColor', 'stroke-width': 2 });
    add('path', { d: 'M25 3v7h7', fill: 'none', stroke: 'currentColor', 'stroke-width': 2 });
    if (kind === 'image') { add('path', { d: 'M13 30l6-8 4 5 3-3 5 6z', fill: 'currentColor' }); add('circle', { cx: 15, cy: 17, r: 2.2, fill: 'currentColor' }); }
    else if (kind === 'video') add('path', { d: 'M16 15v13l11-6.5z', fill: 'currentColor' });
    else if (kind === 'audio') { add('path', { d: 'M18 16v11', stroke: 'currentColor', 'stroke-width': 2 }); add('circle', { cx: 15.5, cy: 27.5, r: 2.5, fill: 'currentColor' }); add('path', { d: 'M18 16l8-3v11', fill: 'none', stroke: 'currentColor', 'stroke-width': 2 }); add('circle', { cx: 23.5, cy: 25.5, r: 2.5, fill: 'currentColor' }); }
    else if (kind === 'record') { add('path', { d: 'M17 16c-3 0-3 2-3 4s0 4-3 4c3 0 3 2 3 4s0 4 3 4M23 16c3 0 3 2 3 4s0 4 3 4c-3 0-3 2-3 4s0 4-3 4', fill: 'none', stroke: 'currentColor', 'stroke-width': 1.8 }); }
    else if (kind === 'terminal') { add('path', { d: 'M14 18l5 4-5 4', fill: 'none', stroke: 'currentColor', 'stroke-width': 2 }); add('path', { d: 'M21 28h7', stroke: 'currentColor', 'stroke-width': 2 }); }
    else if (kind === 'pdf' || kind === 'text') { [17, 22, 27].forEach(function (y) { add('path', { d: 'M14 ' + y + 'h12', stroke: 'currentColor', 'stroke-width': 2 }); }); }
    return s;
  }

  // ------------------------------------------------------------------ messages log
  function log(text, cls) {
    var ul = $('messages'), li = el('li', cls || '');
    li.appendChild(el('span', 't', new Date().toLocaleTimeString()));
    li.appendChild(document.createTextNode(text));
    ul.appendChild(li);
    while (ul.childElementCount > 200) ul.removeChild(ul.firstChild);
    ul.parentElement.scrollTop = ul.parentElement.scrollHeight;
  }

  // ------------------------------------------------------------------ pending overlay
  function newFolders() { try { return JSON.parse(sessionStorage.getItem(NEWKEY) || '[]'); } catch (e) { return []; } }
  function saveNewFolders(list) { try { sessionStorage.setItem(NEWKEY, JSON.stringify(list)); } catch (e) {} }
  function loadPending() {
    return api(base + '/pending').then(function (r) {
      pending = { adds: {}, deletes: {}, rows: [], message: '' };
      if (r.ok) {
        pending.rows = r.j.rows || []; pending.message = r.j.message || '';
        pending.rows.forEach(function (row) { var p = norm(row.path); if (row.kind === 'add') pending.adds[p] = row; else pending.deletes[p] = row; });
      }
      renderPending();
      return pending;
    });
  }
  function renderPending() {
    var n = pending.rows.length;
    // the count lives INSIDE the Store button, so it is momentarily hidden while that button works —
    // resolvable throughout (busy.js keeps label nodes in the document), but guarded anyway, because a
    // refresh firing during a store is the normal case and not a rare one
    var sc = $('staged-count');
    if (sc) sc.textContent = n ? '(' + n + ')' : '';
    $('pending-count').textContent = '( ' + n + ' )';
    $('pending-empty').hidden = !!n;
    var tb = $('pending-rows'); tb.textContent = '';
    pending.rows.forEach(function (row) {
      var tr = el('tr');
      var chip = el('span', 'chip ' + (row.kind === 'delete' ? 'danger' : row.change === 'modified' ? 'warn' : 'pending'), row.kind === 'delete' ? 'delete' : 'add');
      var td1 = el('td'); td1.appendChild(chip); tr.appendChild(td1);
      var td2 = el('td', 'mono', row.path); td2.title = row.path; tr.appendChild(td2);
      var td3 = el('td'); td3.appendChild(el('span', 'chip', typeLabel({ path: row.path, ytype: row.ytype, staged: true }))); tr.appendChild(td3);
      tr.appendChild(el('td', 'mono', row.change || row.kind));
      tr.appendChild(el('td', 'mono', row.recorded_at ? fmtTime(row.recorded_at) : ''));
      var td6 = el('td'), un = el('button', '', 'unstage'); un.type = 'button';
      un.addEventListener('click', function () {
        window.busy.wrap(un, unstagePath(row.path), { label: 'unstaging…' }).then(function () { refresh(); });
      });
      td6.appendChild(un); tr.appendChild(td6);
      tb.appendChild(tr);
    });
    if (pending.message && !commitOpen && !$('commit-msg').value) $('commit-msg').value = pending.message;
    var pf = document.querySelector('#session-fields .field[data-k="Pending"] .v');
    if (pf) { pf.textContent = n + ' change(s)'; pf.className = 'v mono' + (n ? ' pending' : ''); }
  }
  // the staged objects and implied folders that belong at THIS level
  function stagedAt(f) {
    f = norm(f); var pre = f === '/' ? '/' : f + '/';
    var here = {}, impliedFolders = {};
    Object.keys(pending.adds).forEach(function (p) {
      if (p.indexOf(pre) !== 0) return;
      var rest = p.slice(pre.length); if (!rest) return;
      var seg = rest.split('/')[0];
      if (rest.indexOf('/') < 0) here[p] = pending.adds[p]; else impliedFolders[norm(pre + seg)] = true;
    });
    newFolders().forEach(function (nf) { nf = norm(nf); if (parentOf(nf) === f) impliedFolders[nf] = impliedFolders[nf] || 'empty'; });
    return { here: here, folders: impliedFolders };
  }

  // ------------------------------------------------------------------ crumbs + sidebar
  function crumbs() {
    var box = $('crumbs'); box.textContent = '';
    var parts = folder.split('/').filter(Boolean), acc = '/';
    function crumb(text, target, last) {
      var n = el(last ? 'span' : 'a', last ? 'crumb-here' : ''); if (!last) n.href = '#';
      n.appendChild(el('span', 'sq')); n.appendChild(document.createTextNode(text));
      if (!last) n.addEventListener('click', function (ev) { ev.preventDefault(); go(target); });
      return n;
    }
    box.appendChild(crumb('home', '/', parts.length === 0));
    parts.forEach(function (p, i) {
      acc += p + '/';
      box.appendChild(el('span', 'crumb-sep', '›'));
      box.appendChild(crumb(p, acc, i === parts.length - 1));
    });
  }
  function sidebar() {
    var ul = $('side-list'); ul.textContent = '';
    var st = stagedAt('/'), seen = {}, items = [];
    rootEntries.forEach(function (e) { if (e.is_folder) { var p = norm(e.path); seen[p] = true; items.push({ path: p, pending: !!st.folders[p] }); } });
    Object.keys(st.folders).forEach(function (p) { if (!seen[p]) items.push({ path: p, pending: true, isNew: true }); });
    items.sort(function (a, b) { return baseName(a.path).localeCompare(baseName(b.path)); });
    var top = '/' + (folder.split('/').filter(Boolean)[0] || '');
    items.forEach(function (it) {
      var li = el('li', (it.pending ? 'pending' : '') + (norm(top) === it.path ? ' on' : ''));
      li.appendChild(el('span', 'sq')); li.appendChild(document.createTextNode(baseName(it.path)));
      li.title = it.path; li.tabIndex = 0;
      li.addEventListener('click', function () { go(it.path + '/'); });
      li.addEventListener('keydown', function (ev) { if (ev.key === 'Enter') go(it.path + '/'); });
      ul.appendChild(li);
    });
    if (!items.length) ul.appendChild(el('li', 'empty', 'no folders yet'));
  }

  // ------------------------------------------------------------------ icons
  function icon(e) {
    var k = kindOf(e), t = el('div', 'icon kind-' + k + (e.staged ? ' pending' : '') + (e.removed ? ' pending removed' : '') + (e.hasStaged ? ' has-pending' : ''));
    t.tabIndex = 0; t.setAttribute('role', 'gridcell'); t.title = e.path;
    t.dataset.path = e.path;     // the history's link back into the tree selects a tile by its path
    t.appendChild(glyph(k));
    t.appendChild(el('div', 'icon-name mono', baseName(e.path)));
    if (k === 'record' && !e.removed) thumbTile(t, e);
    var pendingClick = null;
    t.addEventListener('click', function () {
      mark(t, e); clearTimeout(pendingClick);
      pendingClick = setTimeout(function () { pendingClick = null; showContext(e); }, 220);
    });
    t.addEventListener('dblclick', function () { clearTimeout(pendingClick); pendingClick = null; activate(e); });
    t.addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter') { ev.preventDefault(); activate(e); }
      else if (ev.key === ' ') { ev.preventDefault(); mark(t, e); showContext(e); }
    });
    return t;
  }
  // A media record wears its own thumbnail as the tile: the record names one by address (`thumbnail.ypath`
  // = /<book>/files/blake3/…), so the tile fetches the record, then the small blob by kuri, and swaps the
  // page glyph for the picture once it has loaded. Records without a thumbnail keep the glyph. Bounded
  // in flight so a folder of a thousand pictures fetches a few records at a time, in tile order.
  var thumbQueue = [], thumbBusy = 0, THUMB_LANES = 4;
  // ONE batch per folder: the records behind every record tile, by the listing's kuris, in a single POST
  // (the server batches the store reads through the gateway's book grant and warms the thumbnails behind
  // them). Tiles wait on this before reading, so the per-tile loadRecord is a cache hit, not a round trip.
  var folderRecords = Promise.resolve();
  function prefetchRecords(entries) {
    var want = entries.filter(function (e) { return !e.is_folder && !e.staged && e.kuri && kindOf(e) === 'record' && !recordCache[norm(e.path)]; });
    if (!want.length) { folderRecords = Promise.resolve(); return folderRecords; }
    var fd = new FormData(); fd.append('kuris', want.map(function (e) { return e.kuri; }).join('\n'));
    folderRecords = fetch(base + '/records', { method: 'POST', body: fd }).then(function (r) { return r.json(); }).then(function (j) {
      var recs = (j && j.records) || {}, errs = (j && j.errors) || {};
      want.forEach(function (e) {
        var p = norm(e.path);
        if (recs[e.kuri]) recordCache[p] = { rec: recs[e.kuri], error: null };
        else if (errs[e.kuri]) recordCache[p] = { rec: null, error: errs[e.kuri] };
      });
    }).catch(function () {});                     // a failed batch just leaves the per-tile reads to do it
    return folderRecords;
  }
  // mnemdrive's threat scan files a record beside each file a link brought in, at /.scans/<the file's path>. A tile
  // is badged only when the check has something to say: the file was too big to scan whole ("partly scanned"), or
  // a writer RELEASED it after the scan held it. A clean scan says nothing; a held file is not in the book at all
  // (the Share sheet lists those). The records' folder is read page after page (`restOfFolder`), then one batch of records;
  // a page that fails ends the list there.
  var SCAN_ROOT = '/.scans';
  // the rest of a folder from `cursor` on, after what was `seen` of it
  function restOfFolder(at, cursor, seen) {
    return api(base + '/list?folder=' + encodeURIComponent(at) + (cursor ? '&cursor=' + encodeURIComponent(cursor) : '')).then(function (r) {
      if (!r.ok) return seen;                     // what was read already still counts (a scan's warning, a row to pick)
      seen = seen.concat(r.j.entries || []);
      var next = r.j.next_cursor;
      return next && next !== cursor ? restOfFolder(at, next, seen) : seen;
    });
  }
  function scanBadges(entries, at) {
    var f = norm(at);
    if (f === SCAN_ROOT || f.indexOf(SCAN_ROOT + '/') === 0 || f.indexOf('/.') === 0) return;
    var files = entries.filter(function (e) { return !e.is_folder && !e.staged && e.kuri; });
    if (!files.length) return;
    restOfFolder(SCAN_ROOT + (f === '/' ? '/' : f + '/'), null, []).then(function (scans) {
      if (norm(folder) !== f) return;
      var byName = {};
      scans.forEach(function (s) { if (!s.is_folder && s.kuri) byName[baseName(s.path)] = s.kuri; });
      var want = files.filter(function (e) { return byName[baseName(e.path)]; });
      if (!want.length) return;
      var fd = new FormData(); fd.append('kuris', want.map(function (e) { return byName[baseName(e.path)]; }).join('\n'));
      return fetch(base + '/records', { method: 'POST', body: fd }).then(function (x) { return x.json(); }).then(function (j) {
        if (norm(folder) !== f) return;
        var recs = (j && j.records) || {};
        want.forEach(function (e) {
          var rec = recs[byName[baseName(e.path)]];
          if (!rec || rec.ytype !== '/ytypes/threat_scan/') return;
          var say = scanSays(rec);
          if (!say) return;
          var t = document.querySelector('#entries .icon[data-path="' + cssPath(e.path) + '"]');
          if (!t) return;
          var b = el('div', 'scan-badge ' + say.cls, say.text); b.title = say.title;
          t.appendChild(b);
        });
      });
    }).catch(function () {});
  }
  function scanSays(rec) {
    var names = (rec.findings || []).map(function (x) { return x.name; }).filter(Boolean).join(', ');
    if (rec.disposition === 'flagged') {
      return { cls: 'danger', text: 'flagged · ' + rec.verdict,
               title: 'a later scan (' + (rec.trigger || 'rescan') + ', ' + (rec.scanned_at || '') + ') found ' +
                      (names || rec.verdict) + ' in this file. It is still in the book — decide what to do with it.' };
    }
    if (rec.disposition === 'released') {
      return { cls: 'danger', text: 'released · ' + rec.verdict,
               title: 'mnemdrive held this file (' + rec.verdict + (names ? ': ' + names : '') + ') and ' +
                      (rec.decided_by || 'a writer') + ' released it into the book as it was' };
    }
    if (rec.disposition === 'admitted' && rec.verdict === 'partial') {
      return { cls: 'warn', text: 'partly scanned',
               title: 'too large to scan whole: mnemdrive checked its beginning and end' +
                      (rec.coverage && rec.coverage.structural ? ' and its structure (' + rec.coverage.structural + ')' : '') };
    }
    return null;
  }
  function cssPath(p) { return String(p).replace(/["\\]/g, '\\$&'); }
  function thumbTile(t, e) {
    thumbQueue.push(function () {
      return folderRecords.then(function () { return loadRecord(e.path, e.kuri); }).then(function (r) {
        var rec = r && r.rec, yp = rec && rec.thumbnail && rec.thumbnail.ypath;
        var kuri = kuriFromYpath(yp);
        if (!kuri || !t.isConnected) return;
        return new Promise(function (done) {
          var img = document.createElement('img');
          img.className = 'thumb'; img.alt = ''; img.draggable = false;
          img.onload = function () { var g = t.querySelector('.glyph'); if (g && t.isConnected) t.replaceChild(img, g); done(); };
          img.onerror = function () { done(); };
          img.src = contentUrl({ kuri: kuri, mime: 'image/jpeg', name: 'thumbnail.jpg' });
        });
      }).catch(function () {});
    });
    pumpThumbs();
  }
  function pumpThumbs() {
    while (thumbBusy < THUMB_LANES && thumbQueue.length) {
      thumbBusy++;
      thumbQueue.shift()().then(function () { thumbBusy--; pumpThumbs(); });
    }
  }
  function mark(t, e) {
    if (selectedTile) selectedTile.classList.remove('selected');
    selectedTile = t; selectedEntry = e; selectedContent = null; if (t) t.classList.add('selected');
    toolbarState();
  }
  function toolbarState() {
    var e = selectedEntry;
    $('tb-open').disabled = !e;
    $('tb-download').disabled = !e || e.is_folder || (kindOf(e) === 'record' && !(selectedContent && selectedContent.kuri));
    $('tb-open').textContent = e && e.is_folder ? 'Open folder' : 'Open';
    // Share acts on the FOLDER you are in, never a selection: a link opens a folder, never the whole book
    var atRoot = norm(folder) === '/', sh = $('tb-share');
    sh.disabled = atRoot;
    sh.title = atRoot ? 'a link opens a folder, never the whole book — open a folder first'
                      : 'make a read or upload link into ' + norm(folder);
    // Share file acts on the SELECTED file: a read link that opens in mnemdrive's viewer
    var sf = $('tb-share-file'), isFile = !!e && !e.is_folder;
    sf.disabled = !isFile;
    sf.title = isFile ? 'make a read link to ' + norm(e.path) + ' alone — it opens in a viewer (a player for a video)'
                      : 'select a file to share it on its own';
  }
  function activate(e) {
    if (e.is_folder) { go(norm(e.path) + '/'); return; }
    if (kindOf(e) === 'record') {
      loadRecord(e.path, e.kuri).then(function (c) {
        if (isBookmark(c.rec)) { openBookmark(e, c.rec, norm(e.path)); return; }
        if (isDeck(c.rec) && baseName(e.path) === 'deck.yobj') { location.href = presentUrl(parentOf(norm(e.path))); return; }
        if (isAiSession(c.rec)) { location.href = playUrl(norm(e.path)); return; }
        if (mediaPlayerOf(c.rec)) { location.href = mediaPlayerUrl(c.rec, norm(e.path)); return; }
        var content = contentOf(c.rec); if (content) openViewer(e, content, c.rec);
        else if (c.rec) openReading(e, c.rec, norm(e.path));
        else { mark(selectedTile, e); showContext(e); }
      });
      return;
    }
    openViewer(e, null);
  }

  function go(f, append) {
    if (!append) { folder = norm(f) === '/' ? '/' : norm(f) + '/'; cursor = null; crumbs(); mark(null, null); }
    var box0 = $('entries');
    // entering a folder is a listing read plus the pending overlay. The grid is emptied and says so at
    // once rather than sitting on the PREVIOUS folder's icons, which read as this folder's contents.
    if (!append) {
      box0.textContent = '';
      var waiting = el('p', 'empty'); waiting.appendChild(window.busy.node('reading ' + folder + ' …'));
      box0.appendChild(waiting);
    }
    var listP = api(base + '/list?folder=' + encodeURIComponent(folder) + (cursor ? '&cursor=' + encodeURIComponent(cursor) : ''));
    var pendP = append ? Promise.resolve(pending) : loadPending();
    return Promise.all([listP, pendP]).then(function (res) {
      var r = res[0], box = $('entries');
      if (!append) box.textContent = '';
      var entries = [];
      if (!r.ok) {
        box.appendChild(el('p', 'empty danger', r.j.error || 'Could not list this folder.'));
        log('Error loading folder ' + folder + ': ' + (r.j.error || r.status), 'danger');
        $('more').hidden = true;
      } else {
        cursor = r.j.next_cursor || null; $('more').hidden = !cursor;
        entries = (r.j.entries || r.j || []).filter(function (e) { var p = norm(e.path); return p !== '/' && p !== norm(folder); });
        // "Show more" appends a page rather than replacing the listing, so the root cache must
        // accumulate too — overwriting it here would leave sidebar() holding only the last page's
        // top-level folders and the earlier ones would vanish from the sidebar.
        if (folder === '/') rootEntries = append ? rootEntries.concat(entries) : entries.slice();
      }
      // hoisted above the `!append` block on purpose: `var` is function-scoped, so declaring these
      // inside it left them `undefined` on the append path while the new-folder prune below still
      // read `seen[p]` and `st.folders` — a TypeError on every "Show more" with a staged new folder.
      var st = null, seen = {};
      if (!append) {
        st = stagedAt(folder);
        entries.forEach(function (e) {
          var p = norm(e.path); seen[p] = true;
          if (pending.adds[p]) { e.staged = true; e.stagedLabel = pending.adds[p].change || 'staged'; e.stagedRow = pending.adds[p]; }
          if (pending.deletes[p]) e.removed = true;
          if (e.is_folder && st.folders[p]) { e.hasStaged = true; delete st.folders[p]; }
        });
        Object.keys(st.here).forEach(function (p) {
          if (seen[p]) return; var row = st.here[p];
          entries.push({ path: p, is_folder: false, staged: true, stagedLabel: row.change || 'staged', stagedRow: row, ytype: row.ytype, size: row.size, kuri: row.kuri });
        });
        Object.keys(st.folders).forEach(function (p) {
          if (seen[p]) return;
          entries.push({ path: p, is_folder: true, staged: true, stagedLabel: st.folders[p] === 'empty' ? 'new · empty' : 'new' });
        });
      }
      entries.sort(function (a, b) { if (!!a.is_folder !== !!b.is_folder) return a.is_folder ? -1 : 1; return baseName(a.path).localeCompare(baseName(b.path)); });
      listed = append ? listed.concat(entries) : entries.slice();
      siteButton(); presentButton(); if (!append) listBadge();
      prefetchRecords(entries);                   // one POST for the folder's records; tiles await it
      entries.forEach(function (e) { box.appendChild(icon(e)); });
      scanBadges(entries, folder);                // mnemdrive's safety check, where it has something to say
      var empty = $('empty');
      empty.hidden = !(box.childElementCount === 0 && !cursor);
      if (!empty.hidden) empty.textContent = folder === '/' ? 'This book is empty. Upload files to stage them.' : 'This folder holds nothing yet. Upload here to stage files — the folder lands with them when you store.';
      // an intent is spent once the archive itself lists the folder (and it is no longer merely
      // implied by staging) or once something is staged beneath it. The `!st` guard is the append
      // path, where this pass saw no overlay and so knows nothing that could retire an intent.
      var nf = newFolders().filter(function (p) { p = norm(p); return (!st || !(seen[p] && !st.folders[p])) && !Object.keys(pending.adds).some(function (q) { return q.indexOf(p + '/') === 0; }); });
      if (nf.length !== newFolders().length) saveNewFolders(nf);
      if (!append) { sidebar(); log('Loaded ' + folder + ' — ' + entries.length + ' object' + (entries.length === 1 ? '' : 's')); }
    });
  }
  // OPEN AS WEBSITE: a folder whose own entries include index.html (a plain file, or an upload's
  // index.html.yobj record) is offered as a site. The link is the room's stable path; the room checks the
  // folder and sends the tab to the site's own origin (readingroom/sites.py says why it is not this one).
  function siteButton() {
    var b = $('tb-site'); if (!b) return;
    var here = norm(folder);
    var has = listed.some(function (e) {
      if (e.is_folder || e.removed) return false;
      var p = norm(e.path), name = baseName(p);
      return (name === 'index.html' || name === 'index.html.yobj') && p === (here === '/' ? '' : here) + '/' + name;
    });
    b.hidden = !has;
    if (has) b.href = '/site/' + encodeURIComponent(A) + '/' + encodeURIComponent(B) +
      (here === '/' ? '/' : here.split('/').map(encodeURIComponent).join('/') + '/');
  }
  // PRESENT: a folder whose own entries include `deck.yobj` (a record of type /ytypes/deck/) plays as a presentation in
  // the room's player (docs/presentations-plan.md). The player checks the record; this only offers the button.
  function presentUrl(dir) {
    dir = norm(dir || '/');
    return '/present/' + encodeURIComponent(A) + '/' + encodeURIComponent(B) +
      (dir === '/' ? '/' : dir.split('/').map(encodeURIComponent).join('/') + '/');
  }
  function presentButton() {
    var b = $('tb-present'); if (!b) return;
    var here = norm(folder);
    var has = listed.some(function (e) {
      return !e.is_folder && !e.removed && norm(e.path) === (here === '/' ? '' : here) + '/deck.yobj';
    });
    b.hidden = !has;
    if (has) b.href = presentUrl(here);
  }
  // A LIST: a folder whose own entries include `list.yobj` (a /ytypes/room_list/ marker) is a list
  // (docs/lists-and-feeds-build-plan.md §2). The marker's label shows as a badge beside the folder title, with its
  // view when that is not the folder view. The folder view is still what renders: listViewFor() is the one hook a
  // view plugs into. The list.yobj row itself stays visible in the grid.
  function listViewFor(marker) {
    // L1 knows only the folder view; L3 adds 'timeline' here (and an unknown view always falls back to folder)
    return 'folder';
  }
  // Known limit, handled in a later PR (N2): this looks for list.yobj in the entries shown so far, which is the
  // first page of a folder until "Show more" is pressed, so a big folder whose marker sorts past page 1 shows no badge.
  var listGen = 0;                                     // a newer folder load makes an older badge read stale
  function listBadge() {
    var here = norm(folder), at = folder, gen = ++listGen;
    var box0 = $('crumbs');
    if (box0) Array.prototype.forEach.call(box0.querySelectorAll('.list-badge'), function (n) { n.remove(); });
    var has = listed.some(function (e) {
      return !e.is_folder && !e.removed && norm(e.path) === (here === '/' ? '' : here) + '/list.yobj';
    });
    if (!has || here === '/') return;
    api(base + '/list-marker?folder=' + encodeURIComponent(at)).then(function (r) {
      if (gen !== listGen || folder !== at) return;    // the person has moved on (or the folder reloaded)
      if (!r.ok) { console.warn('list-marker read failed for ' + at + ': ' + ((r.j && r.j.error) || r.status)); return; }
      var m = r.j && r.j.marker;
      if (!m) return;                                  // a list.yobj that is not a room_list marker
      var box = $('crumbs'); if (!box) return;
      Array.prototype.forEach.call(box.querySelectorAll('.list-badge'), function (n) { n.remove(); });
      var text = 'List · ' + (m.label || baseName(here)) + (m.view && m.view !== 'folder' ? ' · ' + m.view : '');
      var chip = el('span', 'chip role list-badge', text);
      chip.title = 'this folder is a list (' + (m.role || 'custom') + ')' + (m.staged ? ' — staged, not pushed' : '');
      box.appendChild(chip);
      listViewFor(m);                                  // 'folder' for now: the grid above is the view
    });
  }
  function refresh() { recordCache = {}; recordReads = {}; recordGen++; castRead = null; return go(folder); }

  // ------------------------------------------------------------------ context panel
  var EXTRACTED = ['dimensions', 'duration', 'duration_seconds', 'extracted_metadata', 'frame_tags', 'latitude', 'longitude', 'altitude',
    'location_label', 'captured_at', 'taken_at', 'camera', 'camera_make', 'camera_model', 'lens', 'iso', 'focal_length', 'aperture', 'exposure',
    'shutter', 'gps', 'orientation', 'color_space', 'audio_format', 'mime_type', 'codec', 'bitrate', 'sample_rate', 'channels', 'frame_rate', 'file_size_bytes'];
  var HEAD = ['name', 'label', 'ytype', 'ytype_label', 'ytype_version', 'ytype_uri', 'uuid', 'description', 'display_name', 'title'];
  var PROV = ['created_at', 'uploaded_at', 'updated_at', 'source', 'size', 'thumbnail', 'expires_at', 'retention_quantity', 'retention_unit',
    'signer', 'signature', 'committed_at', 'status', 'extraction_note', 'degrade_note', 'anchor_path'];
  function fmtVal(v) {
    if (v == null) return '—';
    if (typeof v === 'number') return Number.isInteger(v) ? String(v) : v.toFixed(3);
    if (typeof v === 'string') return v; if (typeof v === 'boolean') return v ? 'yes' : 'no';
    return JSON.stringify(v);
  }
  function kv(key, value, opts) {
    var row = el('div', 'kv'), k = el('div', 'kv-k', key.replace(/_/g, ' ')), v = el('div', 'kv-v');
    if (opts && opts.node) v.appendChild(opts.node);
    else if (value && typeof value === 'object' && !Array.isArray(value)) {
      var keys = Object.keys(value);
      if (keys.length && keys.length <= 12) keys.forEach(function (kk) { var sub = el('div', 'kv-sub'); sub.appendChild(el('span', 'mono faint', kk.replace(/_/g, ' ') + ' ')); sub.appendChild(el('span', '', fmtVal(value[kk]))); v.appendChild(sub); });
      else { var pre = el('pre', 'mono', JSON.stringify(value, null, 2)); v.appendChild(pre); }
    } else v.textContent = fmtVal(value);
    row.appendChild(k); row.appendChild(v); return row;
  }
  function section(title, rows) {
    if (!rows.length) return null;
    var s = el('section', 'panel-section'); s.appendChild(el('div', 'eyebrow', title)); rows.forEach(function (r) { s.appendChild(r); }); return s;
  }
  function field(key, value, opts) {
    var f = el('div', 'field'); f.setAttribute('data-k', key); f.appendChild(el('span', 'k', key));
    var v = el('span', 'v mono' + (opts && opts.cls ? ' ' + opts.cls : ''));
    if (opts && opts.node) v.appendChild(opts.node); else { v.textContent = value == null || value === '' ? '—' : String(value); v.title = v.textContent; }
    f.appendChild(v);
    if (opts && opts.copy) { var b = el('button', '', 'Copy'); b.type = 'button'; b.addEventListener('click', function () { navigator.clipboard && navigator.clipboard.writeText(opts.copy).then(function () { b.textContent = 'Copied'; setTimeout(function () { b.textContent = 'Copy'; }, 1200); }); }); f.appendChild(b); }
    else if (opts && opts.action) f.appendChild(opts.action); else f.appendChild(el('span'));
    return f;
  }
  function ytypeNode(rec) {
    var y = rec && rec.ytype; if (!y) return document.createTextNode('—');
    var name = ytypeName(y), a = el('a', 'hash', y + (rec.ytype_version ? ' @' + rec.ytype_version : ''));
    a.target = '_blank'; a.rel = 'noopener';
    if (rec.ytype_uri) { a.href = rec.ytype_uri; a.title = 'general type on yettagam.net'; }
    else { a.href = '#'; a.title = 'book-local type: /.ytypes/' + name + '.ytype'; a.addEventListener('click', function (ev) { ev.preventDefault(); showContext({ path: '/.ytypes/' + name + '.ytype', is_folder: false }); }); }
    return a;
  }
  // Media lifecycle. A <video>/<audio> keeps playing (and downloading) after it is hidden or even removed from the page,
  // so every place that hides or replaces one stops it: pause, leave fullscreen or the full view, drop the source and
  // load() so the decoder and the range requests are released.
  function stopMedia(root) {
    if (!root) return;
    if (window.terminal) window.terminal.stopAll(root);   // a replaying terminal output stops its timer too
    root.querySelectorAll('.video-full').forEach(function (f) { if (f._leave) f._leave(); });
    root.querySelectorAll('video,audio').forEach(function (m) {
      try { m.pause(); } catch (x) {}
      try { if (document.fullscreenElement === m && document.exitFullscreen) document.exitFullscreen(); } catch (x) {}
      m.removeAttribute('src'); m.querySelectorAll('source,track').forEach(function (t) { t.remove(); });
      try { m.load(); } catch (x) {}
    });
  }
  function pauseMedia(root) { if (root) root.querySelectorAll('video,audio').forEach(function (m) { try { m.pause(); } catch (x) {} }); }
  var panelStale = false;   // the panel was closed and its media torn down; reopening it renders the selection again
  // A full-screen button for the panel's video. It always fills the room's window first (an embedded browser can say
  // fullscreen is allowed and then never show it), then also asks for real fullscreen on the whole figure, so the
  // subtitles and this button come along. Esc, the button, or leaving real fullscreen returns.
  // Esc in full view ONLY leaves full view: the key is taken in the capture phase, before the room's own Esc (which
  // closes the viewer) can see it. And a window that is still centred by a transform (#viewer, until dragged) would be
  // the containing block of the `position: fixed` full view, so while it is full the window is pinned at the place it
  // already shows (inline left/top px, transform off) — no jump on the way in or out.
  function fullViewTools(fig, vid, win) {
    var bar = el('div', 'video-tools'), b = el('button', null, 'full screen'); b.type = 'button';
    function onKey(ev) { if (ev.key === 'Escape') { ev.preventDefault(); ev.stopImmediatePropagation(); leave(); } }
    function onFs() { if (!document.fullscreenElement && fig.classList.contains('video-full')) leave(); }
    function pinWindow() {
      var w = fig.closest ? fig.closest('.win') : null; if (!w) return;
      if (getComputedStyle(w).transform !== 'none') {
        var r = w.getBoundingClientRect();
        w.style.left = r.left + 'px'; w.style.top = r.top + 'px';
      }
      w.classList.add('has-full');
    }
    function unpinWindow() { var w = fig.closest ? fig.closest('.win') : null; if (w) w.classList.remove('has-full'); }
    function leave() {
      fig.classList.remove('video-full'); b.textContent = 'full screen'; unpinWindow();
      document.removeEventListener('keydown', onKey, true); document.removeEventListener('fullscreenchange', onFs);
      try { if (document.fullscreenElement === fig && document.exitFullscreen) document.exitFullscreen(); } catch (x) {}
    }
    fig._leave = leave;
    b.addEventListener('click', function () {
      if (fig.classList.contains('video-full')) return leave();
      if (window.rrWindows) rrWindows.front(win || 'context');
      pinWindow();
      fig.classList.add('video-full'); b.textContent = 'exit full screen';
      document.addEventListener('keydown', onKey, true);
      var req = fig.requestFullscreen || fig.webkitRequestFullscreen;
      if (req) {
        try {
          var p = req.call(fig);
          var arm = function () { document.addEventListener('fullscreenchange', onFs); };
          if (p && p.then) p.then(arm, function () {}); else arm();
        } catch (x) {}
      }
    });
    bar.appendChild(b); return bar;
  }
  function contentPreview(content, rec) {
    var fig = el('figure', 'panel-preview');
    // the thumbnail is a store blob named BY ADDRESS in the record (`thumbnail.ypath` = /<book>/files/blake3/…),
    // so it is fetched by kuri; a legacy record whose thumbnail was a tree leaf still resolves by path
    var thumbYp = rec && rec.thumbnail && rec.thumbnail.ypath ? rec.thumbnail.ypath : null;
    var thumbKuri = kuriFromYpath(thumbYp), thumbPath = thumbYp && !thumbKuri ? inBook(thumbYp) : null;
    var thumbStaged = thumbPath && pending.adds[norm(thumbPath)];
    if (content.kind === 'audio' && content.open) { var au = el('audio'); au.controls = true; au.preload = 'metadata'; au.src = contentUrl(content, false); fig.appendChild(au); }
    else if (content.kind === 'video' && content.open) {
      // the panel plays the video itself, with every subtitle it has (the record's, then the folder's), overlaid
      var vid = el('video', 'panel-video'); vid.controls = true; vid.preload = 'metadata'; vid.playsInline = true;
      if (thumbKuri) vid.poster = contentUrl({ kuri: thumbKuri, mime: 'image/jpeg', name: 'thumbnail.jpg' });
      else if (thumbPath) vid.poster = thumbStaged ? contentUrl({ kuri: thumbStaged.kuri, mime: 'image/jpeg', name: baseName(thumbPath) }) : leafUrl(thumbPath);
      vid.src = contentUrl(content, false);
      // subtitle RECORDS (`<stem>.<lang>.vtt.yobj`) are read from the folder's record prefetch: wait for it, so a video
      // opened before the prefetch lands still gets them
      var forEntry = panelEntry;
      folderRecords.then(function () {
        if (vid.isConnected && panelEntry === forEntry && !vid.querySelector('track')) addSubtitles(vid, subtitleSources(forEntry, content, rec));
      });
      fig.appendChild(vid);
      fig.appendChild(fullViewTools(fig, vid));
    }
    else if ((content.kind === 'image' && content.open) || thumbKuri || thumbPath) {
      var img = el('img'); img.alt = ''; img.loading = 'lazy';
      img.src = thumbKuri ? contentUrl({ kuri: thumbKuri, mime: 'image/jpeg', name: 'thumbnail.jpg' })
              : thumbPath ? (thumbStaged ? contentUrl({ kuri: thumbStaged.kuri, mime: 'image/jpeg', name: baseName(thumbPath) }) : leafUrl(thumbPath)) : contentUrl(content, false);
      fig.appendChild(img);
    } else return null;
    return fig;
  }
  // A recording's subtitle facts (yettagam video/audio 2.1.0, YIP-0032), read as a person would want them: which
  // languages are spoken, which subtitle files exist and how many of their cues are marked [unclear], and whether
  // the recording still needs transcribing. Those are the fields an agent uses to find work, so they are shown, not
  // left as raw JSON under "record".
  function subtitleRows(rec, used) {
    var rows = [];
    if (Array.isArray(rec.spoken_languages) && rec.spoken_languages.length) {
      rows.push(kv('spoken', rec.spoken_languages.map(function (l) { return langLabel(l) + ' (' + l + ')'; }).join(', ')));
      used.spoken_languages = true;
    }
    if (rec.needs_transcription === true || rec.needs_transcription === false) {
      rows.push(kv('needs transcription', null, { node: el('span', rec.needs_transcription ? 'warn' : '', rec.needs_transcription ? 'yes — no usable subtitle in its spoken language yet' : 'no') }));
      used.needs_transcription = true;
    }
    if (Array.isArray(rec.subtitles)) {
      rec.subtitles.forEach(function (sub) {
        if (!sub || typeof sub.lang !== 'string') return;
        var bits = [sub.source || 'source unknown'];
        if (sub.from_lang) bits[0] += ' from ' + langLabel(sub.from_lang);
        if (sub.cues != null) bits.push(sub.cues + ' cues');
        if (sub.unclear != null) bits.push(sub.unclear + ' unclear');
        if (sub.made_by) bits.push('by ' + sub.made_by);
        var v = el('span', sub.unclear > 0 ? 'warn' : '', bits.join(' · '));
        if (sub.path) v.title = sub.path;
        rows.push(kv(langLabel(sub.lang) + ' (' + sub.lang + ')', null, { node: v }));
      });
      used.subtitles = true;
    }
    return rows;
  }
  // the path of the record being shown — the subject an unlink writes against. renderRecord is called
  // for a record read from a `.yobj` path OR for a raw leaf's companion, so it is carried explicitly
  // rather than guessed from the selection (which the ytype link and the edge links deliberately bypass).
  var _renderPath = null;
  function recordPathOf() { return _renderPath; }
  function renderRecord(rec, body, content, recPath) {
    _renderPath = recPath ? norm(recPath) : null;
    if (!rec) return;
    var used = {}, ex = [], pv = [], rest = [];
    if (rec.latitude != null && rec.longitude != null) {
      var a = el('a', 'hash'); a.target = '_blank'; a.rel = 'noopener';
      a.href = 'https://www.openstreetmap.org/?mlat=' + rec.latitude + '&mlon=' + rec.longitude + '#map=15/' + rec.latitude + '/' + rec.longitude;
      a.textContent = Number(rec.latitude).toFixed(5) + ', ' + Number(rec.longitude).toFixed(5) + (rec.location_label ? ' — ' + rec.location_label : '');
      ex.push(kv('location', null, { node: a })); used.latitude = used.longitude = used.location_label = true;
    }
    EXTRACTED.forEach(function (k) { if (rec[k] !== undefined && !used[k]) { ex.push(kv(k, rec[k])); used[k] = true; } });
    HEAD.forEach(function (k) { used[k] = true; }); used.graph = true;
    PROV.forEach(function (k) { if (rec[k] !== undefined) { pv.push(kv(k, rec[k])); used[k] = true; } });
    var subRows = subtitleRows(rec, used);
    Object.keys(rec).forEach(function (k) { if (!used[k]) rest.push(kv(k, rec[k])); });
    if (rec.description) body.appendChild(el('p', 'panel-desc', rec.description));
    var mediaRows = [];
    if (content) {
      mediaRows.push(kv('type', content.mime || content.kind));
      if (content.size != null) mediaRows.push(kv('size', fmtSize(content.size) + '  (' + content.size + ' bytes)'));
      if (content.kuri) mediaRows.push(kv('kuri', null, { node: window.chainText.kuri(content.kuri) }));
      if (content.kind === 'terminal') terminalRows(content, mediaRows);
    }
    [section('media', mediaRows), section('subtitles', subRows), section('extracted', ex), section('record', rest), section('provenance', pv)].forEach(function (s) { if (s) body.appendChild(s); });
    var g = Array.isArray(rec.graph) ? rec.graph : [];
    // declared BEFORE the header uses it: with `var` this was hoisted but undefined at that point, so the
    // "see all" link silently never rendered
    var subjectPath = recordPathOf(rec, body);
    var gs = el('section', 'panel-section');
    var gh = el('div', 'eyebrow', 'relationships · ' + g.length);
    if (subjectPath) {
      var all = el('a', '', ' see all →'); all.href = '#';
      all.addEventListener('click', function (ev) { ev.preventDefault(); rel.trail = []; openRelations(subjectPath); });
      gh.appendChild(all);
    }
    gs.appendChild(gh);
    if (!g.length) gs.appendChild(el('p', 'faint', 'No relationships yet.'));
    g.slice(0, 20).forEach(function (edge) {
      var row = el('div', 'edge mono' + (subjectPath && pending.adds[subjectPath] ? ' pending-edge' : ''));
      row.appendChild(el('span', 'chip', edge.predicate || '?'));
      var to = el('a', 'hash', ' → ' + (edge.yobj_label || edge.yobj || '')); to.href = '#';
      if (edge.yobj) {
        to.title = String(edge.yobj);
        to.addEventListener('click', function (ev) { ev.preventDefault(); followTarget(edge.yobj, function (p) { showContext({ path: p, is_folder: false }); }); });
      }
      row.appendChild(to);
      if (edge.valid_from) row.appendChild(el('span', 'faint', ' from ' + String(edge.valid_from).slice(0, 10)));
      if (subjectPath) {
        var drop = el('button', 'edge-drop', '×'); drop.type = 'button';
        drop.title = 'Unlink this relationship (stages an edit)';
        drop.addEventListener('click', function () { window.busy.wrap(drop, unlink(subjectPath, edge)); });
        row.appendChild(drop);
      }
      gs.appendChild(row);
    });
    body.appendChild(gs);
    var raw = window.chainText.jsonNode(rec); raw.style.maxHeight = '420px';
    body.appendChild(el('div', 'eyebrow', 'record JSON')); body.appendChild(raw);
  }
  // ------------------------------------------------------------------ the relationships window
  // Two halves that are NOT symmetric, and the window says so. Forward edges are the record's own —
  // read through the staged view, so a link added this session is there. Reverse edges are DERIVED by a
  // local scan of every readable record, because the index deliberately projects no edges and cannot
  // open a sealed leaf: they are only ever as fresh as their last rebuild, and an unbuilt view says
  // nothing about what points at a record rather than implying nothing does.
  //
  // Every edge navigates. Following one re-renders the window for the record at the other end and keeps
  // a trail, so the graph is walkable without losing where you came from.
  var rel = { path: null, trail: [], seq: 0 };

  function relRow(edge, opts) {
    var row = el('div', 'rel-row' + (opts.pending ? ' pending-edge' : ''));
    row.appendChild(el('span', 'chip', edge.predicate || '?'));
    row.appendChild(el('span', 'rel-arrow', opts.incoming ? '←' : '→'));
    var label = opts.incoming ? (edge.from_label || edge.from || '') : (edge.yobj_label || edge.yobj || '');
    var target = opts.incoming ? edge.from : edge.yobj;
    var to = el('a', 'rel-to', label || '(unnamed)'); to.href = '#';
    to.title = target || '';
    if (target) to.addEventListener('click', function (ev) {
      ev.preventDefault();
      // walk the graph in this book, remembering where we came from; a chain link or a page goes where it names
      followTarget(target, function (p) { openRelations(p, rel.path); });
    });
    else to.className = 'rel-to faint';
    row.appendChild(to);
    if (edge.valid_from) row.appendChild(el('span', 'faint', 'from ' + String(edge.valid_from).slice(0, 10)));
    if (!opts.incoming) {
      var drop = el('button', 'edge-drop', '×'); drop.type = 'button';
      drop.title = 'Unlink this relationship (stages an edit of this record)';
      drop.addEventListener('click', function () { unlink(rel.path, edge, function () { openRelations(rel.path); }); });
      row.appendChild(drop);
    } else {
      // an incoming edge lives on the OTHER record, so unlinking it is that record's edit — offer the
      // walk instead of a control that would quietly change something the operator is not looking at
      var go = el('button', 'edge-drop', '›'); go.type = 'button';
      go.title = 'This edge lives on ' + (edge.from_label || edge.from) + ' — open that record to unlink it';
      go.addEventListener('click', function () { var p = inBook(edge.from); if (p) openRelations(norm(p), rel.path); });
      row.appendChild(go);
    }
    return row;
  }

  function renderTrail() {
    var box = $('rel-trail');
    box.hidden = !rel.trail.length;
    box.textContent = '';
    if (!rel.trail.length) return;
    box.appendChild(document.createTextNode('followed from '));
    rel.trail.slice(-3).forEach(function (p, i, arr) {
      var a = el('a', '', baseName(p)); a.href = '#'; a.title = p;
      a.addEventListener('click', function (ev) { ev.preventDefault(); rel.trail = rel.trail.slice(0, rel.trail.indexOf(p)); openRelations(p); });
      box.appendChild(a);
      if (i < arr.length - 1) box.appendChild(document.createTextNode(' › '));
    });
  }

  function openRelations(path, cameFrom) {
    path = norm(path);
    if (cameFrom && cameFrom !== path) rel.trail = rel.trail.concat([cameFrom]);
    rel.path = path;
    W.open('relations');
    $('rel-error').hidden = true;
    $('rel-subject').textContent = baseName(path); $('rel-subject').title = path;
    // the record's chain-coordinate link (metarium://), opened through this room's resolver page with its QR
    $('rel-metarium').hidden = true;
    api(base + '/metarium?path=' + encodeURIComponent(path)).then(function (r) {
      if (rel.path !== path || !r.ok || !r.j.href) return;
      var a = $('rel-metarium'); a.href = r.j.href; a.title = r.j.permalink || r.j.uri; a.hidden = false;
    });
    renderTrail();
    $('rel-outgoing').textContent = ''; $('rel-outgoing').appendChild(el('div', 'rel-empty', 'reading…'));
    $('rel-incoming').textContent = '';
    // clear the counts + freshness BEFORE the read: the error path used to return without touching them,
    // leaving the PREVIOUS record's numbers under this record's name
    $('rel-count').textContent = ''; $('rel-out-n').textContent = ''; $('rel-in-n').textContent = '';
    $('rel-backlink-note').textContent = ''; $('rel-rebuild-note').textContent = '';
    // a monotonic ticket, not just the path: Rebuild re-reads the SAME path while an earlier read may
    // still be in flight, and the older answer landing last would repaint a pre-rebuild "never built"
    var seq = ++rel.seq;
    api(base + '/graph?path=' + encodeURIComponent(path)).then(function (r) {
      if (rel.path !== path || seq !== rel.seq) return;  // walked on, or a newer read already answered
      if (!r.ok) {
        $('rel-outgoing').textContent = '';
        var e = $('rel-error'); e.hidden = false; e.textContent = r.j.error || 'could not read this record';
        return;
      }
      var g = r.j, out = g.outgoing || [], inc = g.incoming || [];
      $('rel-count').textContent = '( ' + out.length + ' → · ← ' + inc.length + ' )';
      $('rel-out-n').textContent = '· ' + out.length + (g.outgoing_staged ? ' · this record has unstored edits' : '');
      $('rel-in-n').textContent = '· ' + inc.length;
      var ob = $('rel-outgoing'); ob.textContent = '';
      if (g.outgoing_error) ob.appendChild(el('div', 'rel-empty danger', g.outgoing_error));
      else if (!out.length) ob.appendChild(el('div', 'rel-empty', 'This record points at nothing yet. Use Link… to relate it to another record.'));
      // `outgoing_staged` says the RECORD has a pending version, which does not make each of its edges
      // new — an anchored edge on a staged record was being labelled pending
      out.forEach(function (edge) { ob.appendChild(relRow(edge, { incoming: false })); });

      var bl = g.backlinks || {}, note = $('rel-backlink-note');
      note.className = 'note' + ((bl.stale === null || bl.stale || bl.complete === false) ? ' stale' : '');
      note.textContent = !bl.built
        ? 'Never built for this book — so an empty list here says nothing about what points at this record. Rebuild to find out.'
        : (bl.note || '') + (bl.records_scanned != null ? ' — ' + bl.records_scanned + ' record(s) scanned' : '') +
          (bl.rebuilt_at ? ', ' + fmtTime(bl.rebuilt_at) : '');
      var ib = $('rel-incoming'); ib.textContent = '';
      if (!inc.length) ib.appendChild(el('div', 'rel-empty',
        (bl.built && bl.complete !== false && bl.stale === false)
          ? 'Nothing points at this record.'
          : 'Not known — ' + (bl.built ? 'this view is behind or has holes, so an empty list means nothing here' : 'the reverse view has not been built')));
      inc.forEach(function (edge) { ib.appendChild(relRow(edge, { incoming: true })); });
    });
  }

  // ------------------------------------------------------------------ the link editor
  // A relationship is yObj -> yObj and it lives ON the subject record, so linking is an EDIT: the subject
  // re-stages and lands under the operator's own signature like any other change. The window makes the
  // triple explicit — subject, predicate, object — because the direction decides WHICH record changes,
  // and that is the one thing a two-record form can silently get backwards.
  var link = { subject: null, object: null, folder: '/', flipped: false, predicates: null };

  function linkSubjectPath() { return link.flipped ? (link.object && link.object.path) : (link.subject && link.subject.path); }
  function linkObjectPath() { return link.flipped ? (link.subject && link.subject.path) : (link.object && link.object.path); }

  function renderLinkEnds() {
    function paint(slot, rec, chosen) {
      $(slot + '-name').textContent = rec ? baseName(rec.path) : 'choose below';
      $(slot + '-name').title = rec ? rec.path : '';
      $(slot + '-type').textContent = rec ? ((rec.ytype_label || ytypeName(rec.ytype) || '') + (rec.label && rec.label !== baseName(rec.path) ? ' · ' + rec.label : '')) : '';
      $(slot).classList.toggle('chosen', !!chosen);
    }
    var sPath = linkSubjectPath(), oPath = linkObjectPath();
    var sRec = link.subject && link.subject.path === sPath ? link.subject : link.object;
    var oRec = link.subject && link.subject.path === oPath ? link.subject : link.object;
    paint('link-subject', sRec, !!sPath); paint('link-object', oRec, !!oPath);
    $('link-direction').textContent = sPath && oPath
      ? 'The edge is written onto ' + baseName(sPath) + ' — that record re-stages and is what you sign.'
      : 'Pick the other record below. The edge is written onto the subject.';
    var pred = $('link-predicate').value;
    $('link-save').disabled = !(sPath && oPath && pred && sPath !== oPath && (!oRec || oRec.linkable !== false));
    if (oRec && oRec.linkable === false) linkError(oRec.reason || 'that record cannot be an edge target');
  }
  function linkError(m) { var e = $('link-error'); e.textContent = m || ''; e.hidden = !m; }

  function loadPredicates() {
    if (link.predicates) return Promise.resolve(link.predicates);
    var sel0 = $('link-predicate'); sel0.textContent = '';
    var ph = el('option', '', 'reading the relationship vocabulary…'); ph.value = ''; sel0.appendChild(ph);
    window.busy.on(sel0);
    return api('/api/graph/predicates').then(function (r) {
      window.busy.off(sel0);
      link.predicates = r.ok ? r.j : {};
      var sel = sel0; sel.textContent = '';
      var blank = el('option', '', 'choose a relationship…'); blank.value = ''; sel.appendChild(blank);
      Object.keys(link.predicates).sort().forEach(function (ns) {
        var og = document.createElement('optgroup'); og.label = ns;
        (link.predicates[ns] || []).forEach(function (pr) {
          var o = el('option', '', pr.split(':')[1] + '  (' + pr + ')'); o.value = pr; og.appendChild(o);
        });
        sel.appendChild(og);
      });
      return link.predicates;
    });
  }

  function linkCrumbs() {
    var box = $('link-crumbs'); box.textContent = '';
    var parts = link.folder.split('/').filter(Boolean), acc = '/';
    function crumb(text, target, last) {
      var n = el(last ? 'span' : 'a', last ? 'crumb-here' : ''); if (!last) n.href = '#';
      n.appendChild(el('span', 'sq')); n.appendChild(document.createTextNode(text));
      if (!last) n.addEventListener('click', function (ev) { ev.preventDefault(); linkBrowse(target); });
      return n;
    }
    box.appendChild(crumb('home', '/', parts.length === 0));
    parts.forEach(function (pp, i) { acc += pp + '/'; box.appendChild(el('span', 'crumb-sep', '›')); box.appendChild(crumb(pp, acc, i === parts.length - 1)); });
  }

  function linkBrowse(f) {
    link.folder = norm(f) === '/' ? '/' : norm(f) + '/';
    linkCrumbs();
    var box = $('link-picker'); box.textContent = '';
    var reading = el('div', 'link-row disabled'); reading.appendChild(window.busy.node('reading…'));
    box.appendChild(reading);
    var at = link.folder;
    api(base + '/list?folder=' + encodeURIComponent(at)).then(function (r) {
      if (!r.ok || !r.j.next_cursor) return r;
      return restOfFolder(at, r.j.next_cursor, r.j.entries || []).then(function (all) { return { ok: true, j: { entries: all } }; });
    }).then(function (r) {
      if (link.folder !== at) return;             // another folder was opened while this one was read
      box.textContent = '';
      if (!r.ok) { box.appendChild(el('div', 'link-row disabled', r.j.error || 'could not list this folder')); return; }
      var entries = (r.j.entries || []).filter(function (e) { var p = norm(e.path); return p !== '/' && p !== norm(link.folder); });
      // a record STAGED in this session is a legitimate target (the picker reads what the write reads),
      // so overlay the pending adds the same way the grid does
      Object.keys(pending.adds).forEach(function (pp) {
        var parent = parentOf(pp);
        if (parent !== norm(link.folder) || entries.some(function (e) { return norm(e.path) === pp; })) return;
        entries.push({ path: pp, is_folder: false, ytype: pending.adds[pp].ytype, staged: true });
      });
      entries.sort(function (a, b) { if (!!a.is_folder !== !!b.is_folder) return a.is_folder ? -1 : 1; return baseName(a.path).localeCompare(baseName(b.path)); });
      if (!entries.length) box.appendChild(el('div', 'link-row disabled', 'nothing here'));
      entries.forEach(function (e) {
        var isRec = !e.is_folder && kindOf(e) === 'record';
        var chosenPath = link.object && link.object.path;
        var row = el('div', 'link-row' + (e.is_folder ? ' folder' : isRec ? '' : ' disabled') + (chosenPath === norm(e.path) ? ' on' : ''));
        row.dataset.path = norm(e.path);
        row.appendChild(el('span', 'sq'));
        row.appendChild(el('span', 'link-row-name', baseName(e.path) + (e.is_folder ? '/' : '')));
        if (e.staged) row.appendChild(el('span', 'chip pending', 'pending'));
        if (!e.is_folder && !isRec) row.appendChild(el('span', 'chip', 'not a record'));
        row.title = e.is_folder ? 'open this folder' : isRec ? 'choose this record' : 'only .yobj records can be linked — its companion record can';
        if (e.is_folder) row.addEventListener('click', function () { linkBrowse(norm(e.path) + '/'); });
        else if (isRec) row.addEventListener('click', function () { chooseObject(norm(e.path), e.kuri); });
        box.appendChild(row);
      });
    });
  }

  function chooseObject(path, kuri) {
    linkError('');
    // a record cannot reference itself, and the picker lists the subject alongside its siblings — say so
    // rather than leaving the operator with a dead Save button and no reason for it
    var other = link.flipped ? (link.subject && link.subject.path) : null;
    if (path === (link.flipped ? other : (link.subject && link.subject.path))) {
      linkError('That is the record you are linking FROM — a record cannot reference itself. Pick a '
                + 'different record, or use → to swap which one carries the edge.');
      return;
    }
    window.busy.wrap(null, api(base + '/graph/candidate?path=' + encodeURIComponent(path) + withKuri(kuri)),
                     { label: 'reading that record…', note: 'link-note' }).then(function (r) {
      if (!r.ok) { linkError(r.j.error || 'could not read that record'); return; }
      link.object = r.j; renderLinkEnds();
      $('link-picker').querySelectorAll('.link-row').forEach(function (row) {      // marked in place: the folder is not read again
        row.classList.toggle('on', row.dataset.path === norm(r.j.path));
      });
    });
  }

  function openLink(e) {
    linkError('');
    link.flipped = false; link.object = null;
    // the subject is read from the server — its ytype decides whether it can carry an edge at all — so
    // the note holds that wait rather than the two ends sitting blank
    var lnote = $('link-note'); lnote.textContent = ''; lnote.appendChild(window.busy.node('reading the record…'));
    api(base + '/graph/candidate?path=' + encodeURIComponent(e.path) + withKuri(e.kuri)).then(function (r) {
      lnote.textContent = '';
      link.subject = r.ok ? r.j : { path: e.path, ytype: e.ytype, label: baseName(e.path) };
      if (!r.ok) linkError(r.j.error || '');
      renderLinkEnds();
    });
    loadPredicates().then(renderLinkEnds);
    linkBrowse(parentOf(e.path) || '/');
    W.open('link');
  }

  function saveLink() {
    var sPath = linkSubjectPath(), oPath = linkObjectPath(), pred = $('link-predicate').value;
    if (!sPath || !oPath || !pred) return;
    linkError('');
    window.busy.wrap($('link-save'), post(base + '/graph/edge', { path: sPath, predicate: pred, target_path: oPath,
                                 valid_from: $('link-valid-from').value.trim() }),
                     { label: 'staging the link…', note: 'link-note' }).then(function (r) {
      if (!r.ok) { linkError(r.j.error || ('refused: ' + r.status)); return; }
      log('Linked ' + baseName(sPath) + ' —' + pred + '→ ' + baseName(oPath) + ' — pending until you store', 'ok');
      $('link-valid-from').value = '';
      recordCache = {};
      // the subject re-staged: refresh the grid + pending, and re-render the panel if it is showing it
      refresh();
      if (panelEntry && norm(panelEntry.path) === sPath) showContext(panelEntry);
      W.open('pending');
    });
  }

  function unlink(subjectPath, edge, after) {
    if (!confirm('Unlink ' + (edge.predicate || '') + ' → ' + (edge.yobj_label || edge.yobj) + '?\n\n'
                 + 'This stages an edit of ' + baseName(subjectPath) + '. Nothing already stored is erased — '
                 + 'the edge stops being asserted by the record\'s next version.')) return Promise.resolve();
    return post(base + '/graph/edge/remove', { path: subjectPath, predicate: edge.predicate || '',
                                        target_path: edge.yobj || '', valid_from: edge.valid_from || '' })
      .then(function (r) {
        if (!r.ok) {
          // the messages log sits BEHIND the relationships window, and this refusal is exactly the stale-row
          // case ("carries no <pred> edge to <target>") — so it has to appear where the × was clicked
          log('Unlink refused: ' + (r.j.error || r.status), 'danger');
          var re = $('rel-error');
          if (re && !$('win-relations').hidden) { re.hidden = false; re.textContent = r.j.error || ('refused: ' + r.status); }
          return;
        }
        log('Unlinked ' + (edge.predicate || '') + ' → ' + (edge.yobj_label || edge.yobj) + ' — pending until you store', 'ok');
        recordCache = {}; refresh();
        if (panelEntry && norm(panelEntry.path) === subjectPath) showContext(panelEntry);
        if (after) after();
        W.open('pending');
      });
  }

  function setActions(openTarget, downloadHref, note) {
    var op = $('act-open'), dl = $('act-download');
    op.hidden = !openTarget; dl.hidden = !downloadHref;
    if (openTarget) op.onclick = openTarget; if (downloadHref) dl.href = downloadHref;
    $('panel-note').textContent = note || '';
    $('tb-open').onclick = openTarget || null; $('tb-download').onclick = downloadHref ? function () { location.href = downloadHref; } : null;
    $('tb-open').disabled = !openTarget; $('tb-download').disabled = !downloadHref;
  }
  // ------------------------------------------------------------------ the raw yObj
  // Everything else in the panel is a RENDERING of the object — fields lifted out, media resolved,
  // edges drawn. This is the object itself: the bytes the book stores at that content address, which
  // for a folder is its list yObj, for a record the record, and for a content leaf its wrapper. One
  // read serves all three because the listing names all three the same way, by kuri.
  var RAW_ID = 'ctx-raw-yobj';
  function showRawYobj(e, btn) {
    var note = $('panel-note');
    return window.busy.wrap(btn, api(base + '/yobj?kuri=' + encodeURIComponent(e.kuri)),
                            { label: 'reading yObj…' })
      .then(function (r) {
        // the panel moved on while the read was in flight — the same trap the record read guards
        // against: the section would land under a DIFFERENT object's header and read as its yObj
        if (panelEntry !== e) return;
        if (!r.ok) { note.textContent = r.j.error || ('refused: ' + r.status); return; }
        note.textContent = '';
        // re-clicking REPLACES: a second section would leave two answers on the panel with nothing
        // to say which of them is the object in front of you
        var old = $(RAW_ID); if (old) old.remove();
        var sec = el('section', 'panel-section'); sec.id = RAW_ID;
        sec.appendChild(el('div', 'eyebrow', 'raw yObj · ' + shortHash(r.j.kuri || e.kuri)));
        if (r.j.is_json) {
          var raw = window.chainText.jsonNode(r.j.record); raw.style.maxHeight = '420px';
          sec.appendChild(raw);
        } else {
          sec.appendChild(el('p', 'faint mono', 'binary content · ' + r.j.size + ' bytes'));
        }
        $('panel-body').appendChild(sec);
      });
  }
  function showContext(e) {
    // what the panel is currently showing, which is not always the selection: the async record read
    // below compares against this before it renders anything into the panel.
    panelEntry = e;
    panelStale = false;   // this render IS the re-render: W.open's onOpen below must not start a second one
    W.open('context');
    var fields = $('ctx-fields'); fields.textContent = '';
    var body = $('panel-body'); stopMedia(body); body.textContent = '';
    var isRecord = !e.is_folder && kindOf(e) === 'record';
    var state = e.staged ? ((e.stagedLabel === 'modified' ? 'edited' : 'new') + ' — pending, not yet stored') : e.removed ? 'pending removal — stores as a delete' : 'stored';
    fields.appendChild(field('name', baseName(e.path)));
    var labelF = field('label', baseName(e.path)); fields.appendChild(labelF);
    fields.appendChild(field('type', e.is_folder ? 'folder' : isRecord ? 'record' : 'file'));
    var ytF = field('ytype', e.is_folder ? 'List' : typeLabel(e)); fields.appendChild(ytF);
    fields.appendChild(field('path', e.path, { copy: e.path, cls: 'wrap' }));
    if (!e.is_folder && e.size != null) fields.appendChild(field('size', fmtSize(e.size) + ' (' + e.size + ' bytes)'));
    fields.appendChild(field('state', state, { cls: (e.staged || e.removed) ? 'pending' : '' }));
    if (e.kuri) fields.appendChild(field('kuri', null, { node: window.chainText.kuri(e.kuri), copy: e.kuri }));
    var recPath = e.is_folder ? null : isRecord ? e.path : e.path + '.yobj';
    if (recPath) fields.appendChild(field('yobj vfs path', null, { node: (function () { var i = el('input'); i.readOnly = true; i.value = '/' + B + recPath; return i; })(), copy: '/' + B + recPath }));
    var un = $('act-unstage'); un.hidden = !(e.staged && !e.is_folder) && !e.removed;
    // an upload staged three paths, so this unstages them in sequence: the button stays busy for the
    // whole walk rather than looking finished after the first one
    un.onclick = function () { window.busy.wrap(un, unstage(e), { label: 'unstaging…' }); };
    // linking acts on a RECORD: for a raw content leaf the subject is its companion, which is the record
    // that carries the graph — the button says so rather than silently linking a different object
    var lk = $('act-link'), recPathForLink = e.is_folder ? null : (kindOf(e) === 'record' ? e.path : e.path + '.yobj');
    var rl = $('act-relations');
    rl.hidden = !recPathForLink;
    rl.onclick = recPathForLink ? function () { rel.trail = []; openRelations(norm(recPathForLink)); } : null;
    // a FOLDER has one too — the listing gives it the kuri of its list yObj — so this is offered
    // wherever the entry carries a content address, records and content leaves included
    var yb = $('act-yobj');
    yb.hidden = !e.kuri;
    yb.onclick = e.kuri ? function () { showRawYobj(e, yb); } : null;
    // minting names a STORED record by path and kuri: a staged one has no place on chain to point at yet
    var mt = $('act-mint'), mintable = isRecord && !e.staged && !e.removed;
    mt.hidden = !mintable;
    mt.onclick = mintable ? function () { window.rrMint.open({ path: norm(e.path), kuri: e.kuri || null }); W.open('mint'); } : null;
    lk.hidden = !recPathForLink;
    lk.textContent = kindOf(e) === 'record' ? 'Link…' : 'Link its record…';
    lk.onclick = recPathForLink ? function () { openLink({ path: norm(recPathForLink) }); } : null;
    if (e.is_folder) {
      // the folder's OWN numbers, off its list yObj: leaf_count (the fold), items, direct bytes, by type.
      // Absent means unknown — a folder written before list 2.1.0 says so rather than reading 0.
      if (e.kuri && !e.staged) {
        var fsBox = el('div', 'panel-section'); fsBox.appendChild(el('div', 'eyebrow', 'folder statistics'));
        var fsWait = el('p', 'faint mono'); fsWait.appendChild(window.busy.node('reading the folder yObj…')); fsBox.appendChild(fsWait);
        body.appendChild(fsBox);
        api(base + '/folder-stats?kuri=' + encodeURIComponent(e.kuri)).then(function (r) {
          if (panelEntry !== e) return;
          fsWait.remove();
          if (!r.ok) { fsBox.appendChild(el('p', 'note danger mono', r.j.error || 'could not read')); return; }
          var f = r.j, dl = el('dl', 'fields');
          function kv(k, v, cls) { var dt = el('dt', 'k', k), dd = el('dd', 'mono' + (cls ? ' ' + cls : ''), v); dl.appendChild(dt); dl.appendChild(dd); }
          kv('leaves in subtree', f.leaf_count == null ? 'unknown — written before list 2.1.0' : String(f.leaf_count), f.leaf_count == null ? 'stat-unknown' : '');
          kv('items here', f.items + ' (' + f.direct_leaves + ' record(s), ' + f.subfolders + ' folder(s))');
          kv('bytes here', fmtSize(f.direct_bytes) + (f.unsized ? ' + ' + f.unsized + ' unsized' : ''));
          Object.keys(f.by_ytype || {}).forEach(function (t) { kv(t, f.by_ytype[t].records + ' · ' + fmtSize(f.by_ytype[t].bytes)); });
          fsBox.appendChild(dl);
        });
      }
      setActions(function () { activate(e); }, null, e.staged ? 'a new folder — it lands in the archive when you add files to it and store' : '');
      $('act-open').textContent = 'Open folder';
      if (e.staged && e.stagedLabel === 'new · empty') {
        var forget = el('button', 'pending', 'Forget this folder'); forget.type = 'button';
        forget.onclick = function () { saveNewFolders(newFolders().filter(function (p) { return norm(p) !== norm(e.path); })); W.close('context'); go(folder); };
        body.appendChild(forget);
      }
      return;
    }
    $('act-open').textContent = 'Open';
    if (!isRecord) {
      var k = kindOf(e), ok = inlineOK(k, null, e.path);
      var leaf = e.staged && e.stagedRow ? { kind: k, path: e.path, kuri: e.stagedRow.kuri, mime: null, open: ok, name: baseName(e.path) } : { kind: k, path: e.path, kuri: null, mime: null, open: ok };
      setActions(function () { openViewer(e, e.staged ? leaf : null); }, e.staged ? contentUrl(leaf, true) : leafUrl(e.path, true), ok ? '' : "can't open this type here — download is available");
      var pv0 = contentPreview(leaf, null); if (pv0) body.appendChild(pv0);
    } else setActions(null, null, '');
    var loading = el('p', 'faint mono'); loading.appendChild(window.busy.node('reading record…'));
    body.appendChild(loading);
    loadRecord(recPath, isRecord ? e.kuri : null).then(function (c) {   // a legacy leaf's companion has no kuri at hand
      // the panel moved on while this record was being read: abandon it. Rendering anyway would
      // append the OLD record's sections under the NEW object's header and — worse — re-point
      // Open / Download at the old object, so the user downloads a file they are not looking at.
      // Guarded on `panelEntry` rather than the selection because the ytype link and the
      // relationship edges open the panel on an object that is deliberately NOT selected.
      if (panelEntry !== e) return;
      loading.remove();
      var rec = c.rec;
      if (!rec) { body.appendChild(el('p', 'faint', isRecord ? 'Could not read the record: ' + (c.error || 'unknown error') : 'No companion record beside this object.')); return; }
      if (rec.label || rec.name || rec.display_name || rec.title) labelF.querySelector('.v').textContent = rec.label || rec.display_name || rec.title || rec.name;
      var yv = ytF.querySelector('.v'); yv.textContent = ''; yv.appendChild(ytypeNode(rec));
      var content = isRecord ? contentOf(rec) : null;
      if (isRecord) {
        selectedContent = content; toolbarState();
        if (isBookmark(rec)) {
          setActions(function () { openBookmark(e, rec, norm(recPath)); }, null, '');
          $('act-open').textContent = 'Open bookmark';
          body.appendChild(bookmarkPanel(e, rec, norm(recPath)));
        } else if (isDeck(rec)) {
          var deckDir = parentOf(norm(recPath)), playable = baseName(recPath) === 'deck.yobj';
          setActions(playable ? function () { location.href = presentUrl(deckDir); } : null, null,
                     playable ? '' : 'a deck record plays when it is named deck.yobj, in its deck\'s folder');
          $('act-open').textContent = 'Present';
          body.appendChild(deckPanel(rec, deckDir, playable));
        } else if (isAiSession(rec)) {
          setActions(function () { location.href = playUrl(norm(recPath)); }, null, '');
          $('act-open').textContent = 'Play';
          body.appendChild(aiSessionPanel(rec, norm(recPath)));
        } else if (mediaPlayerOf(rec)) {
          setActions(function () { location.href = mediaPlayerUrl(rec, norm(recPath)); }, null, '');
          $('act-open').textContent = MEDIA_PLAYERS[rec.ytype][1];
        } else if (content) {
          setActions(content.open ? function () { openViewer(e, content, rec); } : null, contentUrl(content, true), content.open ? '' : "this media type can't be opened here — download is available");
          var pv = contentPreview(content, rec); if (pv) body.appendChild(pv);
        } else {
          // no content of its own: it opens as a READING of what the record says (a conversation as a conversation)
          setActions(function () { openReading(e, rec, norm(recPath)); }, null, '');
          $('act-open').textContent = 'Read';
        }
      }
      renderRecord(rec, body, content, recPath);
    });
  }
  function unstagePath(path) {
    // returns whether it actually landed: abort() counts the failures so it can never report a
    // discard that did not happen.
    return post(base + '/unstage', { path: path }).then(function (r) { if (r.ok) log('Unstaged ' + path); else log('Unstage failed for ' + path + ': ' + (r.j.error || r.status), 'danger'); return r.ok; });
  }
  function unstage(e) {
    // an upload stages ONE record now (its media and thumbnail live in the store by address and ride the
    // record's add), so unstaging the record is the whole undo. A LEGACY session may still hold the old
    // three-leaf shape (a leaf, `<leaf>.thumb.jpg`, `<leaf>.yobj`); those siblings are swept with it.
    var companions = kindOf(e) === 'record' ? [] : [e.path + '.thumb.jpg', e.path + '.yobj'];
    return companions.filter(function (c) { return !!pending.adds[norm(c)]; })
      .reduce(function (pr, c) { return pr.then(function () { return unstagePath(c); }); },
              unstagePath(e.path))
      .then(function () { W.close('context'); refresh(); });
  }

  // ------------------------------------------------------------------ viewer
  // Subtitles travel as sibling WebVTT files named after the video: `talk.mp4` beside `talk.en.vtt`,
  // `talk.ta.vtt` — the `<stem>.<lang>.vtt` convention (lang a BCP-47 tag). Any language present is
  // offered; nothing is generated here. A record's media is matched by its own name too.
  var SUB_RE = /^(.+)\.([a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*)\.vtt$/;
  // a subtitle UPLOADED through the room is a record beside the video (`talk.en.vtt.yobj`) whose `source` names
  // the sealed .vtt by address — the common case, since an upload never puts bytes at a tree path
  var SUB_REC_RE = /^(.+)\.([a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*)\.vtt\.yobj$/;
  function stemOf(name) { name = baseName(name || '').replace(/\.yobj$/, ''); var i = name.lastIndexOf('.'); return i > 0 ? name.slice(0, i) : name; }
  function langLabel(l) {
    try { var n = new Intl.DisplayNames([l], { type: 'language' }).of(l); if (n && n !== l) return n; } catch (x) {}
    return l;
  }
  function subtitlesFor(e, content) {
    var dir = parentOf(e.path), stems = {}, seen = {};
    stems[stemOf(e.path)] = true; if (content && content.name) stems[stemOf(content.name)] = true;
    return listed.filter(function (x) { return !x.is_folder && !x.removed && parentOf(x.path) === dir; })
      .map(function (x) {
        var m = SUB_RE.exec(baseName(x.path)), url = null;
        if (m) {
          url = x.staged && x.stagedRow && x.stagedRow.kuri
            ? contentUrl({ kuri: x.stagedRow.kuri, name: baseName(x.path), mime: 'text/vtt' }, false) : leafUrl(x.path, false);
        } else if ((m = SUB_REC_RE.exec(baseName(x.path)))) {
          // the record's own source: read from the folder's prefetched records (no extra request); a record not
          // yet read (a staged upload) is skipped rather than guessed
          var cached = recordCache[norm(x.path)], c = cached && cached.rec ? contentOf(cached.rec) : null;
          if (c && c.kuri) url = contentUrl({ kuri: c.kuri, name: baseName(x.path).replace(/\.yobj$/, ''), mime: 'text/vtt' }, false);
        }
        if (!m || !url || !stems[m[1]] || seen[m[2]]) return null;
        seen[m[2]] = true; return { lang: m[2], url: url };
      })
      .filter(Boolean)
      .sort(function (a, b) { return a.lang.localeCompare(b.lang); });
  }
  // Every subtitle a video has, as {lang, url, from}. The RECORD's own `subtitles[]` comes first (yettagam
  // video/audio 2.1.0, YIP-0032): each entry names its file by a logical path, which is an in-book tree path or a
  // store address (`…/files/blake3/…`). Then the folder's sibling `<stem>.<lang>.vtt` files, for the languages
  // the record does not list. One track per language.
  function subtitleSources(e, content, rec) {
    var out = [], seen = {};
    var recDir = e && e.path ? parentOf(e.path) : '/';
    (rec && Array.isArray(rec.subtitles) ? rec.subtitles : []).forEach(function (sub) {
      if (!sub || typeof sub.path !== 'string' || typeof sub.lang !== 'string' || !/^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$/.test(sub.lang) || seen[sub.lang]) return;
      var kuri = kuriFromYpath(sub.path), url;
      if (kuri) url = contentUrl({ kuri: kuri, name: baseName(sub.path), mime: 'text/vtt' }, false);
      else {
        var p = sub.path.charAt(0) === '/' ? inBook(sub.path) : norm(recDir + '/' + sub.path);   // relative = beside the record
        var st = pending.adds[norm(p)];
        url = st && st.kuri ? contentUrl({ kuri: st.kuri, name: baseName(p), mime: 'text/vtt' }, false) : leafUrl(p, false);
        // a file UPLOADED into a book is only its record (`<file>.yobj`) whose source names the sealed bytes: the
        // logical path in subtitles[] is then not a leaf, so the record beside it is read and its bytes used
        if (!(st && st.kuri)) { seen[sub.lang] = true; out.push({ lang: sub.lang, url: url, recPath: norm(p) + '.yobj', from: 'record' }); return; }
      }
      seen[sub.lang] = true; out.push({ lang: sub.lang, url: url, from: 'record' });
    });
    (e ? subtitlesFor(e, content) : []).forEach(function (sub) {
      if (seen[sub.lang]) return;
      seen[sub.lang] = true;
      out.push({ lang: sub.lang, from: 'folder', url: sub.url });
    });
    return out.sort(function (a, b) { return a.lang.localeCompare(b.lang); });
  }
  function addSubtitles(video, subs) {
    if (!subs.length) return;
    // show the reader's own language when the folder has it, else English, else leave captions off
    var want = (navigator.language || 'en').toLowerCase(), pick = null;
    subs.forEach(function (s) { if (!pick && want.indexOf(s.lang.toLowerCase()) === 0) pick = s.lang; });
    if (!pick && subs.some(function (s) { return s.lang === 'en'; })) pick = 'en';
    subs.forEach(function (s) {
      var t = el('track'); t.kind = 'subtitles'; t.srclang = s.lang; t.label = langLabel(s.lang);
      if (s.recPath) {
        // the record first (an uploaded .vtt lives only as its record); the plain leaf if there is no record
        loadRecord(s.recPath).then(function (r) {
          var c = r && r.rec ? contentOf(r.rec) : null;
          t.src = c && c.kuri ? contentUrl({ kuri: c.kuri, name: baseName(s.recPath).replace(/\.yobj$/, ''), mime: 'text/vtt' }, false) : s.url;
        });
      } else {
        t.src = s.url;
      }
      if (s.lang === pick) t.default = true;
      video.appendChild(t);
    });
    log('Subtitles: ' + subs.map(function (s) { return s.lang; }).join(', '));
  }
  function openViewer(e, content, rec) {
    var body = $('viewer-body'); stopMedia(body); body.textContent = '';
    body.classList.remove('bm-mode'); $('viewer-download').hidden = false;
    pauseMedia($('panel-body'));   // one thing plays at a time
    var kind = content ? content.kind : kindOf(e);
    var ok = content ? content.open : inlineOK(kind, null, e.path);
    var url = content ? contentUrl(content, false) : leafUrl(e.path, false);
    $('viewer-name').textContent = baseName(e.path) + (content ? '  ·  ' + content.kind : '');
    $('viewer-name').title = content ? (content.kuri || content.path) : e.path;
    $('viewer-download').href = content ? contentUrl(content, true) : leafUrl(e.path, true);
    W.open('viewer');
    var node;
    if (!ok) { var msg = el('div', 'viewer-msg'); msg.appendChild(el('p', '', "This type can't be opened here.")); msg.appendChild(el('p', 'faint', 'Download it to open on your device.')); body.appendChild(msg); log("Cannot open " + baseName(e.path) + " here — download offered"); return; }
    if (kind === 'image') { node = el('img'); node.src = url; node.alt = baseName(e.path); }
    else if (kind === 'video') { node = el('video'); node.src = url; node.controls = true; node.autoplay = true; addSubtitles(node, subtitleSources(e, content, rec)); }
    else if (kind === 'audio') { node = el('audio'); node.src = url; node.controls = true; node.autoplay = true; }
    else if (kind === 'pdf') { node = el('iframe', 'viewer-pdf'); node.src = url; node.title = baseName(e.path); }
    else if (kind === 'terminal') { node = terminalViewer(url); }
    else {
      // a text leaf is fetched through the media gateway, which can be a remote read: the pane says so,
      // and says so too when the read fails rather than sitting on "loading…" for good
      if (isMarkdown(e, content)) { node = markdownViewer(e, url); }
      else {
        node = el('pre', 'mono viewer-text'); node.appendChild(window.busy.node('loading…'));
        fetch(url).then(function (r) { return r.text(); })
          .then(function (t) { node.textContent = t; })
          .catch(function (er) { node.textContent = 'Could not read this object: ' + String((er && er.message) || er); });
      }
    }
    body.appendChild(node);
    log('Opened ' + baseName(e.path));
  }
  // ------------------------------------------------------------------ terminal output
  // An asciicast `.cast` opens as a terminal (terminal.js: colours, `\r` progress bars collapsed, the exit footer).
  // Fetched like a text leaf, with the same loading and failure notes; a file that does not parse is shown as plain
  // text, with one line saying why.
  // The viewer's read of a cast. ONE entry is kept, so reopening the cast just shown does not fetch it again, and
  // only when that is safe and cheap: the address names a kuri (content-addressed, so it can never go stale — a
  // `?path=` address can be re-staged under the same path, so it is never kept, and opening one drops the entry),
  // and the text is at most CAST_KEEP (above it, the text is let go once the viewer has drawn it). A failed read is
  // forgotten, so the next open tries again. A refresh drops the entry too.
  var CAST_KEEP = 2 * 1024 * 1024, castRead = null;   // {url, p}
  function readCast(url) {
    if (castRead && castRead.url === url) return castRead.p;
    var p = fetch(url).then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.text(); })
      .then(function (t) { if (t.length > CAST_KEEP && castRead && castRead.p === p) castRead = null; return t; });
    castRead = /[?&]kuri=/.test(url) ? { url: url, p: p } : null;
    p.catch(function () { if (castRead && castRead.p === p) castRead = null; });
    return p;
  }
  // The record panel needs the header only, which is the cast's first line: it asks for the first CAST_HEAD bytes
  // (a Range read) and keeps the text up to the first newline. A server that ignores Range answers 200 with the
  // whole file; that is read only when its Content-Length says it is small, else the fields show as unknown.
  var CAST_HEAD = 65536;
  function castHead(url) {
    return fetch(url, { headers: { Range: 'bytes=0-' + (CAST_HEAD - 1) } }).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      if (r.status !== 206) {
        var cl = r.headers.get('Content-Length'), len = cl == null || cl === '' ? NaN : Number(cl);   // none: not small
        if (!(len >= 0 && len <= CAST_HEAD)) throw new Error('the server sent the whole cast');
      }
      return r.text();
    }).then(function (t) { t = String(t).slice(0, CAST_HEAD); var nl = t.indexOf('\n'); return nl >= 0 ? t.slice(0, nl) : t; });
  }
  // the record panel's media rows for a cast: command, exit and duration, from its header
  function terminalRows(content, rows) {
    var cmd = el('span', 'mono', '…'), ex = el('span', 'mono', '…'), du = el('span', 'mono', '…');
    rows.push(kv('command', null, { node: cmd }), kv('exit', null, { node: ex }), kv('duration', null, { node: du }));
    castHead(contentUrl(content, false)).then(function (t) {
      var h = window.terminal.headerFields(t) || {};
      cmd.textContent = h.command != null ? '$ ' + h.command : '—';
      ex.textContent = h.exit != null ? (h.exit === 0 ? '✓ ' : '✗ ') + h.exit : '—';
      du.textContent = h.duration || '—';
    }, function () { cmd.textContent = ex.textContent = du.textContent = '—'; });
  }
  function terminalViewer(url) {
    var box = el('div', 'viewer-term'); box.appendChild(window.busy.node('loading…'));
    readCast(url)
      .then(function (t) {
        box.textContent = '';
        var parsed = window.terminal.parse(t), node = parsed.error ? null : window.terminal.render(parsed);
        if (node) { box.appendChild(node); return; }
        box.appendChild(el('p', 'faint viewer-term-note', 'Shown as plain text: ' + (parsed.error || 'it could not be drawn as a terminal') + '.'));
        box.appendChild(el('pre', 'mono viewer-text', t));
      })
      .catch(function (er) { box.textContent = ''; box.appendChild(el('pre', 'mono viewer-text', 'Could not read this object: ' + String((er && er.message) || er))); });
    return box;
  }
  // ------------------------------------------------------------------ markdown
  // A .md file opens RENDERED, with a Raw toggle (the choice is remembered on this browser). markdown.js does the
  // rendering and escapes every character it emits; the two resolvers below are the only way the document reaches
  // anything, and both stay inside THIS book. A relative link resolves against the document's own folder, so
  // `notes.md`, `sub/notes.md` and `../x.md` land on the file the author meant: clicking opens it here (a folder
  // opens as a folder); the link's address is a ?folder=&select= deep link, for a new tab.
  var MD_EXT = /\.(md|markdown|mdown|mkd)$/i, MD_MODE_KEY = 'rr-md-mode';
  function docPath(e) { return norm(e.path).replace(/\.yobj$/i, ''); }   // README.md.yobj → README.md
  function isMarkdown(e, content) {
    if (content && /^text\/(x-)?markdown/i.test(content.mime || '')) return true;
    return MD_EXT.test(docPath(e)) || !!(content && MD_EXT.test(content.path || ''));
  }
  function mdMode(set) {
    try { if (set) localStorage.setItem(MD_MODE_KEY, set); return localStorage.getItem(MD_MODE_KEY) === 'raw' ? 'raw' : 'rendered'; }
    catch (x) { return set || 'rendered'; }
  }
  function bookHref(path) {
    var dir = parentOf(path) || '/';
    return location.pathname + '?folder=' + encodeURIComponent(dir === '/' ? '/' : dir + '/') +
           '&select=' + encodeURIComponent(path);
  }
  function mdOptions(dir) {
    return {
      dir: dir,
      hrefFor: function (path) { return bookHref(path); },
      imgFor: function (path) {
        // only an image this folder's listing names: a plain leaf by its path, an upload by its record's sealed bytes
        var p = norm(path), hit = null;
        listed.forEach(function (x) { var q = norm(x.path); if (q === p || q === p + '.yobj') hit = x; });
        if (!hit) return null;
        if (norm(hit.path) === p) return leafUrl(p, false);
        var c = recordCache[norm(hit.path)]; var ct = c && c.rec ? contentOf(c.rec) : null;
        return ct && ct.kuri ? contentUrl(ct, false) : null;
      },
    };
  }
  // open a path named by a document's link: the file in the viewer (a record or a plain leaf), or a folder
  function openBookPath(path) {
    var p = norm(path), dir = parentOf(p) || '/';
    return go(dir === '/' ? '/' : dir + '/').then(function () {
      var hit = null;
      listed.forEach(function (x) { var q = norm(x.path); if (q === p + '.yobj' || (q === p && !hit)) hit = x; });
      if (!hit) { log('Not in this book: ' + p, 'danger'); return; }
      selectPath(hit.path);
      if (hit.is_folder) { go(p + '/'); return; }
      activate(hit);
    });
  }
  // a link to a sound or a video in this book gets a player right under it, so a document can be READ WITH ITS
  // MUSIC: the paragraph that talks about a clip plays that clip. Nothing loads until play (preload="none"), and
  // only files this book holds — an upload by its record's sealed bytes, a plain leaf by its path.
  function mdPlayers(root) {
    var seen = {};
    Array.prototype.forEach.call(root.querySelectorAll('a[data-code-path]'), function (a) {
      var p = norm(a.getAttribute('data-code-path')), k = kindOf({ path: p });
      if ((k !== 'audio' && k !== 'video') || seen[p]) return;
      seen[p] = true;
      var player = el(k === 'audio' ? 'audio' : 'video', 'md-player');
      player.controls = true; player.preload = 'none'; player.title = baseName(p);
      player.addEventListener('play', function () {   // one thing plays at a time
        Array.prototype.forEach.call(root.querySelectorAll('.md-player'), function (o) { if (o !== player) o.pause(); });
      });
      var block = a.closest('li, p, td, blockquote') || a;
      block.insertAdjacentElement('afterend', player);
      loadRecord(p + '.yobj').then(function (r) {
        var c = r && r.rec ? contentOf(r.rec) : null;
        player.src = c && (c.kuri || c.path) ? contentUrl(c, false) : leafUrl(p, false);
      }, function () { player.src = leafUrl(p, false); });
    });
  }
  function markdownViewer(e, url) {
    var wrap = el('div', 'viewer-md'), bar = el('div', 'viewer-md-bar'), rendered = el('div', 'markdown viewer-md-body'),
        raw = el('pre', 'mono viewer-text'), text = null;
    var bR = el('button', 'secondary', 'Rendered'), bW = el('button', 'secondary', 'Raw');
    bR.type = bW.type = 'button';
    bar.appendChild(bR); bar.appendChild(bW);
    wrap.appendChild(bar); wrap.appendChild(rendered); wrap.appendChild(raw);
    function show(mode) {
      rendered.hidden = mode !== 'rendered'; raw.hidden = mode !== 'raw';
      bR.setAttribute('aria-pressed', String(mode === 'rendered')); bW.setAttribute('aria-pressed', String(mode === 'raw'));
      bR.classList.toggle('on', mode === 'rendered'); bW.classList.toggle('on', mode === 'raw');
    }
    bR.addEventListener('click', function () { show(mdMode('rendered')); });
    bW.addEventListener('click', function () { show(mdMode('raw')); });
    rendered.addEventListener('click', function (ev) {
      var a = ev.target.closest && ev.target.closest('a[data-code-path]');
      if (!a || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.button === 1) return;   // a new tab follows the href
      ev.preventDefault(); W.close('viewer'); closeViewer(); openBookPath(a.getAttribute('data-code-path'));
    });
    rendered.appendChild(window.busy.node('loading…')); raw.appendChild(window.busy.node('loading…'));
    show(mdMode());
    fetch(url).then(function (r) { return r.text(); }).then(function (t) {
      text = t; raw.textContent = t;
      // THE ONE innerHTML HERE: the renderer escapes every character of the source and writes only its own tags
      rendered.innerHTML = window.rrMarkdown ? window.rrMarkdown.render(t, mdOptions(parentOf(docPath(e)) || '/')) : '';
      if (!window.rrMarkdown) rendered.textContent = t;
      else mdPlayers(rendered);
    }).catch(function (er) {
      var msg = 'Could not read this object: ' + String((er && er.message) || er);
      raw.textContent = msg; rendered.textContent = msg;
    });
    return wrap;
  }
  function closeViewer() { var b = $('viewer-body'); stopMedia(b); b.textContent = ''; b.classList.remove('bm-mode'); }
  // ------------------------------------------------------------------ following a link out of a record
  // A record's link (a graph edge, a conversation's artifact) goes where it names: a metarium:// URI through this
  // room's resolver to the thing itself in its book (opened), an https URL in a new tab, a path in this book in
  // place. reading.js decides which a target is and builds every href; nothing else is followed.
  function followMetarium(href) {
    return api(href + (href.indexOf('?') >= 0 ? '&' : '?') + 'format=json').then(function (r) {
      var b = r.j && r.j.found && typeof r.j.browse === 'string' && r.j.browse.indexOf('/browse/') === 0 ? r.j.browse : null;
      if (!b) { window.open(href, '_blank', 'noopener'); return; }   // the resolver page says honestly why not
      var sel = /[?&]select=/.test(b);
      log('Following ' + (r.j.label || r.j.path) + ' → ' + (r.j.archive || '') + ' · ' + (r.j.book_label || r.j.book || ''));
      location.href = b + (sel ? '&open=1' : '');
    });
  }
  function followTarget(target, inBookOpen) {
    var t = window.rrReading ? window.rrReading.targetLink(target, { bookHref: function (p) { return bookHref(norm(inBook(p))); } }) : null;
    if (!t) { var p = inBook(target); if (p && p.charAt(0) === '/' && p.charAt(1) !== '/') inBookOpen(norm(p)); return; }
    if (t.kind === 'metarium') followMetarium(t.href);
    else if (t.kind === 'external') window.open(t.href, '_blank', 'noopener,noreferrer');
    else inBookOpen(norm(inBook(t.path)));
  }
  // ------------------------------------------------------------------ reading view
  // A record with no content of its own (a conversation, a note, a type's own record…) opens as a READING of what
  // it says: reading.js builds it from the record as text, and its links are ones it built (this room's resolver for
  // metarium://, this book for a path, a new tab for https). A staged record says it is not stored yet.
  // a leaf of this book as text, for the reading view's terminal outputs: by its path through the media route, or a
  // leaf staged in this room by its pending bytes (kuri). A refusal rejects with `status` and `missing` on the error.
  // The media route answers a leaf that is not in the tree with 409 {"error": "NotInTree: …"} (every JoinError is a
  // 409), so `missing` is a 404 or that 409 — not a key refusal, a 5xx or any other 409.
  function readBookLeaf(p) {
    var q = norm(inBook(p)), staged = pending.adds[q];
    var url = staged && staged.kuri ? contentUrl({ kuri: staged.kuri, name: baseName(q) }, false) : leafUrl(q, false);
    return fetch(url).then(function (r) {
      if (r.ok) return r.text();
      return Promise.resolve().then(function () { return r.json(); }).then(null, function () { return {}; }).then(function (j) {
        var said = String((j && typeof j === 'object' && j.error) || '');
        var er = new Error('HTTP ' + r.status); er.status = r.status;
        er.missing = r.status === 404 || (r.status === 409 && /^NotInTree\b/.test(said));
        throw er;
      });
    });
  }
  function openReading(e, rec, recPath) {
    var body = $('viewer-body'); stopMedia(body); body.textContent = '';
    pauseMedia($('panel-body'));
    body.classList.add('bm-mode');
    var conv = window.rrReading && window.rrReading.isConversation(rec);
    $('viewer-name').textContent = (str(rec.label) || str(rec.title) || baseName(recPath)) + '  ·  ' + (conv ? 'conversation' : ytypeName(rec.ytype) || 'record') +
      (e.staged || (pending.adds[norm(recPath)]) ? '  ·  pending, not yet stored' : '');
    $('viewer-name').title = recPath;
    $('viewer-download').hidden = true;
    W.open('viewer');
    if (!window.rrReading) { body.appendChild(window.chainText.jsonNode(rec)); return; }
    var page = window.rrReading.render(document, rec, {
      bookHref: function (p) { return bookHref(norm(inBook(p))); },   // a full ypath (/<book>/…) names this book too
      openBookPath: function (p) { W.close('viewer'); closeViewer(); openBookPath(norm(inBook(p))); },
      openMetarium: followMetarium,
      recordPath: norm(inBook(recPath)),
      // a terminal output beside the record: read by its path in this book (a staged one by its pending bytes)
      readLeaf: readBookLeaf,
    });
    if (e.staged || pending.adds[norm(recPath)]) page.insertBefore(el('p', 'bm-warn', 'Pending — staged in this room, not yet stored on chain.'), page.firstChild);
    body.appendChild(page);
    body.scrollTop = 0;
    log('Opened ' + (conv ? 'conversation ' : 'record ') + recPath);
  }

  // ------------------------------------------------------------------ decks
  // a DECK (/ytypes/deck/, readingroom/types/deck.ytype): a presentation folder's record. The card shows what the
  // record says (title, summary, when, slides) as TEXT, and a Present button into the room's player.
  function isDeck(rec) { return !!(rec && typeof rec === 'object' && (rec.ytype === '/ytypes/deck/' || rec.ytype === 'deck')); }
  function deckPanel(rec, dir, playable) {
    var s = el('section', 'panel-section bm-panel');
    s.appendChild(el('div', 'eyebrow', 'presentation'));
    s.appendChild(el('div', 'bm-title', str(rec.label) || str(rec.name) || baseName(dir)));
    var g = obj(rec.given_at), meta = el('div', 'bm-meta');
    [str(g.date), str(g.event), str(g.place)].filter(Boolean).forEach(function (t) { meta.appendChild(el('span', 'chip', t)); });
    var n = arr(rec.slides).length; if (n) meta.appendChild(el('span', 'mono faint', n + ' slide' + (n === 1 ? '' : 's')));
    s.appendChild(meta);
    var cover = str(rec.cover);
    if (cover && !/(^|\/)\.\.?(\/|$)/.test(cover)) {
      // the cover is a file in the deck's folder: a plain leaf, or an upload's record naming the sealed bytes
      var img = el('img', 'bm-thumb'); img.alt = ''; img.loading = 'lazy';
      var cp = norm(dir + '/' + cover);
      loadRecord(cp + '.yobj').then(function (r) {
        var c = r && r.rec ? contentOf(r.rec) : null;
        img.src = c && c.kuri ? contentUrl(c, false) : leafUrl(cp, false);
      });
      img.onerror = function () { img.remove(); };
      s.appendChild(img);
    }
    var para = str(rec.summary) || str(rec.description);
    if (para) s.appendChild(el('p', 'panel-desc', para));
    if (n) {
      var ol = el('ol', 'mono faint');
      arr(rec.slides).slice(0, 40).forEach(function (sl, i) { ol.appendChild(el('li', '', str(obj(sl).title) || 'slide ' + (i + 1))); });
      s.appendChild(ol);
    }
    if (playable) {
      var a = el('a', 'bm-open', 'Present'); a.href = presentUrl(dir);
      a.title = 'play it full screen in this room, on this machine only, with the notes in a presenter window';
      s.appendChild(a);
    }
    return s;
  }

  // ------------------------------------------------------------------ AI sessions
  // an AI SESSION (/ytypes/ai_session/, book-local): a session, one of its versions, or a timeline entry. Each plays
  // the storyboard it points at in the room's reel player (docs/ai-session-player.md); the player resolves the record.
  // only the kinds the player plays: any other ai_session record opens as a reading, like any record
  var AI_SESSION_KINDS = ['session', 'version', 'timeline'];
  function isAiSession(rec) {
    return !!(rec && typeof rec === 'object' && (rec.ytype === '/ytypes/ai_session/' || rec.ytype === 'ai_session') &&
              AI_SESSION_KINDS.indexOf(rec.kind) >= 0);
  }
  function playUrl(recPath) {
    return '/play/' + encodeURIComponent(A) + '/' + encodeURIComponent(B) + norm(recPath).split('/').map(encodeURIComponent).join('/');
  }
  // a MEDIA LIST (readingroom/media_lists.py): each kind opens in its ONE player (/player/<player>/…), which refuses
  // any other record. A custom playlist has no player yet: it opens as a reading.
  var MEDIA_PLAYERS = {
    '/ytypes/audio_playlist/': ['audio', 'Play'], '/ytypes/video_playlist/': ['video', 'Play'],
    '/ytypes/gif_playlist/': ['gif', 'Play GIFs'], '/ytypes/image_gallery/': ['gallery', 'Open gallery']
  };
  function mediaPlayerOf(rec) { return !!(rec && typeof rec === 'object' && MEDIA_PLAYERS[rec.ytype]); }
  function mediaPlayerUrl(rec, recPath) {
    return '/player/' + MEDIA_PLAYERS[rec.ytype][0] + '/' + encodeURIComponent(A) + '/' + encodeURIComponent(B) +
      norm(recPath).split('/').map(encodeURIComponent).join('/');
  }
  function aiSessionPanel(rec, recPath) {
    var s = el('section', 'panel-section bm-panel');
    s.appendChild(el('div', 'eyebrow', 'AI session · ' + (str(rec.kind) || 'record')));
    s.appendChild(el('div', 'bm-title', str(rec.title) || str(rec.label) || baseName(recPath)));
    var meta = el('div', 'bm-meta');
    if (str(rec.at)) meta.appendChild(el('span', 'chip', str(rec.at)));
    var n = arr(rec.versions).length; if (n) meta.appendChild(el('span', 'mono faint', n + ' version' + (n === 1 ? '' : 's')));
    s.appendChild(meta);
    var para = str(rec.description) || str(rec.summary);
    if (para) s.appendChild(el('p', 'panel-desc', para));
    var a = el('a', 'bm-open', 'Play'); a.href = playUrl(recPath);
    a.title = rec.kind === 'session' ? 'play its latest version in this room\'s player' : 'play the storyboard in this room\'s player';
    s.appendChild(a);
    return s;
  }

  // ------------------------------------------------------------------ bookmarks
  // A bookmark (`/ytypes/bookmark/`) is a full record of one thing found on the internet, kept in ONE folder:
  // `<id>/bookmark.yobj` beside `<id>/content/`. Its `content[]` names every kept file by a path RELATIVE to that
  // folder (`content/<name>`) and the record the room made for it (`content/<name>.yobj`, whose `source` names the
  // sealed blob). The panel shows a summary; Open shows the whole page in the viewer window. Every string here came
  // from a record, so all of it goes in as TEXT (el / textContent), and the only link that leaves the room is the
  // bookmark's own http(s) `where.url`.
  var BOOKMARK_YTYPE = '/ytypes/bookmark/';
  function isBookmark(rec) { return !!(rec && typeof rec === 'object' && rec.ytype === BOOKMARK_YTYPE); }
  function str(v) { return typeof v === 'string' ? v : (typeof v === 'number' ? String(v) : ''); }
  function arr(v) { return Array.isArray(v) ? v : []; }
  function obj(v) { return v && typeof v === 'object' && !Array.isArray(v) ? v : {}; }
  // a content path resolved against the bookmark's folder; a path that climbs out (`..`) or is not a string is no path
  function bmPath(dir, rel) {
    if (typeof rel !== 'string' || !rel) return null;
    if (rel.split('/').some(function (seg) { return seg === '..' || seg === '.'; })) return null;
    return rel.charAt(0) === '/' ? norm(inBook(rel)) : norm((dir || '/') + '/' + rel);
  }
  function bmRecordPath(dir, c) { c = obj(c); return bmPath(dir, str(c.record) || (str(c.path) ? str(c.path) + '.yobj' : '')); }
  function fmtDuration(s) {
    s = Number(s); if (!isFinite(s) || s < 0) return '';
    s = Math.round(s); var h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, x = s % 60;
    return (h ? h + ':' + (m < 10 ? '0' : '') : '') + m + ':' + (x < 10 ? '0' : '') + x;
  }
  // a linked record that is not there is said in place, never a crash
  function bmMissing(path, why) {
    var p = el('p', 'bm-missing mono', 'missing: ' + (path || '(no path)'));
    if (why) p.title = String(why);
    return p;
  }
  function bmBadges(list, cls) {
    var box = el('span', 'bm-badges');
    arr(list).forEach(function (n) { if (str(n)) box.appendChild(el('span', 'chip ' + (cls || 'warn'), str(n))); });
    return box;
  }
  function bmText(t, cls) { return el('p', 'bm-text' + (cls ? ' ' + cls : ''), t); }
  function bmList(items) {
    var ul = el('ul', 'bm-list');
    items.forEach(function (n) { var li = el('li'); if (typeof n === 'string') li.textContent = n; else li.appendChild(n); ul.appendChild(li); });
    return ul;
  }
  // the media a content entry's media_type (or its name) says it is
  function bmKind(c) { c = obj(c); return kindFromMime(str(c.media_type)) || kindOf({ path: str(c.path) }); }
  // the hero: the video, else the image, else the audio, else an NFT's media (an animation_url video, else its image,
  // else an animation_url audio), else the thumbnail
  function bmPickHero(bm) {
    var cs = arr(bm.content).filter(function (c) { return c && typeof c === 'object'; });
    var by = function (role, kinds) {
      for (var i = 0; i < cs.length; i++) if (cs[i].role === role && (!kinds || kinds.indexOf(bmKind(cs[i])) >= 0)) return cs[i];
      return null;
    };
    return by('video') || by('image') || by('audio') || by('nft_media', ['video']) || by('nft_media', ['image']) || by('nft_media', ['audio'])
        || by('primary', ['video', 'image', 'audio']) || by('thumbnail') || null;
  }
  // the bookmark's own subtitle files (content[] role `subtitles`, with a `lang`), read through their records — so a
  // video whose record does not list them yet still gets every kept language
  function bmSubtitles(bm, dir) {
    var subs = arr(bm.content).filter(function (c) { return c && c.role === 'subtitles' && /^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$/.test(str(c.lang)); });
    return Promise.all(subs.map(function (c) {
      var rp = bmRecordPath(dir, c); if (!rp) return null;
      return loadRecord(rp).then(function (r) {
        var sc = r && r.rec ? contentOf(r.rec) : null;
        return sc && sc.kuri ? { lang: c.lang, from: 'bookmark', url: contentUrl({ kuri: sc.kuri, name: baseName(str(c.path)) || 'subtitles.vtt', mime: 'text/vtt' }, false) } : null;
      });
    })).then(function (xs) { return xs.filter(Boolean); });
  }
  // the hero figure, filled once its record has been read. `win` names the window the full-screen button brings
  // forward. The figure lives inside the panel or the viewer body, so stopMedia on either tears its media down like
  // every other preview; a read that lands after the window moved on finds the figure detached and adds nothing.
  function bmHero(bm, dir, opts) {
    opts = opts || {};
    var fig = el('figure', 'panel-preview bm-hero' + (opts.small ? ' bm-hero-small' : ''));
    var c = bmPickHero(bm);
    if (!c) { fig.appendChild(el('p', 'faint bm-none', 'no media kept with this bookmark')); return fig; }
    var rp = bmRecordPath(dir, c);
    if (!rp) { fig.appendChild(bmMissing(str(c.record) || str(c.path))); return fig; }
    var wait = el('p', 'faint mono bm-none'); wait.appendChild(window.busy.node('reading ' + baseName(rp) + ' …')); fig.appendChild(wait);
    loadRecord(rp).then(function (r) {
      if (!fig.isConnected) return;
      wait.remove();
      var rec = r && r.rec, content = rec ? contentOf(rec) : null;
      if (!rec || !content) { fig.appendChild(bmMissing(rp, r && r.error)); return; }
      var kind = content.kind;
      if (kind === 'video' && content.open) {
        var vid = el('video', 'panel-video'); vid.controls = true; vid.preload = 'metadata'; vid.playsInline = true;
        var th = rec.thumbnail && kuriFromYpath(rec.thumbnail.ypath);
        if (th) vid.poster = contentUrl({ kuri: th, mime: 'image/jpeg', name: 'thumbnail.jpg' });
        vid.src = contentUrl(content, false);
        fig.appendChild(vid);
        fig.appendChild(fullViewTools(fig, vid, opts.win));
        // the video record's own subtitles[] and its folder's <stem>.<lang>.vtt first, then the bookmark's
        var fromRec = subtitleSources({ path: rp }, content, rec);
        bmSubtitles(bm, dir).then(function (extra) {
          if (!vid.isConnected || vid.querySelector('track')) return;
          var seen = {}; fromRec.forEach(function (s) { seen[s.lang] = true; });
          addSubtitles(vid, fromRec.concat(extra.filter(function (s) { if (seen[s.lang]) return false; seen[s.lang] = true; return true; })));
        });
      } else if (kind === 'audio' && content.open) {
        var au = el('audio'); au.controls = true; au.preload = 'metadata'; au.src = contentUrl(content, false); fig.appendChild(au);
      } else if (kind === 'image' && content.open) {
        var img = el('img'); img.alt = str(bm.label) || baseName(rp); img.loading = 'lazy'; img.src = contentUrl(content, false); fig.appendChild(img);
      } else fig.appendChild(el('p', 'faint bm-none', 'the kept ' + kind + ' cannot be shown here — ' + baseName(rp)));
    });
    return fig;
  }
  // the panel's bookmark section: title, kind, the hero (small), a paragraph, `needs`, and Open
  function bookmarkPanel(e, bm, recPath) {
    var what = obj(bm.what), how = obj(bm.how), where = obj(bm.where), dir = parentOf(recPath);
    var s = el('section', 'panel-section bm-panel');
    s.appendChild(el('div', 'eyebrow', 'bookmark'));
    s.appendChild(el('div', 'bm-title', str(what.title) || str(bm.label) || baseName(dir || recPath)));
    var meta = el('div', 'bm-meta');
    if (str(what.kind)) meta.appendChild(el('span', 'chip', what.kind));
    if (str(where.platform)) meta.appendChild(el('span', 'chip', where.platform));
    if (what.duration_s != null && fmtDuration(what.duration_s)) meta.appendChild(el('span', 'mono faint', fmtDuration(what.duration_s)));
    if (obj(bm.licence).non_distributable === true) meta.appendChild(el('span', 'chip danger', 'not to distribute'));
    s.appendChild(meta);
    s.appendChild(bmHero(bm, dir, { small: true, win: 'context' }));
    var para = str(what.summary) || str(bm.description);
    if (para) s.appendChild(bmText(para, 'panel-desc'));
    if (arr(how.needs).length) { var nd = el('div', 'bm-needs'); nd.appendChild(el('span', 'mono faint', 'needs ')); nd.appendChild(bmBadges(how.needs)); s.appendChild(nd); }
    var open = el('button', 'bm-open', 'Open bookmark'); open.type = 'button';
    open.addEventListener('click', function () { openBookmark(e, bm, recPath); });
    s.appendChild(open);
    return s;
  }
  function bmSection(title, nodes) {
    nodes = nodes.filter(Boolean);
    if (!nodes.length) return null;
    var s = el('section', 'bm-section'); s.appendChild(el('h3', 'bm-h', title));
    nodes.forEach(function (n) { s.appendChild(n); });
    return s;
  }
  // a key/value row, or nothing when there is no value
  function bmKv(k, v) {
    if (v == null || v === '' || (Array.isArray(v) && !v.length)) return null;
    if (typeof v === 'object' && v.nodeType) return kv(k, null, { node: v });
    return kv(k, typeof v === 'object' ? v : (str(v) || fmtVal(v)));
  }
  function bmPerson(p) {
    p = obj(p); var box = el('span', 'bm-person');
    box.appendChild(el('span', '', str(p.name) || str(p.display_name) || str(p.identity) || '(unnamed)'));
    if (str(p.role)) box.appendChild(el('span', 'chip', p.role));
    if (str(p.url)) box.appendChild(el('span', 'mono faint bm-small', ' ' + p.url));
    if (str(p.as_named_by)) box.appendChild(el('span', 'faint bm-small', ' as named by ' + p.as_named_by));
    return box;
  }
  function bmLangs(list) { return arr(list).filter(function (l) { return str(l); }).map(function (l) { return langLabel(l) + ' (' + l + ')'; }).join(', '); }
  // the kept NFT metadata JSON, read from its record's sealed source (never from the network): name, description,
  // the attributes as a table, and the raw JSON under a disclosure
  function bmNftMeta(box, rp, label) {
    var wait = el('p', 'faint mono'); wait.appendChild(window.busy.node('reading the kept metadata …')); box.appendChild(wait);
    (rp ? loadRecord(rp) : Promise.resolve({ rec: null })).then(function (r) {
      var c = r && r.rec ? contentOf(r.rec) : null;
      if (!c) { wait.remove(); box.appendChild(bmMissing(rp || label, r && r.error)); return null; }
      return fetch(contentUrl(c, false)).then(function (res) { if (!res.ok) throw new Error('HTTP ' + res.status); return res.text(); }).then(function (t) {
        wait.remove();
        var j; try { j = JSON.parse(t); } catch (x) { box.appendChild(el('p', 'warn', 'the kept metadata is not JSON')); return; }
        var o = obj(j);
        if (str(o.name)) box.appendChild(kv('name', str(o.name)));
        if (str(o.description)) box.appendChild(kv('description', str(o.description)));
        var attrs = arr(o.attributes).filter(function (a) { return a && typeof a === 'object'; });
        if (attrs.length) {
          var tbl = el('table', 'bm-table'), hd = el('tr'), th = el('thead'), tb = el('tbody');
          hd.appendChild(el('th', '', 'trait')); hd.appendChild(el('th', '', 'value')); th.appendChild(hd); tbl.appendChild(th);
          attrs.forEach(function (a) { var tr = el('tr'); tr.appendChild(el('td', '', str(a.trait_type) || '—')); tr.appendChild(el('td', 'mono', a.value == null ? '—' : fmtVal(a.value))); tb.appendChild(tr); });
          tbl.appendChild(tb); box.appendChild(tbl);
        }
        var d = el('details'); d.appendChild(el('summary', '', 'metadata JSON'));
        d.appendChild(el('pre', 'mono json', JSON.stringify(j, null, 2))); box.appendChild(d);
      }).catch(function (er) { wait.remove(); box.appendChild(bmMissing(rp, er && er.message)); });
    });
  }
  // the NFT the bookmark keeps: the token's coordinates, the kept metadata, and each referenced file with whether its
  // bytes were verified against the CID. (Metarium's live read is a later PR: this shows the kept data.)
  function bmNft(bm, dir) {
    var n = obj(obj(bm.where).nft); if (!Object.keys(n).length) return null;
    var nodes = [];
    ['chain', 'chain_id', 'standard', 'contract', 'token_id', 'metadata_uri', 'metadata_path', 'observed_at_block'].forEach(function (k) {
      if (n[k] == null || n[k] === '') return;
      var text = str(n[k]) || fmtVal(n[k]);
      nodes.push(kv(k.replace(/_/g, ' '), null, { node: el('span', k === 'chain' || k === 'standard' ? '' : 'mono', text) }));
    });
    var mc = arr(bm.content).filter(function (c) { return c && c.role === 'nft_metadata'; })[0]
          || (str(n.metadata_path) ? { path: n.metadata_path } : null);
    var metaBox = el('div', 'bm-nft-meta'); nodes.push(metaBox);
    if (!mc) metaBox.appendChild(el('p', 'faint', 'no metadata kept'));
    else bmNftMeta(metaBox, bmRecordPath(dir, mc), str(mc.record) || str(mc.path));
    var media = arr(n.media).filter(function (m) { return m && typeof m === 'object'; });
    if (media.length) {
      nodes.push(el('div', 'eyebrow', 'media · ' + media.length));
      nodes.push(bmList(media.map(function (m) {
        var row = el('span', 'bm-nft-media');
        row.appendChild(el('span', 'chip', str(m.field) || 'media'));
        row.appendChild(el('span', 'chip ' + (m.verified === true ? 'ok' : 'warn'), m.verified === true ? 'verified' : m.verified === false ? 'NOT verified' : 'unverified'));
        row.appendChild(el('span', 'mono bm-small', ' ' + (str(m.path) || str(m.uri))));
        if (str(m.cid)) { var cid = el('span', 'mono faint bm-small', ' ' + shortHash(m.cid)); cid.title = m.cid; row.appendChild(cid); }
        return row;
      })));
    }
    return bmSection('NFT', nodes);
  }
  // take the browser to a content file's record: its folder, then the tile (or the panel straight, when the
  // listing does not show it)
  function bmReveal(path) {
    if (!path) return;
    var dir = parentOf(path) || '/';
    go(dir === '/' ? '/' : dir + '/').then(function () { if (!selectPath(path)) showContext({ path: path, is_folder: false }); });
  }
  function bmFiles(bm, dir) {
    var cs = arr(bm.content).filter(function (c) { return c && typeof c === 'object'; });
    if (!cs.length) return null;
    var tbl = el('table', 'bm-table bm-files'), hd = el('tr'), th = el('thead'), tb = el('tbody');
    ['role', 'name', 'size', 'lang', 'label'].forEach(function (h) { hd.appendChild(el('th', '', h)); });
    th.appendChild(hd); tbl.appendChild(th);
    cs.forEach(function (c) {
      var rp = bmRecordPath(dir, c), tr = el('tr', rp ? 'bm-row' : 'bm-row missing');
      tr.appendChild(el('td', '', str(c.role)));
      var nm = el('td', 'mono', baseName(str(c.path) || str(c.record) || '—')); nm.title = rp || ''; tr.appendChild(nm);
      tr.appendChild(el('td', 'mono', c.size != null ? fmtSize(c.size) : ''));
      tr.appendChild(el('td', 'mono', str(c.lang)));
      tr.appendChild(el('td', '', str(c.label)));
      if (rp) {
        tr.tabIndex = 0; tr.title = 'show ' + rp + ' in the browser';
        tr.addEventListener('click', function () { bmReveal(rp); });
        tr.addEventListener('keydown', function (ev) { if (ev.key === 'Enter') bmReveal(rp); });
        // a linked record that is not there says so in its own row
        loadRecord(rp).then(function (r) { if (!r || !r.rec) { tr.classList.add('missing'); nm.textContent = ''; nm.appendChild(bmMissing(rp, r && r.error)); } });
      } else { nm.textContent = ''; nm.appendChild(bmMissing(str(c.record) || str(c.path))); }
      tb.appendChild(tr);
    });
    tbl.appendChild(tb);
    var wrap = el('div', 'bm-scroll'); wrap.appendChild(tbl);
    return bmSection('Files · ' + cs.length, [wrap]);
  }
  function bmBookmarkedBy(b) {
    b = obj(b); if (!Object.keys(b).length) return null;
    var box = el('span', 'bm-person');
    box.appendChild(el('span', '', str(b.display_name) || str(b.identity) || '—'));
    if (str(b.identity)) box.appendChild(el('span', 'mono faint bm-small', ' ' + b.identity));
    if (str(b.address)) { var a = el('span', 'mono faint bm-small', ' ' + shortHash(b.address)); a.title = b.address; box.appendChild(a); }
    return kv('bookmarked by', null, { node: box });
  }
  function bmEncounter(enc) {
    enc = obj(enc); if (!Object.keys(enc).length) return null;
    var box = el('span', 'bm-person');
    if (enc.block_number != null) box.appendChild(el('span', 'mono', 'block ' + fmtVal(enc.block_number)));
    if (str(enc.block_hash)) { var h = el('span', 'mono faint bm-small', ' ' + shortHash(enc.block_hash)); h.title = enc.block_hash; box.appendChild(h); }
    if (str(enc.observed_at)) box.appendChild(el('span', 'faint bm-small', ' observed ' + enc.observed_at));
    return kv('encounter', null, { node: box });
  }
  // where a citing work lives: an http(s) URL links out (bmExternal); a lookup path inside this book (`/…`, or
  // `/<book>/…`) is an in-room link that selects it in the browser; anything else (a path in some other repository,
  // say) stays text
  function bmWhere(where) {
    if (/^https?:\/\//i.test(where)) { var x = bmExternal(where); x.classList.add('bm-small'); return x; }
    var p = where.charAt(0) === '/' ? bmPath('/', where) : null;
    if (!p || p === '/') return el('span', 'mono faint bm-small', where);
    var a = el('a', 'hash bm-small', where); a.href = '#'; a.title = 'show ' + p + ' in the browser';
    a.addEventListener('click', function (ev) { ev.preventDefault(); bmReveal(p); });
    return a;
  }
  // the one link out of the room, and only for http(s); anything else is shown as text
  function bmExternal(url) {
    if (!/^https?:\/\//i.test(url)) return el('span', 'mono', url);
    var a = el('a', 'hash bm-ext', url); a.href = url; a.target = '_blank'; a.rel = 'noopener noreferrer';
    return a;
  }
  // "Send for review": ONLY for a bookmark that still owes `review`. The room sends the video and its
  // subtitles (never another file) to the tenant concierge's hands, signed with this operator's own identity; the
  // jobs sent from this bookmark are listed with their state, and an approved one is accepted back — STAGED into this
  // book (the new .vtt files, the video record, this bookmark), never pushed.
  function bmReview(bm, recPath) {
    var how = obj(bm.how);
    var sent = arr(how.needs).indexOf('review') >= 0;
    var s = el('section', 'bm-section bm-review'); s.appendChild(el('h3', 'bm-h', 'Review'));
    var resBase = '/api/archives/' + encodeURIComponent(A) + '/residents';
    var status = el('p', 'bm-text mono faint', '');
    var jobs = el('div', 'bm-list bm-jobs');
    function field(label, name, placeholder, area) {
      var row = el('label', 'kv bm-field'); row.appendChild(el('span', 'k', label));
      var input = el(area ? 'textarea' : 'input'); input.name = name; input.placeholder = placeholder || '';
      row.appendChild(input); return { row: row, input: input };
    }
    var hands = field('concierge hands', 'url', 'https://…');
    var who = field('residents', 'assignees', 'res-…, res-…');
    var rev = field('reviewers', 'reviewers', 'res-…');
    var ins = field('instructions', 'instructions', 'what to look for; [unclear] first', true);
    var due = field('due', 'due', 'YYYY-MM-DD');
    function showJobs() {
      api(resBase + '/jobs').then(function (r) {
        while (jobs.firstChild) jobs.removeChild(jobs.firstChild);
        if (!r.ok) { jobs.appendChild(el('span', 'warn', str(r.j.error) || 'the jobs could not be read')); return; }
        arr(r.j.jobs).filter(function (j) { return j && j.bookmark === recPath; }).forEach(function (j) {
          var row = el('div', 'bm-job');
          row.appendChild(el('span', 'mono', str(j.job_id) || '(not sent)'));
          row.appendChild(el('span', 'chip', str(j.status) || 'unknown'));
          if (j.copy) row.appendChild(el('span', /stuck/.test(String(j.copy)) ? 'warn' : 'faint', j.copy === 'copy stuck: retrying' ? j.copy + ' (the concierge keeps trying; nothing to do here)' : 'copy ' + j.copy));
          if (j.error) row.appendChild(el('span', 'warn', str(j.error)));
          if (j.approved && j.status === 'approved') {
            var b = el('button', 'btn', 'Accept');
            b.title = 'Stage the reviewed subtitles, the video record and this bookmark into this book (not pushed)';
            b.addEventListener('click', function () {
              b.disabled = true; status.textContent = 'accepting ' + j.job_id + ' …';
              api(resBase + '/jobs/' + encodeURIComponent(j.job_id) + '/accept', { method: 'POST' }).then(function (a) {
                b.disabled = false;
                status.textContent = a.ok ? 'staged ' + arr(a.j.staged).length + ' rows, not pushed — review and push them from the staging sheet'
                                          : (str(a.j.error) || 'the accept failed');
                if (a.ok) showJobs();
              });
            });
            row.appendChild(b);
          }
          jobs.appendChild(row);
        });
      });
    }
    var send = el('div', 'bm-review-send');
    // the copy uploads in the ROOM SERVER's background, one signed chunk per request; the page only watches it, and
    // a stopped upload is resumed where the concierge says it stands (nothing is sent twice)
    function watchUpload(jid) {
      api(resBase + '/uploads/' + encodeURIComponent(jid)).then(function (p) {
        if (!p.ok) { status.textContent = str(p.j.error) || 'the upload cannot be read'; return; }
        var sent = 0, size = 0;
        Object.keys(obj(p.j.files)).forEach(function (k) { sent += Number(p.j.files[k].sent) || 0; size += Number(p.j.files[k].size) || 0; });
        status.textContent = 'job ' + jid + ' · copy ' + str(p.j.state) + ' · ' + fmtSize(sent) + ' of ' + fmtSize(size);
        if (p.j.state === 'uploading') { setTimeout(function () { watchUpload(jid); }, 2000); return; }
        if (p.j.state === 'error') {
          status.textContent += ' · stopped: ' + str(p.j.error);
          var again = el('button', 'btn', 'Resume');
          again.addEventListener('click', function () {
            again.disabled = true;
            api(resBase + '/uploads/' + encodeURIComponent(jid) + '/resume', { method: 'POST' }).then(function (q) {
              if (again.parentNode) again.parentNode.removeChild(again);
              if (q.ok) watchUpload(q.j.job_id || jid); else status.textContent = str(q.j.error) || 'the resume failed';
            });
          });
          status.appendChild(again);
        }
        showJobs();
      });
    }
    api(resBase + '/hands').then(function (r) {
      if (r.ok && r.j.url) hands.input.value = r.j.url;
      if (!r.ok || r.j.available === false) {           // the vendored archivist predates R4: no Send, no Accept
        send.hidden = true; jobs.hidden = true;
        status.textContent = 'Review is not available in this room yet (its archivist is too old).';
      } else showJobs();
    });
    if (sent) {
      [hands, who, rev, ins, due].forEach(function (f) { send.appendChild(f.row); });
      var go = el('button', 'btn', 'Send for review');
      go.title = 'Sends ONLY the video and its subtitle files, chunk by chunk, each signed with your identity';
      go.addEventListener('click', function () {
        go.disabled = true; status.textContent = 'sending …';
        var url = hands.input.value.trim();
        post(resBase + '/hands', { url: url }).then(function (h) {
          if (!h.ok) { go.disabled = false; status.textContent = str(h.j.error) || 'the hands URL was refused'; return; }
          post(base + '/residents/send', { path: recPath, assignees: who.input.value, reviewers: rev.input.value,
                                           instructions: ins.input.value, due: due.input.value }).then(function (r) {
            go.disabled = false;
            if (!r.ok) { status.textContent = str(r.j.error) || 'the send failed'; return; }
            status.textContent = 'job ' + r.j.job_id + ' · ' + r.j.status + ' · sending: ' +
              arr(r.j.sent).map(function (f) { return f.name; }).join(', ');
            watchUpload(r.j.job_id);
            showJobs();
          });
        });
      });
      send.appendChild(go);
      s.appendChild(send);
    }
    s.appendChild(status);
    s.appendChild(jobs);
    return s;
  }
  function bookmarkPage(bm, recPath) {
    var dir = parentOf(recPath), page = el('article', 'bm-page');
    var what = obj(bm.what), why = obj(bm.why), who = obj(bm.who), how = obj(bm.how), when = obj(bm.when),
        where = obj(bm.where), lic = obj(bm.licence), loc = obj(bm.primary_location);
    page.appendChild(bmHero(bm, dir, { win: 'viewer' }));
    var head = el('header', 'bm-head');
    head.appendChild(el('h2', 'bm-title', str(what.title) || str(bm.label) || baseName(dir || recPath)));
    var meta = el('div', 'bm-meta');
    if (str(what.kind)) meta.appendChild(el('span', 'chip', what.kind));
    if (str(where.platform)) meta.appendChild(el('span', 'chip', where.platform));
    if (arr(how.needs).length) { meta.appendChild(el('span', 'mono faint', 'needs')); meta.appendChild(bmBadges(how.needs)); }
    head.appendChild(meta);
    page.appendChild(head);
    if (lic.non_distributable === true) page.appendChild(el('p', 'bm-warn', 'Not to be distributed: kept for reference only (' + (str(lic.tier) || 'no tier') + '). Do not publish or pass on its files.'));
    var cited = arr(why.cited_by).filter(function (c) { return c && typeof c === 'object'; });
    var sections = [
      bmSection('What', [
        bmKv('kind', what.kind), bmKv('title', what.title),
        str(what.summary) ? bmText(what.summary) : null,
        bmKv('languages', bmLangs(what.languages)),
        bmKv('duration', what.duration_s != null ? fmtDuration(what.duration_s) : null),
        arr(what.subjects).length ? kv('subjects', null, { node: bmBadges(what.subjects, 'role') }) : null]),
      bmSection('Why', [
        str(why.reason) ? bmText(why.reason) : null,
        cited.length ? el('div', 'eyebrow', 'cited by · ' + cited.length) : null,
        cited.length ? bmList(cited.map(function (c) {
          var row = el('span', 'bm-cite');
          row.appendChild(el('span', '', str(c.what) || '(untitled)'));
          if (str(c.where)) row.appendChild(bmWhere(c.where));
          if (str(c.at)) row.appendChild(el('span', 'chip', 'at ' + c.at));
          return row;
        })) : null]),
      bmSection('Who', [
        bmBookmarkedBy(who.bookmarked_by),
        arr(who.prepared_with).length ? kv('prepared with', null, { node: bmList(arr(who.prepared_with).map(function (p) {
          p = obj(p); var r = el('span'); r.appendChild(el('span', 'mono', str(p.name) || '—'));
          if (str(p.did)) r.appendChild(el('span', 'faint', ' — ' + p.did));
          return r;
        })) }) : null,
        arr(who.creators).length ? kv('creators', null, { node: bmList(arr(who.creators).map(bmPerson)) }) : null,
        arr(who.featured).length ? kv('featured', null, { node: bmList(arr(who.featured).map(bmPerson)) }) : null]),
      bmSection('How', [
        bmKv('obtained', how.obtained),
        arr(how.changes).length ? kv('changes', null, { node: bmList(arr(how.changes).map(str).filter(Boolean)) }) : null,
        arr(how.caveats).length ? kv('caveats', null, { node: (function () { var l = bmList(arr(how.caveats).map(str).filter(Boolean)); l.classList.add('warn'); return l; })() }) : null,
        arr(how.needs).length ? kv('needs', null, { node: bmBadges(how.needs) }) : null]),
      bmReview(bm, recPath),
      bmSection('When', [
        bmKv('published', when.published), bmKv('created', when.created),
        bmKv('bookmarked at', str(when.bookmarked_at) ? fmtTime(when.bookmarked_at) + '  (' + when.bookmarked_at + ')' : null),
        str(when.notes) ? bmText(when.notes) : null,
        bmEncounter(bm.encounter)]),
      bmSection('Where', [
        str(where.url) ? kv('url', null, { node: bmExternal(where.url) }) : null,
        bmKv('platform', where.platform), bmKv('platform id', where.platform_content_id),
        str(where.author_url) ? kv('author url', null, { node: el('span', 'mono', where.author_url) }) : null,
        arr(where.archived_copies).length ? kv('archived copies', null, { node: bmList(arr(where.archived_copies).map(function (u) { return el('span', 'mono', str(u)); })) }) : null,
        Object.keys(obj(where.platform_metadata)).length ? kv('platform metadata', where.platform_metadata) : null,
        str(loc.path) ? kv('kept at', null, { node: el('span', 'mono', (str(obj(loc.channel).name) ? obj(loc.channel).name + ' · ' : '') + loc.path) }) : null]),
      bmSection('Licence', [
        bmKv('tier', lic.tier), bmKv('source licence', lic.source_licence),
        lic.non_distributable === true ? kv('distribution', null, { node: el('span', 'warn', 'non-distributable — personal reference only') }) : null,
        bmKv('policy source', lic.policy_source),
        str(lic.notes) ? bmText(lic.notes) : null]),
      bmNft(bm, dir),
      bmFiles(bm, dir)
    ];
    var grid = el('div', 'bm-sections');
    sections.forEach(function (s) { if (s) grid.appendChild(s); });
    page.appendChild(grid);
    var raw = el('details', 'bm-raw'); raw.appendChild(el('summary', '', 'bookmark record JSON'));
    var j = window.chainText.jsonNode(bm); j.style.maxHeight = '420px'; raw.appendChild(j);
    page.appendChild(raw);
    return page;
  }
  // the full bookmark page, in the viewer window: it closes, minimises and resizes like the viewer, and closing it
  // runs closeViewer, which stops the hero's media
  function openBookmark(e, bm, recPath) {
    var body = $('viewer-body'); stopMedia(body); body.textContent = '';
    pauseMedia($('panel-body'));   // one thing plays at a time
    body.classList.add('bm-mode');
    var what = obj(bm.what);
    $('viewer-name').textContent = (str(what.title) || str(bm.label) || baseName(recPath)) + '  ·  bookmark';
    $('viewer-name').title = recPath;
    $('viewer-download').hidden = true;
    W.open('viewer');
    body.appendChild(bookmarkPage(bm, recPath));
    body.scrollTop = 0;
    log('Opened bookmark ' + recPath);
  }

  // ------------------------------------------------------------------ store (push) + abort
  // ------------------------------------------------------------------ the commit sheet
  // Storing is the one irreversible act in the room: the batch is sealed, signed with the operator's own
  // key and anchored on chain, and an anchored commit can only be superseded, never removed. So the act
  // is a formal sheet — what will be stored, on what base, in whose name, the message that travels with
  // it, and an explicit acknowledgement — rather than a button beside a text box.
  var commitOpen = false;
  function ackState() {
    var chain = session.chain || {};
    // the acknowledgement is about THESE facts, so Sign waits for them: signing while the sheet says
    // "reading…" would have the operator confirm a statement the page could not yet make
    var factsKnown = !!(chain.identity || chain.rpc_head) && !!session.head;
    var ok = $('commit-msg').value.trim().length > 0 && $('commit-ack').checked
             && pending.rows.length > 0 && factsKnown;
    $('commit-go').disabled = !ok;
  }
  function commitRow(row, details) {
    var tr = el('tr');
    var chip = el('span', 'chip ' + (row.kind === 'delete' ? 'danger' : row.change === 'modified' ? 'warn' : 'pending'),
                  row.kind === 'delete' ? 'removed' : (row.change || 'added'));
    var td1 = el('td'); td1.appendChild(chip); tr.appendChild(td1);
    var td2 = el('td', 'mono', row.path); td2.title = row.path; tr.appendChild(td2);
    var td3 = el('td'); td3.appendChild(el('span', 'chip', typeLabel({ path: row.path, ytype: row.ytype, staged: true }))); tr.appendChild(td3);
    tr.appendChild(el('td', 'mono', row.size != null ? fmtSize(row.size) : ''));
    tr.appendChild(el('td', 'mono', row.recorded_at ? fmtTime(row.recorded_at) : ''));
    var out = [tr];
    if (details && (row.record || row.kuri)) {
      var tr2 = el('tr', 'sheet-detail'), td = el('td'); td.colSpan = 5;
      if (row.kuri) { var k = el('div', 'mono faint'); k.appendChild(document.createTextNode('content ')); k.appendChild(window.chainText.kuri(row.kuri)); td.appendChild(k); }
      if (row.record) { var pre = window.chainText.jsonNode(row.record); pre.style.maxHeight = '220px'; td.appendChild(pre); }
      tr2.appendChild(td); out.push(tr2);
    }
    return out;
  }
  function renderCommitSheet() {
    var facts = $('commit-facts'); facts.textContent = '';
    var chain = session.chain || {}, id = chain.identity || {}, rpc = chain.rpc_head || {};
    // the identity + chain facts come from /api/chain, a live RPC read and plausibly the slowest call on
    // the page. Until it answers, the sheet cannot truthfully say who signs or where this anchors — and
    // this is the dialog for an irreversible act, so it says "reading…" and Sign stays disabled rather
    // than printing "your key (address unavailable)" over an archive name standing in for the chain.
    var known = !!(chain.identity || chain.rpc_head);
    var book = session.book || {}, chan = book.channel_id != null ? book.channel_id : book.channel;
    var chainName = rpc.chain || A;
    var total = pending.rows.reduce(function (n, r) { return n + (r.size || 0); }, 0);
    facts.appendChild(field('Archive', A));
    facts.appendChild(field('Book', B, { copy: B }));
    if (chan != null) facts.appendChild(field('Channel', null, { node: window.chainText.channel(chan, String(chan)) }));
    facts.appendChild(field('Signed by', null, { node: id.address ? window.chainText.address(id.address) : known ? document.createTextNode(id.error ? 'unavailable — ' + id.error : 'unavailable — no identity is bound for ' + A) : window.busy.node('reading…'), copy: id.address || undefined }));
    var headErr = session.head && session.head.error;
    var baseRoot = (session.head && (session.head.root_kuri || session.head.root)) || pending.clone_base || null;
    // ABSENT IS UNKNOWN, never "first commit": books.head degrades to {error} with no root on a 421 or a
    // transport failure, and a book with a full anchored history would have been described as having none
    facts.appendChild(field('Base root', null, {
      node: baseRoot ? window.chainText.kuri(baseRoot)
                     : headErr ? document.createTextNode('unknown — the index did not answer')
                       : session.head ? document.createTextNode('— (first commit)') : window.busy.node('reading…'),
      copy: baseRoot || undefined }));
    facts.appendChild(field('Changes', pending.rows.length + ' object' + (pending.rows.length === 1 ? '' : 's') + ' · ' + fmtSize(total) + ' (' + total + ' bytes)'));
    // graph coverage (E3): "35 items, 112 edges, 0 items with none"; Sign asks twice when it is not 0
    // (also when only exempt records wait on a target: "push that first" must show even with 0 items)
    if (pending.coverage && (pending.coverage.items || (pending.coverage.waiting_targets || []).length)) facts.appendChild(field('Graph', pending.coverage.line));
    $('commit-statement').textContent = 'Storing seals ' + (pending.rows.length === 1 ? 'this object' : 'these ' + pending.rows.length + ' objects') +
      ' into book ' + B.slice(0, 8) + '…, signs the commit with your key, and anchors the new root on ' + chainName +
      (chan != null ? ', channel ' + chan : '') + '. An anchored commit is permanent: a later commit can supersede it; nothing removes it.';
    $('commit-count').textContent = '· ' + pending.rows.length;
    $('commit-unknown').hidden = known && !!session.head;
    var tb = $('commit-rows'); tb.textContent = '';
    var details = $('commit-details').checked;
    pending.rows.forEach(function (row) { commitRow(row, details).forEach(function (tr) { tb.appendChild(tr); }); });
    ackState();
  }
  function openCommit() {
    var err = $('commit-error'); err.hidden = true; err.textContent = '';
    if (!pending.rows.length) { log('Nothing pending to store.'); W.open('pending'); return; }
    $('commit-stage').hidden = false; $('commit-receipt').hidden = true; $('commit-progress').hidden = true;
    $('commit-ack').checked = false;
    if (!$('commit-msg').value && pending.message) $('commit-msg').value = pending.message;
    renderCommitSheet();
    commitOpen = true; $('commit-dialog').showModal(); $('commit-msg').focus();
    // re-read the facts for THIS act rather than trusting a cached poll, and repaint when they land
    sessionInfo().then(function () { if (commitOpen) renderCommitSheet(); });
  }
  function closeCommit() { commitOpen = false; $('commit-dialog').close(); }
  function submitCommit(ev) {
    ev.preventDefault();
    var err = $('commit-error'); err.hidden = true; err.textContent = '';
    var msg = $('commit-msg').value.trim();
    if (!msg) { err.hidden = false; err.textContent = 'Write the commit message — it is saved with the commit.'; $('commit-msg').focus(); return; }
    if (!$('commit-ack').checked) { err.hidden = false; err.textContent = 'Tick the acknowledgement to store.'; return; }
    var go = $('commit-go'), prog = $('commit-progress');
    // Cancel is disabled by the same act but for a different reason — it is a guard, not a loader: a
    // push cannot be taken back halfway, so the sheet cannot be dismissed while it is in flight.
    $('commit-cancel').disabled = true;
    prog.hidden = false; prog.textContent = '';
    prog.appendChild(window.busy.node('Sealing ' + pending.rows.length + ' object(s), signing with your key, anchoring on chain…'));
    log('Storing ' + pending.rows.length + ' change(s) — signing with your key…');
    // the acknowledgement is about the rows the sheet DISPLAYED, so tell the server what those were: a
    // second tab (or a refresh after an upload) can move the pending log under an open sheet, and
    // without this the push stores whatever the log holds under "I have reviewed these changes".
    send(null);
    function send(unlinked) {
    var body = { message: msg, expect_paths: pending.rows.map(function (r) { return r.path; }).join('\n') };
    if (unlinked) body.confirm_unlinked = unlinked.join('\n');
    window.busy.wrap(go, post(base + '/approve', body),
                     { label: 'Signing and anchoring…' }).then(function (r) {
      // off() has already handed Sign back in the state it was clicked in — enabled — so the refusal
      // paths below only have to say what happened.
      $('commit-cancel').disabled = false; prog.hidden = true; prog.textContent = '';
      // THE SOFT GATE (E3, staging.approve): items with no edges are pushed only on a second confirmation
      // naming them, for this batch only; the room records it with the push
      if (!r.ok && r.j.needs === 'confirm_unlinked' && !unlinked) {
        var names = (r.j.unlinked || []).slice(0, 20).map(function (p) { return '  ' + p; }).join('\n');
        if (window.confirm(((r.j.coverage && r.j.coverage.line) || '') + '\n\nThese items have no edges:\n' + names +
                      ((r.j.unlinked || []).length > 20 ? '\n  …' : '') + '\n\nThe graph review round links each item ' +
                      'before a push. Store them as they are? (A second confirmation, for this batch only.)')) {
          $('commit-cancel').disabled = true; prog.hidden = false;
          prog.appendChild(window.busy.node('Signing with your key, anchoring on chain…'));
          return send(r.j.unlinked);
        }
      }
      if (!r.ok) { err.hidden = false; err.textContent = r.j.error || ('store failed: ' + r.status); log('Store failed: ' + err.textContent, 'danger'); return; }
      if (r.j.kind !== 'fast_forward') {
        err.hidden = false;
        err.textContent = 'The push did not land (' + r.j.kind + ')' + (r.j.conflicts && r.j.conflicts.length ? ': ' + r.j.conflicts.join('; ') : '') + '. Nothing was anchored; your changes are still pending.';
        log('Store did not land: ' + err.textContent, 'danger'); return;
      }
      renderReceipt(r.j, msg);
    });
    }
  }
  function pane_note(node) { $('receipt-facts').parentNode.insertBefore(node, $('receipt-facts').nextSibling); }
  function renderReceipt(out, msg) {
    var c = out.commit || {};
    window.dispatchEvent(new Event('rr-landed'));        // it was paid for: the bar reads the balance
    log('Stored ✓ commit seq ' + c.seq + ' · ' + shortHash(out.commit_kuri) + ' · new root ' + shortHash(out.origin_root), 'ok');
    var cj = window.chainText.jsonNode(out.commit || out); cj.id = 'commit-json'; $('commit-json').replaceWith(cj);
    var facts = $('receipt-facts'); facts.textContent = '';
    facts.appendChild(field('Commit', 'seq ' + (c.seq != null ? c.seq : '—')));
    if (out.commit_kuri) facts.appendChild(field('Commit kuri', null, { node: window.chainText.kuri(out.commit_kuri), copy: out.commit_kuri }));
    if (out.origin_root) facts.appendChild(field('New root', null, { node: window.chainText.kuri(out.origin_root), copy: out.origin_root }));
    if (c.signer) facts.appendChild(field('Signed by', null, { node: window.chainText.address(c.signer), copy: c.signer }));
    if (c.committed_at) facts.appendChild(field('Committed at', fmtTime(c.committed_at)));
    facts.appendChild(field('Message', msg, { cls: 'wrap' }));
    // A push can LAND and still go wrong afterwards, and the receipt is the only place that says so:
    // `state_warning` means the commit anchored but the local staging log was not cleared (stage more on
    // an uncleared log and the same batch is pushed twice), `receipt_error` means the commit yObj could
    // not be read back, which is why seq/documents are empty. Both were dropped, and jsonNode(commit)
    // hid them whenever `commit` existed.
    if (out.state_warning) { var w = el('p', 'note danger mono', out.state_warning); pane_note(w); }
    if (out.receipt_error) pane_note(el('p', 'note danger mono',
      'The commit landed, but its record could not be read back (' + out.receipt_error +
      '), which is why the fields above are empty. The push itself is on chain.'));
    var tb = $('receipt-rows'); tb.textContent = '';
    (c.documents || []).forEach(function (d) {
      var tr = el('tr'); var td1 = el('td'); td1.appendChild(el('span', 'chip ' + (d.change === 'removed' ? 'danger' : 'ok'), d.change || '')); tr.appendChild(td1);
      tr.appendChild(el('td', 'mono', d.path || '')); var td3 = el('td'); if (d.kuri) td3.appendChild(window.chainText.kuri(d.kuri)); tr.appendChild(td3); tb.appendChild(tr);
    });
    $('commit-stage').hidden = true; $('commit-receipt').hidden = false;
    $('commit-msg').value = ''; $('commit-ack').checked = false;
    // new-folder intents are NOT cleared here: a batch can land while other named-but-empty folders are
    // still waiting for their first file. The prune inside go() retires each intent on its own terms.
    refresh(); sessionInfo();
  }
  // NO NATIVE DIALOGS. `confirm()` was the abort's only gate, and in an embedded pane (and some browsers
  // with dialogs suppressed) it returns false without ever showing — the button looked dead. The gate is
  // now the button itself: the first press ARMS it and says what will happen, the second press within a
  // few seconds does it; anything else disarms.
  var abortArmed = null;
  function abort() {
    if (!pending.rows.length && !newFolders().length) { log('Nothing pending to abort.'); return Promise.resolve(); }
    var btn = $('tb-abort');
    if (!abortArmed) {
      abortArmed = setTimeout(function () { abortArmed = null; btn.textContent = 'Abort session'; btn.classList.remove('danger'); }, 8000);
      btn.textContent = 'Confirm abort (' + pending.rows.length + ' change(s))'; btn.classList.add('danger');
      log('Press "Confirm abort" to unstage every pending change and forget every new folder — nothing already stored is touched.', 'warn');
      return Promise.resolve();
    }
    clearTimeout(abortArmed); abortArmed = null; btn.textContent = 'Abort session'; btn.classList.remove('danger');
    var paths = pending.rows.map(function (r) { return r.path; }), failed = 0;
    return paths.reduce(function (pr, p) {
      return pr.then(function () { return unstagePath(p).then(function (ok) { if (!ok) failed++; }); });
    }, Promise.resolve()).then(function () {
      saveNewFolders([]); $('commit-msg').value = '';
      // the message is persisted server-side, so clearing the textarea is not enough: the refresh
      // below re-reads /pending and renderPending would put it straight back. Post the empty
      // message so the discard actually sticks.
      return post(base + '/message', { message: '' });
    }).then(function () {
      var gone = paths.length - failed;
      log('Session aborted — ' + gone + ' pending change(s) discarded', failed ? 'danger' : 'ok');
      if (failed) log(failed + ' change(s) could NOT be unstaged and are still pending', 'danger');
      W.close('context'); refresh();
    });
  }

  // ------------------------------------------------------------------ share this folder (drive links)
  // The archive's drive (mnemdrive) makes a READ or an UPLOAD link into one folder of this book. The ask is
  // signed with the person's own key, so it is a sheet with an acknowledgement, like the commit sheet, and it
  // carries the identity the sheet showed: a link confirmed as one identity is never signed by another.
  // THE LINK IS SHOWN ONCE: it lives in the result field until the sheet closes, and is never logged.
  // The live-links list is a signed read too, so it is fetched when the sheet opens and after a mint or a
  // revoke — never on folder navigation.
  var driveBase = '/api/archives/' + encodeURIComponent(A) + '/drive';
  var shareDrive = null;        // GET …/drive: {url, available, about?, about_error?} (or {error} when unread)
  var shareIdentity = null;     // {id, label}: the active identity when the sheet opened, sent back on mint
  var shareIdentityError = '';
  var shareEditingDrive = false, shareOpen = false, shareAskSeat = null;
  // ONE FILE: the Share sheet also shares a single file (a video, a picture) as a READ link. mnemdrive opens it in
  // its viewer, shown by the file's type (a player for a video). An upload link always opens a folder.
  var shareFile = null;         // the file's path while the sheet shares one file; null: the folder you are in
  function shareFolder() { return shareFile || norm(folder); }
  function shareMode() {
    var r = document.querySelector('#share-form input[name="mode"]:checked');
    return r ? r.value : '';
  }
  function shareDriveProblem(d) {
    if (!d) return null;
    if (d.error) return d.error;
    if (!d.url) return null;
    if (d.about_error) return d.about_error;
    var ab = d.about;
    if (!ab) return 'mnemdrive has not said what it is';
    if (ab.matches === false) return 'this mnemdrive calls itself ' + (ab.named || 'by another name') + ' — set that as the mnemdrive URL';
    if (ab.signed === false) return 'this mnemdrive does not take signed requests yet';
    return null;
  }
  function shareHealthy() { var d = shareDrive || {}; return !!d.url && !shareDriveProblem(d); }
  // THE FILE-TYPE FILTER: offered for an upload link when this mnemdrive lists the categories it can keep
  function shareTypesOffered() {
    var ab = (shareDrive && shareDrive.about) || {};
    return ((shareDrive && shareDrive.file_types) || []).filter(function (t) { return (ab.types || []).indexOf(t.name) >= 0; });
  }
  function renderShareTypes() {
    var list = $('share-type-list'), offered = shareTypesOffered(), upload = shareMode() === 'upload';
    var key = offered.map(function (t) { return t.name; }).join(',');
    if (list.__key !== key) {
      list.__key = key; list.textContent = '';
      offered.forEach(function (t) {
        var lab = el('label', 'share-type'), box = el('input');
        box.type = 'checkbox'; box.value = t.name; box.checked = !!t['default']; box.__default = !!t['default'];
        box.addEventListener('change', shareState);
        lab.appendChild(box); lab.appendChild(el('span', '', ' ' + t.label)); list.appendChild(lab);
      });
    }
    $('share-types').hidden = !(upload && offered.length);
    $('share-types-off').hidden = !(upload && shareHealthy() && !offered.length);
    list.hidden = $('share-types-any').checked;
  }
  function resetShareTypes() {
    $('share-types-some').checked = true; $('share-types-any').checked = false;
    Array.prototype.forEach.call($('share-type-list').querySelectorAll('input'), function (b) { b.checked = b.__default; });
  }
  // null: any file (not an upload link, a drive that cannot filter, or "Any file"); else the checked categories
  function shareTypes() {
    if (shareMode() !== 'upload' || !shareTypesOffered().length || $('share-types-any').checked) return null;
    return Array.prototype.filter.call($('share-type-list').querySelectorAll('input'), function (b) { return b.checked; })
      .map(function (b) { return b.value; });
  }
  function shareTypesWords(types) {
    if (!types || !types.length) return 'any file';
    return types.length === 1 ? types[0] : types.slice(0, -1).join(', ') + ' and ' + types[types.length - 1];
  }
  function shareStatement() {
    var mode = shareMode(), who = $('share-who').value.trim(), days = $('share-ttl').value, f = shareFolder();
    var span = 'A ' + days + '-day ';
    var types = shareTypes();
    var what = shareFile ? span + 'read link to the file ' + f + ' (it opens in mnemdrive\'s viewer)'
             : mode === 'upload' ? span + 'upload link into ' + f + ', taking ' +
                 (types ? (types.length ? shareTypesWords(types) + ' only' : 'nothing yet (choose at least one kind)') : 'any file')
             : mode === 'read' ? span + 'read link to ' + f
             : span + 'link to ' + f + ' (choose read or upload)';
    var me = shareIdentity ? 'names you (' + shareIdentity.label + ')' : 'names you';
    $('share-statement').textContent = what + ' for ' + (who || 'whoever you name') + '. Mnemdrive files the link\'s ' +
      'record in this book, and ' + me + ' as the one who asked.';
  }
  function shareState() {
    renderShareTypes();
    shareStatement();
    var types = shareTypes(), email = $('share-who').value.indexOf('@') >= 0;
    $('share-who-email').hidden = !email;
    var ok = shareHealthy() && !!shareIdentity && shareFolder() !== '/' && !!shareMode() && $('share-not-on-drive').hidden &&
             $('share-who').value.trim().length > 0 && !email && (types === null || types.length > 0) && $('share-ack').checked;
    $('share-go').disabled = !ok;
  }
  // GET …/drive — once at page load (it decides whether Share shows at all), again when the sheet opens
  function loadShareDrive() {
    return api(driveBase).then(function (r) {
      shareDrive = r.ok && r.j && typeof r.j === 'object' ? r.j : { error: (r.j && r.j.error) || ('the mnemdrive setting could not be read: ' + r.status) };
      $('tb-share').hidden = !(r.ok && r.j && r.j.available === true);
      $('tb-share-file').hidden = $('tb-share').hidden;
      return shareDrive;
    });
  }
  function loadShareIdentity() {
    return api('/api/archives/' + encodeURIComponent(A) + '/identities').then(function (r) {
      shareIdentity = null; shareIdentityError = '';
      var active = r.ok && r.j ? r.j.active : null;
      if (!active) {
        shareIdentityError = r.ok ? 'this room acts as no identity on ' + A + ' — choose one first'
                                  : 'could not tell which identity this room acts as: ' + ((r.j && r.j.error) || r.status);
        return;
      }
      var row = (r.j.identities || []).filter(function (x) { return x.identity === active; })[0] || {};
      shareIdentity = { id: active, label: row.label || active };
    });
  }
  function renderShareDrive() {
    var d = shareDrive || {}, note = $('share-drive-note');
    var editing = !d.url || shareEditingDrive;
    $('share-drive-set').hidden = editing;
    $('share-drive-shown').textContent = d.url || '';
    $('share-drive-edit').hidden = !editing;
    if (editing && !$('share-drive-url').value && d.url) $('share-drive-url').value = d.url;
    $('share-body').hidden = !d.url || !$('share-not-on-drive').hidden;
    $('share-links').hidden = !d.url;
    var problem = shareDriveProblem(d);
    note.hidden = !problem; note.textContent = problem || '';
    // not a problem: the URL is one of mnemdrive's names, just not its main one — said, and minting stays allowed
    var prefer = !problem && d.about && d.about.matches && d.about.prefer, pn = $('share-drive-prefer');
    pn.hidden = !prefer;
    pn.textContent = prefer ? "mnemdrive's main address is " + d.about.prefer + ' — set it here when you can' : '';
    var err = $('share-error');
    if (shareIdentityError && d.url) { err.hidden = false; err.textContent = shareIdentityError; }
    shareState();
  }
  function shareReset() {
    var err = $('share-error'); err.hidden = true; err.textContent = '';
    $('share-ask').hidden = true; $('share-ask-seat').textContent = ''; shareAskSeat = null;
    var an = $('share-ask-note'); an.hidden = true; an.textContent = '';
    $('share-result').hidden = true; $('share-result-link').textContent = ''; $('share-result-expiry').textContent = '';
    $('share-links-rows').textContent = ''; $('share-links-empty').hidden = true;
    $('share-held-rows').textContent = ''; $('share-held-empty').hidden = true; $('share-held').hidden = true;
    var he = $('share-held-error'); he.hidden = true; he.textContent = '';
    var le = $('share-links-error'); le.hidden = true; le.textContent = '';
    $('share-ack').checked = false;
    $('share-not-on-drive').hidden = true;
  }
  // `file`: a file's path to share it on its own (read only); anything else (a click event, nothing): the folder
  function openShare(file) {
    shareFile = typeof file === 'string' ? norm(file) : null;
    if (shareFolder() === '/') { log('Open a folder first — a link opens a folder, never the whole book.', 'warn'); return; }
    shareOpen = true; shareEditingDrive = false;
    $('share-folder').textContent = shareFolder();
    $('share-title').textContent = shareFile ? 'Share this file' : 'Share this folder';
    $('share-mode-upload-row').hidden = !!shareFile;
    var rw = $('share-mode-read-words'); rw.textContent = '';
    rw.appendChild(el('strong', '', 'Read'));
    rw.appendChild(document.createTextNode(shareFile ? ' — whoever holds the link can watch, view or download this file'
                                                     : ' — whoever holds the link can list and download this folder'));
    $('share-mode-read').checked = !!shareFile; $('share-mode-upload').checked = false;
    shareReset();
    $('share-drive-url').value = '';
    renderShareDrive();
    $('share-dialog').showModal();
    // the setting (and what the drive says about itself), the acting identity and whether the book is on the
    // drive are read fresh for THIS ask
    window.busy.wrap(null, Promise.all([loadShareDrive(), loadShareIdentity(), loadDriveStatus(true)]),
                     { note: 'share-progress', label: 'reading mnemdrive and your identity…' }).then(function () {
      if (!shareOpen) return;
      showShareNotOnDrive();
      renderShareDrive();
      if (shareDrive && shareDrive.url) {
        loadShareLinks();
        if (!shareFile) { loadHeld(); loadScan(); }       // held files and a scan are a folder's, never one file's
        else $('share-scan').hidden = true;
      }
    });
  }
  function closeShare() {
    shareOpen = false;
    clearTimeout(scanPoll);
    // the link leaves the page with the sheet: it was shown once, and the DOM does not keep it
    $('share-result-link').textContent = ''; $('share-result').hidden = true;
    $('share-result-expiry').textContent = '';
  }
  function shareUses(l) {
    if (l.mode === 'upload') {
      var n = l.files_uploaded;
      return n == null ? '—' : n + ' file' + (n === 1 ? '' : 's') + (l.bytes_uploaded ? ' · ' + fmtSize(l.bytes_uploaded) : '');
    }
    var d = l.downloads;
    return d == null ? '—' : d + ' download' + (d === 1 ? '' : 's');
  }
  // TWO PRESSES, NO NATIVE DIALOG (see abort): the first arms the button and says so, the second acts
  function shareArm(btn, idle, armed) {
    if (btn.__armed) { clearTimeout(btn.__armed); btn.__armed = null; btn.textContent = idle; btn.classList.remove('danger'); return true; }
    btn.__armed = setTimeout(function () { btn.__armed = null; btn.textContent = idle; btn.classList.remove('danger'); }, 8000);
    btn.textContent = armed; btn.classList.add('danger');
    return false;
  }
  function shareLinkRow(l) {
    var tr = el('tr');
    var td1 = el('td'); td1.appendChild(el('span', 'chip' + (l.mode === 'upload' ? ' pending' : ''), l.mode || '?'));
    if (l.mode === 'upload') {
      var takes = el('div', 'faint', 'takes ' + shareTypesWords(l.allow_types));
      takes.title = l.allow_types && l.allow_types.length ? 'mnemdrive checks each file\'s name and contents' : 'no file-type check';
      td1.appendChild(takes);
    }
    tr.appendChild(td1);
    var tdp = el('td', 'mono', l.path || ''); tdp.title = l.path || ''; tr.appendChild(tdp);
    tr.appendChild(el('td', '', l.issued_for || '—'));
    tr.appendChild(el('td', 'mono', l.expires_at ? fmtTime(l.expires_at) : '—'));
    tr.appendChild(el('td', 'mono', shareUses(l)));
    var act = el('td');
    if (l.mine) {
      var b = el('button', '', 'Revoke'); b.type = 'button';
      b.addEventListener('click', function () { revokeShareLink(l, b); });
      act.appendChild(b);
    } else act.appendChild(el('span', 'faint', 'made by someone else'));
    tr.appendChild(act);
    return tr;
  }
  function loadShareLinks() {
    var f = shareFolder();
    return window.busy.wrap(null, api(base + '/drive/links?folder=' + encodeURIComponent(f)),
                            { note: 'share-links-note', label: 'reading the live links…' }).then(function (r) {
      if (!shareOpen || f !== shareFolder()) return;
      var tb = $('share-links-rows'), empty = $('share-links-empty'), le = $('share-links-error');
      tb.textContent = ''; empty.hidden = true; le.hidden = true; le.textContent = '';
      if (!r.ok) {
        le.hidden = false; le.textContent = (r.j && r.j.error) || ('the live links could not be read: ' + r.status);
        log('Live links not read for ' + f + ': ' + le.textContent, 'danger');
        return;
      }
      var rows = (r.j && r.j.links) || [];
      rows.forEach(function (l) { tb.appendChild(shareLinkRow(l)); });
      empty.hidden = rows.length > 0;
    });
  }
  function revokeShareLink(l, btn) {
    if (!shareArm(btn, 'Revoke', 'Press again to revoke')) return;
    window.busy.wrap(btn, post(base + '/drive/links/' + encodeURIComponent(l.jti) + '/revoke', { reason: '' }),
                     { label: 'revoking…' }).then(function (r) {
      if (!r.ok) {
        var err = $('share-error'); err.hidden = false;
        err.textContent = (r.j && r.j.error) || ('the link was not revoked: ' + r.status);
        log('Revoke failed for the ' + (l.mode || '') + ' link for ' + (l.issued_for || '?') + ': ' + err.textContent, 'danger');
        return;
      }
      log('Revoked the ' + (l.mode || '') + ' link for ' + (l.issued_for || '?') + ' — ' + (l.path || ''), 'ok');
      loadShareLinks();
    });
  }
  // ---- held files (mnemdrive security S5b) — what the drive's scan held in this folder, for a writer to decide
  function heldFound(h) {
    var names = (h.findings || []).map(function (f) { return f.name; }).filter(Boolean);
    return (h.verdict || '?') + (names.length ? ' — ' + names.join(', ') : '');
  }
  function heldRow(h) {
    var tr = el('tr');
    var tdp = el('td', 'mono', baseName(h.path || '')); tdp.title = h.path || '';
    if (h.size != null) tdp.appendChild(el('div', 'faint', fmtSize(h.size)));
    tr.appendChild(tdp);
    var tdf = el('td', 'mono danger', heldFound(h));
    tdf.title = 'mnemdrive ' + ((h.engine && h.engine.name) || 'scanner') + (h.engine && h.engine.db_version ? ', signatures ' + h.engine.db_version : '');
    tr.appendChild(tdf);
    tr.appendChild(el('td', 'mono', h.scanned_at ? fmtTime(h.scanned_at) : '—'));
    var act = el('td');
    var rel = h.release || null;
    if (rel && rel.state === 'ingesting') {
      act.appendChild(el('span', 'faint', 'releasing…'));
    } else {
      if (rel && rel.state === 'failed') act.appendChild(el('div', 'note danger', 'last release: ' + (rel.detail || 'failed')));
      var rb = el('button', '', 'Release'); rb.type = 'button';
      rb.title = 'Seal it into the book as it is — not scanned again — signed in your name';
      rb.addEventListener('click', function () { decideHeld(h, 'release', rb); });
      var db = el('button', 'secondary', 'Discard'); db.type = 'button';
      db.title = 'Drop the file; the book keeps the record that it was refused';
      db.addEventListener('click', function () { decideHeld(h, 'discard', db); });
      act.appendChild(rb); act.appendChild(db);
    }
    tr.appendChild(act);
    return tr;
  }
  function loadHeld() {
    var f = shareFolder(), d = shareDrive || {};
    if (!d.held_supported) { $('share-held').hidden = true; return Promise.resolve(); }
    return window.busy.wrap(null, api(base + '/drive/held?folder=' + encodeURIComponent(f)),
                            { note: 'share-held-note', label: 'reading what mnemdrive held…' }).then(function (r) {
      if (!shareOpen || f !== shareFolder()) return;
      var tb = $('share-held-rows'), empty = $('share-held-empty'), he = $('share-held-error');
      tb.textContent = ''; he.hidden = true; he.textContent = '';
      $('share-held').hidden = false;
      if (!r.ok) {
        he.hidden = false; he.textContent = (r.j && r.j.error) || ('the held files could not be read: ' + r.status);
        return;
      }
      var rows = (r.j && r.j.held) || [];
      rows.forEach(function (h) { tb.appendChild(heldRow(h)); });
      empty.hidden = rows.length > 0;
      // nothing held and nothing to say: the section stays out of the way
      if (!rows.length) $('share-held').hidden = true;
    });
  }
  function decideHeld(h, action, btn) {
    if (!shareIdentity) { var e0 = $('share-held-error'); e0.hidden = false; e0.textContent = shareIdentityError || 'no identity to sign with'; return; }
    var idle = action === 'release' ? 'Release' : 'Discard';
    var armed = action === 'release' ? 'Press again: release, signed as ' + shareIdentity.label
                                     : 'Press again: discard, signed as ' + shareIdentity.label;
    if (!shareArm(btn, idle, armed)) return;
    window.busy.wrap(btn, post(base + '/drive/held/decide', { path: h.path, held_object: h.held_object, action: action,
                                                              identity: shareIdentity.id }),
                     { label: action === 'release' ? 'releasing…' : 'discarding…' }).then(function (r) {
      if (!r.ok) {
        var he = $('share-held-error'); he.hidden = false;
        he.textContent = (r.j && r.j.error) || ('nothing was decided: ' + r.status);
        log('Held file ' + (h.path || '') + ' not ' + (action === 'release' ? 'released' : 'discarded') + ': ' + he.textContent, 'danger');
        return;
      }
      var j = r.j || {};
      if (action === 'release' && j.state === 'ingesting') log('Releasing ' + (h.path || '') + ' — mnemdrive is sealing it into the book', 'ok');
      else if (action === 'release' && j.state === 'failed') log('Release of ' + (h.path || '') + ' failed: ' + (j.detail || '?'), 'danger');
      else log((action === 'release' ? 'Released ' : 'Discarded ') + (h.path || ''), 'ok');
      loadHeld();
      if (action === 'release') go(folder);
    });
  }
  // ---- scan this folder again now (mnemdrive security S6) ----
  var scanPoll = null;
  function scanWords(j) {
    if (!j || j.state === 'never') return 'not asked for this folder yet';
    if (j.state === 'ingesting') return 'mnemdrive is scanning this folder…';
    var n = 0, flagged = [], cleared = 0, failed = 0;
    Object.keys(j.books || {}).forEach(function (b) {
      var o = j.books[b] || {}; n += o.scanned || 0; failed += o.failed || 0; cleared += (o.cleared || []).length;
      flagged = flagged.concat(o.flagged || []);
    });
    return 'last scan: ' + n + ' file' + (n === 1 ? '' : 's') + ' checked' +
      (flagged.length ? ' · FLAGGED: ' + flagged.map(baseName).join(', ') : ' · nothing found') +
      (cleared ? ' · ' + cleared + ' cleared' : '') + (failed ? ' · ' + failed + ' could not be scanned' : '');
  }
  function loadScan() {
    var d = shareDrive || {}, f = shareFolder();
    $('share-scan').hidden = !d.scan_supported;
    if (!d.scan_supported) return Promise.resolve();
    return api(base + '/drive/scan?folder=' + encodeURIComponent(f)).then(function (r) {
      if (!shareOpen || f !== shareFolder()) return;
      $('share-scan-note').textContent = r.ok ? scanWords(r.j) : ((r.j && r.j.error) || ('could not ask: ' + r.status));
      clearTimeout(scanPoll);
      if (r.ok && r.j && r.j.state === 'ingesting') scanPoll = setTimeout(loadScan, 3000);
      else if (r.ok && r.j && r.j.state === 'done' && $('share-scan').dataset.waiting) {
        delete $('share-scan').dataset.waiting;
        loadHeld(); go(folder);                     // the badges read the new records
      }
    });
  }
  function startScan() {
    var btn = $('share-scan-go');
    if (!shareIdentity) { $('share-scan-note').textContent = shareIdentityError || 'no identity to sign with'; return; }
    if (!shareArm(btn, 'Scan this folder now', 'Press again: scan, asked as ' + shareIdentity.label)) return;
    window.busy.wrap(btn, post(base + '/drive/scan', { folder: shareFolder(), identity: shareIdentity.id }),
                     { label: 'asking…' }).then(function (r) {
      if (!r.ok) { $('share-scan-note').textContent = (r.j && r.j.error) || ('the scan was not started: ' + r.status); return; }
      log('Mnemdrive is scanning ' + shareFolder() + ' again', 'ok');
      $('share-scan').dataset.waiting = '1';
      loadScan();
    });
  }
  function saveShareDrive() {
    var v = $('share-drive-url').value.trim(), note = $('share-drive-note');
    window.busy.wrap($('share-drive-save'), post(driveBase, { url: v }), { label: 'saving…' }).then(function (r) {
      if (!r.ok) {
        note.hidden = false; note.textContent = (r.j && r.j.error) || ('the mnemdrive URL was not saved: ' + r.status);
        log('Mnemdrive URL not saved: ' + note.textContent, 'danger');
        return;
      }
      shareEditingDrive = false;
      log(v ? 'Mnemdrive URL saved for ' + A : 'Mnemdrive URL cleared for ' + A, 'ok');
      return window.busy.wrap(null, loadShareDrive(), { note: 'share-progress', label: 'asking mnemdrive about itself…' }).then(function () {
        if (driveOpen) { renderShareDrive(); loadDriveStatus(true); }
        if (!shareOpen) return;
        renderShareDrive();
        if (shareDrive && shareDrive.url) { loadShareLinks(); loadHeld(); }
      });
    });
  }
  function showShareResult(out) {
    var box = $('share-result-link'); box.textContent = '';
    box.appendChild(field('Link', out.url, { copy: out.url, cls: 'wrap' }));
    $('share-result-expiry').textContent = (out.mode || '') + ' link into ' + (out.path || '') + ' for ' + (out['for'] || '') +
      (out.mode === 'upload' ? ' · takes ' + shareTypesWords(out.types) : '') +
      ' · expires ' + (out.expires_at ? fmtTime(out.expires_at) : '—');
    $('share-result').hidden = false;
  }
  function showShareAsk(seat) {
    shareAskSeat = seat || null;
    var box = $('share-ask-seat'); box.textContent = '';
    if (!shareAskSeat) return;
    box.appendChild(field('mnemdrive seat', shareAskSeat, { copy: shareAskSeat }));
    var an = $('share-ask-note'); an.hidden = true; an.textContent = '';
    $('share-ask').hidden = false;
  }
  function submitShare(ev) {
    ev.preventDefault();
    if ($('share-go').disabled || !shareIdentity) return;
    var err = $('share-error'); err.hidden = true; err.textContent = '';
    $('share-ask').hidden = true;
    var mode = shareMode(), who = $('share-who').value.trim(), ttl = $('share-ttl').value, f = shareFolder();
    var body = { mode: mode, folder: f, who: who, ttl_days: ttl, identity: shareIdentity.id };
    if (mode === 'upload') { var types = shareTypes(); body.types = types ? types.join(',') : 'any'; }
    window.busy.wrap($('share-go'), post(base + '/drive/links', body),
                     { label: 'Signing and asking mnemdrive…' }).then(function (r) {
      if (!r.ok) {
        err.hidden = false; err.textContent = (r.j && r.j.error) || ('the link was not made: ' + r.status);
        if (r.status === 409 && r.j && r.j.code === 'drive_not_actant') {
          // the drive's seat cannot write this book: ask for the book to be CONNECTED when this room can file
          // that; otherwise the older way, a message to the custodian naming the seat
          if (shareDrive && shareDrive.connect_supported) {
            showShareNotOnDrive({ state: 'off', asked: driveStatus && driveStatus.asked });
            renderShareDrive();
          } else showShareAsk(r.j.seat);
        }
        log('Link not made for ' + who + ': ' + err.textContent, 'danger');
        shareState();
        return;
      }
      if (!shareOpen) {
        // closed while the drive was answering: a link shown in a sheet nobody sees would sit in the page
        log('A link was made for ' + who + ' while Share was closed and was not shown — revoke it from Share and make another', 'danger');
        return;
      }
      showShareResult(r.j);
      log('link made for ' + who + ' — ' + (r.j.mode || mode) + ' ' + (r.j.path || f), 'ok');
      // a second link is a second act: it needs its own answers and a fresh acknowledgement
      $('share-who').value = ''; $('share-mode-read').checked = !!shareFile; $('share-mode-upload').checked = false;
      $('share-ttl').value = '30'; $('share-ack').checked = false; resetShareTypes();
      shareState();
      loadShareLinks();
    });
  }
  function askCustodianForDrive() {
    var btn = $('share-ask-go'), note = $('share-ask-note'), seat = shareAskSeat;
    if (!seat) return;
    if (!shareArm(btn, 'Ask the custodian', 'Press again to file the ask')) return;
    var book = session.book || {}, chan = book.channel_id != null ? book.channel_id : book.channel;
    var body = 'Please grant write on book ' + B + (chan != null ? ' (channel ' + chan + ')' : '') +
               " to mnemdrive's seat " + seat + ', so mnemdrive links can be made into it.';
    window.busy.wrap(btn, post('/api/archives/' + encodeURIComponent(A) + '/requests',
                               { kind: 'message', target: 'drive write access', params: JSON.stringify({ body: body }) }),
                     { label: 'filing…' }).then(function (r) {
      note.hidden = false;
      if (!r.ok) {
        note.className = 'note danger mono'; note.textContent = (r.j && r.j.error) || ('the ask was not filed: ' + r.status);
        log('Ask to the custodian not filed: ' + note.textContent, 'danger');
        return;
      }
      note.className = 'note mono'; note.textContent = 'Asked. The custodian\'s reply arrives in the mailbox.';
      log('Asked the custodian to let mnemdrive write this book' + (r.j && r.j.uuid ? ' (request ' + String(r.j.uuid).slice(0, 8) + ')' : ''), 'ok');
    });
  }

  // ------------------------------------------------------------------ the drive chip (is this book on the drive?)
  // The drive answers whether its seat writes this book (`on`), is seated without the key yet (`key_pending`),
  // or not (`off`). The room reads that once at page load, when the Drive or Share sheet opens, and — only
  // while an ask to connect the book is waiting on the custodian — again at most once a minute. Never on
  // folder navigation: the status is about the book, not the folder.
  // Connecting is a chain write the CUSTODIAN approves; the sheet files the ask (`connect_drive`) in the
  // person's name, behind an acknowledgement, with the identity the sheet showed.
  var DRIVE_POLL_MS = 60000;
  var driveStatus = null;       // GET …/drive/status: {state, seat, drive, read_links, asked, reason?}
  var driveOpen = false, drivePoll = null, driveLastAt = 0;
  var driveReady = false;       // THIS opening's identity read and status read have both finished
  function driveWaiting(st) { return !!(st && st.asked && st.asked.waiting); }
  // the chip's words, by state — a pure function, so it is pinned under node
  function driveChipText(st) {
    st = st || {};
    var s = st.state, out = { text: '', cls: '', title: '' };
    if (s === 'on') { out.text = 'on mnemdrive' + (st.read_links === false ? ' · no read links' : ''); out.cls = 'ok'; }
    else if (s === 'key_pending') { out.text = 'mnemdrive: connecting'; out.cls = 'pending'; }
    else if (s === 'off') { out.text = 'not on mnemdrive'; }
    else if (s === 'unknown') { out.text = 'mnemdrive: not available for this book'; }
    else if (s === 'no_drive') { out.text = 'no mnemdrive set'; out.cls = 'faint'; }
    else { out.text = 'mnemdrive status unknown'; out.cls = 'faint'; out.title = st.reason || ('mnemdrive said ' + (s || 'nothing')); }
    if (driveWaiting(st) && s !== 'on') out.text += ' · asked, waiting for the custodian';
    return out;
  }
  // the status in a sentence, for the Drive sheet
  function driveSentence(st) {
    st = st || {};
    switch (st.state) {
      case 'on': return 'This book is on mnemdrive: its seat writes the book and holds its key. Open a folder and press Share to make a link.' +
                        (st.read_links === false ? ' Mnemdrive makes no read links into this book (a team book) — upload links only.' : '');
      case 'key_pending': return 'Mnemdrive is seated on this book and is waiting for its key. It shows “on mnemdrive” once the key is delivered.';
      case 'off': return 'This book is not on mnemdrive. Links into it cannot be made until it is connected.';
      case 'unknown': return 'Mnemdrive does not serve this book.';
      case 'no_drive': return 'No mnemdrive URL is set for this archive. Set it above.';
      default: return 'Mnemdrive status could not be read' + (st.reason ? ': ' + st.reason : '.');
    }
  }
  function renderDriveChip() {
    var chip = $('book-drive'), t = driveChipText(driveStatus);
    chip.textContent = t.text;
    chip.className = 'chip drive-chip' + (t.cls ? ' ' + t.cls : '');
    chip.title = t.title || 'this book and mnemdrive';
    chip.hidden = !driveStatus;
  }
  // poll only while an ask is waiting on the custodian (or the key is on its way), and never faster than a minute
  function scheduleDrivePoll() {
    if (drivePoll) { clearTimeout(drivePoll); drivePoll = null; }
    var st = driveStatus || {};
    if (st.state === 'on' || !(driveWaiting(st) || st.state === 'key_pending')) return;
    drivePoll = setTimeout(function () { drivePoll = null; loadDriveStatus(); }, DRIVE_POLL_MS);
  }
  function loadDriveStatus(force) {
    if (!force && driveStatus && Date.now() - driveLastAt < DRIVE_POLL_MS) return Promise.resolve(driveStatus);
    driveLastAt = Date.now();
    return api(base + '/drive/status').then(function (r) {
      driveStatus = r.ok && r.j && typeof r.j === 'object' ? r.j
                  : { state: 'unreadable', reason: (r.j && r.j.error) || ('the status could not be read: ' + r.status) };
      renderDriveChip();
      if (driveOpen) renderDriveSheet();
      scheduleDrivePoll();
      return driveStatus;
    });
  }
  function canConnect() {
    var st = driveStatus || {};
    return st.state === 'off' && !!(shareDrive && shareDrive.connect_supported) && !driveWaiting(st);
  }
  function driveGate() {
    $('drive-go').disabled = !(driveReady && canConnect() && !!shareIdentity && $('drive-ack').checked);
  }
  function renderDriveSheet() {
    var st = driveStatus || {};
    $('drive-state').textContent = driveStatus ? driveSentence(st) : 'reading this book’s mnemdrive status…';
    $('drive-identity').textContent = shareIdentity ? 'Filed as ' + shareIdentity.label
                                                    : (driveReady ? '' : 'reading which identity this room acts as…');
    var asked = $('drive-asked');
    if (driveWaiting(st)) {
      asked.hidden = false;
      asked.textContent = 'Asked (' + (st.asked.kind || 'connect_drive') + ' ' + String(st.asked.uuid || '').slice(0, 8) +
        ', ' + (st.asked.status || 'pending') + '). The custodian approves it; this book shows “on mnemdrive” once it is done.';
    } else asked.hidden = true;
    var off = st.state === 'off' && !driveWaiting(st);
    var supported = !!(shareDrive && shareDrive.connect_supported);
    $('drive-connect').hidden = !(off && supported);
    $('drive-go').hidden = !(off && supported);
    if (off && !supported) {
      $('drive-state').textContent = driveSentence(st) + ' This room cannot ask for that yet — its archivist predates the ' +
        'connect_drive request; update the room, or write to your custodian.';
    }
    if (shareIdentityError && off) { var e = $('drive-error'); e.hidden = false; e.textContent = shareIdentityError; }
    driveGate();
  }
  function openDrive() {
    driveOpen = true;
    // nothing from an earlier opening (or the Share sheet) gates THIS ask: who files it, and whether the book is
    // off mnemdrive, are read again before the button can be pressed
    driveReady = false; shareIdentity = null; shareIdentityError = ''; driveStatus = null;
    $('drive-setting').appendChild($('share-drive'));       // the Share sheet's drive-URL section, lent while open
    shareEditingDrive = false;
    var e = $('drive-error'); e.hidden = true; e.textContent = '';
    $('drive-ack').checked = false; $('drive-reason').value = '';
    renderShareDrive(); renderDriveSheet();
    $('drive-dialog').showModal();
    window.busy.wrap(null, Promise.all([loadShareDrive(), loadShareIdentity(), loadDriveStatus(true)]),
                     { note: 'drive-progress', label: 'reading mnemdrive and your identity…' }).then(function () {
      if (!driveOpen) return;
      driveReady = true;
      renderShareDrive(); renderDriveSheet();
    });
  }
  function closeDrive() {
    driveOpen = false; driveReady = false;
    $('share-form').insertBefore($('share-drive'), $('share-body'));   // the section goes home
  }
  // the chip: Share when the book is on the drive and a folder is open, else the Drive sheet
  function driveChipClick() {
    var st = driveStatus || {};
    if (st.state === 'on' && shareFolder() !== '/' && !$('tb-share').hidden) openShare();
    else openDrive();
  }
  function submitConnect(ev) {
    ev.preventDefault();
    if ($('drive-go').disabled || !shareIdentity) return;
    var err = $('drive-error'); err.hidden = true; err.textContent = '';
    window.busy.wrap($('drive-go'), post(base + '/drive/connect', { reason: $('drive-reason').value.trim(), identity: shareIdentity.id }),
                     { label: 'filing the ask…' }).then(function (r) {
      if (!r.ok) {
        err.hidden = false; err.textContent = (r.j && r.j.error) || ('the ask was not filed: ' + r.status);
        log('Ask to connect this book to mnemdrive not filed: ' + err.textContent, 'danger');
        driveGate();
        return;
      }
      $('drive-ack').checked = false; $('drive-reason').value = '';
      var asked = $('drive-asked'); asked.hidden = false;
      asked.textContent = 'Asked. The custodian approves it; this book shows “on mnemdrive” once it is done.';
      $('drive-connect').hidden = true; $('drive-go').hidden = true;
      log('Asked the custodian to connect this book to mnemdrive' + (r.j && r.j.uuid ? ' (request ' + String(r.j.uuid).slice(0, 8) + ')' : ''), 'ok');
      window.dispatchEvent(new Event('rr-filed'));
      loadDriveStatus(true).then(function () {
        // the filing is durable at once; its status may read a moment later — keep the sentence until then
        if (driveOpen && !driveWaiting(driveStatus)) { asked.hidden = false; asked.textContent = 'Asked. The custodian approves it; this book shows “on mnemdrive” once it is done.'; }
      });
    });
  }
  // the Share sheet: a book that is not on the drive says so at the top, instead of letting a mint fail
  function showShareNotOnDrive(st) {
    var box = $('share-not-on-drive');
    st = st || driveStatus || {};
    var blocked = st.state === 'off' || st.state === 'key_pending';
    box.hidden = !blocked;
    if (!blocked) return false;
    $('share-not-on-drive-line').textContent = driveChipText(st).text.replace(/^./, function (c) { return c.toUpperCase(); }) +
      '. ' + driveSentence(st);
    $('share-open-drive').hidden = !(st.state === 'off' && shareDrive && shareDrive.connect_supported && !driveWaiting(st));
    return true;
  }

  // ------------------------------------------------------------------ statistics
  // THE NUMBERS COME FROM THE RECORDS THAT CARRY THEM. The commit chain (commit 2.3.0) gives the book's
  // size after every commit, what each one added/modified/removed, who signed. The folder yObjs (list
  // 2.1.0) give leaf_count and per-item size + ytype, so the census is a walk over FOLDERS, never a leaf
  // read. Absent is unknown, and the page says so rather than printing a zero it never counted.
  function delta(n) {
    if (n == null) return el('span', 'faint', '—');
    var sp = el('span', n > 0 ? 'delta-pos mono' : n < 0 ? 'delta-neg mono' : 'mono', (n > 0 ? '+' : n < 0 ? '−' : '') + fmtSize(Math.abs(n)));
    return sp;
  }
  function card(k, v, unknown) {
    var c = el('div', 'stat-card'); c.appendChild(el('div', 'v', v)); c.appendChild(el('div', 'k' + (unknown ? ' unknown' : ''), k)); return c;
  }
  function sparkline(series) {
    var host = $('stats-spark'); host.textContent = '';
    if (!series || series.length < 2) { host.appendChild(el('p', 'note', series && series.length ? 'one commit — no series yet' : 'no sizes recorded on the chain')); return; }
    var W0 = 600, H = 64, pad = 4, xs = series.map(function (s, i) { return i; }), ys = series.map(function (s) { return s[1]; });
    var ymax = Math.max.apply(null, ys) || 1, ymin = Math.min.apply(null, ys);
    function X(i) { return pad + (W0 - 2 * pad) * (i / (xs.length - 1)); }
    function Y(v) { return ymax === ymin ? H / 2 : pad + (H - 2 * pad) * (1 - (v - ymin) / (ymax - ymin)); }
    var svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg'); svg.setAttribute('viewBox', '0 0 ' + W0 + ' ' + H); svg.setAttribute('preserveAspectRatio', 'none');
    var grid = document.createElementNS('http://www.w3.org/2000/svg', 'line'); grid.setAttribute('class', 'grid'); grid.setAttribute('x1', pad); grid.setAttribute('x2', W0 - pad); grid.setAttribute('y1', H - pad); grid.setAttribute('y2', H - pad); svg.appendChild(grid);
    var d = ''; xs.forEach(function (i) { d += (i ? ' L' : 'M') + X(i).toFixed(1) + ' ' + Y(ys[i]).toFixed(1); });
    var area = document.createElementNS('http://www.w3.org/2000/svg', 'path'); area.setAttribute('class', 'area'); area.setAttribute('d', d + ' L' + X(xs.length - 1).toFixed(1) + ' ' + (H - pad) + ' L' + X(0).toFixed(1) + ' ' + (H - pad) + ' Z'); svg.appendChild(area);
    var line = document.createElementNS('http://www.w3.org/2000/svg', 'path'); line.setAttribute('class', 'line'); line.setAttribute('d', d); svg.appendChild(line);
    var end = document.createElementNS('http://www.w3.org/2000/svg', 'circle'); end.setAttribute('class', 'end'); end.setAttribute('cx', X(xs.length - 1)); end.setAttribute('cy', Y(ys[ys.length - 1])); end.setAttribute('r', 3); svg.appendChild(end);
    var t = el('title', '', series.length + ' commits · ' + fmtSize(ymin) + ' → ' + fmtSize(ymax)); svg.appendChild(t);
    host.appendChild(svg);
    host.appendChild(el('p', 'note mono', 'seq ' + series[0][0] + ' → ' + series[series.length - 1][0] + ' · ' + fmtSize(ymin) + ' → ' + fmtSize(ymax)));
  }
  function commitLine(row) {
    var line = el('div', 'mono');
    line.appendChild(document.createTextNode('seq ' + row.seq + ' · ' + (row.committed_at || '') + ' · '));
    if (row.signer) line.appendChild(window.chainText.address(row.signer));
    line.appendChild(document.createTextNode(row.signed ? ' · signed' : ' · unsigned'));
    line.appendChild(document.createTextNode(' · ')); line.appendChild(window.chainText.kuri(row.kuri));
    return line;
  }
  function renderStats() {
    var body = $('stats-body'); $('stats-empty').hidden = false; $('stats-empty').textContent = ''; $('stats-empty').appendChild(window.busy.node('folding the commit chain and walking the folder yObjs…'));
    api(base + '/stats').then(function (r) {
      $('stats-empty').hidden = true;
      var cards = $('stats-cards'); cards.textContent = ''; cards.hidden = false;
      if (!r.ok) { $('stats-note').textContent = r.j.error || 'could not read the statistics'; return; }
      var s = r.j, h = s.history, t = s.tree, L = s.latest;
      if (!h) { cards.appendChild(card('commits', '0')); $('stats-note').textContent = s.note || ''; return; }
      cards.appendChild(card('commits', String(h.totals.commits)));
      cards.appendChild(card('book size', L && L.size_bytes != null ? fmtSize(L.size_bytes) : 'unknown', !(L && L.size_bytes != null)));
      if (t && t.unique_bytes != null && t.unique_bytes !== t.bytes_known)
        cards.appendChild(card('unique content', fmtSize(t.unique_bytes) + ' · ' + t.shared_records + ' shared record' + (t.shared_records === 1 ? '' : 's')));
      cards.appendChild(card('records', t ? (t.leaf_count != null ? String(t.leaf_count) : t.leaves_walked + ' walked') : '—', !(t && t.leaf_count != null)));
      cards.appendChild(card('folders', t ? String(t.folders) : '—'));
      cards.appendChild(card('added · modified · removed', h.totals.added + ' · ' + h.totals.modified + ' · ' + h.totals.removed));
      cards.appendChild(card('signers', String(Object.keys(h.signers || {}).length) + (h.totals.signed === h.totals.commits ? ' · all signed' : ' · ' + h.totals.signed + ' signed')));
      cards.appendChild(card('span', (h.first_at || '?').slice(0, 10) + ' → ' + (h.last_at || '?').slice(0, 10)));
      sparkline(h.size_series);
      var lat = $('stats-latest'); lat.textContent = '';
      if (L) {
        lat.appendChild(el('p', '', L.title || '(no message)'));
        lat.appendChild(commitLine(L));
        var m = el('p', 'mono'); m.appendChild(document.createTextNode('+' + L.documents.added + ' ~' + L.documents.modified + ' −' + L.documents.removed + ' · ' + L.folders_changed + ' folder(s) · size ')); m.appendChild(delta(L.size_delta_bytes));
        if (L.policy) m.appendChild(document.createTextNode(' · policy ' + L.policy.granularity + '/' + L.policy.write_model));
        lat.appendChild(m);
        var openH = el('button', 'secondary', 'open in history'); openH.type = 'button'; openH.addEventListener('click', function () { W.open('history'); showCommit(L.kuri); }); lat.appendChild(openH);
      }
      var yt = $('stats-ytypes'); yt.textContent = '';
      if (t) Object.keys(t.by_ytype).forEach(function (k) {
        var v = t.by_ytype[k], tr = el('tr'); tr.appendChild(el('td', 'mono', k)); tr.appendChild(el('td', 'mono', String(v.records)));
        tr.appendChild(el('td', 'mono', fmtSize(v.bytes) + (v.unsized ? ' + ' + v.unsized + ' unsized' : ''))); yt.appendChild(tr);
      });
      var fo = $('stats-folders'); fo.textContent = '';
      if (t) t.top_folders.forEach(function (f) {
        var tr = el('tr'), td0 = el('td'); var a = el('a', 'hash', f.path); a.href = '#'; a.addEventListener('click', function (ev) { ev.preventDefault(); go(f.path + '/'); }); td0.appendChild(a); tr.appendChild(td0);
        tr.appendChild(el('td', 'mono' + (f.leaf_count == null ? ' stat-unknown' : ''), f.leaf_count == null ? 'unknown (' + f.leaves_walked + ' walked)' : String(f.leaf_count)));
        tr.appendChild(el('td', 'mono', String(f.items))); tr.appendChild(el('td', 'mono', fmtSize(f.bytes) + (f.unsized ? ' + ' + f.unsized + ' unsized' : ''))); fo.appendChild(tr);
      });
      var notes = [];
      if (t && t.partial) notes.push('the census is PARTIAL — a folder yObj could not be read');
      if (t && (t.leaf_count == null || t.unsized_leaves)) notes.push(t.note);
      if (h.truncated) notes.push(h.truncated);
      $('stats-note').textContent = notes.join(' · ');
    });
  }

  // ------------------------------------------------------------------ history
  var hist = { loaded: false, next: null, rows: [], selected: null };
  function loadHistory(before) {
    var list = $('history-list'), note = $('history-note');
    if (!before) { list.textContent = ''; hist.rows = []; }
    var wait = el('p', 'faint mono'); wait.appendChild(window.busy.node(before ? 'older commits…' : 'walking the commit chain…')); list.appendChild(wait);
    api(base + '/history?limit=30' + (before ? '&before=' + encodeURIComponent(before) : '')).then(function (r) {
      wait.remove(); hist.loaded = true;
      if (!r.ok) { note.textContent = r.j.error || 'could not read the history'; return; }
      hist.rows = hist.rows.concat(r.j.rows || []); hist.next = r.j.next || null;
      $('history-more').hidden = !hist.next;
      $('history-count').textContent = hist.rows.length + (hist.next ? '+' : '');
      (r.j.rows || []).forEach(function (row) { list.appendChild(histRow(row)); });
      if (!hist.rows.length) list.appendChild(el('p', 'win-empty', r.j.note || 'no commits yet'));
      note.textContent = r.j.note || (r.j.exhausted ? 'the whole chain is shown' : '');
    });
  }
  function histRow(row) {
    var d = el('div', 'hist-row'); d.dataset.kuri = row.kuri;
    d.appendChild(el('div', 'seq', 'seq ' + row.seq + ' · ' + (row.committed_at || '')));
    d.appendChild(el('div', 'title', row.title || '(no message)'));
    var meta = el('div', 'meta');
    meta.appendChild(el('span', 'delta-pos', '+' + row.documents.added)); meta.appendChild(el('span', '', '~' + row.documents.modified)); meta.appendChild(el('span', 'delta-neg', '−' + row.documents.removed));
    meta.appendChild(delta(row.size_delta_bytes)); if (row.size_bytes != null) meta.appendChild(el('span', 'faint', '= ' + fmtSize(row.size_bytes)));
    if (row.signer) meta.appendChild(el('span', 'faint', String(row.signer).slice(0, 8) + '…'));
    d.appendChild(meta);
    d.addEventListener('click', function () { showCommit(row.kuri); });
    return d;
  }
  function showCommit(kuri) {
    hist.selected = kuri;
    Array.prototype.forEach.call($('history-list').children, function (c) { if (c.classList) c.classList.toggle('selected', c.dataset && c.dataset.kuri === kuri); });
    var det = $('history-detail'); det.textContent = ''; var wait = el('p', 'faint mono'); wait.appendChild(window.busy.node('reading the commit and sizing its changes…')); det.appendChild(wait);
    api(base + '/history/commit?kuri=' + encodeURIComponent(kuri)).then(function (r) {
      if (hist.selected !== kuri) return;
      det.textContent = '';
      if (!r.ok) { det.appendChild(el('p', 'note danger mono', r.j.error || 'could not read the commit')); return; }
      var c = r.j;
      det.appendChild(el('h3', '', c.title || '(no message)'));
      if (c.body) det.appendChild(el('p', 'note', c.body));
      det.appendChild(commitLine(c));
      var stats = el('p', 'mono');
      stats.appendChild(document.createTextNode('+' + c.documents.added + ' added · ~' + c.documents.modified + ' modified · −' + c.documents.removed + ' removed · ' + c.folders_changed + ' folder(s) rewritten · size '));
      stats.appendChild(delta(c.size_delta_bytes)); if (c.size_bytes != null) stats.appendChild(document.createTextNode(' → ' + fmtSize(c.size_bytes)));
      if (c.actions_count != null) stats.appendChild(document.createTextNode(' · ' + c.actions_count + ' action(s)'));
      det.appendChild(stats);
      if (c.policy) det.appendChild(el('p', 'note mono', 'policy: ' + c.policy.granularity + ' · ' + c.policy.write_model + ' · checkpoint ' + c.policy.checkpoint_n + (c.audit ? ' · audited' : '')));
      if (c.refs && c.refs.length) det.appendChild(el('p', 'note mono', 'refs: ' + c.refs.join(', ')));
      // the roots — the transition this commit IS
      var roots = el('p', 'mono'); roots.appendChild(document.createTextNode('root ')); if (c.from_root_kuri) { roots.appendChild(window.chainText.kuri(c.from_root_kuri)); roots.appendChild(document.createTextNode(' → ')); } roots.appendChild(window.chainText.kuri(c.root_kuri)); det.appendChild(roots);
      det.appendChild(el('div', 'eyebrow', 'changed records'));
      var tbl = el('table', 'hist-docs'), tb = el('tbody'); var th = el('thead'); th.innerHTML = '<tr><th>change</th><th>path</th><th>type</th><th>size</th><th>delta</th></tr>'; tbl.appendChild(th); tbl.appendChild(tb);
      (c.documents_detail || []).forEach(function (d) {
        var tr = el('tr'); tr.appendChild(el('td', '', '')); tr.lastChild.appendChild(el('span', 'chip ' + (d.change === 'removed' ? 'danger' : d.change === 'modified' ? 'warn' : 'ok'), d.change));
        var tdp = el('td', 'path'); var a = el('a', 'hash', d.path); a.href = '#';
        // NAVIGATION: open the folder the record lives in and select it — a removed path opens the folder
        // (the record is gone; the folder is where it was)
        a.addEventListener('click', function (ev) { ev.preventDefault(); go(d.folder === '/' ? '/' : d.folder + '/').then(function () { selectPath(d.path); }); });
        tdp.appendChild(a); if (d.kuri) { tdp.appendChild(document.createTextNode(' ')); tdp.appendChild(window.chainText.kuri(d.kuri)); } tr.appendChild(tdp);
        tr.appendChild(el('td', 'mono', d.ytype ? d.ytype.replace(/^\/ytypes\/|\/$/g, '') : '—'));
        tr.appendChild(el('td', 'mono', d.size != null ? fmtSize(d.size) : (d.change === 'removed' && d.size_before != null ? 'was ' + fmtSize(d.size_before) : 'unknown')));
        var tdd = el('td'); tdd.appendChild(delta(d.size_delta)); tr.appendChild(tdd);
        tb.appendChild(tr);
      });
      det.appendChild(tbl);
      if (c.folders_detail && c.folders_detail.length) {
        det.appendChild(el('div', 'eyebrow', 'folders rewritten (the cascade)'));
        var ft = el('table'), fb = el('tbody'); var fh = el('thead'); fh.innerHTML = '<tr><th>folder</th><th>leaves before</th><th>leaves after</th><th>items</th></tr>'; ft.appendChild(fh); ft.appendChild(fb);
        c.folders_detail.forEach(function (f) {
          var tr = el('tr'), td0 = el('td'); var a = el('a', 'hash', f.path || '/'); a.href = '#'; a.addEventListener('click', function (ev) { ev.preventDefault(); go(f.path === '/' || !f.path ? '/' : f.path + '/'); }); td0.appendChild(a); if (f.new_folder) td0.appendChild(el('span', 'chip ok', 'new')); tr.appendChild(td0);
          tr.appendChild(el('td', 'mono' + (f.leaf_count_before == null && !f.new_folder ? ' stat-unknown' : ''), f.new_folder ? '—' : f.leaf_count_before == null ? 'unknown' : String(f.leaf_count_before)));
          tr.appendChild(el('td', 'mono' + (f.leaf_count == null ? ' stat-unknown' : ''), f.leaf_count == null ? 'unknown' : String(f.leaf_count)));
          tr.appendChild(el('td', 'mono', f.items == null ? '—' : String(f.items))); fb.appendChild(tr);
        });
        det.appendChild(ft);
      }
      // walk: the previous commit is one click, and so is the next newer one when it is in the loaded list
      var nav = el('p', 'mono'); var idx = hist.rows.findIndex(function (x) { return x.kuri === kuri; });
      if (idx > 0) { var newer = el('button', 'secondary', '↑ newer'); newer.type = 'button'; newer.addEventListener('click', function () { showCommit(hist.rows[idx - 1].kuri); }); nav.appendChild(newer); nav.appendChild(document.createTextNode(' ')); }
      if (c.previous_commit_kuri) { var older = el('button', 'secondary', '↓ older (seq ' + (c.seq - 1) + ')'); older.type = 'button'; older.addEventListener('click', function () { if (!hist.rows.some(function (x) { return x.kuri === c.previous_commit_kuri; }) && hist.next) loadHistory(hist.next); showCommit(c.previous_commit_kuri); }); nav.appendChild(older); }
      det.appendChild(nav);
      var raw = el('details'); raw.appendChild(el('summary', '', 'commit yObj')); var pre = window.chainText.jsonNode(c.full); pre.style.maxHeight = '320px'; raw.appendChild(pre); det.appendChild(raw);
    });
  }
  // select an entry in the current listing by path (after a go()) — the history's link into the tree
  function selectPath(path) {
    var tiles = $('entries').querySelectorAll('[data-path]');
    for (var i = 0; i < tiles.length; i++) { if (norm(tiles[i].dataset.path) === norm(path)) { tiles[i].click(); tiles[i].scrollIntoView({ block: 'nearest' }); return true; } }
    return false;
  }

  // ------------------------------------------------------------------ session info
  function sessionInfo() {
    var box = $('session-fields');
    Promise.all([api('/api/chain?archive=' + encodeURIComponent(A)), api('/api/archives/' + encodeURIComponent(A) + '/books'), api(base + '/head')]).then(function (res) {
      var chain = res[0].ok ? res[0].j : {}, books = res[1].ok ? (res[1].j.books || res[1].j) : [], head = res[2].ok ? res[2].j : {};
      var book = null; (Array.isArray(books) ? books : []).forEach(function (b) { if ((b.uuid || b.book || b.book_uuid) === B) book = b; });
      session = { chain: chain, book: book, head: head };
      var id = chain.identity || {}, rpc = chain.rpc_head || {};
      var chainName = rpc.chain || A;
      var block = rpc.available && rpc.block != null ? rpc.block : null;
      $('book-chain').textContent = chainName || '—';
      var chan = book ? (book.channel_id != null ? book.channel_id : book.channel) : (head.channel_id != null ? head.channel_id : null);
      var bc = $('book-channel'); bc.textContent = '';
      if (chan != null) bc.appendChild(window.chainText.channel(chan, String(chan))); else bc.textContent = '—';
      box.textContent = '';
      box.appendChild(field('Wallet', null, { node: id.address ? window.chainText.address(id.address) : document.createTextNode('—'), copy: id.address || undefined }));
      box.appendChild(field('Balance', id.balance && id.balance.available ? id.balance.mai : '—'));
      box.appendChild(field('Archive', A));
      box.appendChild(field('Book', B, { copy: B }));
      box.appendChild(field('Channel', null, { node: chan != null ? window.chainText.channel(chan, String(chan)) : document.createTextNode('—') }));
      box.appendChild(field('Chain', chainName + (block != null ? ' · block ' + Number(block).toLocaleString() : '') + (rpc.finalized != null ? ' · final ' + Number(rpc.finalized).toLocaleString() : '')));
      box.appendChild(field('Status', rpc.available ? 'active' : rpc.via === 'relay' ? 'active · through the relay (the node is private)' : 'chain unavailable', { cls: rpc.available || rpc.via === 'relay' ? 'ok' : 'danger' }));
      var root = head.root_kuri || head.root || head.anchored_root || null;
      if (root) box.appendChild(field('Root KURI', null, { node: window.chainText.kuri(root), copy: root }));
      if (head.anchored_block != null) box.appendChild(field('Anchored block', Number(head.anchored_block).toLocaleString()));
      if (head.state || head.freshness) box.appendChild(field('Freshness', head.state || head.freshness));
      box.appendChild(field('Pending', pending.rows.length + ' change(s)', { cls: pending.rows.length ? 'pending' : '' }));
      var sj = window.chainText.jsonNode({ chain: chain, book: book, head: head }); sj.id = 'session-json'; $('session-json').replaceWith(sj);
    });
  }

  // ------------------------------------------------------------------ wiring
  W.tray($('tray'));
  W.register($('win-context'), {
    open: false,
    onClose: function () { var b = $('panel-body'); if (b.querySelector('video,audio')) { stopMedia(b); panelStale = true; } },
    onOpen: function () { if (panelStale && panelEntry) { panelStale = false; showContext(panelEntry); } }
  }); W.close('context');   // opens with a selection, never empty
  // statistics and history load when OPENED, never on page load: both walk the commit chain (and the
  // census walks every folder yObj), which is seconds on a large book and wasted on a reader who only
  // came to browse
  W.register($('win-stats'), { open: false, onOpen: renderStats }); W.close('stats');
  W.register($('win-mint'), { open: false }); W.close('mint');
  W.register($('win-history'), { open: false, onOpen: function () { if (!hist.loaded) loadHistory(null); } }); W.close('history');
  $('history-more').addEventListener('click', function () { if (hist.next) loadHistory(hist.next); });
  W.register($('win-pending'), { open: true });
  W.register($('win-messages'), { open: true });
  W.register($('win-session'), { open: true });
  W.register($('viewer'), { open: false, tray: false, onClose: closeViewer });
  W.register($('win-link'), { open: false, tray: false }); W.close('link');
  W.register($('win-relations'), { open: false, tray: false }); W.close('relations');
  $('rel-link').addEventListener('click', function () { if (rel.path) openLink({ path: rel.path }); });
  $('rel-open').addEventListener('click', function () { if (rel.path) showContext({ path: rel.path, is_folder: false }); });
  $('rel-rebuild').addEventListener('click', function () {
    var n = $('rel-rebuild-note'); n.textContent = 'scanning every readable record…';
    $('rel-rebuild').disabled = true;
    post(base + '/graph/rebuild', {}).then(function (r) {
      $('rel-rebuild').disabled = false;
      if (!r.ok) { n.textContent = ''; var e = $('rel-error'); e.hidden = false; e.textContent = r.j.error || 'rebuild failed'; return; }
      n.textContent = r.j.records_scanned + ' record(s) · ' + r.j.edges + ' edge(s)';
      log('Rebuilt the reverse view: ' + r.j.records_scanned + ' record(s) scanned, ' + r.j.edges + ' edge(s)', 'ok');
      if (rel.path) openRelations(rel.path);
    });
  });
  $('link-swap').addEventListener('click', function () { link.flipped = !link.flipped; linkError(''); renderLinkEnds(); });
  $('link-predicate').addEventListener('change', function () {
    var pr = $('link-predicate').value;
    $('link-predicate-note').textContent = pr ? 'reads: <' + baseName(linkSubjectPath() || 'subject') + '> ' + pr + ' <' + baseName(linkObjectPath() || 'object') + '>' : '';
    renderLinkEnds();
  });
  $('link-save').addEventListener('click', saveLink);
  // a video in full view takes Esc for itself (fullViewTools); the viewer closes on Esc only when none is
  document.addEventListener('keydown', function (ev) { if (ev.key === 'Escape' && W.isOpen('viewer') && !document.querySelector('.video-full')) W.close('viewer'); });
  $('more').addEventListener('click', function () {
    window.busy.wrap($('more'), go(folder, true), { label: 'reading the next page…' });
  });
  $('pending-refresh').addEventListener('click', function () {
    window.busy.wrap($('pending-refresh'), loadPending(), { label: 'reading…' })
      .then(function () { log('Refreshed pending actions'); });
  });
  $('pending-store').addEventListener('click', openCommit);
  $('commit-form').addEventListener('submit', submitCommit);
  $('commit-cancel').addEventListener('click', closeCommit);
  // whichever way the sheet closes — Cancel, Esc, or the native close — the typed message is kept. It is
  // the operator's own words about a batch they are still working on, and losing them to a stray Esc is
  // the kind of small theft that makes people distrust a dialog.
  $('commit-dialog').addEventListener('close', function () {
    commitOpen = false;
    if (!$('commit-receipt').hidden) return;             // a landed push already cleared it
    post(base + '/message', { message: $('commit-msg').value });
  });
  $('commit-done').addEventListener('click', closeCommit);
  $('commit-msg').addEventListener('input', ackState); $('commit-ack').addEventListener('change', ackState);
  $('commit-details').addEventListener('change', renderCommitSheet);
  $('commit-dialog').addEventListener('cancel', function (ev) { if ($('commit-go').disabled && !$('commit-progress').hidden) ev.preventDefault(); });
  $('tb-store').addEventListener('click', openCommit);
  $('tb-abort').addEventListener('click', function () { window.busy.wrap($('tb-abort'), abort(), { label: 'discarding…' }); });
  $('tb-open').disabled = true; $('tb-download').disabled = true;

  // share this folder — the sheet, its gate, and the drive setting
  $('tb-share').addEventListener('click', function () { openShare(); });
  $('tb-share-file').addEventListener('click', function () {
    if (selectedEntry && !selectedEntry.is_folder) openShare(selectedEntry.path);
  });
  $('share-form').addEventListener('submit', submitShare);
  $('share-cancel').addEventListener('click', function () { $('share-dialog').close(); });
  $('share-dialog').addEventListener('close', closeShare);
  $('share-scan-go').addEventListener('click', startScan);
  ['share-mode-read', 'share-mode-upload', 'share-ack', 'share-ttl', 'share-types-some', 'share-types-any'].forEach(function (id) { $(id).addEventListener('change', shareState); });
  $('share-who').addEventListener('input', shareState);
  $('share-drive-save').addEventListener('click', saveShareDrive);
  $('share-drive-change').addEventListener('click', function () { shareEditingDrive = true; renderShareDrive(); $('share-drive-url').focus(); });
  // Enter in the URL field saves the setting; it must never fall through to the form's submit (the mint)
  $('share-drive-url').addEventListener('keydown', function (ev) { if (ev.key === 'Enter') { ev.preventDefault(); saveShareDrive(); } });
  $('share-ask-go').addEventListener('click', askCustodianForDrive);
  loadShareDrive();   // once: Share shows only when the room's archivist has the signed drive lane

  // the drive chip and the Drive sheet — the status is read once here, then only by the sheets and the poll
  $('book-drive').addEventListener('click', driveChipClick);
  $('drive-form').addEventListener('submit', submitConnect);
  $('drive-cancel').addEventListener('click', function () { $('drive-dialog').close(); });
  $('drive-dialog').addEventListener('close', closeDrive);
  $('drive-ack').addEventListener('change', driveGate);
  $('share-open-drive').addEventListener('click', function () { $('share-dialog').close(); openDrive(); });
  loadDriveStatus(true);

  // new folder — staged intent: named now, lands when it holds something you store
  $('tb-new-folder').addEventListener('click', function () { $('folder-form').name.value = ''; previewFolder(); $('folder-dialog').showModal(); });
  $('folder-cancel').addEventListener('click', function () { $('folder-dialog').close(); });
  // the SAME rule the server applies at the door (staging.url_name): a path is a URL, so a segment carries
  // no spaces and no special characters — accents folded, lowercased, everything outside [a-z0-9._-]
  // removed, runs collapsed. Applied here too so the pending folder reads as the server will write it.
  function urlName(seg) {
    var s = String(seg || '').normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLowerCase().replace(/\s+/g, '-').replace(/[^a-z0-9._-]/g, '');
    s = s.replace(/[._-]{2,}/g, function (run) { return run.indexOf('.') >= 0 ? '.' : run[0]; });
    return s.replace(/^[._-]+|[._-]+$/g, '');
  }
  // the normalized name is SHOWN BEFORE anything is created — the operator sees "my-pictures" become
  // "mypictures" while typing, not after
  function previewFolder() {
    var raw = ($('folder-form').name.value || '').trim(), pv = $('folder-preview');
    if (!raw) { pv.textContent = ''; pv.className = 'note mono'; return; }
    var nm = urlName(raw), base = folder === '/' ? '' : norm(folder);
    if (!nm) { pv.textContent = 'nothing URL-friendly is left of "' + raw + '" — a name needs letters or digits'; pv.className = 'note mono danger'; return; }
    pv.className = 'note mono' + (nm !== raw ? ' warn' : '');
    pv.textContent = 'will be created as ' + base + '/' + nm + (nm !== raw ? '  (from "' + raw + '")' : '');
  }
  $('folder-form').name.addEventListener('input', previewFolder);
  $('folder-form').addEventListener('submit', function (ev) {
    var raw = ($('folder-form').name.value || '').trim(), nm = urlName(raw);
    if (!nm) { ev.preventDefault(); log('"' + raw + '" leaves nothing URL-friendly — a folder name needs letters or digits', 'danger'); return; }
    if (nm !== raw) log('Folder named ' + nm + ' (from "' + raw + '" — no spaces or special characters in a path)');
    var p = norm((folder === '/' ? '' : norm(folder)) + '/' + nm);
    var list = newFolders(); if (list.indexOf(p) < 0) list.push(p); saveNewFolders(list);
    log('New folder ' + p + ' — pending until it holds something you store');
    go(folder);
  });

  // upload — into the folder you are in; each lands in a date shard beneath it with its record
  $('tb-upload').addEventListener('click', function () { $('upload-file').click(); });
  $('upload-file').addEventListener('change', function () {
    var input = $('upload-file'), files = Array.prototype.slice.call(input.files || []);
    if (!files.length) return;
    var dest = folder === '/' ? '/files' : norm(folder);
    log('Staging ' + files.length + ' file' + (files.length > 1 ? 's' : '') + ' into ' + dest + ' …');
    // each file is a write-through into the store plus a record: the Upload button that opened the
    // picker is what stays busy, one loader for the whole batch
    window.busy.on($('tb-upload'), 'staging ' + files.length + ' file' + (files.length > 1 ? 's' : '') + '…');
    files.reduce(function (pr, f) {
      return pr.then(function () {
        var fd = new FormData(); fd.append('folder', dest); fd.append('file', f, f.name);
        return api(base + '/upload', { method: 'POST', body: fd }).then(function (r) {
          if (!r.ok || r.j.error) log('Not staged ' + f.name + ': ' + (r.j.error || r.status), 'danger');
          else {
            var c = r.j.companion || {};
            var renamed = r.j.normalized_name && r.j.original_name && r.j.normalized_name !== r.j.original_name ? ' — named ' + r.j.normalized_name + ' (no spaces or special characters in a path; the record keeps "' + r.j.original_name + '" as its label)' : '';
            log('Staged ' + f.name + ' as ' + (c.ytype || '?') + (c.degrade_note ? ' (' + c.degrade_note + ')' : '') + ' → ' + (r.j.paths || [])[0] + renamed);
          }
        });
      });
    }, Promise.resolve()).then(function () {
      window.busy.off($('tb-upload'));
      input.value = ''; refresh(); W.open('pending');
    }, function (e) {
      // api() resolves its own failures, so reaching here means something else threw — the button is
      // handed back all the same, because a stuck Upload has no way out but a reload
      window.busy.off($('tb-upload'));
      input.value = ''; log('Upload failed: ' + String((e && e.message) || e), 'danger');
    });
  });

  log('Entered ' + A + ' · book ' + B.slice(0, 8) + '…');
  sessionInfo(); setInterval(sessionInfo, 30000);
  // `?folder=/a/b/` opens the book at that folder (the presentation player's "← browse" comes back this way)
  var startAt = '/';
  try { var qf = new URLSearchParams(location.search).get('folder'); if (qf && qf.charAt(0) === '/' && !/(^|\/)\.\.?(\/|$)/.test(qf)) startAt = qf; } catch (x) {}
  // `&select=/a/b/x.yobj` then selects that record in the folder (a metarium:// link to one record lands on it)
  var selectAt = null;
  try { var qs = new URLSearchParams(location.search).get('select'); if (qs && qs.charAt(0) === '/' && !/(^|\/)\.\.?(\/|$)/.test(qs)) selectAt = qs; } catch (x) {}
  // `&open=1` then opens it as a double-click does: a .md rendered, media in its player, a conversation as a reading.
  // This is the link an agent hands the person ("show it in the panel"), so it lands on the thing itself.
  var openAt = false;
  try { openAt = new URLSearchParams(location.search).get('open') === '1'; } catch (x) {}
  function openListed(p) {
    var hit = null;
    listed.forEach(function (x) { if (norm(x.path) === norm(p)) hit = x; });
    if (hit) activate(hit);
  }
  // `&mint=1` then opens the Mint as NFT sheet on that record (the /browse#…&mint=1 deep link, R3). The record's
  // panel is shown straight (not through the tile's delayed click, which would land after the sheet and front the
  // panel over it), then the sheet opens last. Only a stored record (a .yobj neither staged nor removed) mints.
  var mintAt = false;
  try { mintAt = new URLSearchParams(location.search).get('mint') === '1'; } catch (x) {}
  function mintRefuse(text) { W.open('mint'); window.rrMint.refuse(text); }
  go(startAt).then(function () {
    if (mintAt) {
      if (!selectAt) return mintRefuse('The link asked to mint, but names no record.');
      var want = /\.yobj$/.test(selectAt) ? selectAt : selectAt + '.yobj';      // a content leaf mints through its record
      var hit = null;
      listed.forEach(function (x) { if (norm(x.path) === norm(want)) hit = x; });
      if (hit) {
        var tile = $('entries').querySelector('[data-path="' + (window.CSS && CSS.escape ? CSS.escape(hit.path) : hit.path) + '"]');
        if (tile) { mark(tile, hit); tile.scrollIntoView({ block: 'nearest' }); }
        showContext(hit);
        if (kindOf(hit) !== 'record' || hit.staged || hit.removed)
          return mintRefuse(norm(hit.path) + ' cannot be minted: only a stored record (a .yobj that is not staged or removed) can.');
        window.rrMint.open({ path: norm(hit.path), kuri: hit.kuri || null }); W.open('mint');
        return;
      }
      // not on the listing's first page: its panel straight, and the sheet, which reads the record itself and says
      // so plainly if it is not one
      showContext({ path: want, is_folder: false });
      window.rrMint.open({ path: norm(want), kuri: null }); W.open('mint');
      return;
    }
    if (!selectAt) return;
    var at = selectPath(selectAt) ? selectAt : selectPath(selectAt + '.yobj') ? selectAt + '.yobj' : null;
    if (at && openAt) openListed(at);
  });
})();
