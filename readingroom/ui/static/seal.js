// seal.js — the kuri-seal. Every object in the archive is content-addressed (a blake3 kuri), so
// each one wears an engraved hallmark generated from its own hash: the same bytes, the same seal,
// wherever it appears. Files derive from their kuri; folders (no single kuri) from their path, and
// wear a double ring + a lid. Colour is `currentColor` so CSS decides: verdigris = anchored,
// copper = staged — the seal oxidises when a push lands (see tokens.css).
window.seal = (function () {
  function fnv(s) {
    var h = 0x811c9dc5;
    for (var i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 0x01000193) >>> 0; }
    return h >>> 0;
  }
  // 32 bytes: straight from a kuri's hex when there is one, else a mixed FNV stream over the string
  function bytes(key) {
    var hex = String(key || '').replace(/^blake3:\/\//, '').replace(/[^0-9a-f]/gi, '');
    var out = [];
    if (hex.length >= 16) {
      for (var i = 0; i + 1 < hex.length && out.length < 32; i += 2) out.push(parseInt(hex.substr(i, 2), 16));
      return out;
    }
    var h = fnv(String(key || 'seal'));
    for (var j = 0; j < 32; j++) { h ^= h >>> 13; h = Math.imul(h, 0x5bd1e995) >>> 0; h ^= h >>> 15; out.push(h & 255); }
    return out;
  }
  function svg(key, opts) {
    opts = opts || {};
    var b = bytes(key), size = opts.size || 40, folder = !!opts.folder;
    var c = size / 2, R = c * 0.92, sw = Math.max(0.9, size / 44), p = [];
    function n(v) { return (+v).toFixed(2); }
    // the enclosure
    p.push('<circle cx="' + c + '" cy="' + c + '" r="' + n(R) + '" fill="none" stroke="currentColor" stroke-width="' + n(sw) + '"/>');
    var inner = R - sw * 1.4;
    if (folder) {
      p.push('<circle cx="' + c + '" cy="' + c + '" r="' + n(R - sw * 2.4) + '" fill="none" stroke="currentColor" stroke-width="' + n(sw * 0.7) + '" opacity=".6"/>');
      inner = R - sw * 2.4 - sw * 1.6;
    }
    // radial ticks — count and lengths from the hash
    var ticks = 8 + (b[0] % 9);
    for (var i = 0; i < ticks; i++) {
      var a = (i / ticks) * Math.PI * 2 - Math.PI / 2;
      var len = (1.6 + (b[1 + (i % 28)] % 4) * 0.9) * (size / 44);
      p.push('<line x1="' + n(c + Math.cos(a) * inner) + '" y1="' + n(c + Math.sin(a) * inner) +
             '" x2="' + n(c + Math.cos(a) * (inner - len)) + '" y2="' + n(c + Math.sin(a) * (inner - len)) +
             '" stroke="currentColor" stroke-width="' + n(sw) + '" stroke-linecap="round"/>');
    }
    // an inner ring at a hash radius, the central mark, and the assay dot
    var r1 = R * (0.40 + (b[2] % 32) / 100);
    p.push('<circle cx="' + c + '" cy="' + c + '" r="' + n(r1) + '" fill="none" stroke="currentColor" stroke-width="' + n(sw * 0.8) + '"/>');
    var sides = 3 + (b[3] % 6), rot = (b[4] / 255) * Math.PI * 2, rp = r1 * 0.62, pts = [];
    for (var k = 0; k < sides; k++) {
      var a2 = rot + (k / sides) * Math.PI * 2;
      pts.push(n(c + Math.cos(a2) * rp) + ',' + n(c + Math.sin(a2) * rp));
    }
    p.push('<polygon points="' + pts.join(' ') + '" fill="none" stroke="currentColor" stroke-width="' + n(sw) + '" stroke-linejoin="round"/>');
    var da = (b[5] / 255) * Math.PI * 2;
    p.push('<circle cx="' + n(c + Math.cos(da) * r1) + '" cy="' + n(c + Math.sin(da) * r1) + '" r="' + n(sw * 1.15) + '" fill="currentColor"/>');
    if (folder) {
      p.push('<rect x="' + n(c - size * 0.17) + '" y="' + n(c + R - sw * 3.4) + '" width="' + n(size * 0.34) + '" height="' + n(sw * 1.8) + '" fill="currentColor"/>');
    }
    return '<svg class="seal' + (folder ? ' seal-folder' : '') + '" viewBox="0 0 ' + size + ' ' + size +
           '" width="' + size + '" height="' + size + '" aria-hidden="true" focusable="false">' + p.join('') + '</svg>';
  }
  function el(key, opts) {
    var t = document.createElement('template');
    t.innerHTML = svg(key, opts).trim();
    return t.content.firstChild;
  }
  return { svg: svg, el: el, bytes: bytes };
})();
