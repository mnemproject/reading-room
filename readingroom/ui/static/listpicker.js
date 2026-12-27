// The list picker: a tree of the book's lists under /lists, beside a list input. Pick a list, open one to
// see its sub-lists, or start a new list (or sub-list) by name. A new list is only a path until something is
// staged into it; it shows here as "new" so it can be picked again.
//
//   ListPicker.attach(input, { book: () => '<book uuid>', archive: 'family', root: '/lists',
//                              extra: () => ['/lists/planned/ones'] })
(function () {
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function slug(s) {
    return (s || '').trim().toLowerCase().replace(/[\s_]+/g, '-').replace(/[^a-z0-9.\-]/g, '').replace(/-+/g, '-').replace(/^[-.]+|[-.]+$/g, '');
  }
  var CSS = '.lp{border:1px solid var(--line);border-radius:8px;margin-top:6px;padding:6px 8px;font-size:13px;max-height:280px;overflow:auto;background:var(--bg-surface)}' +
    '.lp-row{display:flex;align-items:center;gap:4px;padding:2px 0}' +
    '.lp-tog{width:20px;border:0;background:none;cursor:pointer;color:var(--ink-muted);padding:0}' +
    '.lp-name{border:0;background:none;cursor:pointer;font-family:var(--font-mono);padding:2px 6px;border-radius:4px;color:var(--ink)}' +
    '.lp-name:hover{background:var(--bg-hover)}.lp-name.on{background:var(--accent-wash);color:var(--accent)}' +
    '.lp-new{font-size:11px;color:var(--copper-deep);background:var(--copper-wash);border-radius:4px;padding:0 6px}' +
    '.lp-add{border:0;background:none;cursor:pointer;color:var(--ink-faint);font-size:12px;padding:0 4px;visibility:hidden}' +
    '.lp-row:hover .lp-add{visibility:visible}.lp-kids{margin-left:18px}' +
    '.lp-form{display:flex;gap:6px;margin:4px 0 4px 24px}.lp-form input{font-family:var(--font-mono);font-size:12px;padding:2px 6px}' +
    '.lp-top{display:flex;justify-content:space-between;align-items:center;margin-bottom:4px;color:var(--ink-muted)}' +
    '.lp-hint{color:var(--ink-faint);font-size:12px;padding:2px 0}';

  function attach(input, opt) {
    if (!document.getElementById('lp-css')) { var st = el('style'); st.id = 'lp-css'; st.textContent = CSS; document.head.appendChild(st); }
    var root = opt.root || '/lists', made = {}, open = {}, cache = {};
    var box = el('div', 'lp'); input.insertAdjacentElement('afterend', box);

    function current() { return (input.value || '').trim().replace(/\/+$/, ''); }
    function setValue(p) { input.value = p; input.dispatchEvent(new Event('input')); draw(); }

    function children(folder) {
      var book = opt.book(); if (!book) return Promise.resolve([]);
      var key = book + '|' + folder;
      if (cache[key]) return Promise.resolve(cache[key]);
      var url = '/api/archives/' + encodeURIComponent(opt.archive) + '/books/' + encodeURIComponent(book) + '/list?', kids = [];
      function page(cursor) {
        return fetch(url + new URLSearchParams(cursor ? { folder: folder, cursor: cursor } : { folder: folder })).then(function (r) {
          if (!r.ok) throw new Error('not listed');
          return r.json();
        }).then(function (d) {
          (d.entries || []).forEach(function (e) { if (e.is_folder && e.path !== folder) kids.push(e.path); });
          return d.next_cursor && d.next_cursor !== cursor ? page(d.next_cursor) : (cache[key] = kids);
        });
      }
      return page(null).catch(function () { return kids; });       // a part is shown, and asked for again next time
    }
    // lists that exist only as names so far: made here, or aimed at by planned crossings
    function pending() {
      var out = Object.keys(made);
      (opt.extra ? opt.extra() : []).forEach(function (p) { if (p && p.indexOf(root + '/') === 0) out.push(p.replace(/\/+$/, '')); });
      var all = {};
      out.forEach(function (p) { var segs = p.split('/'); for (var i = 3; i <= segs.length; i++) all[segs.slice(0, i).join('/')] = true; });
      return Object.keys(all);
    }
    function kidsOf(folder) {
      return children(folder).then(function (real) {
        var set = {}; real.forEach(function (p) { set[p] = 'real'; });
        pending().forEach(function (p) { if (p.slice(0, p.lastIndexOf('/')) === folder && !set[p]) set[p] = 'new'; });
        return Object.keys(set).sort().map(function (p) { return { path: p, isNew: set[p] === 'new' }; });
      });
    }

    function newForm(parent, holder) {
      var f = el('div', 'lp-form'), i = el('input'), ok = el('button', 'secondary', 'Add'), no = el('button', 'secondary', 'Cancel');
      i.placeholder = parent === root ? 'new-list-name' : 'new-sub-list';
      function go() {
        var s = slug(i.value);
        if (!s) { i.focus(); return; }
        var p = parent + '/' + s; made[p] = true; open[parent] = true; setValue(p);
      }
      ok.type = no.type = 'button';
      ok.addEventListener('click', go); no.addEventListener('click', function () { f.remove(); });
      i.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); go(); } if (e.key === 'Escape') f.remove(); });
      f.appendChild(i); f.appendChild(ok); f.appendChild(no); holder.appendChild(f); i.focus();
    }

    function node(n, holder) {
      var wrap = el('div'), row = el('div', 'lp-row');
      var tog = el('button', 'lp-tog', open[n.path] ? '▾' : '▸'); tog.type = 'button'; tog.setAttribute('aria-label', 'open ' + n.path);
      var name = el('button', 'lp-name' + (current() === n.path ? ' on' : ''), n.path.split('/').pop()); name.type = 'button';
      name.title = n.path;
      var add = el('button', 'lp-add', '+ sub-list'); add.type = 'button';
      row.appendChild(tog); row.appendChild(name);
      if (n.isNew) row.appendChild(el('span', 'lp-new', 'new'));
      row.appendChild(add); wrap.appendChild(row);
      var kids = el('div', 'lp-kids'); wrap.appendChild(kids);
      tog.addEventListener('click', function () { open[n.path] = !open[n.path]; draw(); });
      name.addEventListener('click', function () { setValue(n.path); });
      add.addEventListener('click', function () { open[n.path] = true; newForm(n.path, kids); });
      if (open[n.path]) level(n.path, kids);
      holder.appendChild(wrap);
    }
    function level(folder, holder) {
      kidsOf(folder).then(function (list) {
        if (!list.length && folder !== root) holder.appendChild(el('div', 'lp-hint', 'no sub-lists'));
        list.forEach(function (n) { node(n, holder); });
        if (!list.length && folder === root) holder.appendChild(el('div', 'lp-hint', 'no lists in this book yet — start one'));
      });
    }
    function draw() {
      box.textContent = '';
      var top = el('div', 'lp-top'); top.appendChild(el('span', null, root + '/'));
      var nw = el('button', 'secondary', '+ New list'); nw.type = 'button';
      top.appendChild(nw); box.appendChild(top);
      var body = el('div'); box.appendChild(body);
      nw.addEventListener('click', function () { newForm(root, body); });
      // open the branch down to whatever is typed, so the current pick is visible
      var segs = current().split('/');
      for (var i = 3; i < segs.length; i++) open[segs.slice(0, i).join('/')] = true;
      level(root, body);
    }
    input.addEventListener('change', draw);
    return { refresh: function () { cache = {}; draw(); }, draw: draw };
  }
  window.ListPicker = { attach: attach, slug: slug };
})();
