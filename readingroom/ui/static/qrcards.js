// QR cards: make a sheet of printable placeholders, print it, and edit where each card's scan goes.
(function () {
  var A = window.QR.archive, B = window.QR.book;
  var $ = function (id) { return document.getElementById(id); };
  var base = '/api/archives/' + encodeURIComponent(A) + '/books/' + encodeURIComponent(B) + '/qrcards';
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function parse(r) { return r.text().then(function (t) { var j; try { j = JSON.parse(t); } catch (e) { j = { error: t }; } return { ok: r.ok, j: j }; }); }
  function post(url, form) { return fetch(url, { method: 'POST', body: form }).then(parse); }
  function wrap(btn, p) { if (window.busy && btn) window.busy.wrap(btn, p); return p; }
  function note(m, cls) { var n = $('qr-note'); n.textContent = m || ''; n.className = 'mono ' + (cls || 'faint'); }

  var cards = [], editing = null;
  // ------------------------------------------------------------------ the sheet layout (readingroom/qrsheet.py)
  // The server owns the geometry (mm): which labels sit where and what fits on each face. The preview, the print and
  // the PDF all draw from it, so a printed sheet lands on the stickers the page showed.
  var LAYOUTS = [], lay = null, KEY = 'rr-qr-layout';
  function remember(v) { try { if (v) localStorage.setItem(KEY, JSON.stringify(v)); return JSON.parse(localStorage.getItem(KEY) || 'null'); } catch (x) { return null; } }
  function loadLayouts() {
    return fetch('/api/qrcards/layouts').then(parse).then(function (r) {
      if (!r.ok) { $('qr-lay-info').textContent = 'the sheet layouts could not be read'; return; }
      LAYOUTS = r.j.layouts || [];
      var ps = $('qr-paper'); ps.textContent = '';
      Object.keys(r.j.papers || {}).forEach(function (p) { var o = el('option', null, p); o.value = p; ps.appendChild(o); });
      var saved = remember() || {};
      var first = LAYOUTS.filter(function (l) { return l.id === saved.id; })[0] || LAYOUTS[0];
      ps.value = first ? first.paper : 'A4';
      fillLayouts(first && first.id);
      $('qr-start').value = saved.start || 1;
      pick(false);
    });
  }
  function fillLayouts(want) {
    var paper = $('qr-paper').value, sel = $('qr-lay'); sel.textContent = '';
    var groups = { 'die-cut': 'sticker sheets (die-cut)', grid: 'grid · print and cut', mix: 'mixed sizes · print and cut' };
    Object.keys(groups).forEach(function (k) {
      var on = LAYOUTS.filter(function (l) { return l.paper === paper && l.kind === k; });
      if (!on.length) return;
      var g = el('optgroup'); g.label = groups[k];
      on.forEach(function (l) { var o = el('option', null, l.label + (l.verified ? '' : '  (check)')); o.value = l.id; g.appendChild(o); });
      sel.appendChild(g);
    });
    if (want && LAYOUTS.some(function (l) { return l.id === want && l.paper === paper; })) sel.value = want;
  }
  function pick(setCount) {
    lay = LAYOUTS.filter(function (l) { return l.id === $('qr-lay').value; })[0] || null;
    var st = $('qr-start'); st.max = lay ? lay.capacity : 1;
    if (lay && (+st.value > lay.capacity || +st.value < 1)) st.value = 1;
    $('qr-lay-info').textContent = lay ? lay.describe + (lay.kind === 'die-cut' ? '' : ' · cut along the grey outlines') : '';
    if (lay && setCount) $('qr-make').count.value = Math.min(lay.capacity - (+st.value - 1), 200);
    remember(lay ? { id: lay.id, start: +st.value || 1 } : null);
    sheet();
  }
  $('qr-paper').onchange = function () { fillLayouts(); pick(true); };
  $('qr-lay').onchange = function () { pick(true); };
  $('qr-start').onchange = function () { pick(true); };
  var GOES = { upload: 'its upload', ipfs: 'the IPFS copy', original_url: 'the original URL' };

  // ------------------------------------------------------------------ where the cards point (the room's permalink)
  function showWhere(w) {
    $('qr-base-url').textContent = w && w.prefix ? w.prefix + '/<id>  (the card ID in lower case)' : (w && w.reason) || '…';
  }

  // ------------------------------------------------------------------ load
  function load(pickBatch) {
    return fetch(base).then(parse).then(function (r) {
      if (!r.ok) { note(r.j.error || 'the cards could not be read', 'danger'); return; }
      cards = r.j.cards || [];
      showWhere(r.j.where);
      if (r.j.error) note('the index did not answer, so only cards staged here are shown: ' + r.j.error, 'danger');
      batches(pickBatch); rows();
    });
  }

  function batches(pick) {
    var sel = $('qr-batch'), seen = {}, list = [];
    cards.forEach(function (c) { var b = c.batch || 'single'; if (!seen[b]) { seen[b] = { id: b, at: c.created_at, n: 0, title: c.label }; list.push(seen[b]); } seen[b].n++; });
    var keep = pick || sel.value;
    sel.textContent = '';
    list.forEach(function (b) {
      var o = el('option', null, (b.at || '').slice(0, 16).replace('T', ' ') + ' · ' + b.n + ' card' + (b.n === 1 ? '' : 's'));
      o.value = b.id; sel.appendChild(o);
    });
    if (keep && seen[keep]) sel.value = keep;
    sheet();
  }
  $('qr-batch').onchange = sheet;

  // ------------------------------------------------------------------ the printable sheet
  function sheet() {
    var box = $('qr-sheet'); box.textContent = '';
    var b = $('qr-batch').value;
    var on = cards.filter(function (c) { return (c.batch || 'single') === b; });
    $('qr-print').disabled = !on.length;
    var staged = on.filter(function (c) { return c.staged; }).length;
    $('qr-staged-note').textContent = staged ? staged + ' of these are staged — push them in review so the cards exist in the archive.' : '';
    $('qr-pdf').disabled = !on.length || !lay;
    if (!on.length) { box.appendChild(el('p', 'faint', 'No cards yet. Make a sheet above.')); return; }
    on = on.slice().sort(function (x, y) { return (x.label || '').localeCompare(y.label || '', undefined, { numeric: true }); });
    box.classList.toggle('pages', !!lay);
    if (!lay) { on.forEach(function (c) { box.appendChild(card(c)); }); return; }
    pages(box, on);
  }
  function mm(v) { return v + 'mm'; }
  // one page per sheet, at the paper's size; each card on its label, the labels before `start` left empty
  function pages(box, on) {
    var all = [], start = +$('qr-start').value || 1;
    lay.sections.forEach(function (s, i) {
      for (var r = 0; r < s.rows; r++) for (var c = 0; c < s.cols; c++)
        all.push({ x: s.left + c * s.pitch_x, y: s.top + r * s.pitch_y, w: s.w, h: s.h, f: lay.faces[i] });
    });
    var per = all.length, k = start - 1, page = null, made = -1;
    on.forEach(function (c) {
      var p = Math.floor(k / per);
      if (p !== made) {
        page = el('div', 'qr-page'); page.style.width = mm(lay.page_mm[0]); page.style.height = mm(lay.page_mm[1]);
        // on screen a big sheet (A2, A1) is shown scaled to fit; it prints at its real size (print CSS resets zoom)
        var fit = (box.clientWidth - 30) / (lay.page_mm[0] * 3.7795);
        if (fit > 0 && fit < 1) page.style.zoom = fit.toFixed(3);
        all.forEach(function (s) { var g = el('div', 'qr-slot' + (lay.outline ? ' outline' : '')); place(g, s); page.appendChild(g); });
        box.appendChild(page); made = p;
      }
      page.appendChild(face(c, all[k % per]));
      k++;
    });
    var n = Math.ceil((start - 1 + on.length) / per);
    $('qr-staged-note').textContent += (n > 1 ? '  ' + n + ' sheets.' : '');
  }
  function place(node, s) { node.style.left = mm(s.x); node.style.top = mm(s.y); node.style.width = mm(s.w); node.style.height = mm(s.h); }
  // a card that is only STAGED is not in the archive yet: its folder and its link do not exist for anyone else, so
  // it is marked PREVIEW across the label on screen, on paper and in the PDF until it is pushed
  function preview(size) {
    var w = el('div', 'qr-preview');
    var t = el('span', null, 'PREVIEW'); t.style.fontSize = Math.max(7, Math.min(28, size * 0.42)).toFixed(1) + 'pt';
    w.appendChild(t);
    w.title = 'staged, not yet stored: push it in review so the card exists in the archive';
    return w;
  }
  function face(c, s) {
    var f = s.f, d = el('div', 'qr-face ' + f.mode); place(d, s);
    var img = el('img'); img.alt = 'QR for card ' + c.display_id;
    img.src = base + '/' + encodeURIComponent(c.card_id) + '/qr.svg' + (c.locked ? '?locked=' + encodeURIComponent(c.locked_at || '1') : '');
    img.style.left = mm(f.qr_x); img.style.top = mm(f.qr_y); img.style.width = img.style.height = mm(f.qr);
    d.appendChild(img);
    var auto = /^card [A-Z0-9]{3}-[A-Z0-9]{3}$/.test(c.label || ''), title = auto ? '' : (c.label || '');
    var id = el('div', 'qr-fid', c.display_id); id.style.fontSize = f.id_pt + 'pt';
    if (f.mode === 'side') {
      var t = el('div', 'qr-ftext'); t.style.left = mm(f.text_x); t.style.top = mm(f.pad); t.style.width = mm(f.text_w);
      t.style.bottom = mm(f.pad);
      if (f.brand) t.appendChild(el('div', 'qr-fbrand', A));      // the chain's name, not the product's
      t.appendChild(id);
      if (f.title && title) t.appendChild(el('div', 'qr-ftitle', title));
      if (f.lines) t.appendChild(el('div', 'qr-flines'));
      if (f.link) t.appendChild(el('div', 'qr-flink', c.permalink || ''));
      d.appendChild(t);
    } else {
      id.style.top = mm(f.id_y - f.id_pt * 0.3528 * 0.85); d.appendChild(id);
      if (f.title && title) { var tt = el('div', 'qr-ftitle center', title); tt.style.top = mm(f.title_y - 2.6); d.appendChild(tt); }
      if (f.link) { var lk = el('div', 'qr-flink center', c.permalink || ''); lk.style.bottom = mm(f.pad); d.appendChild(lk); }
    }
    if (c.staged) d.appendChild(preview(Math.min(s.w, s.h)));
    return d;
  }

  function card(c) {
    var d = el('div', 'qr-card');
    var left = el('div', 'qr-left');
    var img = el('img'); img.alt = 'QR for card ' + c.display_id;
    img.src = base + '/' + encodeURIComponent(c.card_id) + '/qr.svg' + (c.locked ? '?locked=' + encodeURIComponent(c.locked_at || '1') : '');
    left.appendChild(img); left.appendChild(el('div', 'qr-scan', c.locked ? 'scan to open' : 'scan to add files'));
    var right = el('div', 'qr-right');
    var brand = el('div', 'qr-brand', A); brand.appendChild(el('span', null, 'card')); right.appendChild(brand);
    right.appendChild(el('div', 'qr-id', c.display_id));
    var auto = /^card [A-Z0-9]{3}-[A-Z0-9]{3}$/.test(c.label || '');
    right.appendChild(el('div', 'qr-title', auto ? '' : c.label));
    if (c.locked) {
      var held = el('div', 'qr-held');
      if (c.ipfs && c.ipfs.length) held.appendChild(el('div', 'qr-link', 'ipfs ' + c.ipfs[0]));
      if (c.original_url) held.appendChild(el('div', 'qr-link', c.original_url));
      right.appendChild(held);
    } else {
      right.appendChild(el('div', 'qr-lines'));
    }
    right.appendChild(el('div', 'qr-link', c.permalink));
    d.appendChild(left); d.appendChild(right);
    if (c.staged) d.appendChild(preview(54));
    return d;
  }
  // the printer's page is the layout's paper, with no margin of its own: the layout already has its margins
  $('qr-print').onclick = function () {
    var st = $('qr-page-size') || document.head.appendChild(el('style'));
    st.id = 'qr-page-size';
    st.textContent = lay ? '@page { size: ' + lay.page_mm[0] + 'mm ' + lay.page_mm[1] + 'mm; margin: 0 }' : '';
    window.print();
  };
  $('qr-pdf').onclick = function () {
    if (!lay) return;
    location.href = base + '/sheet.pdf?layout=' + encodeURIComponent(lay.id) + '&batch=' + encodeURIComponent($('qr-batch').value) +
      '&start=' + encodeURIComponent(+$('qr-start').value || 1);
  };

  // ------------------------------------------------------------------ make
  $('qr-make').onsubmit = function (ev) {
    ev.preventDefault();
    var fd = new FormData(this), btn = this.querySelector('button');
    note('making cards…');
    wrap(btn, post(base, fd).then(function (r) {
      if (!r.ok) { note(r.j.error || 'could not make the cards', 'danger'); return; }
      note(r.j.cards.length + ' card' + (r.j.cards.length === 1 ? '' : 's') + ' staged' + (r.j.type_doc_staged ? ' (with the QR card type, first time in this book)' : '') + '.', 'ok');
      return load(r.j.batch);
    }));
  };

  // ------------------------------------------------------------------ the list + edit
  function rows() {
    var tb = $('qr-rows'); tb.textContent = '';
    if (!cards.length) { var tr0 = el('tr'); var td0 = el('td', 'faint', 'No cards in this book yet.'); td0.colSpan = 5; tr0.appendChild(td0); tb.appendChild(tr0); return; }
    cards.forEach(function (c) {
      var tr = el('tr'); if (editing && editing.card_id === c.card_id) tr.className = 'picked';
      var td = el('td', 'mono', c.display_id); if (c.staged) td.appendChild(el('span', 'chip pending', 'staged')); tr.appendChild(td);
      tr.appendChild(el('td', null, c.label));
      var tds = el('td'); tds.appendChild(el('span', 'chip' + (c.locked ? ' ok' : c.state === 'filled' ? ' pending' : ''), c.locked ? 'locked' : (c.state || 'open'))); tr.appendChild(tds);
      var goes = GOES[(c.redirect || {}).to] || '—';
      if (c.attached) goes += ' · ' + c.attached.path;
      tr.appendChild(el('td', 'faint', goes));
      var tdb = el('td');
      if (c.locked) { tdb.appendChild(el('span', 'faint', 'final')); }
      else { var b = el('button', 'secondary', 'edit'); b.type = 'button'; b.onclick = function () { edit(c); }; tdb.appendChild(b); }
      tr.appendChild(tdb);
      tb.appendChild(tr);
    });
  }

  function edit(c) {
    editing = c; rows();
    var f = $('qr-edit'); f.hidden = false;
    $('qr-edit-id').textContent = c.display_id;
    f.label.value = c.label || ''; f.ipfs.value = (c.ipfs || []).join(' ');
    f.original_url.value = c.original_url || ''; f.redirect_to.value = (c.redirect || {}).to || 'upload';
    $('qr-edit-folder').textContent = c.folder || '';
    $('qr-attach').hidden = false; $('qr-attach').target.value = (c.attached || {}).path || '';
    $('qr-lock').hidden = false; $('qr-lock-btn').disabled = !((c.ipfs && c.ipfs.length) || c.original_url);
    f.scrollIntoView({ block: 'nearest' });
  }
  function closeEdit() { editing = null; $('qr-edit').hidden = true; $('qr-attach').hidden = true; $('qr-lock').hidden = true; rows(); }
  $('qr-edit-cancel').onclick = closeEdit;
  $('qr-attach').onsubmit = function (ev) {
    ev.preventDefault();
    if (!editing) return;
    var fd = new FormData(this), btn = this.querySelector('button');
    wrap(btn, post(base + '/' + encodeURIComponent(editing.card_id) + '/attach', fd).then(function (r) {
      if (!r.ok) { note(r.j.error || 'could not attach', 'danger'); return; }
      note('card ' + r.j.display_id + ' attached to ' + r.j.attached.path + ' — staged.', 'ok');
      closeEdit(); return load();
    }));
  };
  $('qr-lock-btn').onclick = function () {
    if (!editing) return;
    if (!window.confirm('Lock card ' + editing.display_id + '? Its record becomes final; a change after this is a new card.')) return;
    wrap(this, post(base + '/' + encodeURIComponent(editing.card_id) + '/lock', new FormData()).then(function (r) {
      if (!r.ok) { note(r.j.error || 'could not lock', 'danger'); return; }
      note('card ' + r.j.display_id + ' locked — staged. Push it in review; reprint it to carry the CID and URL.', 'ok');
      closeEdit(); return load();
    }));
  };
  $('qr-edit').onsubmit = function (ev) {
    ev.preventDefault();
    if (!editing) return;
    var fd = new FormData(this), btn = this.querySelector('button');
    wrap(btn, post(base + '/' + encodeURIComponent(editing.card_id), fd).then(function (r) {
      if (!r.ok) { note(r.j.error || 'could not change the card', 'danger'); return; }
      note('card ' + r.j.display_id + ' changed — staged.', 'ok');
      closeEdit();
      return load();
    }));
  };

  loadLayouts().then(function () { return load(); });
})();
