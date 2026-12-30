// machine_mail.js — this machine's mailbox (readingroom/machine_mail.py). On the home page: ONE question for an archive
// where this machine has no mailbox or no inbox processing, answered by "Set it up" or "Not on this machine". On "Me and
// my machines": the mailbox, the machines it can find by their directory label, trust, and writing to one. Names, labels
// and reasons are other people's words: always text, never markup.
(function () {
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function api(path, opts) {
    return fetch(path, opts).then(function (r) { return r.text().then(function (t) { var j; try { j = JSON.parse(t); } catch (e) { j = { error: t || ('HTTP ' + r.status) }; } return { ok: r.ok, j: j }; }); })
      .catch(function (e) { return { ok: false, j: { error: String((e && e.message) || e) } }; });
  }
  function post(path, fields, headers) {
    var fd = new FormData(); Object.keys(fields).forEach(function (k) { fd.append(k, fields[k]); });
    return api(path, { method: 'POST', body: fd, headers: headers || {} });
  }
  function base(a) { return '/api/archives/' + encodeURIComponent(a); }
  function button(text, fn) { var b = el('button', '', text); b.type = 'button'; b.addEventListener('click', fn); return b; }
  function check(text, on) {
    var d = el('div', ''), l = el('label', ''), c = el('input'); c.type = 'checkbox'; c.checked = on;
    l.appendChild(c); l.appendChild(el('span', '', ' ' + text)); d.appendChild(l); return { row: d, box: c };
  }
  function row() { var d = el('div', 'btn-row'); Array.prototype.forEach.call(arguments, function (n) { d.appendChild(n); }); return d; }

  function mount(box, options) {
    var turn = 0, now = null, full = !!(options && options.full);
    function mine(a) { return now === a; }
    function load(a) {
      var t = ++turn; now = a; box.hidden = true; box.textContent = '';
      return api(base(a) + '/machine-mail').then(function (r) {
        if (!mine(a) || t !== turn) return;          // a later choice, of this archive or another, draws instead
        if (!r.ok) { if (full) { box.appendChild(el('p', 'danger', r.j.error || 'the mailbox could not be read')); box.hidden = false; } return r; }
        if (full) mailBook(a);
        if (r.j.configured && full) mailbox(a, r.j);
        if (r.j.ask || (full && !r.j.configured && !r.j.why)) question(a, r.j);
        else if (full && r.j.why) box.appendChild(el('p', 'note', r.j.why));
        box.hidden = !box.childNodes.length;
        return r;
      });
    }

    // THE MAIL BOOK (mail_book.py): one book this person's machines share. What would be asked is shown first; only the
    // person's yes to exactly that files it with the custodian.
    function mailBook(a) {
      var part = el('div', ''), out = el('p', 'note mono'), url = base(a) + '/mail-book';
      box.insertBefore(part, box.firstChild);
      function ask(fields) {
        out.textContent = '';
        post(url + '/plan', fields).then(function (r) {
          if (!mine(a)) return;
          if (!r.ok) { out.textContent = r.j.error || 'not asked'; return; }
          if (r.j.held && window.confirm('This identity can already open ' + (r.j.label || 'that book') + '\n' + r.j.target + '\n\nUse it as the mail book of your machines? Every message goes there.')) {
            post(url + '/use', { book: r.j.target }).then(function (u) { if (!mine(a)) return; if (u.ok) load(a); else out.textContent = u.j.error; });
            return;
          }
          if (!window.confirm('Acting as ' + r.j.identity + ', ' + r.j.does + '?\n\nThis files one request, signed by this identity.')) return;
          out.textContent = 'asking…';
          post(url + '/file', Object.assign({ digest: r.j.digest }, fields)).then(function (f) { if (!mine(a)) return; if (f.ok) draw(true); else out.textContent = f.j.error || 'not asked'; });
        });
      }
      function forget(s) {
        return button('Forget this request', function () {
          if (!window.confirm('Stop waiting for request ' + s.ask.uuid + '?\n\nIt is not withdrawn: your custodian may still answer it, and asking for the same thing again could then make it twice.')) return;
          post(url + '/forget', { uuid: s.ask.uuid }).then(function (r) { if (!mine(a)) return; if (r.ok) draw(false); else out.textContent = r.j.error; });
        });
      }
      function draw(fresh) {
        if (fresh) out.textContent = 'reading your mail…';      // a yes opens the book only once its key is collected
        (fresh ? post(base(a) + '/mailbox/apply', {}) : Promise.resolve()).then(function (m) {
          var bad = m && (m.ok ? (m.j.collected || {}).error : m.j.error);
          return api(url + (fresh ? '?fresh=1' : '')).then(function (r) { r.mail = bad; return r; });
        }).then(function (r) {
          if (!mine(a)) return;
          out.textContent = r.mail ? 'your mail could not be read fully, so a new answer may be missing: ' + r.mail : '';
          if (fresh && r.ok && r.j.state === 'ready' && !r.j.ask) { load(a); return; }     // the mailbox below now uses it
          part.textContent = ''; part.appendChild(el('div', 'eyebrow', 'mail book'));
          if (!r.ok) { part.appendChild(el('p', 'danger', r.j.error || 'the mail book could not be read')); return; }
          var s = r.j, st = (s.request || {}).status, why = (s.request || {}).why;   // no `request` unless asked fresh
          if (s.state === 'ready') {
            part.appendChild(el('p', 'note', 'Your machines share this book for mail. On another machine, enter its id here:'));
            part.appendChild(el('p', 'mono', s.book));
            if (s.opened) {
              part.appendChild(el('p', 'note', 'The other book you asked for has opened: ' + s.opened + '. This one stays in use until you change.'));
              part.appendChild(row(button('Use the other book', function () { post(url + '/use', { book: s.opened }).then(function (u) { if (!mine(a)) return; if (u.ok) load(a); else out.textContent = u.j.error; }); }), forget(s)));
            } else if (s.ask) {
              part.appendChild(el('p', 'note', 'You also asked for ' + (s.ask.kind === 'create_book' ? 'a new mail book' : 'a seat on ' + s.ask.target) + (st ? ': ' + st + (why ? ' (' + why + ')' : '') : '') + '. This book stays in use.'));
              part.appendChild(row(button('Check now', function () { draw(true); }), forget(s)));
            }
            part.appendChild(out);
            return;
          }
          if (s.state === 'asked') {
            part.appendChild(el('p', 'note', st === 'not filed' ? 'Your last request was cut off and never reached your custodian. You can ask again.'
              : st === 'closed' || st === 'answered' ? 'Your custodian answered' + (why ? ': ' + why : '.') + ' If that is a yes, the book opens here once its key arrives.'
              : s.can_ask ? 'Your custodian answered without granting this' + (why ? ': ' + why : '.')
              : st === 'unsure' ? 'Your last request was cut off, and it may have been filed. Check again in a few minutes.'
              : st === 'done' ? 'Approved' + (why ? ' (' + why.split('\n')[0] + ')' : '') + '. The book opens here once its key arrives.' : 'Asked your custodian. It opens here once they approve.'));
            if (!s.can_ask || st === 'closed' || st === 'answered') part.appendChild(row(button(fresh ? 'Check again' : 'Check now', function () { draw(true); }), forget(s)));
            if (!s.can_ask) { part.appendChild(out); return; }
          } else part.appendChild(el('p', 'note', 'Let this machine talk to your other machines, each with its own address, through one book that holds only their mail.'));
          var home = el('input', 'mono'), homes = el('datalist'), code = el('input', 'mono');
          homes.id = 'mm-homes'; home.setAttribute('list', 'mm-homes'); home.placeholder = '/namespace or project id';
          home.setAttribute('aria-label', 'the namespace or project the new mail book belongs to');
          code.placeholder = 'id of the mail book'; code.value = s.suggested || ''; code.setAttribute('aria-label', 'id of the mail book another machine set up');
          function offer(v) { var o = el('option'); o.value = v; homes.appendChild(o); }
          api('/api/requests/vocabulary?archive=' + encodeURIComponent(a)).then(function (v) { ((v.ok && v.j.namespaces) || []).forEach(offer); });
          api(base(a) + '/holdings').then(function (h) { ((h.ok && h.j.projects) || []).forEach(function (p) { if (p.project_id) offer(p.project_id); }); });
          part.appendChild(el('p', '', 'First machine: where should the new book belong?')); part.appendChild(home); part.appendChild(homes);
          part.appendChild(row(button('Ask for a mail book', function () { var h = home.value.trim(); ask(h.charAt(0) === '/' ? { namespace: h } : { project_id: h }); })));
          part.appendChild(el('p', '', 'Another machine already has one:')); part.appendChild(code);
          part.appendChild(row(button('Ask to join it', function () { ask({ book: code.value.trim() }); })));
          part.appendChild(out);
        });
      }
      draw(false);
    }

    function question(a, s) {
      var want = s.suggested || s, name = el('input', 'mono'), out = el('p', 'note mono');
      box.appendChild(el('strong', '', s.configured ? 'Inbox processing is off on this machine.' : s.moving ? 'Move this mailbox to the mail book.' : 'This machine has no mailbox in ' + a + '.'));
      box.appendChild(el('p', 'note', s.configured ? 'Mail to ' + s.name + ' is kept until something reads it.'
        : s.moving ? 'Its name can stay the same.' : 'Your other machines cannot reach it. Give it a name they can find it by.'));
      name.value = want.name || ''; name.maxLength = 32; name.placeholder = 'laptop'; name.disabled = s.configured;
      name.setAttribute('aria-label', 'this machine’s name');
      var main = check('main machine: also takes the requests and email sent to you', !!want.main);
      var proc = check('process its inbox every 2 hours', true);
      box.appendChild(name); box.appendChild(main.row); box.appendChild(proc.row);
      if (want.machines && want.machines.length) box.appendChild(el('p', 'note', 'Already here: ' + want.machines.join(', ')));
      function setUp(reuse, leave) {
        out.textContent = 'reading the target…';
        var b = base(a) + '/books/' + encodeURIComponent(want.book);
        api(b + '/target-card').then(function (c) {
          if (!mine(a)) return;
          if (!c.ok) { out.textContent = c.j.error || 'no target card'; return; }
          if (!window.confirm((c.j.markdown || '') + '\n\nStage the mailbox of "' + name.value + '" here? Nothing is pushed until you review it.')) { out.textContent = ''; return; }
          post(b + '/machine-mail/setup', { name: name.value.trim(), main: main.box.checked ? '1' : '0', leave: leave ? '1' : '0', processing: proc.box.checked ? '1' : '0', reuse: reuse ? '1' : '0' },
            { 'X-Mnem-Target': c.j.fingerprint }).then(function (r) {
            if (!mine(a)) return;
            if (!r.ok) {
              out.textContent = r.j.error || 'not set up';
              if (/\(reuse\)/.test(r.j.error || '')) out.appendChild(button('It is that machine', function () { setUp(true, leave); }));
              if (/\(leave\)/.test(r.j.error || '')) out.appendChild(button('Leave them behind', function () { setUp(reuse, true); }));
              return;
            }
            box.textContent = '';
            box.appendChild(el('p', '', r.j.reviews.length ? 'The mailbox of ' + r.j.name + ' is staged. It works once you push it.' : r.j.name + ' is set up.'));
            r.j.reviews.forEach(function (u) { var l = el('a', 'btn', 'Review and push'); l.href = u; box.appendChild(l); });
          });
        });
      }
      var go = button(s.moving ? 'Move it' : 'Set it up', function () { setUp(false, false); });
      if (want.main == null) {                 // what is shown is what is saved: wait for the answer
        go.disabled = main.box.disabled = true;
        api(base(a) + '/machine-mail?main=1').then(function (r) {
          if (!mine(a)) return;
          go.disabled = main.box.disabled = false;
          main.box.checked = !!(r.ok && r.j.suggested && r.j.suggested.main);
          if (!r.ok) out.textContent = r.j.error || 'which machine is main could not be read';
        });
      }
      box.appendChild(row(go, s.moving ? button('Cancel', function () { load(a); }) : s.dismissed ? el('span') : button('Not on this machine', function () {
        post(base(a) + '/machine-mail/dismiss', {}).then(function (r) {
          if (!mine(a)) return;
          if (r.ok) load(a); else out.textContent = r.j.error || 'not saved';
        });
      })));
      box.appendChild(out);
    }

    function mailbox(a, s) {
      var out = el('p', 'note mono'), list = el('ul', 'mm-rows');
      list.style.listStyle = 'none'; list.style.padding = '0';
      box.appendChild(el('p', 'mono', s.name + ' · ' + (s.main ? 'main machine' : 'not the main machine')));
      if (s.mail_book && s.mail_book !== s.book) {
        box.appendChild(el('p', 'note', 'This mailbox is in another book. Moving it puts a new name card in the mail book; mail already received stays where it is, and each machine is trusted again there. Your other machines must move too: what they still send to the old book is no longer read here.'));
        box.appendChild(row(button('Move to the mail book', function () {
          this.disabled = true;
          question(a, { moving: true, suggested: { name: s.name, book: s.mail_book, main: s.main } });
        })));
      }
      function setting(text, key) {
        var c = check(text, !!s[key]);
        c.box.addEventListener('change', function () {
          var f = {}; f[key] = c.box.checked ? '1' : '0';
          post(base(a) + '/machine-mail/settings', f).then(function (r) { if (!mine(a)) return; if (!r.ok) c.box.checked = !c.box.checked; out.textContent = r.ok ? 'saved' : r.j.error; });
        });
        return c.row;
      }
      box.appendChild(setting('main machine: also takes the requests and email sent to you', 'main'));
      box.appendChild(setting('send messages to trusted machines without my review (each one is a permanent, signed push)', 'allow_push'));
      box.appendChild(el('div', 'eyebrow', 'machines')); box.appendChild(list); box.appendChild(out);
      var drafts = {};
      function peers(tries) {
        api(base(a) + '/machine-mail/peers').then(function (r) {
          if (!mine(a)) return;
          Array.prototype.forEach.call(list.querySelectorAll('textarea'), function (t) { drafts[t.dataset.to] = t.value; });
          if (list.contains(document.activeElement) && document.activeElement.tagName === 'TEXTAREA') {
            if (tries > 0) setTimeout(function () { if (mine(a)) peers(tries); }, 5000);     // never redraw under someone typing
            return;
          }
          list.textContent = '';
          if (!r.ok) { out.textContent = r.j.error; return; }
          r.j.machines.forEach(function (m) { list.appendChild(peer(a, m, out, drafts, function () { peers(0); })); });
          if (r.j.note) out.textContent = r.j.note;
          var self = r.j.machines.filter(function (m) { return m.this_machine; })[0];
          var twins = self ? r.j.machines.filter(function (m) { return !m.this_machine && m.address && m.address === self.address; }) : [];
          if (twins.length) {
            var w = el('li', 'note', 'This machine shares its address with ' + twins.map(function (m) { return m.name; }).join(', ') + ', so a signature cannot tell them apart. To give it one of its own, join this archive again on it as a new identity. '), j = el('a', 'hash', 'Join');
            j.href = '/join'; w.appendChild(j); list.appendChild(w);
          }
          if (!r.j.machines.some(function (m) { return m.this_machine; })) {
            var p = el('li', 'note', 'This machine’s card is not in the book yet, so nobody can write to it. If you just pushed it, look again in a minute. '), l = el('a', 'hash', 'Review and push');
            l.href = s.review; p.appendChild(l); list.insertBefore(p, list.firstChild);
          }
          if (r.j.checking && tries > 0) setTimeout(function () { if (mine(a)) peers(tries - 1); }, 5000);
        });
      }
      peers(8);
    }

    function peer(a, m, out, drafts, again) {
      var li = el('li', 'card');
      li.appendChild(el('strong', '', m.name + (m.this_machine ? ' (this machine)' : '')));
      li.appendChild(el('div', 'mono note', 'directory label: ' + (m.label ? (m.person ? m.person + '/' : '') + m.label : m.checking ? 'asking…' : 'none')));
      li.appendChild(el('div', 'mono note', m.address || 'no address on its card'));
      if (m.this_machine) return li;
      function untrust() {
        return button('Stop trusting', function () {
          post(base(a) + '/machine-mail/trust', { name: m.name, remove: '1' }).then(function (r) { if (r.ok) again(); else out.textContent = r.j.error; });
        });
      }
      if (!m.has_mailbox) {
        li.appendChild(el('div', 'note', (m.trusted ? 'Trusted. ' : '') + 'No mailbox in this book yet: set it up on that machine.'));
        if (m.trusted) li.appendChild(row(untrust()));
        return li;
      }
      if (!m.trusted) {
        if (m.address) li.appendChild(row(button('Trust this address', function () {
          if (!window.confirm('Accept mail signed by\n' + m.address + '\nas ' + m.name + '? Compare it with the address that machine shows.')) return;
          post(base(a) + '/machine-mail/trust', { name: m.name, address: m.address }).then(function (r) { if (r.ok) again(); else out.textContent = r.j.error; });
        })));
        return li;
      }
      if (m.address && m.trusted !== m.address) li.appendChild(el('div', 'danger', 'Its card now shows another address. Mail is accepted only from ' + m.trusted));
      var text = el('textarea'), send = button('Send', function () {
        send.disabled = true; out.textContent = 'sending…';
        post(base(a) + '/machine-mail/send', { to: m.name, body: text.value }).then(function (r) {
          send.disabled = false;
          if (!r.ok) { out.textContent = r.j.error; return; }
          text.value = ''; out.textContent = r.j.pushed ? 'sent' : 'staged, not sent: ';
          if (!r.j.pushed) { var l = el('a', 'hash', 'review and push'); l.href = r.j.review; out.appendChild(l); }
        });
      });
      text.rows = 2; text.dataset.to = m.name; text.value = drafts[m.name] || ''; text.maxLength = 20000; text.setAttribute('aria-label', 'message to ' + m.name);
      li.appendChild(text); li.appendChild(row(send, untrust()));
      return li;
    }
    return { load: load };
  }
  window.rrMachineMail = { mount: mount };
})();
