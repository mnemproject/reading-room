// awake.js — an act that needs a chain which is asleep waits here, and then goes on by itself.
//
// The room wakes the chain BEFORE it lets such an act in (readingroom/chain_awake.py). Until the chain is up it answers 503 with
// `X-Room-Asleep`, and nothing was done. This wraps `fetch`: on that one answer it says what is happening and sends the VERY SAME
// request again until it is let in, and every check runs then. The first answer has a fingerprint of what was staged (`X-Room-Batch`);
// it goes with every further try, and the room refuses when the batch is not the one the person confirmed any more. An answer
// without that header, an error, and a request whose answer was lost are handed to the page as they are and never sent again.
// Closing the page stops it: what was staged stays staged.
(function () {
  var STEP = 5000, LONGEST = 12 * 60 * 1000;
  var real = window.fetch.bind(window), jobs = [], box = null;

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text) e.textContent = text;
    return e;
  }
  function button(text, act) {
    var b = el('button', 'btn', text);
    b.type = 'button'; b.addEventListener('click', act);
    return b;
  }
  function draw() {
    if (!jobs.length) { if (box) box.hidden = true; return; }
    if (!box) {
      box = el('div', 'awake-note');
      box.setAttribute('role', 'status');
      document.body.appendChild(box);
    }
    var job = jobs.filter(function (j) { return j.stuck; })[0] || jobs[0];
    var text = job.stuck ? job.stuck + ' Nothing was done, and ' + (job.batch ? 'your batch is safe.' : 'nothing is lost.')
      : 'Waking the chain, this takes a few minutes. ' + (job.batch ? 'Your batch is safe. ' : '') +
        'It goes on by itself; keep this page open.';
    if (box.dataset.text === text && !box.hidden) return;       // a screen reader is told once, not at every try
    box.dataset.text = text; box.dataset.kind = job.stuck ? 'stuck' : 'waking';
    box.textContent = '';
    box.appendChild(el('span', '', text));
    if (job.stuck) box.appendChild(button('Try again', function () { jobs.slice().forEach(function (j) { if (j.stuck) j.again(); }); }));
    box.appendChild(button(job.stuck ? 'Close' : 'Stop waiting', function () { jobs.slice().forEach(function (j) { j.stop(); }); }));
    box.hidden = false;
  }

  function wait(send, first, batch) {
    return new Promise(function (resolve, reject) {
      var job = { stuck: '', batch: batch }, last = first, timer = null, until = Date.now() + LONGEST, busy = false;
      function done(settle, value) {
        clearTimeout(timer);
        jobs = jobs.filter(function (j) { return j !== job; });
        draw(); settle(value);
      }
      function look(r) {
        last = r;
        if (r.headers.get('X-Room-Asleep') === 'waking') {
          if (Date.now() < until) { job.stuck = ''; timer = setTimeout(again, STEP); } else job.stuck = 'The chain has not woken up yet.';
          draw(); return;
        }
        // it cannot wake now (paused by its owner, or a start that did not work): in the archive's own words
        r.clone().json().catch(function () { return {}; }).then(function (j) {
          job.stuck = (j && j.words) || 'The chain is asleep and could not be woken.';
          draw();
        });
      }
      function again() {
        if (busy) return;
        // a computer that slept, or a page brought back, must not send hours later what was confirmed before
        if (Date.now() > until + 2 * STEP) { job.stuck = 'This waited too long, so it was not sent again.'; draw(); return; }
        busy = true;
        send(first.headers.get('X-Room-Batch')).then(function (r) {
          busy = false;
          if (!r.headers.get('X-Room-Asleep') || job.leaving) done(resolve, r); else look(r);
        }, function (e) { busy = false; done(reject, e); });       // its answer was lost: never sent again
      }
      job.again = function () { if (busy) return; until = Date.now() + LONGEST; job.stuck = ''; draw(); again(); };
      // while a try is on its way it may be the one that is let in, so its answer is waited for
      job.stop = function () { if (busy) { job.leaving = true; return; } done(resolve, last); };
      jobs.push(job);
      look(first);
    });
  }

  window.fetch = function (input, init) {
    var whole = typeof Request !== 'undefined' && input instanceof Request;
    var method = String((init && init.method) || (whole && input.method) || 'GET').toUpperCase();
    if (method !== 'POST') return real(input, init);
    var kept = whole ? input.clone() : input;
    function send(confirmed) {
      var again = init;
      if (confirmed) {
        var h = new Headers((init && init.headers) || (whole ? kept.headers : undefined));
        h.set('X-Room-Batch', confirmed);
        again = Object.assign({}, init, { headers: h });
      }
      return real(whole ? kept.clone() : kept, again);
    }
    return real(input, init).then(function (r) {
      if (!r || r.status !== 503 || !r.headers || !r.headers.get('X-Room-Asleep')) return r;
      var path = String(whole ? input.url : input).split('?')[0];
      return wait(send, r, /\/approve$|push|commit$/.test(path));
    });
  };
})();
