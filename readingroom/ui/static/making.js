// making.js: what a project used (readingroom/making.py). Every word from a record is set as TEXT (draftkit's el).
(function () {
  var D = window.DR, el = D.el, id = document.getElementById('mr').dataset.making, API = '/api/making/' + id, M = null;
  function $(x) { return document.getElementById(x); }
  function note(t, bad) { D.say($('mr-note'), t, bad); }
  function act(url, data, done) {
    return D.post(url, data).then(function (r) { if (!r.ok) { note(D.err(r), true); return; } note(done || ''); return load(); });
  }
  var RIGHT = { stream: 'play it', save: 'keep a copy', port: 'move it to your own chain', derive: 'remix it', commercial: 'use it in something you sell', resell: 'sell it on' };
  function who(u) { return u.work.creator || (u.work.owner ? u.work.owner.slice(0, 6) + '…' + u.work.owner.slice(-4) : 'maker not named'); }
  function yours(u) { return ((u.rights || {}).save || {}).by === 'stated'; }
  function terms(u) {
    if (yours(u)) return 'Your own work, as you said';
    if (u.how === 'outside') return (u.license ? u.license.label + ', as you wrote it' : 'License not known') + ' · from outside, not checked';
    var ok = Object.keys(RIGHT).filter(function (r) { return ((u.rights || {})[r] || {}).allowed; }).map(function (r) { return RIGHT[r]; });
    return (u.license && u.license.label ? u.license.label : 'No license found') + ' · you may ' + (ok.join(', ') || 'not use it');
  }
  function reason(label, run) {
    var i = el('input', { maxlength: 300, required: true, 'aria-label': 'Why' });
    return el('form', { className: 'dr-form', onsubmit: function (e) { e.preventDefault(); run(i.value); } },
      [el('label', {}, ['Why?', i]), el('button', { type: 'submit' }, [label])]);
  }
  function use(u) {
    var what = el('input', { value: u['for'], maxlength: 300 }), kind = el('select', {}, [el('option', { value: 'in' }, ['In it']), el('option', { value: 'with' }, ['Made with'])]);
    kind.value = u.kind;
    var why = el('input', { maxlength: 300, required: true });
    var link = u.work.url ? el('a', { href: u.work.url, target: '_blank', rel: 'noopener noreferrer' }, [u.work.url]) : null;
    return el('article', { className: 'mr-use' }, [
      el('h3', {}, [u.work.title]), el('p', {}, [who(u) + ' · ' + u['for']]),
      el('p', { className: 'mr-ok' }, [terms(u)]), u.problem ? el('p', { className: 'mr-bad' }, [u.problem[0].toUpperCase() + u.problem.slice(1) + '.']) : null, link ? el('p', {}, [link]) : null,
      u.how === 'declared' ? el('p', { className: 'mr-was' }, ['Listed after it was already in the project.']) : null,
      u.corrections.length ? el('ul', { className: 'mr-was' }, u.corrections.map(function (c) {
        var was = Object.keys(c.was).map(function (k) { return k === 'removed' ? (c.was[k] ? 'was off the list' : 'was on the list') : k === 'kind' ? 'was “' + (c.was[k] === 'in' ? 'In it' : 'Made with') + '”' : 'was “' + c.was[k] + '”'; }).join(', ');
        return el('li', {}, ['Corrected ' + c.at.slice(0, 10) + ': ' + was + '. ' + c.why]);
      })) : null,
      el('details', {}, [el('summary', {}, ['Details and corrections']),
        el('p', { className: 'mono mr-was' }, [(u.work.uri || 'no link') + (u.work.content_hash ? ' · ' + u.work.content_hash.slice(0, 23) + '…' : '')]),
        u.files.length ? el('p', { className: 'mr-was' }, ['Files: ' + u.files.map(function (f) { return f.name; }).join(', ')]) : null,
        M.closed_at ? null : u.removed ? reason('Put it back', function (w) { act(API + '/correct', { use: u.id, why: w, removed: 'no' }, 'Put back.'); }) :
          el('form', { className: 'dr-form', onsubmit: function (e) { e.preventDefault();
            var off = e.submitter && e.submitter.value === 'off';
            act(API + '/correct', off ? { use: u.id, why: why.value, removed: 'yes' } : { use: u.id, why: why.value, kind: kind.value, what_for: what.value }, 'Corrected.'); } },
          [el('label', {}, ['Used for', what]), el('label', {}, ['How', kind]), el('label', {}, ['Why it changes', why]),
           el('button', { type: 'submit' }, ['Correct it']), el('button', { type: 'submit', value: 'off' }, ['Take it off'])])])]);
  }
  function fill(box, list, empty) { D.clear(box); (list.length ? list.map(use) : [el('p', { className: 'note' }, [empty])]).forEach(function (n) { box.appendChild(n); }); }
  function show() {
    $('mr-title').textContent = M.title;
    $('mr-about').textContent = 'Started ' + M.started_at.slice(0, 10) + ' · ' + M.folder + (M.closed_at ? ' · closed' : '') + (M.saved ? ' · record staged ' + M.saved.at.slice(0, 10) : '');
    $('mr-sale').checked = M.for_sale; $('mr-sale').disabled = !!M.closed_at;
    var on = M.uses.filter(function (u) { return !u.removed; }), off = M.uses.filter(function (u) { return u.removed; });
    fill($('mr-in'), on.filter(function (u) { return u.kind === 'in'; }), 'Nothing yet.');
    fill($('mr-with'), on.filter(function (u) { return u.kind === 'with'; }), 'Nothing yet.');
    var bad = on.filter(function (u) { return u.problem; }).length;
    $('mr-sum').textContent = !on.length ? '' : bad ? bad + (bad === 1 ? ' work needs' : ' works need') + ' an answer before you ' + (M.for_sale ? 'sell' : 'share') + ' this.'
      : 'Every listed license covers how you used it' + (M.for_sale ? ', and selling it.' : '. Selling it was not asked.');
    $('mr-off-box').hidden = !off.length; fill($('mr-off'), off, '');
    $('mr-looked-h').textContent = 'Looked at (' + M.looked.length + ')';
    var l = D.clear($('mr-looked')); M.looked.slice().reverse().forEach(function (e) { l.appendChild(el('li', {}, [e.work.title + ' · ' + who(e)])); });
  }
  function load() { return D.getJ(API).then(function (r) { if (!r.ok) { note(D.err(r), true); return; } M = r.j; show(); }); }
  function found(c) {
    var box = D.clear($('mr-found'));
    c.unlisted.forEach(function (x) {
      var w = x.work, name = w.title || 'a file you opened from another book', what = el('input', { required: true, maxlength: 300 });
      var kids = [el('h3', {}, [x.file]), el('p', {}, ['Identical to ' + (w.title ? '“' + w.title + '”' : name) + ', which is not on the list.'])];
      var own = el('input', { type: 'checkbox' }), t = el('input', { required: true, maxlength: 200 }), by = el('input', { required: true, maxlength: 200 });
      if (w.uri || w.place[2]) kids.push(el('form', { className: 'dr-form', onsubmit: function (e) { e.preventDefault();
        var d = { kind: 'in', what_for: what.value, files: x.file };
        if (own.checked) d.mine = 'yes';
        if (w.uri) d.uri = w.uri; else { d.archive = w.place[0]; d.book = w.place[1]; d.path = w.place[2]; }
        act(API + '/declare', d, 'Listed.').then(compare); } }, [el('label', {}, ['What is it used for?', what]), el('label', {}, [el('span', {}, [own, ' This is my own work'])]), el('button', { type: 'submit' }, ['List it'])]));
      else kids.push(el('form', { className: 'dr-form', onsubmit: function (e) { e.preventDefault();
        act(API + '/declare', { kind: 'in', what_for: what.value, files: x.file, outside_title: t.value, outside_creator: by.value }, 'Listed.').then(compare); } },
        [el('label', {}, ['Its title', t]), el('label', {}, ['Who made it', by]), el('label', {}, ['What is it used for?', what]), el('button', { type: 'submit' }, ['List it'])]));
      kids.push(el('details', {}, [el('summary', {}, ['It is not that work']), reason('Set aside', function (y) { act(API + '/set-aside', { file: x.file, why: y }, 'Set aside.').then(compare); })]));
      box.appendChild(el('article', { className: 'mr-use' }, kids));
    });
    c.changed_or_gone.forEach(function (g) { box.appendChild(el('p', { className: 'note' }, ['“' + g.title + '” is on the list, but ' + g.files.join(', ') + ' has changed or is no longer in the folder.'])); });
    if (c.skipped.length) box.appendChild(el('p', { className: 'note warn' }, ['Not compared, because it is a link or could not be opened: ' + c.skipped.join(', ') + (c.skipped_count > c.skipped.length ? ' and ' + (c.skipped_count - c.skipped.length) + ' more' : '')]));
    if (!c.unlisted.length) box.appendChild(el('p', {}, ['No unlisted match. ' + c.files_seen + ' files compared with ' + c.compared_with + ' opened here.']));
    if (c.unread) box.appendChild(el('p', { className: 'note warn' }, [c.unread + ' could not be read, so they were not compared.']));
    if (c.partial) box.appendChild(el('p', { className: 'note warn' }, ['There is more here than one comparison covers, so part of it was not compared.']));
  }
  function compare() { $('mr-found').textContent = 'Comparing…'; return D.getJ(API + '/check').then(function (r) { if (r.ok) found(r.j); else { $('mr-found').textContent = ''; note(D.err(r), true); } }); }
  if (id) {
    load();
    $('mr-check').onclick = compare;
    $('mr-sale').onchange = function () { act(API + '/settings', { for_sale: this.checked ? 'yes' : 'no' }); };
    D.getJ('/api/making/destinations').then(function (r) {
      (r.j.books || []).forEach(function (b) { $('mr-dest').appendChild(el('option', { value: b.archive + '\n' + b.book }, [b.archive + ' · ' + b.label])); });
      if (!(r.j.books || []).length) { $('mr-save').hidden = true; $('mr-target').textContent = 'You have no private book here yet. Join an archive first.'; }
    });
    $('mr-save').onsubmit = function (e) {
      e.preventDefault();
      var d = $('mr-dest').value.split('\n'), base = '/api/archives/' + encodeURIComponent(d[0]) + '/books/' + encodeURIComponent(d[1]), t = D.clear($('mr-target'));
      D.getJ(base + '/target-card').then(function (r) {
        if (!r.ok) { note(D.err(r), true); return; }
        var fp = r.j.fingerprint, why = null, go;
        t.appendChild(el('img', { src: base + '/target-card.svg', alt: 'Target: ' + $('mr-dest').selectedOptions[0].textContent, style: 'max-width:100%' }));
        t.appendChild(el('p', { className: 'mono' }, [M.path]));
        t.appendChild(go = el('button', { type: 'button', className: 'primary', onclick: function () {
          var f = new FormData(); f.append('making', id);
          if (why) f.append('not_compared_why', why.value);
          fetch(base + '/save-making', { method: 'POST', body: f, headers: { 'X-Mnem-Target': fp } }).then(function (x) {
            return x.json().then(function (j) {
              if (!x.ok) { note(j.error || 'Not saved.', true); if (j.unlisted) compare();
                if (j.needs_reason && !why) { found(j.check); why = el('input', { maxlength: 300 }); t.insertBefore(el('label', {}, ['Why is it fine? ', why]), go); }
                return; }
              D.clear(t); note('Staged in your private book. It is sent only when you push it from the review sheet.'); load();
            }); });
        } }, ['Yes, keep it here']));
      });
    };
  } else {
    $('mr-new').onsubmit = function (e) {
      e.preventDefault(); var f = e.target;
      D.post('/api/making', { title: f.title.value, folder: f.folder.value, for_sale: f.for_sale.checked ? 'yes' : 'no' })
        .then(function (r) { if (r.ok) location.href = '/making/' + r.j.id; else note(D.err(r), true); });
    };
    D.getJ('/api/making').then(function (r) {
      var b = D.clear($('mr-list')), l = r.j.makings || [];
      if (!l.length) b.appendChild(el('p', { className: 'note' }, ['None yet.']));
      l.forEach(function (m) { b.appendChild(el('article', { className: 'mr-use' }, [el('h3', {}, [m.error ? m.title : el('a', { href: '/making/' + m.id }, [m.title])]),
        el('p', { className: 'mr-ok' }, [m.error || (m['in'] + ' in it · ' + m['with'] + ' made with · ' + m.started_at.slice(0, 10) + (m.closed_at ? ' · closed' : '') + (m.saved ? ' · staged' : ''))])])); });
    });
  }
})();
