// way_back.js — the way back to a join that was sent and is not finished, on every page of the room. It asks this
// room which joins those are (/api/join/unfinished) and, while one waits, asks the custodian for its answer now and then
// (the same poll as the join page's button), so an approval shows wherever the person is. Unwrapping the keys signs, so it
// is never done here: the line only leads to the page that does it.
(function () {
  var box = document.getElementById('unfinished-join');
  if (!box) return;
  var EVERY = 30000, AGAIN = 300000, timer = null, refused = {}, painted = null;
  function id(j) { return j.archive + '/' + j.identity + '/' + j.step; }
  function kept(area, key) { try { return window[area].getItem(key); } catch (e) { return null; } }   // storage off: show it
  function keep(area, key, v) { try { window[area].setItem(key, v); } catch (e) { /* storage off */ } }
  function hiddenByPerson(j) { return !!kept('localStorage', 'unfinished-join-hidden:' + id(j)); }
  // hidden "until something changes": once it is seen at another step, a later return to this one is said again
  function unhideOthers(j) {
    ['waiting', 'register', 'rejected'].forEach(function (s) {
      if (s === j.step) return;
      try { window.localStorage.removeItem('unfinished-join-hidden:' + j.archive + '/' + j.identity + '/' + s); } catch (e) { /* storage off */ }
    });
  }
  function href(j) { return '/join?archive=' + encodeURIComponent(j.archive) + '&identity=' + encodeURIComponent(j.identity); }
  function onItsPage(j) {
    var q = new URLSearchParams(location.search);
    return location.pathname === '/join' && q.get('archive') === j.archive && q.get('identity') === j.identity;
  }
  function words(j) {
    if (j.step === 'register') return j.archive + ' said yes to ' + j.label + '. One step is left: unwrap your keys.';
    if (j.step === 'rejected') return j.archive + '\u2019s custodian answered ' + j.label + ', and did not let it in.';
    return 'Your request to join ' + j.archive + ' as ' + j.label + ' is waiting for the custodian.';
  }
  function paint(joins) {
    var key = joins.map(id).join('\n');
    if (key === painted) return;                  // nothing changed: the keyboard stays where it is, and nothing is read out again
    painted = key;
    box.textContent = '';
    joins.forEach(function (j) {
      var row = document.createElement('div'); row.className = 'unfinished-row'; row.setAttribute('data-step', j.step);
      var text = document.createElement('span');
      text.textContent = words(j);
      var a = document.createElement('a'); a.href = href(j);
      a.textContent = j.step === 'register' ? 'Finish joining' : j.step === 'rejected' ? 'See the answer' : 'Go back to it';
      var x = document.createElement('button'); x.type = 'button'; x.textContent = 'Hide';
      x.setAttribute('aria-label', 'Hide the join to ' + j.archive + ' until something changes');
      x.addEventListener('click', function () { keep('localStorage', 'unfinished-join-hidden:' + id(j), '1'); load(); });
      row.appendChild(text); row.appendChild(a); row.appendChild(x); box.appendChild(row);
    });
    box.hidden = !joins.length;
  }
  function load() {
    return fetch('/api/join/unfinished').then(function (r) { return r.ok ? r.json() : null; }).then(function (j) {
      ((j && j.joins) || []).forEach(unhideOthers);
      var joins = ((j && j.joins) || []).filter(function (x) { return !onItsPage(x); });
      paint(joins.filter(function (x) { return !hiddenByPerson(x); }));       // a hidden one is still asked about
      return joins;
    }).catch(function () { return []; });
  }
  // one page asks for all of them, at most every EVERY ms however many pages are opened. After a refusal (or no network) it
  // waits longer: the join page's own button says why
  function ask(joins) {
    var due = joins.filter(function (j) { return j.step === 'waiting' && !(refused[id(j)] > Date.now()); });
    var last = Number(kept('localStorage', 'unfinished-join-asked')) || 0;
    if (!due.length || document.hidden || Date.now() - last < EVERY) return Promise.resolve(false);
    keep('localStorage', 'unfinished-join-asked', String(Date.now()));
    return Promise.all(due.map(function (j) {
      return fetch('/api/join/' + encodeURIComponent(j.archive) + '/poll?identity=' + encodeURIComponent(j.identity), { method: 'POST' })
        .then(function (r) { if (!r.ok) refused[id(j)] = Date.now() + AGAIN; }).catch(function () { /* offline: asked again later */ });
    })).then(function () { return true; });
  }
  function round() {
    clearTimeout(timer);
    return load().then(function (joins) {
      if (!joins.some(function (j) { return j.step === 'waiting'; })) return;       // nothing to wait for: no timer at all
      return ask(joins).then(function (asked) { return asked ? load() : null; })
        .then(function () { timer = setTimeout(round, EVERY); });
    });
  }
  window.rrUnfinishedJoin = { round: round };
  round();
})();
