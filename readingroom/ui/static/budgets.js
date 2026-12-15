// budgets.js — this machine's token budgets (readingroom/budgets.py). The person types, reads the exact text back, approves.
// Settings on this machine only: nothing is sent to the chain or to anyone.
(function () {
  var A = window.BG.archive, base = '/api/archives/' + encodeURIComponent(A) + '/budgets';
  var $ = function (id) { return document.getElementById(id); };
  var shown = null;
  function fail(msg) { var e = $('bg-error'); e.textContent = msg || ''; e.hidden = !msg; }
  function call(path, body) {
    return fetch(base + path, body === undefined ? {} : {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
    }).then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.error || r.status); return j; }); });
  }
  function draft() {
    return {budget_5h_tokens: $('bg-5h').value, budget_week_tokens: $('bg-week').value, buffer_percent: $('bg-buffer').value};
  }
  function current(b) {
    $('bg-current').textContent = b ? 'Approved ' + b.approved_at + ': ' + b.budget_5h_tokens.toLocaleString() +
      ' tokens per 5 hours, ' + b.budget_week_tokens.toLocaleString() + ' per 7 days, buffer ' + b.buffer_percent + '%.'
      : 'No budgets approved on this machine for this archive yet.';
    if (b) { $('bg-5h').value = b.budget_5h_tokens; $('bg-week').value = b.budget_week_tokens; $('bg-buffer').value = b.buffer_percent; }
  }
  call('').then(function (j) { current(j.budgets); }, function (e) { fail(e.message); });
  $('bg-form').addEventListener('submit', function (ev) {
    ev.preventDefault(); fail(''); shown = null; $('bg-sheet').hidden = true;
    var d = draft();
    call('/preview', d).then(function (s) {
      shown = {draft: d, digest: s.digest};
      $('bg-text').textContent = s.text; $('bg-sheet').hidden = false;
    }, function (e) { fail(e.message); });
  });
  $('bg-approve').addEventListener('click', function () {
    if (!shown) return;
    call('/approve', {draft: shown.draft, digest: shown.digest, click: true}).then(function (j) {
      shown = null; $('bg-sheet').hidden = true; current(j.budgets);
    }, function (e) { fail(e.message); });
  });
})();
