// environments.js — the spine's Environments menu (docs/agent-environments.md). "you" is the person's own room;
// every other row is an agent environment (an environment.json under MNEM_AGENTS_DIR). Choosing one starts its
// room when it is down (bin/room, then the room waits for the port) and opens it.
(function () {
  var btn = document.getElementById('env-switch');
  if (!btn) return;
  var pop = null;
  function node(tag, cls, text) {
    var n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n;
  }
  function close() { if (pop) { pop.remove(); pop = null; document.removeEventListener('click', outside, true); } }
  function outside(e) { if (pop && !pop.contains(e.target) && e.target !== btn) close(); }

  function row(label, meta, active, onPick) {
    var r = node('button', 'id-row env-row' + (active ? ' active' : ''));
    r.type = 'button'; r.setAttribute('role', 'menuitem');
    r.appendChild(node('span', 'seal', active ? '●' : '○'));
    r.appendChild(node('span', 'id-label', label));
    r.appendChild(node('span', 'id-meta', meta));
    if (!active) r.addEventListener('click', onPick);
    return r;
  }

  function start(env, r) {
    if (r.disabled) return;
    r.disabled = true;                   // one start per click: the server also holds one start per agent
    var meta = r.querySelector('.id-meta');
    meta.textContent = env.running ? 'opening…' : 'starting its room…';
    fetch('/api/environments/' + encodeURIComponent(env.slug) + '/start', { method: 'POST' })
      .then(function (resp) { return resp.json().then(function (j) { if (!resp.ok) throw new Error(j.error || resp.status); return j; }); })
      .then(function (j) { location.href = j.url + '/'; })
      .catch(function (e) { r.disabled = false; meta.textContent = 'could not start: ' + e.message; });
  }

  // under its button, inside the window: placed again once the list has loaded, which makes it wider
  function place() {
    if (!pop) return;
    var rect = btn.getBoundingClientRect();
    pop.style.left = '0px';                      // at its full width before it is measured
    pop.style.top = (rect.bottom + 6) + 'px';
    pop.style.left = Math.max(8, Math.min(rect.left, window.innerWidth - pop.offsetWidth - 8)) + 'px';
  }

  function open() {
    close();
    pop = node('div', 'id-pop'); pop.setAttribute('role', 'menu');
    pop.appendChild(node('div', 'id-pop-head', 'Environments'));
    var box = node('div', null, 'loading…'); pop.appendChild(box);
    document.body.appendChild(pop);
    place();
    document.addEventListener('click', outside, true);
    fetch('/api/environments').then(function (r) { return r.json(); }).then(function (d) {
      box.textContent = '';
      box.appendChild(row('you', 'your own room', d.you.current, function () { location.href = d.you.url + '/'; }));
      d.agents.forEach(function (env) {
        var meta = env.department + ' · ' + (env.running ? 'running' : 'stopped') + ' · :' + env.port +
          (env.schedule && env.schedule.exists ? ' · scheduled' : ' · no schedule');
        var r = row(env.slug, meta, env.current, function () { start(env, r); });
        box.appendChild(r);
      });
      var cap = d.agent_environments || { supported: true };
      if (cap.supported === false) {
        box.appendChild(node('div', 'id-action note', cap.note));   // the server says this machine cannot run one
      } else {
        var a = node('a', 'id-action', 'New agent…'); a.href = (d.you.current ? '' : d.you.url) + '/agents/new';
        box.appendChild(a);
      }
    }).catch(function (e) { box.textContent = 'could not list environments: ' + e.message; })
      .then(place);
  }
  btn.addEventListener('click', function () { if (pop) close(); else open(); });
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape') close(); });
})();
