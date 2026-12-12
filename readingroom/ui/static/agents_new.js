// agents_new.js — /agents/new: department → candidates → pick → create (docs/agent-environments.md). The server
// holds the candidates' seeds under a one-time token; this page only ever sees names, slugs and addresses.
(function () {
  var $ = function (id) { return document.getElementById(id); };
  var token = null, made = null;
  function err(m) { $('an-error').hidden = !m; $('an-error').textContent = m || ''; }
  function post(url, body) {
    return fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status)); return j; }); });
  }
  fetch('/api/environments').then(function (r) { return r.json(); }).then(function (d) {
    var sel = $('an-dep');
    (d.deployments || []).forEach(function (dep) { var o = document.createElement('option'); o.value = o.textContent = dep; sel.appendChild(o); });
    if (!sel.options.length) { var o = document.createElement('option'); o.value = ''; o.textContent = '(no archive joined)'; sel.appendChild(o); }
  });
  $('an-offer').addEventListener('click', function () {
    err(''); $('an-create').disabled = true;
    post('/api/agents/candidates', { department: $('an-dept').value, count: 5 }).then(function (j) {
      token = j.token;
      var box = $('an-cands'); box.textContent = '';
      j.candidates.forEach(function (c) {
        var l = document.createElement('label');
        var i = document.createElement('input'); i.type = 'radio'; i.name = 'an-pick'; i.value = c.index;
        i.addEventListener('change', function () { $('an-create').disabled = false; });
        var s = document.createElement('strong'); s.textContent = c.slug;
        var a = document.createElement('span'); a.className = 'addr'; a.textContent = c.address;
        l.appendChild(i); l.appendChild(s); l.appendChild(a); box.appendChild(l);
      });
      $('an-pick-step').hidden = false;
    }).catch(function (e) { err(e.message); });
  });
  $('an-create').addEventListener('click', function () {
    var pick = document.querySelector('input[name="an-pick"]:checked');
    if (!pick || !token) return;
    err(''); $('an-create').disabled = true;
    var body = { token: token, pick: parseInt(pick.value, 10), deployment: $('an-dep').value || null };
    if ($('an-name').value.trim()) body.name = $('an-name').value.trim().toLowerCase();
    token = null;                    // one use: a retry asks for new names
    post('/api/agents/create', body).then(function (env) {
      made = env;
      var dl = $('an-summary'); dl.textContent = '';
      [['slug', env.slug], ['department', env.department], ['path', env.path], ['address', env.address],
       ['archive', env.deployment], ['room', env.url]].forEach(function (p) {
        var dt = document.createElement('dt'); dt.textContent = p[0];
        var dd = document.createElement('dd'); dd.textContent = p[1];
        dl.appendChild(dt); dl.appendChild(dd);
      });
      $('an-task').textContent = env.scheduled_task_id;
      $('an-pick-step').hidden = true; $('an-done').hidden = false;
    }).catch(function (e) { err(e.message + ' — ask for new names to try again'); });
  });
  $('an-open').addEventListener('click', function () {
    if (!made) return;
    $('an-open').disabled = true; $('an-open').textContent = 'starting its room…';
    post('/api/environments/' + encodeURIComponent(made.slug) + '/start', {}).then(function (j) { location.href = j.url + '/'; })
      .catch(function (e) { err(e.message); $('an-open').disabled = false; $('an-open').textContent = 'Open its room'; });
  });
})();
