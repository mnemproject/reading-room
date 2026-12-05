// The digest player: plays a cut list — (video, start, end) rows — one after another from the archived
// media. The <video> keeps one src while consecutive clips come from the same video, so a clip change is
// a seek (a ranged read), not a reload.
(function () {
  var D = window.DIGEST, $ = function (id) { return document.getElementById(id); };
  var base = '/api/archives/' + encodeURIComponent(D.archive) + '/books/' + encodeURIComponent(D.book);
  var media = '/media/' + encodeURIComponent(D.archive) + '/' + encodeURIComponent(D.book);
  var video = $('dg-video'), cuts = [], at = -1, playing = false, picked = {};

  function fmt(s) { s = Math.max(0, Math.round(s)); var m = Math.floor(s / 60), x = s % 60;
    if (m >= 60) return Math.floor(m / 60) + ':' + String(m % 60).padStart(2, '0') + ':' + String(x).padStart(2, '0');
    return m + ':' + String(x).padStart(2, '0'); }
  function srcOf(c) { return media + '?kuri=' + encodeURIComponent(c.media_kuri) + '&type_hint=' + encodeURIComponent(c.mime || 'video/mp4'); }
  function note(t) { $('dg-note').textContent = t || ''; }

  function build() {
    var q = new URLSearchParams({ seconds: $('dg-seconds').value, folder: $('dg-folder').value || '/', since: $('dg-since').value || '' });
    note('reading the book…'); $('dg-build').disabled = true;
    fetch(base + '/digest?' + q).then(function (r) { return r.json(); }).then(function (d) {
      $('dg-build').disabled = false;
      if (d.error) { note(d.error); return; }
      cuts = d.cuts || []; picked = {}; renderPicked();
      var withText = d.videos.filter(function (v) { return v.cues; }).length;
      note(d.videos.length + ' video(s), ' + withText + ' with subtitles · ' + cuts.length + ' clips · ' + fmt(d.length));
      if (!cuts.length) { $('dg-stage').hidden = true; return; }
      renderList(); $('dg-stage').hidden = false; go(0, false);
    }).catch(function (e) { $('dg-build').disabled = false; note(String(e)); });
  }

  function renderList() {
    var ol = $('dg-cuts'); ol.innerHTML = '';
    cuts.forEach(function (c, i) {
      var li = document.createElement('li'); li.dataset.i = i;
      var box = document.createElement('input'); box.type = 'checkbox'; box.title = 'pick this clip';
      box.addEventListener('click', function (ev) { ev.stopPropagation(); if (box.checked) picked[i] = c; else delete picked[i]; renderPicked(); });
      var head = document.createElement('div');
      var t = document.createElement('div'); t.className = 't'; t.textContent = c.title;
      var w = document.createElement('div'); w.className = 'when mono';
      w.textContent = fmt(c.start) + '–' + fmt(c.end) + (c.lang ? ' · ' + c.lang : ' · no subtitles') + (c.license ? ' · licence filed' : ' · NO licence');
      head.appendChild(t); head.appendChild(w);
      var tx = document.createElement('div'); tx.className = 'tx'; tx.textContent = c.text || '';
      li.appendChild(box); li.appendChild(head); li.appendChild(tx);
      li.addEventListener('click', function () { go(i, true); });
      ol.appendChild(li);
    });
  }

  function go(i, play) {
    if (i < 0 || i >= cuts.length) { playing = false; video.pause(); $('dg-play').textContent = 'Play'; return; }
    at = i; var c = cuts[i], s = srcOf(c);
    Array.prototype.forEach.call($('dg-cuts').children, function (li) { li.classList.toggle('on', +li.dataset.i === i); });
    var li = $('dg-cuts').children[i]; if (li) li.scrollIntoView({ block: 'nearest' });
    $('dg-caption').textContent = c.text || '';
    var lic = $('dg-license');
    lic.classList.toggle('none', !c.license);
    $('dg-license-sum').textContent = c.license ? 'licence for this video' : 'no licence filed with this video';
    $('dg-license-text').textContent = c.license || '';
    $('dg-pos').textContent = 'clip ' + (i + 1) + ' / ' + cuts.length + ' · ' + fmt(c.start) + '–' + fmt(c.end);
    var seek = function () { video.currentTime = c.start; if (play || playing) { playing = true; video.play().catch(function () {}); $('dg-play').textContent = 'Pause'; } };
    if (video.getAttribute('src') !== s) { video.setAttribute('src', s); video.addEventListener('loadedmetadata', seek, { once: true }); video.load(); }
    else seek();
  }

  video.addEventListener('timeupdate', function () {
    var c = cuts[at]; if (!c || !playing) return;
    if (video.currentTime >= c.end) go(at + 1, true);
  });
  $('dg-play').addEventListener('click', function () {
    if (playing) { playing = false; video.pause(); this.textContent = 'Play'; }
    else { playing = true; this.textContent = 'Pause'; var c = cuts[at];
      if (c && (video.currentTime < c.start - 0.5 || video.currentTime >= c.end)) go(at, true); else video.play().catch(function () {}); }
  });
  $('dg-prev').addEventListener('click', function () { go(Math.max(0, at - 1), playing); });
  $('dg-next').addEventListener('click', function () { go(at + 1, playing); });
  $('dg-build').addEventListener('click', build);

  // the picked VIDEOS (a clip ticks its video); with "include times", each video carries its picked clips
  function pickedRows() {
    var byVideo = {}, order = [], times = $('dg-times').checked;
    Object.keys(picked).map(Number).sort(function (a, b) { return a - b; }).forEach(function (i) {
      var c = picked[i];
      if (!byVideo[c.video]) { byVideo[c.video] = { video: c.video, folder: c.folder, title: c.title }; order.push(c.video); }
      if (times) (byVideo[c.video].clips = byVideo[c.video].clips || []).push({ start: c.start, end: c.end, text: c.text });
    });
    return order.map(function (v) { return byVideo[v]; });
  }
  function renderPicked() {
    var rows = pickedRows();
    $('dg-picked').hidden = !rows.length;
    $('dg-picked-json').textContent = JSON.stringify({ archive: D.archive, book: D.book, videos: rows }, null, 2);
    if (rows.length && !$('dg-theme').value) { $('dg-theme').value = '/lists/'; picker.draw(); }
  }
  $('dg-times').addEventListener('change', renderPicked);

  // the list picker, fed with the lists the crossings tray already aims at in this book
  var trayLists = [];
  var picker = window.ListPicker.attach($('dg-theme'), { archive: D.archive, book: function () { return D.book; },
    extra: function () { return trayLists; } });
  fetch('/api/archives/' + encodeURIComponent(D.archive) + '/crossings').then(function (r) { return r.json(); }).then(function (d) {
    trayLists = (d.crossings || []).filter(function (c) { return c.dst_book === D.book && c.state !== 'committed'; }).map(function (c) { return c.dst_list; });
  }).catch(function () {});

  function post(path, data) {
    var fd = new FormData(); Object.keys(data).forEach(function (k) { fd.append(k, data[k]); });
    return fetch(base + path, { method: 'POST', body: fd }).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); });
  }

  // ADD TO CROSSINGS: the picked bookmark folders, aimed at a list, wait in the tray with any other
  // crossings; the tray stages and commits them all at once.
  $('dg-import').addEventListener('click', function () {
    var list = ($('dg-theme').value || '').trim().replace(/\/+$/, ''), note = $('dg-import-note');
    var rows = pickedRows();
    note.style.color = '';
    if (!list || list === '/lists' || !/^\/./.test(list)) { note.textContent = 'Name the list first, like /lists/my-list.'; note.style.color = 'var(--danger)'; return; }
    var items = [], clips = {};
    rows.forEach(function (r) {
      var it = /\/content$/.test(r.folder) ? r.folder.replace(/\/content$/, '') : r.folder;
      if (items.indexOf(it) < 0) items.push(it);
      if (r.clips) clips[it] = r.clips;
    });
    var fd = { src_book: D.book, dst_book: D.book, dst_list: list, items: items.join('\n'),
               times: $('dg-times').checked ? '1' : '', clips: JSON.stringify(clips) };
    var f = new FormData(); Object.keys(fd).forEach(function (k) { f.append(k, fd[k]); });
    fetch('/api/archives/' + encodeURIComponent(D.archive) + '/crossings', { method: 'POST', body: f })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (r) {
        if (!r.ok) { note.textContent = r.j.error || 'refused'; note.style.color = 'var(--danger)'; return; }
        $('dg-note').textContent = 'In the crossings tray: ' + items.length + ' item(s) → ' + list + '. Pick more for another list, or open /crossings/' + D.archive;
        Object.keys(picked).forEach(function (k) { delete picked[k]; });
        Array.prototype.forEach.call(document.querySelectorAll('#dg-cuts input[type=checkbox]'), function (b) { b.checked = false; });
        trayLists.push(list); $('dg-theme').value = '/lists/'; renderPicked();
      });
  });
})();
