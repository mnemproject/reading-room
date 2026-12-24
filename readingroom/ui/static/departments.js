// departments.js — people by department (readingroom/departments.py). READ ONLY: nothing here signs or files.
// Reads GET /api/archives/<a>/departments, and .../departments/archived only when the Archived tab is opened.
(function () {
  var A = window.DP.archive, enc = encodeURIComponent;
  var $ = function (id) { return document.getElementById(id); };
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function tag(text, title) { var t = el('span', 'dp-tag', text); if (title) t.title = title; return t; }
  function fail(msg) { var e = $('dp-error'); e.textContent = msg; e.hidden = false; }
  function short(a) { return a && a.length > 14 ? a.slice(0, 6) + '…' + a.slice(-6) : a; }
  function addr(a) { var s = el('span', 'dp-addr', short(a)); s.title = a; return s; }
  // what the directory says an address is: person, machine, agent, department machine, or 'cannot tell'
  function kind(k) {
    var t = tag(k || 'cannot tell', k === 'checking' ? 'asking your custodian what this address is'
                                                      : 'what the directory says this address is');
    t.className += ' dp-kind' + (k === 'agent' ? ' dp-kind-agent' : '');
    return t;
  }

  function personRow(p) {
    var tr = el('tr');
    var who = el('td'); who.appendChild(el('strong', null, p.name || p.handle));
    if (p.name) who.appendChild(el('span', 'dp-tag', p.handle));
    tr.appendChild(who);
    tr.appendChild(el('td', null, p.seat));
    var via = el('td');
    p.via.forEach(function (v, i) {
      if (i) via.appendChild(document.createTextNode(' · '));
      via.appendChild(addr(v.address));
      via.appendChild(tag(v.root ? 'root' : (v.machine || 'machine'), v.seat));
      via.appendChild(kind(v.kind));
    });
    tr.appendChild(via);
    return tr;
  }

  function machineRow(m, mayConnect) {
    var tr = el('tr');
    var n = el('td'); n.appendChild(el('strong', null, m.machine));
    n.appendChild(tag(m.kind)); n.appendChild(tag('owner ' + m.owner.department));
    if (m.status !== 'active') n.appendChild(tag(m.status));
    tr.appendChild(n);
    var ad = el('td');
    m.addresses.forEach(function (a, i) {
      if (i) ad.appendChild(document.createTextNode(' · '));
      ad.appendChild(addr(a.address));
      ad.appendChild(kind(a.kind));
      if (a.seat) ad.appendChild(tag(a.seat));
    });
    if (m.flag) ad.appendChild(el('div', 'dp-warn', m.flag));
    tr.appendChild(ad);
    var c = el('td');
    if (mayConnect) {
      var d = mayConnect.machines.filter(function (x) { return x.machine === m.machine; })[0];
      if (d) { c.appendChild(tag(d.allowed ? 'you may ' + d.mode : 'you may not connect', d.reason)); }
    } else { c.appendChild(el('span', 'note', '—')); }
    tr.appendChild(c);
    return tr;
  }

  function table(head, rows) {
    var t = el('table', 'dp-table'), th = el('thead'), r = el('tr');
    head.forEach(function (h) { r.appendChild(el('th', null, h)); });
    th.appendChild(r); t.appendChild(th);
    var tb = el('tbody'); rows.forEach(function (x) { tb.appendChild(x); }); t.appendChild(tb);
    return t;
  }

  function department(d, v) {
    var s = el('section', 'dp-dept');
    var h = el('h3'); var a = el('a', null, d.path); a.href = '/n/' + enc(A) + d.path.split('/').map(enc).join('/') + '/';      // the slash: a folder may be called what a page of ours is called
    h.appendChild(a); h.appendChild(tag('channel ' + d.channel));
    s.appendChild(h);
    if (!d.seats_read) s.appendChild(el('p', 'note', 'The seats on this channel could not be read here.'));
    if (d.people.length) s.appendChild(table(['person', 'seat', 'through'], d.people.map(personRow)));
    else if (d.seats_read && !d.unknown.length) s.appendChild(el('p', 'note', 'No one holds a seat here.'));
    if (d.unknown.length) {
      var u = el('p', 'note', v.directory.available
        ? 'Seats whose address the directory does not list: '
        : 'Seats (the directory is not readable here, so these are addresses): ');
      d.unknown.forEach(function (x, i) {
        if (i) u.appendChild(document.createTextNode(' · '));
        u.appendChild(addr(x.address)); u.appendChild(kind(x.kind)); u.appendChild(tag(x.seat));
      });
      s.appendChild(u);
    }
    if (d.machines.length) {
      s.appendChild(el('h4', null, 'Department machines'));
      s.appendChild(table(['machine', 'addresses', 'connect'], d.machines.map(function (m) {
        return machineRow(m, v.may_connect);
      })));
    }
    return s;
  }

  function matrix(v) {
    if (!v.matrix.length) return null;
    var paths = v.departments.map(function (d) { return d.path; });
    var t = el('table', 'dp-table dp-matrix'), th = el('thead'), r = el('tr');
    r.appendChild(el('th', null, 'person'));
    paths.forEach(function (p) { r.appendChild(el('th', null, p)); });
    th.appendChild(r); t.appendChild(th);
    var tb = el('tbody');
    v.matrix.forEach(function (m) {
      var tr = el('tr'); tr.appendChild(el('td', null, m.name || m.handle));
      paths.forEach(function (p) {
        tr.appendChild(el('td', 'cell', m.cells[p] === 'actant' ? 'A' : m.cells[p] === 'listener' ? 'L' : ''));
      });
      tb.appendChild(tr);
    });
    t.appendChild(tb);
    var wrap = el('section', 'dp-dept'); wrap.appendChild(el('h3', null, 'People × departments'));
    wrap.appendChild(el('p', 'note', 'A = actant (read and write), L = listener (read). From the chain\'s seats.'));
    wrap.appendChild(t);
    return wrap;
  }

  function peopleList(v) {
    if (!v.people.length) return null;
    var wrap = el('section', 'dp-dept'); wrap.appendChild(el('h3', null, 'People, machines and addresses'));
    v.people.forEach(function (p) {
      var box = el('div'); var h = el('h4', null, p.name || p.handle);
      h.appendChild(tag(p.handle)); if (p.status !== 'active') h.appendChild(tag(p.status));
      p.departments.forEach(function (d) { h.appendChild(tag(d.path + ' · ' + d.seat)); });
      box.appendChild(h);
      var rows = [];
      p.addresses.forEach(function (a) {
        var tr = el('tr'); tr.appendChild(el('td', null, 'root')); var c = el('td'); c.appendChild(addr(a.address));
        c.appendChild(kind(a.kind)); tr.appendChild(c);
        tr.appendChild(el('td', null, a.status)); rows.push(tr);
      });
      p.machines.forEach(function (m) {
        m.addresses.forEach(function (a) {
          var tr = el('tr'); var n = el('td', null, m.machine);
          n.appendChild(tag(m.kind)); if (m.holds_root) n.appendChild(tag('holds the root'));
          tr.appendChild(n); var c = el('td'); c.appendChild(addr(a.address)); c.appendChild(kind(a.kind));
          tr.appendChild(c);
          tr.appendChild(el('td', null, a.status)); rows.push(tr);
        });
      });
      if (rows.length) box.appendChild(table(['machine', 'address', 'status'], rows));
      wrap.appendChild(box);
    });
    return wrap;
  }

  function render(host, v, withPeople) {
    while (host.firstChild) host.removeChild(host.firstChild);
    if (!v.departments.length) {
      host.appendChild(el('p', 'note', v.archived ? 'No archived department.' : 'No department found on this archive.'));
    }
    var m = withPeople ? matrix(v) : null; if (m) host.appendChild(m);
    v.departments.forEach(function (d) { host.appendChild(department(d, v)); });
    var p = withPeople ? peopleList(v) : null; if (p) host.appendChild(p);
  }

  function load(path, host, withPeople) {
    return fetch('/api/archives/' + enc(A) + path).then(function (r) {
      return r.json().then(function (j) { return { ok: r.ok, j: j }; });
    }).then(function (r) {
      if (!r.ok) { fail(r.j.error || 'could not read'); return; }
      var d = r.j.directory;
      if (d && !d.available) {
        var n = $('dp-directory'); n.hidden = false;
        n.textContent = 'The directory is not readable with this identity (' + (d.why || 'no reason given') +
          '), so people appear as addresses. Seats are read from the chain.';
      }
      render(host, r.j, withPeople);
      // some addresses are still 'checking' (the room asks the custodian in the background): read again shortly
      if (r.j.checking && (tries[path] = (tries[path] || 0) + 1) < 40) {
        setTimeout(function () { load(path, host, withPeople); }, 3000);
      }
    }).catch(function (e) { fail(String(e)); });
  }

  var tries = {};
  var archivedLoaded = false;
  Array.prototype.forEach.call(document.querySelectorAll('[data-dtab]'), function (b) {
    b.addEventListener('click', function () {
      var which = b.getAttribute('data-dtab');
      Array.prototype.forEach.call(document.querySelectorAll('[data-dtab]'), function (x) {
        x.setAttribute('aria-selected', x === b ? 'true' : 'false');
      });
      $('dp-active').hidden = which !== 'active';
      $('dp-archived').hidden = which !== 'archived';
      if (which === 'archived' && !archivedLoaded) {
        archivedLoaded = true;
        load('/departments/archived', $('dp-archived'), false);
      }
    });
  });
  load('/departments', $('dp-active'), true);
})();
