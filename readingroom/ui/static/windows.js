// windows.js — the workstation's window manager. A window is an <aside class="win" data-win="id">
// with a .win-title handle and [data-min]/[data-close] controls. Windows drag, come to the front on
// press, minimise into the toolbar tray (a button per window; a closed window reopens from there too),
// and remember their position + open state per browser (localStorage — a per-viewer convenience).
(function () {
  var KEY = 'rr-windows:' + location.pathname;
  var wins = {}, tray = null, order = 50;
  function state() { try { return JSON.parse(localStorage.getItem(KEY) || '{}'); } catch (e) { return {}; } }
  function save(patch) {
    var s = state(); Object.keys(patch).forEach(function (k) { s[k] = Object.assign(s[k] || {}, patch[k]); });
    try { localStorage.setItem(KEY, JSON.stringify(s)); } catch (e) {}
  }
  function front(w) { Object.keys(wins).forEach(function (k) { wins[k].el.classList.remove('front'); }); w.el.classList.add('front'); w.el.style.zIndex = String(++order); }
  function place(w, left, top) {
    var el = w.el, maxL = window.innerWidth - 80, maxT = window.innerHeight - 40;
    el.style.left = Math.max(0, Math.min(maxL, left)) + 'px';
    el.style.top = Math.max(0, Math.min(maxT, top)) + 'px';
    el.style.right = 'auto'; el.style.bottom = 'auto'; el.style.transform = 'none';
  }
  // the bottom bar (anchoring) covers the last strip of the viewport; a window never hides its own edge under it
  function floor() { var b = document.querySelector('.anchor-bar'); return window.innerHeight - (b ? b.offsetHeight : 0); }
  function size(w, width, height) {
    var r = w.el.getBoundingClientRect();
    w.el.style.width = Math.max(260, Math.min(window.innerWidth - r.left - 4, width)) + 'px';
    w.el.style.height = Math.max(120, Math.min(floor() - r.top - 4, height)) + 'px';
    w.el.style.maxHeight = 'none';
  }
  // drag edges: right, bottom, and the corner. The browser's own `resize` grip is a 12px corner that falls under the
  // bottom bar whenever a window sits low, so the edges are ours.
  function grips(w) {
    ['e', 's', 'se'].forEach(function (dir) {
      var g = document.createElement('div'); g.className = 'win-grip win-grip-' + dir; g.setAttribute('aria-hidden', 'true');
      var on = false, sx, sy, ow, oh;
      g.addEventListener('pointerdown', function (ev) {
        ev.preventDefault(); ev.stopPropagation(); front(w); on = true; g.setPointerCapture(ev.pointerId);
        var r = w.el.getBoundingClientRect(); sx = ev.clientX; sy = ev.clientY; ow = r.width; oh = r.height;
        w.el.classList.remove('maxed'); w.el.classList.add('dragging');
      });
      g.addEventListener('pointermove', function (ev) {
        if (!on) return;
        size(w, dir === 's' ? ow : ow + ev.clientX - sx, dir === 'e' ? oh : oh + ev.clientY - sy);
      });
      function stop() {
        if (!on) return; on = false; w.el.classList.remove('dragging');
        var r = w.el.getBoundingClientRect(); save({ [w.id]: { width: Math.round(r.width), height: Math.round(r.height) } });
      }
      g.addEventListener('pointerup', stop); g.addEventListener('pointercancel', stop);
      w.el.appendChild(g);
    });
  }
  // double-click the title bar: fill the room above the bottom bar, and again to go back
  function maximise(w) {
    var el = w.el;
    if (el.classList.contains('maxed')) {
      el.classList.remove('maxed'); var b = w.before || {};
      el.style.left = b.left || ''; el.style.top = b.top || ''; el.style.width = b.width || ''; el.style.height = b.height || ''; el.style.maxHeight = '';
      return;
    }
    w.before = { left: el.style.left, top: el.style.top, width: el.style.width, height: el.style.height };
    el.classList.add('maxed'); place(w, 8, 8); el.style.width = (window.innerWidth - 16) + 'px';
    el.style.height = (floor() - 16) + 'px'; el.style.maxHeight = 'none'; front(w);
  }
  // a window opened low enough that its bottom edge is under the bar is lifted until the edge shows
  function lift(w) {
    var r = w.el.getBoundingClientRect(), over = r.bottom - (floor() - 4);
    if (over > 0 && !w.el.hidden) place(w, r.left, Math.max(0, r.top - over));
  }
  function open(id) { var w = wins[id]; if (!w) return; w.el.hidden = false; front(w); lift(w); save({ [id]: { open: true } }); trayRender(); if (w.onOpen) w.onOpen(); }
  function close(id) { var w = wins[id]; if (!w) return; w.el.hidden = true; save({ [id]: { open: false } }); trayRender(); if (w.onClose) w.onClose(); }
  function toggle(id) { var w = wins[id]; if (!w) return; if (w.el.hidden) open(id); else close(id); }
  function trayRender() {
    if (!tray) return; tray.textContent = '';
    Object.keys(wins).forEach(function (id) {
      var w = wins[id]; if (!w.tray) return;
      var b = document.createElement('button'); b.type = 'button'; b.textContent = w.title;
      b.className = w.el.hidden ? '' : 'on'; b.title = (w.el.hidden ? 'Show ' : 'Hide ') + w.title;
      b.addEventListener('click', function () { toggle(id); });
      tray.appendChild(b);
    });
  }
  function register(el, opts) {
    opts = opts || {};
    var id = el.getAttribute('data-win'), w = { el: el, id: id, title: el.getAttribute('data-title') || id, tray: opts.tray !== false, onOpen: opts.onOpen, onClose: opts.onClose };
    wins[id] = w;
    var handle = el.querySelector('.win-title');
    el.addEventListener('pointerdown', function () { front(w); });
    if (handle) {
      var dragging = false, sx, sy, ox, oy;
      handle.addEventListener('pointerdown', function (ev) {
        if (ev.target.closest('button,a,input,select,summary,audio')) return;
        dragging = true; handle.setPointerCapture(ev.pointerId);
        var r = el.getBoundingClientRect(); sx = ev.clientX; sy = ev.clientY; ox = r.left; oy = r.top;
        el.classList.add('dragging');
      });
      handle.addEventListener('pointermove', function (ev) { if (dragging) place(w, ox + ev.clientX - sx, oy + ev.clientY - sy); });
      function stop() {
        if (!dragging) return; dragging = false; el.classList.remove('dragging');
        var r = el.getBoundingClientRect(); save({ [id]: { left: r.left, top: r.top } });
      }
      handle.addEventListener('pointerup', stop); handle.addEventListener('pointercancel', stop);
    }
    el.querySelectorAll('[data-min],[data-close]').forEach(function (b) { b.addEventListener('click', function () { close(id); }); });
    if (handle) handle.addEventListener('dblclick', function (ev) { if (!ev.target.closest('button,a,input,select')) maximise(w); });
    grips(w);
    var s = state()[id];
    if (s && s.left != null && s.top != null) place(w, s.left, s.top);
    // a saved size from a bigger screen is clamped to this one
    if (s && s.width) el.style.width = Math.max(260, Math.min(window.innerWidth - 16, s.width)) + 'px';
    if (s && s.height) el.style.height = Math.max(120, Math.min(floor() - 16, s.height)) + 'px';
    if (s && s.open != null) el.hidden = !s.open; else if (opts.open != null) el.hidden = !opts.open;
    trayRender();
    return w;
  }
  window.rrWindows = {
    register: register, open: open, close: close, toggle: toggle, front: function (id) { if (wins[id]) front(wins[id]); },
    lift: function (id) { if (wins[id]) lift(wins[id]); },
    maximise: function (id) { if (wins[id]) maximise(wins[id]); },
    isOpen: function (id) { return !!(wins[id] && !wins[id].el.hidden); },
    tray: function (el) { tray = el; trayRender(); }
  };
})();
