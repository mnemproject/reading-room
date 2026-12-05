// The presentation player (docs/presentations-plan.md). It runs on the ROOM's origin and frames the deck from the
// deck's OWN host (sandboxed, no network). The two talk only by postMessage, each checking the other's origin:
//
//   deck → room  {mnem:"deck", v:1, at:3, of:12}      the slide it is on (on load and every change)
//   room → deck  {mnem:"deck", v:1, go:5} | {step:±1} | {hello:true}
//   deck → room  {mnem:"deck", v:1, open:"metarium://…"}   a link on a slide (only metarium:// or a .local permalink)
//   deck → room  {mnem:"deck", v:1, key:"f"|"p"|"g"|"b"}    the player's own shortcuts, pressed while the deck has focus
//
// A deck that speaks none of it still plays: its own keys and clicks work inside the frame.
// The presenter window (?view=presenter) is another room page; the two room windows keep in step over a
// BroadcastChannel the deck is never part of. Every string from the record goes in as TEXT.
(function () {
  'use strict';
  var P = window.PRESENT, info = P.info, deck = info.deck, slides = deck.slides || [];
  var ORIGIN = info.deck_origin;
  var bc = ('BroadcastChannel' in window) ? new BroadcastChannel('mnem-present-' + info.label) : null;
  var state = { at: 0, of: slides.length || 0, speaks: false };
  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) { var n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; }

  // A link a slide may open: a chain coordinate (hex genesis, channel number, path) or a permalink on a `.local`
  // name THIS room answers. No `.`/`..` segment or %2e spelling anywhere, so a link can never climb out of the
  // resolver into another room page when the browser normalises it; the URL is rebuilt segment by segment.
  var SEG = '(?!\\.{1,2}(?:[/?#]|$))(?![^/?#]*%2[eE])[^\\s/?#]+';
  var METARIUM = new RegExp('^metarium://(0x[0-9a-fA-F]{1,128})/(\\d{1,10})((?:/' + SEG + ')*/?)(\\?[^\\s#]*)?(#\\S*)?$');
  var PERMALINK = new RegExp('^https?://([a-z][a-z0-9-]{0,62}\\.local)(:\\d{1,5})?((?:/' + SEG + ')*/?)(\\?[^\\s#]*)?$');
  var LOCAL = {}; (info.local_hosts || []).forEach(function (h) { LOCAL[String(h).toLowerCase()] = true; });
  function linkOk(u) {
    if (typeof u !== 'string' || u.length > 2048) return false;
    if (METARIUM.test(u)) return true;
    var m = PERMALINK.exec(u); return !!(m && LOCAL[m[1]]);
  }
  function enc(path) { return path.split('/').map(function (p) { return encodeURIComponent(decodeURIComponentSafe(p)); }).join('/'); }
  function decodeURIComponentSafe(p) { try { return decodeURIComponent(p); } catch (x) { return p; } }
  // a metarium:// link opens in THIS room's resolver; a permalink opens as itself. Either in a window of its own,
  // so the deck stays where it was.
  function openLink(uri) {
    if (!linkOk(uri)) { note('ignored a link that is not a metarium:// address or a .local name this room answers'); return; }
    var m = METARIUM.exec(uri), url;
    if (m) {
      var l = /[?&]l=([^&#]*)/.exec(m[4] || '');
      url = '/metarium/' + m[1] + '/' + m[2] + enc(m[3] || '/') + (l ? '?l=' + encodeURIComponent(decodeURIComponentSafe(l[1])) : '') +
        (m[5] && /^#[A-Za-z0-9_-]+$/.test(m[5]) ? m[5] : '');
    } else url = uri;
    window.open(url, 'mnem-present-link', 'popup,width=960,height=760,noopener,noreferrer');
  }
  // a slide's graph[] edges (the record's typed links to the research behind it) as chips: the label, the kind of
  // record (video, bookmark…) and why the slide stands on it in the tooltip
  function linkChips(box, edges) {
    box.textContent = '';
    (edges || []).forEach(function (g) {
      if (!linkOk(g.yobj)) return;
      var a = el('a', 'pr-chip', g.label || g.yobj); a.href = '#';
      a.title = [g.predicate, g.ytype_label || g.ytype, g.note, g.yobj].filter(Boolean).join(' · ');
      var kind = (g.ytype_label || (g.ytype || '').replace(/^\/ytypes\/|\/$/g, '')).toLowerCase();
      if (kind) a.dataset.kind = kind;
      a.addEventListener('click', function (ev) { ev.preventDefault(); openLink(g.yobj); });
      box.appendChild(a);
    });
  }
  var noteTimer = null;
  function note(t) { var n = $('pr-note'); if (!n) return; n.textContent = t || ''; clearTimeout(noteTimer); if (t) noteTimer = setTimeout(function () { n.textContent = ''; }, 6000); }
  function slide(n) { return slides[n - 1] || null; }
  function count() {
    var c = $('pr-count'); if (!c) return;
    c.textContent = state.at ? state.at + (state.of ? ' / ' + state.of : '') : (state.of ? '– / ' + state.of : '–');
  }

  // ------------------------------------------------------------------ the presenter's window
  if (P.view === 'presenter') {
    var opened = Date.now();
    function send(m) { if (bc) bc.postMessage(m); }
    function paint() {
      count();
      var s = slide(state.at), nx = slide(state.at + 1);
      $('pp-now-title').textContent = s ? (s.title || 'slide ' + s.n) : (state.at ? 'slide ' + state.at : 'waiting for the player…');
      var notes = $('pp-notes'); notes.textContent = '';
      (s && s.notes ? s.notes : (state.at ? '(no notes for this slide)' : '')).split(/\n{2,}/).forEach(function (para) { if (para) notes.appendChild(el('p', '', para)); });
      linkChips($('pp-links'), s ? s.graph : []);
      $('pp-next').textContent = nx ? (nx.title || 'slide ' + nx.n) : (state.at && state.of && state.at >= state.of ? 'the end' : '–');
    }
    function tick() {
      var d = new Date(); $('pp-clock').textContent = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
      var s = Math.floor((Date.now() - opened) / 1000), m = Math.floor(s / 60);
      $('pp-elapsed').textContent = (m >= 60 ? Math.floor(m / 60) + ':' + ('0' + (m % 60)).slice(-2) : m) + ':' + ('0' + (s % 60)).slice(-2);
    }
    if (!bc) $('pp-hint').textContent = 'This browser cannot keep two windows in step (no BroadcastChannel).';
    if (bc) bc.onmessage = function (ev) {
      var m = ev.data || {};
      if (m.type === 'state' && typeof m.at === 'number') { state.at = m.at; state.of = m.of || state.of; paint(); }
    };
    $('pr-prev').onclick = function () { send({ type: 'step', d: -1 }); };
    $('pr-next').onclick = function () { send({ type: 'step', d: 1 }); };
    $('pr-reset').onclick = function () { opened = Date.now(); tick(); };
    document.addEventListener('keydown', function (ev) {
      if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
      var k = ev.key;
      if (k === 'ArrowRight' || k === 'ArrowDown' || k === 'PageDown' || k === ' ') { ev.preventDefault(); send({ type: 'step', d: 1 }); }
      else if (k === 'ArrowLeft' || k === 'ArrowUp' || k === 'PageUp') { ev.preventDefault(); send({ type: 'step', d: -1 }); }
    });
    paint(); tick(); setInterval(tick, 1000);
    send({ type: 'hello' });
    return;
  }

  // ------------------------------------------------------------------ the player
  var frame = $('pr-frame'), stage = $('pr-stage');
  function toDeck(m) {
    m.mnem = 'deck'; m.v = 1;
    try { frame.contentWindow.postMessage(m, ORIGIN); } catch (x) {}
  }
  function broadcast() { if (bc) bc.postMessage({ type: 'state', at: state.at, of: state.of }); }
  function paint() {
    count();
    var s = slide(state.at);
    linkChips($('pr-links'), s ? s.graph : []);
    var items = $('pr-slides').children;
    for (var i = 0; i < items.length; i++) items[i].classList.toggle('on', i + 1 === state.at);
    broadcast();
  }
  function step(d) {
    if (state.speaks) toDeck({ step: d });
    else { frame.focus(); note('this deck takes its keys itself: click the slide, then use the arrow keys'); }
  }
  function goTo(n) {
    if (state.speaks) toDeck({ go: n });
    else note('this deck does not tell the room its slides, so the list cannot move it');
  }

  // the slide list, from the record
  var ol = $('pr-slides');
  slides.forEach(function (s) {
    var li = el('li'), b = el('button', '', s.title || 'slide ' + s.n); b.type = 'button';
    b.addEventListener('click', function () { goTo(s.n); });
    li.appendChild(b); ol.appendChild(li);
  });
  if (!slides.length) ol.appendChild(el('li', 'faint', 'The record lists no slides.'));

  function toggleRail() { var r = $('pr-rail'); r.hidden = !r.hidden; }
  function toggleBlank() { var b = $('pr-blank'); b.hidden = !b.hidden; }
  function fullscreen() {
    if (document.fullscreenElement) { document.exitFullscreen(); return; }
    (stage.requestFullscreen ? stage.requestFullscreen() : Promise.reject(new Error('no fullscreen')))
      .then(function () { frame.focus(); }, function () { note('this browser would not go full screen'); });
  }
  var presenter = null;
  function openPresenter() {
    // a named window: pressing P again brings the same one forward rather than opening a second
    presenter = window.open(location.pathname + '?view=presenter', 'mnem-presenter-' + info.label, 'popup,width=1000,height=640');
    if (!presenter) note('the browser blocked the presenter window: allow pop-ups for this page');
    setTimeout(broadcast, 600);
  }
  function shortcut(k) {
    if (k === 'f') fullscreen(); else if (k === 'p') openPresenter(); else if (k === 'g') toggleRail(); else if (k === 'b') toggleBlank();
  }

  window.addEventListener('message', function (ev) {
    // ONLY the deck we framed: its origin AND its window. Anything else is dropped unread.
    if (ev.origin !== ORIGIN || ev.source !== frame.contentWindow) return;
    var m = ev.data;
    if (!m || typeof m !== 'object' || m.mnem !== 'deck' || m.v !== 1) return;
    if (typeof m.at === 'number' && isFinite(m.at) && m.at >= 1) {
      state.speaks = true; state.at = Math.floor(m.at);
      if (typeof m.of === 'number' && isFinite(m.of) && m.of >= 1) state.of = Math.floor(m.of);
      paint();
    } else if (typeof m.open === 'string') {
      openLink(m.open);
    } else if (typeof m.key === 'string' && /^[fpgb]$/.test(m.key)) {
      shortcut(m.key);
    }
  });
  if (bc) bc.onmessage = function (ev) {
    var m = ev.data || {};
    if (m.type === 'step' && (m.d === 1 || m.d === -1)) step(m.d);
    else if (m.type === 'go' && typeof m.n === 'number') goTo(m.n);
    else if (m.type === 'hello') broadcast();
  };
  // A deck that NAVIGATES its frame (to another page of its folder, or to the internet: CSP cannot stop a frame
  // navigating itself) is dropped: the first load is the deck, any later one is a page the person did not choose
  // to see under the room's chrome (review findings 1 and 2).
  var loads = 0;
  function dropDeck() {
    var notice = el('div', 'pr-gone');
    notice.appendChild(el('p', '', 'The deck tried to leave its page, so the room stopped showing it.'));
    var again = el('button', '', 'Play it again'); again.type = 'button';
    again.addEventListener('click', function () { location.reload(); });
    notice.appendChild(again);
    frame.replaceWith(notice);
    if (document.fullscreenElement) document.exitFullscreen();
  }
  frame.addEventListener('load', function () {
    if (++loads > 1) { dropDeck(); return; }
    state.speaks = false;
    toDeck({ hello: true });
    frame.focus();
    setTimeout(function () { if (!state.speaks) note('playing · this deck keeps its own slide count (click it, then use the arrow keys)'); }, 1500);
  });
  document.addEventListener('keydown', function (ev) {
    if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
    if (ev.target && /^(INPUT|TEXTAREA|SELECT)$/.test(ev.target.tagName)) return;
    var k = ev.key;
    if (k === 'ArrowRight' || k === 'ArrowDown' || k === 'PageDown' || k === ' ') { ev.preventDefault(); step(1); }
    else if (k === 'ArrowLeft' || k === 'ArrowUp' || k === 'PageUp') { ev.preventDefault(); step(-1); }
    else if (k === 'Home') { ev.preventDefault(); goTo(1); }
    else if (k === 'End' && state.of) { ev.preventDefault(); goTo(state.of); }
    else if (/^[fpgbFPGB]$/.test(k)) { ev.preventDefault(); shortcut(k.toLowerCase()); }
  });
  $('pr-prev').onclick = function () { step(-1); };
  $('pr-next').onclick = function () { step(1); };
  $('pr-rail-btn').onclick = toggleRail;
  $('pr-presenter').onclick = openPresenter;
  $('pr-full').onclick = fullscreen;
  $('pr-blank').onclick = toggleBlank;
  document.addEventListener('fullscreenchange', function () { document.body.classList.toggle('is-full', !!document.fullscreenElement); });
  if (slides.length && !deck.slides.some(function (s) { return s.notes; })) $('pr-presenter').title += ' · the record has no notes';
  paint();
})();
