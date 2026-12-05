// Namespaces (docs/namespaces-ui-plan.md, U2 + U3): the overview, then one namespace at a time.
// Reads only: GET /api/archives/<a>/namespaces?parent=… and /api/archives/<a>/namespaces/<path>.
// The desk (pinned + recent namespaces) is a per-viewer convenience kept in this browser only.
(function () {
  var A = window.NS.archive, PATH = window.NS.path || '/';
  var $ = function (id) { return document.getElementById(id); };
  var enc = encodeURIComponent;

  function el(tag, attrs, kids) {
    var n = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === 'text') n.textContent = attrs[k]; else n.setAttribute(k, attrs[k]);
    });
    (kids || []).forEach(function (c) { if (c) n.appendChild(c); });
    return n;
  }
  function nsHref(path) {
    return '/n/' + enc(A) + (path === '/' ? '' : path.split('/').map(enc).join('/'));
  }
  function fail(msg) { var e = $('ns-error'); e.textContent = msg; e.hidden = false; }
  function get(url) {
    return fetch(url).then(function (r) {
      return r.text().then(function (t) {
        var j = null;
        try { j = JSON.parse(t); } catch (e) { /* a non-JSON error page */ }
        if (!r.ok) throw new Error((j && j.error) || ('The room answered HTTP ' + r.status));
        if (j === null) throw new Error('The room sent an answer that is not JSON');
        return j;
      });
    });
  }

  // -- the desk: pinned + recent, this browser only ---------------------------------------------------
  var KEY = 'rr.ns.desk.' + A;
  function desk() {
    var d;
    try { d = JSON.parse(localStorage.getItem(KEY)); } catch (e) { d = null; }
    d = (d && typeof d === 'object') ? d : {};
    return {pinned: Array.isArray(d.pinned) ? d.pinned : [], recent: Array.isArray(d.recent) ? d.recent : []};
  }
  function saveDesk(d) { try { localStorage.setItem(KEY, JSON.stringify(d)); } catch (e) { /* private window */ } }
  function noteRecent(path) {
    if (path === '/') return;
    var d = desk();
    d.recent = [path].concat(d.recent.filter(function (p) { return p !== path; })).slice(0, 8);
    saveDesk(d);
  }
  function togglePin(path) {
    var d = desk(), i = d.pinned.indexOf(path);
    if (i >= 0) d.pinned.splice(i, 1); else d.pinned.push(path);
    saveDesk(d);
    return i < 0;
  }
  function drawDesk() {
    var d = desk(), seen = {}, items = [];
    d.pinned.concat(d.recent).forEach(function (p) { if (!seen[p]) { seen[p] = 1; items.push(p); } });
    if (!items.length) return;
    var list = $('ns-desk-list');
    items.forEach(function (p) {
      list.appendChild(el('a', {href: nsHref(p), text: (d.pinned.indexOf(p) >= 0 ? '★ ' : '') + p}));
    });
    $('ns-desk').hidden = false;
  }

  // -- breadcrumb --------------------------------------------------------------------------------------
  function drawCrumbs(path) {
    var nav = $('ns-crumbs');
    nav.appendChild(el('a', {href: '/', text: 'home'}));
    nav.appendChild(el('span', {class: 'sep', text: '›'}));
    nav.appendChild(el('a', {href: nsHref('/'), text: A}));
    var segs = path.split('/').filter(Boolean);
    segs.forEach(function (s, i) {
      nav.appendChild(el('span', {class: 'sep', text: '/'}));
      nav.appendChild(el('a', {href: nsHref('/' + segs.slice(0, i + 1).join('/')), text: s}));
    });
  }

  function roleCell(n) {
    if (!n.roles || !n.roles.length) return el('td', {class: 'note', text: '—'});
    var td = el('td', {text: n.roles.join(', ')});
    if (n.role_origin === 'inherited') td.appendChild(el('span', {class: 'origin', text: '↑ inherited'}));
    return td;
  }

  // -- overview: one level ------------------------------------------------------------------------------
  function drawOverview(parent, data) {
    $('ns-overview').hidden = false;
    var rows = $('ns-rows'), list = data.namespaces || [];
    function render(filter) {
      rows.textContent = '';
      var shown = list.filter(function (n) { return !filter || n.name.toLowerCase().indexOf(filter) >= 0; });
      shown.forEach(function (n) {
        var pinned = desk().pinned.indexOf(n.path) >= 0;
        var pin = el('button', {class: 'ns-pin', 'aria-pressed': String(pinned),
                                title: pinned ? 'Unpin from your desk' : 'Pin to your desk', text: '★'});
        pin.addEventListener('click', function () {
          pin.setAttribute('aria-pressed', String(togglePin(n.path)));
        });
        rows.appendChild(el('tr', {}, [
          el('td', {}, [el('a', {href: nsHref(n.path), class: 'mono', text: n.name})]),
          roleCell(n),
          el('td', {class: 'n', text: String(n.counts.repos)}),
          el('td', {class: 'n', text: String(n.counts.volumes)}),
          el('td', {class: 'n', text: String(n.counts.namespaces)}),
          el('td', {}, [pin]),
        ]));
      });
      $('ns-count').textContent = shown.length + ' of ' + list.length;
      if (!list.length) rows.appendChild(el('tr', {}, [el('td', {colspan: '6', class: 'note',
        text: parent === '/' ? 'You are on no projects in this archive yet.' : 'Nothing under this namespace.'})]));
    }
    $('ns-filter').addEventListener('input', function (e) { render(e.target.value.trim().toLowerCase()); });
    render('');
  }

  // -- focus: one namespace -------------------------------------------------------------------------------
  function bookRow(b, kind) {
    var open = el('a', {href: '/browse/' + enc(A) + '/' + enc(b.uuid), text: 'open'});
    return el('tr', {}, [
      el('td', {class: 'mono', text: b.label || b.uuid}),
      el('td', {class: 'n', text: b.channel == null ? '—' : 'ch' + b.channel}),
      el('td', {class: 'note', text: b.has_key ? '' : 'no key yet'}),
      el('td', {}, [b.has_key ? open : null]),
    ]);
  }
  function drawFocus(ns) {
    $('ns-focus').hidden = false;
    var panel = $('ns-panel');
    function show(tab) {
      panel.textContent = '';
      document.querySelectorAll('.ns-tabs button').forEach(function (b) {
        b.setAttribute('aria-selected', String(b.dataset.tab === tab));
      });
      var items = ns[tab] || [];
      if (!items.length) { panel.appendChild(el('p', {class: 'note', text: 'None here.'})); return; }
      var t = el('table', {class: 'ns-table'});
      var tb = el('tbody');
      items.forEach(function (it) {
        tb.appendChild(tab === 'namespaces'
          ? el('tr', {}, [el('td', {}, [el('a', {href: nsHref(it.path), class: 'mono', text: it.name})])])
          : bookRow(it, tab));
      });
      t.appendChild(tb);
      panel.appendChild(t);
    }
    document.querySelectorAll('.ns-tabs button').forEach(function (b) {
      b.addEventListener('click', function () { show(b.dataset.tab); });
    });
    show(ns.repos && ns.repos.length ? 'repos' : 'volumes');
  }

  drawCrumbs(PATH);
  if (PATH === '/') {
    $('ns-title').textContent = A;
    $('ns-sub').textContent = 'namespaces · one level at a time';
    drawDesk();
    get('/api/archives/' + enc(A) + '/namespaces?parent=/').then(function (d) {
      if (d.source === 'projects') $('ns-source').hidden = false;
      drawOverview('/', d);
    }).catch(function (e) { fail(e.message); });
  } else {
    get('/api/archives/' + enc(A) + '/namespaces' + PATH.split('/').map(enc).join('/')).then(function (ns) {
      noteRecent(PATH);                       // only a namespace that exists goes on the desk
      $('ns-title').textContent = ns.name;
      var role = ns.roles && ns.roles.length ? 'you: ' + ns.roles.join(', ') : 'you hold no role here';
      $('ns-sub').textContent = A + ' · ' + ns.path + ' · ' + role;
      if (ns.source === 'projects') $('ns-source').hidden = false;
      drawFocus(ns);
    }).catch(function (e) { fail(e.message); });
  }
})();
