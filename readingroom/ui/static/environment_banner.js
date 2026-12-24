// environment_banner.js — the reminder line (readingroom/environment_check.py): one line in the foot bar for each
// environment with no scheduled task yet, or one line when the machine has none. Information only: it never blocks a
// page, it can be dismissed for this browser session, and a failed fetch shows nothing.
(function () {
  var box = document.getElementById('env-reminder');
  if (!box) return;
  fetch('/api/environments/status').then(function (r) { return r.ok ? r.json() : null; }).then(function (j) {
    if (!j || !j.reminders || !j.reminders.length) return;
    var key = 'env-reminder-dismissed:' + j.reminders.map(function (x) { return x.id; }).join(',');
    try { if (sessionStorage.getItem(key)) return; } catch (e) { /* storage off: show it */ }
    box.textContent = j.reminders[0].line + (j.reminders.length > 1 ? ' (+' + (j.reminders.length - 1) + ' more)' : '');
    box.title = box.textContent;             // the bar cuts a long line short: the whole of it is in the tooltip
    var x = document.createElement('button');
    x.type = 'button'; x.textContent = '×'; x.setAttribute('aria-label', 'dismiss this reminder');
    x.addEventListener('click', function () { box.hidden = true; try { sessionStorage.setItem(key, '1'); } catch (e) {} });
    box.appendChild(x);
    box.hidden = false;
  }).catch(function () { /* nothing to show */ });
})();
