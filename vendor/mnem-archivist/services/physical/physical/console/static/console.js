// Re-read the page every 30 s while it is visible, unless the person is typing in a form, signing in, or
// reading a confirmation sheet.
(function () {
  "use strict";
  var EVERY = 30000;
  function busy() {
    var a = document.activeElement;
    return a && (a.tagName === "INPUT" || a.tagName === "TEXTAREA");
  }
  // sign-in, a confirmation sheet and a sudo act's sheet (a wallet may be signing it) must not be reloaded
  var still = /^\/(soon|signin|acts)(\/|$)|^\/sudo\/[^\/]+\/[^\/]+/;
  // Home and a deployment keep themselves current in place (front.js)
  if (document.querySelector("[data-live]") || location.pathname === "/new") return;
  setInterval(function () {
    if (document.visibilityState === "visible" && !busy() && !still.test(location.pathname)) {
      var url = new URL(location.href);
      url.searchParams.delete("notice");
      url.searchParams.delete("refresh");
      location.replace(url.toString());
    }
  }, EVERY);
})();

// This page's own half of a sign-in. The session cookie also reaches every other program on 127.0.0.1 that this browser
// visits (cookies ignore the port); this value stays in the storage of this address and port. Confirm sends both.
(function () {
  "use strict";
  var NAME = "archivist-page-key";
  window.MnemPageKey = {
    get: function () { try { return localStorage.getItem(NAME) || ""; } catch (err) { return ""; } },
    keep: function (v) { try { localStorage.setItem(NAME, v || ""); } catch (err) { /* then Confirm says to sign in */ } }
  };
  if (!document.addEventListener) return;
  document.addEventListener("submit", function (ev) {
    var f = ev.target;
    if (!f || !/^\/acts\/([^\/]+\/confirm|(check|automatic-off|auto-pause-off|auto-pause-wake)\/[^\/]+|finish\/[^\/]+\/[^\/]+\/[^\/]+|check-updates)$/.test(f.getAttribute("action") || "")) return;
    var i = f.querySelector('input[name="page_key"]');
    if (!i) { i = document.createElement("input"); i.type = "hidden"; i.name = "page_key"; f.appendChild(i); }
    i.value = window.MnemPageKey.get();
  });
})();

// The header's sign-in state. The session cookie is scoped to /acts/ (so it never reaches another app on
// 127.0.0.1), which means only pages under /acts/ are rendered knowing who is signed in; every other page
// asks /acts/whoami, which does not count as activity for the 12-hour idle limit.
(function () {
  "use strict";
  var inEl = document.getElementById("who-in"), outEl = document.getElementById("who-out");
  var linkOut = document.getElementById("link-out"), lookOnly = document.getElementById("look-only");
  if (!(inEl && outEl || linkOut) || /^\/acts\//.test(location.pathname)) return;
  fetch("/acts/whoami", { credentials: "same-origin", cache: "no-store" })
    .then(function (r) { return r.ok ? r.json() : {}; })
    .then(function (j) {
      // looking only: no session, or one this page cannot confirm with (its half was cleared from the browser)
      if (lookOnly) lookOnly.hidden = !!((j.local || j.address) && window.MnemPageKey.get());
      if (linkOut) linkOut.hidden = !j.local;
      if (!j.address || !inEl || !outEl) return;
      var a = document.getElementById("who-addr");
      a.textContent = j.address.length > 14 ? j.address.slice(0, 6) + "\u2026" + j.address.slice(-6) : j.address;
      a.title = j.address;
      inEl.hidden = false; outEl.hidden = true;
      // controls only the custodian may use appear for that identity alone (the server refuses everyone else too)
      Array.prototype.forEach.call(document.querySelectorAll(".custodian-only"), function (f) {
        if ((f.getAttribute("data-custodian") || "").split(" ").indexOf(j.address) >= 0) f.hidden = false;
      });
    })
    .catch(function () {});
})();

// Wallet sign-in (docs/chain-console-plan.md, F2.1). Any Polkadot-style browser wallet works: mnempass,
// Talisman, polkadot{.js}, SubWallet … — whichever holds the address. The console issues a one-time text;
// the wallet signs it (the person approves in its popup); the console checks the signature itself and sets
// its session cookie. This script only carries the text and the signature: it never sees a key.
(function () {
  "use strict";
  var PREFERRED = ["mnempass"];          // asked first when several wallets hold the same address
  var APP = "Archivist console";
  // the Sudo tab's sheet finds the wallet that holds the sudo address the same way (function declarations hoist)
  window.MnemWallet = { walletFor: walletFor, accountId: accountId };
  var buttons = document.querySelectorAll("button[data-signin]");
  if (!buttons.length) return;
  var meta = document.querySelector('meta[name="csrf"]');
  var csrf = meta ? meta.getAttribute("content") : "";
  var status = document.getElementById("signin-status");

  function say(text, kind) {
    if (!status) return;
    status.textContent = text;
    status.dataset.kind = kind || "";
    status.hidden = !text;
    // the person clicked a row far down the table: bring the answer into view, every time
    if (text && status.scrollIntoView) status.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }

  function post(url, fields) {
    var body = new URLSearchParams();
    body.set("csrf", csrf);
    Object.keys(fields).forEach(function (k) { body.set(k, fields[k]); });
    return fetch(url, { method: "POST", body: body, credentials: "same-origin", cache: "no-store" })
      .then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (j) {
          if (!r.ok) throw new Error(j.error || ("the console answered " + r.status));
          return j;
        });
      });
  }

  // ss58 → the 32-byte account id, so one key matches whatever network prefix a wallet shows it with.
  var B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
  function accountId(addr) {
    if (typeof addr !== "string" || !addr) return null;
    var bytes = [0];
    for (var i = 0; i < (addr || "").length; i++) {
      var v = B58.indexOf(addr[i]);
      if (v < 0) return null;
      var carry = v;
      for (var j = 0; j < bytes.length; j++) { carry += bytes[j] * 58; bytes[j] = carry & 255; carry >>= 8; }
      while (carry) { bytes.push(carry & 255); carry >>= 8; }
    }
    for (var k = 0; k < addr.length && addr[k] === "1"; k++) bytes.push(0);
    bytes.reverse();
    var skip = bytes[0] < 64 ? 1 : 2;                    // a one- or two-byte network prefix
    if (bytes.length !== skip + 32 + 2) return null;      // prefix + key + 2-byte checksum
    return bytes.slice(skip, skip + 32).join(",");
  }

  // Wallets inject themselves at document_start; give them a moment to appear.
  function wallets() {
    var waited = 0;
    return new Promise(function (ok) {
      (function look() {
        var names = Object.keys(window.injectedWeb3 || {});
        if (names.length || waited >= 3000) return ok(names);
        waited += 100;
        setTimeout(look, 100);
      })();
    }).then(function (names) {
      return names.sort(function (a, b) {
        return (PREFERRED.indexOf(a) < 0 ? 99 : PREFERRED.indexOf(a)) - (PREFERRED.indexOf(b) < 0 ? 99 : PREFERRED.indexOf(b));
      });
    });
  }

  // The first wallet (in order) that holds the address: {name, api, address as that wallet writes it}.
  function walletFor(address) {
    var want = accountId(address);
    if (!want) return Promise.reject(new Error("this address cannot be read as an ss58 address"));
    return wallets().then(function (names) {
      if (!names.length) throw new Error("no browser wallet is in this browser (mnempass, Talisman, polkadot{.js}, SubWallet …)");
      var i = 0;
      function next() {
        if (i >= names.length) throw new Error("none of this browser's wallets (" + names.join(", ") + ") holds " + address);
        var name = names[i++];
        var inj = window.injectedWeb3[name];
        if (!inj || typeof inj.enable !== "function") return next();
        // a wallet that never answers (its popup left open, or broken) is given up after a minute
        var late = new Promise(function (_, no) { setTimeout(function () { no(new Error("no answer")); }, 60000); });
        return Promise.race([Promise.resolve().then(function () { return inj.enable(APP); }), late])
          .then(function (api) {
            if (!api || !api.accounts || typeof api.accounts.get !== "function") return next();
            return Promise.race([Promise.resolve().then(function () { return api.accounts.get(); }), late])
              .then(function (accs) {
                var hit = (accs || []).filter(function (a) { return a && accountId(a.address) === want; })[0];
                return hit ? { name: name, api: api, address: hit.address } : next();
              }, function () { return next(); });
          }, function () { return next(); });            // a wallet the person declined: try the next
      }
      return next();
    });
  }

  function signIn(address) {
    var challenge, w;
    say("Looking for a browser wallet that holds this address…");
    return walletFor(address)
      .then(function (found) { w = found; say("Asking the console for a sign-in text…");
                               return post("/acts/signin/challenge", { address: address }); })
      .then(function (c) {
        challenge = c;
        say("Approve the sign-in in " + w.name + "…");
        return w.api.signer.signRaw({ address: w.address, data: challenge.message, type: "bytes" });
      })
      .then(function (res) {
        return post("/acts/signin/verify", { nonce: challenge.nonce, address: address, signature: res.signature });
      })
      .then(function (j) { window.MnemPageKey.keep(j.page_key); say("Signed in."); location.assign(back()); })
      .catch(function (e) { say("Not signed in: " + ((e && e.message) || e), "error"); });
  }

  // where to go afterwards: a path on this console only (never another origin, never "//host")
  function back() {
    var next = new URLSearchParams(location.search).get("next") || "";
    return /^\/(?![\/\\])[A-Za-z0-9\/_\-]*$/.test(next) ? next : "/chains";
  }

  Array.prototype.forEach.call(buttons, function (b) {
    b.addEventListener("click", function () { signIn(b.getAttribute("data-signin")); });
  });
})();

// A sudo act's sheet (decision 11, SU2): sign THIS act with the browser wallet that holds the chain's sudo address
// (mnempass first). The console checks the act again, claims it and builds the payload; the wallet signs it with
// signPayload (the person approves in its popup); the console checks the signature against the payload and the sudo
// address before it submits. The words are never asked for here: `arann sudo sign` is the terminal's way.
(function () {
  "use strict";
  var box = document.getElementById("sudo-sign");
  var button = document.getElementById("sudo-sign-button");
  var meta = document.querySelector('meta[name="csrf"]');
  if (!box || !button || !meta || !window.MnemWallet) return;
  var dep = box.getAttribute("data-dep"), id = box.getAttribute("data-id"), signer = box.getAttribute("data-signer");
  var csrf = meta.getAttribute("content");
  var status = document.getElementById("sudo-status");
  var base = "/acts/sudo/" + encodeURIComponent(dep) + "/" + encodeURIComponent(id) + "/";
  function say(text, kind) {
    if (!status) return;
    status.textContent = text; status.dataset.kind = kind || ""; status.hidden = !text;
  }
  function post(verb, fields) {
    var body = new URLSearchParams();
    body.set("csrf", csrf); body.set("page_key", window.MnemPageKey.get());
    Object.keys(fields).forEach(function (k) { body.set(k, fields[k]); });
    return fetch(base + verb, { method: "POST", body: body, credentials: "same-origin", cache: "no-store" })
      .then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (j) {
          if (r.status === 403 && j.signin) location.assign(j.signin);   // sign in, then back to this sheet
          if (!r.ok) throw new Error(j.error || ("the console answered " + r.status));
          return j;
        });
      });
  }
  button.addEventListener("click", function () {
    var w, prep;
    button.disabled = true;
    say("Looking for a browser wallet that holds the sudo address…");
    window.MnemWallet.walletFor(signer)
      .then(function (found) { w = found; say("Checking the act and building it…"); return post("prepare", {}); })
      .then(function (p) {
        prep = p;
        say("Approve it in " + w.name + ". It shows the call; the Archivist checks your signature before it is sent.");
        return w.api.signer.signPayload(Object.assign({}, p.extension, { address: w.address }))
          .then(null, function (err) {               // declined or failed in the wallet: the act goes back to parked
            return post("release", { claim: p.claim }).then(function () { throw err; }, function () { throw err; });
          });
      })
      .then(function (res) {
        say("Checking the signature and sending it…");
        return post("submit", { signature: res.signature, nonce: String(prep.nonce), claim: prep.claim });
      })
      .then(function (out) {
        if (out.status === "signed") say("Signed: " + out.tx_hash + " in block " + out.block + ".");
        else if (out.status === "unknown") say("Sent, but no answer came back: " + out.error + ".", "error");
        else say("Failed on chain: " + (out.error || "unknown") + ". The act is marked failed.", "error");
        setTimeout(function () { location.replace(location.pathname); }, 4000);
      })
      .catch(function (e) {
        say("Not signed: " + ((e && e.message) || e), "error");
        button.disabled = false;
      });
  });
})();

// Copy buttons beside a terminal command, also in parts of a page that arrive later.
(function () {
  "use strict";
  if (!document.addEventListener) return;
  document.addEventListener("click", function (ev) {
    var b = ev.target && ev.target.closest && ev.target.closest("button[data-copy]");
    if (!b || !navigator.clipboard || !navigator.clipboard.writeText) return;
    navigator.clipboard.writeText(b.getAttribute("data-copy")).then(function () { b.textContent = "Copied"; },
                                                                  function () { b.textContent = "Select and copy"; });
  });
})();

// A sheet's Confirm runs once: a second click (the browser would drop the first response) is not sent.
(function () {
  "use strict";
  if (!document.addEventListener) return;
  document.addEventListener("submit", function (ev) {
    var f = ev.target;
    if (!f || !/\/acts\/[^\/]+\/confirm$/.test(f.getAttribute("action") || "")) return;
    setTimeout(function () {
      Array.prototype.forEach.call(f.querySelectorAll("button"), function (b) { b.disabled = true; });
    }, 0);
  });
})();
