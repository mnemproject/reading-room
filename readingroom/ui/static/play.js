// The AI-session player (docs/ai-session-player.md). It runs on the ROOM's origin and frames the storyboard from
// the version folder's OWN host (sandboxed, nothing but its own folder), exactly as the presentation player frames
// a deck. The two talk only by postMessage, each checking the other's origin and window:
//
//   room → reel  "mnembyte:pause" | "mnembyte:resume"            (what a mnembyte reel already understands)
//   room → reel  {mnem:"reel", v:1, play:true} | {pause:true} | {seek:12.5} | {loop:true|false} | {hello:true}
//   reel → room  {mnem:"reel", v:1, t:12.5, total:79, paused:false}   its clock (on load and as it plays)
//
// A reel that speaks none of it still plays: the player keeps its own clock from the version's duration, pauses
// and resumes it by the mnembyte strings, and restarts it by loading it again. Every reel is paused as it loads
// (some start on their own, some wait for a click), so the room's Play is the one start; the click on Play is the
// gesture its voice needs (the frame is allowed autoplay). Every string goes in as TEXT.
(function () {
  'use strict';
  var info = window.REEL.info, reel = info.reel;
  var ORIGIN = info.reel_origin;
  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) { var n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; }

  var frame = $('pl-frame'), scrub = $('pl-scrub'), playBtn = $('pl-play'), loopBox = $('pl-loop');
  var state = { playing: false, t: 0, total: reel.duration || 0, speaks: false, loop: true, since: performance.now() };

  var noteTimer = null;
  function note(t) { var n = $('pl-note'); n.textContent = t || ''; clearTimeout(noteTimer); if (t) noteTimer = setTimeout(function () { n.textContent = ''; }, 6000); }
  function fmt(s) { s = Math.max(0, Math.floor(s || 0)); var m = Math.floor(s / 60); return m + ':' + ('0' + (s % 60)).slice(-2); }
  function toReel(m) {
    try { frame.contentWindow.postMessage(m, ORIGIN); } catch (x) {}
  }
  function say(m) { m.mnem = 'reel'; m.v = 1; toReel(m); }

  // ------------------------------------------------------------------ the clock
  function now() {
    // a reel that speaks tells the time itself; otherwise the room counts while it plays
    if (state.speaks || !state.playing) return state.t;
    return state.t + (performance.now() - state.since) / 1000;
  }
  function paint() {
    var t = now();
    if (!state.speaks && state.total && t >= state.total) {
      // a reel that stops at its end starts again on resume; one that loops on its own ignores it
      if (state.loop) { state.t = t % state.total; state.since = performance.now(); t = state.t; toReel('mnembyte:resume'); }
      else { pause(); state.t = t = state.total; }
    }
    if (state.total) { scrub.max = state.total; if (!scrub.dragging) scrub.value = Math.min(t, state.total); scrub.disabled = false; }
    $('pl-time').textContent = fmt(t) + (state.total ? ' / ' + fmt(state.total) : '');
    playBtn.textContent = state.playing ? 'Pause' : 'Play';
  }
  function play() {
    if (state.playing) return;
    if (!state.speaks && state.total && state.t >= state.total) { restart(); return; }
    state.playing = true; state.since = performance.now();
    toReel('mnembyte:resume'); say({ play: true }); paint();
  }
  function pause() {
    if (!state.playing) return;
    state.t = now(); state.playing = false;
    toReel('mnembyte:pause'); say({ pause: true }); paint();
  }
  function seek(t) {
    t = Math.max(0, Math.min(t, state.total || t));
    if (state.speaks) { say({ seek: t }); state.t = t; paint(); return; }
    if (t < 0.25) { restart(); return; }
    note('this storyboard keeps its own clock and takes no seek · ⟲ plays it from the start');
    paint();
  }
  // a reel that cannot seek is played from the start by loading it again: the ONE load the player expects
  var expectLoad = false, resumeOnLoad = false;
  function restart() {
    if (state.speaks) { say({ seek: 0 }); state.t = 0; if (!state.playing) play(); paint(); return; }
    expectLoad = true; state.t = 0; state.playing = true; state.since = performance.now();
    resumeOnLoad = true;
    frame.src = info.reel_url;
    paint();
  }

  // ------------------------------------------------------------------ the reel
  window.addEventListener('message', function (ev) {
    // ONLY the reel we framed: its origin AND its window. Anything else is dropped unread.
    if (ev.origin !== ORIGIN || ev.source !== frame.contentWindow) return;
    var m = ev.data;
    if (!m || typeof m !== 'object' || m.mnem !== 'reel' || m.v !== 1) return;
    if (typeof m.t === 'number' && isFinite(m.t) && m.t >= 0) {
      state.speaks = true; state.t = m.t;
      if (typeof m.total === 'number' && isFinite(m.total) && m.total > 0 && m.total < 6 * 3600) state.total = m.total;
      if (typeof m.paused === 'boolean') state.playing = !m.paused;
      paint();
    }
  });
  // A reel that NAVIGATES its frame (CSP cannot stop a frame navigating itself) is dropped: the first load is the
  // reel, any later one the player did not ask for is a page the person did not choose to see under its chrome.
  var loads = 0;
  function dropReel() {
    var notice = el('div', 'pr-gone');
    notice.appendChild(el('p', '', 'The storyboard tried to leave its page, so the room stopped showing it.'));
    var again = el('button', '', 'Play it again'); again.type = 'button';
    again.addEventListener('click', function () { location.reload(); });
    notice.appendChild(again);
    frame.replaceWith(notice);
    $('pl-controls').hidden = true;
  }
  frame.addEventListener('load', function () {
    if (++loads > 1 && !expectLoad) { dropReel(); return; }
    expectLoad = false;
    state.speaks = false; state.t = 0; state.since = performance.now();
    say({ hello: true }); say({ loop: state.loop });
    if (resumeOnLoad) { resumeOnLoad = false; state.playing = true; toReel('mnembyte:resume'); say({ play: true }); }
    else { state.playing = false; toReel('mnembyte:pause'); say({ pause: true }); }
    paint();
  });

  // ------------------------------------------------------------------ controls
  playBtn.onclick = function () { if (state.playing) pause(); else play(); };
  $('pl-restart').onclick = restart;
  scrub.addEventListener('pointerdown', function () { scrub.dragging = true; });
  scrub.addEventListener('change', function () { scrub.dragging = false; seek(parseFloat(scrub.value) || 0); });
  loopBox.addEventListener('change', function () { state.loop = loopBox.checked; say({ loop: state.loop }); });
  var pick = $('pl-version');
  if (pick) pick.addEventListener('change', function () {
    // the page of the SAME record, with the version picked: the room resolves it again (never a path from the reel)
    var q = new URLSearchParams(location.search); q.set('version', pick.value);
    location.search = q.toString();
  });
  document.addEventListener('keydown', function (ev) {
    if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
    if (ev.target && /^(INPUT|TEXTAREA|SELECT)$/.test(ev.target.tagName) && ev.target.type !== 'range') return;
    var k = ev.key;
    if (k === ' ' || k === 'k') { ev.preventDefault(); playBtn.click(); }
    else if (k === 'Home') { ev.preventDefault(); restart(); }
    else if (k === 'l' || k === 'L') { ev.preventDefault(); loopBox.checked = !loopBox.checked; loopBox.dispatchEvent(new Event('change')); }
  });
  if (!state.total) note('the version gives no duration · the storyboard keeps its own time');
  else if (reel.note) $('pl-note').textContent = reel.note;      // the room's own word on the record, kept on screen
  paint();
  setInterval(paint, 250);
})();
