// mint.js — the "Mint as NFT" sheet (readingroom/nft_mint_api.py). Three steps, and only the last one signs:
//
//   1. PREVIEW  derive the NFT from the selected record (editable), price it: the pallet_nfts calls, each deposit,
//               the fee allowance, against the identity's own balance. Nothing is written.
//   2. STAGE    write the metadata records into the identity's nfts book's pending log. Nothing is signed; it can be
//               discarded.
//   3. SIGN     on the person's own click, after a confirm naming every call and the total: the calls go to the
//               chain in order, each recorded in the ledger as it lands, then the nfts book is pushed with exactly
//               the paths shown.
//
// Every value from the chain or a record is put into the page as TEXT (textContent), never as HTML.
(function () {
  var A = window.BROWSE.archive, B = window.BROWSE.book;
  var enc = encodeURIComponent;
  var root = '/api/archives/' + enc(A);
  var subject = null, where = null, lastPlan = null, derived = null;

  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function api(path, body) {
    var opts = body === undefined ? {} : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
    return fetch(path, opts).then(function (r) {
      return r.text().then(function (t) { var j; try { j = JSON.parse(t); } catch (e) { j = { error: t }; } return { ok: r.ok, j: j }; });
    }).catch(function (e) { return { ok: false, j: { error: String(e && e.message || e) } }; });
  }
  function body() { return $('mint-body'); }
  function clear() { var b = body(); b.textContent = ''; return b; }
  function say(text, cls) { var p = el('p', 'note ' + (cls || ''), text); body().appendChild(p); return p; }
  function eyebrow(t) { body().appendChild(el('div', 'eyebrow', t)); }
  function kvTable(rows) {
    var t = el('table'), tb = el('tbody');
    rows.forEach(function (r) { var tr = el('tr'); tr.appendChild(el('th', '', r[0])); tr.appendChild(el('td', 'mono', r[1])); tb.appendChild(tr); });
    t.appendChild(tb); return t;
  }
  function nftsBase() { return root + '/books/' + enc(where.nfts_book.book) + '/nfts'; }

  // ---------------------------------------------------------------- open
  function open(s) {
    subject = s; lastPlan = null; derived = null;
    var b = clear(); b.appendChild(el('p', 'faint mono', 'reading the chain…'));
    api(root + '/nfts').then(function (r) {
      where = r.ok ? r.j : null;
      if (!r.ok) { clear(); say(r.j.error || 'could not read', 'danger'); return; }
      if (where.staged && where.staged.plan) return showStaged(where.staged);
      if (!where.nfts_book) return chooseBook();
      form();
    });
  }

  // ---------------------------------------------------------------- the nfts book
  function chooseBook() {
    var b = clear();
    say('NFT records go to a dedicated nfts book. None is chosen for this identity, and no book is labelled “nfts”.');
    say('Ask the custodian for an nfts book if there is none, or choose a book you hold:', 'mono');
    var sel = el('select'); (where.books || []).forEach(function (x) { var o = el('option', '', (x.label || x.book) + ' · ch' + x.channel); o.value = x.book; sel.appendChild(o); });
    var go = el('button', 'primary', 'Use this book'); go.type = 'button';
    go.onclick = function () { api(root + '/nfts/book', { book: sel.value }).then(function (r) { if (!r.ok) say(r.j.error, 'danger'); else open(subject); }); };
    var row = el('div', 'win-actions'); row.appendChild(sel); row.appendChild(go); b.appendChild(row);
  }

  // ---------------------------------------------------------------- 1. the form + preview
  var ITEM = ['name', 'description', 'image', 'animation_url', 'external_url'];
  var COLL = ['name', 'description', 'image', 'external_url'];
  function input(id, label, value, long) {
    var wrap = el('label', 'mint-field'); wrap.appendChild(el('span', 'k', label));
    var i = el(long ? 'textarea' : 'input', 'mono'); i.id = id; i.value = value || ''; if (long) i.rows = 3;
    i.style.width = '100%'; wrap.appendChild(i); wrap.style.display = 'block'; wrap.style.margin = '4px 0';
    return wrap;
  }
  function form() {
    var b = clear();
    b.appendChild(kvTable([['record', subject.path], ['book', B], ['nfts book', (where.nfts_book.label || where.nfts_book.book) + ' · ch' + where.nfts_book.channel],
                           ['minting as', where.address || '—'], ['balance', where.balance ? where.balance.mai : 'unknown (the chain door cannot read it)']]));
    if (where.chain_error) { say(where.chain_error, 'danger'); return; }
    eyebrow('collection');
    var sel = el('select'); sel.id = 'mint-collection';
    var cdep = where.deposits && where.deposits.collection ? where.deposits.collection.mai : '?';
    var nw = el('option', '', 'New collection (id ' + where.next_collection + ', ' + cdep + ' deposit)'); nw.value = 'new'; sel.appendChild(nw);
    (where.collections || []).forEach(function (c) {
      var name = c.pointer ? ' · ' + c.pointer.metarium : '';
      var o = el('option', '', 'Collection ' + c.collection + ' · ' + c.items + ' item(s)' + name); o.value = String(c.collection);
      if (!(c.can_mint && c.can_set_metadata)) { o.disabled = true; o.textContent += c.can_mint ? ' — metadata locked' : ' — cannot mint here'; }
      sel.appendChild(o);
    });
    b.appendChild(sel);
    sel.onchange = function () { derived = null; editionRow(); preview(); };
    // an edition: N numbered copies (1 of N … N of N); its size is fixed at create (the collection's max supply)
    var ed = el('div'); ed.id = 'mint-edition'; b.appendChild(ed);
    editionRow();
    // who filed the record, read on its own (a history walk) so Preview never waits on it: a warning, never a block
    var who = el('div'); who.id = 'mint-authorship'; b.appendChild(who);
    authorship(who);
    var fields = el('div'); fields.id = 'mint-fields'; b.appendChild(fields);
    var batch = el('div'); batch.id = 'mint-batch'; b.appendChild(batch);
    preview();
  }
  function editionRow() {
    var box = $('mint-edition'); if (!box) return; box.textContent = '';
    var isNew = $('mint-collection').value === 'new';
    var lab = el('label', 'mint-field'), cb = el('input'); cb.type = 'checkbox'; cb.id = 'mint-ed-on';
    lab.appendChild(cb); lab.appendChild(el('span', 'k', isNew ? ' Mint as an edition (numbered copies, 1 of N … N of N)' : ' Mint the next copies of this edition'));
    box.appendChild(lab);
    var more = el('div'); more.style.display = 'none'; box.appendChild(more);
    if (isNew) more.appendChild(input('mint-ed-size', 'edition size N (fixed once minted; the chain refuses copy N+1)', ''));
    more.appendChild(input('mint-ed-count', 'copies to mint now (blank: ' + (isNew ? 'all N, at most 50 in one signing' : 'one') + ')', ''));
    if (isNew) more.appendChild(input('mint-ed-license', 'license (a book path or URI of a license record; optional)', ''));
    cb.onchange = function () { more.style.display = cb.checked ? '' : 'none'; };
  }
  function editionReq() {
    var cb = $('mint-ed-on'); if (!cb || !cb.checked) return null;
    var out = {}, size = $('mint-ed-size'), count = $('mint-ed-count'), lic = $('mint-ed-license');
    if (size && size.value.trim()) out.size = Number(size.value.trim());
    if (count && count.value.trim()) out.count = Number(count.value.trim());
    if (lic && lic.value.trim()) out.license_ref = lic.value.trim();
    return out;
  }
  function authorship(box) {
    var asked = subject;
    box.appendChild(el('p', 'faint mono', 'checking who filed this record…'));
    api(root + '/books/' + enc(B) + '/nft/authorship?path=' + enc(subject.path)).then(function (r) {
      if (asked !== subject) return;
      box.textContent = '';
      if (!r.ok) { box.appendChild(el('p', 'note warn', 'Who filed this record could not be checked: ' + (r.j.error || 'unknown') + '. Mint it only if you have the right to.')); return; }
      if (!r.j.mine && r.j.warning) box.appendChild(el('p', 'note warn mint-authorship', r.j.warning));
    });
  }
  function edits(names, prefix, from) {
    var out = {};
    names.forEach(function (k) { var i = $(prefix + k); if (!i) return; var v = i.value.trim(); if (v !== ((from || {})[k] || '')) out[k] = v; });
    return out;
  }
  function request() {
    var c = $('mint-collection').value, req = { path: subject.path, kuri: subject.kuri, collection: c === 'new' ? 'new' : Number(c) };
    if (derived) req.edits = { item: edits(ITEM, 'mint-i-', derived.item), collection: c === 'new' ? edits(COLL, 'mint-c-', derived.collection) : {} };
    var ed = editionReq(); if (ed) req.edition = ed;
    return req;
  }
  function renderFields(p) {
    var f = $('mint-fields'); f.textContent = '';
    f.appendChild(el('div', 'eyebrow', 'item metadata (derived from the record; edit before staging)'));
    ITEM.forEach(function (k) { f.appendChild(input('mint-i-' + k, k, p.item_metadata[k], k === 'description')); });
    f.appendChild(el('p', 'note mono', 'stands for ' + p.subject.uri));
    if (p.new_collection) {
      f.appendChild(el('div', 'eyebrow', 'new collection metadata'));
      COLL.forEach(function (k) { f.appendChild(input('mint-c-' + k, k, (p.collection_metadata || {})[k], k === 'description')); });
    }
    var row = el('div', 'win-actions'), again = el('button', '', 'Preview again'); again.type = 'button';
    again.onclick = preview; row.appendChild(again); f.appendChild(row);
  }
  function preview() {
    var out = $('mint-batch'); out.textContent = ''; out.appendChild(el('p', 'faint mono', 'pricing…'));
    api(root + '/books/' + enc(B) + '/nft/plan', request()).then(function (r) {
      out.textContent = '';
      if (!r.ok) { out.appendChild(el('p', 'note danger', r.j.error || 'could not plan')); return; }
      var p = r.j; lastPlan = p;
      if (!derived) { derived = { item: p.item_metadata, collection: p.collection_metadata }; renderFields(p); }
      out.appendChild(batchView(p, false));
      var row = el('div', 'win-actions');
      var st = el('button', 'primary', 'Stage into the nfts book'); st.type = 'button';
      st.onclick = function () { stage(st); };
      row.appendChild(st); row.appendChild(el('span', 'note', 'stages only: nothing is signed or sent to the chain'));
      out.appendChild(row);
    });
  }

  // ---------------------------------------------------------------- the batch, as the person sees it
  function batchView(p, staged) {
    var box = el('div');
    var ed = p.edition;
    box.appendChild(el('div', 'eyebrow', ed ? 'the batch · edition of ' + ed.size + ' in collection ' + p.collection + ' · copies ' +
                                              ed.labels[0] + (ed.labels.length > 1 ? ' … ' + ed.labels[ed.labels.length - 1] : '')
                                            : 'the batch · NFT ' + p.collection + '/' + p.item));
    if (ed) box.appendChild(kvTable([['edition size', String(ed.size) + ' (fixed: the collection\'s max supply)'],
                                     ['copies in this batch', ed.labels.join(', ')], ['license', ed.license_ref || 'none named']]));
    var t = el('table'), th = el('thead'), hr = el('tr');
    ['#', 'extrinsic', 'what', 'deposit'].forEach(function (h) { hr.appendChild(el('th', '', h)); });
    th.appendChild(hr); t.appendChild(th);
    var tb = el('tbody');
    p.calls.forEach(function (c, i) {
      var tr = el('tr'); tr.appendChild(el('td', 'mono', String(i + 1))); tr.appendChild(el('td', 'mono', c.module + '.' + c.call));
      tr.appendChild(el('td', '', c.what)); tr.appendChild(el('td', 'mono', c.deposit_mai)); tb.appendChild(tr);
    });
    t.appendChild(tb); box.appendChild(t);
    var d = p.deposit, rows = [['deposits', d.mai], ['fee allowance', d.fee_allowance.mai + ' (' + p.calls.length + ' calls)'], ['needed', d.needed.mai],
                               ['balance', p.balance ? p.balance.mai : 'unknown']];
    box.appendChild(kvTable(rows));
    if (d.source && d.source !== 'chain') box.appendChild(el('p', 'note warn', 'Deposits are the ' + d.source + ' values: this chain door cannot read the chain\'s own constants.'));
    if (p.affordable === false) box.appendChild(el('p', 'note danger', 'The balance does not cover the deposits and fees. Top up ' + p.address + ' first; the chain would refuse part-way.'));
    box.appendChild(el('div', 'eyebrow', 'on chain (each pointer ≤ 256 bytes)'));
    p.files.forEach(function (f) { box.appendChild(el('pre', 'json mono', f.record_path + '\n' + f.onchain)); });
    box.appendChild(el('div', 'eyebrow', staged ? 'the commit to the nfts book (staged; the ledger entries join it as the calls land)' : 'the commit to the nfts book'));
    var ul = el('ul', 'mono'); (p.paths || []).forEach(function (x) { ul.appendChild(el('li', '', x)); }); box.appendChild(ul);
    return box;
  }

  // ---------------------------------------------------------------- 2. stage
  function stage(btn) {
    btn.disabled = true;
    var req = request(); req.source_book = B;
    api(nftsBase() + '/stage', req).then(function (r) {
      if (!r.ok) { btn.disabled = false; say(r.j.error || 'could not stage', 'danger'); return; }
      showStaged({ status: 'staged', plan: r.j, landed: [] });
    });
  }

  // ---------------------------------------------------------------- 3. sign (the person's word)
  function showStaged(st) {
    var p = st.plan, b = clear();
    b.appendChild(kvTable([['record', p.subject.path], ['nfts book', (p.nfts_book.label || p.nfts_book.book) + ' · ch' + p.nfts_book.channel],
                           ['signs as', (p.identity || '') + ' · ' + p.address], ['status', st.status]]));
    if ((st.landed || []).length) say((st.landed.length) + ' call(s) already landed: ' + st.landed.map(function (x) { return x.call; }).join(', ') + '. Signing again resumes after them.', 'warn');
    b.appendChild(batchView(p, true));
    var row = el('div', 'win-actions');
    var dead = (st.landed || []).some(function (x) { return x.call === 'create' && x.created != null && x.created !== p.collection; });
    if (dead) {
      say('The create made another collection (another account took ' + p.collection + '). Nothing more will be signed for this mint. ' +
          'Record and close pushes the ledger of what was spent to the nfts book and unstages the records.', 'danger');
      var close = el('button', 'primary', 'Record and close…'); close.type = 'button';
      close.onclick = function () {
        if (!window.confirm('Push the ledger of what landed to the nfts book (a book commit signed with your key; no chain call), and unstage this mint\'s records?')) return;
        close.disabled = true;
        api(nftsBase() + '/close', { expect_identity: p.identity }).then(function (r) {
          if (!r.ok) { close.disabled = false; say(r.j.error || 'could not close', 'danger'); return; }
          var bb = clear(); bb.appendChild(el('p', 'note', 'Recorded and closed.'));
          var ul = el('ul', 'mono'); (r.j.ledger || []).forEach(function (x) { ul.appendChild(el('li', '', x)); }); bb.appendChild(ul);
        });
      };
      row.appendChild(close); b.appendChild(row);
      return;
    }
    var sign = el('button', 'primary', 'Sign and mint…'); sign.type = 'button';
    var drop = el('button', 'pending', 'Discard'); drop.type = 'button';
    sign.onclick = function () {
      var landed = {}; (st.landed || []).forEach(function (x) { landed[x.key || x.call] = true; });
      var left = p.calls.filter(function (c) { return !landed[c.key || c.call]; });
      var lines = left.map(function (c, i) { return (i + 1) + '. ' + c.module + '.' + c.call + ' — ' + c.what + ' (' + c.deposit_mai + ')'; });
      var head = left.length ? 'Sign ' + left.length + ' extrinsic(s) as ' + p.address + ' on this chain, then push ' :
                               'Every call has landed. Push ';
      var ok = window.confirm(head + p.paths.length + ' path(s) (plus one ledger entry per call) to the nfts book?' +
                              (lines.length ? '\n\n' + lines.join('\n') + '\n\nDeposits as listed, plus fees.' : ''));
      if (!ok) return;
      sign.disabled = true; drop.disabled = true;
      api(nftsBase() + '/push', { expect_paths: p.paths, expect_identity: p.identity }).then(function (r) {
        if (!r.ok) {
          // what landed may have changed: re-read before offering Sign again, so its confirm lists only what is left
          var msg = r.j.error || 'could not sign';
          api(root + '/nfts').then(function (w) {
            if (w.ok && w.j.staged && w.j.staged.plan) { where = w.j; showStaged(w.j.staged); } else open(subject);
            say(msg, 'danger');
          });
          return;
        }
        done(r.j);
      });
    };
    drop.onclick = function () {
      api(nftsBase() + '/discard', {}).then(function (r) { if (!r.ok) say(r.j.error, 'danger'); else open(subject || { path: p.subject.path, kuri: p.subject.kuri || null }); });
    };
    row.appendChild(sign); row.appendChild(drop);
    if (p.edition && (st.landed || []).length) {
      // an edition stopped part-way: keep what landed (a book push of exactly the paths shown; no chain call)
      var keep = el('button', 'pending', 'Keep the copies that landed…'); keep.type = 'button';
      keep.onclick = function () {
        api(nftsBase() + '/keep-landed').then(function (r) {
          if (!r.ok) { say(r.j.error || 'cannot keep what landed', 'danger'); return; }
          var cp = r.j.copies, sz = cp.size;
          function said(ns) { return ns.length ? ns.map(function (n) { return n + ' of ' + sz; }).join(', ') : 'none'; }
          if (!window.confirm('Push to the nfts book (a book commit signed with your key; no chain call):\n\n' + r.j.paths.join('\n') +
                              '\n\nCopies kept: ' + said(cp.landed) + '\nNot minted (their records are unstaged; mint them later): ' + said(cp.missing))) return;
          keep.disabled = true; sign.disabled = true; drop.disabled = true;
          api(nftsBase() + '/keep-landed', { expect_paths: r.j.paths, expect_identity: p.identity }).then(function (k) {
            if (!k.ok) { keep.disabled = false; sign.disabled = false; drop.disabled = false; say(k.j.error || 'could not push', 'danger'); return; }
            if (!k.j.stored) {
              keep.disabled = false; sign.disabled = false; drop.disabled = false;
              say('Nothing was changed: the nfts book push did not store (' + ((k.j.push || {}).kind || 'unknown') + '). The mint is staged as before — sign again to resume, or try keeping the landed copies again.', 'danger');
              return;
            }
            var bb = clear(); bb.appendChild(el('p', 'note', 'Kept copies ' + said(k.j.copies.landed) + '. Not minted: ' + said(k.j.copies.missing) + '.' +
                                                 (k.j.recovered ? ' (The push reported an error after the commit had landed; the book holds it.)' : '')));
            var ul = el('ul', 'mono'); (k.j.ledger || []).forEach(function (x) { ul.appendChild(el('li', '', x)); }); bb.appendChild(ul);
          });
        });
      };
      row.appendChild(keep);
    }
    row.appendChild(el('span', 'note', 'signing uses your key: the calls cost the deposits shown'));
    b.appendChild(row);
  }
  function done(out) {
    var b = clear();
    if (!out.stored) {
      b.appendChild(el('p', 'note danger', 'The calls landed, but the nfts book push did not store (' + ((out.push || {}).kind || 'unknown') +
                       '). Open the mint again and sign: it resumes with the book push, and re-sends no call.'));
      return;
    }
    b.appendChild(el('p', 'note', out.edition ? 'Minted ' + out.edition.labels.join(', ') + ' of the edition in collection ' + out.collection + '.'
                                             : 'Minted NFT ' + out.collection + '/' + out.item_id + '.'));
    var mine = el('a', 'hash', 'See it in My NFTs →'); mine.href = '/nfts/' + enc(A); b.appendChild(mine);
    b.appendChild(kvTable([['owner', (out.item || {}).owner || '—'], ['on chain', (out.item || {}).metadata || '—'],
                           ['commit', (out.push || {}).commit_kuri || (out.push || {}).kind || '—']]));
    b.appendChild(el('div', 'eyebrow', 'ledger'));
    var ul = el('ul', 'mono'); (out.ledger || []).forEach(function (x) { ul.appendChild(el('li', '', x)); }); b.appendChild(ul);
  }

  // a deep link that asked for the Mint sheet on a record this identity cannot mint: said plainly, nothing else
  function refuse(text) { clear(); say(text, 'danger'); }

  window.rrMint = { open: open, refuse: refuse };
})();
