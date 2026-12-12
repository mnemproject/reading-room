// Services under their code book (namespaces design §4, §6 PR 3). The room draws what the custodian DELIVERED to your
// principal book: the status is the custodian's INTENT as of the copy's last change, not a health check, so the words
// are "running as of <time>" and never a claim that it is reachable. Every value is record-derived and goes in as text, never as markup.
(function () {
  function chip(text, cls) {
    var el = document.createElement('span');
    el.className = 'chip' + (cls ? ' ' + cls : ''); el.textContent = text;
    return el;
  }
  function when(t) {
    if (!t) return 'time not recorded';
    var d = new Date(t);
    return isNaN(d.getTime()) ? String(t) : d.toISOString().replace('T', ' ').replace(/:\d\d(\.\d+)?Z$/, 'Z');
  }
  // one service: [name] [status chip as of the last change] [endpoint link]
  function one(s) {
    var span = document.createElement('span'); span.className = 'service';
    var st = String(s.status || 'unknown');
    if (s.service) span.appendChild(document.createTextNode(String(s.service) + ' '));
    var c = chip(st + ' as of ' + when(s.last_change), st === 'running' ? 'ok' : (st === 'stopped' || st === 'retired' ? 'warn' : 'pending'));
    c.title = 'what the custodian intends, as of the last change to this copy; the room does not check that it answers';
    span.appendChild(c);
    // the server keeps only http(s) endpoints; the check is repeated here because the link is the one place a record
    // becomes an address
    if (s.endpoint && /^https?:\/\//i.test(s.endpoint)) {
      var a = document.createElement('a'); a.className = 'hash'; a.href = s.endpoint; a.target = '_blank';
      a.rel = 'noopener noreferrer'; a.textContent = String(s.endpoint).replace(/^https?:\/\//i, '');
      span.appendChild(document.createTextNode(' ')); span.appendChild(a);
    }
    return span;
  }
  // the services of one book row, as a block of spans (empty when none)
  function list(book) {
    var host = document.createElement('span'); host.className = 'services';
    (book.services || []).forEach(function (s) {
      if (host.firstChild) host.appendChild(document.createElement('br'));
      host.appendChild(one(s));
    });
    if (book.services_known === false) host.appendChild(chip('services not read', 'warn'));
    return host;
  }
  window.rrServices = { one: one, list: list };
})();
