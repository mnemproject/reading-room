// The join wizard: every step is one POST; the server's state() decides what to show.
// Every response path lands somewhere visible — a silent wizard is the one forbidden state.
(function () {
  var dep = null;
  var $ = function (id) { return document.getElementById(id); };
  var errEl = $('join-error');
  // WHICH IDENTITY this wizard is joining as. Taken from the link (`?identity=`), or pinned to the one the
  // first state read names, or — for “New identity” (`?new=1&expect=N`) — set by the mint's answer. Every
  // step sends it, so a switch made in another tab cannot move a half-finished join onto another seat.
  var params = new URLSearchParams(location.search);
  var ident = params.get('identity') || null;
  var fresh = params.get('new') === '1';
  var expect = params.get('expect') || '';
  // THE WORDS (24 for a mint since 2026-12-05; an older identity has 12) live in this variable only — from the mint's answer until the person has typed some of them
  // back. Never in storage, never in the URL, never sent anywhere but back to this room for the check.
  var shown = null;
  // `again`: the person asked for another backup file after the gate was passed; `pendingNow`: the last state read
  // said the gate is still open (so a saved file records the backup, rather than only being saved)
  var again = false, pendingNow = false;
  function who() { return ident ? '?identity=' + encodeURIComponent(ident) : ''; }
  // THE ONE SCREEN (2026-11-29). The old page was misleading: nothing on screen showed which
  // archive or identity was chosen, and a pasted link for a NEW archive left another archive's state showing.
  // So: (1) the archive — a link, or one this room holds, the chosen one visibly marked; (2) who you join as —
  // the identities this room holds there, the ones that could join with the same keys, or a NEW one, exactly one
  // selected and a sentence saying what Continue will do; (3) the steps, under a banner naming the identity.
  // `gen` counts choices: another archive, another identity, Continue, a mint. EVERY ANSWER ASKS FIRST whether the page is
  // still where it was asked (2026-12-28: each handler had its own check, some had none, and a late answer painted, or acted
  // on, a page that had moved on): `var here = place();` before asking, `if (!here()) return;` when it comes back.
  var gen = 0;
  function place() {
    var g = gen, d = dep, i = ident;
    return function () { return g === gen && d === dep && i === ident; };
  }
  var minting = false;     // from the click until the words are in this page: nothing may leave it then
  var whoData = null;      // /api/join/<dep>/who for the archive on screen
  var choice = null;       // {kind: 'room'|'mint'|'reuse', row}
  var linkInfo = null;     // what the pasted link resolved to (/api/join/lookup), when the archive came from a link
  // YOUR OWN IDENTITY (own_identity.py): `@own` stands where an archive's name does, for the steps that make one, back it up
  // and bring it back with no archive. `view` is which of the two first screens is up while no archive is chosen
  var OWN = '@own', own = null, me = null, view = null, addingMore = false, aimed = null, changing = false, kept = null;
  var addr8 = function (a) { return a ? a.slice(0, 8) + '…' : 'no address yet'; };
  var STEP_WORDS = { mint: 'not minted yet', deposit: 'minted, join request not sent', waiting: 'waiting for the custodian',
                     register: 'accepted, keys not collected', done: 'registered', rejected: 'the custodian answered',
                     misconfigured: 'does not read' };
  function showAs() {
    var el = $('as-identity');
    if (!el || dep === OWN) return;
    el.hidden = false;
    var row = whoData && (whoData.identities || []).filter(function (r) { return r.identity === ident; })[0];
    el.textContent = fresh ? 'Joining ' + dep + ' as a NEW identity — minted when you press “Mint identity” below'
                           : 'Joining ' + dep + ' as ' + ident + (row && row.address ? ' · ' + row.address : '');
  }

  function notice(msg) { var n = $('join-notice'); if (n) { n.textContent = msg || ''; n.hidden = !msg; } }
  function showError(msg) { errEl.textContent = msg || ''; errEl.hidden = !msg; linkError(''); }
  // what is wrong with the LINK is said right under the link box, not at the foot of the page
  // `field` is the box to correct: the link, or the archive's name on this machine ('alias')
  function linkError(msg, field) {
    var el = $('link-error');
    el.textContent = msg || ''; el.hidden = !msg;
    ['link', 'alias'].forEach(function (id) {
      if (msg && id === (field || 'link')) $(id).setAttribute('aria-invalid', 'true');
      else $(id).removeAttribute('aria-invalid');
    });
    if (msg) focusIfStillHere($(field || 'link'));
  }
  // A lookup can fail 30 s after it was asked. By then the person may be typing recovery words or a passphrase in the
  // restore form: focus is NEVER taken from another field, or the rest of the secret would land in a visible box
  function focusIfStillHere(el) {
    var at = document.activeElement;
    if (!at || at === document.body || ['link', 'alias', 'load', 'invite-go'].indexOf(at.id) >= 0) el.focus();
  }

  function parse(r) {
    return r.text().then(function (t) {
      var j; try { j = JSON.parse(t); } catch (e) { j = { error: t || ('HTTP ' + r.status) }; }
      return { ok: r.ok, j: j, status: r.status };
    });
  }

  function api(path, form) {
    var opts = { method: 'POST' }, on = dep;
    var mint = path === '/mint';
    if (!on) return Promise.reject(new Error('choose an archive first'));      // or it would act on one called "null"
    if (form) opts.body = new FormData(form);
    if (mint && fresh) {
      opts.body = opts.body || new FormData();
      opts.body.append('new', '1');
      opts.body.append('expect', expect);
    }
    // the mint names no identity — it MAKES one; every other step names the one it acts on
    return fetch('/api/join/' + encodeURIComponent(on) + path + (mint ? '' : who()), opts).then(parse)
      .then(function (r) {
        if (mint && r.ok && r.j.words && r.j.words.length) {
          shown = { words: r.j.words, positions: r.j.check_positions || [], identity: r.j.identity,
                    paper: { label: r.j.label || r.j.identity || '', archive: on, address: r.j.address || '' } };
          // BORN POST-QUANTUM NATIVE (N5): the second phrase, the 24 PQ words, in the same variable and nowhere else
          if (r.j.pq_words && r.j.pq_words.length) {
            shown.pq = r.j.pq_words; shown.pqPositions = r.j.pq_check_positions || [];
            shown.pqWarning = r.j.pq_warning || '';
          }
          r.j.words = null; r.j.pq_words = null;
        }
        if (mint && r.ok && r.j.identity) {
          ident = r.j.identity; fresh = false;
          var u = new URL(location.href);
          u.searchParams.delete('new'); u.searchParams.delete('expect');
          if (on !== OWN) { u.searchParams.delete('own'); u.searchParams.set('archive', on); u.searchParams.set('identity', ident); }
          else u.searchParams.set('own', r.j.address);
          history.replaceState(null, '', u.toString());
        }
        return r;
      });
  }

  function pinUrl() {
    var u = new URL(location.href);
    ['new', 'expect', 'restore', 'own'].forEach(function (k) { u.searchParams.delete(k); });
    u.searchParams.set('archive', dep);
    if (ident) u.searchParams.set('identity', ident); else u.searchParams.delete('identity');
    history.replaceState(null, '', u.toString());
  }

  // ---------------------------------------------------------------- 2 · who you join as
  // One radio per option, as a card: the identities this room holds on the archive (the active one tagged), the
  // identities on OTHER archives that could join with the same keys (ONE IDENTITY, MANY ARCHIVES — the server
  // checks the words derive the recorded address and enc key), and minting a new one. The default is the active
  // identity of an archive this room holds, and MINT for an archive it has never joined; an archive with several
  // identities and none active starts with nothing selected, so the person picks.
  //
  // NOT FIVE EQUAL BUTTONS (2026-11-29: the page and the flow were confusing). The
  // identities on other archives are ONE card — “Use an identity from another archive” — and only once it is chosen
  // does the page list them, nested, in which exactly one is picked. For an archive never joined the screen opens on
  // Mint (selected), that card, and “From my recovery words…”.
  // SET ASIDE (2026-11-29): an identity minted here and never sent holds no seat. One click (and a confirm naming
  // it) retires it in the vault — its keys are KEPT — moves its room folder to .set-aside/, and clears the active
  // pointer if it named it. “Add from vault” in the identity switcher takes it back.
  var NEVER_SENT_STEPS = { mint: 1, deposit: 1 };
  function setAsideButton(row) {
    var b = document.createElement('button');
    b.type = 'button'; b.className = 'secondary set-aside';
    b.textContent = 'Set aside';
    b.setAttribute('aria-label', 'Set aside ' + row.identity + ' — it was never sent');
    b.addEventListener('click', function (e) {
      e.preventDefault(); e.stopPropagation();
      showError('');
      if (!window.confirm('Set aside ' + row.identity + '?\n\nIt was never sent a join request, so it holds no seat. ' +
                          'Its keys stay in your operator vault (marked retired); this room stops listing it' +
                          (row.active ? ', and it stops being the active identity' : '') +
                          '. You can take it back with “Add from vault”.')) return;
      var fd = new FormData();
      fd.append('identity', row.identity); fd.append('confirm', 'set-aside');
      var my = gen;
      var p = fetch('/api/join/' + encodeURIComponent(dep) + '/set-aside', { method: 'POST', body: fd }).then(parse);
      window.busy.wrap(b, p, { label: 'setting aside…' }).then(function (r) {
        if (my !== gen) return;
        if (!r.ok) return showError(r.j.error || r.j.detail || ('HTTP ' + r.status));
        if (ident === row.identity) { ident = null; pinUrl(); }
        $('dep-held').textContent = '';
        return loadWho().then(function () {
          var will = $('will-happen');
          if (will) will.textContent = row.identity + ' is set aside (its keys are kept in your vault). ' + will.textContent;
        });
      }).catch(function (err) { showError(String(err)); });
    });
    return b;
  }
  function option(kind, row, title, detail, tag, into) {
    var lab = document.createElement('label');
    lab.className = 'who-option';
    var r = document.createElement('input');
    r.type = 'radio'; r.name = into ? 'have' : 'who';
    r.value = kind + ':' + (row ? (row.identity || row.address) : 'new');
    r.addEventListener('change', function () { choose({ kind: kind, row: row }); });
    var body = document.createElement('span');
    var t = document.createElement('strong'); t.textContent = title; body.appendChild(t);
    if (tag) { var g = document.createElement('span'); g.className = tag === 'active' ? 'chip ok' : 'chip warn'; g.textContent = tag; body.appendChild(document.createTextNode(' ')); body.appendChild(g); }
    var d = document.createElement('span'); d.className = 'note mono who-detail'; d.textContent = detail; body.appendChild(d);
    lab.appendChild(r); lab.appendChild(body);
    // a button is never put INSIDE the radio's label (interactive content in a label, and the radio's name would
    // end in “Set aside”): a never-sent row is a line holding the label and, beside it, its Set aside button
    if (kind === 'room' && row && NEVER_SENT_STEPS[row.step]) {
      var line = document.createElement('div');
      line.className = 'who-line';
      line.appendChild(lab); line.appendChild(setAsideButton(row));
      (into || $('who-list')).appendChild(line);
    } else {
      (into || $('who-list')).appendChild(lab);
    }
    return r;
  }
  // the reuse rows' container is moved INTO the option list under its parent card; it is put back beside the list
  // before the list is cleared, so clearing never destroys it
  function rescueSub() {
    var sub = $('have-list'), list = $('who-list');
    if (sub && list && sub.parentNode === list) list.parentNode.insertBefore(sub, list.nextSibling);
  }
  function renderWho(w) {
    whoData = w;
    var list = $('who-list');
    rescueSub();
    list.textContent = '';
    var rows = w.identities || [], portable = w.portable || [];
    // A PASTED LINK SAYS WHAT IT RESOLVED TO (2026-11-29: a pasted link was an invite to one archive, and the
    // page carried on with an older seat on that archive without ever saying so). So the link's archive is named, and when
    // this room already holds it, that is said in so many words before the identities are listed.
    var via = linkInfo ? 'The link you pasted is for ' + dep + (linkInfo.invite ? ' (an invite)' : '') + '. ' : '';
    $('dep-held').className = 'sub' + (linkInfo && w.held ? ' will-happen chosen' : '');
    $('dep-held').textContent = via + (w.held
      ? 'This room already holds ' + dep + ' — ' + rows.length + ' identit' + (rows.length === 1 ? 'y' : 'ies') +
        ' here. Choose one of them, or mint a new identity on ' + dep + '.'
      : (w.set_aside
         ? 'This room holds no identity for ' + dep + ' now — ' + w.set_aside + ' set aside (“Add from vault” in the identity switcher takes one back).'
         : 'This room has never joined ' + dep + '. Nothing of any other archive is used unless you choose it below.'));
    // NEVER PRESELECT A SEAT THAT WAS NEVER SENT (2026-11-29). An identity that was minted but never sent a join
    // request (`mint`/`deposit`) holds no seat on the chain; being the ACTIVE one made the page preselect it, and
    // the person was carried into the old backup step of a throwaway mint. Such a row is listed, tagged, and never the
    // default: Mint is, unless a link names that identity (a resumed join).
    var NEVER_SENT = { mint: 1, deposit: 1 };
    var pre = null, defaultIsMint = false, mine = null;
    rows.forEach(function (row) {
      var r = option('room', row, 'Use ' + row.identity,
                     addr8(row.address) + ' · ' + (STEP_WORDS[row.step] || row.step) +
                     (row.backup_pending ? ' · backup not done' : '') + (row.error ? ' · ' + row.error : ''),
                     NEVER_SENT[row.step] ? 'never sent — no seat' : (row.active ? 'active' : null));
      if (ident) { if (row.identity === ident) pre = r; }
      else if (row.active) { if (NEVER_SENT[row.step]) defaultIsMint = true; else pre = r; }
    });
    var m = option('mint', null, 'Mint a new identity on ' + dep,
                   'new keys, a new address · 24 words shown once on this page for you to write down');
    option('wallet', null, 'Use my browser wallet',
           'the chain key stays in mnempass, polkadot.js or another Polkadot-style extension · the room never sees it');
    // FOUR PEERS (2026-11-29): the identities held here, Mint,
    // an identity from ANOTHER archive (same address — its rows nest under it, and only under it), and the recovery words /
    // backup file. One selection at a time across all of them.
    var sub = $('have-list');
    sub.textContent = '';
    if (portable.length) {
      option('have', null, 'Use an identity from another archive',
             'the same address on ' + dep + ' as on the other archive · one of your ' + portable.length +
             ' identit' + (portable.length === 1 ? 'y' : 'ies'));
      list.appendChild(sub);                            // the nested rows sit right under their parent card
      portable.forEach(function (row) {
        var r = option('reuse', row, row.label + (row.archives.length ? ' — from ' + row.archives.join(', ') : ' — in no archive yet'),
               'same address ' + addr8(row.address) + ' on ' + dep + ' too' +
               (row.kind === 'agent' ? ' · agent (disposable, no backup by design)' :
                row.backed_up ? ' · backed up' : ' · backup not recorded'), null, sub);
        if (me && row.address === me.address) mine = r;
      });
    }
    var words = option('words', null, 'From my recovery words, or my encrypted backup file',
                       'brings back an identity you wrote down or saved; the room checks the chain seats it');
    if (fresh || (!w.held && !ident) || (defaultIsMint && !pre)) pre = m;
    if (params.get('restore') === '1' && !ident) pre = words;      // the switcher's “restore…” link
    // THE ADDRESS THE PERSON SHARED IS THE ONE THAT JOINS: one thing to confirm, and the list behind a button. Also when
    // this archive is held already, by another identity or by this one from a join that was never sent: a link pasted
    // again must never lead to a new identity. `aimed` is the address on the screen the link was pasted into; without it,
    // only an identity that is more than a mint made on this archive counts (NEVER PRESELECT, above).
    var more = !!me && (!!me.own_identity || me.archives.some(function (a) { return a !== dep; }));
    var wanted = !!me && !fresh && !ident && params.get('restore') !== '1' &&
                 (aimed === me.address || !w.held || (more && (!!linkInfo || defaultIsMint)));
    var here = wanted ? rows.filter(function (row) { return row.address === me.address; })[0] : null;
    if (here) mine = document.querySelector('input[name=who][value="room:' + here.identity + '"]');
    // “Change who joins” asked for the list: the same row stays picked, and the list is shown at once
    var confirm = wanted && !!mine && !changing && (!here || !!NEVER_SENT[here.step]);
    changing = false;
    kept = wanted && !mine ? (w.in_vault || []).filter(function (v) { return v.address === me.address; })[0] || null : null;
    $('own-again').hidden = !kept;
    if (wanted && mine) pre = mine;
    else if (kept) {
      pre = null;                      // never a new identity in its place
      $('dep-held').textContent = 'Your address ' + me.address + (kept.status === 'active'
        ? ' is in your vault for ' + dep + ', but this room does not use it there yet.'
        : ' was on ' + dep + ' before and was set aside. Its keys are in your vault.') +
        (linkInfo && linkInfo.brings && linkInfo.brings.for_address && !sameKey(linkInfo.brings.for_address, me.address)
          ? '' : ' Press “Use this address again” to go on with it, or choose another way.');
    }
    showConfirm(confirm);
    if (pre) { pre.checked = true; pre.dispatchEvent(new Event('change')); }
    else choose(null);
    $('who').setAttribute('data-ready', '1');
    fold();
  }
  function showConfirm(on) {
    $('who').classList.toggle('confirm', on);
    $('who-title').hidden = on;              // the page's heading names the archive
    $('who-other').hidden = !on;
  }
  $('who-other').addEventListener('click', function () { showError(''); showConfirm(false); choose(choice); });
  $('own-again').addEventListener('click', function () {
    if (!kept) return;
    var fd = new FormData(), on = dep, my = gen, name = kept.identity;
    fd.append('identity', name);
    if (kept.status !== 'active') fd.append('allow_retired', '1');
    showError('');
    window.busy.wrap($('own-again'), fetch('/api/archives/' + encodeURIComponent(on) + '/identities/adopt', { method: 'POST', body: fd })
      .then(parse), { label: 'one moment…' }).then(function (r) {
      if (my !== gen) return;
      if (!r.ok) return showError(r.j.error || r.j.detail || ('HTTP ' + r.status));
      ident = r.j.identity || name; fresh = false; pinUrl();
      return loadWho().then(refresh);
    }).catch(function (e) { if (my === gen) showError(String(e)); });
  });
  // AN INVITE FOR ONE ADDRESS (archivist invite 1.5.0). The 32 key bytes of an address, as text, or null: one key has a
  // different spelling on each network, so addresses are compared by key. The room checked the address itself already.
  var B58 = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz';
  function addressKey(a) {
    var n = BigInt(0), i, at;
    if (typeof a !== 'string' || a.length < 46 || a.length > 50) return null;
    for (i = 0; i < a.length; i++) {
      at = B58.indexOf(a[i]);
      if (at < 0) return null;
      n = n * BigInt(58) + BigInt(at);
    }
    var hex = n.toString(16);                                // prefix (1 or 2 bytes) + key (32) + checksum (2)
    return hex.length < 65 ? null : hex.slice(-68, -4).padStart(64, '0');
  }
  function sameKey(a, b) { var k = addressKey(a); return !!k && k === addressKey(b); }
  var offered = null;        // how to choose the address the invite is for, when this computer holds it
  // Is what is chosen the address the invite is for? A wallet's or a phrase's address is not known yet: the room asks
  // again before it sends anything.
  function forAddress(c) {
    var brings = (linkInfo && linkInfo.brings) || {}, wanted = brings.for_address, w = whoData || {};
    // a wallet or a phrase picked now has no address yet, whatever was on the screen before
    var at = c ? (c.row ? c.row.address : null) : kept ? kept.address : null, fresh1 = !!c && c.kind === 'mint';
    var other = !!wanted && (fresh1 || (!!at && !sameKey(at, wanted)));
    $('invite-from').hidden = !brings.invited_by_name || other;
    $('invite-from').textContent = brings.invited_by_name ? brings.invited_by_name + ' invited you.' : '';
    $('invite-for').hidden = !other; $('invite-for-use').hidden = true; offered = null;
    $('own-again').hidden = !kept || (!!wanted && !sameKey(kept.address, wanted));
    $('will-happen').hidden = other;
    $('invite-brings').classList.toggle('not-yours', other);       // what it gives is not theirs to have
    if (!other) return;
    var is = function (r) { return sameKey(r.address, wanted); };
    var here = (w.identities || []).filter(is)[0], from = (w.portable || []).filter(is)[0], vault = (w.in_vault || []).filter(function (r) { return r.has_keys && is(r); })[0];
    if (here || from) offered = function () {
      var r = document.querySelector(here ? 'input[value="room:' + here.identity + '"]' : 'input[value="reuse:' + from.identity + '"]');
      if (!r) return;
      showConfirm(!here || !!NEVER_SENT_STEPS[here.step]);
      r.checked = true; r.dispatchEvent(new Event('change')); $('go').focus();
    };
    else if (vault) offered = function () { kept = vault; $('own-again').click(); };
    // one that has asked or joined already sends nothing by going on
    var stop = !c || c.kind !== 'room' || !!NEVER_SENT_STEPS[c.row.step];
    if (stop) $('go').disabled = true;
    else $('will-happen').hidden = false;
    var says = $('invite-for-text'); says.textContent = '';
    [['Invited address: ', wanted], ['You chose: ', fresh1 ? 'a new identity, which would have a new address' : at]].forEach(function (l, i) {
      if (i) says.appendChild(document.createElement('br'));
      var v = document.createElement('span'); v.className = fresh1 && i ? '' : 'mono'; v.textContent = l[1];
      says.appendChild(document.createTextNode(l[0])); says.appendChild(v);
    });
    $('invite-for-next').textContent = (offered
               ? 'This computer has the invited address.' + (!here && !from && vault.status !== 'active'
                  ? ' It was set aside or retired in this archive. Use it only if you know why.' : '')
               : 'This computer does not have the invited address. If it is yours, open the link on the computer that has it, or bring it back here. ' +
                 'If not, ask for an invite for your own address.');
    if (offered) { $('invite-for-use').textContent = 'Use the invited address'; $('invite-for-use').hidden = false; }
  }
  $('invite-for-use').addEventListener('click', function () { showError(''); if (offered) offered(); });
  function choose(c) { chosen(c); forAddress(c); }
  function chosen(c) {
    var inHave = c && (c.kind === 'have' || c.kind === 'reuse');
    if (!inHave) {
      // a top-level pick outside “from another archive”: nothing nested stays picked (or highlighted)
      Array.prototype.forEach.call(document.querySelectorAll('input[name=have]'), function (r) { r.checked = false; });
    }
    if (c && c.kind === 'have') {
      // the parent card: the second group opens with NOTHING picked in it yet, so the person picks exactly one
      Array.prototype.forEach.call(document.querySelectorAll('input[name=have]'), function (r) { r.checked = false; });
    } else if (inHave) {
      var parent = document.querySelector('input[name=who][value^="have:"]');
      if (parent) parent.checked = true;
    }
    choice = c;
    Array.prototype.forEach.call(document.querySelectorAll('.who-option'), function (l) {
      l.classList.toggle('selected', l.querySelector('input').checked);
    });
    $('have-list').hidden = !inHave;
    $('reuse-extra').hidden = !(c && c.kind === 'reuse') || $('who').classList.contains('confirm');
    $('restore').hidden = true;
    $('wallet-box').hidden = true;
    // a change of mind after Continue: the steps below belonged to the other choice
    $('steps').hidden = true; $('as-identity').hidden = true;
    setStep(null);
    var will = $('will-happen'), go = $('go');
    go.disabled = !c || c.kind === 'have';
    if (c && c.kind === 'have') {
      will.className = 'will-happen';
      will.textContent = 'Pick which of your identities on other archives joins ' + dep + ' — the same address on both. Nothing is done until you press Continue.';
      go.textContent = 'Continue';
      return;
    }
    if (!c) {
      will.className = 'will-happen';
      will.textContent = 'Choose who you join ' + dep + ' as — nothing is done until you press Continue.';
      return;
    }
    will.className = 'will-happen chosen';
    if (c.kind === 'room') {
      will.textContent = 'Nothing new is minted. You carry on as ' + c.row.identity + ' (' + (c.row.address || 'no address yet') +
                         ') on ' + dep + ', where it stands: ' + (STEP_WORDS[c.row.step] || c.row.step) + '.';
      go.textContent = 'Continue as ' + c.row.label;
    } else if (c.kind === 'mint') {
      var n = (whoData.identities || []).length;
      will.textContent = 'A NEW identity will be minted for ' + dep + ' on this machine: new keys and a new address. ' +
                         'Its 24 words are shown once on this page for you to write down; its keys go only to your ' +
                         'operator vault.' + (n ? ' This room already holds ' + n + ' here; this makes another, with a label of its own.' : '');
      go.textContent = 'Continue — mint a new identity';
    } else if (c.kind === 'wallet') {
      will.textContent = 'Your browser wallet keeps the chain key; this room never sees it. Continue asks the wallet ' +
                         'which account joins ' + dep + ' and to sign in (one approval). The room then makes an ' +
                         'encryption key for it here, which you back up as a file, and the join request is signed in ' +
                         'the wallet (two more approvals).';
      go.textContent = 'Continue — use my browser wallet';
    } else if (c.kind === 'words') {
      will.textContent = 'Nothing new is minted. Continue opens a form for your recovery words — 12 or 24 (or your backup file, opened here ' +
                         'in your browser); the room checks that ' + dep + '’s chain seats that address before anything is kept.';
      go.textContent = 'Continue — bring back my identity';
    } else {
      if ($('who').classList.contains('confirm')) {
        will.textContent = 'You join ' + dep + ' as ' + c.row.label + ', with your address ' + c.row.address + '.' +
                           (c.row.archives.length ? ' It is the same address you have in ' + c.row.archives.join(', ') +
                            ', so people can see you are one person.' : '');
        go.textContent = 'Join as ' + c.row.label;
        return;
      }
      $('reuse-ok-row').hidden = !c.row.archives.length;       // an address in no archive yet joins nothing together
      will.textContent = !c.row.archives.length ? 'No new keys: you join ' + dep + ' as ' + c.row.label + ', with your address ' +
                         c.row.address + '.' : 'No new keys: ' + c.row.label + '’s keys join ' + dep + ', so your address ' + c.row.address +
                         ' is the same on ' + c.row.archives.join(', ') + ' and ' + dep + '. Anyone who reads both chains ' +
                         'sees one person, and that cannot be undone.';
      go.textContent = 'Continue as ' + c.row.label + ' (same address)';
    }
  }
  // both speak of the archive and identity the page was on
  function clearNotes() { notice(''); $('collect-note').textContent = ''; }
  function goOn() {
    var c = choice;
    showError('');
    if (!c) return showError('choose who you join ' + dep + ' as');
    // new words that could not be shown yet are still held here: only going on as their own identity keeps them
    if ((shown || minting) && !(shown && c.kind === 'room' && c.row.identity === shown.identity)) {
      if (!mayLeaveWords()) return;
      forgetWords();
    }
    gen += 1;                 // what was asked for an earlier choice (a restore, a wallet) paints nothing over this one
    clearNotes();
    again = false;
    if (c.kind === 'room') {
      ident = c.row.identity; fresh = false; pinUrl();
      return refresh();
    }
    if (c.kind === 'mint') {
      ident = null; fresh = true; expect = String((whoData.identities || []).length);
      return refresh();
    }
    if (c.kind === 'wallet') {
      var box = $('wallet-box'), on = dep, my = gen;
      box.hidden = false;
      if (!window.rrWallet) return showError('the wallet script did not load — reload the page');
      window.rrWallet.connect(on, box, function (r) {
        if (my !== gen || dep !== on) {
          // the person moved on while the wallet was answering: the identity WAS added on `on`, so say so
          showError('Your wallet identity ' + r.identity + ' was added on ' + on + ' — choose ' + on + ' again to ' +
                    'go on joining with it.');
          return;
        }
        box.hidden = true;
        ident = r.identity; fresh = false; pinUrl();
        return loadWho().then(refresh);
      });
      return;
    }
    if (c.kind === 'words') {
      $('restore').hidden = false;
      var f = $('restore-form');
      var link = $('link').value.trim();
      // never an invite's token into a visible field: the restore needs none
      var clean = window.rrRestoreFirst.stripInvite(link);
      if (clean.link && !clean.refused && !f.intake_url.value) f.intake_url.value = clean.link;
      f.words.focus();
      return null;
    }
    if (c.row.archives.length && !$('who').classList.contains('confirm') && !$('reuse-ok').checked) return showError('tick “I understand: the SAME address on both archives” first');
    var fd = new FormData();
    fd.append('from_archive', c.row.from_archive);
    fd.append('identity', c.row.identity);
    fd.append('confirm', 'same-address');
    var lab = $('reuse-label') && $('reuse-label').value.trim();
    if (lab) fd.append('label', lab);
    var my = gen, on = dep;
    var p = fetch('/api/join/' + encodeURIComponent(dep) + '/reuse', { method: 'POST', body: fd }).then(parse);
    return window.busy.wrap($('go'), p, { label: 'adding your identity…' }).then(function (res) {
      if (my !== gen) {                                      // they chose something else meanwhile; it WAS added, so say so
        if (res.ok) notice('Your identity ' + res.j.identity + ' was added on ' + on + '. Choose it there to go on with it.');
        return;
      }
      if (!res.ok) {
        // the only thing the confirm screen can still need: another name, when this one is taken in the archive
        if (/label/.test(res.j.error || '')) $('reuse-extra').hidden = false;
        return showError(res.j.error || res.j.detail || ('HTTP ' + res.status));
      }
      ident = res.j.identity; fresh = false; pinUrl();
      return loadWho().then(refresh);
    });
  }
  // Continue opens the next part BELOW the choice; on a short screen that part is off the bottom and it looks as if
  // nothing happened. Once the step is painted, bring it (or the error, if there is one) into view.
  function bringIntoView() {
    var t = (!errEl.hidden && errEl.textContent) ? errEl
          : !$('restore').hidden ? $('restore')
          : !$('as-identity').hidden ? $('as-identity')
          : !$('steps').hidden ? $('steps') : null;
    if (!t || !t.scrollIntoView) return;
    var calm = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    t.scrollIntoView({ behavior: calm ? 'auto' : 'smooth', block: 'start' });
    // the control that was pressed may have folded away: the keyboard goes on from what opened, never out of a field
    var at = document.activeElement;
    if (!at || at === document.body || !at.offsetParent) { t.setAttribute('tabindex', '-1'); t.focus({ preventScroll: true }); }
  }
  $('go').addEventListener('click', function () {
    var p = goOn();
    Promise.resolve(p).then(null, function (e) { showError(String(e)); }).then(bringIntoView);
  });

  // the check: a few of the words, each by its number. Positions come from the mint; after a reload (the words are
  // gone from the page) the page picks its own across the phrase's count, which /state reports (`backup_words_n`).
  // A phrase longer than 12 gets one position from each half, as the server requires — the second half of the paper
  // is part of the backup too.
  var FIRST_HALF = 12;
  // chosen once per identity and count, so a refresh never wipes words already typed — and switching to an identity
  // with another count (12 ↔ 24) picks afresh instead of asking for a word that phrase does not have
  var picked = null, pickedFor = null;
  function rand(lo, hi) { return lo + Math.floor(Math.random() * (hi - lo + 1)); }
  function pickPositions(n, who) {
    n = n || FIRST_HALF;
    var key = (who || '') + '#' + n;
    if (picked && pickedFor === key) return picked;
    pickedFor = key;
    var chosen = n > FIRST_HALF ? [rand(1, FIRST_HALF), rand(FIRST_HALF + 1, n)] : [];
    while (chosen.length < 3) {
      var p = rand(1, n);
      if (chosen.indexOf(p) < 0) chosen.push(p);
    }
    picked = chosen.sort(function (a, b) { return a - b; });
    return picked;
  }
  var wordsN = null;     // the pending backup's word count, from /state — known after a reload too
  var bornNative = false, walletNow = false;   // from /state: a born-post-quantum-native identity has two phrases (N5)
  function renderChecks(positions, boxId, prefix, what) {
    var box = $(boxId || 'words-checks');
    if (!box) return;
    var want = positions.join(',');
    if (box.getAttribute('data-positions') === want) return;
    box.setAttribute('data-positions', want);
    box.textContent = '';
    positions.forEach(function (n) {
      var lab = document.createElement('label');
      lab.className = 'word-check mono';
      lab.appendChild(document.createTextNode((what || 'word') + ' ' + n));
      var inp = document.createElement('input');
      inp.name = (prefix || 'w') + n; inp.required = true; inp.autocomplete = 'off';
      inp.setAttribute('autocapitalize', 'off'); inp.spellcheck = false;
      lab.appendChild(inp);
      box.appendChild(lab);
    });
  }
  // the PQ words' check (N5): shown only for a born-native identity; a wallet identity has no account words to check
  var pqPicked = null, pqPickedFor = null;
  function pqPositions(who) {
    if (shown && shown.pqPositions && shown.pqPositions.length) return shown.pqPositions;
    if (pqPicked && pqPickedFor === who) return pqPicked;
    var keep = picked, keepFor = pickedFor;
    picked = null; pickedFor = null;
    pqPicked = pickPositions(24, 'pq:' + who); pqPickedFor = who;
    picked = keep; pickedFor = keepFor;
    return pqPicked;
  }
  function renderPqChecks() {
    var on = bornNative;
    $('pq-ask').hidden = !on; $('pq-checks').hidden = !on;
    if (on) renderChecks(pqPositions(dep + '/' + ident), 'pq-checks', 'p', 'PQ word');
    else { var b = $('pq-checks'); b.textContent = ''; b.removeAttribute('data-positions'); }
    // a wallet identity has no account words here: only its PQ words are asked back
    var wc = $('words-checks'); if (wc) wc.hidden = walletNow;
    Array.prototype.forEach.call(document.querySelectorAll('#words-checks input'), function (i) { i.required = !walletNow; });
  }
  // PAGE 1 / PAGE 2 of the backup. `written` turns page 1 (the words, the paper-only warning, “I've written them
  // down”, the backup-file alternative) into page 2 (the words gone from the page, a few asked for by number). After
  // a reload the words are no longer in this page at all, so only page 2 (and the file) can be shown.
  var written = false;
  var pqWritten = false;    // N5: page 1b (the PQ words) passed — then page 2 asks some of BOTH phrases back
  // THE TWO WAYS, EQUALS: the words on paper, or the encrypted file. The radio says which panel is shown; the
  // words stay in memory either way until the backup is recorded, so switching back and forth loses nothing.
  function backupWay() { var r = document.querySelector('input[name=backup-way]:checked'); return r ? r.value : 'words'; }
  Array.prototype.forEach.call(document.querySelectorAll('input[name=backup-way]'), function (r) {
    r.addEventListener('change', function () {
      Array.prototype.forEach.call(document.querySelectorAll('.backup-ways .who-option'), function (l) {
        l.classList.toggle('selected', l.querySelector('input').checked);
      });
      showError(''); renderWords();
    });
  });
  function renderWords() {
    var once = $('words-once'), list = $('words-list'), check = $('words-check');
    if (!once || !list || !check) return;
    list.textContent = '';
    var page1 = !!shown && !written;
    var page1b = !!shown && !!shown.pq && written && !pqWritten;     // the 24 PQ words, on their own page (N5)
    var pqList = $('pq-list'); if (pqList) pqList.textContent = '';
    if (page1b && pqList) {
      shown.pq.forEach(function (w) { var li = document.createElement('li'); li.textContent = w; pqList.appendChild(li); });
    }
    var pw = $('pq-warning'); if (pw) pw.textContent = page1b ? (shown.pqWarning || '') : '';
    $('pq-once').hidden = !page1b;
    var twoPhrases = !!(shown && shown.pq) || bornNative;
    $('words-what').hidden = twoPhrases; $('words-what-pq').hidden = !twoPhrases;
    var paper = $('words-paper'); if (paper) paper.textContent = '';
    if (page1 && paper && shown.paper) {
      var d = new Date(), pad = function (x) { return (x < 10 ? '0' : '') + x; };
      [['Identity', shown.paper.label], ['Archive', shown.paper.archive === OWN ? '' : shown.paper.archive], ['Address', shown.paper.address],
       ['Date', d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate())]].forEach(function (kv) {
        if (!kv[1]) return;
        var row = document.createElement('div'); row.textContent = kv[0] + ': ' + kv[1]; paper.appendChild(row);
      });
    }
    if (page1) {
      shown.words.forEach(function (w) {
        var li = document.createElement('li'); li.textContent = w; list.appendChild(li);
      });
    }
    // the count said on the page is the phrase's own (24 for a new mint, 12 for an older identity); unknown → no number
    var n = shown ? shown.words.length : wordsN;
    Array.prototype.forEach.call(document.querySelectorAll('.words-n'), function (el) {
      el.textContent = n ? String(n) : '';
    });
    Array.prototype.forEach.call(document.querySelectorAll('.words-way'), function (el) {
      el.textContent = n ? 'the ' + n : 'your recovery';
    });
    once.hidden = !page1;
    check.hidden = page1 || page1b;
    renderPqChecks();
    $('words-back').hidden = !shown;                     // only while the words are still in this page's memory
    var file = backupWay() === 'file';
    $('way-words').hidden = file;
    $('file-backup').hidden = !file;
  }
  function forgetWords() {
    shown = null; written = false; pqWritten = false;
    var pl = $('pq-list'); if (pl) pl.textContent = '';
    var pw = $('pq-warning'); if (pw) pw.textContent = '';
    var po = $('pq-once'); if (po) po.hidden = true;
    var list = $('words-list'); if (list) list.textContent = '';
    var pp = $('words-paper'); if (pp) pp.textContent = '';
    var once = $('words-once'); if (once) once.hidden = true;
  }
  $('words-written').addEventListener('click', function () {
    written = true; showError(''); renderWords();
    var first = document.querySelector('#words-checks input'); if (first) first.focus();
  });
  $('words-back').addEventListener('click', function () {
    // back to the first page of the phrases (the account words); the PQ words come again after them
    written = false; pqWritten = false; renderWords();
  });
  $('pq-written').addEventListener('click', function () {
    pqWritten = true; showError(''); renderWords();
    var first = document.querySelector('#words-checks input, #pq-checks input'); if (first) first.focus();
  });
  $('pq-back').addEventListener('click', function () { written = false; pqWritten = false; renderWords(); });
  function openAs(e) {
    var to = this.getAttribute('data-switch-to'), a = this.getAttribute('data-archive'), href = this.href;
    if (!to || !a) return;                     // already the active identity: an ordinary link
    e.preventDefault();
    var fd = new FormData(); fd.append('identity', to);
    fetch('/api/archives/' + encodeURIComponent(a) + '/identities/active', { method: 'POST', body: fd }).then(parse)
      .then(function (r) {
        if (!r.ok) return showError(r.j.error || r.j.detail || ('HTTP ' + r.status));
        location.href = href;
      }).catch(function (err) { showError(String(err)); });
  }
  $('open-archive').addEventListener('click', openAs);
  $('first-steps').addEventListener('click', openAs);
  $('backup-again-cancel').addEventListener('click', function () {
    again = false; showError(''); refresh();
  });
  $('backup-again-btn').addEventListener('click', function () {
    again = true;
    var r = document.querySelector('input[name=backup-way][value=file]');
    if (r) { r.checked = true; r.dispatchEvent(new Event('change')); }
    var done = $('file-saved'); if (done) done.hidden = true;
    refresh().then(function () { var pw = $('file-pw'); if (pw) pw.focus(); });
  });

  // WHERE THE CUSTODIAN IS ON THE SEAT, in words (seat_words.js). Only a poll brings it (the room reads the intake's
  // `seat` then), so nothing is shown before the first poll, and one answer is never carried to another identity.
  var seatPolled = null;      // {seat, key} from the last Poll
  function showSeat(waiting) {
    var el = $('seat-progress');
    if (!el) return;
    if (!waiting || !seatPolled || !window.rrSeatWords.shows(seatPolled, dep, ident)) { el.hidden = true; el.textContent = ''; return; }
    var w = window.rrSeatWords.seatWords(seatPolled.seat, Date.now());
    el.className = 'note mono' + (w.slow ? ' danger' : '');
    el.textContent = w.text;
    el.hidden = false;
  }
  // ONE STEP AT A TIME (2026-12-28: everything stayed open at once, so a second link could be pasted in the middle of a
  // join, and people clicked away while waiting and never came back to unwrap). A part that is done folds to one line that
  // says what was chosen, with a button to choose again; only the part to do now is open. `where` is read from the page:
  // no archive yet, an archive and no step, or a step.
  // A JOIN THAT WAS SENT IS NOT LEFT BY ACCIDENT: until its keys are unwrapped the browser asks before the page is left,
  // the page asks for the answer by itself, and every other page leads back here (way_back.js).
  var stepNow = null, askTimer = null, asking = false, askError = null;
  var ASK_EVERY = 15000;
  function unfinished() { return stepNow === 'waiting' || stepNow === 'register'; }
  // the page's own heading (set up, or join another), which the server chose; an archive's name once one is chosen
  var SETUP = $('join-title').textContent;
  function fold() {
    var onOwn = dep === OWN, making = onOwn && fresh, first = !dep && view === 'first', addr = (!dep || onOwn) && !making && view === 'address';
    $('own-first').hidden = !first; $('own-address').hidden = !addr;
    $('join-title').textContent = dep && !onOwn ? 'Join ' + dep : making && addingMore ? 'Add another address' : SETUP;
    $('own-intro').hidden = !(first || addr || making); $('own-wallet-line').hidden = !first;
    $('own-back').hidden = !making;
    $('mint-title').textContent = making ? 'Make your identity' : 'Mint the new identity';
    $('mint-go').textContent = making ? 'Make my identity' : 'Mint identity';
    $('mint-sub').hidden = making;
    $('pick-title').textContent = addr ? 'The link they send you' : '1 · Which archive';
    $('link-label').textContent = addr ? 'Invite link' : 'Archive link';
    $('new-identity-second').hidden = addr;
    // the backup panel is one, and shows where the identity is: on the address screen, or beside an archive's step
    var parts = $('backup-parts'), at = onOwn ? $('own-backup') : $('steps');
    if (parts.parentNode !== at) at.insertBefore(parts, at === $('steps') ? $('step-deposit') : null);
    if (onOwn) {
      $('join-intro').hidden = $('restore-line').hidden = $('done-archive').hidden = $('who').hidden = $('done-who').hidden = true;
      $('pick-archive').hidden = making;
      return;
    }
    var where = !dep || $('who').getAttribute('data-ready') !== '1' ? 'archive' : $('steps').hidden ? 'who' : 'step';
    $('join-intro').hidden = where !== 'archive' || first || addr;
    $('restore-line').hidden = where !== 'archive' || addr;
    $('pick-archive').hidden = where !== 'archive' || first;
    $('done-archive').hidden = where === 'archive';
    $('done-archive-name').textContent = dep || '';
    $('who').hidden = where !== 'who';
    $('done-who').hidden = where !== 'step';
  }
  function setStep(step) {
    var before = stepNow;
    stepNow = step;
    fold();
    clearTimeout(askTimer);
    if (step === 'waiting') askTimer = setTimeout(askByItself, ASK_EVERY);
    if (before !== step && window.rrUnfinishedJoin) window.rrUnfinishedJoin.round();
  }
  // words shown once are lost with the step that shows them: said before the page moves off it
  function mayLeaveWords() {
    if (minting) { showError('Your identity is being made. Its recovery words come next and are shown only once, so wait for them.'); return false; }
    return !shown || window.confirm('Your recovery words are on this page and are shown only once. If you have not written ' +
                                    'them down, press Cancel. Leave this step?');
  }
  function askByItself() {
    if (stepNow !== 'waiting') return;
    if (document.hidden || asking) { askTimer = setTimeout(askByItself, ASK_EVERY); return; }
    var d0 = dep, i0 = ident, here = place();
    asking = true;
    api('/poll').then(function (r) {
      asking = false;
      if (!here() || stepNow !== 'waiting') return;
      if (!r.ok) {
        // said, and asked again: a computer that has just woken up has no network for a moment
        askError = r.j.error || r.j.detail || ('HTTP ' + r.status);
        showError(askError);
        askTimer = setTimeout(askByItself, ASK_EVERY * 2);
        return;
      }
      if (askError && errEl.textContent === askError) showError('');
      askError = null;
      seatPolled = { seat: r.j.seat || null, key: window.rrSeatWords.key(d0, r.j.identity || i0) };
      if (r.j.step !== 'waiting') return refresh().then(bringIntoView);
      showSeat(true);                     // still waiting: nothing else is painted again, so nothing typed is lost
      askTimer = setTimeout(askByItself, ASK_EVERY);
    }).catch(function () { asking = false; if (here() && stepNow === 'waiting') askTimer = setTimeout(askByItself, ASK_EVERY); });   // offline
  }
  window.addEventListener('beforeunload', function (e) {
    if (!shown && !minting && !unfinished()) return;             // `shown`: words on the page that no other page can show
    e.preventDefault(); e.returnValue = '';
  });
  function refresh() {
    if (!dep) return Promise.resolve();
    if (fresh) {
      // a NEW identity has no state yet: the only step is the mint
      $('steps').hidden = false;
      ['mint', 'deposit', 'waiting', 'register', 'done', 'rejected'].forEach(function (k) {
        $('step-' + k).hidden = (k !== 'mint');
      });
      $('backup-notice').hidden = true;
      $('backup-again').hidden = true; again = false;
      showAs();
      setStep('mint');
      return Promise.resolve();
    }
    var my = gen, here = place();
    return fetch('/api/join/' + encodeURIComponent(dep) + '/state' + who()).then(parse)
      .then(function (r) {
        if (!here()) return;         // an answer for an archive or identity no longer on screen paints nothing
        if (!r.ok) throw new Error(r.j.error || r.j.detail || ('HTTP ' + r.status));
        var s = r.j;
        // words shown once are never dropped for, or shown as, another identity's
        if (shown && shown.identity && (s.identity || ident) !== shown.identity) {
          return showError('The recovery words of ' + shown.identity + ' are still on this page. Write them down before anything else.');
        }
        if (s.step === 'misconfigured') throw new Error(s.error);     // said, and asked again while new words wait
        if (s.step === 'custodian') return showError(s.error);
        if (s.step === 'choose') {
          return showError('This archive has several identities here and none is active — choose one ' +
                           'from the “as …” switcher at the top of the page.');
        }
        if (!ident && s.identity) ident = s.identity;   // pin the seat this wizard is working on
        showAs();
        $('steps').hidden = dep === OWN;        // no archive: only the backup panel shows, on the address screen
        ['mint', 'deposit', 'waiting', 'register', 'done', 'rejected'].forEach(function (k) {
          $('step-' + k).hidden = (s.step !== k);
        });
        resending(false);
        // nothing can be sent before this backup (the room refuses it), so sending is not offered beside it
        if ((s.born_native || s.one_phrase) && s.backup_pending) $('step-deposit').hidden = true;
        showSeat(s.step === 'waiting');
        setStep(dep === OWN ? null : s.step);
        if (dep === OWN) $('own-todo').hidden = !s.backup_pending || (me && me.backed_up);
        // the standing reminder rides ALONGSIDE the step, never instead of it
        var notice = $('backup-notice');
        pendingNow = !!(s.minted && s.backup_pending);
        if (dep === OWN && me && me.backed_up && !shown) pendingNow = false;       // the same keys are backed up in an archive: done
        if (pendingNow) again = false;               // the gate itself is open again: the ordinary panel shows
        var extra = again && !!s.minted;             // “another backup file” for an identity already backed up
        if (notice) notice.hidden = !(pendingNow || extra);
        $('backup-again').hidden = !(s.minted && !pendingNow && !again);
        // a browser-wallet identity was never asked for a backup: the file is an option, not a record of one
        $('backup-again-text').textContent = s.signer === 'extension'
          ? 'Your chain key is in your browser wallet. Optional: keep a copy of this room’s encryption key for it.'
          : 'This identity is backed up.';
        // A WALLET IDENTITY has no recovery words here (the wallet holds its chain key): its backup is the file alone
        var wallet = s.signer === 'extension';
        // one phrase: the words alone do not bring it back, so its backup is the file alone too
        var single = !!s.one_phrase && !extra;
        $('one-phrase-line').hidden = !single;
        if ((wallet || single) && backupWay() !== 'file') {
          var fr = document.querySelector('input[name=backup-way][value=file]');
          if (fr) { fr.checked = true; fr.dispatchEvent(new Event('change')); }
        }
        $('backup-ways').hidden = $('backup-ways-line').hidden = extra || wallet || single;
        $('wallet-backup-line').hidden = !wallet;
        $('file-what').textContent = wallet ? 'A file holding this identity’s encryption key'
                                            : 'One file with everything needed to bring this identity back';
        $('backup-title').textContent = extra ? 'Save an encrypted backup file'
                                      : wallet ? 'Back up your encryption key'
                                      : single ? 'Back up this identity' : 'Back up your new identity';
        $('backup-again-cancel').hidden = !extra;
        if (extra) renderWords();
        bornNative = !!s.born_native; walletNow = s.signer === 'extension';
        var again2 = $('pq-warning-again');
        if (again2) { again2.textContent = s.pq_warning || ''; again2.hidden = !s.pq_warning; }
        if (pendingNow) {
          wordsN = s.backup_words_n || null;
          renderWords();
          renderChecks(shown && shown.positions.length ? shown.positions : pickPositions(wordsN, dep + '/' + ident));
        } else if (shown) {
          forgetWords();
        }
        var rk = $('restored-keys');
        if (rk) { rk.hidden = !s.restored; $('register').hidden = !!s.restored; }
        if (s.address) $('addr').textContent = s.address;
        if (s.receipt) $('req-uuid').textContent = s.receipt.uuid || '';
        if (s.keyring_path) {
          $('ring').textContent = s.keyring_path + '  (' + s.keyring_books.length + ' book(s))';
        }
        // REACHABILITY, on every visit. The register response is shown once and an operator who missed
        // it had no way to learn that their address never got pointed at their principal book — the room
        // computed that fact and threw it away.
        var pc = s.principal_channel, reach = $('reach'), fix = $('reach-fix');
        if (reach) {
          if (!pc) { reach.textContent = ''; if (fix) fix.hidden = true; }
          else if (pc.set) {
            reach.className = 'note mono ok';
            reach.textContent = 'reachable — your address points at principal book channel ' +
                                (pc.channel != null ? pc.channel : pc.expected);
            if (fix) fix.hidden = true;
          } else {
            reach.className = 'note mono danger';
            reach.textContent = (pc.error ? pc.error + ' — ' : '') + (pc.note || 'not reachable yet');
            if (fix) fix.hidden = false;
          }
        }
        showGrants(s.step === 'done' ? s.grants : null);
        if (s.step === 'done') showRecords(my);
        var into = $('open-archive');
        if (into && s.step === 'done') {
          // AS THE IDENTITY THIS STEP SHOWS. Home acts as the archive's ACTIVE identity; choosing a card here
          // only pins `?identity=` per request, so a registered B beside an active A would open as A.
          var shownAs = s.identity || ident || '', active = (whoData && whoData.active) || '';
          var other = !!(shownAs && active && shownAs !== active);
          into.href = '/?archive=' + encodeURIComponent(dep);
          into.textContent = 'Open ' + dep + (other ? ' as ' + shownAs.split('--')[0] : '') + ' →';
          var steps = $('first-steps');
          steps.href = '/wizards/' + encodeURIComponent(dep);
          [into, steps].forEach(function (a) {
            a.setAttribute('data-archive', dep);
            a.setAttribute('data-switch-to', other ? shownAs : '');
            a.title = other ? 'makes ' + shownAs + ' the active identity on ' + dep + ', then opens it' : '';
          });
        }
        if (s.step === 'rejected') {
          $('reject-reason').textContent =
            (s.response_status || 'answered') + (s.response_reason ? ' — ' + s.response_reason : '');
        }
      })
      .catch(function (e) {
        if (!here()) return;
        showError(e && e.message ? e.message : String(e));
        // new words are in this page and nowhere else: it goes on trying until it can show them
        if (shown) setTimeout(function () { if (here()) { showError(''); refresh(); } }, 3000);
      });
  }

  // WHAT THE CUSTODIAN FILED IN YOUR PRINCIPAL BOOK, on the Registered step: the whoami (`/whoami.yobj`) and
  // the directory record (YIP-0034 `/identity.json`). An older seat that has only the actant copy, or nothing
  // yet, is told so in words — a missing directory record is the custodian's step, not something you broke.
  // WHAT A PRE-APPROVED INVITE BROUGHT, on the Registered step: the custodian's seat applied every grant of the
  // invite in the join itself, and Packet 2 says what came of each. One plain line per grant; one that did not
  // land says so, with the custodian's reason. Pure, so it is tested under node; the DOM is built with
  // textContent only, since every word here came from the custodian's packet.
  function grantLines(grants) {
    var ACCESS = { writer: 'write', reader: 'read', write: 'write', read: 'read' };
    var out = [];
    (Array.isArray(grants) ? grants : []).forEach(function (g) {
      if (!g || typeof g !== 'object') return;
      var text, cls = '';
      if (g.kind === 'project') {
        text = 'project ' + g.project_id + (g.role ? ' as ' + g.role : '');
        var books = (Array.isArray(g.books) ? g.books : []).map(function (b) {
          var what = b.purpose ? b.purpose + ' book' : (b.label || b.book_uuid);
          return what + ' — ' + (ACCESS[b.tier] || 'access not stated') + (b.key ? '' : ', no key yet');
        });
        if (books.length) text += ' (' + books.join(', ') + ')';
      } else if (g.kind === 'book') {
        text = (g.label || g.book_uuid) + ' — ' + (ACCESS[g.access] || 'access not stated');
      } else {
        return;
      }
      // `reason` is the archivist's FIXED wording for the joiner ("…; your custodian has been told" / "you were
      // given access, but the book's key could not be sealed to you yet"), so it is said as it is; only a row
      // without one gets the room's own words
      if (g.outcome === 'failed') {
        text = 'not granted: ' + text + ' — ' + (g.reason || 'it did not complete; ask your custodian') + '.';
        cls = 'danger';
      } else if (g.outcome === 'seated_no_key') {
        text += ' — ' + (g.reason || 'you were given access, but the key did not come with this answer') +
                '. Ask your custodian to send it.';
        cls = 'warn';
      }
      out.push({ text: text, cls: cls });
    });
    return out;
  }

  // WHAT THE INVITE BRINGS, BEFORE THE DEPOSIT (archivist A1; OAR room-layer plan R3): the lookup's `brings`, from
  // the custodian's preview at the intake. One plain line per grant. Pure, so it is tested under node; the DOM is
  // built with textContent only, since every word came from the intake.
  function bringsLines(brings) {
    var ACCESS = { write: 'read and write', read: 'read' };
    // A NAMESPACE SEAT, by the chain's own rule (pallet-metarium `is_namespace_governor`, runtime 108): an actant writes to
    // that namespace's channel, and manages the seats of every channel below it (it may seat itself there too), but
    // writes to none of them until it is seated. A listener reads that one channel; nothing below comes with it.
    var SEAT = { actant: 'read and write here, and you manage who has access to everything under it', listener: 'read' };
    var out = [];
    if (!brings || typeof brings !== 'object') return out;
    (Array.isArray(brings.namespaces) ? brings.namespaces : []).forEach(function (n) {
      if (n && typeof n.path === 'string' && n.path && SEAT[n.seat]) out.push(n.path + ': ' + SEAT[n.seat]);
    });
    (Array.isArray(brings.projects) ? brings.projects : []).forEach(function (p) {
      if (p && typeof p.project_id === 'string' && p.project_id) {
        out.push('project ' + p.project_id + (typeof p.role === 'string' && p.role ? ' as ' + p.role : ''));
      }
    });
    (Array.isArray(brings.books) ? brings.books : []).forEach(function (b) {
      if (!b || typeof b.label !== 'string' || !b.label || !ACCESS[b.access]) return;
      var ch = typeof b.channel === 'number' && b.channel > 0 ? ' (channel ' + b.channel + ')' : '';
      out.push(b.label + ch + ': ' + ACCESS[b.access]);
    });
    return out;
  }

  function showBrings(brings) {
    var box = $('invite-brings');
    if (!box) return;
    box.textContent = '';
    var lines = bringsLines(brings);
    box.hidden = !lines.length && !linkInfo;
    if (!lines.length) {
      // nothing published is said as that, never guessed
      if (linkInfo) {
        var none = document.createElement('p'); none.className = 'sub';
        none.textContent = brings && (brings.namespaces_unreadable || brings.unreadable)
          ? 'This invite gives access that this room could not read. Ask the custodian what it is before you join.'
          : 'This room could not see what access this link gives. The custodian decides that.';
        box.appendChild(none);
      }
      return;
    }
    var head = document.createElement('p'); head.className = 'sub'; head.textContent = 'This invite gives you:';
    box.appendChild(head);
    var ul = document.createElement('ul');
    lines.forEach(function (l) { var li = document.createElement('li'); li.textContent = l; ul.appendChild(li); });
    box.appendChild(ul);
    var after = document.createElement('p'); after.className = 'note';
    after.textContent = (brings.namespaces_unreadable || brings.unreadable ? 'Part of this invite could not be read, so this list may not be complete. ' : '') +
      'You get this when the custodian accepts your request.';
    box.appendChild(after);
  }

  // A FRAGMENT INVITE LINK (D2): `/join#invite=<the intake link>`. A fragment is never sent to a server, so the
  // token reaches no log and no URL the room serves. Pure: the intake link, or null when the fragment names none.
  function inviteFromHash(hash) {
    var h = String(hash || '').replace(/^#/, '');
    if (h.indexOf('invite=') !== 0) return null;
    var v = h.slice('invite='.length);
    // an encoded link (`https%3A%2F%2F…`) is decoded; one put in as it is (`https://…`) is taken as it is, so a
    // token's own percent-escapes are never decoded twice
    if (v.indexOf('://') < 0) {
      try { v = decodeURIComponent(v); } catch (e) { /* not percent-encoded: taken as it is */ }
    }
    v = v.trim();
    return v || null;
  }

  function showGrants(grants) {
    var box = $('grants');
    if (!box) return;
    box.textContent = '';
    var lines = grantLines(grants);
    box.hidden = !lines.length;
    if (!lines.length) return;
    var head = document.createElement('p'); head.className = 'sub'; head.textContent = 'Your invite brought you:';
    box.appendChild(head);
    var ul = document.createElement('ul');
    lines.forEach(function (l) {
      var li = document.createElement('li'); li.textContent = l.text;
      if (l.cls) li.className = 'note ' + l.cls;
      ul.appendChild(li);
    });
    box.appendChild(ul);
  }

  function showRecords(my) {
    var box = $('records');
    if (!box) return;
    box.className = 'note mono';
    box.textContent = 'reading your principal book…';
    fetch('/api/archives/' + encodeURIComponent(dep) + '/records' + who()).then(parse)
      .then(function (r) {
        if (my !== gen) return;
        if (!r.ok) { box.className = 'note mono danger'; box.textContent = r.j.error || ('HTTP ' + r.status); return; }
        var j = r.j, d = j.directory || {}, rec = j.record || {};
        var w = (j.whoami && j.whoami.present) ? 'whoami ✓' : 'whoami missing';
        var dr;
        if (d.summary) {
          dr = 'directory record ✓' + (d.summary.handle ? ' (' + d.summary.handle + ')' : '');
        } else {
          dr = 'directory record missing — ' + (d.error || rec.error || rec.note || d.note ||
                                                'your custodian has not filed a directory record yet');
        }
        box.className = 'note mono ' + ((j.whoami && j.whoami.present && d.summary) ? 'ok' : 'warn');
        box.textContent = w + ' · ' + dr;
      })
      .catch(function (e) { if (my === gen) { box.className = 'note mono danger'; box.textContent = String(e); } });
  }

  // Every step here touches the chain — minting a key, depositing the join request, polling for the
  // custodian's answer, unwrapping the keyring — and each takes seconds. The button that started the
  // step wears the spinner, and it is handed back on the refusal path as surely as on the answer.
  // THE BUILD LINE AND THE AGE WARNING (design room-release-carries-pq-words §2). Shown on the mint step, before
  // anything is minted. A warning, never a lock: one tick lets the person go on (an offline machine must still work).
  var buildWarn = false, buildSettled = false;
  function loadBuild() {
    // the mint is held until the answer (or its failure) is in, so a slow check cannot be skipped by a fast click
    return fetch('/api/build-freshness').then(function (r) { if (!r.ok) throw new Error('status ' + r.status); return r.json(); }).then(function (v) {
      $('build-line').textContent = v.summary || '';
      buildWarn = !!v.warn;
      $('build-warn').hidden = !buildWarn;
      $('build-warn-msg').textContent = v.message || '';
    }).catch(function () { $('build-line').textContent = 'Could not check this room’s build.'; })
      .then(function () { buildSettled = true; var b = $('mint-form') && window.busy.submitOf($('mint-form')); if (b) b.disabled = false; });
  }
  (function () { var b = window.busy.submitOf($('mint-form')); if (b) b.disabled = true; loadBuild(); })();

  var namedByLink = '';     // the archive name the looked-up link put in the deposit form
  function wire(formId, path, label) {
    var form = $(formId), btn = window.busy.submitOf(form);
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      showError('');
      if (path === '/deposit' && !$('deposit-full-name').value.trim() && !$('no-name-ok').checked) {
        $('no-name-line').hidden = false;
        $('deposit-full-name').focus();
        return showError('Type your name as the custodian wrote it, or tick the box under it to send the request without one.');
      }
      if (path === '/mint' && !buildSettled) { return showError('Checking this room’s build; try again in a moment.'); }
      if (path === '/mint' && buildWarn && !$('build-warn-ok').checked) {
        return showError('This room may be out of date. Update it, or tick “Mint anyway” to go on.');
      }
      if (path === '/mint') { gen += 1; minting = true; }      // a restore still under way paints nothing over the words
      var d0 = dep, g0 = gen;                                    // not the identity: a mint makes it
      // a mint shows its words once, and a request can be sent once: neither may be walked away from half done
      holdChoice(true);
      var done = function () {
        holdChoice(false);
        if (path === '/mint') { minting = false; showError(''); }            // "wait for them" is over
      };
      window.busy.wrap(btn, api(path, e.target), { label: label })
        .then(function (r) {
          done();
          if (d0 !== dep || g0 !== gen) return;
          if (!r.ok) { showError(r.j.error || r.j.detail || ('HTTP ' + r.status)); }
          // a mint made a new identity: list it in section 2, selected, before its steps are shown. The words are shown
          // whether or not that list can be read
          else if (d0 === OWN) return ownMade(r.j.address);
          else { return path === '/mint' ? loadWho().catch(function () {}).then(refresh) : refresh(); }
        })
        .catch(function (err) { done(); if (d0 === dep && g0 === gen) showError(String(err)); });
    });
  }
  function holdChoice(on) { $('change-archive').disabled = $('change-who').disabled = on; }

  // ---------------------------------------------------------------- 1 · which archive
  // THE ARCHIVE'S NAME COMES FROM ITS LINK. A pasted link is looked up (the intake says what it calls the archive);
  // the name is shown, never typed. Only when this machine already holds that name for another chain is a local
  // alias asked for. An archive this room already holds is chosen by name, and the chosen one is marked.
  //
  // THE BUG THIS REPLACES (2026-11-29): Load with a NEW archive's link left the archive already on screen — the
  // one a `?archive=` link had opened, say `family` — showing its name, its identity and its "Registered" step
  // while the lookup ran, and for good when the lookup failed; nothing said which archive or identity was chosen.
  // Now every choice CLEARS the screen first (`resetView`), and an answer for an earlier choice is dropped (`gen`).
  function resetView() {
    gen += 1;
    dep = null; ident = null; fresh = false; whoData = null; choice = null; linkInfo = null; seatPolled = null;
    picked = null; pickedFor = null; wordsN = null;
    again = false;            // a backup-file panel opened for one identity never opens itself for the next
    var wr = document.querySelector('input[name=backup-way][value=words]');   // the next identity starts on the words
    if (wr && !wr.checked) { wr.checked = true; wr.dispatchEvent(new Event('change')); }
    view = null; aimed = null; changing = false; kept = null; $('own-again').hidden = true; showConfirm(false); $('own-todo').hidden = true;
    $('backup-notice').hidden = $('backup-again').hidden = true;
    $('dep').value = '';
    $('deposit-form').reset(); namedByLink = ''; resending(false);       // another archive's link, name or token never rides along
    clearNotes();
    $('who').setAttribute('data-ready', ''); rescueSub(); $('who-list').textContent = '';
    $('dep-name').textContent = ''; $('dep-host').textContent = ''; $('dep-held').textContent = '';
    $('will-happen').textContent = '';
    showBrings(null);
    $('invite-from').hidden = $('invite-for').hidden = true; offered = null;
    $('will-happen').hidden = false; $('invite-brings').classList.remove('not-yours');
    $('invite-ready').hidden = true;
    $('reuse-extra').hidden = true; $('reuse-ok').checked = false;
    $('have-list').hidden = true; $('have-list').textContent = ''; $('restore').hidden = true;
    $('file-saved').hidden = true;
    $('steps').hidden = true; $('as-identity').hidden = true;
    setStep(null);
    forgetWords();
    markHeld(null);
    showError('');
  }
  function markHeld(name) {
    Array.prototype.forEach.call(document.querySelectorAll('button.held'), function (b) {
      var on = b.getAttribute('data-dep') === name;
      b.setAttribute('aria-checked', on ? 'true' : 'false');
      b.classList.toggle('selected', on);
    });
  }
  // ---------------------------------------------------------------- 0 · your identity, then your address
  function loadOwn(want) {
    return fetch('/api/own').then(parse).then(function (r) {
      if (!r.ok) throw new Error(r.j.error || r.j.detail || ('HTTP ' + r.status));
      own = r.j;
      var pick = want || (me && me.address) || own.default;
      me = own.identities.filter(function (x) { return x.address === pick; })[0] || null;
      return own;
    });
  }
  // every archive's list waits for this once, so the identity already chosen is the one it offers to confirm
  var asked = params.get('own');
  var ownReady = loadOwn(asked && asked !== 'new' ? asked : null).catch(function (e) { showError(e.message); });
  function ownStart() {
    var my = gen;
    return ownReady.then(function () {
      if (my !== gen) return;
      if (asked === 'new') { addingMore = true; return makeOwn(); }
      return me ? showAddress() : showFirst();
    });
  }
  function showFirst() {
    var list = $('own-list');
    resetView(); view = 'first'; list.textContent = '';
    ((own && own.identities) || []).forEach(function (row) {
      var b = document.createElement('button');
      b.type = 'button'; b.className = 'held own-pick'; b.setAttribute('data-address', row.address);
      var t = document.createElement('strong'); t.textContent = row.label; b.appendChild(t);
      [row.address, row.archives.length ? 'In ' + row.archives.join(', ') : 'In no archive yet'].forEach(function (x) {
        var n = document.createElement('span'); n.className = 'note mono own-full'; n.textContent = x; b.appendChild(n);
      });
      b.addEventListener('click', function () { showError(''); window.busy.wrap(b, useOwn(row.address), { label: 'one moment…' }).catch(function (e) { showError(e.message); }); });
      list.appendChild(b);
    });
    ((own && own.in_vault) || []).forEach(function (row) {
      var b = document.createElement('button');
      b.type = 'button'; b.className = 'held own-pick'; b.setAttribute('data-address', row.address);
      var t = document.createElement('strong'); t.textContent = row.label; b.appendChild(t);
      [row.address, 'Kept in your vault, not used in this room yet'].forEach(function (x) {
        var n = document.createElement('span'); n.className = 'note mono own-full'; n.textContent = x; b.appendChild(n);
      });
      b.addEventListener('click', function () {
        showError('');
        var fd = new FormData(); fd.append('identity', row.identity);
        window.busy.wrap(b, fetch('/api/own/take-back', { method: 'POST', body: fd }).then(parse).then(function (r) {
          if (!r.ok) throw new Error(r.j.error || r.j.detail || ('HTTP ' + r.status));
          return useOwn(row.address);
        }), { label: 'one moment…' }).catch(function (e) { showError(e.message); });
      });
      list.appendChild(b);
    });
    $('own-have').hidden = !list.childNodes.length;
    fold();
  }
  // chosen here, it is the one new archives use, and the page opens on it from now on
  function useOwn(address) {
    var fd = new FormData(), my = gen; fd.append('address', address);
    return fetch('/api/own/use', { method: 'POST', body: fd }).then(parse).then(function (r) {
      if (!r.ok) throw new Error(r.j.error || r.j.detail || ('HTTP ' + r.status));
      return loadOwn(address);
    }).then(function () { if (my === gen) return showAddress(); });
  }
  function ownUrl(value) {
    var u = new URL(location.href);
    ['archive', 'identity', 'new', 'expect', 'restore', 'own'].forEach(function (k) { u.searchParams.delete(k); });
    if (value) u.searchParams.set('own', value);
    history.replaceState(null, '', u.toString());
  }
  function makeOwn() {
    resetView(); view = 'address'; dep = OWN; fresh = true; expect = String((own && own.own_count) || 0);
    return refresh();
  }
  // an address added from Settings does not take the place of the one new archives use: that is picked there
  function ownMade(address) {
    var chosen = !addingMore;
    addingMore = false;
    var keep = !chosen && own && own.default;        // the only address was the one in use without being picked: it stays so
    var use = function (a) { var fd = new FormData(); fd.append('address', a); return fetch('/api/own/use', { method: 'POST', body: fd }); };
    if (!own || !own.identities.length) chosen = true;
    // asked again first: a choice made in another tab meanwhile stands
    return (chosen ? use(address) : !keep ? Promise.resolve() :
            fetch('/api/own').then(parse).then(function (r) { if (r.ok && !r.j.default) return use(keep); }))
      .then(function () { return loadOwn(address); })
      .catch(function (e) { me = { address: address, label: ident.split('--')[0], archives: [], own_identity: ident }; showError(e.message); })
      .then(function () { return showAddress(true); });
  }
  // `kept`: just made, so its words are in this page and nothing may be cleared
  function showAddress(kept) {
    if (!me) return showFirst();
    if (!kept) resetView();
    view = 'address';
    $('own-addr').textContent = me.address;
    $('own-who').textContent = me.label + (me.archives.length ? ', in ' + me.archives.join(', ') : '') + '.';
    $('own-copied').textContent = ''; $('own-share-box').hidden = true; $('own-share').setAttribute('aria-expanded', 'false');
    $('own-todo').hidden = !!me.backed_up;
    var elsewhere = !me.backed_up && !me.own_identity && me.sources && me.sources[0], go = $('own-todo-link');
    go.hidden = !elsewhere;
    if (elsewhere) go.href = '/join?archive=' + encodeURIComponent(elsewhere[0]) + '&identity=' + encodeURIComponent(elsewhere[1]);
    ownUrl(own && own.default === me.address ? null : me.address);
    if (!me.own_identity) { fold(); return null; }
    dep = OWN; ident = me.own_identity; fresh = false;
    return refresh();
  }
  function copy(text, said) {
    var done = function () { $('own-copied').textContent = said; };
    var byHand = function () { $('own-copied').textContent = 'Your browser did not allow the copy. Select it and copy it.'; };
    if (!navigator.clipboard) return byHand();
    navigator.clipboard.writeText(text).then(done, byHand);
  }
  $('own-copy').addEventListener('click', function () { copy(me.address, 'Address copied.'); });
  $('own-copy-message').addEventListener('click', function () { copy($('own-message').value, 'Message copied.'); });
  $('own-share').addEventListener('click', function () {
    var box = $('own-share-box'), b = $('own-share'), on = me.address;
    if (!box.hidden) { box.hidden = true; b.setAttribute('aria-expanded', 'false'); return; }
    var fd = new FormData(); fd.append('address', on);
    showError('');
    window.busy.wrap(b, fetch('/api/own/share', { method: 'POST', body: fd }).then(parse), { label: 'one moment…' }).then(function (r) {
      if (!me || me.address !== on) return;
      if (!r.ok) return showError(r.j.error || r.j.detail || ('HTTP ' + r.status));
      $('own-message').value = r.j.message; $('own-qr').src = r.j.qr;
      box.hidden = false; b.setAttribute('aria-expanded', 'true');
    }).catch(function (e) { showError(String(e)); });
  });
  $('own-make').addEventListener('click', function () { addingMore = false; makeOwn(); });
  $('own-back').addEventListener('click', function () { if (minting) return; if (addingMore) { location.href = '/settings'; return; } if (me) showAddress(); else showFirst(); });
  $('own-other').addEventListener('click', function () { if (mayLeaveWords()) { ownUrl(null); showFirst(); } });
  $('own-wallet').addEventListener('click', function () { resetView(); $('link').focus(); });
  function loadWho() {
    var my = gen;
    return Promise.all([fetch('/api/join/' + encodeURIComponent(dep) + '/who').then(parse), ownReady]).then(function (both) {
      var r = both[0];
      if (my !== gen) return;
      if (!r.ok) { showError(r.j.error || r.j.detail || ('HTTP ' + r.status)); return; }
      if (r.j.permalink_host) $('dep-host').textContent = '· permalinks https://' + r.j.permalink_host + '/…';
      renderWho(r.j);
    });
  }
  // `opts.identity` / `opts.fresh` come from a link that already names the choice (the switcher's “New identity…”,
  // a resumed join): it is preselected AND continued. Otherwise the default is preselected and the person presses
  // Continue — nothing happens behind their back.
  function loadArchive(next, opts) {
    opts = opts || {};
    dep = next;
    ident = opts.identity || null;
    fresh = !!opts.fresh;
    $('dep').value = next;
    $('dep-name').textContent = next;
    markHeld(next);
    return loadWho().then(function () {
      if (dep !== next || !whoData) return;
      if (opts.identity || opts.fresh) return goOn();
    });
  }
  function fromLink(link) {
    var fd = new FormData();
    fd.append('link', link);
    var my = gen;
    return fetch('/api/join/lookup', { method: 'POST', body: fd }).then(parse).then(function (r) {
      if (my !== gen) return;
      if (!r.ok) { linkError('this link did not answer as an archive: ' + (r.j.error || r.j.detail || ('HTTP ' + r.status))); return; }
      var name = r.j.name;
      if (r.j.clash) {
        $('alias-row').hidden = false;
        name = $('alias').value.trim();
        if (!name) { linkError(r.j.note, 'alias'); return; }
        if (!/^[a-z][a-z0-9]*(-[a-z0-9]+)*$/.test(name) || name.length > 63) {
          linkError('\'' + name + '\' cannot be an archive name: lowercase letters, digits and single hyphens, '
                    + 'starting with a letter', 'alias');
          return;
        }
      }
      var form = $('deposit-form');
      if (form) {
        form.intake_url.value = link;                 // the link pasted above is the one the request goes to
        form.deployment.value = namedByLink = r.j.intake_name;      // the intake's own name, so an alias still files to it
      }
      linkInfo = r.j;
      linkInfo.looked = window.rrRestoreFirst.stripInvite(link).link;     // exactly what was looked up, token-free
      showBrings(r.j.brings);
      // never carried on: the archive opens with its default selected and waits for Continue
      return loadArchive(name);
    });
  }
  // one Load, whoever starts it: the button, or a fragment link the person confirmed. Not a `.click()` on the
  // button, which does nothing while an earlier lookup still holds it disabled (that link would be dropped)
  function loadLink(link) {
    if (!mayLeaveWords()) return;         // the address screen has the link box beside words that are shown once
    var from = view, shared = from === 'address' && me ? me.address : null;
    resetView();
    aimed = shared;
    if (from === 'address') { view = from; fold(); }       // a link that does not answer is said beside the address it was pasted under
    if (!link) { linkError('Paste the archive\'s link first' + ($('held-list') ? ', or open an archive already on this computer.' : '.')); return; }
    // the URL named another archive (a resumed join): this link is a different choice
    var u = new URL(location.href);
    ['archive', 'identity', 'new', 'expect', 'restore', 'own'].forEach(function (k) { u.searchParams.delete(k); });
    history.replaceState(null, '', u.toString());
    var my = gen;
    window.busy.wrap($('load'), fromLink(link), { label: 'asking the intake…' })
      .catch(function (e) { if (my === gen) linkError(String(e)); });
  }
  $('load').addEventListener('click', function () { loadLink($('link').value.trim()); });
  // Enter in the link box (or the name box it may ask for) looks the link up. A lookup under way holds the button
  // disabled and Enter waits with it, except for an invite that has just arrived, whose own button works too
  ['link', 'alias'].forEach(function (id) {
    $(id).addEventListener('keydown', function (e) {
      if (e.key === 'Enter' && !e.isComposing) {
        e.preventDefault();
        if (!$('load').disabled || !$('invite-ready').hidden) loadLink($('link').value.trim());
      }
    });
  });
  // the invite's button names the host it asks: an edited link is named again
  $('link').addEventListener('input', function () { nameInviteHost($('link').value.trim()); });
  function pickHeld(name, opts) {
    $('link').value = '';
    $('alias-row').hidden = true;
    resetView();
    return loadArchive(name, opts).catch(function (e) { showError(String(e)); });
  }
  Array.prototype.forEach.call(document.querySelectorAll('button.held'), function (b) {
    b.addEventListener('click', function () {
      var u = new URL(location.href);
      if (!mayLeaveWords()) return;
      ['identity', 'new', 'expect', 'restore', 'own'].forEach(function (k) { u.searchParams.delete(k); });
      u.searchParams.set('archive', b.getAttribute('data-dep'));
      history.replaceState(null, '', u.toString());
      pickHeld(b.getAttribute('data-dep'));
    });
  });
  wire('mint-form', '/mint', 'minting your key…');
  // THE ENCRYPTED BACKUP FILE. The save dialog opens FIRST, on the click itself (a browser lets a page open it
  // only straight after a click), then the keys are fetched, locked with the password here, checked to open
  // again, and written. Only the file's public fingerprint goes back to the room. Where the dialog does not
  // exist, the file is offered as a download and lands in the browser's download folder.
  (function () {
    var form = $('file-form');
    if (!form) return;
    var btn = window.busy.submitOf(form);
    // HIDDEN CHARACTERS, AN EYE TO SHOW THEM. The password is typed into type=password fields; the eye flips one
    // field to text and back, and says which it is (aria-pressed). Nothing here logs it or sends it anywhere: it is
    // read only by mnemKeyfile.encrypt, in this page.
    Array.prototype.forEach.call(form.querySelectorAll('button.eye'), function (eye) {
      eye.addEventListener('click', function () {
        var inp = $(eye.getAttribute('data-for'));
        var show = inp.type === 'password';
        inp.type = show ? 'text' : 'password';
        eye.setAttribute('aria-pressed', show ? 'true' : 'false');
        // the visible word follows the state; the accessible name stays fixed and `aria-pressed` alone says
        // whether the password is shown, so a screen reader never hears the state twice (or a stale one)
        eye.textContent = show ? 'Hide' : 'Show';
      });
    });
    var MIN = window.mnemKeyfile.MIN_PASSWORD;
    function hints() {
      var pw = form.password.value, pw2 = form.password2.value;
      var len = $('pw-len'), match = $('pw-match');
      len.className = 'note ' + (pw.length >= MIN ? 'ok' : (pw ? 'danger' : ''));
      len.textContent = pw.length >= MIN ? '✓ at least ' + MIN + ' characters'
                                         : 'at least ' + MIN + ' characters' + (pw ? ' — ' + pw.length + ' so far' : '');
      match.className = 'note ' + (pw2 ? (pw === pw2 ? 'ok' : 'danger') : '');
      match.textContent = !pw2 ? 'the two must match' : (pw === pw2 ? '✓ the two match' : 'the two do not match yet');
    }
    form.password.addEventListener('input', hints);
    form.password2.addEventListener('input', hints);
    function hideBoth() {
      Array.prototype.forEach.call(form.querySelectorAll('button.eye'), function (eye) {
        $(eye.getAttribute('data-for')).type = 'password';
        eye.setAttribute('aria-pressed', 'false'); eye.textContent = 'Show';
      });
    }
    var savedAs = null;
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      showError('');
      var pw = form.password.value, pw2 = form.password2.value;
      if (pw !== pw2) return showError('the two passwords are not the same');
      if (pw.length < window.mnemKeyfile.MIN_PASSWORD) {
        return showError('use a password of at least ' + window.mnemKeyfile.MIN_PASSWORD + ' characters');
      }
      var suggested = 'mnem-' + (dep === OWN ? 'my' : dep) + '-identity.backup.json', here = place(), moved = 'the page moved to another identity — nothing was saved';
      var confirmAt = '/api/join/' + encodeURIComponent(dep) + '/confirm-file' + who(), gate = pendingNow;
      var picking = window.showSaveFilePicker
        ? window.showSaveFilePicker({ suggestedName: suggested, types: [{ description: 'mnem identity backup',
            accept: { 'application/json': ['.json'] } }] }).catch(function (err) {
              if (err && err.name === 'AbortError') throw new Error('no file chosen — nothing was saved');
              throw err;
            })
        : Promise.resolve(null);
      var p = picking.then(function (handle) {
        if (!here()) throw new Error(moved);
        return api('/backup-material').then(function (r) {
          if (!r.ok) throw new Error(r.j.error || r.j.detail || ('HTTP ' + r.status));
          var material = r.j;
          return window.mnemKeyfile.encrypt(material, pw).then(function (file) {
            // the file must open again with the same password before it counts
            return window.mnemKeyfile.decrypt(file, pw).then(function (back) {
              var same = back.sr25519_mnemonic === material.sr25519_mnemonic &&
                         back.enc_private_hex === material.enc_private_hex &&
                         (back.pq_mnemonic || null) === (material.pq_mnemonic || null);
              material.sr25519_mnemonic = material.enc_private_hex = back.sr25519_mnemonic = back.enc_private_hex = null;
              material.pq_mnemonic = back.pq_mnemonic = null;
              if (!same) throw new Error('the file did not open again — nothing was saved');
              var text = JSON.stringify(file, null, 2);
              var name = window.mnemKeyfile.suggestedName(material);
              if (handle) {
                return handle.createWritable().then(function (w) {
                  return w.write(text).then(function () { return w.close(); });
                }).then(function () { savedAs = handle.name + ', where you chose'; return { file: file, name: handle.name }; });
              }
              var a = document.createElement('a');
              a.href = URL.createObjectURL(new Blob([text], { type: 'application/json' }));
              a.download = name;
              document.body.appendChild(a); a.click(); a.remove();
              setTimeout(function () { URL.revokeObjectURL(a.href); }, 10000);
              savedAs = name + ', in your downloads folder — move it to a pen drive';
              return { file: file, name: name + ' (in your downloads folder — move it to a pen drive)' };
            });
          });
        });
      }).then(function (saved) {
        // ANOTHER FILE after the gate: saved and checked to open again, but not recorded — the gate keeps the first
        // backup only and refuses a second confirm
        if (!gate) return { ok: true, j: {} };
        var fd = new FormData();
        var f = window.mnemKeyfile.confirmFields(saved.file, saved.name);
        Object.keys(f).forEach(function (k) { fd.append(k, f[k]); });
        return fetch(confirmAt, { method: 'POST', body: fd })
          .then(parse);
      });
      window.busy.wrap(btn, p, { label: 'locking and saving…' }).then(function (r) {
        form.reset(); hideBoth(); hints();
        if (!here()) return;
        if (!r.ok) return showError(r.j.error || r.j.detail || ('HTTP ' + r.status));
        forgetWords();
        again = false;
        var done = $('file-saved');
        if (done && savedAs) { done.textContent = '✓ Encrypted backup saved: ' + savedAs + '.'; done.hidden = false; }
        return refresh();
      }).catch(function (err) { if (here() || (err && err.message === moved)) showError(err && err.message ? err.message : String(err)); });
    });
  })();
  (function () {
    var form = $('words-form'), btn = window.busy.submitOf(form);
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      showError('');
      var here = place();
      window.busy.wrap(btn, api('/confirm-words', form), { label: 'checking…' }).then(function (r) {
        if (!here()) { form.reset(); return; }
        if (!r.ok) return showError(r.j.error || r.j.detail || ('HTTP ' + r.status));
        form.reset();
        forgetWords();
        return refresh();
      }).catch(function (err) { if (here()) showError(String(err)); });
    });
  })();

  // “I have my recovery words”: restore a seated identity, or — when the archive does not seat it — file an ordinary
  // join request with the same words. The typed words stay in the textarea only until the answer comes back.
  (function () {
    var form = $('restore-form');
    if (!form) return;
    var btn = window.busy.submitOf(form);
    function door() { var r = form.querySelector('[name=from]:checked'); return r ? r.value : 'words'; }
    function fromFile() { return door() === 'file'; }
    function fromPackage() { return door() === 'package'; }
    function syncDoor() {
      $('restore-words').hidden = door() !== 'words'; $('restore-file').hidden = !fromFile();
      $('restore-package').hidden = !fromPackage();
      if (!fromPackage() && typeof forgetPackage === 'function') forgetPackage();   // leaving the package door clears the passphrase and the opened package
    }
    form.querySelectorAll('[name=from]').forEach(function (r) { r.addEventListener('change', syncDoor); });
    // HO4: THE HANDOVER PACKAGE, opened BEFORE any identity. The writing to the page and the decisions are in handover_open.js (tested
    // under node); this only wires events. The passphrase is cleared on every failure and after a restore.
    var session = null;
    var pels = {
      doc: document, passphrase: form.package_passphrase, backupPassword: form.package_backup_password,
      backupPasswordRow: $('package-backup-row'), finding: $('package-finding'), manifest: $('package-manifest'),
      archive: $('package-archive'), archiveRow: $('package-archive-row'), next: $('package-next'), note: $('package-note'),
      intake: form.intake_url
    };
    var pdeps = { fetch: window.fetch.bind(window), FormData: FormData };      // the module calls only same-origin /api/handover/ paths
    session = window.rrHandover.createSession(pels, pdeps, window.rrRestoreFirst.stripInvite);   // holds the opened package
    function forgetPackage() { if (session) session.reset(); }
    form.package_file.addEventListener('change', function () {
      var f = form.package_file.files && form.package_file.files[0];
      session.choose(f).then(function (r) { if (!r.ok) showError(r.error); });
    });
    $('package-open').addEventListener('click', function () {
      showError('');
      var f = form.package_file.files && form.package_file.files[0];
      window.busy.wrap($('package-open'), session.open(f), { label: 'opening…' }).then(function (r) {
        if (!r.ok) showError(r.error);
      });
    });
    $('package-archive').addEventListener('change', function () {
      var pick = session.pick(+$('package-archive').value);
      if (pick.link) form.intake_url.value = pick.link;
    });
    // the keys to send: the typed words, or what the backup file opens to HERE with its password — the password
    // and the file never leave the page
    function keysToSend() {
      if (fromPackage()) {
        // the inner backup is the room's own encrypted file; the SAME passphrase opens it here, in the browser
        return session.keys(window.mnemKeyfile);
      }
      if (!fromFile()) {
        var w = form.words.value.trim();
        if (!w) return Promise.reject(new Error('type your recovery words (12 or 24)'));
        var pq = form.pq_words ? form.pq_words.value.trim() : '';
        return Promise.resolve(pq ? { words: w, pq_words: pq } : { words: w });
      }
      var f = form.file.files && form.file.files[0];
      if (!f) return Promise.reject(new Error('choose your backup file'));
      return f.text().then(function (text) {
        return window.mnemKeyfile.decrypt(text, form.file_password.value);
      }).then(function (m) { return window.mnemKeyfile.restoreFields(m); });
    }
    // WHICH ARCHIVE. A link typed here (an invite's token dropped) is looked up first and names the archive; with
    // no link the archive already chosen on the page is used, as before. Nothing is restored until this answers.
    var resolved = null;
    function resolveArchive() {
      var raw = form.intake_url.value.trim();
      if (!raw) {
        return Promise.resolve({ dep: dep || OWN, link: '' });      // no archive at all: the identity comes back on its own
      }
      var alias = ($('restore-alias') && $('restore-alias').value.trim()) || '';
      if (resolved && resolved.raw === raw && resolved.alias === alias) return Promise.resolve(resolved);
      var stripped = window.rrRestoreFirst.stripInvite(raw);
      if (stripped.refused) {
        return Promise.reject(new Error('that does not read as a web link — paste the archive\'s intake URL, ' +
                                        'like https://join.example.net/join/archive (a restore needs no invite)'));
      }
      // the archive on screen was already looked up from this very link (an alias included): use it, and ask nothing twice
      if (dep && linkInfo && linkInfo.looked && linkInfo.looked === stripped.link) {
        return Promise.resolve({ dep: dep, link: stripped.link, intake: linkInfo.intake_name });
      }
      var fd = new FormData();
      fd.append('link', stripped.link);
      return fetch('/api/join/lookup', { method: 'POST', body: fd }).then(parse).then(function (r) {
        if (!r.ok) throw new Error('this link did not answer as an archive: ' + (r.j.error || r.j.detail || ('HTTP ' + r.status)));
        var name = r.j.name;
        if (r.j.clash) {
          $('restore-alias-row').hidden = false;
          name = alias;
          if (!name) throw new Error(r.j.note || 'this machine already holds an archive of that name — choose another name for this one');
          if (!/^[a-z][a-z0-9]*(-[a-z0-9]+)*$/.test(name) || name.length > 63) {
            throw new Error('\'' + name + '\' cannot be an archive name: lowercase letters, digits and single hyphens, starting with a letter');
          }
        }
        resolved = { raw: raw, alias: alias, dep: name, link: stripped.link, intake: r.j.intake_name };
        return resolved;
      });
    }
    // ONE PHRASE: opened only by the answer that the words alone are not enough, and closed again by anything typed or chosen
    // after it, so the statement is always about the words that were refused
    function closeOnePhrase() {
      $('unchecked-pair').hidden = true;
      $('one-phrase').hidden = $('one-phrase-say').hidden = true;
      $('one-phrase-open').hidden = false; $('one-phrase-open').setAttribute('aria-expanded', 'false');
      $('one-phrase-ok').checked = false; $('one-phrase-go').disabled = true;
    }
    // what the open question is about: leaving a field after the answer came is no change, other words are
    var asked = null;
    function typed() { return JSON.stringify([door(), form.words.value, form.pq_words.value, form.intake_url.value, form.label.value]); }
    function changed() { if (typed() !== asked) closeOnePhrase(); }
    form.addEventListener('input', changed);
    form.addEventListener('change', changed);
    var CHANGED = 'You changed something while this room was checking. Press Restore again. Nothing was changed.';
    $('one-phrase-open').addEventListener('click', function () {
      $('one-phrase-say').hidden = false; this.hidden = true;
      $('one-phrase-12').hidden = form.words.value.trim().split(/\s+/).length !== 12; $('one-phrase-ok').focus();
    });
    $('one-phrase-ok').addEventListener('change', function () { $('one-phrase-go').disabled = !this.checked; });
    $('one-phrase-go').addEventListener('click', function () {
      if (!$('one-phrase-ok').checked) return;
      showError(''); notice(''); send(false, $('one-phrase-go'), true);
    });
    $('unchecked-pair-stop').addEventListener('click', function () { closeOnePhrase(); $('restore-open').focus(); });
    $('unchecked-pair-go').addEventListener('click', function () {
      showError(''); notice(''); send(pairJoin, $('unchecked-pair-go'), false, true);
    });
    var pairJoin = false;          // whether the request that was asked about was a join request
    function send(join, button, never, pair) {
      var here = place(), was = typed();
      // said with no archive: the identity comes back on its own, and joins one once it has its new backup
      var p = (never ? Promise.resolve({ dep: OWN, link: '' }) : resolveArchive()).then(function (res) {
        return keysToSend().then(function (keys) {
          if ((never || pair) && typed() !== asked) throw new Error(CHANGED);    // the yes was for what was on the screen then
          var fd = new FormData();
          Object.keys(keys).forEach(function (k) { fd.append(k, keys[k]); });
          if (res.link) fd.append('intake_url', res.link);
          if (res.link && res.intake) fd.append('deployment', res.intake);     // the intake's own name, so an alias still restores
          if (form.label.value.trim()) fd.append('label', form.label.value.trim());
          if (join) fd.append('join', '1');
          if (pair) fd.append('pair_ok', 'yes');
          if (never) fd.append('never_second', 'never-had-one');
          if (fromPackage() && session.pkg) fd.append('package', session.pkg.fingerprint);     // the PUBLIC fingerprint: marks the package used
          return fetch('/api/join/' + encodeURIComponent(res.dep) + '/restore', { method: 'POST', body: fd }).then(parse)
            .then(function (r) { r.dep = res.dep; r.link = res.link; return r; });
        });
      });
      return window.busy.wrap(button, p, { label: join ? 'adding your identity…' : 'asking the chain…' })
        .then(function (r) {
          if (!here()) {
            // the person went on with something else meanwhile. What they typed goes, and what was done is said
            if (r.ok) {
              form.reset(); forgetPackage(); syncDoor();
              notice(r.j.identity + ' was restored on ' + r.dep + '. Choose it there to go on with it.');
            }
            return;
          }
          if (!r.ok) {
            if (r.j.unchecked_pair || r.j.second_phrase_needed) {
              if (typed() !== was) return showError(CHANGED);
              asked = was;
            }
            if (r.j.unchecked_pair) {
              closeOnePhrase(); pairJoin = join; $('restore-unseated').hidden = true;
              $('unchecked-pair').hidden = false; $('unchecked-pair-title').focus();
              return;
            }
            if (r.j.second_phrase_needed) {
              closeOnePhrase(); $('one-phrase').hidden = false;       // it says what the refusal says, and what to do
              $('one-phrase-why').hidden = !r.j.unseated; $('one-phrase-link').hidden = !!r.j.unseated; $('one-phrase-title').focus();
              return;
            }
            if (r.j.unseated) {
              $('restore-unseated-msg').textContent = r.j.error;
              $('restore-unseated').hidden = false;
              return;
            }
            return showError(r.j.error || r.j.detail || ('HTTP ' + r.status));
          }
          if (r.dep === OWN) {
            form.reset(); forgetPackage(); syncDoor(); resolved = null; closeOnePhrase();
            $('restore').hidden = true; if (open) open.setAttribute('aria-expanded', 'false');
            // said once the address screen is up: painting it clears what was said before
            var say = function () { if (dep === OWN || !dep) notice([r.j.copies_note, r.j.package_note].filter(Boolean).join(' ')); };
            return useOwn(r.j.address).then(say, function (e) { say(); throw e; });
          }
          // the archive the restore was for becomes the one on screen
          dep = r.dep; $('dep').value = dep; $('dep-name').textContent = dep; markHeld(dep);
          var dl = document.querySelector('#deposit-form [name=intake_url]');
          if (r.link && dl && !dl.value) dl.value = r.link;      // an unseated restore goes on to the deposit
          if (r.j.package_note) notice(r.j.package_note);       // the identity IS restored; the room could not mark the package used (neutral, and nothing else clears it)
          if (r.j.pq_words_missing && r.j.note) notice(r.j.note);   // N5: account words alone — what stays closed, and why
          if (r.j.copies_note) notice([r.j.copies_note, r.j.package_note].filter(Boolean).join(' '));   // a wrong copy set aside, or kept
          window.rrGrantWords.add($('join-notice'), r.j.keyring && r.j.keyring.v1_for_born_native);
          form.reset();
          forgetPackage();
          syncDoor();                       // reset() does not refire the radio's change: show the door that is checked now
          resolved = null;
          $('restore-alias-row').hidden = true;
          $('restore-unseated').hidden = true;
          ident = r.j.identity; fresh = false; pinUrl();
          return loadWho().then(refresh);
        }).catch(function (e) { if (here()) showError(e && e.message ? e.message : String(e)); });
    }
    form.addEventListener('submit', function (e) {
      e.preventDefault(); showError(''); notice(''); $('restore-unseated').hidden = true; closeOnePhrase();
      send(false, btn);
    });
    $('restore-join').addEventListener('click', function () { showError(''); notice(''); send(true, $('restore-join')); });
    var open = $('restore-open');
    function openRestore() {
      $('restore').hidden = false; open.setAttribute('aria-expanded', 'true');
      var f = fromPackage() ? form.package_file : (fromFile() ? form.file : form.words); if (f) f.focus();     // the control that is VISIBLE
    }
    if (open) open.addEventListener('click', function () {
      var shut = !$('restore').hidden;
      $('restore').hidden = shut; open.setAttribute('aria-expanded', shut ? 'false' : 'true');
      if (!shut) openRestore();
    });
    window.rrOpenRestore = openRestore;
  })();

  var ck = $('collect-keys');
  if (ck) ck.addEventListener('click', function () {
    var note = $('collect-note'), here = place();
    showError('');
    var p = fetch('/api/archives/' + encodeURIComponent(dep) + '/collect-keys' + who(), { method: 'POST' }).then(parse);
    window.busy.wrap(ck, p, { label: 'collecting…' }).then(function (r) {
      if (!here()) return;
      if (!r.ok) { note.className = 'note mono danger'; note.textContent = r.j.error || r.j.detail || ('HTTP ' + r.status); return; }
      note.className = 'note mono ok';
      note.textContent = (r.j.collected || []).length + ' key(s) collected' + (r.j.note ? ' — ' + r.j.note : '');
      window.rrGrantWords.show($('join-notice'), r.j.v1_for_born_native);     // outside the step this collect completes and hides
      return refresh();
    }).catch(function (e) { if (!here()) return; note.className = 'note mono danger'; note.textContent = String(e); });
  });
  wire('deposit-form', '/deposit', 'sending your request…');
  // the name that came with the link above goes with that link: another one pasted here names its own archive
  document.querySelector('#deposit-form [name=intake_url]').addEventListener('input', function () {
    var f = $('deposit-form');
    if (namedByLink && f.deployment.value === namedByLink) f.deployment.value = '';
    namedByLink = '';
  });
  // A REQUEST CAN BE SENT AGAIN, waiting or refused: the intake keeps one per identity and the new one replaces it. The step
  // on file does not change until it is sent, so the page goes on asking for an answer meanwhile.
  function resending(on) {
    $('deposit-title').textContent = on ? 'Send your request again' : 'Send the join request';
    $('resend-line').hidden = !on;
    $('no-name-ok').checked = false; $('no-name-line').hidden = true;     // "without my name" is said for one request, never for the next
  }
  Array.prototype.forEach.call(document.querySelectorAll('.resend'), function (b) {
    b.addEventListener('click', function () {
      showError('');
      resending(true);
      $('step-waiting').hidden = $('step-rejected').hidden = true;
      $('step-deposit').hidden = false;
      document.querySelector('#deposit-form [name=intake_url]').focus();
    });
  });
  $('resend-cancel').addEventListener('click', function () { showError(''); refresh(); });
  function press(id, path, label) {
    $(id).addEventListener('click', function () {
      showError('');
      var d0 = dep, i0 = ident, here = place();
      if (id === 'poll') asking = true;
      window.busy.wrap($(id), api(path), { label: label }).then(function (r) {
        if (id === 'poll') asking = false;
        if (!here()) return;
        if (!r.ok) { showError(r.j.error || r.j.detail || ('HTTP ' + r.status)); return; }
        if (id === 'poll') {
          seatPolled = { seat: r.j.seat || null, key: window.rrSeatWords.key(d0, r.j.identity || i0) };
        }
        if (id === 'register' && (r.j.different_key || []).length) {
          window.rrGrantWords.showDifferent($('join-notice'), r.j.different_key);     // outside the step this completes
        }
        return refresh();
      }).catch(function (e) { if (id === 'poll') asking = false; if (here()) showError(String(e)); });
    });
  }
  press('poll', '/poll', 'asking the custodian…');
  // choosing again loses nothing: a join that was sent stays sent, and the line at the top of the page leads back to it
  $('change-archive').addEventListener('click', function () {
    if (!mayLeaveWords()) return;
    var u = new URL(location.href);
    ['archive', 'identity', 'new', 'expect', 'restore'].forEach(function (k) { u.searchParams.delete(k); });
    history.replaceState(null, '', u.toString());
    $('link').value = ''; $('alias-row').hidden = true;
    resetView();
    if (me) showAddress();
    $('link').focus();
  });
  $('change-who').addEventListener('click', function () {
    if (!mayLeaveWords()) return;
    forgetWords();
    // the step on screen belonged to the identity being let go: it is off the page BEFORE anything is asked, or a click
    // in between would act with no identity named, which the room takes as the archive's active one
    gen += 1;
    ident = null; fresh = false; again = false; pinUrl(); notice('');
    $('steps').hidden = true; $('as-identity').hidden = true; setStep(null);
    changing = true;
    window.busy.wrap($('change-who'), loadWho(), { label: 'reading…' })       // where each identity stands now
      .catch(function (e) { showError(String(e)); });
  });
  // a link from the switcher (“New identity…”) or a resumed join names its archive — and, when it names the
  // identity or asks for a new one, that choice too: shown selected and carried on. A bare `?archive=` only opens
  // the archive with its default selected, and waits for Continue.
  // `/join#invite=<intake link>`: the fragment is read and CLEARED from the address bar at once, so a reload, a
  // bookmark or a copied address never carries the token and never looks it up again. The link is put in the box
  // and the page says WHICH HOST it would ask; the person presses "Look up this invite". It is never looked up on
  // its own: any web page can open this room's /join with a fragment of its choosing, and an automatic lookup
  // would make the room call a host that page chose. It wins over a `?archive=` in the same address.
  function nameInviteHost(link) {
    var host = '';
    try { host = new URL(link.indexOf('://') < 0 ? 'https://' + link : link).host; } catch (e) { host = ''; }
    $('invite-host').textContent = host || 'the host in the link';
  }
  function takeHash() {
    var link = inviteFromHash(location.hash);
    if (!link) return false;
    var u = new URL(location.href);
    u.hash = '';
    if (!mayLeaveWords()) { history.replaceState(null, '', u.toString()); return true; }
    ['archive', 'identity', 'new', 'expect', 'restore'].forEach(function (k) { u.searchParams.delete(k); });
    history.replaceState(null, '', u.toString());
    resetView();
    $('link').value = link;
    nameInviteHost(link);
    $('invite-ready').hidden = false;
    $('invite-go').focus();
    return true;
  }
  $('invite-go').addEventListener('click', function () { loadLink($('link').value.trim()); });
  window.addEventListener('hashchange', takeHash);
  if (!takeHash() && params.get('archive')) {
    pickHeld(params.get('archive'), { identity: ident, fresh: fresh });
  } else if (params.get('restore') === '1' && window.rrOpenRestore) {
    showFirst(); window.rrOpenRestore();          // the switcher's “restore…” link, with no archive named: restore comes first
  } else if (!$('link').value) {
    ownStart();                      // a plain visit: your identity, or your address once there is one
  }
  press('register', '/register', 'unwrapping…');

  // the repair path, so a half-registered operator is not sent to the CLI: `bind_principal_channel` is
  // idempotent — re-setting the same channel is a no-op migration, never a second seat
  var bind = $('bind-principal');
  if (bind) bind.addEventListener('click', function () {
    var note = $('bind-note'), here = place();
    note.className = 'note mono'; note.textContent = 'submitting…'; bind.disabled = true;
    api('/bind-principal').then(function (r) {
      bind.disabled = false;
      if (!here()) { note.textContent = ''; return; }
      if (!r.ok) { note.className = 'note mono danger'; note.textContent = r.j.error || ('HTTP ' + r.status); return; }
      note.className = 'note mono ok';
      note.textContent = r.j.submitted ? ('set via ' + r.j.via) : (r.j.note || 'already set');
      refresh();
    }).catch(function (e) { bind.disabled = false; if (!here()) { note.textContent = ''; return; } note.className = 'note mono danger'; note.textContent = String(e); });
  });
})();
