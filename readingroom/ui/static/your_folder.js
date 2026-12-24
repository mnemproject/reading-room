/* "Your folder" (readingroom/your_folder.py, Archivist setup plan §3A.6): the home's note about the person's own namespace under
 * parann/<archive>/. The server decides the state from the seats it read (`view`); this only draws it. Pure `words(view)` so it is
 * tested under node (module.exports) and used by the page (window.rrYourFolder). Text only: nothing is set as HTML.
 *
 * HONESTY RULES. Only `ready`, `several` and `being_made` draw anything; `none` and nonsense draw nothing. It claims no upload
 * default (nothing reads one); "Upload here" appears only when there is exactly one book to write in. */
(function (root) {
  'use strict';

  function nsHref(archive, path) {      // like the home's "open the namespace": /n/<archive>/<path segments>
    return '/n/' + encodeURIComponent(archive) + '/' + String(path).replace(/^\/+|\/+$/g, '').split('/').map(encodeURIComponent).join('/') + (/^\/*design\/*$/.test(path) ? '/' : '');
  }

  // view -> {kind, text, href?, upload?, folders?: [{path, href}]} or null
  function words(view) {
    if (!view || typeof view !== 'object' || typeof view.archive !== 'string') return null;
    if (view.state === 'ready' && typeof view.path === 'string') {
      var up = view.book && typeof view.book.uuid === 'string' && view.book.uuid
        ? '/browse/' + encodeURIComponent(view.archive) + '/' + encodeURIComponent(view.book.uuid) : null;
      return { kind: 'ready', text: 'Your folder: ' + view.path, href: nsHref(view.archive, view.path), upload: up };
    }
    if (view.state === 'several' && Array.isArray(view.folders)) {
      return { kind: 'several', text: String(view.words || ''),
               folders: view.folders.filter(function (f) { return f && typeof f.path === 'string'; })
                 .map(function (f) { return { path: f.path, href: nsHref(view.archive, f.path) }; }) };
    }
    if (view.state === 'being_made') return { kind: 'being_made', text: String(view.words || '') };
    return null;
  }

  function link(href, text) {
    var a = document.createElement('a');
    a.href = href; a.textContent = text;
    return a;
  }

  function render(host, view) {
    host.textContent = '';
    var w = words(view);
    if (!w) { host.hidden = true; return; }
    var p = document.createElement('p');
    p.className = 'note';
    p.setAttribute('data-your-folder', w.kind);
    if (w.kind === 'ready') {
      var strong = document.createElement('strong');
      strong.appendChild(link(w.href, w.text));
      p.appendChild(strong);
      if (w.upload) { p.appendChild(document.createTextNode(' ')); p.appendChild(link(w.upload, 'Upload here')); }
    } else {
      var t = document.createElement('strong');
      t.textContent = w.text;
      p.appendChild(t);
    }
    if (w.folders && w.folders.length) {
      var ul = document.createElement('ul');
      w.folders.forEach(function (f) {
        var li = document.createElement('li'); li.className = 'mono';
        li.appendChild(link(f.href, f.path)); ul.appendChild(li);
      });
      p.appendChild(ul);
    }
    host.appendChild(p);
    host.hidden = false;
  }

  var api = { words: words, render: render, nsHref: nsHref };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.rrYourFolder = api;
})(typeof window !== 'undefined' ? window : this);
