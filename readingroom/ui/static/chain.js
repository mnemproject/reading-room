// chain.js — the spine's live readings from /api/chain: who you are (your seal, address, balance in
// MAI) and where the chain is (name + latest block). Both degrade independently; the identity half
// is the read through the archivist's own free_balance, the block is read off the archive's own node.
// Nothing here links to, or reads from, an outside explorer.
//
// No timer asks. A page that opens shows what the room last read, and says when; pressing it reads now, and so does something
// that was just paid for. Only while the chain is waking up does it look again by itself: every 30 seconds, 20 times at most.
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
  // the archive lets its chain node sleep while nobody uses it; the room looks at that without waking it
  function sleeps(phase) {
    if (phase === 'waking') return 'waking up';
    if (phase === 'paused') return 'paused by its owner';
    if (phase === 'failed') return 'asleep, its last start did not work';
    return 'asleep, wakes when you save';
  }
  var last = null;
  function words(at) {
    var m = Math.floor((Date.now() / 1000 - at) / 60);
    return m < 60 ? m + ' min ago' : m < 1440 ? Math.floor(m / 60) + ' h ago' : 'over a day ago';
  }
  // how old it is, once it is old enough to matter
  function age() {
    var was = el.querySelector('.age'), at = last && last.read_at, old = at && Date.now() / 1000 - at >= 300;
    if (was) was.remove();
    var when = !at ? '' : 'Read ' + (old ? words(at) : 'just now') + '. Press to read it again.';
    [el, idEl].forEach(function (x) { if (x) x.title = when; });
    if (!old) return;
    var s = document.createElement('span'); s.className = 'dim age'; s.textContent = '· ' + words(at); el.appendChild(s);
  }
  function render(d) {
    last = d;
    draw(d); age();
  }
  function draw(d) {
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
    var txt = block != null ? 'block ' + Number(block).toLocaleString() : relay ? (rpc.asleep ? sleeps(rpc.phase) : 'via relay') : 'connected';
    var sp = document.createElement('span'); sp.textContent = txt; el.appendChild(sp);
    if (relay && (rpc.asleep ? rpc.words : rpc.error)) sp.title = rpc.asleep ? rpc.words : rpc.error;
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
  var again = null, looks = 0, asked = 0, reading = false;
  function busy(on) { reading = on; [el, idEl].forEach(function (x) { if (x) x.setAttribute('aria-busy', String(on)); }); }
  function tick(how) {
    var a = archiveOf();
    if (window.FRONT && !a) { el.hidden = true; return; }      // `/` on its way to an archive, or a room that has none
    var mine = ++asked;
    if (again) { clearTimeout(again); again = null; }
    busy(true);
    fetch('/api/chain?' + how + '=1' + (window.FRONT ? '&quiet=1' : '') + (a ? '&archive=' + encodeURIComponent(a) : '')).then(function (r) { return r.json(); }).then(function (d) {
      if (mine !== asked) return;               // asked again since
      busy(false);
      render(d);
      if (!(d.rpc_head && d.rpc_head.phase === 'waking')) looks = 0;
      else if (looks < 20) again = setTimeout(wakes, 30000);
    }).catch(function () { if (mine === asked) { busy(false); last = null; el.textContent = 'chain · unavailable'; } });
  }
  function wakes() {
    if (document.hidden) { again = setTimeout(wakes, 30000); return; }      // seen again, it goes on: a hidden page asks nothing
    looks++; tick('now');
  }
  function kept() { tick(window.REVIEW ? 'look' : 'kept'); }     // about to pay: the balance is read
  function paid() { looks = 0; tick('now'); }
  function press() { if (!reading) paid(); }
  // chain.js is loaded in the shell's <head>, BEFORE a page's inline `window.BROWSE = …` — so the first
  // tick must wait for the document, or it asks unscoped and paints "unavailable" beside a live node
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', kept); else kept();
  setInterval(function () { if (last) age(); }, 30000);          // the words only
  window.addEventListener('rr-archive', kept);
  window.addEventListener('rr-landed', paid);
  [el, idEl].forEach(function (x) { if (x) x.addEventListener('click', press); });
})();
