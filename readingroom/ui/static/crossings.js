// The crossings tray: add crossings from a pasted selection, stage them all, commit them all at once.
(function () {
  var A = window.CROSS.archive, $ = function (id) { return document.getElementById(id); };
  var api = '/api/archives/' + encodeURIComponent(A);
  var books = {};

  function getJ(url) { return fetch(url).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); }); }
  function post(url, data) {
    var fd = new FormData(); Object.keys(data || {}).forEach(function (k) { fd.append(k, data[k]); });
    return fetch(url, { method: 'POST', body: fd }).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); });
  }
  function label(b) { return books[b] || (b.slice(0, 8) + '…'); }

  function loadBooks() {
    return getJ(api + '/books').then(function (r) {
      (r.j || []).forEach(function (b) { books[b.uuid] = b.label + ' · ch' + b.channel; });
      ['cx-src', 'cx-dst'].forEach(function (id) {
        var sel = $(id); sel.innerHTML = '';
        (r.j || []).filter(function (b) { return /data book/.test(b.label || ''); }).forEach(function (b) {
          var o = document.createElement('option'); o.value = b.uuid; o.textContent = books[b.uuid]; sel.appendChild(o);
        });
      });
      picker.refresh();
    });
  }
  // the list picker: this book's lists, plus lists that planned crossings aim at (new until staged)
  var trayRows = [];
  var picker = window.ListPicker.attach($('cx-list'), { archive: A, book: function () { return $('cx-dst').value; },
    extra: function () { return trayRows.filter(function (c) { return c.dst_book === $('cx-dst').value && c.state !== 'committed'; })
      .map(function (c) { return c.dst_list; }); } });
  $('cx-dst').addEventListener('change', function () { picker.refresh(); });

  // a pasted selection: the digest's JSON ({book, videos:[{folder|video, clips}]}) or plain paths
  function parsePaste(text) {
    text = (text || '').trim(); if (!text) return null;
    if (text[0] === '{') {
      var j = JSON.parse(text), items = [], clips = {};
      (j.videos || j.cuts || []).forEach(function (v) {
        var it = v.folder || (v.video ? v.video.replace(/\/[^/]+$/, '') : null);
        if (it && items.indexOf(it) < 0) items.push(it);
        if (it && v.clips) clips[it] = v.clips;
        if (it && v.start != null) (clips[it] = clips[it] || []).push({ start: v.start, end: v.end, text: v.text || '' });
      });
      return { book: j.book || null, items: items, clips: clips };
    }
    return { book: null, items: text.split(/\n+/).map(function (s) { return s.trim(); }).filter(Boolean), clips: {} };
  }

  $('cx-addbtn').addEventListener('click', function () {
    var note = $('cx-addnote'); note.style.color = '';
    var p; try { p = parsePaste($('cx-paste').value); } catch (e) { note.textContent = 'That paste is not valid JSON: ' + e.message; note.style.color = 'var(--danger)'; return; }
    if (!p || !p.items.length) { note.textContent = 'Paste a selection first.'; note.style.color = 'var(--danger)'; return; }
    var list = ($('cx-list').value || '').trim().replace(/\/+$/, '');
    if (!/^\/.+/.test(list) || list === '/lists') { note.textContent = 'Name the list, like /lists/my-list.'; note.style.color = 'var(--danger)'; return; }
    if (p.book) $('cx-src').value = p.book;
    post(api + '/crossings', { src_book: $('cx-src').value, dst_book: $('cx-dst').value, dst_list: list,
      items: p.items.join('\n'), times: $('cx-times').checked ? '1' : '', clips: JSON.stringify(p.clips) }).then(function (r) {
      if (!r.ok) { note.textContent = r.j.error || 'refused'; note.style.color = 'var(--danger)'; return; }
      note.textContent = 'Added: ' + r.j.items.length + ' item(s) → ' + r.j.dst_list + (r.j.note ? '\n' + r.j.note : '');
      $('cx-paste').value = ''; $('cx-list').value = '/lists/'; render();
    });
  });

  function render() {
    return getJ(api + '/crossings').then(function (r) {
      var tray = $('cx-tray'); tray.innerHTML = '';
      var rows = (r.j && r.j.crossings) || [], states = {};
      trayRows = rows; picker.draw();
      ((r.j && r.j.books) || []).forEach(function (b) { states[b.book] = b; });
      if (!rows.length) { tray.innerHTML = '<p class="sub">Nothing in the tray yet.</p>'; return; }
      var byBook = {};
      rows.forEach(function (c) { (byBook[c.dst_book] = byBook[c.dst_book] || []).push(c); });
      Object.keys(byBook).forEach(function (b) {
        var box = document.createElement('div'); box.className = 'cx-book';
        var h = document.createElement('h3'); h.textContent = 'into ' + label(b); box.appendChild(h);
        var st = states[b];
        if (st && st.others && st.others.length) {
          var w = document.createElement('div'); w.className = 'cx-warn';
          w.textContent = 'This book also holds ' + st.others.length + ' staged change(s) that are not from your crossings. A commit sends the whole batch.';
          box.appendChild(w);
        }
        byBook[b].forEach(function (c) {
          var card = document.createElement('div'); card.className = 'cx-card';
          var head = document.createElement('div');
          var l = document.createElement('span'); l.className = 'cx-list'; l.textContent = c.dst_list;
          var s = document.createElement('span'); s.className = 'cx-stamp ' + (c.mode === 'link' ? 'cx-link' : 'cx-reseal');
          s.textContent = c.mode === 'link' ? 'Link' : 'Re-seal';
          var stt = document.createElement('div'); stt.className = 'cx-state';
          stt.textContent = c.state + (c.commit ? ' · ' + c.commit.slice(0, 18) + '…' : '') + (c.times ? ' · with clip times' : '') + (c.note ? ' · ' + c.note : '');
          head.appendChild(l); head.appendChild(s); head.appendChild(stt);
          var rm = document.createElement('button'); rm.className = 'secondary'; rm.textContent = c.state === 'staged' ? 'Unstage and remove' : 'Remove';
          rm.addEventListener('click', function () { post(api + '/crossings/' + c.id + '/remove').then(render); });
          var items = document.createElement('div'); items.className = 'cx-items';
          items.textContent = c.items.map(function (i) {
            var res = (c.results || []).find(function (x) { return x.item === i; });
            return '· ' + i + (res ? (res.ok ? '  → ' + res.to + ' (' + res.records + ' records)' : '  — ' + res.error) : '');
          }).join('\n');
          card.appendChild(head); card.appendChild(c.state === 'committed' ? document.createElement('span') : rm); card.appendChild(items);
          box.appendChild(card);
        });
        tray.appendChild(box);
      });
    });
  }

  $('cx-stage').addEventListener('click', function () {
    var btn = this; btn.disabled = true; $('cx-out').textContent = 'staging…';
    post(api + '/crossings/stage').then(function (r) {
      btn.disabled = false;
      $('cx-out').textContent = r.ok ? (r.j.staged.length ? r.j.staged.map(function (s) {
        return s.list + ': ' + s.results.filter(function (x) { return x.ok; }).length + '/' + s.results.length + ' staged';
      }).join('\n') + '\nNothing is committed yet.' : 'Nothing planned to stage.') : (r.j.error || 'refused');
      render();
    });
  });
  $('cx-commit').addEventListener('click', function () { commit(this, null); });
  function commit(btn, unlinked) {
    btn.disabled = true; $('cx-out').textContent = 'committing — one commit per book…';
    var body = { message: $('cx-msg').value, include_others: $('cx-others').checked ? '1' : '' };
    if (unlinked) body.confirm_unlinked = unlinked.join('\n');
    post(api + '/crossings/commit', body).then(function (r) {
      btn.disabled = false;
      // THE SOFT GATE (E3): the crossings themselves are exempt; OTHER staged items with no edges are asked about
      // a second time, naming them, for this commit only
      var held = r.ok ? (r.j.results || []).filter(function (x) { return x.needs === 'confirm_unlinked'; }) : [];
      if (held.length && !unlinked) {
        var names = [];
        held.forEach(function (x) { (Array.isArray(x.unlinked) ? x.unlinked : []).forEach(function (p) { names.push(p); }); });
        if (window.confirm('These other staged items have no edges:\n' + names.slice(0, 20).map(function (p) { return '  ' + p; }).join('\n') +
            '\n\nThe graph review round links each item before a push. Commit them as they are? (A second confirmation, for this commit only.)')) {
          return commit(btn, names);
        }
      }
      $('cx-out').textContent = r.ok ? (r.j.results.length ? r.j.results.map(function (x) {
        return label(x.book) + ': ' + (x.ok ? 'committed ' + x.commit : 'not committed — ' + (x.error || x.kind));
      }).join('\n') : 'Nothing staged to commit.') : (r.j.error || 'refused');
      render();
    });
  }
  $('cx-clear').addEventListener('click', function () { post(api + '/crossings/clear').then(render); });

  loadBooks().then(render);
})();
