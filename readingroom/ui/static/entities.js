// Entity search (E3): reads only. Every string from a record goes in through textContent.
(function () {
  var A = window.ENTITIES.archive, B = window.ENTITIES.book;
  var $ = function (id) { return document.getElementById(id); };
  var api = '/api/archives/' + encodeURIComponent(A) + '/books/' + encodeURIComponent(B) + '/entities/search';
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  function row(h) {
    var tr = el('tr');
    tr.appendChild(el('td', 'mono', h.kind || ''));
    var name = el('td');
    name.appendChild(el('strong', '', h.display_name || h.label || h.name || h.path));
    var aliases = Array.isArray(h.aliases) ? h.aliases.filter(function (a) { return typeof a === 'string'; }) : [];
    if (aliases.length) name.appendChild(el('div', 'faint', 'also: ' + aliases.join(', ')));
    if (h.absorbed_by) name.appendChild(el('div', 'note danger', 'retired: absorbed by ' + h.absorbed_by));
    if (h.staged) name.appendChild(el('div', 'faint', 'staged, not pushed yet'));
    tr.appendChild(name);
    var where = [];
    if (h.distance_m != null) where.push(h.distance_m + ' m away');
    if (h.starts_at) where.push(h.starts_at);
    if (h.match) where.push('matched ' + h.match);
    tr.appendChild(el('td', 'mono faint', where.join(' · ')));
    var td = el('td', 'mono');
    var code = el('code', '', h.uri || h.path);
    td.appendChild(code);
    if (h.uri && navigator.clipboard) {
      var b = el('button', 'secondary', 'copy');
      b.type = 'button';
      b.addEventListener('click', function () { navigator.clipboard.writeText(h.uri); b.textContent = 'copied'; });
      td.appendChild(document.createTextNode(' '));
      td.appendChild(b);
    }
    tr.appendChild(td);
    return tr;
  }
  $('ent-form').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var p = new URLSearchParams();
    [['q', 'ent-q'], ['kind', 'ent-kind'], ['lat', 'ent-lat'], ['lon', 'ent-lon'], ['date', 'ent-date']].forEach(function (f) {
      var v = $(f[1]).value.trim(); if (v) p.set(f[0], v);
    });
    var rows = $('ent-rows'); rows.textContent = '';
    $('ent-note').textContent = 'searching…';
    fetch(api + '?' + p.toString()).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (r) {
        if (!r.ok) { $('ent-note').textContent = r.j.error || 'search failed'; return; }
        var j = r.j;
        $('ent-note').textContent = j.total + ' match(es) in ' + j.scanned + ' record(s)' +
          (Array.isArray(j.unreadable) && j.unreadable.length ? ' · ' + j.unreadable.length + ' record(s) could not be read, so an empty answer is not "none"' : '') +
          (Array.isArray(j.odd) && j.odd.length ? ' · ' + j.odd.length + ' record(s) carry a malformed alias list' : '');
        (j.results || []).forEach(function (h) { rows.appendChild(row(h)); });
      }).catch(function (e) { $('ent-note').textContent = String((e && e.message) || e); });
  });
})();
