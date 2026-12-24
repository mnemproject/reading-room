// wizards.js: the agent wizard's page (readingroom/wizards.py). It lists the conversations with their prompts, state and
// outcome; the person accepts, edits or skips each. All text goes in through textContent: an outcome is a chat's words.
(function () {
  var A = window.WZ.archive, base = '/api/archives/' + encodeURIComponent(A);
  var box = document.getElementById('wz-list'), err = document.getElementById('wz-error');
  var wanted = new URLSearchParams(location.search).get('run');
  var opened = {}, last = '', busy = false, seq = 0, pollFailed = false, shown = null, gone = false;
  var GONE = 'That run is not here for the identity you are using now.';
  // what the person is typing, per run and conversation: {text, digest}. Only that step's own Save or Cancel drops one.
  var drafts = {}, areas = {}, composing = false;            // areas: the text boxes on the page, by the same key
  var WORDS = {waiting: 'waiting', offered: 'your turn', accepted: 'accepted', working: 'in progress', done: 'done', skipped: 'skipped'};
  var ASK = 'Work on my next accepted wizard prompt in the archive ' + A + '.';

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  }
  function fail(m) { err.textContent = m || ''; err.hidden = !m; }
  function call(path, body) {
    return fetch(base + path, body === undefined ? {} : {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) {
        if (!r.ok) throw new Error(j.error || 'the room answered ' + r.status);
        return j;
      });
    });
  }
  function button(text, cls, fn) {
    var b = el('button', cls, text); b.type = 'button';
    b.addEventListener('click', fn);
    return b;
  }
  function keyOf(run, c) { return run.id + '/' + c.id; }
  function act(run, c, what, body) {
    if (busy) return;
    busy = true; fail('');
    if (gone) show(run.id);                               // they went on with this run: the missing one is let go
    body = body || {}; body.click = true;
    var key = keyOf(run, c), sent = drafts[key] && drafts[key].text;
    call('/wizard-runs/' + run.id + '/' + c.id + '/' + what, body)
      .then(function () { if (what === 'edit' && drafts[key] && drafts[key].text === sent) delete drafts[key]; },
        function (e) { return e.message; })
      .then(function (why) { busy = false; return load(true).then(function () { if (why) fail(why); }); });
  }
  function href(url) {
    if (/^metarium:\/\//i.test(url)) return '/metarium/' + url.slice('metarium://'.length);
    return /^(https?:\/\/|\/(?!\/))/i.test(url) ? url : null;
  }
  function result(r) {
    var d = el('div');
    d.appendChild(el('div', 'note', 'Your chat (' + r.session + ') wrote, ' + new Date(r.at).toLocaleString() + ':'));
    d.appendChild(el('div', 'wz-text', r.outcome));
    if (r.links.length) {
      var ul = el('ul', 'wz-links');
      r.links.forEach(function (l) {
        var li = el('li'), to = href(l.url), a = el(to ? 'a' : 'span', '', l.title);
        if (to) { a.href = to; a.title = l.url; a.target = '_blank'; a.rel = 'noopener noreferrer'; }
        li.appendChild(a); ul.appendChild(li);
      });
      d.appendChild(ul);
    }
    return d;
  }
  function fold(key, title, fill) {
    var d = el('details'); d.open = !!opened[key];
    d.appendChild(el('summary', '', title));
    d.addEventListener('toggle', function () { opened[key] = d.open; });
    fill(d);
    return d;
  }
  function step(run, c, i) {
    var li = el('li', 'wz-step'); li.dataset.state = c.state; li.id = 'wz-' + c.id;
    var row = el('div', 'wz-row');
    row.appendChild(el('h3', '', (i + 1) + '. ' + c.title));
    if (c.edited) row.appendChild(el('span', 'chip', 'edited by you'));
    var tone = {offered: ' route-console', working: ' pending', done: ' ok'}[c.state] || '';
    row.appendChild(el('span', 'chip' + tone, WORDS[c.state] || c.state));
    li.appendChild(row);
    li.appendChild(el('p', 'note', c.why));

    var key = keyOf(run, c), draft = drafts[key];
    var editable = c.state === 'offered' || c.state === 'waiting' || c.state === 'accepted';
    if (draft) {
      var moved = draft.digest !== c.digest;
      if (moved) {
        li.appendChild(el('p', 'danger', 'This prompt changed since you opened it. It now says:'));
        li.appendChild(el('div', 'wz-text', c.prompt));
        li.appendChild(el('p', 'note', 'Your text:'));
      }
      var ta = el('textarea'); ta.value = draft.text; ta.setAttribute('aria-label', 'Prompt for ' + c.title);
      ta.addEventListener('input', function () { draft.text = ta.value; });
      ta.addEventListener('compositionstart', function () { composing = true; });
      ta.addEventListener('compositionend', function () { composing = false; });
      ta.addEventListener('blur', function () { composing = false; });
      areas[key] = ta;
      li.appendChild(ta);
      var er = el('div', 'wz-row');
      if (editable) er.appendChild(button(moved ? 'Replace it with mine' : 'Save', 'primary', function () {
        act(run, c, 'edit', {prompt: draft.text, digest: c.digest});
      }));
      er.appendChild(button(moved ? 'Drop my text' : 'Cancel', 'secondary', function () { delete drafts[key]; fail(''); redraw(); }));
      if (c.edited && !moved && editable) er.appendChild(button('Use the original', 'secondary', function () { act(run, c, 'edit', {prompt: null, digest: c.digest}); }));
      if (!editable) er.appendChild(el('span', 'note', c.state === 'working' ? 'Your chat is working from the prompt as it was. Take it back to save this text.'
        : 'Reopen this step to save this text.'));
      li.appendChild(er);
    }
    if (draft && editable) { /* the box above is the prompt */ }
    else if (c.state === 'offered') li.appendChild(el('div', 'wz-text', c.prompt));
    else li.appendChild(fold(key + ':prompt', 'Prompt', function (d) { d.appendChild(el('div', 'wz-text', c.prompt)); }));
    if (c.edited) li.appendChild(fold(key + ':orig', 'Original prompt', function (d) { d.appendChild(el('div', 'wz-text', c.original_prompt)); }));
    if (c.result) li.appendChild(result(c.result));
    if (c.earlier.length) li.appendChild(fold(key + ':earlier', 'Earlier outcomes (' + c.earlier.length + ')', function (d) {
      c.earlier.forEach(function (r) { d.appendChild(result(r)); });
    }));
    if (c.state !== 'done') li.appendChild(el('p', 'note', 'Done when: ' + c.done_when));

    if (c.state === 'accepted') {
      var say = el('div', 'wz-row'), copied = el('span', 'note');
      say.appendChild(el('span', '', 'Now tell your Claude session: “' + ASK + '”'));
      say.appendChild(button('Copy', 'secondary', function () {
        var p = navigator.clipboard ? navigator.clipboard.writeText(ASK) : Promise.reject();
        p.then(function () { copied.textContent = 'copied'; }, function () { copied.textContent = 'select the text and copy it'; });
      }));
      say.appendChild(copied);
      li.appendChild(say);
    }
    if (c.state === 'working') li.appendChild(el('p', '', c.claim.session + ' started this ' + new Date(c.claim.since).toLocaleString() +
      (c.claim.stale ? '. It has been quiet for a long time.' : '.')));

    var b = el('div', 'wz-row');
    if (c.state === 'offered' && !draft) b.appendChild(button('Accept', 'primary', function () { act(run, c, 'accept', {digest: c.digest}); }));
    if (editable) {
      if (!draft) b.appendChild(button('Edit', 'secondary', function () {
        drafts[key] = {text: c.prompt, digest: c.digest}; fail(''); redraw();
        if (areas[key]) areas[key].focus();
      }));
      b.appendChild(button('Skip', 'secondary', function () { act(run, c, 'skip'); }));
    }
    if (c.state === 'working') b.appendChild(button('Take it back', 'secondary', function () { act(run, c, 'take-back'); }));
    if (c.state === 'done' || c.state === 'skipped') b.appendChild(button('Reopen', 'secondary', function () { act(run, c, 'reopen'); }));
    if (c.state === 'accepted') b.appendChild(button('Undo accept', 'secondary', function () { act(run, c, 'reopen'); }));
    li.appendChild(b);
    return li;
  }
  function start(w, label) {
    return button(label, 'primary', function () {
      if (busy) return;
      busy = true; fail('');
      call('/wizards/' + w.id + '/start', {}).then(function (j) { show(j.run.id); }, function (e) { return e.message; })
        .then(function (why) { busy = false; return load(true).then(function () { if (why) fail(why); }); });
    });
  }
  function show(id) {
    wanted = id; gone = false;
    history.replaceState(null, '', location.pathname + (id ? '?run=' + encodeURIComponent(id) : ''));
  }
  function redraw() { if (shown) draw(shown.list, shown.runs, shown.problems); }
  // draw everything again, and leave the person where they were typing
  function draw(list, runs, problems) {
    var at = null, old;
    Object.keys(areas).forEach(function (k) { if (areas[k] === document.activeElement) at = k; });
    old = at && {a: areas[at], from: areas[at].selectionStart, to: areas[at].selectionEnd, top: areas[at].scrollTop};
    areas = {}; composing = false;
    paint(list, runs, problems);
    if (at && areas[at]) {
      areas[at].focus({preventScroll: true});
      areas[at].setSelectionRange(old.from, old.to);
      areas[at].scrollTop = old.top;
    }
  }
  function paint(list, runs, problems) {
    shown = {list: list, runs: runs, problems: problems};
    box.textContent = '';
    list.forEach(function (w) {
      var run = runs[w.id], head = el('div', 'wz-head');
      head.appendChild(el('h2', '', w.title));
      if (run) {
        var n = run.conversations.filter(function (c) { return c.state === 'done' || c.state === 'skipped'; }).length;
        head.appendChild(el('span', 'note', n + ' of ' + run.conversations.length + ' settled · version ' + run.version));
      }
      box.appendChild(head);
      box.appendChild(el('p', 'sub', w.about));
      if (run) {
        if (run.finished) {
          box.appendChild(el('p', '', 'Every step is done or skipped.'));
          box.appendChild(start(w, 'Start again'));
        } else if (run.newer_version) {
          box.appendChild(el('p', 'note', 'This run stays on version ' + run.version + '. Your next run will use version ' + run.newer_version + '.'));
        }
        var ol = el('ol', 'wz-steps');
        run.conversations.forEach(function (c, i) { ol.appendChild(step(run, c, i)); });
        box.appendChild(ol);
      } else {
        var plan = el('ol');
        w.conversations.forEach(function (c) { plan.appendChild(el('li', '', c.title)); });
        box.appendChild(plan);
        box.appendChild(start(w, 'Start'));
      }
      var others = w.runs.filter(function (r) { return !run || r.id !== run.id; });
      if (others.length) box.appendChild(fold(w.id + ':runs', 'Other runs (' + others.length + ')', function (d) {
        var ul = el('ul');
        others.forEach(function (r) {
          var li = el('li');
          var a = el('a', '', new Date(r.started_at).toLocaleString() + ' · ' + r.settled + ' of ' + r.total + ' settled');
          a.href = '?run=' + encodeURIComponent(r.id);
          li.appendChild(a);
          ul.appendChild(li);
        });
        d.appendChild(ul);
      }));
    });
    if (problems.length) {
      box.appendChild(el('h2', '', 'Runs that cannot be used'));
      var bad = el('ul', 'wz-links');
      problems.forEach(function (p) { bad.appendChild(el('li', '', p.id + ': ' + p.problem)); });
      box.appendChild(bad);
    }
    if (!list.length) box.appendChild(el('p', 'note', 'This room has no wizards.'));
  }
  // the run on show: the one asked for, else the newest unfinished one, else the newest
  function pick(w) {
    return w.runs.filter(function (r) { return r.id === wanted; })[0] || w.runs.filter(function (r) { return !r.finished; })[0] || w.runs[0];
  }
  function load(force) {
    var mine = ++seq;
    return call('/wizards').then(function (j) {
      var runs = {};
      return Promise.all(j.wizards.map(function (w) {
        var r = pick(w);
        return r ? call('/wizard-runs/' + r.id).then(function (v) { runs[w.id] = v; }) : null;
      })).then(function () {
        if (mine !== seq) return;
        if (pollFailed) { pollFailed = false; fail(''); }
        gone = !!wanted && !j.problems.concat.apply(j.problems, j.wizards.map(function (w) { return w.runs; }))
          .some(function (r) { return r.id === wanted; });
        if (gone) { if (err.hidden) fail(GONE); } else if (err.textContent === GONE) fail('');
        var now = JSON.stringify([j, runs]);
        if (!force && (now === last || composing)) return;   // nothing new, or half a character is typed
        last = now;
        draw(j.wizards, runs, j.problems);
      });
    }).catch(function (e) { if (mine === seq) { if (!last) box.textContent = ''; pollFailed = true; fail(e.message); } });
  }
  load(true);
  setInterval(function () { if (!document.hidden && !busy) load(false); }, 5000);
})();
