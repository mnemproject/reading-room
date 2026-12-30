// settings.js — the person's addresses: which one new archives use, and adding another. Every word that came from a
// record is put in with textContent.
(function () {
  var $ = function (id) { return document.getElementById(id); };
  function say(msg) { var e = $('settings-error'); e.textContent = msg || ''; e.hidden = !msg; }
  function answer(r) {
    return r.json().catch(function () { return {}; }).then(function (j) {
      if (!r.ok) throw new Error(j.error || j.detail || ('HTTP ' + r.status));
      return j;
    });
  }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text) e.textContent = text; return e; }
  function paint(own) {
    var box = $('addresses'); box.textContent = '';
    own.identities.forEach(function (row) {
      var line = el('div', 'who-line'), lab = el('label', 'who-option' + (row.address === own.default ? ' selected' : ''));
      var r = el('input'); r.type = 'radio'; r.name = 'default'; r.value = row.address; r.checked = row.address === own.default;
      r.addEventListener('change', function () {
        say('');
        var fd = new FormData(); fd.append('address', row.address);
        fetch('/api/own/use', { method: 'POST', body: fd }).then(answer).then(load)
          .catch(function (e) { load().then(function () { say(e.message); }); });
      });
      var body = el('span');
      body.appendChild(el('strong', '', row.label));
      if (row.address === own.default) { body.appendChild(document.createTextNode(' ')); body.appendChild(el('span', 'chip ok', 'new archives use this')); }
      body.appendChild(el('span', 'note mono who-detail own-full', row.address));
      body.appendChild(el('span', 'note who-detail', (row.archives.length ? 'In ' + row.archives.join(', ') : 'In no archive yet') +
                                                    (row.backed_up ? ' · backed up' : ' · backup still to do')));
      lab.appendChild(r); lab.appendChild(body); line.appendChild(lab);
      var a = el('a', 'btn', 'Copy or share'); a.href = '/join?own=' + encodeURIComponent(row.address);
      a.setAttribute('aria-label', 'Copy or share the address of ' + row.label);
      line.appendChild(a); box.appendChild(line);
    });
    if (!own.identities.length) box.appendChild(el('p', 'sub', 'No address yet.'));
    $('add-address').textContent = own.identities.length ? 'Add another address' : 'Make your first address';
    var kept = $('in-vault-list'); kept.textContent = '';
    own.in_vault.forEach(function (row) {
      var line = el('div', 'who-line'), body = el('span', 'who-option');
      body.appendChild(el('strong', '', row.label));
      body.appendChild(el('span', 'note mono who-detail own-full', row.address));
      var b = el('button', 'secondary', 'Use it here'); b.type = 'button';
      b.addEventListener('click', function () {
        say(''); b.disabled = true;
        var fd = new FormData(); fd.append('identity', row.identity);
        fetch('/api/own/take-back', { method: 'POST', body: fd }).then(answer).then(load)
          .catch(function (e) { b.disabled = false; say(e.message); });
      });
      line.appendChild(body); line.appendChild(b); kept.appendChild(line);
    });
    $('in-vault').hidden = !own.in_vault.length;
    var ul = $('staying-list'); ul.textContent = '';
    own.staying.forEach(function (s) { ul.appendChild(el('li', '', s.archive + ': ' + s.label + (s.address ? ' · ' + s.address : ''))); });
    $('staying').hidden = !own.staying.length;
  }
  function load() { return fetch('/api/own').then(answer).then(paint).catch(function (e) { say(e.message); }); }
  load();
})();
