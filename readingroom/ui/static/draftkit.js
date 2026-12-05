// Shared by the drafts pages: fetch helpers and a DOM builder that only ever sets text (so every server string
// is escaped by construction).
(function () {
  function settle(r) {
    return r.json().catch(function () { return {}; }).then(function (j) { return { ok: r.ok, status: r.status, j: j || {} }; });
  }
  function getJ(url) { return fetch(url).then(settle); }
  function post(url, data) {
    var fd = new FormData();
    Object.keys(data || {}).forEach(function (k) { fd.append(k, data[k]); });
    return fetch(url, { method: 'POST', body: fd }).then(settle);
  }
  // el('a', {href: '/x', className: 'c'}, ['text', childNode]); attrs starting with "on" become listeners
  function el(tag, attrs, kids) {
    var n = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      var v = attrs[k];
      if (v === null || v === undefined || v === false) return;
      if (k.slice(0, 2) === 'on') n.addEventListener(k.slice(2), v);
      else if (k === 'className' || k === 'textContent' || k === 'value' || k === 'checked' || k === 'disabled' || k === 'hidden') n[k] = v;
      else n.setAttribute(k, v === true ? '' : v);
    });
    (kids || []).forEach(function (c) {
      if (c === null || c === undefined || c === false) return;
      n.appendChild(typeof c === 'string' || typeof c === 'number' ? document.createTextNode(String(c)) : c);
    });
    return n;
  }
  function clear(n) { while (n.firstChild) n.removeChild(n.firstChild); return n; }
  function say(n, text, bad) { n.textContent = text || ''; n.style.color = bad ? 'var(--danger)' : ''; }
  function err(r) { return (r.j && (r.j.error || r.j.detail)) || ('refused (HTTP ' + r.status + ')'); }
  function origin(o) {
    var where = o.kind === 'folder' ? o.path : o.kind === 'channel' ? o.uri : 'Apple Photos';
    return o.kind + ' · ' + where + (o.mount ? ' → /' + o.mount : '');
  }
  window.DR = { getJ: getJ, post: post, el: el, clear: clear, say: say, err: err, origin: origin };
})();
