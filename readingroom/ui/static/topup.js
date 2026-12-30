// topup.js — the balance watch's sheet (readingroom/topup.py). When the identity the room acts as runs low on the
// archive this page speaks for, it ASKS the person whether to request a top-up from the custodian. Nothing is filed
// or signed without their yes: "Ask for top-up" files the exact request shown, through the ordinary request route.
// The custodian's standing rule may fund it at once, within its limits; otherwise the custodian decides. The sheet
// then reads back the request's status and the new balance.
(function () {
  // the read-back lists the filed requests, which reads the request book: once a minute is enough
  var READBACK_MS = 60 * 1000;
  var dlg = null, shownFor = {}, readback = null;

  function archiveOf() { return window.rrPageArchive ? window.rrPageArchive() : (window.rrArchive || null); }
  function api(a, tail) { return '/api/archives/' + encodeURIComponent(a) + '/top-up' + (tail || ''); }
  function parse(r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function mai(plancks) {
    var s = String(plancks).padStart(13, '0'), i = s.slice(0, -12), f = s.slice(-12).replace(/0+$/, '');
    return (i.replace(/^0+(?=\d)/, '') || '0') + (f ? '.' + f : '');
  }
  function row(dl, k, v, mono) {
    dl.appendChild(el('dt', 'faint', k));
    dl.appendChild(el('dd', mono ? 'mono' : '', v));
  }

  function close() {
    if (readback) { clearInterval(readback); readback = null; }
    if (dlg) { if (dlg.open) dlg.close(); dlg.remove(); dlg = null; }
  }

  function sheet(title) {
    close();
    dlg = el('dialog', 'dialog'); dlg.setAttribute('aria-label', title);
    var form = el('form'); form.method = 'dialog';
    form.appendChild(el('div', 'dialog-title', title));
    dlg.appendChild(form);
    document.body.appendChild(dlg);
    dlg.addEventListener('cancel', function () { close(); });
    return form;
  }

  function actions(form, buttons) {
    var bar = el('div', 'dialog-actions');
    buttons.forEach(function (b) {
      var x = el('button', b.primary ? 'primary' : '', b.label); x.type = 'button';
      x.addEventListener('click', function () { b.go(x); });
      bar.appendChild(x);
    });
    form.appendChild(bar);
    return bar;
  }

  function showLow(a, c) {
    var ask = c.ask, s = c.settings;
    var form = sheet('Your balance is low');
    form.appendChild(el('p', 'note', 'The identity this room acts as on ' + a + ' holds ' + c.balance.mai +
      ' MAI, below ' + s.below_mai + ' MAI. Every push and request is paid from this balance.'));
    form.appendChild(el('p', 'note', 'Ask the custodian to top it up to ' + s.fund_to_mai + ' MAI?'));
    form.appendChild(el('div', 'eyebrow', 'the request you would file'));
    var dl = el('dl', 'topup-facts');
    row(dl, 'kind', 'top_up', true);
    row(dl, 'for', ask.target, true);
    row(dl, 'fund to', s.fund_to_mai + ' MAI (' + ask.amount + ' plancks)', true);
    row(dl, 'balance seen', c.balance.mai + ' MAI', true);
    row(dl, 'reason', ask.params.reason);
    form.appendChild(dl);
    form.appendChild(el('p', 'note faint', 'Filing signs this request with the identity’s key and pays a small ' +
      'fee from this balance. The custodian’s standing rule may fund it at once, sending only what is short of ' +
      'the level and never past its limits; otherwise the custodian decides. Their answer comes back here and in ' +
      'your requests.'));
    var err = el('p', 'note danger mono'); err.hidden = true; form.appendChild(err);

    var when = el('details');
    when.appendChild(el('summary', 'faint', 'When to ask'));
    var below = el('input'); below.value = s.below_mai; below.inputMode = 'decimal'; below.setAttribute('aria-label', 'ask below (MAI)');
    var to = el('input'); to.value = s.fund_to_mai; to.inputMode = 'decimal'; to.setAttribute('aria-label', 'fund to (MAI)');
    var l1 = el('label', '', 'Ask when the balance is below (MAI) '); l1.appendChild(below);
    var l2 = el('label', '', 'Ask to be topped up to (MAI) '); l2.appendChild(to);
    var save = el('button', '', 'Save'); save.type = 'button';
    save.addEventListener('click', function () {
      var fd = new FormData(); fd.append('enabled', '1'); fd.append('below_mai', below.value); fd.append('fund_to_mai', to.value);
      fetch(api(a, '/settings'), { method: 'POST', body: fd }).then(parse).then(function (r) {
        if (!r.ok) { err.textContent = r.j.error || 'not saved'; err.hidden = false; return; }
        check(true);
      });
    });
    when.appendChild(l1); when.appendChild(l2); when.appendChild(save);
    form.appendChild(when);

    actions(form, [
      { label: 'Turn off for this archive', go: function () {
        var fd = new FormData(); fd.append('enabled', '0'); fd.append('below_mai', s.below_mai); fd.append('fund_to_mai', s.fund_to_mai);
        fetch(api(a, '/settings'), { method: 'POST', body: fd }).then(close, close);
      } },
      { label: 'Not now', go: function () {
        fetch(api(a, '/snooze'), { method: 'POST', body: new FormData() }).then(close, close);
      } },
      { label: 'Ask for top-up', primary: true, go: function (b) { file(a, c, b, err); } }
    ]);
    dlg.showModal();
  }

  function file(a, c, button, err) {
    var ask = c.ask, fd = new FormData();
    fd.append('kind', ask.kind); fd.append('target', ask.target); fd.append('amount', ask.amount);
    fd.append('params', JSON.stringify(ask.params));
    fd.append('label', ask.label); fd.append('description', ask.description);
    if (c.identity) fd.append('identity', c.identity);
    button.disabled = true;
    var go = fetch('/api/archives/' + encodeURIComponent(a) + '/requests', { method: 'POST', body: fd }).then(parse)
      .then(function (r) {
        if (!r.ok) { err.textContent = r.j.error || 'not filed'; err.hidden = false; button.disabled = false; return; }
        showFiled(a, r.j);
      }, function () { err.textContent = 'the room did not answer: nothing is known to be filed'; err.hidden = false; button.disabled = false; });
    if (window.busy && window.busy.wrap) window.busy.wrap(button, go);
  }

  function showFiled(a, entry) {
    var form = sheet('Top-up asked for');
    var dl = el('dl', 'topup-facts');
    row(dl, 'request', entry.uuid, true);
    row(dl, 'filed', entry.filed_at || 'now', true);
    var st = el('dd', 'mono', entry.anchor === 'pending' ? 'anchoring (the foot bar counts it down)' : 'pending');
    dl.appendChild(el('dt', 'faint', 'status')); dl.appendChild(st);
    var bal = el('dd', 'mono', '…');
    dl.appendChild(el('dt', 'faint', 'balance')); dl.appendChild(bal);
    form.appendChild(dl);
    var note = el('p', 'note', 'The custodian’s answer is read back here every minute while this is open, and is ' +
      'kept with your requests, under Waiting on the front page.');
    form.appendChild(note);
    actions(form, [{ label: 'Close', primary: true, go: close }]);
    dlg.showModal();
    // The request's OWN status, read back from the request book (GET …/requests), decides what is said: a
    // balance back above the threshold is shown, but never taken for the custodian's answer.
    function settle(text, why) {
      st.textContent = text;
      note.textContent = why;
      clearInterval(readback); readback = null;
    }
    function balance() {
      return fetch(api(a, '?fresh=1')).then(parse).then(function (r) {
        if (!r.ok || !r.j) return null;
        if (r.j.balance) bal.textContent = r.j.balance.mai + ' MAI';
        return r.j;
      }).catch(function () { return null; });
    }
    function tick() {
      fetch('/api/archives/' + encodeURIComponent(a) + '/requests').then(parse).then(function (r) {
        if (!r.ok || !Array.isArray(r.j)) return balance();
        var e = r.j.find(function (x) { return x && x.uuid === entry.uuid; });
        if (!e || e.status_source !== 'live') return balance();   // not anchored or not read yet: keep waiting
        var answer = e.response ? ' — ' + e.response : '';
        var sent = e.result && typeof e.result.sent === 'number' ? e.result.sent : null;
        if (e.status === 'done') {
          return balance().then(function () {
            settle('done' + answer, sent ? 'Topped up: the custodian sent ' + mai(sent) + ' MAI. The balance above ' +
              'is read from the chain.' : 'Done. The balance above is read from the chain.');
          });
        }
        if (e.settled && e.status !== 'answered') {
          // a console Fund then Close leaves a request `closed`, not `done`: whether it was funded is read from the
          // balance, read AFTER the request was seen settled
          return balance().then(function (c) {
            var up = c && c.state === 'ok' && c.balance;
            settle(e.status + answer, up
              ? 'The custodian ' + e.status + ' the request, and this identity now holds ' + c.balance.mai +
                ' MAI, back above the level that starts an ask.'
              : 'The custodian ' + e.status + ' the request, and the balance is still low. Their answer is with ' +
                'your requests, under Waiting on the front page.');
          });
        }
        st.textContent = (e.status || 'pending') + answer;
        return balance();
      }).catch(function () {});
    }
    readback = setInterval(tick, READBACK_MS);
    tick();
  }

  // `fresh`: read now. `kept`: a page that opens shows what the room last read, and asks only when that no longer stands
  function check(fresh, kept) {
    var a = archiveOf();
    if (!a || (dlg && dlg.open && !fresh)) return;
    fetch(api(a, fresh ? '?fresh=1' : kept ? '?kept=1' : '')).then(parse).then(function (r) {
      if (!r.ok || !r.j) return;
      var c = r.j;
      if (c.state !== 'low' || !c.ask || !c.balance) { if (fresh && dlg && !readback) close(); return; }
      if (shownFor[a] && !fresh) return;            // once per page per archive; "Not now" snoozes it for a day
      shownFor[a] = true;
      showLow(a, c);
    }).catch(function () {});
  }

  function start() { setTimeout(function () { check(false, true); }, 4000); }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start); else start();
  // no timer: the balance moves when something is paid from it, and then it is read
  window.addEventListener('rr-archive', function () { check(false, true); });
  window.addEventListener('rr-landed', function () { check(false); });
  window.rrTopUp = { check: check };
})();
