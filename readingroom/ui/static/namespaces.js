// Namespaces (docs/namespaces-ui-plan.md, U2 + U3): the overview, then one namespace at a time.
// Reads: GET /api/archives/<a>/namespaces?parent=… and /api/archives/<a>/namespaces/<path>. Neither lists an archived
// book or namespace (plan O11); the Archived tab (archived.js) asks /api/archives/<a>/archived only when clicked.
// No roles and no projects (O17): each row shows YOUR SEAT (actant or listener) read from the chain, and the seat
// actions (seats.js) are staged and shown on a sheet before anything is signed.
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
    return '/n/' + enc(A) + (path === '/' ? '' : path.split('/').map(enc).join('/')) + (path === '/design' ? '/' : '');   // …/design is the designer
  }
  function fail(msg) { var e = $('ns-error'); e.textContent = msg; e.hidden = false; }
  // the home page's request form, opened on `ask` with this namespace filled in (home.js prefillFromLink)
  function askHref(ask, path) {
    return '/?archive=' + enc(A) + '&ask=' + enc(ask) + '&namespace=' + enc(path) + '#request-form';
  }
  // "(unsorted)" and "(ch78)" are the room's words for what it does not know — never a name a request can carry
  function requestable(path) {
    var segs = path.split('/').filter(Boolean);
    return segs.length > 0 && !segs.some(function (s) { return s === '(unsorted)' || /^\((ch\d+|was .+)\)$/.test(s); });
  }
  function drawActions(path) {
    $('ns-actions').hidden = false;
    $('ns-new-namespace').href = askHref('create_namespace', path);
    $('ns-new-namespace').title = path === '/' ? 'ask your custodian for a new namespace'
                                               : 'ask your custodian for a namespace under ' + path;
    if (path !== '/' && requestable(path)) {
      $('ns-new-book').hidden = false; $('ns-new-book').href = askHref('create_book', path);
    } else if (path !== '/') {
      $('ns-actions').hidden = true;     // nothing can be asked for in a place the room cannot name
    }
  }
  function drawSource(d) {
    $('ns-renamed').textContent = d.renamed || ''; $('ns-renamed').hidden = !d.renamed;
    if (d.source !== 'records') return;
    $('ns-source-why').textContent = d.note || '';
    $('ns-source').hidden = false;
  }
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

  // YOUR SEAT on a namespace's channel, as the chain's member sets say: actant (read and write) or listener (read)
  function seatCell(n) {
    return el('td', {}, [window.rrSeats.seatChip(n)]);
  }

  // -- overview: one level ------------------------------------------------------------------------------
  function drawOverview(parent, data) {
    $('ns-overview').hidden = false;
    var openArchived = window.rrArchived.mount({archive: function () { return A; },
                                                path: function () { return parent; },
                                                panel: $('ns-overview-archived')});
    document.querySelectorAll('#ns-overview-tabs button').forEach(function (b) {
      b.addEventListener('click', function () {
        var archived = b.dataset.otab === 'archived';
        document.querySelectorAll('#ns-overview-tabs button').forEach(function (o) {
          o.setAttribute('aria-selected', String(o === b));
        });
        $('ns-overview-active').hidden = archived;
        $('ns-overview-archived').hidden = !archived;
        if (archived) openArchived();          // the ONE place the archived read is made: on the click
      });
    });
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
          seatCell(n),
          el('td', {class: 'n', text: String(n.counts.repos)}),
          el('td', {class: 'n', text: String(n.counts.volumes)}),
          el('td', {class: 'n', text: String(n.counts.namespaces)}),
          el('td', {}, [pin]),
        ]));
      });
      $('ns-count').textContent = shown.length + ' of ' + list.length;
      if (!list.length) rows.appendChild(el('tr', {}, [el('td', {colspan: '6', class: 'note',
        text: parent !== '/' ? 'Nothing under this namespace.' : (data.seated || {}).known === false ? 'None that this page knows of.' :
          'You are seated on no namespace in this archive yet, and none holds a book of yours.'})]));
    }
    $('ns-filter').addEventListener('input', function (e) { render(e.target.value.trim().toLowerCase()); });
    render('');
  }

  // -- focus: one namespace -------------------------------------------------------------------------------
  function bookRow(b, people) {
    var open = el('a', {href: '/browse/' + enc(A) + '/' + enc(b.uuid), text: 'open'});
    return el('tr', {}, [
      el('td', {class: 'mono', text: b.label || b.uuid}),
      el('td', {class: 'n', text: b.channel == null ? '—' : 'ch' + b.channel}),
      el('td', {}, [window.rrSeats.seatChip(b)]),
      el('td', {class: 'note'}, [b.has_key ? null : document.createTextNode('no key yet'),
                                 window.rrServices && b.services !== undefined ? window.rrServices.list(b) : null]),
      el('td', {}, [b.has_key ? open : null]),
      el('td', {}, [window.rrSeats.actions(A, b, people)]),
    ]);
  }
  function drawSeat(ns) {
    if (ns.channel == null) return;
    $('ns-seat').hidden = false;
    $('ns-seat-chip').appendChild(window.rrSeats.seatChip(ns));
    $('ns-seat-actions').appendChild(window.rrSeats.actions(A, ns, ns.people));
    if (ns.ask_key) {
      $('ns-seat-actions').appendChild(el('a', {id: 'ns-ask-key', class: 'btn secondary', text: 'Ask for its key',
                                                href: '/browse/' + enc(A) + '/' + enc(ns.ask_key)}));
      $('ns-seat-actions').appendChild(el('span', {class: 'dim', text: "Your custodian's software must be new enough to send folder keys. Until it is, the request waits with them."}));
    }
    // WHAT THE SEAT LETS YOU DO HERE (design §3): the room says only what the chain's seat supports
    var may = ns.may || {}, can = [];
    if (may.read) can.push('read everything below');
    if (may.write) can.push('write to the books below');
    if (may.seat_below) can.push('seat people on a namespace or book below');
    if (may.manage_listeners) can.push('add or remove listeners here');
    if (may.seat_here) can.push('seat people here');
    $('ns-seat-lets').textContent = !may.known ? 'your seat was not read, so nothing is claimed'
      : can.length ? 'your seat lets you: ' + can.join(' · ')
      : 'you hold no seat here: you can see it, and a seat comes from an actant above or the custodian';
    if (window.rrStar && ns.named !== false && ns.channel != null) {
      var host = $('ns-seat-lets').parentNode, note = el('span', {class: 'note mono'});
      window.rrStar.load(A).then(function (l) {
        var on = !l ? null : l.channels[ns.channel] ? true : (l.unknown ? null : false);
        host.appendChild(window.rrStar.namespaceButton(A, ns.path, on, note));
        host.appendChild(note);
      });
    }
  }
  function drawFocus(ns) {
    $('ns-focus').hidden = false;
    var panel = $('ns-panel');
    var current = null;
    var openArchived = window.rrArchived.mount({archive: function () { return A; },
                                                path: function () { return ns.path; }, panel: panel,
                                                shown: function () { return current === 'archived'; }});
    function show(tab) {
      current = tab;
      panel.textContent = '';
      document.querySelectorAll('#ns-focus .ns-tabs button').forEach(function (b) {
        b.setAttribute('aria-selected', String(b.dataset.tab === tab));
      });
      if (tab === 'archived') { openArchived(); return; }     // the archived read: made on this click only
      var items = ns[tab] || [];
      if (!items.length) { panel.appendChild(el('p', {class: 'note', text: 'None here.'})); return; }
      var t = el('table', {class: 'ns-table'});
      var tb = el('tbody');
      items.forEach(function (it) {
        tb.appendChild(tab === 'namespaces'
          ? el('tr', {}, [el('td', {}, [el('a', {href: nsHref(it.path), class: 'mono', text: it.name})])])
          : bookRow(it, ns.people));
      });
      t.appendChild(tb);
      panel.appendChild(t);
    }
    document.querySelectorAll('#ns-focus .ns-tabs button').forEach(function (b) {
      b.addEventListener('click', function () { show(b.dataset.tab); });
    });
    show(ns.repos && ns.repos.length ? 'repos' : 'volumes');
  }

  drawCrumbs(PATH);
  if (PATH === '/') {
    $('ns-title').textContent = A;
    $('ns-sub').textContent = 'namespaces · one level at a time';
    drawDesk();
    drawActions('/');
    get('/api/archives/' + enc(A) + '/namespaces?parent=/').then(function (d) {
      drawSource(d);
      if (d.unread && d.unread.length) {
        $('ns-unread').textContent = d.unread.length + ' book(s) could not be placed: the chain was not read for ' +
          'them and no record names their namespace.';
        $('ns-unread').hidden = false;
      }
      if (d.seated && d.seated.known === false) {
        $('ns-seated').textContent = 'This page could not look up all the folders your address is seated on, so some may be ' +
          'missing' + (d.seated.why && d.seated.why !== d.note ? ': ' + d.seated.why : '') + '.';
        $('ns-seated').hidden = false;
      }
      drawOverview('/', d);
    }).catch(function (e) { fail(e.message); });
  } else {
    get('/api/archives/' + enc(A) + '/namespaces' + PATH.split('/').map(enc).join('/')).then(function (ns) {
      noteRecent(PATH);                       // only a namespace that exists goes on the desk
      $('ns-title').textContent = ns.name;
      var seat = ns.seat ? 'you: ' + ns.seat : (ns.seat_known ? 'you hold no seat here' : 'your seat was not read');
      $('ns-sub').textContent = A + ' · ' + ns.path + ' · ' + seat +
        (ns.status === 'archived' ? ' · archived' + (ns.archived_namespace ? ' (inside ' + ns.archived_namespace + ')' : '') : '');
      drawSource(ns);
      drawSeat(ns);
      drawActions(ns.path);
      drawFocus(ns);
    }).catch(function (e) { fail(e.message); });
  }
})();
