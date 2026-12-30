// updates.js — the room's version, "Update available" in the spine, and Update on the person's press.
//
// The updater (the desktop program, or `serve` itself for an install from the zip) checks the signed feed and
// writes what it found; GET /api/updates reads that. The spine always says which build answers (version and
// line); it adds the offer when there is one, an update in flight, a version that failed here and was switched
// back, and "Check now" where this room checks for itself. POST /api/updates/apply asks the updater to press its
// own Update: the same verified swap as the menu's, with the switch-back if the new version does not start.
//
// The new front page has the panel at the foot of its left side (data-place="side"): the same states in whole sentences, and
// before the update goes on, what is not saved and what is still running.
(function () {
  var panel = document.getElementById('update-panel');
  if (!panel) return;
  var EVERY = 10 * 60 * 1000;
  var side = !!(panel.dataset && panel.dataset.place === 'side'), asking = null, refused = null, lost = false;

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text) e.textContent = text;
    return e;
  }

  function button(cls, text, onclick) {
    var b = el('button', cls, text);
    b.type = 'button';
    b.addEventListener('click', function () { b.disabled = true; onclick(b); });
    return b;
  }

  function post(url, body) {
    return fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(body || {}) })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); });
  }

  function build(v) {
    var b = v && v.build;
    if (!b || !b.version) return null;
    var s = el('span', 'update-notes update-build', b.version + ' · ' + (b.line || 'source'));
    s.title = 'Reading Room ' + b.version + (b.line ? ', ' + b.line + ' line' : '') +
              (b.commit ? ' (' + b.commit.slice(0, 12) + ')' : '') + (v.line ? '\n' + v.line : '');
    return s;
  }

  function press(v, btn) {
    refused = null;
    post('/api/updates/apply', { version: v.version })
      .then(function (x) {
        if (!x.ok) { refused = { version: v.version, why: x.j.error }; poll(); return; }            // the offer changed: show the current one
        show({ state: 'updating', line: x.j.line, build: v.build }); soon();
      })
      .catch(function () {
        if (!side) { btn.disabled = false; return; }
        refused = { version: v.version, why: 'The room did not answer, so nothing was started. Try again.' }; show(v);
      });
  }

  function checkButton() {
    return button('update-check', 'Check now', function (btn) {
      post('/api/updates/check').then(function (x) {
        if (!x.ok) { btn.disabled = false; return; }
        btn.textContent = 'checking…';
        setTimeout(poll, 1500); setTimeout(poll, 5000);
      }).catch(function () { btn.disabled = false; });
    });
  }

  // ---------------------------------------------------------------- at the foot of the left side
  function sentence(s) { s = String(s || ''); return s ? s.charAt(0).toUpperCase() + s.slice(1) + (/[.…!?]$/.test(s) ? '' : '.') : ''; }
  function many(n, one, more) { return n + ' ' + (n === 1 ? one : more); }

  function before(u) {
    if (!u) return ['Whether something is not saved or still running could not be looked up.'];
    var c = u.unsaved || {}, out = [];
    if (u.running) out.push('Something is still running in this room, such as an upload or a save. The update would break it off.');
    if (c.changes) out.push(many(c.changes, 'change is', 'changes are') + ' not saved to the archive yet' +
                            (c.archives > 1 ? ', in ' + c.archives + ' archives' : '') +
                            '. ' + (c.changes === 1 ? 'It stays' : 'They stay') + ' on this computer.');
    if (u.unread) out.push('Not everything could be looked up.');
    return out;
  }

  function pressSide(v, btn) {
    var late = new Promise(function (done) { setTimeout(function () { done(null); }, 5000); });
    Promise.race([late, fetch('/api/updates/unfinished').then(function (r) { return r.ok ? r.json() : null; }).catch(function () { return null; })])
      .then(function (u) {
        var words = before(u);
        if (!words.length) { press(v, btn); return; }
        asking = { v: v, words: words }; show(v);
        // the focus alone would move the whole page; in a low window the left side has its own scroll, and these buttons are its end
        var no = panel.querySelector('.update-not-now'), box = panel.closest('.f-side');
        if (no) no.focus({ preventScroll: true });
        if (box) box.scrollTop = box.scrollHeight;
      });
  }

  function showSide(v) {
    var mark = document.getElementById('f-update-mark'), offers = v && ['available', 'installer', 'shell'].indexOf(v.state) >= 0;
    if (mark) mark.hidden = !offers;
    if (asking && !(v && v.can_apply && v.version === asking.v.version)) asking = null;
    panel.textContent = '';
    panel.hidden = false;
    function line(cls, text, title) { var p = el('p', cls, text); if (title) p.title = title; panel.appendChild(p); return p; }
    if (!v) { line('', lost ? 'The room has not come back yet. Reload the page to look again.' : 'The version and the updates could not be read just now.').setAttribute('role', 'status'); return; }
    var b = v.build || {}, more = [];
    if (b.version) line('v', 'Reading Room ' + b.version, build(v).title);
    if (v.state === 'updating') { line('', sentence(v.line || 'updating…')).setAttribute('role', 'status'); return; }
    if (v.failed && v.failed.version) line('failed', v.failed.version + ' did not work here, so the room went back to the version before.', v.failed.why);
    if (asking) {
      asking.words.forEach(function (w) { line('ask', w); });
      var row = el('div');
      row.appendChild(button('update-apply primary', 'Update anyway', function (btn) { var was = asking.v; asking = null; press(was, btn); }));
      row.appendChild(button('secondary update-not-now', 'Not now', function () { asking = null; show(v); }));
      panel.appendChild(row);
      return;
    }
    if (v.can_apply) panel.appendChild(button('update-apply primary', 'Update to ' + v.version, function (btn) { pressSide(v, btn); }));
    else if (v.state === 'available') line('', v.version + ' is ready.', v.line);
    else if (v.state === 'installer') line('update-do', v.version + ' needs a new installer. Open it from the menu-bar icon.', v.line);
    else if (v.state === 'shell') line('update-do', v.version + ' needs a new install: download it and run ./setup.sh', v.line);
    else if (v.state === 'current') line('', 'Up to date', v.line);
    else if (v.state === 'off') line('', 'Updates are off', v.line);
    else if (v.line) line('', sentence(v.line));              // run from source, or the program that checks is gone: its own words
    if (offers) {
      more = [v.notes, 'Now ' + b.version + (b.line ? ', ' + b.line + ' line' : '') + (b.commit ? ' (' + b.commit.slice(0, 12) + ')' : '')];
      var d = el('details'), t = el('summary', '', v.notes ? "What's new" : 'About this version');
      d.appendChild(t); d.appendChild(el('div', '', more.filter(Boolean).join('\n\n')));
      panel.appendChild(d);
    }
    if (refused && refused.why && v.can_apply && v.version === refused.version) line('failed', sentence(refused.why)).setAttribute('role', 'status');
    if (v.can_check) panel.appendChild(checkButton());
  }

  function show(v) {
    if (side) { if (v || !quick) showSide(v); return; }          // while it restarts, `soon` says when it has not come back
    panel.textContent = '';
    if (!v) { panel.hidden = true; return; }
    panel.hidden = false;
    var b = build(v);
    if (b) panel.appendChild(b);
    if (v.state === 'updating') {
      var up = el('span', 'update-line', v.line || 'updating…');
      up.title = v.line || '';
      panel.appendChild(up);
      return;
    }
    if (v.failed && v.failed.version) {
      var f = el('span', 'update-notes update-failed', v.failed.version + ' failed; switched back');
      f.title = v.failed.why || '';
      panel.appendChild(f);
    }
    if (['available', 'installer', 'shell'].indexOf(v.state) >= 0) {
      var label = v.state === 'available' ? 'update · ' : (v.state === 'shell' ? 'new install · ' : 'new installer · ');
      panel.appendChild(el('span', '', label + (v.version || '?')));
      if (v.notes) {
        var n = el('span', 'update-notes', v.notes.split('\n')[0]);
        n.title = v.notes;
        panel.appendChild(n);
      }
    }
    if (v.can_apply) {
      panel.appendChild(button('update-apply', 'Update', function (btn) { press(v, btn); }));
    } else if (v.state === 'installer') {
      panel.appendChild(el('span', 'update-notes update-do', 'see the menu-bar icon'));
    } else if (v.state === 'shell') {
      var s = el('span', 'update-notes update-do', 'run ./setup.sh');
      s.title = v.line || '';
      panel.appendChild(s);
    } else if (v.state === 'current' || v.state === 'off') {
      var c = el('span', 'update-notes', v.state === 'current' ? 'up to date' : 'updates off');
      c.title = v.line || '';
      panel.appendChild(c);
    }
    if (v.can_check) panel.appendChild(checkButton());
  }

  var quick = null;
  var LIMIT = 60;                     // about four minutes of looking, then the regular poll takes over
  function giveUp() { clearInterval(quick); quick = null; lost = true; show(null); lost = false; }
  // while an update runs, look every few seconds until it has landed (or been switched back); the room restarts
  // under the page during it, so a failed read keeps looking rather than giving up
  function soon() {
    if (quick) return;
    var tries = 0;
    quick = setInterval(function () {
      if (document.hidden) return;
      tries += 1;
      fetch('/api/updates').then(function (r) { return r.ok ? r.json() : null; }).then(function (v) {
        if (v && v.state === 'updating') { show(v); return; }
        if (!v) { if (tries > LIMIT) giveUp(); return; }   // an error answer while it restarts: keep looking
        clearInterval(quick); quick = null; show(v);
      }).catch(function () { if (tries > LIMIT) giveUp(); });
    }, 4000);
  }

  var asked = 0, owed = false;
  function poll() {
    if (document.hidden) { owed = true; return; }       // a tab nobody looks at asks nothing: it asks when it is looked at again
    asked = Date.now(); owed = false;
    fetch('/api/updates').then(function (r) { return r.ok ? r.json() : null; }).then(function (v) {
      show(v);
      if (v && v.state === 'updating') soon();
    }).catch(function () { if (side) show(null); });
  }
  poll();
  setInterval(poll, EVERY);
  document.addEventListener('visibilitychange', function () { if (!document.hidden && (owed || Date.now() - asked >= EVERY)) poll(); });
})();
