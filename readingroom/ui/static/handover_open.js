// HO4: opening a handover package on the join page. Everything that writes to the page or decides what to do lives HERE, so it runs under
// node with a minimal DOM stub (tests/test_handover_open.py) and the page (join.js) only wires events. Shared: window.rrHandover / module.exports.
//
// The package is opened by the room's local server (/api/handover/open); the page then opens the inner ENCRYPTED backup file with the same
// passphrase (Q18) and sends the keys to the existing restore. The passphrase lives in one input field and is cleared on every failure.
(function (root) {
  'use strict';
  // the same sentences and limit as readingroom/handover_open.py (a test compares them)
  var MAX_CHARS = 262144;
  var MAX_FIELD_BYTES = 1000000;                       // Starlette refuses a form field over 1024 KB with a bare 400
  var TOO_BIG = 'that file is too large to be a handover package';
  var INNER = 'the package opened, but the backup file inside it is protected by its own password (it was not re-protected with the ' +
              'package passphrase): type that password in the extra field and press Restore again';

  function clear(el) { el.textContent = ''; }

  // The manifest is public data the room wrote (allowlisted on both sides) but its strings are free text: shown ONLY as text nodes.
  function summarise(m) {
    m = m || {};
    var lines = [];
    if (m.handle) lines.push(['Who', String(m.handle)]);
    (m.archives || []).forEach(function (a) {
      lines.push(['Archive', String(a.name || a.deployment || a.intake_url || a.url || '') + (a.intake_url ? ' (' + a.intake_url + ')' : '')]);
    });
    if ((m.namespaces || []).length) lines.push(['Namespaces', m.namespaces.map(String).join(', ')]);
    if ((m.machines || []).length) {
      lines.push(['Machines', m.machines.map(function (x) { return String(typeof x === 'string' ? x : (x && x.nickname) || ''); }).join(', ')]);
    }
    if (m.room_version) lines.push(['Made by room version', String(m.room_version)]);
    return lines;
  }

  // The archive to prefill the restore with: the chosen one of those that carry an intake URL, stripped of any invite or query.
  function chooseArchive(prefill, index, stripInvite) {
    var list = (prefill && prefill.archives) || [];
    var a = list[Math.max(0, Math.min(list.length - 1, index | 0))];
    if (!a || !a.intake_url) return { link: '' };
    var s = stripInvite(a.intake_url);
    if (s.refused || !s.link) return { link: '' };
    return { link: s.link };
  }

  function findingText(f) { return f && f.text ? String(f.text) : ''; }

  function showFinding(els, f) {
    var t = findingText(f);
    els.finding.textContent = t; els.finding.hidden = !t;
  }

  // What the page shows once a package is open. Strings go in as textContent, never as markup.
  function render(els, j, stripInvite) {
    clear(els.manifest);
    summarise(j.manifest).forEach(function (row) {
      var dt = els.doc.createElement('dt'), dd = els.doc.createElement('dd');
      dt.textContent = row[0]; dd.textContent = row[1];
      dd.setAttribute('dir', 'auto');                          // free text from a file: a right-to-left override cannot reorder the rows around it
      els.manifest.appendChild(dt); els.manifest.appendChild(dd);
    });
    els.manifest.hidden = false;
    showFinding(els, j.finding);
    clear(els.archive);
    var list = (j.prefill && j.prefill.archives) || [];
    list.forEach(function (a, i) {
      var o = els.doc.createElement('option'); o.value = String(i); o.textContent = String(a.name || a.intake_url); els.archive.appendChild(o);
    });
    els.archiveRow.hidden = list.length < 2;
    var pick = chooseArchive(j.prefill, 0, stripInvite);
    if (pick.link) els.intake.value = pick.link;                 // the join is prefilled from the manifest
    els.next.hidden = false;
    if (j.note) { els.note.textContent = String(j.note); els.note.hidden = false; } else { els.note.hidden = true; }
  }

  // Back to nothing: the passphrase and the backup password are cleared and every panel is hidden. Called on EVERY failure path.
  function forget(els) {
    els.passphrase.value = '';
    if (els.backupPassword) { els.backupPassword.value = ''; }
    if (els.backupPasswordRow) els.backupPasswordRow.hidden = true;
    ['finding', 'manifest', 'archiveRow', 'next', 'note'].forEach(function (k) { if (els[k]) els[k].hidden = true; });
  }

  function answer(deps, url, fd) {
    return deps.fetch(url, { method: 'POST', body: fd }).then(function (r) {
      return r.json().then(function (j) { return { ok: r.ok, status: r.status, j: j || {} }; },
                           function () { return { ok: r.ok, status: r.status, j: {} }; });
    });
  }
  function errorOf(r) {
    if (r.status === 413 || r.status === 400) return TOO_BIG;
    return (r.j && r.j.error) || ('HTTP ' + r.status);
  }
  function tooBig(file) { return !file || file.size > MAX_FIELD_BYTES; }

  // Choosing the file: the finding for a package this room has seen is shown BEFORE any passphrase is typed (no passphrase is sent).
  function peekFile(els, deps, file) {
    if (!file) return Promise.resolve({ ok: false, error: 'choose your handover package file' });
    if (tooBig(file)) return Promise.resolve({ ok: false, error: TOO_BIG });
    return file.text().then(function (text) {
      if (text.length > MAX_CHARS) return { ok: false, error: TOO_BIG };
      var fd = new deps.FormData(); fd.append('package', text);
      return answer(deps, '/api/handover/peek', fd).then(function (r) {
        if (!r.ok) return { ok: false, error: errorOf(r) };
        showFinding(els, r.j.finding);
        return { ok: true };
      });
    }, function () { return { ok: false, error: 'that file could not be read' }; })
      .catch(function () { return { ok: false, error: 'the room did not answer' }; });
  }

  // Open the package. `{ ok:true, pkg }` or `{ ok:false, error }`; every failure clears the passphrase and the panels.
  function openPackage(els, deps, file, stripInvite) {
    var pw = els.passphrase.value;
    var fail = function (msg) { forget(els); return { ok: false, error: msg }; };
    if (!file) return Promise.resolve({ ok: false, error: 'choose your handover package file' });
    if (!pw) return Promise.resolve({ ok: false, error: 'type the passphrase you chose for the package' });
    if (tooBig(file)) return Promise.resolve(fail(TOO_BIG));
    return file.text().then(function (text) {
      if (text.length > MAX_CHARS) return fail(TOO_BIG);
      var fd = new deps.FormData(); fd.append('package', text); fd.append('passphrase', pw);
      return answer(deps, '/api/handover/open', fd).then(function (r) {
        if (!r.ok) return fail(errorOf(r));
        render(els, r.j, stripInvite);
        return { ok: true, pkg: { fingerprint: r.j.package_fingerprint, backup: r.j.backup, prefill: r.j.prefill } };
      });
    }, function () { return fail('that file could not be read'); })
      .catch(function () { return fail('the room did not answer'); });
  }

  // The keys the restore sends: the inner backup opened with the passphrase, or the extra backup password when the page asked for one.
  // A backup that does not open with the package passphrase says so HONESTLY and offers the extra field.
  function backupKeys(els, pkg, keyfile) {
    var extra = els.backupPassword && els.backupPassword.value;
    var pw = extra || els.passphrase.value;
    return keyfile.decrypt(JSON.stringify(pkg.backup), pw).then(function (m) { return keyfile.restoreFields(m); }, function () {
      if (!extra && els.backupPasswordRow) els.backupPasswordRow.hidden = false;
      throw new Error(extra ? 'that backup password does not open the file inside the package' : INNER);
    });
  }

  // The page's session: the opened package lives HERE (not in join.js) so the rules about when it is forgotten run under node.
  //   choose(file)  a new file chosen: forget the old package, its passphrases and panels, then peek
  //   open(file)    open it; a FAILED open leaves no package armed (an earlier good open of another file must not survive it)
  //   keys(keyfile) the keys for Restore; refuses until a package is open
  //   reset()       forget everything (after a restore, and when the person leaves the package door)
  function createSession(els, deps, stripInvite) {
    var pkg = null;
    return {
      get pkg() { return pkg; },
      reset: function () { pkg = null; forget(els); },
      choose: function (file) {
        pkg = null; forget(els);
        return file ? peekFile(els, deps, file) : Promise.resolve({ ok: true });
      },
      open: function (file) {
        return openPackage(els, deps, file, stripInvite).then(function (r) { pkg = r.ok ? r.pkg : null; return r; });
      },
      pick: function (index) { return pkg ? chooseArchive(pkg.prefill, index, stripInvite) : { link: '' }; },
      keys: function (keyfile) {
        if (!pkg) return Promise.reject(new Error('open the package first, and check what it says'));
        return backupKeys(els, pkg, keyfile);
      }
    };
  }

  var api = { createSession: createSession, summarise: summarise, chooseArchive: chooseArchive, findingText: findingText, render: render, forget: forget,
              openPackage: openPackage, peekFile: peekFile, backupKeys: backupKeys, TOO_BIG: TOO_BIG, INNER: INNER,
              MAX_CHARS: MAX_CHARS, MAX_FIELD_BYTES: MAX_FIELD_BYTES };
  if (typeof module !== 'undefined' && module.exports) module.exports = api; else root.rrHandover = api;
})(typeof window !== 'undefined' ? window : this);
