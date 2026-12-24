// updates.js — the room's version, "Update available" in the spine, and Update on the person's press.
//
// The updater (the desktop program, or `serve` itself for an install from the zip) checks the signed feed and
// writes what it found; GET /api/updates reads that. The spine always says which build answers (version and
// line); it adds the offer when there is one, an update in flight, a version that failed here and was switched
// back, and "Check now" where this room checks for itself. POST /api/updates/apply asks the updater to press its
// own Update: the same verified swap as the menu's, with the switch-back if the new version does not start.
(function () {
  var panel = document.getElementById('update-panel');
  if (!panel) return;
  var EVERY = 10 * 60 * 1000;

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

  function show(v) {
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
      panel.appendChild(button('update-apply', 'Update', function (btn) {
        post('/api/updates/apply', { version: v.version })
          .then(function (x) {
            if (!x.ok) { poll(); return; }        // the offer changed: show the current one
            show({ state: 'updating', line: x.j.line, build: v.build }); soon();
          })
          .catch(function () { btn.disabled = false; });
      }));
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
    if (v.can_check) {
      panel.appendChild(button('update-check', 'Check now', function (btn) {
        post('/api/updates/check').then(function (x) {
          if (!x.ok) { btn.disabled = false; return; }
          btn.textContent = 'checking…';
          setTimeout(poll, 1500); setTimeout(poll, 5000);
        }).catch(function () { btn.disabled = false; });
      }));
    }
  }

  var quick = null;
  var LIMIT = 60;                     // about four minutes of looking, then the regular poll takes over
  function giveUp() { clearInterval(quick); quick = null; show(null); }
  // while an update runs, look every few seconds until it has landed (or been switched back); the room restarts
  // under the page during it, so a failed read keeps looking rather than giving up
  function soon() {
    if (quick) return;
    var tries = 0;
    quick = setInterval(function () {
      tries += 1;
      fetch('/api/updates').then(function (r) { return r.ok ? r.json() : null; }).then(function (v) {
        if (v && v.state === 'updating') { show(v); return; }
        if (!v) { if (tries > LIMIT) giveUp(); return; }   // an error answer while it restarts: keep looking
        clearInterval(quick); quick = null; show(v);
      }).catch(function () { if (tries > LIMIT) giveUp(); });
    }, 4000);
  }

  function poll() {
    fetch('/api/updates').then(function (r) { return r.ok ? r.json() : null; }).then(function (v) {
      show(v);
      if (v && v.state === 'updating') soon();
    }).catch(function () {});
  }
  poll();
  setInterval(poll, EVERY);
})();
