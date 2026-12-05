// signing.js — the page's signing agent for identities held in a browser extension (docs/extension-identity-plan.md,
// E2). When something the room is doing needs such an identity's signature, it puts a request on its queue; ONE
// tab per browser takes it (a Web Lock elects it), asks the extension (the person approves it in the extension's
// popup), and sends the signature back. The room checks every signature itself; this page only carries it.
(function () {
  if (window.__mnemSigning) return;
  window.__mnemSigning = true;
  var APP = 'Reading Room';
  var HEADERS = { 'X-Mnem-Agent': '1' };
  var enabled = {};                         // extension name -> its enabled API (asked once per page)
  var banner = null, stopped = false, running = false;

  function show(text, kind, onCancel) {
    if (!banner) {
      banner = document.createElement('div');
      banner.className = 'sign-banner';
      banner.setAttribute('role', 'status');
      document.body.appendChild(banner);
    }
    banner.textContent = text || '';
    banner.dataset.kind = kind || '';
    if (onCancel) {
      var b = document.createElement('button');
      b.type = 'button'; b.className = 'sign-cancel'; b.textContent = 'Cancel';
      b.addEventListener('click', onCancel);
      banner.appendChild(document.createTextNode(' ')); banner.appendChild(b);
    }
    banner.hidden = !text;
  }

  function post(url, fields) {
    var fd = new FormData();
    Object.keys(fields || {}).forEach(function (k) { fd.append(k, fields[k]); });
    return fetch(url, { method: 'POST', body: fd, headers: HEADERS, cache: 'no-store' });
  }
  function sources() { return Object.keys(window.injectedWeb3 || {}); }

  function extension(name) {
    if (enabled[name]) return Promise.resolve(enabled[name]);
    var inj = (window.injectedWeb3 || {})[name];
    if (!inj) return Promise.reject(new Error(name + ' is not in this browser'));
    return Promise.resolve(inj.enable(APP)).then(function (api) { enabled[name] = api; return api; });
  }

  function handle(job) {
    var url = '/api/signing/' + encodeURIComponent(job.id);
    var settled = false, cancel;
    // say we still hold it while the popup is open; a closed page stops saying so and the room hands it on
    // claim it at once (a job not claimed within seconds goes back to the room), then keep saying we hold it
    post(url + '/hold').catch(function () {});
    var holding = setInterval(function () { post(url + '/hold').catch(function () {}); }, 5000);
    var cancelled = new Promise(function (_, no) { cancel = function () { no(new Error('cancelled on the page')); }; });
    var expired = new Promise(function (_, no) {
      setTimeout(function () { no(new Error('it was not approved in time')); }, Math.max(1, job.seconds_left) * 1000);
    });
    show('Approve in ' + job.source + ': ' + (job.what || 'a signature for the Reading Room'), 'ask',
         function () { cancel(); });
    var signing = extension(job.source).then(function (api) {
      if (job.kind === 'payload') return api.signer.signPayload(job.payload);
      return api.signer.signRaw({ address: job.address, data: job.data, type: 'bytes' });
    });
    return Promise.race([signing, expired, cancelled]).then(function (res) {
      settled = true;
      return post(url, { signature: res.signature });
    }, function (e) {
      settled = true;
      var why = String((e && e.message) || e);
      // polkadot.js refuses outright while an earlier "allow this site?" request waits unanswered in its popup
      if (/pending authori[sz]ation request/i.test(why)) {
        why = job.source + ' has an unanswered request to allow this site: open ' + job.source +
              ' from the browser toolbar, approve it, then try again';
      }
      return post(url, { refused: why.slice(0, 200) });
    }).then(function (r) {
      return r.json().catch(function () { return {}; });
    }).then(function (j) {
      clearInterval(holding);
      show(j && j.ok === false && j.error ? j.error : '', j && j.ok === false ? 'error' : '');
    }, function () { clearInterval(holding); show(''); });
  }

  function pause(ms) { return new Promise(function (ok) { setTimeout(ok, ms); }); }

  function loop() {
    if (stopped) { running = false; return Promise.resolve(); }
    // THE TAB YOU ARE LOOKING AT SIGNS (2026-12-03). The lock went to whichever tab asked first, so a background tab
    // could take a job and its wallet popup appeared for a page the person was not on — or the wallet refused it,
    // its earlier "allow this site?" request still unanswered. A hidden tab lets go; the visible one takes over.
    if (document.hidden) { running = false; return Promise.resolve(); }
    var names = sources();
    if (!names.length) { running = false; return Promise.resolve(); }   // give the lock to a tab that has one
    return post('/api/signing/take', { sources: names.join(',') }).then(function (r) {
      if (r.status === 200) return r.json().then(handle).catch(function () {});
      if (r.status !== 204) return pause(10000);            // a room without the route, or failing: back off
    }, function () { return pause(3000); })                 // the room restarting
      .then(loop);
  }

  function start() {
    if (running || stopped) return;
    if (document.hidden) return;                                   // picked up again on `visibilitychange`
    if (!sources().length) { setTimeout(start, 5000); return; }   // no extension (yet): never hold the lock
    running = true;
    // ONE TAB PER BROWSER polls: the others wait for the lock (each poll holds one of the browser's few
    // connections to the room)
    if (navigator.locks && navigator.locks.request) {
      navigator.locks.request('mnem-signing-agent', function () { return loop(); })
        .then(function () { if (!stopped) setTimeout(start, 5000); });
    } else {
      loop();
    }
  }
  window.addEventListener('pagehide', function () { stopped = true; });
  document.addEventListener('visibilitychange', function () { if (!document.hidden) start(); });
  window.addEventListener('pageshow', function (e) { if (e.persisted) { stopped = false; running = false; start(); } });
  if (document.readyState === 'complete') setTimeout(start, 300);
  else window.addEventListener('load', function () { setTimeout(start, 300); });
})();
