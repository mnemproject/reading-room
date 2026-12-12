// nft-transfer.js — Transfer… on My NFTs (readingroom/nft_transfer.py, plan R8). Two steps, and only the second
// signs:
//
//   1. CHECK   the person pastes the recipient's address; the room refuses a malformed address, another network's
//              address, and the identity's own, and refuses an item that cannot move — each with the reason. It
//              prices the call. Nothing is written.
//   2. SIGN    the confirm sheet shows the item, the FULL recipient address and the fee. On the person's click the
//              room signs Nfts.transfer, waits for the Transferred event, writes the ledger entry and pushes the
//              nfts book. A retry never sends the transfer twice: it settles what was sent with the chain first.
//
// Every value from the chain or a record goes into the page as TEXT (textContent), never as HTML.
(function () {
  var A = window.NFTS.archive, enc = encodeURIComponent, root = '/api/archives/' + enc(A);
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function api(path, body) {
    return fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) })
      .then(function (r) { return r.text().then(function (t) { var j; try { j = JSON.parse(t); } catch (e) { j = { error: t }; } return { ok: r.ok, j: j }; }); })
      .catch(function (e) { return { ok: false, j: { error: String(e && e.message || e) } }; });
  }
  function mediaSrc(img) { return img && typeof img.src === 'string' && /^\/media\/[^\\]*$/.test(img.src) ? img.src : null; }

  var sheet = null;
  function close() { if (sheet) { sheet.remove(); sheet = null; } }
  function open(title) {
    close();
    sheet = el('div', 'nft-sheet'); sheet.setAttribute('role', 'dialog'); sheet.setAttribute('aria-modal', 'true');
    var box = el('div', 'nft-sheet-box'); sheet.appendChild(box);
    var head = el('div', 'nft-sheet-head'); head.appendChild(el('h3', '', title));
    var x = el('button', '', 'Close'); x.type = 'button'; x.onclick = close; head.appendChild(x);
    box.appendChild(head);
    var body = el('div', 'nft-sheet-body'); box.appendChild(body);
    sheet.addEventListener('keydown', function (e) { if (e.key === 'Escape') close(); });
    document.body.appendChild(sheet);
    return body;
  }
  function say(body, text, cls) { var p = el('p', 'note ' + (cls || ''), text); body.appendChild(p); return p; }
  function row(t, k, v, mono) {
    var tr = el('tr'); tr.appendChild(el('th', '', k)); var td = el('td', mono ? 'mono' : '', v); tr.appendChild(td); t.appendChild(tr); return td;
  }

  // ---------------------------------------------------------------- 1. paste and check
  function start(it, ctx, done) {
    var body = open('Transfer NFT ' + it.collection + '/' + it.item);
    body.appendChild(el('p', '', 'Paste the address to send it to. Check it against the address you were sent: a transfer cannot be undone from here.'));
    var lab = el('label', 'mint-field'); lab.appendChild(el('span', 'k', 'recipient address'));
    var input = el('input', 'mono'); input.type = 'text'; input.autocomplete = 'off'; input.spellcheck = false; input.style.width = '100%';
    lab.appendChild(input); body.appendChild(lab);
    var out = el('div'); body.appendChild(out);
    var acts = el('div', 'win-actions'), go = el('button', 'primary', 'Check'); go.type = 'button'; acts.appendChild(go); body.appendChild(acts);
    function check() {
      out.textContent = ''; go.disabled = true;
      api(root + '/nfts/transfer/plan', { collection: it.collection, item: it.item, dest: input.value }).then(function (r) {
        go.disabled = false;
        if (!r.ok) { say(out, r.j.error || 'could not check', 'danger'); return; }
        confirmSheet(r.j, ctx, done);
      });
    }
    go.onclick = check;
    input.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); check(); } });
    input.focus();
  }

  // ---------------------------------------------------------------- 2. the confirm sheet, then sign
  function confirmSheet(p, ctx, done, resume) {
    var body = open((resume ? 'Finish the transfer of NFT ' : 'Confirm: transfer NFT ') + p.collection + '/' + p.item);
    var src = mediaSrc(p.image);
    if (src) { var img = el('img', 'pic'); img.alt = ''; img.src = src; img.style.maxWidth = '160px'; body.appendChild(img); }
    var t = el('table', 'kv'), tb = el('tbody'); t.appendChild(tb);
    row(tb, 'item', (p.label || 'NFT') + ' · ' + p.collection + '/' + p.item);
    if (p.subject && p.subject.uri) row(tb, 'stands for', p.subject.uri, true);
    row(tb, 'from', (p.identity || '') + ' · ' + p.address, true);
    var to = row(tb, 'to', p.dest, true); to.style.overflowWrap = 'anywhere'; to.style.fontWeight = '600';
    if (p.fee) row(tb, 'fee', p.fee.mai + (p.fee.source === 'chain estimate' ? ' (the chain’s estimate)' : ' (an allowance: this chain door cannot ask the chain for its estimate)'));
    if (p.balance) row(tb, 'balance', p.balance.mai);
    body.appendChild(t);
    if (p.not_checked) say(body, 'Not checked before signing: ' + p.not_checked + '. The chain refuses such an item and keeps the fee.', 'faint');
    if (p.affordable === false) say(body, 'The balance does not cover the fee. Top up ' + p.address + ' first.', 'danger');
    say(body, 'Read the whole address above against the one you were sent. Signing sends the NFT to it; only its new owner can send it back.', 'warn');
    var out = el('div'); body.appendChild(out);
    var acts = el('div', 'win-actions');
    var sign = el('button', 'primary', resume ? 'Finish the transfer' : 'Sign and transfer'); sign.type = 'button';
    var cancel = el('button', '', 'Cancel'); cancel.type = 'button'; cancel.onclick = close;
    acts.appendChild(sign); acts.appendChild(cancel);
    acts.appendChild(el('span', 'note', resume ? 'checks the chain first; never sends twice' : 'signs with your key'));
    body.appendChild(acts);
    sign.onclick = function () {
      sign.disabled = true; cancel.disabled = true; out.textContent = '';
      out.appendChild(el('p', 'faint mono', 'signing and waiting for the chain…'));
      // a resumed transfer writes the book it was started in, even if the chosen nfts book changed since
      var book = resume && p.nfts_book ? p.nfts_book.book : ctx.nfts_book.book;
      api(root + '/books/' + enc(book) + '/nfts/transfer',
          { collection: p.collection, item: p.item, dest: p.dest, expect_identity: p.identity }).then(function (r) {
        out.textContent = ''; cancel.disabled = false;
        if (!r.ok) { sign.disabled = false; say(out, r.j.error || 'could not transfer', 'danger'); if (done) done(); return; }
        var res = r.j;
        if (!res.stored) {
          sign.disabled = false;
          say(out, 'The transfer landed, but the nfts book push did not store (' + ((res.push || {}).kind || 'unknown') + '). Finish it again: it pushes the ledger entry and sends nothing twice.', 'danger');
        } else {
          sign.hidden = true; cancel.textContent = 'Done';
          say(out, 'Transferred NFT ' + res.collection + '/' + res.item + ' to ' + res.dest + '.');
          if (res.owner) say(out, 'The chain now names its owner: ' + res.owner, 'mono');
          (res.ledger || []).forEach(function (x) { say(out, 'ledger · ' + x, 'mono'); });
        }
        if (done) done();
      });
    };
  }

  // ---------------------------------------------------------------- an unfinished transfer
  function pending(st, ctx, box, done) {
    var p = st.plan;
    var bar = el('div', 'note warn');
    bar.appendChild(el('span', '', (st.landed ? 'A transfer landed and is not yet in your ledger: NFT ' : 'A transfer is unfinished: NFT ') + p.collection + '/' + p.item + ' to ' + p.dest + '. '));
    var fin = el('button', 'primary', 'Finish…'); fin.type = 'button';
    fin.onclick = function () { confirmSheet(Object.assign({}, p, { image: null }), ctx, done, true); };
    bar.appendChild(fin);
    if (!st.landed && !st.intent) {
      var drop = el('button', '', 'Discard'); drop.type = 'button';
      drop.onclick = function () {
        api(root + '/books/' + enc(p.nfts_book.book) + '/nfts/transfer/discard', {}).then(function (r) {
          if (!r.ok) bar.appendChild(el('span', 'danger', ' ' + (r.j.error || 'could not discard'))); else done();
        });
      };
      bar.appendChild(drop);
    }
    box.appendChild(bar);
  }

  window.rrNftTransfer = { start: start, pending: pending };
})();
