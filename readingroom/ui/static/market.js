// market.js — Market channels (readingroom/market.py, design §11f, §11h). Lists the book's channels and their
// listings, makes a channel (medium first, fixed), and publishes an item to a channel. Every write only STAGES; the
// push is the review sheet's, after the target card. Values from records go into the page as TEXT (textContent).
(function () {
  var M = window.MARKET, enc = encodeURIComponent, vocab = null, channels = [];
  var API = '/api/archives/' + enc(M.archive) + '/books/' + enc(M.book) + '/market';
  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function note(text, warn) { var n = $('m-notes'); n.textContent = ''; if (text) n.appendChild(el('p', 'note' + (warn ? ' warn' : ''), text)); }
  function get(path) { return fetch(API + path).then(function (r) { return r.json(); }); }
  function post(path, form) {
    return fetch(API + path, { method: 'POST', body: form }).then(function (r) {
      return r.json().then(function (j) { if (!r.ok) throw new Error(j.error || j.detail || ('refused (' + r.status + ')')); return j; });
    });
  }
  function medium(m) { return (vocab.mediums.filter(function (x) { return x.medium === m; })[0]) || null; }
  function label(list, key, v) { var x = list.filter(function (o) { return o[key] === v; })[0]; return x ? x.label : v; }
  function checks(box, name, rows, keyOf, labelOf, checked) {
    box.textContent = '';
    rows.forEach(function (r) {
      var l = el('label'), i = el('input'); i.type = 'checkbox'; i.name = name; i.value = keyOf(r); i.checked = !!checked;
      l.appendChild(i); l.appendChild(document.createTextNode(labelOf(r))); box.appendChild(l);
    });
  }
  function browseHref(path) {
    var folder = path.replace(/[^/]*$/, '');
    return '/browse/' + enc(M.archive) + '/' + enc(M.book) + '?folder=' + enc(folder) + '&select=' + enc(path) + '&open=1';
  }

  function render() {
    var box = $('m-channels'); box.textContent = '';
    if (!channels.length) { box.appendChild(el('p', 'faint mono', 'No channels yet. Make one below: its medium comes first.')); }
    channels.forEach(function (c) {
      var card = el('div', 'mk-card'), m = medium(c.medium);
      card.appendChild(el('h4', '', c.title || c.path));
      card.appendChild(el('div', 'mono faint', (m ? m.label : c.medium) + ' · ' + (c.kinds || []).length + ' kinds · ' + c.path));
      if (c.about) card.appendChild(el('p', '', c.about));
      var ul = el('ul');
      (c.listings || []).forEach(function (l) {
        var li = el('li'), a = el('a', '', l.title || l.path); a.href = browseHref(l.path); li.appendChild(a);
        var d = l.destinations || {}, where = (d.feeds || []).map(function (f) { return label(vocab.feeds, 'feed', f) + ' feed'; })
          .concat((d.stores || []).map(function (s) { return label(vocab.stores, 'store', s); }));
        li.appendChild(el('div', 'mono faint', ((l.category || {}).kind || '') + ' · ' + l.state + ' · ' + where.join(', ')));
        var b = el('button', '', l.state === 'listed' ? 'Unlist' : 'List');
        b.type = 'button';
        b.onclick = function () {
          var f = new FormData(); f.append('path', l.path); f.append('state', l.state === 'listed' ? 'unlisted' : 'listed');
          post('/listings/state', f).then(function () { note('Staged. Push it from the review sheet.'); load(); })
            .catch(function (e) { note(e.message, true); });
        };
        li.appendChild(b); ul.appendChild(li);
      });
      if (!(c.listings || []).length) ul.appendChild(el('li', 'faint', 'nothing listed yet'));
      card.appendChild(ul); box.appendChild(card);
    });
    var sel = $('p-channel'), keep = sel.value; sel.textContent = '';
    channels.forEach(function (c) { var o = el('option', '', (c.title || c.path) + ' (' + c.medium + ')'); o.value = c.path; sel.appendChild(o); });
    if (keep) sel.value = keep;
    pubKinds();
  }

  function newKinds() {
    var m = medium($('m-medium').value);
    checks($('m-kinds'), 'kinds', m ? m.kinds : [], function (k) { return k.kind; }, function (k) { return k.label; }, true);
  }
  function pubKinds() {
    var c = channels.filter(function (x) { return x.path === $('p-channel').value; })[0], sel = $('p-kind'), keep = sel.value;
    sel.textContent = '';
    var m = c && medium(c.medium);
    (m ? m.kinds : []).filter(function (k) { return (c.kinds || []).indexOf(k.kind) >= 0; }).forEach(function (k) {
      var o = el('option', '', k.label); o.value = k.kind; sel.appendChild(o);
    });
    if (keep) sel.value = keep;
    pubDest();
  }
  function pubDest() {
    var c = channels.filter(function (x) { return x.path === $('p-channel').value; })[0], m = c && medium(c.medium);
    var k = m && m.kinds.filter(function (x) { return x.kind === $('p-kind').value; })[0];
    var feeds = vocab.feeds.filter(function (f) { return k && k.feeds.indexOf(f.feed) >= 0; });
    var stores = vocab.stores.filter(function (s) { return k && k.stores.indexOf(s.store) >= 0; });
    checks($('p-feeds'), 'feeds', feeds, function (f) { return f.feed; }, function (f) { return f.label; }, false);
    checks($('p-stores'), 'stores', stores, function (s) { return s.store; }, function (s) { return s.label; }, false);
    if (!feeds.length) $('p-feeds').appendChild(el('span', 'faint mono', 'no free feed for this kind'));
    if (!stores.length) $('p-stores').appendChild(el('span', 'faint mono', 'no store for this kind'));
  }

  function load() {
    return Promise.all([get('/channels'), get('/licenses')]).then(function (r) {
      if (r[0].error) { note(r[0].error, true); return; }
      channels = r[0].channels || [];
      var sel = $('p-license'), keep = sel.value; sel.length = 1;
      (r[1].licenses || []).forEach(function (l) {
        var o = el('option', '', (l.label || l.path) + ' · ' + (l.rights || []).join(', ') + (l.for_sale ? ' · for sale' : ''));
        o.value = l.path; sel.appendChild(o);
      });
      if (keep) sel.value = keep;
      render();
    }).catch(function (e) { note(String(e), true); });
  }

  get('/vocabulary').then(function (v) {
    vocab = v;
    var ms = $('m-medium');
    v.mediums.forEach(function (m) { var o = el('option', '', m.label); o.value = m.medium; ms.appendChild(o); });
    ms.onchange = newKinds; newKinds();
    $('p-channel').onchange = pubKinds; $('p-kind').onchange = pubDest;
    $('m-new-form').onsubmit = function (ev) {
      ev.preventDefault();
      post('/channels', new FormData(ev.target)).then(function (j) { note('Staged ' + j.path + '. Push it from the review sheet.'); ev.target.reset(); newKinds(); load(); })
        .catch(function (e) { note(e.message, true); });
    };
    $('m-pub-form').onsubmit = function (ev) {
      ev.preventDefault();
      post('/publish', new FormData(ev.target)).then(function (j) { note('Staged ' + j.path + '. Push it from the review sheet.'); load(); })
        .catch(function (e) { note(e.message, true); });
    };
    load();
  });
})();
