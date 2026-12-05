// The 5x5 archive card: view plays placed content; edit mode places objects per cell.
(function () {
  var A = window.CARD.archive, B = window.CARD.book;
  var $ = function (id) { return document.getElementById(id); };
  var base = '/api/archives/' + encodeURIComponent(A) + '/books/' + encodeURIComponent(B);
  var current = null, pendingIndex = null;

  function parse(r) {
    return r.text().then(function (t) {
      var j; try { j = JSON.parse(t); } catch (e) { j = { error: t }; }
      return { ok: r.ok, j: j };
    });
  }
  function note(m) { $('card-note').textContent = m || ''; }
  function mediaUrl(p) {
    return '/media/' + encodeURIComponent(A) + '/' + encodeURIComponent(B) +
           '?path=' + encodeURIComponent(p);
  }

  function refreshList() {
    var sel = $('cards');
    // a select can only say "reading" with an option of its own
    sel.textContent = '';
    var ph = document.createElement('option'); ph.value = ''; ph.textContent = 'reading the cards…';
    sel.appendChild(ph); window.busy.on(sel);
    return fetch(base + '/cards').then(parse).then(function (r) {
      window.busy.off(sel);
      sel.textContent = '';
      if (r.ok && r.j.error) note('card list may be incomplete: ' + r.j.error);
      ((r.ok ? (r.j.cards || []) : [])).forEach(function (c) {
        var o = document.createElement('option');
        o.value = c.path; o.textContent = c.name;
        sel.appendChild(o);
      });
    }).catch(function (e) {
      window.busy.off(sel); sel.textContent = '';
      var bad = document.createElement('option'); bad.value = '';
      bad.textContent = 'the cards could not be read'; sel.appendChild(bad);
      note(String((e && e.message) || e));
    });
  }

  function play(path) {
    $('player').hidden = false;
    $('player-title').textContent = path;
    var box = $('player-box'); box.textContent = '';
    var ext = (path.split('.').pop() || '').toLowerCase();
    var el;
    if (['png', 'jpg', 'jpeg', 'gif', 'webp'].indexOf(ext) >= 0) {
      el = document.createElement('img'); el.src = mediaUrl(path); el.style.maxWidth = '100%';
    } else if (['mp4', 'webm', 'mov'].indexOf(ext) >= 0) {
      el = document.createElement('video'); el.src = mediaUrl(path);
      el.controls = true; el.autoplay = true; el.style.maxWidth = '100%';
    } else if (['mp3', 'wav', 'ogg', 'm4a'].indexOf(ext) >= 0) {
      el = document.createElement('audio'); el.src = mediaUrl(path);
      el.controls = true; el.autoplay = true;
    } else if (ext === 'pdf') {
      el = document.createElement('iframe'); el.src = mediaUrl(path);
      el.style.cssText = 'width:100%;height:480px;border:1px solid var(--line)';
    } else {
      el = document.createElement('a');
      el.className = 'hash'; el.href = mediaUrl(path) + '&download=1';
      el.textContent = 'download ' + path;
    }
    box.appendChild(el);
  }

  function renderGrid(card) {
    var grid = $('grid'); grid.textContent = '';
    (card.cells || []).forEach(function (cell, i) {
      var box = document.createElement('div');
      box.style.cssText = 'aspect-ratio:1;box-shadow:var(--edge-soft);background:var(--bg-sunken);' +
                          'display:flex;align-items:center;justify-content:center;cursor:pointer;' +
                          'overflow:hidden;position:relative';
      if (cell.image) {
        var img = document.createElement('img');
        img.src = mediaUrl(cell.image);
        img.style.cssText = 'width:100%;height:100%;object-fit:cover';
        box.appendChild(img);
      } else if (cell.label || cell.content) {
        var s = document.createElement('span');
        s.className = 'mono'; s.style.cssText = 'font-size:10px;padding:4px;text-align:center';
        s.textContent = cell.label || (cell.content || '').split('/').pop();
        box.appendChild(s);
      }
      box.addEventListener('click', function () {
        if ($('edit-mode').checked) {
          pendingIndex = i;
          $('cell-idx').textContent = i;
          var f = $('cell-form');
          f.elements.content.value = cell.content || '';
          f.elements.image.value = cell.image || '';
          f.elements.label.value = cell.label || '';
          $('cell-dialog').showModal();
        } else if (cell.content) {
          play(cell.content);
        }
      });
      grid.appendChild(box);
    });
  }

  function open(path, on) {
    return window.busy.wrap(on || null, fetch(base + '/card?path=' + encodeURIComponent(path)).then(parse),
                            { label: 'reading…', note: $('card-note') }).then(function (r) {
      if (!r.ok) return note(r.j.error);
      current = path; note('');
      renderGrid(r.j);
    }).catch(function (e) { note(String((e && e.message) || e)); });
  }

  $('load').addEventListener('click', function () {
    if ($('cards').value) open($('cards').value, $('load'));
  });
  $('create-form').addEventListener('submit', function (e) {
    e.preventDefault();
    var fd = new FormData(e.target), btn = window.busy.submitOf(e.target);
    window.busy.wrap(btn, fetch(base + '/cards', { method: 'POST', body: fd }).then(parse),
                     { label: 'staging…', note: $('card-note') }).then(function (r) {
      if (!r.ok) return note(r.j.error);
      note('card staged — review & push to land it');
      refreshList();
      open(r.j.path);
    }).catch(function (err) { note(String((err && err.message) || err)); });
  });
  $('cell-form').addEventListener('submit', function (e) {
    if (e.submitter && e.submitter.value === 'cancel') return;
    var fd = new FormData(e.target);
    fd.append('path', current);
    fd.append('index', pendingIndex);
    // the sheet is method="dialog", so it closes on submit and the button it closed with is gone —
    // the note carries this one
    window.busy.wrap(null, fetch(base + '/card/cell', { method: 'POST', body: fd }).then(parse),
                     { label: 'staging the cell…', note: $('card-note') }).then(function (r) {
      if (!r.ok) return note(r.j.error);
      note('cell staged — review & push to land it');
      open(current);
    }).catch(function (err) { note(String((err && err.message) || err)); });
  });
  refreshList();
})();
