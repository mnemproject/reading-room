// chain.js — the spine's live readings from /api/chain: who you are (your seal, address, balance in
// MAI) and where the chain is (name + latest block). Both degrade independently; the identity half
// is the read through the archivist's own free_balance, the block is read off the archive's own node.
// Nothing here links to, or reads from, an outside explorer.
(function () {
  var el = document.getElementById('chain-panel');
  var idEl = document.getElementById('identity-panel');
  if (!el) return;
  function shortAddr(a) { return a.length > 14 ? a.slice(0, 6) + '…' + a.slice(-4) : a; }
  function renderIdentity(id) {
    if (!idEl) return;
    idEl.textContent = '';
    if (!id || !id.available || !id.address) { idEl.hidden = true; return; }
    idEl.hidden = false;
    if (window.seal) idEl.appendChild(window.seal.el(id.address, { size: 18 }));
    var who = document.createElement('span');
    who.textContent = shortAddr(id.address); who.title = id.address;
    idEl.appendChild(who);
    var b = id.balance, bal = document.createElement('span');
    bal.className = 'balance' + (b && b.available ? '' : ' dim');
    bal.textContent = b && b.available ? b.mai : 'balance —';
    if (b && b.error) bal.title = b.error;
    idEl.appendChild(bal);
  }
  function render(d) {
    renderIdentity(d && d.identity);
    el.textContent = '';
    var rpc = d && d.rpc_head;            // the archive's own node
    var block = (rpc && rpc.available && rpc.block != null) ? rpc.block : null;
    var name = (rpc && rpc.chain) || '';
    if (block == null && !name) {
      var off = document.createElement('span'); off.className = 'dim'; off.textContent = 'chain · unavailable';
      if (rpc && rpc.error) off.title = rpc.error; el.appendChild(off); return;
    }
    var lbl = document.createElement('span'); lbl.className = 'dim'; lbl.textContent = (name || 'chain') + ' ·'; el.appendChild(lbl);
    // `via relay`: the node is private to the deployment and the room reaches the chain through its relay,
    // which reports no block height — said as that, never as an outage
    var relay = !!(rpc && rpc.via === 'relay');
    var txt = block != null ? 'block ' + Number(block).toLocaleString() : relay ? 'via relay' : 'connected';
    var sp = document.createElement('span'); sp.textContent = txt; el.appendChild(sp);
    if (relay && rpc.error) sp.title = rpc.error;
    if (rpc && rpc.available && rpc.finalized != null && rpc.finalized !== block) {
      var f = document.createElement('span'); f.className = 'dim'; f.textContent = '· final ' + Number(rpc.finalized).toLocaleString(); el.appendChild(f);
    }
  }
  // WHICH archive the spine speaks for: an archive-scoped page says so (browse/profile/feed/review carry
  // it), the home page says so once one is selected (`window.rrArchive`, re-ticked on `rr-archive`);
  // unscoped is the server's bound-archive guess, which with two joined archives and no MNEM_CHAIN_ID is
  // legitimately "no bound identity" — the reason the bar read "chain · unavailable" beside a live node.
  function archiveOf() {
    var pages = [window.BROWSE, window.PROFILE, window.FEED, window.REVIEW, window.MAILBOX, window.CARD,
                 window.GRAPH];
    for (var i = 0; i < pages.length; i++) if (pages[i] && pages[i].archive) return pages[i].archive;
    return window.rrArchive || null;
  }
  // the switcher (identities.js) speaks for the same archive this panel does
  window.rrPageArchive = archiveOf;
  function tick() {
    var a = archiveOf();
    fetch('/api/chain' + (a ? '?archive=' + encodeURIComponent(a) : '')).then(function (r) { return r.json(); }).then(render)
      .catch(function () { el.textContent = 'chain · unavailable'; });
  }
  // chain.js is loaded in the shell's <head>, BEFORE a page's inline `window.BROWSE = …` — so the first
  // tick must wait for the document, or it asks unscoped and paints "unavailable" beside a live node
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', tick); else tick();
  setInterval(tick, 30000);
  window.addEventListener('rr-archive', tick);
})();
