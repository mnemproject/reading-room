// The feed: commit rows from every book (or one archive's books), newest first, cursor-paged.
// docs/channel-feed-plan.md §4. Each row says who (by name where this room holds the identity), where (archive
// and book), what (the committer's title, the change counts) and when; the records it added or changed are
// shown as a strip: pictures by their thumbnails, video and audio as players, anything else by its label.
// "Since your last visit" is a divider. Opening the page starts a sync in the background: every book's root is
// compared with the one last seen, and only the books that moved are walked.
(function () {
  var A = window.FEED.archive;
  var $ = function (id) { return document.getElementById(id); };
  var base = A ? '/api/archives/' + encodeURIComponent(A) + '/feed' : '/api/feed';
  var cursor = null, lastVisit = null, dividerDrawn = false, sawNewer = false, names = {};

  function parse(r) {
    return r.text().then(function (t) {
      var j; try { j = JSON.parse(t); } catch (e) { j = { error: t }; }
      return { ok: r.ok, j: j };
    });
  }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function chip(text, cls) { return el('span', 'chip' + (cls ? ' ' + cls : ''), text); }
  function shortAddr(a) { a = String(a || ''); return a.length > 14 ? a.slice(0, 6) + '…' + a.slice(-4) : a; }
  function when(iso) {
    var t = Date.parse(iso || ''); if (!t) return iso || '';
    var s = Math.round((Date.now() - t) / 1000);
    if (s < 90) return 'just now'; if (s < 5400) return Math.round(s / 60) + ' min ago';
    if (s < 129600) return Math.round(s / 3600) + ' h ago'; if (s < 2592000) return Math.round(s / 86400) + ' days ago';
    return String(iso).slice(0, 10);
  }
  function kuriFromYpath(yp) { var m = /\/blake3\/[0-9a-f]{2}\/[0-9a-f]{2}\/([0-9a-f]{64})\.[a-z0-9]+$/i.exec(yp || ''); return m ? 'blake3://' + m[1].toLowerCase() : null; }
  function mediaUrl(row, kuri, mime, name) {
    return '/media/' + encodeURIComponent(row.archive) + '/' + encodeURIComponent(row.book) + '?kuri=' +
      encodeURIComponent(kuri) + '&path=' + encodeURIComponent(name || '') + (mime ? '&type_hint=' + encodeURIComponent(mime) : '');
  }
  function folderOf(p) { p = String(p || '/'); var i = p.lastIndexOf('/'); return i > 0 ? p.slice(0, i) : '/'; }
  function browseUrl(row, path) {
    return '/browse/' + encodeURIComponent(row.archive) + '/' + encodeURIComponent(row.book) + '?folder=' + encodeURIComponent(folderOf(path));
  }

  // ---- the media strip: the row's added/modified records, read in one batch when the row comes into view
  function tileFor(row, doc, rec) {
    var name = String(doc.path || '').split('/').pop().replace(/\.yobj$/, '');
    var label = String((rec && (rec.label || rec.name)) || name);
    var src = (rec && rec.source) || {}, mime = String(src.mime_type || '').toLowerCase();
    var thumb = kuriFromYpath(rec && rec.thumbnail && rec.thumbnail.ypath);
    var body = kuriFromYpath(src.ypath);
    if (body && (mime.indexOf('video/') === 0 || mime.indexOf('audio/') === 0)) {
      var box = el('div', 'tile wide');
      var player = document.createElement(mime.indexOf('video/') === 0 ? 'video' : 'audio');
      player.controls = true; player.preload = 'none';
      if (thumb && player.tagName === 'VIDEO') player.poster = mediaUrl(row, thumb, 'image/jpeg', 'thumbnail.jpg');
      player.src = mediaUrl(row, body, mime, name);
      box.appendChild(player);
      var cap = el('a', null, label); cap.href = browseUrl(row, doc.path); box.appendChild(cap);
      return box;
    }
    var link = el('a', 'tile'); link.href = browseUrl(row, doc.path);
    if (thumb) {
      var img = document.createElement('img'); img.alt = label; img.loading = 'lazy';
      img.src = mediaUrl(row, thumb, 'image/jpeg', 'thumbnail.jpg');
      link.appendChild(img);
    }
    link.appendChild(el('span', null, label));
    return link;
  }
  function loadStrip(row, strip) {
    var docs = row.documents || [];
    if (!docs.length) return;
    var fd = new FormData();
    fd.append('kuris', docs.map(function (d) { return d.kuri; }).filter(Boolean).join('\n'));
    function draw(recs) {
      strip.textContent = '';
      docs.forEach(function (d) { strip.appendChild(tileFor(row, d, recs[d.kuri])); });
      var total = ((row.changes || {}).added || 0) + ((row.changes || {}).modified || 0);
      if (total > docs.length) strip.appendChild(el('span', 'more mono', '+ ' + (total - docs.length) + ' more'));
    }
    fetch('/api/archives/' + encodeURIComponent(row.archive) + '/books/' + encodeURIComponent(row.book) + '/records',
          { method: 'POST', body: fd }).then(parse).then(function (r) {
      draw((r.ok && r.j.records) || {});
    }).catch(function () { draw({}); });
  }
  var seen = ('IntersectionObserver' in window) ? new IntersectionObserver(function (entries) {
    entries.forEach(function (e) {
      if (!e.isIntersecting) return;
      seen.unobserve(e.target);
      var job = e.target._feedJob; if (job) { e.target._feedJob = null; job(); }
    });
  }, { rootMargin: '400px' }) : null;

  function renderRow(row) {
    var box = el('div', 'feed-row');
    var who = row.signer ? (names[row.signer] || shortAddr(row.signer)) : 'unsigned';
    var head = el('div');
    head.appendChild(el('span', 'who', who));
    head.appendChild(document.createTextNode(' · '));
    var where = el('a', null, (A ? '' : row.archive + ' / ') + (row.book_label || row.book));
    where.href = '/browse/' + encodeURIComponent(row.archive) + '/' + encodeURIComponent(row.book);
    head.appendChild(where);
    head.appendChild(document.createTextNode(' · ' + when(row.committed_at)));
    box.appendChild(head);
    box.appendChild(el('div', 'title', row.title || '(no message)'));
    var meta = el('div', 'meta mono');
    Object.keys(row.changes || {}).forEach(function (k) {
      meta.appendChild(chip(row.changes[k] + ' ' + k, k === 'removed' ? 'danger' : k === 'modified' ? 'warn' : 'ok'));
      meta.appendChild(document.createTextNode(' '));
    });
    meta.appendChild(document.createTextNode('seq ' + row.seq + ' · ch' + row.channel + ' · '));
    if (row.kuri && window.chainText) meta.appendChild(window.chainText.kuri(row.kuri, row.channel));
    if (row.signer && window.chainText) { meta.appendChild(document.createTextNode(' · ')); meta.appendChild(window.chainText.address(String(row.signer))); }
    if (row.size_delta) meta.appendChild(document.createTextNode(' · ' + (row.size_delta >= 0 ? '+' : '') + row.size_delta + ' B'));
    box.appendChild(meta);
    if ((row.documents || []).length) {
      var strip = el('div', 'feed-media');
      strip.appendChild(el('span', 'mono', 'reading ' + row.documents.length + ' record(s)…'));
      box.appendChild(strip);
      var job = function () { loadStrip(row, strip); };
      if (seen) { box._feedJob = job; seen.observe(box); } else job();
    }
    return box;
  }

  var inFlight = false;
  function load(append) {
    if (inFlight) return Promise.resolve();
    inFlight = true;
    window.busy.on($('more'), 'reading…');
    if (!append) { var rows0 = $('rows'); rows0.textContent = ''; rows0.appendChild(window.busy.node('reading the commit rows…')); dividerDrawn = false; sawNewer = false; }
    function done() { inFlight = false; window.busy.off($('more')); }
    var q = (cursor && append) ? '?cursor=' + encodeURIComponent(cursor) : '?visit=' + (lastVisit === null ? 1 : 0);
    return fetch(base + q).then(parse).then(function (r) {
      done();
      var rows = $('rows');
      if (!append) rows.textContent = '';
      if (!r.ok) { $('feed-note').textContent = r.j.error || 'error'; return; }
      if (r.j.last_visit !== undefined) { lastVisit = r.j.last_visit || ''; names = r.j.names || {}; }
      if (!append && !r.j.rows.length) rows.appendChild(el('p', 'empty', 'No commits read yet. The sync above fills this in.'));
      r.j.rows.forEach(function (row) {
        if (lastVisit && !dividerDrawn && row.committed_at) {
          if (row.committed_at > lastVisit) sawNewer = true;
          else {
            rows.appendChild(el('div', 'feed-divider', sawNewer
              ? 'new since your last visit (' + when(lastVisit) + ') ↑'
              : 'nothing new since your last visit (' + when(lastVisit) + ')'));
            dividerDrawn = true;
          }
        }
        rows.appendChild(renderRow(row));
      });
      cursor = r.j.next_cursor;
      $('more').hidden = !cursor;
    }).catch(function (e) {
      done();
      if (!append) $('rows').textContent = '';
      $('feed-note').textContent = String((e && e.message) || e);
    });
  }

  // ---- sync: one background pass over every archive; the lines under the button say how far it got
  function showSync(s) {
    var box = $('sync'); box.hidden = false; box.textContent = '';
    var arch = s.archives || {};
    Object.keys(arch).forEach(function (a) {
      if (A && a !== A) return;
      var e = arch[a], text = a + ': ';
      if (e.state === 'done') {
        var books = e.books || {}, moved = 0, same = 0, empty = 0, other = 0;
        Object.keys(books).forEach(function (b) {
          var v = String(books[b]);
          if (v === 'unchanged') same++; else if (/new commit/.test(v)) moved++;
          else if (v === 'no commits' || /^skipped/.test(v)) empty++; else other++;
        });
        text += (e.new_rows || 0) + ' new · ' + moved + ' book(s) moved, ' + same + ' up to date' +
          (empty ? ', ' + empty + ' empty or not held' : '') + (other ? ', ' + other + ' not read' : '');
      } else if (e.state === 'error') text += 'not read (' + e.error + ')';
      else if (e.state === 'reading') text += 'reading… ' + Object.keys(e.books || {}).length + ' book(s) checked';
      else text += e.state + '…';
      box.appendChild(el('span', 'sync-line', text));
    });
    if (!s.running && s.finished_at) box.appendChild(el('span', 'sync-line', 'synced ' + new Date(s.finished_at * 1000).toLocaleTimeString()));
  }
  var watching = false;
  function watch() {
    if (watching) return; watching = true;
    (function tick() {
      fetch('/api/feed/sync').then(parse).then(function (r) {
        if (!r.ok) { watching = false; window.busy.off($('poll')); return; }
        showSync(r.j);
        if (r.j.running) setTimeout(tick, 2500);
        else { watching = false; window.busy.off($('poll')); $('feed-note').textContent = (r.j.new_rows || 0) + ' new'; load(false); }
      }).catch(function () { watching = false; window.busy.off($('poll')); });
    })();
  }
  function sync() {
    if (watching) return;
    $('feed-note').textContent = '';
    window.busy.on($('poll'), 'checking every book…');
    fetch('/api/feed/sync', { method: 'POST' }).then(parse).then(function (r) {
      if (!r.ok) { window.busy.off($('poll')); $('feed-note').textContent = r.j.error || 'error'; return; }
      showSync(r.j); watch();
    }).catch(function (e) { window.busy.off($('poll')); $('feed-note').textContent = String((e && e.message) || e); });
  }

  $('poll').addEventListener('click', sync);
  $('more').addEventListener('click', function () { load(true); });
  load(false).then(sync);
})();
