/* "Try mnembyte" (readingroom/mnembyte_offer.py, hosting design §1a): one box, drawn on the home and in the drafts
 * page's "where should this go?" step. The server decides whether it shows (`view.show`) and builds the link; this
 * only draws it. The button OPENS mnembyte.net in a new tab, with no referrer and nothing about the person in the
 * address. "Not now" and "I have an invite" are kept in the room's own working state, not in any book. */
(function () {
  function el(tag, attrs, kids) {
    var n = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === 'text') n.textContent = attrs[k]; else n.setAttribute(k, attrs[k]);
    });
    (kids || []).forEach(function (k) { n.appendChild(typeof k === 'string' ? document.createTextNode(k) : k); });
    return n;
  }

  function post(path, field, value) {
    var fd = new FormData();
    fd.append(field, value ? 'true' : 'false');
    return fetch(path, { method: 'POST', body: fd, credentials: 'same-origin' })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .catch(function (e) { return { ok: false, j: { error: String(e) } }; });
  }

  function render(host, view, opts) {
    opts = opts || {};
    host.textContent = '';
    if (!view) { host.hidden = true; return; }
    if (!view.show) {
      // a "not now" made on this page leaves a way back; one from an earlier visit leaves nothing
      if (view.dismissed && opts.justDismissed) {
        var again = el('button', { type: 'button', class: 'linkish', text: 'Show it again' });
        again.addEventListener('click', function () {
          post('/api/mnembyte-offer/dismiss', 'dismissed', false).then(function (r) {
            if (r.ok) render(host, Object.assign({}, r.j, { show: true }), opts);
          });
        });
        host.appendChild(el('p', { class: 'note' }, ['Not now: mnembyte will not be offered here again. ', again]));
        host.hidden = false;
      } else {
        host.hidden = true;
      }
      return;
    }
    var go = el('a', { class: 'btn', href: view.url, target: '_blank', rel: 'noopener noreferrer',
                       'data-mnembyte': view.has_invite ? 'signup' : 'waitlist', text: view.button });
    var invite = el('button', { type: 'button', class: 'linkish',
                                text: view.has_invite ? 'No invite yet' : 'I have an invite' });
    invite.addEventListener('click', function () {
      post('/api/mnembyte-offer/invite', 'has_invite', !view.has_invite).then(function (r) {
        if (r.ok) render(host, Object.assign({}, r.j, { show: true }), opts);
      });
    });
    var later = el('button', { type: 'button', class: 'linkish', text: 'Not now' });
    later.addEventListener('click', function () {
      post('/api/mnembyte-offer/dismiss', 'dismissed', true).then(function (r) {
        if (r.ok) render(host, r.j, Object.assign({}, opts, { justDismissed: true }));
      });
    });
    var hint = view.has_invite
      ? 'Sign up from the link in your invite mail; this opens mnembyte.net’s sign-up page.'
      : 'mnembyte is invite-only for now: this opens mnembyte.net, where you can join the waiting list.';
    host.appendChild(el('div', { class: 'mb-offer', role: 'region', 'aria-label': 'Try mnembyte' }, [
      el('p', { class: 'mb-offer-text', text: view.text }),
      el('p', { class: 'mb-offer-actions' }, [go, ' ', invite, ' · ', later]),
      el('p', { class: 'note', text: hint + ' The room makes no account and sends nothing about you.' })
    ]));
    host.hidden = false;
  }

  // the "where should this go?" step asks the room itself; the home's offer rides on its holdings
  function load(host, where) {
    return fetch('/api/mnembyte-offer?where=' + encodeURIComponent(where || 'save'), { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (v) { render(host, v); })
      .catch(function () { host.hidden = true; });
  }

  window.rrMnembyteOffer = { render: render, load: load };
})();
