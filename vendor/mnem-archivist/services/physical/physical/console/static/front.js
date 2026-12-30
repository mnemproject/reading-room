// The Archivist page's Home and deployment screens: they stay current by themselves. The server sends the same parts it
// rendered the page with; only a part whose fingerprint changed is replaced, so the scroll position, the focused
// button and an opened Details stay where they were. Nothing here starts any work: every action is a form that opens a
// confirm sheet.
(function () {
  "use strict";
  var root = document.querySelector("[data-live]");
  if (!root) return;
  var BUSY = 2000, IDLE = 15000, say = document.getElementById("say"), said = null, misses = 0, timer = null, asking = false,
      printed = null, size = null, texts = {};

  // a message in the address is shown once: a reload must not show it again
  var here = new URL(location.href);
  if (here.searchParams.has("notice") || here.searchParams.has("refresh")) {
    here.searchParams.delete("notice"); here.searchParams.delete("refresh");
    history.replaceState(null, "", here.pathname + here.search + here.hash);
  }

  function parts() { return Array.prototype.slice.call(root.querySelectorAll("[data-part]")); }

  // what must not move when something above it grows: the part with the focus when it is in view, else the first
  // part whose top is in view
  function anchor() {
    var seen = parts().filter(function (p) {
      var r = p.getBoundingClientRect();
      return r.bottom > 0 && r.top < window.innerHeight;
    });
    return seen.filter(function (p) { return p.contains(document.activeElement); })[0] ||
           seen.filter(function (p) { return p.getBoundingClientRect().top >= 0; })[0] || seen[0] || null;
  }

  function replace(el, part) {
    var open = Array.prototype.map.call(el.querySelectorAll("details[open]"), function (d) { return d.id; });
    var logs = Array.prototype.map.call(el.querySelectorAll("pre.log"), function (p) { return [p.id, p.scrollTop]; });
    var active = document.activeElement, focused = active && el.contains(active) ? active : null;
    var inDetails = focused && focused.tagName === "SUMMARY" ? focused.parentNode.id : null;
    el.innerHTML = part.html;                 // the server escaped every value in it, as in the page itself
    gated().forEach(fill);
    el.setAttribute("data-rev", part.rev);
    open.forEach(function (id) { var d = id && document.getElementById(id); if (d) d.open = true; });
    if (el.querySelector("#job-log")) log();
    logs.forEach(function (l) { var p = l[0] && document.getElementById(l[0]); if (p) p.scrollTop = l[1]; });
    if (focused) {
      var again = inDetails ? document.querySelector("#" + CSS.escape(inDetails) + " > summary")
                            : focused.id && document.getElementById(focused.id);
      if (!again || again.disabled) { el.tabIndex = -1; again = el; }
      again.focus({ preventScroll: true });
    }
  }

  function apply(doc) {
    var els = parts(), names = els.map(function (p) { return p.getAttribute("data-part"); }).join(" ");
    if (names !== doc.parts.map(function (p) { return p.name; }).join(" ")) { location.reload(); return; }
    var a = anchor(), top = a && a.getBoundingClientRect().top;
    doc.parts.forEach(function (p, i) { if (els[i].getAttribute("data-rev") !== p.rev) replace(els[i], p); });
    if (a) {
      var moved = a.getBoundingClientRect().top - top;
      if (moved) window.scrollBy(0, moved);
    }
    if (said !== null && doc.say !== said) say.textContent = doc.say;   // the first reading is the page itself
    said = doc.say;
  }

  function next(ms) { clearTimeout(timer); timer = setTimeout(ask, ms); }

  function ask() {
    if (asking || document.visibilityState !== "visible") return;       // coming back asks at once
    asking = true;
    fetch(root.getAttribute("data-live"), { credentials: "same-origin", cache: "no-store" })
      .then(function (r) { if (!r.ok) throw new Error(String(r.status)); return r.json(); })
      .then(function (doc) {
        misses = 0; document.getElementById("lost-touch").hidden = true;
        apply(doc); details(); asking = false; next(doc.busy ? BUSY : IDLE); if (!doc.busy) keepChecked();
      })
      .catch(function () {
        asking = false; misses += 1;
        if (misses >= 2) document.getElementById("lost-touch").hidden = false;
        next(misses < 2 ? BUSY : IDLE);
      });
  }
  // While this page is open the server checks now and then that every service answers, and once a day whether there is a
  // newer release. It decides whether one is due; it starts none for a page that was not signed in.
  function keepChecked() {
    var body = new URLSearchParams();
    if (!window.MnemPageKey.get()) return;
    body.set("csrf", document.querySelector('meta[name="csrf"]').getAttribute("content"));
    body.set("page_key", window.MnemPageKey.get()); body.set("page", root.getAttribute("data-live"));
    fetch("/acts/keep-checked", { method: "POST", body: body, credentials: "same-origin", cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : {}; })
      .then(function (j) { if (j.started) next(300); })
      .catch(function () { /* the next reading asks again */ });
  }

  // commands and what they printed (a row's Details, why a reading failed) are not in the page: anyone on this computer
  // can read a page. They are read with the session, for the Details that are open, and again with each new reading.
  function gated() { return Array.prototype.slice.call(document.querySelectorAll("pre[data-details]")); }

  function fill(pre) {
    var got = texts[pre.getAttribute("data-details")], text;
    if (!got) return;
    text = got.error || (got.texts || {})[pre.getAttribute("data-key")] || "";
    if (pre.textContent !== text) { var at = pre.scrollTop; pre.textContent = text; pre.scrollTop = at; }
  }

  function details() {
    var srcs = gated().filter(function (p) { return p.closest("details").open; })
      .map(function (p) { return p.getAttribute("data-details"); });
    srcs.filter(function (s, i) { return srcs.indexOf(s) === i; }).forEach(function (src) {
      fetch(src, { credentials: "same-origin", cache: "no-store", headers: { "X-Page-Key": window.MnemPageKey.get() } })
        .then(function (r) { return r.json(); })
        .then(function (j) { texts[src] = j; gated().forEach(fill); })
        .catch(function () { /* the next reading asks again */ });
    });
  }
  document.addEventListener("visibilitychange", function () { if (document.visibilityState === "visible") ask(); });
  ask();

  // What a command printed is only for a signed-in browser: read it when Details is open, and again when it has grown.
  function log() {
    var pre = document.getElementById("job-log"), box = pre && pre.closest("details");
    if (!pre || !box) return;
    if (printed !== null) pre.textContent = printed;
    if (!box.open || size === pre.getAttribute("data-size")) return;
    size = pre.getAttribute("data-size");
    fetch("/acts/log/" + encodeURIComponent(pre.getAttribute("data-log")),
          { credentials: "same-origin", cache: "no-store", headers: { "X-Page-Key": window.MnemPageKey.get() } })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        var now = document.getElementById("job-log");
        printed = j.log || j.error || "";
        if (now) { var at = now.scrollTop; now.textContent = printed; now.scrollTop = at; }
      })
      .catch(function () { size = null; });
  }
  document.addEventListener("toggle", function (ev) { if (ev.target.id === "d-page") log(); if (ev.target.open) details(); }, true);
})();

// A sheet that takes a moment to make (it reads the Google project first) says so on its button, once.
(function () {
  "use strict";
  document.addEventListener("submit", function (ev) {
    var f = ev.target, words = f && f.getAttribute("data-wait"), b = words && f.querySelector("button");
    if (!b) return;
    if (f.hasAttribute("data-sent")) { ev.preventDefault(); return; }
    f.setAttribute("data-sent", "");
    b.textContent = words;
  });
  // coming back to a page the browser kept: the button must work again
  window.addEventListener("pageshow", function (ev) { if (ev.persisted) location.reload(); });
})();

// The one-time link of `arann ui`: the token is after the #, which no request carries. Clear it from the address bar
// first, then exchange it for this browser's session. (A browser may still keep the address in its own history file. The
// link has worked once by then, so what is kept opens nothing.)
(function () {
  "use strict";
  if (location.pathname !== "/signin/local") return;
  var token = location.hash.slice(1);
  history.replaceState(null, "", "/signin/local");
  var status = document.getElementById("local-status");
  function refuse(text) { status.textContent = text; document.getElementById("local-again").hidden = false; }
  if (!token) { refuse("This page opens from a one-time link."); return; }
  var body = new URLSearchParams();
  body.set("csrf", document.querySelector('meta[name="csrf"]').getAttribute("content"));
  body.set("token", token);
  fetch("/acts/local", { method: "POST", body: body, credentials: "same-origin", cache: "no-store" })
    .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.error); return j; }); })
    .then(function (j) { window.MnemPageKey.keep(j.page_key); location.replace("/"); })
    .catch(function (err) { refuse(err.message || "The link could not be used."); });
})();
