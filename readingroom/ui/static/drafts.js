// The drafts list: every draft (open first, closed below), the running pulls, and a form for a new draft.
(function () {
  var D = window.DR, el = D.el, $ = function (id) { return document.getElementById(id); };
  var polling = false;

  function act(did, what) {
    return function (ev) {
      var b = ev.currentTarget; b.disabled = true;
      D.post('/api/drafts/' + encodeURIComponent(did) + '/' + what).then(function (r) {
        b.disabled = false;
        if (!r.ok) { window.alert(D.err(r)); return; }
        load();
      });
    };
  }

  function card(d) {
    var open = d.state !== 'closed', base = '/drafts/' + encodeURIComponent(d.id);
    var colls = (d.collections || []).map(function (c) { return c.label || c.name; });
    return el('article', { className: 'dr-card' + (open ? '' : ' dr-closed') }, [
      el('div', { className: 'dr-card-head' }, [
        el('h3', {}, [el('a', { href: base }, [d.name])]),
        el('span', { className: 'chip' + (open ? ' ok' : '') }, [d.state])
      ]),
      el('ul', { className: 'dr-facts mono' }, [
        el('li', {}, ['items ' + (d.items || 0) + ' · ticked ' + (d.ticked || 0) +
          ' · last pull ' + (d.last_pull || 'never') + (d.closed_at ? ' · closed ' + d.closed_at : '')]),
        (d.origins || []).length ? el('li', {}, ['from: '].concat(d.origins.map(function (o, i) {
          var t = (i ? '; ' : '') + D.origin(o);
          return o.removed ? el('s', { title: 'removed' }, [t]) : t;
        }))) : el('li', {}, ['from: nothing (an empty structure)']),
        (d.connections || []).length ? el('li', {}, ['to: ' + d.connections.map(function (c) { return c.label + ' (' + c.uri + ')'; }).join('; ')]) : null,
        colls.length ? el('li', {}, ['collections: ' + colls.join(', ')]) : null
      ]),
      el('div', { className: 'dr-actions' }, [
        el('a', { className: 'btn primary', href: base }, ['Open']),
        el('button', { type: 'button', disabled: !open || !(d.origins || []).length, onclick: act(d.id, 'pull') }, ['Pull']),
        el('button', { type: 'button', disabled: !open, onclick: act(d.id, 'reapply') }, ['Reapply']),
        open ? el('button', { type: 'button', className: 'secondary', onclick: function (ev) {
          if (window.confirm('Close "' + d.name + '"? It stays listed, read-only, with its history.')) act(d.id, 'close')(ev);
        } }, ['Close'])
          : el('button', { type: 'button', className: 'secondary', onclick: act(d.id, 'reopen') }, ['Reopen'])
      ])
    ]);
  }

  function showJobs(jobs, names) {
    var box = D.clear($('dr-jobs'));
    var recent = jobs.slice(-8).reverse();
    if (!recent.length) { box.appendChild(el('p', { className: 'note' }, ['Nothing running.'])); return; }
    box.appendChild(el('ul', { className: 'dr-facts mono' }, recent.map(function (j) {
      var res = j.result ? ' · ' + j.result.items + ' items, ' + j.result.new + ' new, ' + j.result.gone + ' gone' : '';
      return el('li', { className: j.state === 'failed' ? 'danger' : '' }, [
        j.kind + ' ' + (names[j.draft] || j.draft) + ' · ' + j.state + ' · ' + j.started + res + (j.error ? ' · ' + j.error : '')]);
    })));
  }

  var names = {};
  function running(jobs) { return jobs.some(function (j) { return j.state === 'running'; }); }
  function poll() {
    if (polling) return;
    polling = true;
    (function tick() {
      D.getJ('/api/drafts/jobs').then(function (r) {
        var jobs = (r.j && r.j.jobs) || [];
        showJobs(jobs, names);
        if (running(jobs)) { setTimeout(tick, 2000); return; }
        polling = false;
        load();
      });
    })();
  }

  function load() {
    return D.getJ('/api/drafts').then(function (r) {
      var all = (r.j && r.j.drafts) || [], jobs = (r.j && r.j.jobs) || [];
      all.forEach(function (d) { names[d.id] = d.name; });
      var list = D.clear($('dr-list'));
      if (!all.length) list.appendChild(el('p', { className: 'note' }, ['No drafts yet. Make one above.']));
      all.filter(function (d) { return d.state !== 'closed'; }).forEach(function (d) { list.appendChild(card(d)); });
      var closed = all.filter(function (d) { return d.state === 'closed'; });
      if (closed.length) {
        list.appendChild(el('h3', { className: 'dr-sep' }, ['Closed']));
        closed.forEach(function (d) { list.appendChild(card(d)); });
      }
      showJobs(jobs, names);
      if (running(jobs)) poll();
    });
  }

  function syncKind() {
    var k = $('dr-kind').value;
    Array.prototype.forEach.call(document.querySelectorAll('#dr-new [data-kind]'), function (n) {
      n.hidden = !k || n.getAttribute('data-kind').split(' ').indexOf(k) < 0;
    });
  }
  $('dr-kind').addEventListener('change', syncKind);
  syncKind();

  $('dr-new').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var f = ev.target.elements, k = f.kind.value, note = $('dr-new-note');
    var data = { name: f.namedItem('name').value, kind: k, mount: k ? f.mount.value.trim() : '' };
    if (k === 'folder') data.path = f.path.value.trim();
    if (k === 'channel') data.uri = f.uri.value.trim();
    D.say(note, 'creating…');
    D.post('/api/drafts', data).then(function (r) {
      if (!r.ok) { D.say(note, D.err(r), true); return; }
      D.say(note, 'Made "' + r.j.name + '"' + (r.j.job ? '; the first pull is running.' : '.'));
      ev.target.reset(); syncKind(); load();
    });
  });

  load();
})();
