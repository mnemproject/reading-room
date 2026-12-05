// wallet.js — an identity whose chain key stays in a browser wallet (mnempass, polkadot.js or any other
// extension with the standard Polkadot `injectedWeb3` interface). docs/extension-identity-plan.md, E1 and E5.
//
// ONE FLOW, TWO DOORS. The identity switcher uses it to add a wallet identity to an archive this room holds; the
// join page uses it to join a NEW archive as one. The room asks for a challenge, the wallet signs it (the person
// approves in its popup), and the room checks the signature and records the identity — the wallet's secret never
// reaches the room. `connect(archive, box, done)` draws into `box` and calls `done(result)` once the identity is
// added (`result.identity` names it).
window.rrWallet = (function () {
  var APP = 'Reading Room';
  function node(tag, cls, text) {
    var n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n;
  }
  function shortAddr(a) { return a && a.length > 14 ? a.slice(0, 6) + '…' + a.slice(-4) : (a || ''); }
  function base(a) { return '/api/archives/' + encodeURIComponent(a) + '/identities'; }
  function post(url, fields) {
    var fd = new FormData();
    Object.keys(fields).forEach(function (k) { fd.append(k, fields[k]); });
    return fetch(url, { method: 'POST', body: fd }).then(function (r) {
      return r.json().then(function (j) { if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status)); return j; });
    });
  }
  function toHex(text) {
    var bytes = new TextEncoder().encode(text), out = '0x';
    for (var i = 0; i < bytes.length; i++) out += ('0' + bytes[i].toString(16)).slice(-2);
    return out;
  }
  // mnempass first; the rest by name
  function extensions() {
    var inj = window.injectedWeb3 || {};
    var names = Object.keys(inj);
    names.sort(function (x, y) { return (y === 'mnempass') - (x === 'mnempass') || x.localeCompare(y); });
    return names.map(function (n) { return { name: n, ext: inj[n] }; });
  }
  function say(box, text, dim) {
    var old = box.querySelector('.id-wallet-say'); if (old) old.remove();
    var n = node('div', (dim ? 'id-note-dim' : 'id-note') + ' id-wallet-say', text);
    box.appendChild(n);
    return n;
  }

  function connect(a, box, done) {
    box.textContent = '';
    var found = extensions();
    if (!found.length) {
      say(box, 'No browser wallet found on this page. Install mnempass, polkadot.js or another Polkadot-style ' +
        'extension in this browser, allow it on this site, and reload. The browser inside the Claude app has no ' +
        'extensions: open the room in your own browser.');
      return;
    }
    box.appendChild(node('div', 'id-pop-head', 'Choose a wallet'));
    found.forEach(function (f) {
      var b = node('button', 'id-row');
      b.type = 'button';
      b.appendChild(node('span', 'id-label', f.name));
      b.addEventListener('click', function () {
        box.textContent = '';
        say(box, 'Asking ' + f.name + ' — approve it in the wallet (look for its badge on the toolbar)…', true);
        Promise.resolve(f.ext.enable(APP)).then(function (api) {
          return Promise.resolve(api.accounts.get()).then(function (accounts) { return { api: api, accounts: accounts }; });
        }).then(function (got) { chooseAccount(a, box, f.name, got.api, got.accounts || [], done); })
          .catch(function (e) {
            box.textContent = '';
            say(box, f.name + ': ' + ((e && e.message) || e) + ' — if it was refused before, allow this site in ' +
                f.name + '’s website access settings and try again.');
          });
      });
      box.appendChild(b);
    });
  }

  function chooseAccount(a, box, source, api, accounts, done) {
    box.textContent = '';
    var usable = accounts.filter(function (x) { return x && x.address && (!x.type || x.type === 'sr25519'); });
    if (!usable.length) {
      say(box, source + ' offers no sr25519 account to this site' +
          (accounts.length ? ' (it offered ' + accounts.length + ' of another key type)' : '') +
          '. Create or import an sr25519 account in ' + source + ', or allow this site to see one.');
      return;
    }
    box.appendChild(node('div', 'id-pop-head', 'Choose an account in ' + source));
    usable.forEach(function (acc) {
      var b = node('button', 'id-row');
      b.type = 'button';
      if (window.seal) b.appendChild(window.seal.el(acc.address, { size: 14 }));
      b.appendChild(node('span', 'id-label', acc.name || shortAddr(acc.address)));
      b.appendChild(node('span', 'id-meta mono', shortAddr(acc.address)));
      b.addEventListener('click', function () {
        var label = prompt('A label for this identity in the Reading Room', (acc.name || 'wallet').slice(0, 40));
        if (label === null) return;
        b.disabled = true;
        say(box, 'Approve the sign-in in ' + source + '…', true);
        post(base(a) + '/extension/challenge', { address: acc.address }).then(function (c) {
          return api.signer.signRaw({ address: acc.address, data: toHex(c.challenge), type: 'bytes' })
            .then(function (res) {
              return post(base(a) + '/extension', { address: acc.address, label: label, source: source,
                                                     challenge: c.challenge, signature: res.signature });
            });
        }).then(function (r) { if (done) done(r); })
          .catch(function (e) { b.disabled = false; say(box, String((e && e.message) || e)); });
      });
      box.appendChild(b);
    });
  }

  return { connect: connect, extensions: extensions };
})();
