// updates.js — "Update available" in the spine, and Update on the person's press.
//
// The desktop program checks the signed feed and writes what it found; GET /api/updates reads that. This
// shows it only when there is something to do, and POST /api/updates/apply asks the program to press its
// own Update: the same verified swap as its menu, with the switch-back if the new version does not start.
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

  function show(v) {
    panel.textContent = '';
    if (!v || ['available', 'installer', 'updating'].indexOf(v.state) < 0) { panel.hidden = true; return; }
    panel.hidden = false;
    if (v.state === 'updating') { panel.appendChild(el('span', '', v.line || 'updating…')); return; }
    panel.appendChild(el('span', '', (v.state === 'installer' ? 'new installer · ' : 'update · ') + (v.version || '?')));
    if (v.notes) {
      var n = el('span', 'update-notes', v.notes.split('\n')[0]);
      n.title = v.notes;
      panel.appendChild(n);
    }
    if (v.can_apply) {
      var b = el('button', '', 'Update');
      b.type = 'button';
      b.addEventListener('click', function () {
        b.disabled = true;
        fetch('/api/updates/apply', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                      body: JSON.stringify({ version: v.version }) })
          .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
          .then(function (x) {
            if (!x.ok) { show(null); poll(); return; }        // the offer changed: show the current one
            show({ state: 'updating', line: x.j.line }); soon();
          })
          .catch(function () { b.disabled = false; });
      });
      panel.appendChild(b);
    } else if (v.state === 'installer') {
      panel.appendChild(el('span', 'update-notes', 'see the menu-bar icon'));
    }
  }

  var quick = null;
  // while an update runs, look every few seconds until it has landed (or been switched back)
  function soon() {
    if (quick) return;
    quick = setInterval(function () {
      fetch('/api/updates').then(function (r) { return r.ok ? r.json() : null; }).then(function (v) {
        if (v && v.state === 'updating') { show(v); return; }
        clearInterval(quick); quick = null; show(v);
      }).catch(function () {});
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
