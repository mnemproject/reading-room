/* research_filed.js: the page glue for /filed. Read-only: it reads archives, books and folder listings through the room's existing
 * GET routes and shows research_rows.js's rows. It writes nothing. Logic is in createFiled(els, deps) so
 * tests/research_rows_harness.js can run it under node. Two guards: every archive change bumps `seq` and empties the rows, so an
 * answer for the archive the person left is dropped, and so is a walk still running for it. */
(function (root) {
  function createFiled(els, deps) {
    var R = deps.R, seq = 0;
    function opt(sel, v, t) { var o = deps.doc.createElement('option'); o.value = v; o.textContent = t; sel.appendChild(o); }
    function get(u) { return deps.fetch(u).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); }).catch(function () { return { ok: false, j: {} }; }); }
    function listFor(a, b) {
      return function (folder, cursor) {
        return get(R.listUrl(a, b, folder, cursor)).then(function (r) {
          return r.ok ? { ok: true, entries: (r.j.entries || r.j || []), next: r.j.next_cursor || '' }
                      : { ok: false, error: (r.j && r.j.error) || 'could not list ' + folder };
        });
      };
    }
    function show(mine) {
      var a = els.archive.value, b = els.book.value;
      if (!a || !b) { els.rows.textContent = ''; return Promise.resolve(); }
      els.say.textContent = 'reading…';
      return R.collect(listFor(a, b), { limit: 50 }).then(function (res) {
        if (mine !== seq) return;
        els.say.textContent = '';
        R.render(els.rows, deps.doc, res, { template: els.template, link: function (r) { return R.browseHref(a, b, r.path, !!r.folder); } });
      }).catch(function () { if (mine === seq) els.say.textContent = 'the room did not answer'; });
    }
    function books() {
      var mine = ++seq, a = els.archive.value, sel = els.book;
      els.rows.textContent = ''; els.say.textContent = '';
      sel.textContent = ''; opt(sel, '', 'choose the research book');
      if (!a) return Promise.resolve();
      return get('/api/archives/' + encodeURIComponent(a) + '/books').then(function (r) {
        if (mine !== seq) return;                                   // the person has moved to another archive
        (r.ok && Array.isArray(r.j) ? r.j : []).forEach(function (x) { opt(sel, x.uuid, x.label || x.uuid); });
        var hit = R.pickBook(Array.prototype.map.call(sel.options, function (o) { return { value: o.value, text: o.textContent }; }));
        if (hit) { sel.value = hit; return show(mine); }
      });
    }
    function changeBook() { return show(++seq); }
    function init() {
      return get('/api/archives').then(function (r) {
        opt(els.archive, '', 'choose an archive');
        (r.ok && Array.isArray(r.j) ? r.j : []).forEach(function (x) { opt(els.archive, x.name, x.name); });
        if (els.archive.children.length === 2) { els.archive.value = els.archive.children[1].value; return books(); }
      });
    }
    return { init: init, changeArchive: books, changeBook: changeBook };
  }
  if (typeof module !== 'undefined' && module.exports) { module.exports = { createFiled: createFiled }; return; }
  var $ = function (id) { return document.getElementById(id); };
  var f = createFiled({ archive: $('filed-archive'), book: $('filed-book'), rows: $('filed-rows'), say: $('filed-say'),
                        template: $('filed-rows').getAttribute('data-timeline') },
                      { R: window.ResearchRows, doc: document, fetch: function (u) { return fetch(u); } });
  $('filed-archive').addEventListener('change', function () { f.changeArchive(); });
  $('filed-book').addEventListener('change', function () { f.changeBook(); });
  f.init();
}(this));
