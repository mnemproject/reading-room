// The Archived tab (mnem-archivist docs/organization-build-plan.md O11, O17): archived BOOKS and NAMESPACES, with
// when and why each was archived. It READS NOTHING until it is opened: `rrArchived.mount` only wires a click, and the
// one request (GET /api/archives/<a>/archived?namespace=<path>) is made on that click.
// "Activate" only OPENS the home page's request form on the `activate` kind with the book or namespace filled in
// (home.js prefillFromLink): nothing is filed from here, and the custodian approves every activate.
(function () {
  var enc = encodeURIComponent;

  function el(tag, attrs, kids) {
    var n = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === 'text') n.textContent = attrs[k]; else n.setAttribute(k, attrs[k]);
    });
    (kids || []).forEach(function (c) { if (c) n.appendChild(c); });
    return n;
  }

  // scope: 'book' (key = the book uuid) or 'namespace' (key = its path)
  function activateHref(archive, scope, key) {
    return '/?archive=' + enc(archive) + '&ask=activate&scope=' + enc(scope) + '&key=' + enc(key) + '#request-form';
  }

  function nsHref(archive, path) {
    return '/n/' + enc(archive) + path.split('/').map(enc).join('/') + (path === '/design' ? '/' : '');
  }

  function when(at) {
    if (!at) return 'when not recorded';
    var d = new Date(at);
    return isNaN(d.getTime()) ? String(at) : d.toLocaleString();
  }

  function activateLink(archive, scope, key, onActivate) {
    var a = el('a', {class: 'btn secondary', href: activateHref(archive, scope, key),
                     title: 'opens the request form; nothing is filed until you submit it there', text: 'Activate'});
    if (onActivate) a.addEventListener('click', onActivate);
    return a;
  }

  function render(panel, archive, d, onActivate) {
    panel.textContent = '';
    var books = d.books || [], spaces = d.namespaces || [];
    if (!books.length && !spaces.length) {
      panel.appendChild(el('p', {class: 'note', text: 'Nothing archived here that this room can read.'}));
      if (d.note) panel.appendChild(el('p', {class: 'note', text: d.note}));
      return;
    }
    if (spaces.length) {
      panel.appendChild(el('h4', {text: 'Archived namespaces'}));
      var ts = el('table', {class: 'ns-table archived-table'});
      ts.appendChild(el('thead', {}, [el('tr', {}, [el('th', {text: 'namespace'}), el('th', {text: 'archived'}),
                                                     el('th', {text: 'why'}), el('th', {})])]));
      var tbs = el('tbody');
      spaces.forEach(function (n) {
        tbs.appendChild(el('tr', {'data-namespace': n.path}, [
          el('td', {class: 'mono'}, [el('a', {href: nsHref(archive, n.path), text: n.path})]),
          el('td', {text: when(n.archived_at)}),
          el('td', {text: n.reason || 'no reason recorded'}),
          el('td', {}, [n.activate ? activateLink(archive, 'namespace', n.path, onActivate) : null]),
        ]));
      });
      ts.appendChild(tbs);
      panel.appendChild(ts);
    }
    if (books.length) {
      panel.appendChild(el('h4', {text: 'Archived books'}));
      var t = el('table', {class: 'ns-table archived-table'});
      t.appendChild(el('thead', {}, [el('tr', {}, [
        el('th', {text: 'book'}), el('th', {text: 'namespace'}), el('th', {text: 'archived'}),
        el('th', {text: 'why'}), el('th', {})])]));
      var tb = el('tbody');
      books.forEach(function (b) {
        tb.appendChild(el('tr', {'data-book': b.uuid}, [
          el('td', {}, [el('a', {href: '/browse/' + enc(archive) + '/' + enc(b.uuid), text: b.label || b.uuid}),
                        el('div', {class: 'mono note', text: b.channel == null ? '' : 'ch' + b.channel})]),
          el('td', {class: 'mono', text: b.namespace || '—'}),
          el('td', {text: when(b.archived_at)}),
          el('td', {text: b.reason || 'no reason recorded'}),
          el('td', {}, [activateLink(archive, 'book', b.uuid, onActivate)]),
        ]));
      });
      t.appendChild(tb);
      panel.appendChild(t);
    }
    if (d.note) panel.appendChild(el('p', {class: 'note', text: d.note}));
  }

  // What was read is kept at most this long: opening the tab again within it draws what was read, after it asks again.
  var MAX_AGE_MS = 30000;

  // mount(opts): opts.archive() and opts.path() name what to read WHEN OPENED; opts.panel is where rows go;
  // opts.shown(), when given, says whether the tab is still the one on screen (the focus page shares its panel).
  // Returns open(): the caller's tab handler calls it on the click, and only then is the room asked. What was read
  // is kept for MAX_AGE_MS, and forgotten as soon as an Activate link is followed, so the tab is never older than that.
  function mount(opts, clock) {
    var now = clock || function () { return Date.now(); };
    var key = null, data = null, at = 0, inflight = false;
    function forget() { key = null; data = null; }
    function shown() { return !opts.shown || opts.shown(); }
    var open = function open() {
      var archive = opts.archive(), path = opts.path() || '/', panel = opts.panel;
      if (!archive) return;
      var want = archive + '\n' + path;
      if (key === want && data && now() - at < MAX_AGE_MS) { render(panel, archive, data, forget); return; }
      panel.textContent = '';
      panel.appendChild(el('p', {class: 'note', text: 'reading archived work…'}));
      if (key === want && inflight) return;
      key = want; data = null; inflight = true;
      fetch('/api/archives/' + enc(archive) + '/archived?namespace=' + enc(path)).then(function (r) {
        return r.text().then(function (t) {
          var j = null;
          try { j = JSON.parse(t); } catch (e) { /* not JSON */ }
          if (!r.ok) throw new Error((j && j.error) || ('The room answered HTTP ' + r.status));
          return j || {};
        });
      }).then(function (d) {
        inflight = false;
        if (key !== want) return;
        data = d; at = now();
        if (shown()) render(panel, archive, d, forget);
      }).catch(function (e) {
        inflight = false;
        if (key !== want) return;
        key = null;             // a failed read is asked again on the next opening
        // the panel may now be another tab's (the focus page shares one): an error is drawn only where it belongs
        if (!shown()) return;
        panel.textContent = '';
        panel.appendChild(el('p', {class: 'danger', text: e.message}));
      });
    };
    open.forget = forget;
    return open;
  }

  window.rrArchived = {mount: mount, activateHref: activateHref, MAX_AGE_MS: MAX_AGE_MS};
})();
