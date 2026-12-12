// Starred books (lists plan, L2): a ☆ toggle on a book. Starring STAGES one record into the principal book's
// /lists/starred/ (un-starring stages its delete); nothing is pushed until the person approves the batch.
//
//   window.rrStar.load(archive)              → Promise<{set: {uuid: true}, unknown: bool} | null>
//                                              (null: the read failed; unknown: some star record could not be read)
//   window.rrStar.one(archive, uuid)         → Promise<true | false | null>  (one book's star; null = unknown)
//   window.rrStar.button(archive, uuid, state, note) → a <button>; state true/false, or null for unknown
//
// UNKNOWN IS NOT "NOT STARRED": a star whose read failed is drawn as a disabled "?", never as a hollow ☆ (a hollow
// toggle invites a second star of a book that may be starred already).
(function () {
  function parse(r) {
    return r.text().then(function (t) {
      var j; try { j = JSON.parse(t); } catch (e) { j = { error: t }; }
      return { ok: r.ok, j: j };
    });
  }
  function base(archive) { return '/api/archives/' + encodeURIComponent(archive) + '/room/starred'; }

  function load(archive) {
    return fetch(base(archive)).then(parse).then(function (r) {
      if (!r.ok) return null;
      var set = {}, channels = {}, unknown = false;
      (r.j.items || []).forEach(function (it) {
        if (it.error) unknown = true;
        else {
          if (it.book_uuid) set[it.book_uuid] = true;
          if (it.channel != null) channels[it.channel] = true;     // a namespace has no uuid: its channel is its key
        }
      });
      return { set: set, channels: channels, unknown: unknown };
    }).catch(function () { return null; });
  }

  function one(archive, uuid) {
    return fetch(base(archive) + '?book=' + encodeURIComponent(uuid)).then(parse).then(function (r) {
      return r.ok ? !!r.j.starred : null;
    }).catch(function () { return null; });
  }

  // the state a set-read gives one book: true / false, or null when the set is unknown
  function stateIn(loaded, uuid) {
    if (!loaded) return null;
    if (loaded.set[uuid]) return true;
    return loaded.unknown ? null : false;
  }

  function paint(b, on, what) {
    what = what || 'book';
    if (on === null) {
      b.textContent = '?'; b.disabled = true; b.setAttribute('aria-pressed', 'mixed');
      b.title = 'could not read whether this ' + what + ' is starred — reload to try again';
      return;
    }
    b.disabled = false;
    b.textContent = on ? '★' : '☆';
    b.setAttribute('aria-pressed', on ? 'true' : 'false');
    b.title = on ? 'starred — click to un-star (stages a delete in your principal book)'
                 : 'star this ' + what + ' (stages one record in your principal book)';
  }

  // `target` is {field, value, url, what, again}: the form field and endpoint a toggle posts, and how it re-reads
  // ONE star after a refusal. A book posts `book=<uuid>`; a namespace posts `path=<path>` (it has no uuid).
  function button(archive, uuid, state, note) {
    return toggle(archive, state, note, { field: 'book', value: uuid, url: '/room/star', what: 'book',
                                          again: function () { return one(archive, uuid); } });
  }

  // A star on a NAMESPACE (the same /lists/starred/ record, keyed by its channel). `state` as for a book.
  function namespaceButton(archive, path, state, note) {
    return toggle(archive, state, note, { field: 'path', value: path, url: '/room/star-namespace', what: 'namespace',
                                          again: function () { return Promise.resolve(null); } });
  }

  function toggle(archive, state, note, t) {
    var b = document.createElement('button');
    b.type = 'button'; b.className = 'secondary star-toggle';
    var on = state === undefined ? null : state;
    paint(b, on, t.what);
    b.addEventListener('click', function () {
      if (on === null) return;
      var fd = new FormData(); fd.append(t.field, t.value); fd.append('on', on ? '0' : '1');
      b.disabled = true;
      fetch('/api/archives/' + encodeURIComponent(archive) + t.url, { method: 'POST', body: fd })
        .then(parse).then(function (r) {
          if (!r.ok) {
            // a refusal may follow a failed read: the button does not assume the old state still holds, it asks
            // again for this one book (and shows "?" if that fails too)
            if (note) { note.className = 'note mono danger'; note.textContent = r.j.error || 'refused'; }
            paint(b, null, t.what);
            return t.again().then(function (state) { on = state; paint(b, on, t.what); });
          }
          on = !!r.j.starred;
          paint(b, on, t.what);
          if (note) {
            note.className = 'note mono ok';
            note.textContent = (r.j.staged && r.j.staged.length) ? (on ? 'starred' : 'un-starred') + ' · staged, not pushed'
                             : (r.j.unstaged && r.j.unstaged.length) ? 'taken back out of the batch' : (on ? 'already starred' : 'not starred');
          }
        }).catch(function (e) {
          paint(b, on, t.what);      // the request never reached the room: nothing changed there
          if (note) { note.className = 'note mono danger'; note.textContent = String((e && e.message) || e); }
        });
    });
    return b;
  }

  window.rrStar = { load: load, one: one, stateIn: stateIn, button: button, namespaceButton: namespaceButton };

  // browse's book header (<span id="book-star" data-archive data-book>): ONE book's state, one read
  var slot = document.getElementById('book-star');
  if (slot && slot.dataset.archive && slot.dataset.book) {
    one(slot.dataset.archive, slot.dataset.book).then(function (state) {
      var note = document.createElement('span'); note.className = 'note mono';
      slot.appendChild(button(slot.dataset.archive, slot.dataset.book, state, note));
      slot.appendChild(note);
    });
  }
})();
