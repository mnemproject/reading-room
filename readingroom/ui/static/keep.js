// keep.js: every version that was kept of a project (readingroom/keep.py). Every word from a record is set as TEXT (draftkit's el).
(function () {
  var D = window.DR, el = D.el, root = document.getElementById('kp'), A = root.dataset.archive, P = root.dataset.project;
  var enc = encodeURIComponent;
  function $(x) { return document.getElementById(x); }
  function note(t, bad) { D.say($('kp-note'), t, bad); }
  function size(n) { var u = ['bytes', 'KB', 'MB', 'GB', 'TB'], i = 0; while (n >= 1000 && i < 4) { n /= 1000; i++; } return (i && n < 100 ? n.toFixed(1) : Math.round(n)) + ' ' + u[i]; }
  function many(n, one, more) { return n + ' ' + (n === 1 ? one : more); }
  function when(s) { var d = new Date(s); return isNaN(d) ? s : d.toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }); }

  // ---- what waits: shown whole, with what it costs, and sent only on a second press
  function waiting(archive) {
    return D.getJ('/api/keep/' + enc(archive) + '/waiting').then(function (r) {
      if (!r.ok || !r.j.batch) return;
      var w = r.j, box = $('kp-batch'), base = '/api/archives/' + enc(archive) + '/books/' + enc(w.book), part = el('div', {});
      $('kp-waiting').hidden = false;
      part.appendChild(el('p', {}, [many(w.versions.length, 'version waits', 'versions wait') + ' on this computer, for ' + w.label + ' in ' + archive + '.']));
      part.appendChild(el('details', {}, [el('summary', {}, ['All ' + w.changes + ' changes']), el('ul', {}, w.versions.map(function (v) {
        return el('li', {}, [v.title + ', version ' + v.number + (v.notes ? ': ' + v.notes : '')]); }).concat(w.others.map(function (o) { return el('li', { className: 'mono' }, [o]); })))]));
      part.appendChild(el('p', { className: w.cost.problem ? 'kp-bad' : 'kp-dim' }, [w.cost.problem || ('The fee is about ' + w.cost.fee + '. ' + (w.cost.balance ? 'Your key has ' + w.cost.balance + '.' : 'What your key has could not be read.'))]));
      if (!w.cost.problem) part.appendChild(el('button', { type: 'button', onclick: function () {
        var b = this; b.disabled = true;
        D.getJ(base + '/target-card').then(function (t) {
          if (!t.ok) { note(D.err(t), true); b.disabled = false; return; }
          part.appendChild(el('img', { src: base + '/target-card.svg', alt: 'Where it goes: ' + w.label + ' in ' + archive + ', signed as ' + w.identity, style: 'max-width:100%;display:block' }));
          part.appendChild(el('button', { type: 'button', className: 'primary', onclick: function () {
            var f = new FormData(), go = this; go.disabled = true; f.append('batch', w.batch); note('Sending…');
            fetch(base + '/keep-push', { method: 'POST', body: f, headers: { 'X-Mnem-Target': t.j.fingerprint } }).then(function (x) {
              return x.json().then(function (j) { note(x.ok ? j.note : j.error, !x.ok || !!j.not_heard.length); if (x.ok) { window.dispatchEvent(new Event('rr-landed')); D.clear(box); $('kp-waiting').hidden = true; load(); } else go.disabled = false; });
            }).catch(function () { note('No answer came. Look at what waits before you send it again.', true); go.disabled = false; });
          } }, ['Yes, save it to the chain']));
        });
      } }, ['Show where it goes']));
      box.appendChild(part);
    });
  }

  // ---- one project
  function changed(c, first) {
    if (first) return el('p', { className: 'kp-dim' }, ['The first version here: ' + many(c.added.length, 'file', 'files') + '.']);
    var kinds = [['changed', 'changed'], ['added', 'new'], ['removed', 'gone']].filter(function (k) { return c[k[0]].length; });
    if (!kinds.length) return el('p', { className: 'kp-dim' }, ['The same files.']);
    return el('details', {}, [el('summary', {}, [kinds.map(function (k) { return c[k[0]].length + ' ' + k[1]; }).join(', ')]),
      el('ul', {}, [].concat.apply([], kinds.map(function (k) { return c[k[0]].slice(0, 200).map(function (p) { return el('li', {}, [p + ' (' + k[1] + ')']); }); })))]);
  }
  function shown(v) {
    var src = '/api/keep/' + enc(A) + '/' + enc(P) + '/render/' + v.number, kind = v.render.split('/')[0];
    if (kind === 'image') return el('img', { src: src, loading: 'lazy', alt: 'Version ' + v.number + (v.notes ? ': ' + v.notes : '') });
    if (kind === 'video') return el('video', { src: src, controls: true, preload: 'none', 'aria-label': 'Version ' + v.number });
    return kind === 'audio' ? el('audio', { src: src, controls: true, preload: 'none', 'aria-label': 'Version ' + v.number }) : null;
  }
  function back(v) {
    var to = el('input', { className: 'mono', placeholder: 'a new folder beside the project' });
    return el('details', {}, [el('summary', {}, ['Get this version back']), el('form', { className: 'dr-form', onsubmit: function (e) {
      e.preventDefault(); note('Bringing it back…');
      D.post('/api/keep/' + enc(A) + '/' + enc(P) + '/bring-back', { number: v.number, to: to.value }).then(function (r) {
        note(r.ok ? 'Version ' + v.number + ' is in ' + r.j.folder + ', exactly as it was kept.' : D.err(r), !r.ok); });
    } }, [el('label', {}, ['New folder ', to]), el('button', { type: 'submit' }, ['Put it there'])])]);
  }
  function project() {
    return D.getJ('/api/keep/' + enc(A) + '/' + enc(P)).then(function (r) {
      if (!r.ok) { $('kp-title').textContent = 'Not here'; note(D.err(r), true); return; }
      var j = r.j, list = D.clear($('kp-versions')), rows = D.clear($('kp-largest').tBodies[0]);
      $('kp-title').textContent = j.title;
      D.clear($('kp-about')).appendChild(el('span', {}, [many(j.versions.length, 'version', 'versions') + (j.folder ? ' · ' + j.folder : '')]));
      if (j.making) { $('kp-about').appendChild(document.createTextNode(' · ')); $('kp-about').appendChild(el('a', { href: j.making }, ['what went into it'])); }
      j.versions.forEach(function (v, i) {
        list.appendChild(el('li', { className: 'kp-one' }, [el('h3', {}, ['Version ' + v.number]),
          el('p', { className: 'kp-dim' }, [when(v.saved_at) + (v.tool ? ' · ' + v.tool : '') + ' · ' + (v.state === 'waiting' ? 'not on the chain yet' : 'on the chain')]),
          v.notes ? el('p', {}, [v.notes]) : null, shown(v), changed(v.changes, i === j.versions.length - 1),
          v.written_over ? el('p', { className: 'kp-bad' }, ['Something else was written over this in the library. This is still your version, as you kept it.']) : null,
          el('p', { className: 'kp-dim' }, [many(v.files, 'file', 'files') + ', ' + size(v.bytes) + ' · only in this version: ' + size(v.only_here)]), back(v)]));
      });
      var odd = D.clear($('kp-strange'));
      j.strange.forEach(function (s) { odd.appendChild(el('p', { className: 'kp-bad' }, ['There is a version ' + s.number + ' here that is not shown and not given back: ' + s.why + '.'])); });
      $('kp-space').textContent = size(j.space.bytes) + ' in ' + many(j.space.files, 'file', 'files') + '. Kept whole each time it would be ' + size(j.space.if_nothing_were_shared) + '.';
      j.space.largest.forEach(function (f) { rows.appendChild(el('tr', {}, [el('td', {}, [f.path]), el('td', {}, [f.copies]), el('td', {}, [size(f.bytes)])])); });
    });
  }
  function all() {
    return D.getJ('/api/keep').then(function (r) {
      var box = D.clear($('kp-list'));
      if (!r.ok) { note(D.err(r), true); return []; }
      r.j.errors.forEach(function (e) { box.appendChild(el('p', { className: 'kp-bad' }, [e.archive + ' could not be read: ' + e.error])); });
      if (!r.j.homes.length) box.appendChild(el('p', {}, ['This computer is not connected to a mnembyte home with a library yet.']));
      else if (!r.j.projects.length) box.appendChild(el('p', {}, ['Nothing is kept yet. In Claude, say “keep this”. In a terminal, run ', el('code', {}, ['.venv/bin/python ops/keep.py save <folder>']), '.']));
      var grid = el('div', { className: 'kp-grid' });
      r.j.projects.forEach(function (p) {
        grid.appendChild(el('article', { className: 'kp-one' }, [el('h3', {}, [el('a', { href: '/keep/' + enc(p.archive) + '/' + p.project }, [p.title])]),
          el('p', {}, [many(p.versions, 'version', 'versions') + ', the last ' + when(p.saved_at)]),
          el('p', { className: 'kp-dim' }, [size(p.bytes) + (p.waiting ? ' · ' + p.waiting + ' not on the chain yet' : '')])]));
      });
      box.appendChild(grid);
      return r.j.homes.map(function (h) { return h.archive; });
    });
  }
  function load() {
    D.clear($('kp-batch'));
    return P ? project().then(function () { return waiting(A); }) : all().then(function (hs) { return Promise.all(hs.map(waiting)); });
  }
  load();
})();
