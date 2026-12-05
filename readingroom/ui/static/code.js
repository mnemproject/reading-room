// code.js — the CODE VIEW of a book that is a kilai repository.
//
// A codebook carries `/repo/meta/repo.yobj`, refs under `/repo/refs/heads/`, commit yObjs under
// `/repo/commits/`, and the materialized worktree under `/worktrees/<branch>/`. This view reads
// them as a repository: a branch selector, the worktree at the branch tip, a file viewer with
// line numbers, the commit log along the first parent, a commit's change set, and a unified diff
// for any text file between two references.
//
// EVERY READ GOES THROUGH THE ROOM'S OWN API, which resolves index → kuri → store. This script
// never dials the chain (there is no /api/chain call here, and there must never be one: the code
// view opens far more leaves per page than the folder view, and a half-open chain socket would
// wedge all of them), and every byte it shows is addressed BY KURI — the download link is the
// media route's `?kuri=` form, the same one the folder view uses for a record's media.
//
// The folder view stays exactly as it was; this file adds a second surface beside it and a toggle
// that remembers, per book, which one you left open.
(function () {
  var A = window.BROWSE.archive, B = window.BROWSE.book, W = window.rrWindows;
  var $ = function (id) { return document.getElementById(id); };
  var base = '/api/archives/' + encodeURIComponent(A) + '/books/' + encodeURIComponent(B) + '/code';
  var media = '/media/' + encodeURIComponent(A) + '/' + encodeURIComponent(B);
  var VIEWKEY = 'rr-view:' + A + '/' + B;

  // --------------------------------------------------------------- tiny helpers (lifted, not shared:
  // browse.js is an IIFE and exports none of its own — these are the four this view needs)
  function api(path) {
    return fetch(path).then(function (r) {
      return r.text().then(function (t) {
        var j; try { j = JSON.parse(t); } catch (e) { j = { error: t }; }
        return { ok: r.ok, j: j, status: r.status };
      });
    }).catch(function (e) { return { ok: false, j: { error: String(e && e.message || e) }, status: 0 }; });
  }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function fmtSize(n) {
    if (n == null || n === '') return '';
    n = Number(n); if (n < 1024) return n + ' B';
    var u = ['KB', 'MB', 'GB', 'TB'], i = -1;
    do { n /= 1024; i++; } while (n >= 1024 && i < u.length - 1);
    return (n < 10 ? n.toFixed(1) : Math.round(n)) + ' ' + u[i];
  }
  function fmtTime(s) { if (!s) return ''; var d = new Date(s); return isNaN(d) ? String(s) : d.toLocaleString(); }
  // a relative time beside the absolute one (the absolute is the row's title) — a log is read by
  // recency, and an ISO timestamp answers "when exactly", never "how long ago"
  var AGO = [[60, 'second'], [3600, 'minute', 60], [86400, 'hour', 3600],
             [604800, 'day', 86400], [2629800, 'week', 604800],
             [31557600, 'month', 2629800], [Infinity, 'year', 31557600]];
  function ago(s) {
    if (!s) return '';
    var d = new Date(s); if (isNaN(d)) return '';
    var secs = (Date.now() - d.getTime()) / 1000, future = secs < 0, abs = Math.abs(secs);
    for (var i = 0; i < AGO.length; i++) {
      if (abs < AGO[i][0]) {
        var n = Math.max(1, Math.round(abs / (AGO[i][2] || 1)));
        var unit = AGO[i][1] + (n === 1 ? '' : 's');
        return future ? 'in ' + n + ' ' + unit : n + ' ' + unit + ' ago';
      }
    }
    return '';
  }
  // the media route BY CONTENT ADDRESS — a worktree leaf is unsealed server-side and handed back
  // as a download; the name only feeds the disposition
  function downloadUrl(kuri, name) {
    return media + '?kuri=' + encodeURIComponent(kuri) + '&path=' + encodeURIComponent(name || '') + '&download=1';
  }
  // A CODEBOOK LEAF IS NOT ATTESTED ON CHAIN. A full-clone push files the ROOT and the COMMIT as
  // arikuris (the AdHoc channel policy); the individual file leaves under them are not. The address
  // is still the address, so the view shows it as one, with a Copy control and a tooltip saying it
  // is not attested. Roots, commit kuris, signers and channels ARE attested. Data-book leaves are
  // attested too, which is why the folder view is untouched.
  var NOT_ATTESTED = 'content address — codebook leaves are not attested on-chain; ' +
                     'the root and commits are';
  function contentAddress(kuri) {
    var box = el('span', 'kuri-plain');
    var text = el('span', 'mono', kuri.length > 24 ? kuri.slice(0, 21) + '…' : kuri);
    text.title = kuri + ' — ' + NOT_ATTESTED;
    box.appendChild(text);
    var b = el('button', 'copy-kuri', 'Copy'); b.type = 'button'; b.title = 'copy ' + kuri;
    b.addEventListener('click', function () {
      if (!navigator.clipboard) return;
      navigator.clipboard.writeText(kuri).then(function () {
        b.textContent = 'Copied';
        setTimeout(function () { b.textContent = 'Copy'; }, 1200);
      });
    });
    box.appendChild(b);
    return box;
  }
  function say(msg) { var e = $('code-error'); e.hidden = !msg; e.textContent = msg || ''; }
  function busyNode(label) { return window.busy ? window.busy.node(label) : document.createTextNode(label); }

  // --------------------------------------------------------------- state
  var state = { branch: '', path: '/', tab: 'files', logCursor: null, defaultBranch: 'main' };

  // --------------------------------------------------------------- the view toggle
  function applyView(view, remember) {
    var code = view === 'code';
    $('code-view').hidden = !code;
    $('folder-view').hidden = code;
    $('crumbs').hidden = code;
    var tools = $('folder-tools'); if (tools) tools.hidden = code;
    $('viewbar').setAttribute('data-view', view);
    $('view-code').setAttribute('aria-selected', code ? 'true' : 'false');
    $('view-folder').setAttribute('aria-selected', code ? 'false' : 'true');
    if (remember) { try { localStorage.setItem(VIEWKEY, view); } catch (e) {} }
    var url = new URL(location.href); url.searchParams.set('view', view);
    history.replaceState(null, '', url.toString());
    if (code) start();
  }
  $('view-folder').addEventListener('click', function () { applyView('folder', true); });
  $('view-code').addEventListener('click', function () { if (!$('view-code').disabled) applyView('code', true); });
  var histBtn = $('code-book-history');
  if (histBtn) histBtn.addEventListener('click', function () { if (W) W.open('history'); });

  // --------------------------------------------------------------- tabs
  function tab(name) {
    state.tab = name;
    ['files', 'commits', 'compare'].forEach(function (t) {
      $('code-' + t).hidden = t !== name;
      var b = $('code-tab-' + t); b.className = t === name ? 'on' : '';
      b.setAttribute('aria-selected', t === name ? 'true' : 'false');
    });
    if (name === 'commits' && !$('code-log').childNodes.length) loadLog(null);
  }
  $('code-tab-files').addEventListener('click', function () { tab('files'); });
  $('code-tab-commits').addEventListener('click', function () { tab('commits'); });
  $('code-tab-compare').addEventListener('click', function () { tab('compare'); });

  // --------------------------------------------------------------- branches
  var started = false;
  function start() {
    if (started) return; started = true;
    var note = $('code-repo-note'); note.textContent = ''; note.appendChild(busyNode('reading the repository…'));
    api(base + '/branches').then(function (r) {
      note.textContent = '';
      if (!r.ok) { say(r.j.error || 'the repository could not be read'); return; }
      var sel = $('code-branch'); sel.textContent = '';
      state.defaultBranch = r.j.default_branch || 'main';
      (r.j.branches || []).forEach(function (b) {
        var o = el('option', null, b.name + (b.name === state.defaultBranch ? ' (default)' : ''));
        o.value = b.name; sel.appendChild(o);
      });
      // `?refish=` + `?path=` are the code view's DEEP LINK — and they are what a README's
      // relative links point at, so they have to work on a cold load, not only in-page.
      var q = new URLSearchParams(location.search);
      var want = q.get('refish');
      var known = (r.j.branches || []).some(function (b) { return b.name === want; });
      state.branch = known ? want : state.defaultBranch;
      sel.value = state.branch;
      var protectedNames = (r.j.protected_branches || []).join(', ');
      note.textContent = 'kilai ' + (r.j.protocol_version || '?') +
        (protectedNames ? ' · protected: ' + protectedNames : '');
      var path = q.get('path');
      if (path && path.charAt(0) === '/') openPath(path); else loadTree('/');
    });
    $('code-branch').addEventListener('change', function () {
      state.branch = $('code-branch').value;
      $('code-log').textContent = ''; state.logCursor = null; $('code-commit').textContent = '';
      loadTree('/');
      if (state.tab === 'commits') loadLog(null);
    });
  }

  // --------------------------------------------------------------- the worktree
  function crumbs(list) {
    var nav = $('code-crumbs'); nav.textContent = '';
    (list || []).forEach(function (c, i) {
      if (i) nav.appendChild(document.createTextNode(' / '));
      var a = el('a', 'crumb', c.name === '/' ? state.branch : c.name);
      a.href = '#'; a.addEventListener('click', function (ev) { ev.preventDefault(); loadTree(c.path); });
      nav.appendChild(a);
    });
  }
  function loadTree(path) {
    state.path = path;
    $('code-file').hidden = true;
    var body = $('code-rows'); body.textContent = '';
    var wait = el('tr'); var wtd = el('td'); wtd.colSpan = 3; wtd.appendChild(busyNode('reading ' + path + ' …'));
    wait.appendChild(wtd); body.appendChild(wait);
    api(base + '/tree?refish=' + encodeURIComponent(state.branch) + '&path=' + encodeURIComponent(path))
      .then(function (r) {
        body.textContent = '';
        if (!r.ok) { say(r.j.error || 'the worktree could not be read'); return; }
        say('');
        crumbs(r.j.breadcrumbs);
        var rows = r.j.entries || [];
        $('code-empty').hidden = rows.length > 0;
        $('code-empty').textContent = rows.length ? '' : 'nothing at this path in ' + state.branch;
        rows.forEach(function (e) { body.appendChild(treeRow(e)); });
        state.entries = rows;
        siteButton(rows, path);
        showReadme(rows, path);
      });
  }
  // OPEN AS WEBSITE at this branch: a folder of the worktree holding index.html (readingroom/sites.py)
  function siteButton(rows, path) {
    var b = $('code-site'); if (!b) return;
    var has = rows.some(function (e) { return !e.is_folder && e.name === 'index.html'; });
    b.hidden = !has;
    if (!has) return;
    var segs = (path || '/').split('/').filter(Boolean).map(encodeURIComponent);
    b.href = '/site/' + encodeURIComponent(A) + '/' + encodeURIComponent(B) + '/' +
      (segs.length ? segs.join('/') + '/' : '') + '?ref=' + encodeURIComponent(state.branch);
  }
  function treeRow(e) {
    var tr = el('tr', e.is_folder ? 'code-row folder' : 'code-row file');
    var td = el('td', 'code-name');
    var a = el('a', 'code-link', (e.is_folder ? '' : '') + e.name);
    a.href = '#';
    a.addEventListener('click', function (ev) {
      ev.preventDefault();
      if (e.is_folder) loadTree(e.path); else openFile(e);
    });
    td.appendChild(el('span', 'code-glyph', e.is_folder ? '▸' : '·'));
    td.appendChild(a);
    tr.appendChild(td);
    // a folder's ytype is always `/ytypes/list/` — printing "list" beside every folder says
    // nothing and reads as a type the operator should care about
    tr.appendChild(el('td', 'code-type mono', e.is_folder ? ''
      : (e.ytype || '').replace(/^\/ytypes\//, '').replace(/\/$/, '')));
    tr.appendChild(el('td', 'code-size mono', e.is_folder
      ? (e.leaf_count == null ? '' : e.leaf_count + ' leaves') : fmtSize(e.size)));
    return tr;
  }

  // --------------------------------------------------------------- the folder's README
  //
  // Rendered BELOW the listing, the way a repository host does: a README is what the folder says
  // about itself, and making the operator click a file to read it buries the one thing written to
  // be read first. markdown.js does the rendering and escapes everything; the two resolvers below
  // are the only way a README can reach anything, and both are scoped to THIS book.
  function showReadme(rows, dir) {
    var panel = $('code-readme');
    panel.hidden = true;
    $('code-readme-body').textContent = '';
    var MD = window.rrMarkdown;
    if (!MD) return;
    var entry = null;
    for (var i = 0; i < rows.length; i++) {
      if (!rows[i].is_folder && MD.isReadme(rows[i].name)) { entry = rows[i]; break; }
    }
    if (!entry) return;
    panel.hidden = false;
    $('code-readme-name').textContent = entry.name;
    var body = $('code-readme-body');
    body.appendChild(busyNode('reading ' + entry.name + ' …'));
    api(base + '/file?refish=' + encodeURIComponent(state.branch) +
        '&path=' + encodeURIComponent(entry.path)).then(function (r) {
      if (panel.hidden || $('code-readme-name').textContent !== entry.name) return;  // moved on
      body.textContent = '';
      if (!r.ok || !r.j.is_text) {
        body.appendChild(el('p', 'note', (r.j && r.j.error) || 'this README is not readable text'));
        return;
      }
      // THE ONE innerHTML IN THIS VIEW BESIDES THE HIGHLIGHTER, and for the same reason: the
      // renderer escapes every character of the source and writes only its own tags.
      body.innerHTML = MD.render(r.j.text, readmeOptions(dir));
      wireReadmeLinks(body);
    });
  }

  function readmeOptions(dir) {
    // by NAME within the folder we just listed — the listing is the only place we hold a kuri, and
    // a kuri is what the media route reads by. An image deeper in the tree shows its alt text
    // rather than a broken box.
    var byPath = {};
    (state.entries || []).forEach(function (e) { if (!e.is_folder) byPath[e.path] = e; });
    return {
      dir: dir,
      hrefFor: function (path) {
        return location.pathname + '?view=code&refish=' + encodeURIComponent(state.branch) +
               '&path=' + encodeURIComponent(path);
      },
      imgFor: function (path) {
        var e = byPath[path];
        return e && e.kuri ? media + '?kuri=' + encodeURIComponent(e.kuri) +
                             '&path=' + encodeURIComponent(e.name) : null;
      },
      highlight: function (code, lang) {
        var H = window.rrHighlight;
        var named = H && H.languageNamed(lang);
        return named ? H.html(code, '', named) : null;
      },
    };
  }

  // a relative link keeps its href (so it can be copied, opened in a new tab, and reloaded), and
  // a plain click stays in the page
  function wireReadmeLinks(body) {
    Array.prototype.forEach.call(body.querySelectorAll('a[data-code-path]'), function (a) {
      a.addEventListener('click', function (ev) {
        if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.button) return;
        ev.preventDefault();
        openPath(a.getAttribute('data-code-path'));
      });
    });
  }

  /** A worktree path whose kind we do not know: a folder listing, else a file. */
  function openPath(path) {
    api(base + '/tree?refish=' + encodeURIComponent(state.branch) +
        '&path=' + encodeURIComponent(path)).then(function (r) {
      if (r.ok) { loadTree(path); return; }
      openFile({ path: path, name: path.split('/').pop() });
    });
  }

  // --------------------------------------------------------------- one file
  function openFile(entry) {
    // a repository host shows a folder's README on the FOLDER, not over a file you opened
    $('code-readme').hidden = true;
    var box = $('code-file'); box.hidden = false;
    $('code-file-name').textContent = entry.path;
    $('code-file-meta').textContent = '';
    var body = $('code-file-body'); body.textContent = '';
    body.appendChild(busyNode('reading the leaf…'));
    $('code-file-download').href = entry.kuri ? downloadUrl(entry.kuri, entry.name) : '#';
    api(base + '/file?refish=' + encodeURIComponent(state.branch) + '&path=' + encodeURIComponent(entry.path))
      .then(function (r) {
        body.textContent = '';
        if (!r.ok) { body.appendChild(el('p', 'note danger mono', r.j.error || 'unreadable')); return; }
        var f = r.j;
        $('code-file-download').href = downloadUrl(f.kuri, entry.name);
        var meta = $('code-file-meta'); meta.textContent = '';
        meta.appendChild(document.createTextNode(fmtSize(f.size) + (f.is_text ? ' · ' + f.lines + ' lines · ' : ' · ')));
        meta.appendChild(contentAddress(f.kuri));
        if (!f.is_text) {
          body.appendChild(el('p', 'note', f.too_large
            ? 'too large to render here (' + fmtSize(f.size) + ') — download it'
            : 'binary, ' + fmtSize(f.size) + ' — download it'));
          return;
        }
        body.appendChild(codeBlock(f.text, f.path || entry.path));
      });
  }
  // line numbers in their own column so a copy of the code carries no numbers, and the code
  // scrolls HORIZONTALLY inside its own box: wrapping a source file relocates every bug report
  function codeBlock(text, path) {
    var wrap = el('div', 'code-source');
    var raw = String(text).split('\n');
    if (raw.length && raw[raw.length - 1] === '') raw.pop();
    var gutter = el('pre', 'code-gutter mono', raw.map(function (_, i) { return i + 1; }).join('\n'));
    gutter.setAttribute('aria-hidden', 'true');
    var pre = el('pre', 'code-lines mono');
    // SYNTAX COLOUR, LOCALLY: highlight.js is this app's own tokenizer (no CDN, no vendored
    // library). It escapes every chunk it emits — which is why setting innerHTML here is safe,
    // and why it is the ONLY place in this view that does. Without it, plain text.
    var hl = window.rrHighlight;
    if (hl) {
      pre.innerHTML = hl.html(raw.join('\n'), path || '');
      var lang = hl.languageOf(path || '');
      if (lang) pre.setAttribute('data-lang', lang);
    } else {
      pre.textContent = raw.join('\n');
    }
    wrap.appendChild(gutter); wrap.appendChild(pre);
    return wrap;
  }

  // --------------------------------------------------------------- the log
  function loadLog(cursor) {
    var list = $('code-log');
    if (!cursor) list.textContent = '';
    var wait = el('p', 'faint mono'); wait.appendChild(busyNode('walking the commit DAG…')); list.appendChild(wait);
    var q = base + '/log?branch=' + encodeURIComponent(state.branch) + '&limit=25' +
            (cursor ? '&cursor=' + encodeURIComponent(cursor) : '');
    api(q).then(function (r) {
      list.removeChild(wait);
      if (!r.ok) { $('code-log-note').textContent = r.j.error || 'the log could not be read'; return; }
      (r.j.commits || []).forEach(function (c) { list.appendChild(logRow(c)); });
      state.logCursor = r.j.cursor || null;
      $('code-log-more').hidden = !state.logCursor;
      $('code-log-note').textContent = state.logCursor ? '' : 'the root of this branch';
    });
  }
  $('code-log-more').addEventListener('click', function () { if (state.logCursor) loadLog(state.logCursor); });

  function logRow(c) {
    var row = el('div', 'code-commit-row');
    var title = el('div', 'code-commit-title');
    var a = el('a', 'code-link', c.title || '(no message)');
    a.href = '#'; a.addEventListener('click', function (ev) { ev.preventDefault(); showCommit(c.kuri); });
    title.appendChild(a);
    if (c.merge) title.appendChild(el('span', 'chip', 'merge'));
    row.appendChild(title);
    var meta = el('div', 'code-commit-meta mono');
    meta.appendChild(window.chainText.kuri(c.kuri));
    meta.appendChild(document.createTextNode(' · ' + (c.author || 'unknown') + ' · '));
    var t = el('span', null, ago(c.committed_at)); t.title = fmtTime(c.committed_at);
    meta.appendChild(t);
    if (c.files_changed != null) meta.appendChild(document.createTextNode(' · ' + c.files_changed + ' files'));
    row.appendChild(meta);
    return row;
  }

  function showCommit(kuri) {
    var det = $('code-commit'); det.textContent = '';
    det.appendChild(busyNode('reading the commit and diffing its tree…'));
    api(base + '/commit?kuri=' + encodeURIComponent(kuri)).then(function (r) {
      det.textContent = '';
      if (!r.ok) { det.appendChild(el('p', 'note danger mono', r.j.error || 'unreadable')); return; }
      var c = r.j.commit, n = r.j.counts;
      det.appendChild(el('div', 'eyebrow', 'commit'));
      det.appendChild(el('p', 'code-commit-message', c.message || ''));
      var meta = el('p', 'mono faint');
      meta.appendChild(window.chainText.kuri(c.kuri));
      meta.appendChild(document.createTextNode(' · ' + (c.author || '') + ' · ' + fmtTime(c.committed_at) +
        ' · generation ' + (c.generation == null ? '?' : c.generation)));
      det.appendChild(meta);
      det.appendChild(el('p', 'mono faint', r.j.lookup_path));
      det.appendChild(el('div', 'eyebrow', n.files + ' files · +' + n.added + ' ~' + n.modified +
        ' -' + n.removed + (n.renamed ? ' →' + n.renamed : '')));
      det.appendChild(changeList(r.j.changes, r.j.parent_kuri || '', c.kuri));
    });
  }

  var CHIP = { added: 'ok', modified: 'accent', removed: 'danger', renamed: 'pending' };

  // a GitHub-style file list: one chip per change, the path, the size delta, and — for a text
  // file — the unified diff unfolded in place under its own row
  function changeList(changes, fromRefish, toRefish) {
    var box = el('div', 'code-changes');
    (changes || []).forEach(function (ch) {
      var row = el('div', 'code-change');
      var head = el('div', 'code-change-head');
      // the chip wears BOTH the semantic class and the app's existing shared chip token, so a
      // change here reads the same as every other ok / warn / danger chip in the room
      head.appendChild(el('span', 'chip chip-' + ch.change + ' ' + (CHIP[ch.change] || ''), ch.change));
      var name = el('a', 'code-link mono', ch.from_path ? ch.from_path + ' → ' + ch.path : ch.path);
      name.href = '#';
      head.appendChild(name);
      head.appendChild(el('span', 'code-size mono', fmtSize(ch.size) +
        (ch.size_delta ? ' (' + (ch.size_delta > 0 ? '+' : '') + ch.size_delta + ')' : '')));
      row.appendChild(head);
      var out = el('div', 'code-filediff'); out.hidden = true;
      row.appendChild(out);
      name.addEventListener('click', function (ev) {
        ev.preventDefault();
        showFileDiff(out, fromRefish, toRefish,
                     ch.change === 'removed' ? (ch.from_path || ch.path) : ch.path);
      });
      box.appendChild(row);
    });
    return box;
  }

  function showFileDiff(out, fromRefish, toRefish, path) {
    if (!out.hidden) { out.hidden = true; out.textContent = ''; return; }
    out.hidden = false; out.textContent = '';
    out.appendChild(busyNode('diffing ' + path + ' …'));
    var q = base + '/file-diff?path=' + encodeURIComponent(path) +
            '&from_refish=' + encodeURIComponent(fromRefish || '') +
            '&to_refish=' + encodeURIComponent(toRefish || '');
    api(q).then(function (r) {
      out.textContent = '';
      if (!r.ok) { out.appendChild(el('p', 'note danger mono', r.j.error || 'not diffable')); return; }
      if (r.j.binary) {
        out.appendChild(el('p', 'note mono', 'binary, ' + r.j.from_size + ' → ' + r.j.to_size + ' bytes'));
        return;
      }
      out.appendChild(diffBlock(r.j.diff));
    });
  }

  // a unified diff with OLD and NEW line numbers beside every row. The numbers are free: the hunk
  // header already states where each side starts (`@@ -a,b +c,d @@`), so counting down the hunk is
  // arithmetic, not a second read. A row that exists on one side only leaves the other gutter blank
  // — which is how a reader tells an insertion from a change at a glance.
  function diffBlock(unified) {
    var pre = el('pre', 'code-diff mono');
    var oldNo = null, newNo = null;
    String(unified || '').split('\n').forEach(function (line, idx, all) {
      if (idx === all.length - 1 && line === '') return;     // the trailing newline is not a row
      var head = line.charAt(0), cls = '', o = null, nn = null;
      if (line.indexOf('@@') === 0) {
        cls = 'hunk';
        var m = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
        if (m) { oldNo = Number(m[1]); newNo = Number(m[2]); }
      } else if (line.indexOf('\\ No newline') === 0) {
        cls = 'nonl';
      } else if (line.indexOf('---') === 0 || line.indexOf('+++') === 0) {
        cls = 'file';
      } else if (head === '+') {
        cls = 'add'; if (newNo !== null) nn = newNo++;
      } else if (head === '-') {
        cls = 'del'; if (oldNo !== null) o = oldNo++;
      } else if (oldNo !== null) {
        o = oldNo++; nn = newNo++;
      }
      var row = el('span', cls ? 'dl dl-' + cls : 'dl');
      row.appendChild(el('i', 'dn', o == null ? '' : String(o)));
      row.appendChild(el('i', 'dn', nn == null ? '' : String(nn)));
      row.appendChild(el('span', 'dt', line + '\n'));
      pre.appendChild(row);
    });
    return pre;
  }

  // --------------------------------------------------------------- compare
  $('code-compare-form').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var out = $('code-compare-out'); out.textContent = '';
    out.appendChild(busyNode('comparing…'));
    var f = $('code-compare-from').value.trim(), t = $('code-compare-to').value.trim();
    api(base + '/diff?from_refish=' + encodeURIComponent(f) + '&to_refish=' + encodeURIComponent(t))
      .then(function (r) {
        out.textContent = '';
        if (!r.ok) { out.appendChild(el('p', 'note danger mono', r.j.error || 'the comparison failed')); return; }
        var n = r.j.counts;
        out.appendChild(el('div', 'eyebrow', n.files + ' files · +' + n.added + ' ~' + n.modified +
          ' -' + n.removed + (n.renamed ? ' →' + n.renamed : '')));
        out.appendChild(changeList(r.j.changes, f, t));
      });
  });

  // --------------------------------------------------------------- boot
  // the SERVER already chose the view (the served HTML is that surface). A remembered choice in
  // this browser refines it, and an explicit `?view=` in the URL beats both.
  var urlView = new URLSearchParams(location.search).get('view');
  var remembered = null;
  try { remembered = localStorage.getItem(VIEWKEY); } catch (e) {}
  var want = (urlView === 'code' || urlView === 'folder') ? urlView
           : (remembered === 'code' || remembered === 'folder') ? remembered
           : window.BROWSE.view;
  if (want === 'code' && !window.BROWSE.is_codebook) want = 'folder';
  applyView(want, false);
})();
