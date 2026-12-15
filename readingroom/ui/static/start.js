/* start.js (FR1): the "Start a research session" page. It shows one prompt and COPIES it; it opens no link, starts no program
 * and writes nothing. All text goes in through textContent / .value (the harness stub throws on markup). The logic is in
 * createStart(els, deps) so tests/start_harness.js can run it under node. */
(function (root) {
  function createStart(els, deps) {
    var current = null, seq = 0, known = {};
    function say(t) { els.say.textContent = t || ''; }
    // one place that empties the card: nothing of a previous archive's prompt stays copyable or on show
    function clear(why) {
      current = null; els.prompt.value = ''; els.copy.disabled = true; els.dest.textContent = '';
      els.does.textContent = ''; els.willnot.textContent = ''; say(why);
    }
    function fill(list, items) {
      list.textContent = '';
      (items || []).forEach(function (t) { var li = deps.doc.createElement('li'); li.textContent = String(t); list.appendChild(li); });
    }
    function show(j) {
      var s = (j.starters || []).filter(function (x) { return x.id === 'research'; })[0];
      if (!s) { clear('no prompt'); return false; }
      current = s;
      els.prompt.value = s.prompt;
      els.dest.textContent = 'files under: ' + s.destination;
      fill(els.does, s.does); fill(els.willnot, s.will_not);
      els.copy.disabled = false; say(''); return true;
    }
    function load(archive) {
      var mine = ++seq;
      clear('reading…');                              // the copy button is off until THIS archive's prompt arrives
      var url = '/api/start/prompts' + (archive ? '?archive=' + encodeURIComponent(archive) : '');
      return deps.fetch(url).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
        .then(function (a) {
          if (mine !== seq) return false;                // a newer request was made: this answer is stale
          if (!a.ok) { clear((a.j && a.j.error) || 'could not make the prompt'); return false; }
          var names = a.j.archives || [];
          names.forEach(function (n) {
            if (known[n]) return; known[n] = true;          // each archive is offered once, however often the page loads
            var o = deps.doc.createElement('option'); o.value = n; o.textContent = n; els.archive.appendChild(o);
          });
          return show(a.j);
        })
        .catch(function () { if (mine !== seq) return false; clear('the room did not answer'); return false; });
    }
    // COPY ONLY: the clipboard gets the prompt text; if the browser refuses, the person selects the box themselves
    function copy() {
      if (!current) { say('nothing to copy'); return Promise.resolve(false); }
      var clip = deps.clipboard;
      if (!clip || !clip.writeText) { say('select the text in the box and copy it'); return Promise.resolve(false); }
      return clip.writeText(current.prompt).then(function () { say('copied: paste it into Claude Code or Codex'); return true; },
        function () { say('select the text in the box and copy it'); return false; });
    }
    return { load: load, copy: copy };
  }
  if (typeof module !== 'undefined' && module.exports) { module.exports = { createStart: createStart }; return; }
  var $ = function (id) { return document.getElementById(id); };
  var s = createStart({ prompt: $('start-prompt'), copy: $('start-copy'), say: $('start-say'), dest: $('start-dest'),
                        does: $('start-does'), willnot: $('start-willnot'), archive: $('start-archive') },
                      { fetch: function (u) { return fetch(u); }, doc: document, clipboard: navigator.clipboard });
  $('start-copy').addEventListener('click', function () { s.copy(); });
  $('start-archive').addEventListener('change', function () { s.load($('start-archive').value); });
  s.load('');
}(this));
