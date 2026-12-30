// The commit-summary review: simple rows, advanced expansion, approve -> receipt.
(function () {
  var A = window.REVIEW.archive, B = window.REVIEW.book;
  var $ = function (id) { return document.getElementById(id); };
  var base = '/api/archives/' + encodeURIComponent(A) + '/books/' + encodeURIComponent(B);

  function parse(r) {
    return r.text().then(function (t) {
      var j; try { j = JSON.parse(t); } catch (e) { j = { error: t }; }
      return { ok: r.ok, j: j };
    });
  }
  function showError(m) { var e = $('stage-error'); e.textContent = m || ''; e.hidden = !m; }

  // ---- WHAT IS BEING SIGNED: each staged row opens to its content (and, when it changes a file at the
  //      head, the line diff). Every string from the file goes in through textContent, or through
  //      markdown.js, which escapes everything; an image loads through the room's by-kuri media route.
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  function human(n) {
    if (n == null) return '?';
    if (n < 1024) return n + ' bytes';
    if (n < 1048576) return (n / 1024).toFixed(1) + ' KB (' + n + ' bytes)';
    return (n / 1048576).toFixed(1) + ' MB (' + n + ' bytes)';
  }
  function mediaUrl(kuri, mime, name, download) {
    return '/media/' + encodeURIComponent(A) + '/' + encodeURIComponent(B) + '?kuri=' + encodeURIComponent(kuri) +
      '&path=' + encodeURIComponent(name || '') + (mime ? '&type_hint=' + encodeURIComponent(mime) : '') +
      (download ? '&download=1' : '');
  }
  function diffNode(lines) {
    var pre = el('pre', 'code-diff mono');
    var o = 0, n = 0;
    lines.forEach(function (ln) {
      var cls = 'dl', a = '', b = '';
      var m = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(ln);
      if (ln.indexOf('---') === 0 || ln.indexOf('+++') === 0) cls += ' dl-file';
      else if (m) { cls += ' dl-hunk'; o = +m[1]; n = +m[2]; }
      else if (ln.charAt(0) === '+') { cls += ' dl-add'; b = n++; }
      else if (ln.charAt(0) === '-') { cls += ' dl-del'; a = o++; }
      else if (ln.charAt(0) === ' ') { a = o++; b = n++; }
      else cls += ' dl-nonl';
      var row = el('span', cls);
      row.appendChild(el('i', 'dn', String(a)));
      row.appendChild(el('i', 'dn', String(b)));
      row.appendChild(document.createTextNode(ln));
      pre.appendChild(row);
    });
    return pre;
  }
  function textNode(c) {
    var wrap = el('div');
    var isMd = /\.(md|markdown|mdown|mkd)$/i.test(c.name || '') || /markdown/.test(c.mime || '');
    if (isMd && window.rrMarkdown) {
      var shown = el('div', 'review-md');
      shown.innerHTML = window.rrMarkdown.render(c.text || '', {});   // escapes every character it emits
      var src = el('pre', 'review-text mono', c.text || '');
      src.hidden = true;
      var tog = el('button', 'secondary', 'show source');
      tog.addEventListener('click', function () {
        src.hidden = !src.hidden; shown.hidden = !src.hidden;
        tog.textContent = src.hidden ? 'show source' : 'show rendered';
      });
      wrap.appendChild(tog); wrap.appendChild(shown); wrap.appendChild(src);
    } else {
      wrap.appendChild(el('pre', 'review-text mono', c.text || ''));
    }
    if (c.truncated) {
      wrap.appendChild(el('p', 'faint mono', 'truncated — showing the first ' + c.shown_chars +
                          ' characters of ' + human(c.size) + '.'));
    }
    return wrap;
  }
  function contentNode(c) {
    var box = el('div', 'review-content');
    var meta = (c.change === 'removed' ? 'removing: ' : '') + (c.name || c.path) + ' · ' + (c.mime || '?') + ' · ' + human(c.size);
    box.appendChild(el('p', 'mono faint', meta));
    if (c.change === 'removed' && !c.kind) {
      box.appendChild(el('p', 'mono', 'the version at the head could not be read.'));
      return box;
    }
    if (c.change === 'modified') {
      if (c.diff) {
        box.appendChild(el('h3', 'review-h', 'what changes (head → staged)' + (c.diff_truncated ? ' — over the first ' + human(1000000) + ' of each side' : '')));
        box.appendChild(c.diff.length ? diffNode(c.diff) : el('p', 'mono', 'no line differs.'));
      } else if (c.same_bytes) {
        box.appendChild(el('p', 'mono', 'the file\'s bytes are unchanged — only its record changes.'));
      } else if (c.head) {
        box.appendChild(el('p', 'mono', 'replaces the head version (' + (c.head.mime || '?') + ', ' + human(c.head.size) + ').'));
      }
      if (c.record_diff && c.record_diff.length) {
        // beside a content diff the record's changes are mostly its consequences (the new address, the
        // size), so they fold; when only the record changed, they ARE the change and stay open
        var rd = el('details');
        rd.open = !c.diff;
        rd.appendChild(el('summary', 'mono', 'record changes' + (c.diff ? ' (the new address, size, …)' : '')));
        rd.appendChild(diffNode(c.record_diff));
        box.appendChild(rd);
      }
    }
    var body = el('details');
    body.open = !(c.change === 'modified' && (c.diff || c.same_bytes));
    body.appendChild(el('summary', 'mono', c.change === 'removed' ? 'the file being removed' : 'the staged file'));
    if (c.kind === 'text') body.appendChild(textNode(c));
    else if (c.kind === 'image' && c.media_kuri) {
      var img = el('img', 'review-img'); img.alt = c.name || ''; img.loading = 'lazy';
      img.src = mediaUrl(c.media_kuri, c.mime, c.name);
      body.appendChild(img);
    } else {
      var p = el('p', 'mono', 'binary, ' + human(c.size) + ', ' + (c.mime || 'unknown type') + ' · ');
      var a = el('a', null, 'download');
      a.href = c.media_kuri ? mediaUrl(c.media_kuri, c.mime, c.name, true)
        : '/media/' + encodeURIComponent(A) + '/' + encodeURIComponent(B) + '?path=' + encodeURIComponent(c.path) + '&download=1';
      p.appendChild(a); body.appendChild(p);
    }
    box.appendChild(body);
    return box;
  }
  var opened = {};   // path -> open, kept across reloads of the table
  function toggleContent(row, cell, btn) {
    if (!cell.hidden && cell.firstChild) { cell.hidden = true; opened[row.path] = false; btn.textContent = 'show'; return; }
    cell.hidden = false; opened[row.path] = true; btn.textContent = 'hide';
    cell.textContent = ''; cell.appendChild(window.busy.node('unsealing ' + row.path + ' …'));
    fetch(base + '/staged?path=' + encodeURIComponent(row.path)).then(parse).then(function (r) {
      cell.textContent = '';
      if (!r.ok) return cell.appendChild(el('p', 'mono', 'could not read it: ' + (r.j.error || '?')));
      cell.appendChild(contentNode(r.j));
    }).catch(function (e) { cell.textContent = String((e && e.message) || e); });
  }

  var shown = null;     // the paths of the rows on the sheet
  var shownAs = null;   // the identity the batch was FIRST read as — sent back with the approval
  function load() {
    var batch = $('batch');
    batch.textContent = ''; batch.appendChild(window.busy.node('reading the staged batch…'));
    return fetch(base + '/pending').then(parse).then(function (r) {
      batch.textContent = '';
      if (!r.ok) return showError(r.j.error);
      var advanced = $('advanced').checked;
      var tb = $('pending'); tb.textContent = '';
      if (r.j.message && !$('msg').value) $('msg').value = r.j.message;
      shown = r.j.rows.map(function (row) { return row.path; });
      // PINNED AT THE FIRST READ: a switch in another tab must not quietly re-point this sheet — a later
      // read as another identity says so, and the approval still names the identity first reviewed, so
      // the room refuses it rather than pushing the other identity's batch
      if (shownAs === null) shownAs = r.j.identity || '';
      else if ((r.j.identity || '') !== shownAs) {
        showError('This sheet was opened as ' + shownAs + ', and the room now acts as ' +
                  (r.j.identity || 'no identity') + '. The rows below are ' + (r.j.identity || 'nobody') +
                  '\'s batch — reload the page to review it, or switch back.');
      }
      var signer = $('signer');
      if (signer) {
        signer.textContent = '';
        signer.appendChild(document.createTextNode('will be signed by ' + (r.j.identity || 'this room\'s identity') + ' · '));
        if (r.j.signer) signer.appendChild(window.chainText.address(String(r.j.signer)));
      }
      r.j.rows.forEach(function (row) {
        var tr = document.createElement('tr');
        var chip = document.createElement('span');
        chip.className = 'chip ' + (row.change === 'removed' ? 'danger'
                                    : row.change === 'modified' ? 'warn' : 'ok');
        chip.textContent = row.change;
        var td1 = document.createElement('td'); td1.appendChild(chip); tr.appendChild(td1);
        var td2 = document.createElement('td'); td2.className = 'mono'; td2.textContent = row.path;
        tr.appendChild(td2);
        var td3 = document.createElement('td');
        td3.textContent = row.size != null ? String(row.size) : ''; tr.appendChild(td3);
        var td4 = document.createElement('td');
        var un = document.createElement('button'); un.className = 'secondary'; un.textContent = 'unstage';
        un.addEventListener('click', function () {
          var fd = new FormData(); fd.append('path', row.path);
          window.busy.wrap(un, fetch(base + '/unstage', { method: 'POST', body: fd }), { label: 'unstaging…' })
            .then(load);
        });
        var view = document.createElement('button'); view.className = 'secondary'; view.textContent = 'show';
        view.title = 'see what this row stores — its content, and what it changes';
        td4.appendChild(view); td4.appendChild(document.createTextNode(' '));
        td4.appendChild(un); tr.appendChild(td4);
        tb.appendChild(tr);
        var trc = document.createElement('tr');
        var tdc = document.createElement('td'); tdc.colSpan = 4; tdc.hidden = true;
        trc.appendChild(tdc); tb.appendChild(trc);
        view.addEventListener('click', function () { toggleContent(row, tdc, view); });
        // a short batch opens itself: the content IS the review. A long one opens row by row.
        if (opened[row.path] || (opened[row.path] === undefined && r.j.rows.length <= 5)) toggleContent(row, tdc, view);
        if (advanced) {
          var tr2 = document.createElement('tr');
          var td = document.createElement('td'); td.colSpan = 4;
          var pre = document.createElement('pre');
          pre.className = 'mono'; pre.style.fontSize = '11px';
          pre.style.background = 'var(--bg-sunken)'; pre.style.padding = '8px';
          pre.textContent = JSON.stringify(
            { kuri: row.kuri, ytype: row.ytype, recorded_at: row.recorded_at,
              record: row.record || undefined }, null, 2);
          td.appendChild(pre); tr2.appendChild(td); tb.appendChild(tr2);
        }
      });
      batch.textContent = r.j.count + ' change(s) · ' + r.j.total_bytes + ' bytes · CAS base ' +
        (r.j.base_root || '?') +
        // graph coverage (E3): "35 items, 112 edges, 0 items with none"; the push asks twice when it is not 0
        // also when only exempt records wait on a target: "push that first" must show even with 0 items
        (r.j.coverage && (r.j.coverage.items || (r.j.coverage.waiting_targets || []).length)
          ? ' · graph: ' + r.j.coverage.line : '');
    });
  }

  $('advanced').addEventListener('change', load);
  $('msg').addEventListener('blur', function () {
    var fd = new FormData(); fd.append('message', $('msg').value);
    fetch(base + '/message', { method: 'POST', body: fd });
  });
  // THE SOFT GATE (E3, staging.approve): a batch holding items with no edges answers `needs: confirm_unlinked`.
  // The sheet asks a second time, naming them; a yes covers this batch only and the room records it with the push.
  function secondConfirmation(j) {
    var list = (j.unlinked || []).slice(0, 20).map(function (p) { return '  ' + p; }).join('\n') +
      ((j.unlinked || []).length > 20 ? '\n  …' : '');
    return window.confirm(((j.coverage && j.coverage.line) || '') + '\n\nThese items have no edges:\n' + list +
      '\n\nThe graph review round links each item before a push. Push them as they are? ' +
      '(This is a second confirmation, for this batch only, recorded with the push.)');
  }
  $('approve').addEventListener('click', function () { approve(null); });
  function approve(unlinked) {
    showError('');
    if (!$('msg').value.trim()) { $('msg').focus(); return showError('Write a commit message first — it is saved with the commit.'); }
    var fd = new FormData(); fd.append('message', $('msg').value);
    if (unlinked) fd.append('confirm_unlinked', unlinked.join('\n'));
    // the rows this sheet showed: anything staged since is refused, not pushed unseen
    if (shown && shown.length) fd.append('expect_paths', shown.join('\n'));
    // the identity this sheet was read as: after a switch in another tab the room refuses, rather than
    // pushing the OTHER identity's batch with the other identity's key
    if (shownAs) fd.append('identity', shownAs);
    // Approve signs the batch with the operator's own key and anchors the new root: seconds of real
    // work, and the one act on this page that cannot be taken back
    window.busy.wrap($('approve'), fetch(base + '/approve', { method: 'POST', body: fd }).then(parse),
                     { label: 'signing and anchoring…' }).then(function (r) {
      if (!r.ok && r.j.needs === 'confirm_unlinked' && !unlinked) {
        if (secondConfirmation(r.j)) return approve(r.j.unlinked);
        return showError(r.j.error);
      }
      if (!r.ok) return showError(r.j.error);
      if (r.j.kind !== 'fast_forward') {
        return showError('push: ' + r.j.kind +
          (r.j.conflicts && r.j.conflicts.length ? ' — ' + r.j.conflicts.join('; ') : ''));
      }
      load();
      window.dispatchEvent(new Event('rr-landed'));      // it was paid for: the bar reads the balance
      var c = r.j.commit || {};
      $('receipt').hidden = false;
      var line = $('receipt-line'); line.textContent = '';
      line.appendChild(document.createTextNode('seq ' + c.seq + ' · signed by '));
      line.appendChild(window.chainText.address(String(c.signer || '')));
      line.appendChild(document.createTextNode(' · commit '));
      if (r.j.commit_kuri) line.appendChild(window.chainText.kuri(r.j.commit_kuri));
      line.appendChild(document.createTextNode(' · new root '));
      if (r.j.origin_root) line.appendChild(window.chainText.kuri(r.j.origin_root));
      var tb = $('receipt-docs'); tb.textContent = '';
      (c.documents || []).forEach(function (d) {
        var tr = document.createElement('tr');
        [d.change, d.path].forEach(function (v) {
          var td = document.createElement('td'); td.textContent = v; td.className = 'mono';
          tr.appendChild(td);
        });
        var td = document.createElement('td');
        if (d.kuri) td.appendChild(window.chainText.kuri(d.kuri));
        tr.appendChild(td);
        tb.appendChild(tr);
      });
    }).catch(function (e) { showError(String((e && e.message) || e)); });
  }
  load();
})();
