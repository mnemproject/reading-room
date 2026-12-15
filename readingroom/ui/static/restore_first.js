// Restore-first join: the small pure parts, shared by the page (window.rrRestoreFirst) and the tests (node: module.exports).
//
// A restore needs no invite: the seat already exists. So a restore sends ONLY `scheme://host[:port]` + an optional safe
// prefix + `/join/<archive>`: the query, the fragment, `;` parameters and userinfo never leave the page, and neither does
// anything unusual in the path (a `%`, `=`, `&`, or anything after the archive name), which is where a token ends up when a
// mail or chat app encodes the `?` or a keyboard types a full-width one.
//
// Anything else is REFUSED here (`refused`), and nothing is sent: the room's own refusal of a bad link could repeat it.
(function (root) {
  'use strict';
  var SLUG = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/;       // the room's own archive-name rule
  var PREFIX = /^[A-Za-z0-9._~-]{1,64}$/;

  function refuse() { return { link: '', hadInvite: false, refused: true }; }

  // `stripInvite('https://h/join/a?invite=T&x=1#f')` -> { link: 'https://h/join/a', hadInvite: true }
  // `stripInvite('h/join/a')` -> { link: 'https://h/join/a', hadInvite: false }
  // `stripInvite('https://h/join/a%3Finvite%3DT')` -> { link: '', hadInvite: false, refused: true }
  function stripInvite(raw) {
    var text = String(raw == null ? '' : raw).trim();
    if (!text) return { link: '', hadInvite: false };
    var u;
    try { u = new URL(/^[A-Za-z][A-Za-z0-9+.-]*:[\\/]/.test(text) ? text : 'https://' + text); } catch (e) { return refuse(); }
    if ((u.protocol !== 'https:' && u.protocol !== 'http:') || u.username || u.password || !u.hostname || /\.$/.test(u.hostname)) return refuse();
    var had = !!u.search || /(invite|token)/i.test(u.hash);
    var path = u.pathname;
    if (/[%=&;]/.test(path)) return refuse();
    var segs = path.split('/').filter(Boolean);
    var i = segs.lastIndexOf('join');
    var prefix = i < 0 ? segs : segs.slice(0, i);
    if (!prefix.every(function (p) { return PREFIX.test(p); })) return refuse();
    var tail = '';
    if (i >= 0) {
      if (segs.length > i + 2) return refuse();                       // nothing after the archive name
      if (segs.length === i + 2) {
        if (!SLUG.test(segs[i + 1])) return refuse();
        tail = '/join/' + segs[i + 1];
      } else tail = '/join';
    }
    var link = u.origin + (prefix.length ? '/' + prefix.join('/') : '') + tail;
    return { link: link, hadInvite: had };
  }

  var api = { stripInvite: stripInvite };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.rrRestoreFirst = api;
})(typeof window !== 'undefined' ? window : this);
