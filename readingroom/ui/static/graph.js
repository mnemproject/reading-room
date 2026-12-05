// Relationships: outgoing from the record, incoming from the derived cache.
(function () {
  var A = window.GRAPH.archive, B = window.GRAPH.book;
  var $ = function (id) { return document.getElementById(id); };
  var base = '/api/archives/' + encodeURIComponent(A) + '/books/' + encodeURIComponent(B);

  function parse(r) {
    return r.text().then(function (t) {
      var j; try { j = JSON.parse(t); } catch (e) { j = { error: t }; }
      return { ok: r.ok, j: j };
    });
  }
  function note(m) { $('graph-note').textContent = m || ''; }

  // the predicate vocabulary is a server read: the select says so in the one place a select can, its
  // own first option, and is locked until it holds real choices
  var predSel = $('predicate');
  function predPlaceholder(text) {
    predSel.textContent = '';
    var o = document.createElement('option'); o.value = ''; o.textContent = text;
    predSel.appendChild(o);
  }
  predPlaceholder('reading the relationship vocabulary…');
  window.busy.on(predSel);
  fetch('/api/graph/predicates').then(parse).then(function (r) {
    window.busy.off(predSel);
    if (!r.ok) { predPlaceholder(r.j.error || 'the vocabulary could not be read'); return; }
    predSel.textContent = '';
    var sel = predSel;
    Object.keys(r.j).sort().forEach(function (ns) {
      var og = document.createElement('optgroup'); og.label = ns;
      r.j[ns].forEach(function (p) {
        var o = document.createElement('option'); o.value = p; o.textContent = p;
        og.appendChild(o);
      });
      sel.appendChild(og);
    });
  }).catch(function (e) {
    window.busy.off(predSel);
    predPlaceholder('the vocabulary could not be read: ' + String((e && e.message) || e));
  });

  function row(cells) {
    var tr = document.createElement('tr');
    cells.forEach(function (c) {
      var td = document.createElement('td'); td.className = 'mono';
      td.textContent = c; tr.appendChild(td);
    });
    return tr;
  }

  function load() {
    var path = $('path').value.trim();
    if (!path) return Promise.resolve();
    return window.busy.wrap($('load'), fetch(base + '/graph?path=' + encodeURIComponent(path)).then(parse),
                            { label: 'reading…', note: $('graph-note') }).then(function (r) {
      if (!r.ok) return note(r.j.error);
      note('');
      var out = $('outgoing'); out.textContent = '';
      (r.j.outgoing || []).forEach(function (e) {
        out.appendChild(row([e.predicate, e.yobj_label || e.yobj, e.yobj]));
      });
      var inc = $('incoming'); inc.textContent = '';
      (r.j.incoming || []).forEach(function (e) {
        inc.appendChild(row([e.from_label || e.from, e.predicate, '→ this']));
      });
    }).catch(function (e) { note(String((e && e.message) || e)); });
  }

  $('load').addEventListener('click', load);
  // a rebuild scans every readable record in the book: it is the slowest thing on this page by far
  $('rebuild').addEventListener('click', function () {
    window.busy.wrap($('rebuild'), fetch(base + '/graph/rebuild', { method: 'POST' }).then(parse),
                     { label: 'scanning every record…', note: $('graph-note') }).then(function (r) {
      note(r.ok ? ('scanned ' + r.j.records_scanned + ' record(s), ' + r.j.edges + ' edge(s)')
                : r.j.error);
      load();
    }).catch(function (e) { note(String((e && e.message) || e)); });
  });
  $('edge-form').addEventListener('submit', function (e) {
    e.preventDefault();
    var fd = new FormData(e.target);
    fd.append('path', $('path').value.trim());
    window.busy.wrap(window.busy.submitOf(e.target),
                     fetch(base + '/graph/edge', { method: 'POST', body: fd }).then(parse),
                     { label: 'staging…', note: $('graph-note') }).then(function (r) {
      if (!r.ok) return note(r.j.error);
      note('edge staged — review & push to land it');
      load();
    }).catch(function (err) { note(String((err && err.message) || err)); });
  });
})();
