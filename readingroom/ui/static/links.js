// Chain values as text: a kuri, an address, a channel, a block, a tx. Each is shown in mono, shortened
// where it is long, with the whole value in its tooltip — never a link to an outside explorer. The room
// keeps no connection to one (2026-12-03): what a value means is read from the archive itself, through
// the room's own views and its metarium:// resolver.
window.chainText = (function () {
  var HASH = /blake3:\/\/([0-9a-f]{64})/gi;
  function span(text, title) {
    var el = document.createElement('span');
    el.className = 'hash mono';
    el.appendChild(document.createTextNode(text));
    if (title) el.title = title;
    return el;
  }
  function short(v, n, keep) { return v.length > n ? v.slice(0, keep) + '…' : v; }
  var api = {
    kuri: function (k, ch, full) { k = String(k); return span(full ? k : short(k, 24, 21), k); },
    channel: function (ch, text) { return span(text || ('#' + ch), 'channel ' + ch); },
    address: function (ss58, full) { ss58 = String(ss58); return span(full ? ss58 : short(ss58, 12, 9), ss58); },
    block: function (n) { return span('block ' + n, 'block ' + n); },
    tx: function (h) { h = String(h); return span(short(h, 12, 12), h); },
    // pretty JSON with every blake3 hash marked as a kuri — for record / commit / status views
    jsonNode: function (obj, cls) {
      var pre = document.createElement('pre'); pre.className = (cls || 'json') + ' mono';
      var text = typeof obj === 'string' ? obj : JSON.stringify(obj, null, 2), last = 0, m;
      HASH.lastIndex = 0;
      while ((m = HASH.exec(text)) !== null) {
        pre.appendChild(document.createTextNode(text.slice(last, m.index)));
        pre.appendChild(api.kuri(m[0], undefined, true));
        last = m.index + m[0].length;
      }
      pre.appendChild(document.createTextNode(text.slice(last)));
      return pre;
    }
  };
  return api;
})();
