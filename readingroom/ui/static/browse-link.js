// browse-link.js — the archive browser's deep link (R3): /browse#archive=<a>&book=<b>&path=</p/x.yobj>[&mint=1].
// The fragment never reaches the server: this page reads it, asks the room for the record (a read this identity
// can make only with the book's key), and goes to /browse/<a>/<b> at that record — with the Mint sheet open for
// mint=1 — or says plainly why it cannot. Values from the link go into the page as TEXT only.
(function () {
  var out = document.getElementById('bl-out'), enc = encodeURIComponent;
  function refuse(text) {
    out.textContent = '';
    var p = document.createElement('p'); p.className = 'note danger'; p.textContent = text; out.appendChild(p);
  }
  var q;
  try { q = new URLSearchParams((location.hash || '').replace(/^#/, '')); } catch (e) { q = new URLSearchParams(''); }
  var A = q.get('archive') || '', B = q.get('book') || '', P = q.get('path') || '', mint = q.get('mint') === '1';
  if (!A || !B || !P) return refuse('This link does not name an archive, a book and a record (#archive=…&book=…&path=…).');
  // an archive name and a book id are plain names: nothing else is echoed or followed
  var NAME = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
  if (!NAME.test(A) || !NAME.test(B) || /\.\./.test(A) || /\.\./.test(B) || P.length > 1024)
    return refuse('This link is not a Reading Room record link: its archive or book is not a plain name.');
  if (P.charAt(0) !== '/' || /(^|\/)\.\.?(\/|$)/.test(P) || /[\u0000-\u001f\u007f]/.test(P))
    return refuse('The record path in this link (' + P + ') is not a clean book path.');
  if (mint && !/\.yobj$/.test(P)) return refuse('Only a record (a .yobj) can be minted; this link names ' + P + '.');
  fetch('/api/archives/' + enc(A) + '/books/' + enc(B) + '/record?path=' + enc(P)).then(function (r) {
    return r.text().then(function (t) { var j; try { j = JSON.parse(t); } catch (e) { j = {}; } return { ok: r.ok, status: r.status, j: j }; });
  }).then(function (r) {
    if (!r.ok) {
      // 409: the room answered about the record (not anchored there, no key, not a record); anything else is the room
      // or the chain door failing, said as that and not as a judgement on the record
      if (r.status === 409) return refuse('This identity cannot open ' + P + ' in book ' + B + ' of ' + A + (r.j && r.j.error ? ': ' + r.j.error : '.') +
                                          ' (A record that is only staged, not yet pushed, cannot be opened or minted from a link.)');
      return refuse('The room could not open ' + P + ' right now (HTTP ' + r.status + ')' + (r.j && r.j.error ? ': ' + r.j.error : '') + '. Try the link again.');
    }
    var folder = P.slice(0, P.lastIndexOf('/') + 1) || '/';
    location.replace('/browse/' + enc(A) + '/' + enc(B) + '?folder=' + enc(folder) + '&select=' + enc(P) + (mint ? '&mint=1' : ''));
  }).catch(function (e) { refuse('The room could not be asked: ' + (e && e.message || e)); });
})();
