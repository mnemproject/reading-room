// usage.js — what the conversation records in this archive's principal book used: totals, cost by month (one
// series, so no legend: the heading names it), and a table by actant, agent or model. Read only, from
// GET /api/archives/<a>/usage; the numbers are the ones the records stored, never repriced here.
(function () {
  var A = window.USAGE.archive;
  var $ = function (id) { return document.getElementById(id); };
  var base = '/api/archives/' + encodeURIComponent(A) + '/usage';
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function get(params) {
    var q = new URLSearchParams(params).toString();
    return fetch(base + '?' + q).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .catch(function (e) { return { ok: false, j: { error: String(e && e.message || e) } }; });
  }
  function n(x) { return (x || 0).toLocaleString(); }
  function usd(m) { return m == null ? 'unpriced' : '$' + (m / 1e6).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
  function tokensIn(r) { return (r.input || 0) + (r.cache_write || 0) + (r.cache_read || 0); }
  function range() { return { since: $('u-since').value || '', until: $('u-until').value || '' }; }

  function tiles(out) {
    var t = out.totals || {}, box = $('u-tiles'); box.textContent = '';
    [['cost', usd(t.cost_usd_micros)], ['tokens in', n(tokensIn(t))], ['from cache', n(t.cache_read)],
     ['tokens out', n(t.output)], ['replies', n(t.replies)], ['records', n(out.records)]].forEach(function (p) {
      var c = el('div', 'stat-card'); c.appendChild(el('div', 'v', p[1])); c.appendChild(el('div', 'k', p[0])); box.appendChild(c);
    });
  }

  function chart(out) {
    var box = $('u-chart'), tip = $('u-tip'); box.textContent = '';
    var rows = out.rows || [];
    if (!rows.length) { box.appendChild(el('span', 'note', 'No saved conversation in this range carries usage yet.')); return; }
    var max = Math.max.apply(null, rows.map(function (r) { return r.cost_usd_micros || 0; })) || 1;
    var peak = rows.reduce(function (a, r) { return (r.cost_usd_micros || 0) > (a.cost_usd_micros || 0) ? r : a; }, rows[0]);
    rows.forEach(function (r) {
      var col = el('div', 'col'); col.tabIndex = 0;
      col.setAttribute('aria-label', r.month + ': ' + usd(r.cost_usd_micros) + ', ' + n(tokensIn(r)) + ' tokens in, ' + n(r.output) + ' out');
      if (r === peak) col.appendChild(el('div', 'top mono', usd(r.cost_usd_micros)));   // one direct label: the peak
      var bar = el('div', 'bar'); bar.style.height = Math.max(1, Math.round(140 * (r.cost_usd_micros || 0) / max)) + 'px';
      col.appendChild(bar); col.appendChild(el('div', 'lbl mono', r.month));
      function show(ev) {
        tip.textContent = r.month + ' · ' + usd(r.cost_usd_micros) + ' · ' + n(tokensIn(r)) + ' in · ' + n(r.output) + ' out · ' + n(r.replies) + ' replies';
        tip.hidden = false;
        var b = col.getBoundingClientRect();
        tip.style.left = Math.min(window.innerWidth - tip.offsetWidth - 8, Math.max(8, b.left + b.width / 2 - tip.offsetWidth / 2)) + 'px';
        tip.style.top = Math.max(8, b.top - tip.offsetHeight - 6) + 'px';
      }
      col.addEventListener('mouseenter', show); col.addEventListener('focus', show);
      col.addEventListener('mouseleave', function () { tip.hidden = true; }); col.addEventListener('blur', function () { tip.hidden = true; });
      box.appendChild(col);
    });
  }

  function table(out) {
    var by = out.by, t = $('u-table'); t.textContent = '';
    $('u-table-title').textContent = 'By ' + by;
    var keys = by === 'actant' ? ['identity', 'agent', 'model'] : [by];
    var head = el('tr');
    keys.forEach(function (k) { head.appendChild(el('th', '', k)); });
    [['replies', 'replies'], ['in', 'tokens in'], ['cache', 'from cache'], ['out', 'tokens out'], ['cost', 'cost']].forEach(function (p) { head.appendChild(el('th', 'n', p[1])); });
    t.appendChild(head);
    (out.rows || []).forEach(function (r) {
      var tr = el('tr');
      keys.forEach(function (k) { tr.appendChild(el('td', 'mono', r[k])); });
      [n(r.replies), n(tokensIn(r)), n(r.cache_read), n(r.output), usd(r.cost_usd_micros)].forEach(function (v) { tr.appendChild(el('td', 'n', v)); });
      t.appendChild(tr);
    });
    if (!(out.rows || []).length) { var tr = el('tr'); var td = el('td', 'note', 'Nothing yet.'); td.colSpan = keys.length + 5; tr.appendChild(td); t.appendChild(tr); }
  }

  function meta(out) {
    var bits = [out.records + ' record(s)'];
    if (out.unmeasured) bits.push(out.unmeasured + ' saved before usage was kept (not added)');
    if (out.shared_exchanges) bits.push(out.shared_exchanges + ' exchange(s) also saved on another chain, counted here in full');
    if ((out.prices || []).length) bits.push('prices: ' + out.prices.join(', '));
    if ((out.unpriced || []).length) bits.push('unpriced: ' + out.unpriced.join(', '));
    $('u-meta').textContent = bits.join(' · ');
  }

  function load() {
    $('u-note').textContent = 'reading…';
    var r = range();
    Promise.all([get({ by: $('u-by').value, since: r.since, until: r.until }), get({ by: 'month', since: r.since, until: r.until })])
      .then(function (res) {
        var main = res[0], months = res[1];
        if (!main.ok || main.j.error) { $('u-note').textContent = main.j.error || 'could not read the usage'; return; }
        $('u-note').textContent = '';
        tiles(main.j); table(main.j); meta(main.j);
        if (months.ok && !months.j.error) chart(months.j);
      });
  }
  ['u-by', 'u-since', 'u-until'].forEach(function (id) { $(id).addEventListener('change', load); });
  load();
})();
