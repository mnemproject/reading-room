// A book's files, inside the front page. One folder at a time (GET …/front/folder: the index is asked only for a folder
// that is new or changed), and a file in its viewer: picture, sound, film, PDF, text, markdown, terminal output, or the
// record itself. Everything a file or a record says goes into the page as TEXT; only markdown.js and highlight.js, which
// escape every character, write markup. The full book page has the rest (upload, share, link, edit).
(function () {
  'use strict';
  var F = window.rrFront, el = F.el, enc = encodeURIComponent;
  var IMG = ['png', 'jpg', 'jpeg', 'gif', 'webp', 'avif'], VID = ['mp4', 'webm', 'mov', 'm4v'], AUD = ['mp3', 'wav', 'ogg', 'm4a', 'flac', 'opus', 'aac'];
  var MOST_TEXT = 2 * 1024 * 1024;

  function norm(p) { return '/' + String(p || '').replace(/^\/+|\/+$/g, ''); }
  function up(p) { p = norm(p); return p.slice(0, p.lastIndexOf('/')) || '/'; }
  function base(p) { return norm(p).split('/').pop(); }
  function plain(p) { return base(p).replace(/\.yobj$/i, ''); }
  function ext(p) { var b = plain(p), i = b.lastIndexOf('.'); return i > 0 ? b.slice(i + 1).toLowerCase() : ''; }
  function size(n) {
    if (n == null) return '';
    var u = ['B', 'KB', 'MB', 'GB', 'TB'], i = 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return (i && n < 10 ? n.toFixed(1) : Math.round(n)) + ' ' + u[i];
  }
  // what opens a file: by the type its record states, else by its name
  function kindOf(path, mime) {
    var m = String(mime || '').toLowerCase().split(';')[0].trim(), x = ext(path);
    if (m && m !== 'application/octet-stream') {
      if (['image/png', 'image/jpeg', 'image/gif', 'image/webp', 'image/avif'].indexOf(m) >= 0) return 'image';
      if (m.indexOf('video/') === 0) return 'video';
      if (m.indexOf('audio/') === 0) return 'audio';
      if (m === 'application/pdf') return 'pdf';
      if (m === 'application/x-asciicast') return 'terminal';
      if (m === 'text/markdown' || m === 'text/x-markdown') return 'markdown';
      if (m === 'text/plain' || m === 'text/csv') return /^(md|markdown|mdown|mkd)$/.test(x) ? 'markdown' : 'text';
      if (m.indexOf('image/') === 0) return null;
    }
    if (IMG.indexOf(x) >= 0) return 'image';
    if (VID.indexOf(x) >= 0) return 'video';
    if (AUD.indexOf(x) >= 0) return 'audio';
    if (x === 'pdf') return 'pdf';
    if (x === 'cast') return 'terminal';
    if (/^(md|markdown|mdown|mkd)$/.test(x)) return 'markdown';
    if (['txt', 'csv', 'log', 'json', 'ytype'].indexOf(x) >= 0 || (window.rrHighlight && window.rrHighlight.languageOf(plain(path)))) return 'text';
    return null;
  }
  // the file a record points at, if any
  function contentOf(rec, book) {
    var s = rec && typeof rec.source === 'object' ? rec.source : null;
    if (!s || !(s.ypath || s.kuri)) return null;
    var yp = String(s.ypath || ''), m = /\/blake3\/[0-9a-f]{2}\/[0-9a-f]{2}\/([0-9a-f]{64})\.[a-z0-9]+$/i.exec(yp);
    return { kuri: s.kuri || (m ? 'blake3://' + m[1].toLowerCase() : null), path: yp.indexOf('/' + book + '/') === 0 ? yp.slice(book.length + 1) : yp,
             mime: s.mime_type || rec.mime_type || '' };
  }
  // `leaf`: a file's own address in its list; `kuri`: the address of the file a record points at
  function mediaUrl(book, c, download) {
    var q = c.leaf ? 'path=' + enc(c.path) + '&leaf=' + enc(c.leaf) : c.kuri ? 'kuri=' + enc(c.kuri) + '&path=' + enc(c.name || '') : 'path=' + enc(c.path);
    return '/media/' + enc(F.archive()) + '/' + enc(book) + '?' + q + (c.mime ? '&type_hint=' + enc(c.mime) : '') + (download ? '&download=1' : '');
  }

  var turn = 0;           // which opening the page waits for: a slower one before it does not draw over it
  F.bookFiles = function (host, book) {
    var at = F.at(), root = book.root;
    if (at.file) file(host, book, norm(at.file)); else folder(host, book, norm(at.folder), 1);
    // the person's Refresh: the open folder is asked for again, when news of the book did not do it already
    F.reread = function () { if (!at.file) folder(host, book, norm(at.folder), +host.dataset.pages || 1); };
    // news of this book while it is open: the list is read again, a file being read is left alone
    F.filesView = function (now) {
      if (now.root === root && now.unsaved === book.unsaved) return;
      root = now.root; book = now;
      if (!at.file) folder(host, book, norm(at.folder), +host.dataset.pages || 1);
    };
  };

  // ---------------------------------------------------------------- a folder
  // `pages`: how many pages of it to show, so that news does not close what "Show more" opened
  function folder(host, book, path, pages) {
    var fresh = F.fresh; F.fresh = false;
    var mine = ++turn, wait = el('div', { 'aria-busy': 'true' }, [window.busy.node('Opening…')]);
    if (!host.firstChild) host.appendChild(wait);
    page(book, path, null, fresh).then(function (r) {
      if (mine !== turn) return;
      var held = host.contains(document.activeElement) ? document.activeElement.dataset.key : null;       // the keyboard stays on its row
      host.textContent = ''; host.dataset.pages = 1;
      if (!r.ok) {
        host.appendChild(el('p', { class: 'note danger', text: 'This folder could not be read: ' + r.j.error }));
        host.appendChild(el('p', {}, [F.button('Try again', function () { host.textContent = ''; folder(host, book, path, 1); })]));
        return;
      }
      var list = el('ul', { class: 'f-rows' }), d = r.j;
      if (d.stale) host.appendChild(old());
      host.appendChild(list);
      if (path !== '/') list.appendChild(el('li', {}, [F.link(to(book, { folder: up(path) === '/' ? null : up(path) }), { class: 'name' }, [glyph('↑'), 'Up'])]));
      waiting(list, book, d);
      var unread = F.view().waiting.unsaved.some(function (u) { return u.book === book.uuid && u.readable === false; });
      var others = unread ? 0 : book.unsaved - (d.unsaved || []).length;
      if (others > 0) host.appendChild(el('p', { class: 'note' }, [el('a', { href: '/review/' + enc(F.archive()) + '/' + enc(book.uuid), text: others + (others === 1 ? ' file' : ' files') }), ' not saved yet in other folders of this book.']));
      rows(list, book, d.entries);
      if (!d.entries.length && !(d.unsaved || []).length) {
        host.appendChild(el('p', { class: 'note', text: d.state === 'none' ? 'Nothing has been saved in this book yet.'
          : d.state === 'known' ? 'Nothing here.' : 'The index does not list this book’s files now.' }));
      }
      more(host, list, book, path, d.next_cursor, (pages || 1) - 1, mine, fresh);
      var row = held && list.querySelector('[data-key="' + window.CSS.escape(held) + '"]');
      if (row) row.focus({ preventScroll: true });
    });
  }
  function old() { return el('p', { class: 'f-notice', text: 'The index did not answer, so this is the list from before.' }); }
  function page(book, path, cursor, fresh) {
    return F.api('/front/folder?book=' + enc(book.uuid) + '&folder=' + enc(path) + (cursor ? '&cursor=' + enc(cursor) : '') + (fresh ? '&fresh=1' : ''));
  }
  function more(host, list, book, path, cursor, now, mine, fresh) {
    if (!cursor) return;
    var p = el('p'), note = el('span', { class: 'note danger' }), b = F.button('Show more', next);
    function next() {
      window.busy.wrap(b, page(book, path, cursor, fresh)).then(function (r) {
        if (mine !== turn) return;
        if (!r.ok) { note.textContent = ' ' + r.j.error; return; }
        p.remove();
        host.dataset.pages = +host.dataset.pages + 1;
        if (r.j.stale && !host.querySelector('.f-notice')) host.insertBefore(old(), host.firstChild);
        rows(list, book, r.j.entries);
        more(host, list, book, path, r.j.next_cursor, now - 1, mine, fresh);
      });
    }
    p.appendChild(b); p.appendChild(note); host.appendChild(p);
    if (now > 0) next();
  }
  function to(book, more) { return Object.assign({ path: F.at().path, book: book.uuid }, more); }
  function glyph(t) { return el('span', { class: 'glyph', 'aria-hidden': 'true', text: t }); }
  function rows(list, book, entries) {
    entries.slice().sort(function (a, b) { return (b.is_folder ? 1 : 0) - (a.is_folder ? 1 : 0); }).forEach(function (e) {
      var p = norm(e.path), type = String(e.ytype || '').replace(/^\/ytypes\//, '').replace(/\/$/, '');
      list.appendChild(el('li', {}, [
        F.link(to(book, e.is_folder ? { folder: p } : { folder: up(p) === '/' ? null : up(p), file: p }), { class: 'name', 'data-key': 'f' + p }, [glyph(e.is_folder ? '▸' : '·'), e.is_folder || twin(entries, p) ? base(p) : plain(p)]),
        el('span', { class: 'state', text: e.is_folder ? '' : /\.yobj$/i.test(p) ? (type && type !== 'document' ? type.replace(/_/g, ' ') : '') : size(e.size) })]));
    });
  }
  // a file beside a record of the same name: both are shown in full, or nobody could tell them apart
  function twin(entries, p) { return /\.yobj$/i.test(p) && entries.some(function (x) { return norm(x.path) + '.yobj' === p; }); }
  // staged on this computer and not in the archive yet: said apart, and opened in the workspace, which can undo them
  function waiting(list, book, d) {
    (d.unsaved || []).forEach(function (w) {
      var gone = /^(delete|remove)/.test(String(w.kind));
      list.appendChild(el('li', {}, [
        el('a', { class: 'name', href: '/browse/' + enc(F.archive()) + '/' + enc(book.uuid) + '?folder=' + enc(d.folder === '/' ? '/' : d.folder + '/') + '&select=' + enc(w.path) }, [glyph('+'), plain(w.path)]),
        el('span', { class: 'state unsaved', text: gone ? 'Will be removed' : 'Not saved yet' })]));
    });
  }

  // ---------------------------------------------------------------- a file
  function file(host, book, path) {
    var box = el('div', { class: 'f-file' }, [window.busy.node('Opening…')]), full = '/browse/' + enc(F.archive()) + '/' + enc(book.uuid) +
      '?folder=' + enc(up(path) === '/' ? '/' : up(path) + '/') + '&select=' + enc(path) + '&open=1';
    host.appendChild(box);
    turn++;
    var listed = [];                // the entries of the folder it is in: they say each file's address
    function show(node, c) {
      var bar = el('div', { class: 'bar' }, [F.link(to(book, { folder: up(path) === '/' ? null : up(path) }), { class: 'btn secondary' }, ['Back to the folder'])]);
      box.textContent = ''; box.appendChild(bar);
      if (c) bar.appendChild(el('a', { class: 'btn secondary', href: mediaUrl(book.uuid, c, true), text: 'Download' }));
      bar.appendChild(el('a', { class: 'btn secondary', href: full, text: 'Open in the full workspace' }));
      box.appendChild(node);
    }
    function fail(why) { show(el('p', { class: 'note danger', text: 'This file could not be opened: ' + why })); }
    // its address from the list it is in (kept here already), so nothing has to walk the book for it
    find(path).then(function (e) {
      if (!box.isConnected) return;         // the person left
      if (e && e.is_folder) { if (box.isConnected) F.go(to(book, { folder: path }), 'replace'); return; }
      if (e) path = norm(e.path);           // a link may name the file while the book has its record
      var kuri = e && e.kuri;
      if (!/\.yobj$/i.test(path)) { show2({ leaf: kuri, path: path, name: base(path), mime: '' }, null); return; }
      F.api('/books/' + enc(book.uuid) + '/record?path=' + enc(path) + (kuri ? '&kuri=' + enc(kuri) : '')).then(function (x) {
        if (!x.ok) return fail(x.j.error);
        var c = contentOf(x.j, book.uuid);
        if (c) { c.name = plain(path); show2(c, x.j); } else show(record(x.j));
      });
    });
    // the entry of a path, or of its record, in the list of the folder it is in: as many pages as it takes to find it
    function find(p) {
      var hit = null, been = {};
      function look(cursor) {
        been[cursor || ''] = true;
        return page(book, up(p), cursor).then(function (r) {
          var got = (r.ok && r.j.entries) || [];
          listed = listed.concat(got);
          got.forEach(function (x) { var q = norm(x.path); if (q === p) hit = x; else if (q === p + '.yobj' && !hit) hit = x; });
          return (hit && norm(hit.path) === p) || !r.ok || !r.j.next_cursor || been[r.j.next_cursor] || !box.isConnected ? hit : look(r.j.next_cursor);
        });
      }
      return look(null);
    }
    function show2(c, rec) {
      var kind = kindOf(c.name, c.mime), url = mediaUrl(book.uuid, c), node;
      if (kind === 'image') node = el('img', { alt: (rec && rec.label) || c.name });
      else if (kind === 'video' || kind === 'audio') { node = el(kind, { controls: true, preload: 'metadata' }); }
      else if (kind === 'pdf') node = el('iframe', { title: c.name });
      else if (!kind) node = el('p', { class: 'note', text: 'This type of file cannot be shown here. Download it to open it on your computer.' });
      if (node) {
        var whole = rec ? el('div', {}, [node, about(rec)]) : node;
        // one byte first, so that a refusal is said in words and not drawn as a broken picture or a page of code
        (kind ? read(url, 1) : Promise.resolve()).then(function () {
          if (kind) node.addEventListener('error', function () { if (box.contains(node)) { fail('this browser cannot show it. Download it to open it on your computer.'); } });
          if (kind) node.src = url;         // after the listener: a damaged picture may fail at once
          show(whole, c);
        }).catch(function (e) { fail(e.message); });
        return;
      }
      read(url, MOST_TEXT).then(function (t) {
        var parts = [t.cut ? el('p', { class: 'note', text: 'Only the beginning is shown. Download it to read all of it.' }) : null, words(kind, t.text, c)];
        show(el('div', {}, rec ? parts.concat(about(rec)) : parts), c);
      }).catch(function (e) { fail(e.message); });
    }
    // a file's text; a refusal rejects with the room's reason, and `missing` when the file is not in the book
    // `most`: only that many bytes of it, as {text, cut}
    function read(u, most) {
      return fetch(u, most ? { headers: { Range: 'bytes=0-' + (most - 1) } } : {}).then(function (r) {
        return r.text().then(function (t) {
          if (r.status === 416) return { text: '', cut: false };       // an empty file has no first byte
          if (r.ok) return !most ? t : { text: t, cut: +(/\/(\d+)$/.exec(r.headers.get('Content-Range') || '') || [0, 0])[1] > most };
          var j = null; try { j = JSON.parse(t); } catch (x) { /* an error page */ }
          var e = new Error((j && j.error) || 'the room answered HTTP ' + r.status);
          e.status = r.status; e.missing = r.status === 404 || (r.status === 409 && /^NotInTree/.test(e.message));
          throw e;
        });
      });
    }
    function words(kind, t, c) {
      if (kind === 'markdown') {
        var md = el('div', { class: 'markdown' });
        md.innerHTML = window.rrMarkdown.render(t, { dir: up(path), hrefFor: href, imgFor: image });
        pictures(md);
        md.addEventListener('click', function (ev) {
          var a = ev.target.closest && ev.target.closest('a[data-code-path]');
          if (!a || ev.metaKey || ev.ctrlKey || ev.shiftKey) return;
          ev.preventDefault(); openPath(a.getAttribute('data-code-path'));
        });
        return md;
      }
      if (kind === 'terminal') {
        var p = window.terminal.parse(t), n = p.error ? null : window.terminal.render(p);
        if (n) return n;
      }
      var pre = el('pre', { class: 'mono' });
      if (kind === 'text' && t.length < 200000 && window.rrHighlight.languageOf(c.name)) pre.innerHTML = window.rrHighlight.lines(t, c.name).join('\n');
      else pre.textContent = t;
      return pre;
    }
    // a document's picture: a file of this folder's list by its address; an upload is a record, whose own file is asked for
    // when the document is on the page (only a picture the list names is drawn at all)
    function image(p) {
      p = norm(p);
      var hit = listed.filter(function (x) { return !x.is_folder && norm(x.path) === p; })[0];
      if (hit) return mediaUrl(book.uuid, { leaf: hit.kuri, path: p });
      return up(p) === up(path) && listed.some(function (x) { return norm(x.path) === p + '.yobj'; }) ? '#record:' + enc(p + '.yobj') : null;
    }
    function pictures(md) {
      Array.prototype.forEach.call(md.querySelectorAll('img'), function (img) {
        var m = /^#record:(.*)$/.exec(img.getAttribute('src') || '');
        if (!m) return;
        var p = decodeURIComponent(m[1]), e = listed.filter(function (x) { return norm(x.path) === p; })[0];
        img.removeAttribute('src');
        F.api('/books/' + enc(book.uuid) + '/record?path=' + enc(p) + '&kuri=' + enc(e.kuri)).then(function (x) {
          var c = x.ok ? contentOf(x.j, book.uuid) : null;
          if (c) { c.name = plain(p); img.src = mediaUrl(book.uuid, c); } else img.alt = (img.alt || plain(p)) + ' (this picture could not be read)';
        });
      });
    }
    function record(rec) {
      return window.rrReading.render(document, rec, { bookHref: function (p) { return href(inBook(p)); }, openBookPath: function (p) { openPath(inBook(p)); },
        openMetarium: function (h) { location.href = h; }, recordPath: path, readLeaf: function (p) { return read(mediaUrl(book.uuid, { path: inBook(p), mime: '' })); } });
    }
    function about(rec) {
      return el('details', { class: 'f-details' }, [el('summary', { text: 'Record' }), rec.description ? el('p', { text: String(rec.description) }) : null, window.chainText.jsonNode(rec)]);
    }
    function inBook(p) { p = norm(p); return p.indexOf('/' + book.uuid + '/') === 0 ? p.slice(book.uuid.length + 1) : p; }
    function href(p) { p = norm(p); return window.rrFrontModel.href(F.archive(), to(book, { folder: up(p) === '/' ? null : up(p), file: p })); }
    // a link in a document may name the file or its record, or a folder: the list it is in says which
    function openPath(p) {
      p = norm(p);
      find(p).then(function (hit) {
        if (!box.isConnected) return;               // the person went somewhere else meanwhile
        var q = hit ? norm(hit.path) : p;
        F.go(to(book, hit && hit.is_folder ? { folder: q } : { folder: up(q) === '/' ? null : up(q), file: q }));
      });
    }
  }
})();
