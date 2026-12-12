// nfts.js — My NFTs (readingroom/nft_wallet.py, plan R7). Read only: the collections this identity owns, every
// item it holds (its own collections' and anyone else's), each with its record, picture, ledger and the record it
// stands for; and the items it sent away. Every value from the chain or a record goes into the page as TEXT
// (textContent), never as HTML; a link is set only from a room path the server built (/browse/ or /media/). An
// item this identity owns offers Transfer… (nft-transfer.js, R8).
(function () {
  var A = window.NFTS.archive, enc = encodeURIComponent, ctx = null;
  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  // only the two room pages the server builds links to: the archive browser and the media route
  function roomHref(h) { return typeof h === 'string' && /^\/(browse|media)\/[^\\]*$/.test(h) ? h : null; }
  function link(text, href) {
    var h = roomHref(href); if (!h) return el('span', 'faint', text);
    var a = el('a', 'hash', text); a.href = h; return a;
  }
  function kv(rows) {
    var t = el('table', 'kv'), tb = el('tbody');
    rows.forEach(function (r) {
      if (r[1] == null || r[1] === '') return;
      var tr = el('tr'); tr.appendChild(el('th', '', r[0]));
      var td = el('td', 'mono'); if (r[1] instanceof Node) td.appendChild(r[1]); else td.textContent = String(r[1]);
      tr.appendChild(td); tb.appendChild(tr);
    });
    t.appendChild(tb); return t;
  }
  function ledgerList(entries, open) {
    var d = el('details'); if (open) d.open = true;
    d.appendChild(el('summary', 'mono', 'ledger · ' + entries.length + ' entr' + (entries.length === 1 ? 'y' : 'ies')));
    if (!entries.length) { d.appendChild(el('p', 'note', 'Nothing in your nfts book’s ledger about this one.')); return d; }
    var ul = el('ul', 'mono');
    entries.forEach(function (e) {
      var line = (e.at || '') + ' · ' + e.op + ' · ' + e.status;
      if (e.edition && e.edition.label) line += ' · ' + e.edition.label;
      if (e.to) line += ' → ' + e.to;
      if (e.deposit_plancks) line += ' · deposit ' + e.deposit_mai;
      var li = el('li', '', line);
      if (e.extrinsic && e.extrinsic.hash) li.appendChild(el('div', 'faint', 'extrinsic ' + e.extrinsic.hash + (e.extrinsic.block_number != null ? ' · block ' + e.extrinsic.block_number : '')));
      ul.appendChild(li);
    });
    d.appendChild(ul); return d;
  }
  function picture(img) {
    var src = img && roomHref(img.src);
    if (!src) return el('div', 'nopic', 'no picture this room can show');
    var i = el('img', 'pic'); i.alt = ''; i.loading = 'lazy'; i.src = src; return i;
  }
  function subjectRow(s) {
    if (!s || !s.uri) return null;
    var box = el('div');
    box.appendChild(s.browse ? link(s.label || s.path || s.uri, s.browse) : el('span', '', s.label || s.path || s.uri));
    box.appendChild(el('div', 'faint', s.uri));
    if (s.note) box.appendChild(el('div', 'note warn', s.note));
    if (!s.found && s.why) box.appendChild(el('div', 'note warn', s.why));
    return box;
  }

  function collectionCard(c) {
    var card = el('div', 'nft-card'), m = c.metadata || {};
    card.appendChild(el('h4', '', (m.label || 'Collection') + ' · #' + c.collection));
    if (m.description) card.appendChild(el('p', '', m.description));
    card.appendChild(kv([['items', String(c.items)],
                         ['edition', c.edition ? 'an edition of ' + c.edition.size : null],
                         ['license', c.edition ? c.edition.license_ref : null],
                         ['roles', c.roles ? Object.keys(c.roles).filter(function (k) { return c.roles[k]; }).join(', ') || 'none' : null],
                         ['record', c.record_href ? link('open the collection record', c.record_href) : null],
                         ['on chain', c.metadata_onchain || '—']]));
    if (c.metadata_why) card.appendChild(el('p', 'note warn', c.metadata_why));
    card.appendChild(ledgerList(c.ledger || []));
    return card;
  }
  function itemCard(it) {
    var card = el('div', 'nft-card'), m = it.metadata || {};
    card.appendChild(picture(it.image));
    card.appendChild(el('h4', '', (m.label || 'NFT') + ' · ' + it.collection + '/' + it.item));
    var ed = it.edition || m.edition;
    if (ed && ed.label) card.appendChild(el('div', 'eyebrow nft-edition', 'edition · ' + ed.label));
    if (it.error) { card.appendChild(el('p', 'note danger', it.error)); card.appendChild(ledgerList(it.ledger || [])); return card; }
    if (m.description) card.appendChild(el('p', '', m.description));
    card.appendChild(kv([
      ['stands for', subjectRow(it.subject)],
      ['edition', ed && ed.label ? ed.label : null],
      ['license', ed ? ed.license_ref : null],
      ['collection', it.own_collection ? 'yours' : ('owned by ' + (it.collection_owner || 'unknown'))],
      ['owner', it.owner],
      ['image', m.image], ['animation', m.animation_url], ['web page', m.external_url],
      ['metadata', m.metadata && m.metadata.ipfs ? m.metadata.ipfs : null],
      ['record', it.record_href ? link('open the NFT record', it.record_href) : null],
      ['on chain', it.metadata_onchain || '—']]));
    if (it.metadata_why) card.appendChild(el('p', 'note warn', it.metadata_why));
    if (window.rrNftTransfer && ctx && ctx.nfts_book && it.owner === ctx.address && !ctx.transfer) {
      var act = el('div', 'actions'), tr = el('button', '', 'Transfer…'); tr.type = 'button';
      tr.onclick = function () { window.rrNftTransfer.start(it, ctx, load); };
      act.appendChild(tr); card.appendChild(act);
    }
    card.appendChild(ledgerList(it.ledger || []));
    return card;
  }
  function sentCard(s) {
    var card = el('div', 'nft-card');
    card.appendChild(el('h4', '', 'NFT ' + s.collection + '/' + s.item + (s.edition && s.edition.label ? ' · ' + s.edition.label : '')));
    card.appendChild(kv([['sent to', s.to || 'unknown'], ['at', s.at], ['extrinsic', s.extrinsic && s.extrinsic.hash],
                         ['stood for', subjectRow(s.subject)]]));
    card.appendChild(ledgerList(s.ledger || []));
    return card;
  }
  function fill(id, rows, make, empty) {
    var box = $(id); box.textContent = '';
    if (!rows.length) { box.appendChild(el('p', 'note', empty)); return; }
    rows.forEach(function (r) { box.appendChild(make(r)); });
  }

  function load() {
    fetch('/api/archives/' + enc(A) + '/nfts/mine').then(function (r) {
      return r.json().then(function (j) { return { ok: r.ok, j: j }; });
    }).then(function (r) {
      var notes = $('n-notes'); notes.textContent = '';
      if (!r.ok) {
        $('n-collections').textContent = ''; notes.appendChild(el('p', 'note danger', r.j.error || 'could not read'));
        if (r.j.transfer && r.j.transfer.plan) notes.appendChild(el('p', 'note warn', 'An unfinished transfer is recorded: NFT ' + r.j.transfer.plan.collection + '/' + r.j.transfer.plan.item + ' to ' + r.j.transfer.plan.dest + '. Open this page again once the chain can be read to finish it.'));
        return;
      }
      if (r.j.transfer_error) notes.appendChild(el('p', 'note danger', r.j.transfer_error));
      var d = r.j, head = $('n-head'); head.textContent = ''; ctx = d;
      head.appendChild(kv([['identity', d.identity], ['address', d.address],
                           ['nfts book', d.nfts_book ? (d.nfts_book.label || d.nfts_book.book) + ' · ch' + d.nfts_book.channel : 'none chosen']]));
      ['chain_error', 'ledger_error', 'held_partial'].forEach(function (k) { if (d[k]) notes.appendChild(el('p', 'note ' + (k === 'held_partial' ? 'warn' : 'danger'), d[k])); });
      (d.notes || []).forEach(function (n) { notes.appendChild(el('p', 'note', n)); });
      if (d.transfer && d.transfer.plan && window.rrNftTransfer) window.rrNftTransfer.pending(d.transfer, d, notes, load);
      fill('n-collections', d.collections || [], collectionCard, 'You own no collection on this chain.');
      fill('n-items', d.items || [], itemCard, 'You hold no NFT on this chain.');
      fill('n-sent', d.sent || [], sentCard, 'Your ledger records no NFT sent away.');
    }).catch(function (e) { $('n-notes').appendChild(el('p', 'note danger', String(e && e.message || e))); });
  }
  window.rrNfts = { reload: load };
  load();
})();
