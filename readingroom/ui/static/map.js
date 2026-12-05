// The channel map: every record on this channel that links or is linked, drawn as one graph.
// Data: GET …/graph/map (the backlink cache — landed state as of its last rebuild). Layout: a small
// force simulation, no library — springs along edges, repulsion between nodes (bucketed on a grid so a
// channel of a few thousand records still settles), a weak pull toward each record's own folder so a
// shelf reads as a cluster, and a weak pull to the centre.
(function () {
  var A = window.MAP.archive, B = window.MAP.book;
  var $ = function (id) { return document.getElementById(id); };
  var base = '/api/archives/' + encodeURIComponent(A) + '/books/' + encodeURIComponent(B);
  var SVGNS = 'http://www.w3.org/2000/svg';
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function sv(tag, attrs) { var e = document.createElementNS(SVGNS, tag); for (var k in attrs || {}) e.setAttribute(k, attrs[k]); return e; }
  function parse(r) { return r.text().then(function (t) { var j; try { j = JSON.parse(t); } catch (e) { j = { error: t }; } return { ok: r.ok, j: j }; }); }

  var svg = $('map-svg'), view = $('map-view'), gE = $('map-edges'), gN = $('map-nodes'), gL = $('map-labels-g');
  var KIND_NAMES = { record: 'records', chain: 'other channels', web: 'web' };

  var data = null, nodes = [], edges = [], byId = {};
  var hiddenPred = {}, hiddenKind = {}, showAllLabels = false, selected = null, query = '';
  var tx = { x: 0, y: 0, k: 1 };
  var alpha = 0, raf = null;

  // ------------------------------------------------------------------ load
  function load() {
    note('reading the map…');
    return fetch(base + '/graph/map').then(parse).then(function (r) {
      if (!r.ok) { note(''); empty(r.j.error || 'the map could not be read', false); return; }
      data = r.j; build(); header();
    }).catch(function (e) { empty(String(e), false); });
  }

  function note(m, cls) { var n = $('map-note'); n.textContent = m || ''; n.className = 'mono ' + (cls || 'faint'); }

  function header() {
    $('map-ch').textContent = data.channel != null ? 'channel ' + data.channel : '';
    if (data.book_label) $('map-book').textContent = data.book_label;
    var b = data.backlinks || {};
    if (!b.built) note('never drawn', 'stale');
    else if (b.stale === true) note('drawn ' + when(b.rebuilt_at) + ' · the book has moved since', 'stale');
    else if (b.stale == null) note('drawn ' + when(b.rebuilt_at) + ' · could not compare with the book');
    else note('drawn ' + when(b.rebuilt_at) + ' · current');
    $('map-note').title = b.note || '';
    var st = $('map-stats'); st.textContent = '';
    var recs = nodes.filter(function (n) { return n.kind === 'record'; }).length;
    [['records', recs], ['links', edges.length], ['beyond', (nodes.length - recs) + ' outside this channel'],
     ['scanned', b.built ? b.records_scanned + (b.records_unreadable ? ' · ' + b.records_unreadable + ' unreadable' : '') : '—']]
      .forEach(function (p) { st.appendChild(el('dt', null, p[0])); st.appendChild(el('dd', null, String(p[1]))); });
  }

  function when(iso) {
    if (!iso) return '—';
    var d = new Date(iso), s = (Date.now() - d.getTime()) / 1000;
    if (s < 90) return 'just now';
    if (s < 5400) return Math.round(s / 60) + ' min ago';
    if (s < 129600) return Math.round(s / 3600) + ' h ago';
    return d.toISOString().slice(0, 10);
  }

  function empty(msg, withRebuild) {
    var e = $('map-empty'); e.textContent = ''; e.hidden = false;
    e.appendChild(el('p', null, msg));
    if (withRebuild) {
      var b = el('button', 'primary', 'Draw the map'); b.type = 'button'; b.onclick = rebuild; e.appendChild(b);
    }
  }

  // ------------------------------------------------------------------ build
  function build() {
    stop();
    var prev = {}; nodes.forEach(function (n) { prev[n.id] = n; });
    byId = {}; nodes = []; edges = [];
    (data.nodes || []).forEach(function (d) {
      var p = prev[d.id];
      var n = { id: d.id, kind: d.kind, label: d.label, ytype: d.ytype, href: d.href, folder: d.folder, where: d.where,
                x: p ? p.x : (Math.random() - 0.5) * 600, y: p ? p.y : (Math.random() - 0.5) * 600, vx: 0, vy: 0,
                deg: 0, out: [], inc: [] };
      byId[n.id] = n; nodes.push(n);
    });
    (data.edges || []).forEach(function (d) {
      var a = byId[d.from], b = byId[d.to]; if (!a || !b) return;
      var e = { a: a, b: b, predicate: d.predicate, valid_from: d.valid_from, valid_until: d.valid_until };
      edges.push(e); a.out.push(e); b.inc.push(e); a.deg++; b.deg++;
    });
    nodes.forEach(function (n) { n.r = Math.min(16, 5 + Math.sqrt(n.deg) * 2.2); });
    chips();
    var e = $('map-empty');
    if (!(data.backlinks || {}).built) {
      empty('This channel\'s map has not been drawn yet. Drawing it reads every record you can open on the channel and collects their links — nothing is written to the chain.', true);
    } else if (!nodes.length) {
      empty('No record on this channel links to anything yet. Add a relationship from a record in the browser, push it, and redraw.', false);
    } else { e.hidden = true; }
    draw();
    if (selected && byId[selected.id]) select(byId[selected.id]); else { selected = null; detail(null); }
    alpha = prevCount(prev) ? 0.4 : 1; start();
  }
  function prevCount(p) { for (var k in p) return true; return false; }

  function chips() {
    var pk = $('map-preds'); pk.textContent = '';
    Object.keys(data.predicates || {}).forEach(function (p) {
      pk.appendChild(chip(p, data.predicates[p], hiddenPred, p));
    });
    var kk = $('map-kinds'); kk.textContent = '';
    ['record', 'chain', 'web'].forEach(function (k) {
      var c = nodes.filter(function (n) { return n.kind === k; }).length;
      if (c) kk.appendChild(chip(KIND_NAMES[k], c, hiddenKind, k));
    });
  }
  function chip(text, count, store, key) {
    var b = el('button', 'map-chip'); b.type = 'button';
    b.appendChild(document.createTextNode(text)); b.appendChild(el('span', 'n', String(count)));
    b.setAttribute('aria-pressed', store[key] ? 'false' : 'true');
    b.onclick = function () { store[key] = !store[key]; b.setAttribute('aria-pressed', store[key] ? 'false' : 'true'); style(); };
    return b;
  }

  // ------------------------------------------------------------------ draw
  function draw() {
    gE.textContent = ''; gN.textContent = ''; gL.textContent = '';
    edges.forEach(function (e) {
      e.el = sv('line', { 'class': 'map-edge', 'marker-end': 'url(#map-arrow)' });
      var t = sv('title'); t.textContent = e.predicate + (e.valid_from ? ' · from ' + e.valid_from : ''); e.el.appendChild(t);
      gE.appendChild(e.el);
    });
    nodes.forEach(function (n) {
      var g = sv('g', { 'class': 'map-node ' + n.kind });
      g.appendChild(sv('rect', { x: -n.r / 2, y: -n.r / 2, width: n.r, height: n.r }));
      var t = sv('title'); t.textContent = n.label + (n.ytype ? '  ·  ' + n.ytype : '') + '\n' + n.id; g.appendChild(t);
      g.addEventListener('pointerdown', function (ev) { dragStart(ev, n); });
      n.el = g; gN.appendChild(g);
      n.lab = sv('text', { 'class': 'map-label', dy: '0.32em' }); n.lab.textContent = short(n.label, 28);
      gL.appendChild(n.lab);
    });
    style(); tick(true);
  }
  function short(s, n) { s = String(s || ''); return s.length > n ? s.slice(0, n - 1) + '…' : s; }

  function visible(n) { return !hiddenKind[n.kind]; }
  function edgeVisible(e) { return !hiddenPred[e.predicate] && visible(e.a) && visible(e.b); }

  // which labels show: the selection and its neighbours, search hits, the best-linked records, or all
  function style() {
    var near = {}, hot = {};
    if (selected) { near[selected.id] = 1; selected.out.concat(selected.inc).forEach(function (e) { if (edgeVisible(e)) { near[e.a.id] = 1; near[e.b.id] = 1; } }); }
    if (query) nodes.forEach(function (n) { if ((n.label + ' ' + n.id + ' ' + (n.ytype || '')).toLowerCase().indexOf(query) >= 0) hot[n.id] = 1; });
    var ranked = nodes.slice().sort(function (a, b) { return b.deg - a.deg; });
    var top = {}; ranked.slice(0, Math.max(8, Math.round(nodes.length * 0.08))).forEach(function (n) { if (n.deg > 1) top[n.id] = 1; });
    edges.forEach(function (e) {
      var on = selected && (e.a === selected || e.b === selected);
      e.el.style.display = edgeVisible(e) ? '' : 'none';
      e.el.setAttribute('class', 'map-edge' + (on ? ' on' : (selected ? ' dim' : '')));
      e.el.setAttribute('marker-end', on ? 'url(#map-arrow-on)' : 'url(#map-arrow)');
    });
    nodes.forEach(function (n) {
      var cls = 'map-node ' + n.kind;
      if (selected === n) cls += ' sel'; else if (near[n.id]) cls += ' near'; else if (selected) cls += ' dim';
      if (hot[n.id]) cls += ' hit';
      n.el.setAttribute('class', cls);
      n.el.style.display = visible(n) ? '' : 'none';
      var show = visible(n) && (showAllLabels || near[n.id] || hot[n.id] || (!selected && top[n.id]) || tx.k > 1.8);
      n.lab.style.display = show ? '' : 'none';
      n.lab.setAttribute('class', 'map-label' + (selected === n ? ' sel' : (selected && !near[n.id] ? ' dim' : '')));
    });
  }

  // ------------------------------------------------------------------ simulate
  function start() { if (!raf) raf = requestAnimationFrame(frame); }
  function stop() { if (raf) cancelAnimationFrame(raf); raf = null; }
  function frame() {
    raf = null;
    for (var i = 0; i < 3 && alpha > 0.004; i++) step();
    tick();
    if (alpha > 0.004) start();
    else if (!fitted) { fitted = true; fit(); }
  }
  var fitted = false;

  function step() {
    var cell = 90, grid = {}, i, n, m;
    var live = nodes.filter(visible);
    for (i = 0; i < live.length; i++) {
      n = live[i]; var key = Math.floor(n.x / cell) + ',' + Math.floor(n.y / cell);
      (grid[key] || (grid[key] = [])).push(n);
    }
    // repulsion, near neighbours only (the grid's 3×3 block)
    for (i = 0; i < live.length; i++) {
      n = live[i]; var gx = Math.floor(n.x / cell), gy = Math.floor(n.y / cell);
      for (var dx = -1; dx <= 1; dx++) for (var dy = -1; dy <= 1; dy++) {
        var bucket = grid[(gx + dx) + ',' + (gy + dy)]; if (!bucket) continue;
        for (var j = 0; j < bucket.length; j++) {
          m = bucket[j]; if (m === n) continue;
          var ddx = n.x - m.x, ddy = n.y - m.y, d2 = ddx * ddx + ddy * ddy;
          if (d2 < 0.01) { ddx = Math.random() - 0.5; ddy = Math.random() - 0.5; d2 = 0.5; }
          if (d2 > cell * cell) continue;
          var f = 900 * alpha / d2;
          n.vx += ddx * f; n.vy += ddy * f;
        }
      }
    }
    // springs along edges
    edges.forEach(function (e) {
      if (!edgeVisible(e)) return;
      var ddx = e.b.x - e.a.x, ddy = e.b.y - e.a.y, d = Math.sqrt(ddx * ddx + ddy * ddy) || 1;
      var want = 46 + (e.a.r + e.b.r);
      var f = (d - want) / d * 0.06 * alpha;
      e.a.vx += ddx * f; e.a.vy += ddy * f; e.b.vx -= ddx * f; e.b.vy -= ddy * f;
    });
    // a shelf reads as a cluster: a weak pull toward the centroid of each record's own folder
    var folders = {};
    live.forEach(function (n) { if (!n.folder) return; var c = folders[n.folder] || (folders[n.folder] = { x: 0, y: 0, k: 0 }); c.x += n.x; c.y += n.y; c.k++; });
    live.forEach(function (n) {
      var c = n.folder && folders[n.folder];
      if (c && c.k > 1) { n.vx += (c.x / c.k - n.x) * 0.012 * alpha; n.vy += (c.y / c.k - n.y) * 0.012 * alpha; }
      n.vx -= n.x * 0.004 * alpha; n.vy -= n.y * 0.004 * alpha;   // and toward the middle
      if (n.fixed) { n.vx = n.vy = 0; return; }
      n.vx *= 0.6; n.vy *= 0.6; n.x += n.vx; n.y += n.vy;
    });
    alpha *= 0.985;
  }

  function tick() {
    edges.forEach(function (e) {
      if (!e.el) return;
      var ddx = e.b.x - e.a.x, ddy = e.b.y - e.a.y, d = Math.sqrt(ddx * ddx + ddy * ddy) || 1;
      var ra = e.a.r / 2 + 1, rb = e.b.r / 2 + 3;
      e.el.setAttribute('x1', e.a.x + ddx / d * ra); e.el.setAttribute('y1', e.a.y + ddy / d * ra);
      e.el.setAttribute('x2', e.b.x - ddx / d * rb); e.el.setAttribute('y2', e.b.y - ddy / d * rb);
    });
    nodes.forEach(function (n) {
      if (!n.el) return;
      n.el.setAttribute('transform', 'translate(' + n.x.toFixed(1) + ',' + n.y.toFixed(1) + ')');
      n.lab.setAttribute('x', (n.x + n.r / 2 + 4).toFixed(1)); n.lab.setAttribute('y', n.y.toFixed(1));
    });
  }

  // ------------------------------------------------------------------ view: pan, zoom, fit
  function apply() { view.setAttribute('transform', 'translate(' + tx.x + ',' + tx.y + ') scale(' + tx.k + ')'); }
  function fit() {
    var live = nodes.filter(visible); if (!live.length) { var r0 = svg.getBoundingClientRect(); tx = { x: r0.width / 2, y: r0.height / 2, k: 1 }; apply(); return; }
    var x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    live.forEach(function (n) { x0 = Math.min(x0, n.x); y0 = Math.min(y0, n.y); x1 = Math.max(x1, n.x); y1 = Math.max(y1, n.y); });
    var r = svg.getBoundingClientRect(), pad = 60;
    var k = Math.min(2, (r.width - pad * 2) / Math.max(1, x1 - x0), (r.height - pad * 2) / Math.max(1, y1 - y0));
    tx = { k: k, x: r.width / 2 - (x0 + x1) / 2 * k, y: r.height / 2 - (y0 + y1) / 2 * k };
    apply(); style();
  }
  svg.addEventListener('wheel', function (ev) {
    ev.preventDefault();
    var r = svg.getBoundingClientRect(), px = ev.clientX - r.left, py = ev.clientY - r.top;
    var k = Math.max(0.15, Math.min(6, tx.k * Math.exp(-ev.deltaY * 0.0015)));
    tx.x = px - (px - tx.x) * k / tx.k; tx.y = py - (py - tx.y) * k / tx.k; tx.k = k;
    apply(); style();
  }, { passive: false });

  var pan = null, drag = null;
  svg.addEventListener('pointerdown', function (ev) {
    if (drag) return;
    pan = { x: ev.clientX, y: ev.clientY, tx: tx.x, ty: tx.y, moved: false };
    svg.setPointerCapture(ev.pointerId); svg.classList.add('panning');
  });
  svg.addEventListener('pointermove', function (ev) {
    if (drag) {
      var r = svg.getBoundingClientRect();
      drag.n.x = (ev.clientX - r.left - tx.x) / tx.k; drag.n.y = (ev.clientY - r.top - tx.y) / tx.k;
      drag.moved = true; alpha = Math.max(alpha, 0.15); start(); tick();
    } else if (pan) {
      var dx = ev.clientX - pan.x, dy = ev.clientY - pan.y;
      if (Math.abs(dx) + Math.abs(dy) > 3) pan.moved = true;
      tx.x = pan.tx + dx; tx.y = pan.ty + dy; apply();
    }
  });
  svg.addEventListener('pointerup', function () {
    if (drag) { drag.n.fixed = false; if (!drag.moved) select(drag.n === selected ? null : drag.n); drag = null; }
    else if (pan) { if (!pan.moved) select(null); pan = null; }
    svg.classList.remove('panning');
  });
  function dragStart(ev, n) {
    ev.stopPropagation(); drag = { n: n, moved: false }; n.fixed = true;
    svg.setPointerCapture(ev.pointerId);
  }

  // ------------------------------------------------------------------ the side panel
  function select(n) { selected = n; style(); detail(n); }

  function detail(n) {
    var box = $('map-detail'); box.textContent = '';
    if (!n) { box.appendChild(el('p', 'faint', 'Pick a record on the map to see what it points at and what points back.')); return; }
    box.appendChild(el('div', 'eyebrow', n.kind === 'record' ? 'record' : n.kind === 'chain' ? 'on another channel' : 'on the web'));
    box.appendChild(el('div', 'map-detail-title', n.label));
    if (n.ytype) { var y = el('div'); y.appendChild(el('span', 'chip', n.ytype)); box.appendChild(y); }
    box.appendChild(el('div', 'map-path', n.kind === 'web' ? n.id : (n.where ? n.where + ' · ' : '') + (n.kind === 'chain' ? '' : n.id)));
    var act = el('div', 'map-detail-actions');
    if (n.href) {
      var o = el('a', 'btn secondary', n.kind === 'web' ? 'open ↗' : 'open record'); o.href = n.href;
      if (n.kind === 'web') { o.target = '_blank'; o.rel = 'noopener noreferrer'; }
      act.appendChild(o);
    }
    var f = el('button', 'secondary', 'centre'); f.type = 'button';
    f.onclick = function () { var r = svg.getBoundingClientRect(); tx.x = r.width / 2 - n.x * tx.k; tx.y = r.height / 2 - n.y * tx.k; apply(); };
    act.appendChild(f); box.appendChild(act);
    rel(box, 'points at · ' + n.out.length, n.out, function (e) { return e.b; });
    rel(box, 'pointed at by · ' + n.inc.length, n.inc, function (e) { return e.a; });
  }
  function rel(box, title, list, other) {
    box.appendChild(el('div', 'eyebrow', title));
    if (!list.length) { box.appendChild(el('p', 'faint', '—')); return; }
    var ul = el('ul', 'map-rel');
    list.forEach(function (e) {
      var li = el('li'); li.appendChild(el('span', 'chip', e.predicate));
      var t = other(e), a = el('a', null, short(t.label, 60)); a.title = t.id;
      a.onclick = function () { select(t); };
      li.appendChild(a); ul.appendChild(li);
    });
    box.appendChild(ul);
  }

  // ------------------------------------------------------------------ controls
  function rebuild() {
    var btn = $('map-rebuild');
    note('reading every record on the channel…');
    var p = fetch(base + '/graph/rebuild', { method: 'POST' }).then(parse).then(function (r) {
      if (!r.ok) { note(r.j.error || 'the rebuild failed', 'stale'); return; }
      return load();
    });
    if (window.busy) window.busy.wrap(btn, p); return p;
  }
  $('map-rebuild').onclick = rebuild;
  $('map-fit').onclick = fit;
  $('map-labels').onclick = function () { showAllLabels = !showAllLabels; this.setAttribute('aria-pressed', String(showAllLabels)); style(); };
  $('map-find').addEventListener('input', function () { query = this.value.trim().toLowerCase(); style(); });
  $('map-find').addEventListener('keydown', function (ev) {
    if (ev.key !== 'Enter' || !query) return;
    var hit = nodes.filter(function (n) { return visible(n) && (n.label + ' ' + n.id).toLowerCase().indexOf(query) >= 0; })
                   .sort(function (a, b) { return b.deg - a.deg; })[0];
    if (hit) { select(hit); var r = svg.getBoundingClientRect(); tx.x = r.width / 2 - hit.x * tx.k; tx.y = r.height / 2 - hit.y * tx.k; apply(); }
  });
  document.addEventListener('keydown', function (ev) { if (ev.key === 'Escape') select(null); });
  window.addEventListener('resize', function () { if (alpha <= 0.004) fit(); });

  var r0 = svg.getBoundingClientRect(); tx = { x: r0.width / 2, y: r0.height / 2, k: 1 }; apply();
  load();
})();
