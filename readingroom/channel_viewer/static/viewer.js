// The channel viewer's one script (readingroom/channel_viewer): markdown Rendered | Raw. Everything else on the
// page is server-rendered. The markdown renderer is the room's own (markdown.js): no raw HTML ever passes through,
// external images are never fetched, and links and images resolve only inside this channel, through this viewer.
(function () {
  'use strict';
  var base = document.body.getAttribute('data-base') || '';
  var out = document.getElementById('cv-md-rendered');
  var raw = document.getElementById('cv-md-raw');
  if (!out || !raw || !window.rrMarkdown) return;
  var path = out.getAttribute('data-path') || '/';
  var dir = path.slice(0, path.lastIndexOf('/') + 1) || '/';
  out.innerHTML = window.rrMarkdown.render(raw.textContent, {
    dir: dir,
    hrefFor: function (p) {
      var folder = p.slice(0, p.lastIndexOf('/') + 1) || '/';
      return base + '/?folder=' + encodeURIComponent(folder) + '&select=' + encodeURIComponent(p);
    },
    imgFor: function (p) { return base + '/media?path=' + encodeURIComponent(p); }
  });
  var tabs = document.querySelectorAll('.cv-tabs [data-tab]');
  Array.prototype.forEach.call(tabs, function (b) {
    b.addEventListener('click', function () {
      var r = b.getAttribute('data-tab') === 'raw';
      raw.hidden = !r; out.hidden = r;
      Array.prototype.forEach.call(tabs, function (t) { t.setAttribute('aria-selected', String(t === b)); });
    });
  });
})();
