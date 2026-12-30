// anchor.js — the foot bar's anchoring readout.
//
// The room's writes no longer anchor one per action: a filing is sealed and recorded into the open
// 18-second window and ONE commit anchors the window with your key. That makes filing fast, and it
// makes the ack mean something narrower than it used to — "durable, and an anchor is scheduled". This
// bar is the one place that difference is shown, so it never says "anchored" before a commit lands.
//
// Five states, one sentence each:
//   idle      nothing waiting            (the bar rests, dimmed)
//   waiting   n filings, closing in Ns   (a countdown ticks locally between polls)
//   anchoring the commit is in flight    (the spinner turns)
//   landed    it landed, n filings       (held briefly, then back to idle)
//   owed      a window is late           (it kept its actions; the next sweep retries)
(function () {
  var bar = document.getElementById('anchor-bar');
  if (!bar) return;
  var dot = document.getElementById('anchor-dot');
  var text = document.getElementById('anchor-text');
  var now = document.getElementById('anchor-now');
  var POLL_BUSY = 1500, POLL_IDLE = 6000;
  var was = null, timer = null, tick = null, closesAt = null, waiting = 0;

  function say(state, note) {
    bar.dataset.state = state;
    bar.hidden = false;
    text.textContent = note || 'nothing waiting to anchor';
    dot.setAttribute('aria-hidden', 'true');
    bar.setAttribute('aria-busy', state === 'anchoring' ? 'true' : 'false');
    // offered only when there is something to close: the cadence is right for a burst and wrong for a
    // lone ask, and an operator who wants theirs on chain now should not have to count to eighteen
    // `signature`: a wallet identity's anchor waits on the person — pressing it asks the wallet once more
    if (now) now.hidden = !(state === 'waiting' || state === 'owed' || state === 'failed' || state === 'signature' ||
                          state === 'asleep');
  }

  // the countdown runs in the page between polls — a bar that only moved when the server answered
  // read as stuck for seconds at a time, which is the opposite of what it is for
  function countdown() {
    if (closesAt === null || waiting <= 0) return;
    var left = Math.max(0, Math.round(closesAt - Date.now() / 1000));
    say('waiting', waiting + (waiting === 1 ? ' filing' : ' filings') +
        (left > 0 ? ' anchoring in ' + left + 's' : ' anchoring now'));
  }

  function render(d) {
    closesAt = null; waiting = 0;
    if (d.state === 'landed' && was && was !== 'landed') window.dispatchEvent(new Event('rr-landed'));   // it was paid for
    was = d.state;
    if (d.state === 'waiting' && typeof d.closes_in === 'number') {
      waiting = d.waiting; closesAt = Date.now() / 1000 + d.closes_in; countdown();
      if (now) now.hidden = false;
    } else {
      say(d.state, d.note);
    }
    return d.state === 'idle' ? POLL_IDLE : POLL_BUSY;
  }

  // ONE poll chain. `poll` schedules its successor inside the fetch, so an unguarded extra call —
  // one per filing, one per flush — forked a second chain that never ended: six asks meant seven
  // independent loops, each hitting the endpoint every 1.5s and walking every lane's session
  // directory. A generation token retires the old chain instead.
  var gen = 0, inflight = false;
  function poll() {
    var mine = ++gen;
    if (timer) { clearTimeout(timer); timer = null; }
    if (inflight) return;                       // the in-flight chain will see `gen` moved and re-poll
    inflight = true;
    fetch('/api/anchoring').then(function (r) { return r.json(); }).then(function (d) {
      inflight = false;
      var next = render(d || { state: 'idle', note: '' });
      if (mine !== gen) return poll();          // superseded while in flight — take the newer one
      timer = setTimeout(poll, next);
    }).catch(function () {
      // the server being unreachable is not an anchoring state — say nothing rather than alarm
      inflight = false;
      if (mine === gen) timer = setTimeout(poll, POLL_IDLE);
    });
  }

  if (now) {
    now.addEventListener('click', function () {
      now.disabled = true;
      say('anchoring', 'anchoring…');
      fetch('/api/anchoring/flush', { method: 'POST' })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          // a refused flush used to resolve silently and leave the bar reverting to copper with no
          // word about why
          if (d && d.error) say('failed', 'could not anchor: ' + d.error);
        })
        .catch(function () { say('failed', 'could not reach the room to anchor'); })
        .then(function () { now.disabled = false; poll(); });
    });
  }

  // a filing just happened: look immediately rather than waiting out the current poll
  window.addEventListener('rr-filed', function () {
    if (timer) { clearTimeout(timer); timer = null; }
    poll();
  });

  document.addEventListener('DOMContentLoaded', function () {
    say('idle', '');
    tick = setInterval(countdown, 1000);
    poll();
  });
  window.addEventListener('beforeunload', function () {
    if (timer) clearTimeout(timer);
    if (tick) clearInterval(tick);
  });
})();
