// The media players (readingroom/media_lists.py; mnembyte-hosting-design §11b). ONE page, four small players, and
// each opens only its own list kind: the server refuses any other record before this script runs, so a list always
// opens in a player that can play all of it.
//
//   audio    an audio_playlist: one <audio>, the list beside it, next on end
//   video    a video_playlist: one <video>, the list beside it, next on end
//   gif      a gif_playlist: one after another (a timer per GIF) or a wall of all of them
//   gallery  an image_gallery: a grid, and one picture large with ← → to step
//
// Bytes come from the room's own /media route by content address, with the item's mime type as the hint (the same
// route and form the browse view's <audio>/<video> use). Every string goes in as TEXT.
(function () {
  'use strict';
  var M = window.MEDIA, info = M.info, items = info.items || [];
  var player = document.body.getAttribute('data-player');
  // a share link (share_links.py) plays through its own route, which serves only this link's files
  var SHARE = M.share || null;
  var MEDIA_URL = SHARE ? SHARE.media_url : '/media/' + encodeURIComponent(M.archive) + '/' + encodeURIComponent(M.book);
  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) { var n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; }
  function urlOf(f) {
    if (!f) return '';
    var q = f.kuri ? 'kuri=' + encodeURIComponent(f.kuri) + '&path=' + encodeURIComponent(f.name || '')
                   : 'path=' + encodeURIComponent(f.path || '');
    if (SHARE) q = 'k=' + encodeURIComponent(SHARE.k) + '&' + q;
    return MEDIA_URL + '?' + q + (f.mime_type ? '&type_hint=' + encodeURIComponent(f.mime_type) : '');
  }
  function fileOf(it) { return (it.files || [])[0] || null; }
  function note(t) { $('mp-note').textContent = t || ''; }
  function fmt(s) { if (s == null || isNaN(s)) return ''; s = Math.floor(s); return Math.floor(s / 60) + ':' + ('0' + (s % 60)).slice(-2); }

  var stage = $('mp-stage'), list = $('mp-list'), loop = $('mp-loop');
  var at = -1, rows = [], node = null, timer = null;
  var layout = (info.view && info.view.layout) || (player === 'gif' ? 'sequence' : player === 'gallery' ? 'grid' : 'list');

  // the rail: every item in order; an item that cannot play says why and is skipped
  items.forEach(function (it, i) {
    var li = el('li', it.error ? 'mp-bad' : null);
    var b = el('button', 'mp-row'); b.type = 'button';
    b.appendChild(el('span', 'mp-t', it.title || it.path));
    var sub = it.error ? it.error : [it.creator, fmt(it.duration)].filter(Boolean).join(' · ');
    if (sub) b.appendChild(el('span', 'mp-s faint', sub));
    b.disabled = !!it.error;
    b.addEventListener('click', function () { show(i, true); });
    li.appendChild(b); list.appendChild(li); rows.push(li);
  });
  if (!items.length) note('This list has no items yet.');

  function playable(i) { return items[i] && !items[i].error && fileOf(items[i]); }
  function step(from, dir) {
    for (var k = 1; k <= items.length; k++) {
      var j = from + dir * k;
      if (j >= items.length || j < 0) { if (!loop.checked) return -1; j = (j + items.length * 2) % items.length; }
      if (playable(j)) return j;
    }
    return -1;
  }
  function mark(i) { rows.forEach(function (r, k) { r.classList.toggle('mp-on', k === i); }); }

  // ---------------------------------------------------------------- audio, video: one element, the list plays through
  function mediaShow(i, start) {
    var it = items[i], f = fileOf(it);
    if (!node) {
      node = el(player === 'audio' ? 'audio' : 'video', 'mp-' + player);
      node.controls = true; node.preload = 'metadata';
      if (player === 'video') node.playsInline = true;
      node.addEventListener('ended', function () { var j = step(at, 1); if (j >= 0) show(j, true); });
      node.addEventListener('error', function () { note('This item could not be played: ' + (items[at].title || '')); });
      if (player === 'audio') stage.appendChild(el('div', 'mp-cover'));
      stage.appendChild(node);
    }
    if (player === 'audio') {
      var cv = stage.querySelector('.mp-cover'); cv.textContent = '';
      if (it.cover && (it.cover.kuri || it.cover.path)) {
        var img = el('img'); img.alt = ''; img.src = urlOf({ kuri: it.cover.kuri, path: it.cover.path, mime_type: it.cover.mime_type, name: 'cover' });
        cv.appendChild(img);
      } else cv.appendChild(el('div', 'mp-cover-none', '♪'));
    }
    node.src = urlOf(f);
    if (start) { var p = node.play(); if (p && p.catch) p.catch(function () {}); }
  }

  // ---------------------------------------------------------------- gif: one after another, or a wall
  function gifShow(i) {
    clearTimeout(timer);
    stage.textContent = '';
    if (layout === 'wall') { stage.className = 'mp-stage mp-wall'; wall(); return; }
    stage.className = 'mp-stage';
    var img = el('img', 'mp-gif'); img.alt = items[i].title || ''; img.src = urlOf(fileOf(items[i]));
    stage.appendChild(img);
    var secs = Number(($('mp-secs') || {}).value || 5);
    timer = setTimeout(function () { var j = step(at, 1); if (j >= 0) show(j, false); }, secs * 1000);
  }
  function wall() {
    items.forEach(function (it, i) {
      if (!playable(i)) return;
      var img = el('img', 'mp-tile'); img.alt = it.title || ''; img.loading = 'lazy'; img.src = urlOf(fileOf(it));
      img.title = it.title || '';
      img.addEventListener('click', function () { layout = 'sequence'; paintLayout(); show(i, false); });
      stage.appendChild(img);
    });
  }
  function paintLayout() {
    document.querySelectorAll('[data-layout]').forEach(function (b) { b.classList.toggle('pr-primary', b.getAttribute('data-layout') === layout); });
  }
  document.querySelectorAll('[data-layout]').forEach(function (b) {
    b.addEventListener('click', function () { layout = b.getAttribute('data-layout'); paintLayout(); show(at < 0 ? step(-1, 1) : at, false); });
  });

  // ---------------------------------------------------------------- gallery: a grid, one large on a click
  function galleryShow(i, large) {
    stage.textContent = '';
    if (!large) {
      stage.className = 'mp-stage mp-grid';
      items.forEach(function (it, k) {
        if (!playable(k)) return;
        var img = el('img', 'mp-tile'); img.alt = it.title || ''; img.loading = 'lazy'; img.src = urlOf(fileOf(it)); img.title = it.title || '';
        img.addEventListener('click', function () { show(k, true); });
        stage.appendChild(img);
      });
      return;
    }
    stage.className = 'mp-stage mp-one';
    var fig = el('figure', 'mp-fig');
    var big = el('img', 'mp-big'); big.alt = items[i].title || ''; big.src = urlOf(fileOf(items[i]));
    big.title = 'back to the grid';
    big.addEventListener('click', function () { at = -1; mark(-1); galleryShow(0, false); $('mp-now').textContent = ''; });
    fig.appendChild(big); fig.appendChild(el('figcaption', 'faint', items[i].title || ''));
    stage.appendChild(fig);
  }

  // ---------------------------------------------------------------- one step for all four
  function show(i, user) {
    if (i < 0 || !playable(i)) return;
    at = i; mark(i); note('');
    $('mp-now').textContent = (i + 1) + ' / ' + items.length + ' · ' + (items[i].title || '');
    if (player === 'audio' || player === 'video') mediaShow(i, user);
    else if (player === 'gif') gifShow(i);
    else if (player === 'gallery') galleryShow(i, true);
  }
  $('mp-next').addEventListener('click', function () { var j = step(at, 1); if (j >= 0) show(j, true); });
  $('mp-prev').addEventListener('click', function () { var j = step(at < 0 ? 0 : at, -1); if (j >= 0) show(j, true); });
  document.addEventListener('keydown', function (ev) {
    if (ev.target && /^(INPUT|SELECT|TEXTAREA)$/.test(ev.target.tagName)) return;
    if (ev.key === 'ArrowRight') { $('mp-next').click(); ev.preventDefault(); }
    else if (ev.key === 'ArrowLeft') { $('mp-prev').click(); ev.preventDefault(); }
  });

  var first = step(-1, 1);
  if (player === 'gallery' && layout === 'grid') galleryShow(0, false);
  else if (player === 'gif') { paintLayout(); if (first >= 0) show(first, false); }
  else if (first >= 0) show(first, false);

  // SAVE TO MY MNEMBYTE: pick one of your own books; the room checks each item's license and STAGES the copies
  if (SHARE && SHARE.save && $('mp-save-open')) {
    $('mp-save-open').addEventListener('click', function () {
      fetch('/api/share/destinations').then(function (r) { return r.json(); }).then(function (d) {
        var sel = $('mp-save-dest'); sel.textContent = '';
        (d.destinations || []).forEach(function (x) {
          var o = el('option', null, x.archive + ' · ' + x.label); o.value = x.archive + '\n' + x.book; sel.appendChild(o);
        });
        $('mp-save-form').hidden = false;
      });
    });
    $('mp-save-go').addEventListener('click', function () {
      var v = ($('mp-save-dest').value || '').split('\n'); if (v.length < 2) return;
      var body = new FormData();
      body.append('archive_from', M.archive); body.append('book_from', M.book);
      body.append('link_id', SHARE.link_id); body.append('k', SHARE.k);
      var out = $('mp-save-out'); out.textContent = '';
      var bookUrl = '/api/archives/' + encodeURIComponent(v[0]) + '/books/' + encodeURIComponent(v[1]);
      // THE TARGET CARD: the person sees where the copies go and says yes; the write carries its fingerprint
      fetch(bookUrl + '/target-card?action=save').then(function (r) { return r.json(); }).then(function (card) {
        if (card.error || !card.fingerprint) { out.appendChild(el('li', 'mp-bad', card.error || 'no target card')); return null; }
        if (!window.confirm((card.markdown || '').replace(/[*`]/g, '') + '\n\nSave here?')) return null;
        return fetch(bookUrl + '/save-shared', {method: 'POST', body: body, headers: {'X-Mnem-Target': card.fingerprint}})
          .then(function (r) { return r.json(); });
      }).then(function (d) {
        if (!d) return;
        if (d.error) { out.appendChild(el('li', 'mp-bad', d.error)); return; }
        (d.saved || []).forEach(function (s) { out.appendChild(el('li', null, 'saved (staged): ' + (s.title || s.from) + ' — ' + s.reason)); });
        (d.refused || []).forEach(function (s) { out.appendChild(el('li', 'mp-bad', 'not saved: ' + (s.title || s.path) + ' — ' + s.reason)); });
        out.appendChild(el('li', 'faint', d.note || ''));
      });
    });
  }
})();
