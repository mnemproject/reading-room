// busy.js — the loader every server-touching control wears. Almost nothing in this room is fast: filing
// a request pushes to a book and anchors on chain, a store signs and anchors, /api/chain is a live RPC
// read, a mailbox poll walks three lanes and unseals each leaf. A button that looks dead between the
// click and the answer is how an operator files the same governance ask twice — and it is how a refusal
// gets missed entirely.
//
// THE RULE THIS FILE EXISTS TO KEEP: off() runs on the rejection path too. A re-enable that lives only
// in a `.then` leaves the button disabled forever the one time the server drops the connection.
window.busy = (function () {
  function byId(x) { return typeof x === 'string' ? document.getElementById(x) : x; }
  function spinner() {
    var s = document.createElement('span');
    s.className = 'spinner'; s.setAttribute('aria-hidden', 'true');
    return s;
  }
  // a detached spinner (+ label) for the places where the wait is not a button but a REGION: a folder
  // listing being re-read, an envelope being opened, a picker reading a folder. The caller drops it in
  // where the stale contents were and replaces it with the answer.
  function node(label) {
    var box = document.createElement('span');
    box.className = 'busy-node';
    box.appendChild(spinner());
    if (label) {
      var t = document.createElement('span'); t.className = 'busy-label'; t.textContent = label;
      box.appendChild(t);
    }
    return box;
  }
  // only a BUTTON can carry the spinner in place of its own label. An <input> renders no children at
  // all — appending a spinner to `input[type=submit]` showed the operator nothing — so a submit input
  // says it in the one place it has: its `value`. Everything else is locked and marked.
  function isLabelled(el) { return el.tagName === 'BUTTON'; }
  function isValued(el) {
    return el.tagName === 'INPUT' && (el.type === 'submit' || el.type === 'button');
  }
  function isControl(el) {
    return el.tagName === 'BUTTON' || el.tagName === 'INPUT' || el.tagName === 'SELECT' ||
           el.tagName === 'TEXTAREA';
  }

  function on(el, label) {
    el = byId(el);
    if (!el) return;
    var st = el.__busy;
    // overlapping calls nest: only the outermost off() restores, so a wrap() inside a wrap() cannot
    // hand the control back while the outer act is still in flight.
    if (st) { st.depth++; return; }
    st = el.__busy = { depth: 1 };
    el.setAttribute('aria-busy', 'true');
    if (isValued(el)) {
      st.value = el.value; st.disabled = el.disabled;
      st.busyValue = label || 'working…';
      el.value = st.busyValue; el.disabled = true;
    } else if (isControl(el) && !isLabelled(el)) {
      st.plain = true; st.disabled = el.disabled; el.disabled = true;
    } else if (isLabelled(el)) {
      // the label's NODES are kept rather than its text: #tb-store carries the live <span
      // id="staged-count"> that the pending log writes into, and rebuilding the label from a string
      // would orphan that element and the count would stop updating after the first store.
      //
      // And they stay IN THE DOCUMENT, hidden, rather than being detached into a variable. Detaching
      // kept the node alive but made `getElementById` return null for the whole busy window, so any
      // code that updates a label's inner element while its button is working would crash on null —
      // `renderPending` writes `$('staged-count').textContent` on every refresh, and a store in flight
      // is exactly when a refresh happens. Hiding costs nothing and removes the whole class.
      st.keep = document.createElement('span');
      st.keep.hidden = true;
      while (el.firstChild) st.keep.appendChild(el.firstChild);
      st.disabled = el.disabled;
      // the nodes THIS call added are remembered by reference, so off() takes back exactly them and
      // leaves anything another code path appended while the call was in flight
      st.added = [st.keep, spinner()];
      if (label) {
        var t = document.createElement('span'); t.className = 'busy-label'; t.textContent = label;
        st.added.push(t);
      }
      st.added.forEach(function (n) { el.appendChild(n); });
      el.disabled = true;
    } else {
      // a region — a form of radios, a mail row, a grid: mark it and lock what is inside it. Which
      // controls were ALREADY disabled is remembered, because several of them (Open, Download, Sign
      // and store) arrive disabled by design and handing them back enabled would open a gate.
      el.classList.add('is-busy');
      st.locked = [];
      Array.prototype.forEach.call(el.querySelectorAll('button,input,select,textarea'), function (c) {
        st.locked.push([c, c.disabled]); c.disabled = true;
      });
    }
  }

  // `disabled` is restored only if nobody moved it: on() set it true, so a control that is no longer
  // disabled was deliberately released by other code, and re-asserting the snapshot would lock a
  // control the page has just decided to open (or open one it has just decided to lock).
  function undisable(el, st) { if (el.disabled) el.disabled = st.disabled; }

  function off(el) {
    el = byId(el);
    if (!el) return;
    var st = el.__busy;
    if (!st) return;
    if (--st.depth > 0) return;
    delete el.__busy;
    el.removeAttribute('aria-busy');
    // THE RESTORE IS A PUT-BACK, NOT A REWIND. A snapshot replayed wholesale over the element undoes
    // whatever happened while the call was in flight: a store completes, `renderPending` has already
    // rewritten the button to "Store (0)" and disabled it, and off() hands back "Store (3)", enabled.
    // So each branch restores only what it still owns.
    if (st.plain) {
      undisable(el, st);
    } else if (st.value !== undefined) {
      if (el.value === st.busyValue) el.value = st.value;
      undisable(el, st);
    } else if (st.keep) {
      if (el.contains(st.keep)) {
        // put the kept label back where the placeholder stands, then drop only our own additions
        while (st.keep.firstChild) el.insertBefore(st.keep.firstChild, st.keep);
        st.added.forEach(function (n) { if (n.parentNode === el) el.removeChild(n); });
        undisable(el, st);
      }
      // el no longer holds the placeholder: another code path rebuilt this element during the call
      // and its version is the newer truth. Leave it — and leave `disabled` to whoever set it.
    } else {
      el.classList.remove('is-busy');
      (st.locked || []).forEach(function (pair) { pair[0].disabled = pair[1]; });
    }
  }

  // the common case. `el` may be null when only a note should say so; `opts.note` is the element (or id)
  // of an inline note that carries the spinner + label while the call is in flight.
  function wrap(el, promise, opts) {
    opts = opts || {};
    var noteEl = opts.note ? byId(opts.note) : null, heldClass = null;
    if (el) on(el, opts.label);
    if (noteEl) {
      heldClass = noteEl.className;
      noteEl.textContent = ''; noteEl.appendChild(node(opts.label || 'working…'));
    }
    function done() {
      if (el) off(el);
      // the note is the CALLER's to write on the way out (a refusal, a receipt), so clear only what
      // this loader put there. A note the answer has already replaced is left exactly as it is.
      if (noteEl && noteEl.firstChild && noteEl.firstChild.classList &&
          noteEl.firstChild.classList.contains('busy-node')) {
        noteEl.textContent = '';
        if (heldClass != null) noteEl.className = heldClass;
      }
    }
    // both arms, always: a rejected promise must restore the control as surely as a resolved one, and
    // the rejection is re-thrown so nothing is swallowed on the way through.
    return Promise.resolve(promise).then(
      function (v) { done(); return v; },
      function (e) { done(); throw e; });
  }

  // the submit button of a form, for the many forms here whose button carries no id of its own
  function submitOf(form) {
    form = byId(form);
    if (!form) return null;
    return form.querySelector('button[type="submit"], input[type="submit"], button:not([type])');
  }

  return { on: on, off: off, wrap: wrap, node: node, spinner: spinner, submitOf: submitOf };
})();
