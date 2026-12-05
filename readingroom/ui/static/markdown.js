// markdown.js — the README renderer for the code view. NO DEPENDENCY, like the highlighter beside
// it: the Reading Room is local-first and loads nothing from a CDN.
//
// THE SOURCE IS UNTRUSTED. A README is a file out of somebody's archive, and the output of this
// module is assigned to innerHTML. So the rule here is stricter than "sanitise the result":
//
//   * no raw HTML EVER passes through. Every character of the source is escaped as it is emitted;
//     the only tags in the output are the ones this file writes itself. `<script>` in a README
//     renders as the seven characters `<script>`, and `<img onerror=…>` renders as text.
//   * a URL is checked BEFORE escaping, against the raw characters, and only `http:`, `https:`,
//     `mailto:` and relative paths survive. Anything else carrying a scheme (`javascript:`,
//     `data:`, `vbscript:`) is dropped and the link renders as plain text.
//   * external links get rel="noopener noreferrer" target="_blank".
//   * an EXTERNAL image is NOT loaded — it renders as its alt text with a link. A remote <img> in
//     a README is a tracking pixel that fires the moment an operator opens the file, reporting
//     their IP and the time they read it to whoever wrote the archive. Images resolve only inside
//     the book, through the by-kuri media route.
//
// Two passes: blocks (headings, fences, lists, quotes, tables, rules, paragraphs) and then inline
// (code spans, images, links, strong, em, strike) over each block's raw text.
window.rrMarkdown = (function () {
  'use strict';

  function esc(s) {
    return String(s).replace(/[&<>]/g, function (c) {
      return c === '&' ? '&amp;' : c === '<' ? '&lt;' : '&gt;';
    });
  }
  function attr(s) { return esc(s).replace(/"/g, '&quot;'); }

  // ------------------------------------------------------------------ URLs
  var SAFE_SCHEME = /^(?:https?:|mailto:)/i;
  var ANY_SCHEME = /^[a-z][a-z0-9+.\-]*:/i;

  /** `{kind:'ext'|'rel', href|path}` — or null for a URL this panel refuses to render as a link. */
  function classifyUrl(raw) {
    var h = String(raw == null ? '' : raw).trim();
    if (!h) return null;
    // a title after the URL: [x](/a/b "title") — the title is not part of the target
    var m = /^(<[^>]*>|\S+)(?:\s+["'(].*)?$/.exec(h);
    if (m) h = m[1].replace(/^<|>$/g, '');
    if (SAFE_SCHEME.test(h)) return { kind: 'ext', href: h };
    if (ANY_SCHEME.test(h)) return null;          // javascript:, data:, vbscript:, file:, …
    if (h.charAt(0) === '#') return null;         // an in-page anchor has nothing to point at here
    if (h.indexOf('//') === 0) return null;       // protocol-relative: off-origin by another name
    return { kind: 'rel', path: h };
  }

  /** A relative path resolved against the folder the README lives in. */
  function resolvePath(dir, rel) {
    var base = String(dir || '/').replace(/\/+$/, '');
    var parts = (rel.charAt(0) === '/' ? '' : base + '/').concat(rel).split('/');
    var out = [];
    for (var i = 0; i < parts.length; i++) {
      var p = parts[i];
      if (!p || p === '.') continue;
      if (p === '..') { out.pop(); continue; }
      out.push(p);
    }
    return '/' + out.join('/');
  }

  // ------------------------------------------------------------------ inline
  // ONE alternation, walked with exec: code spans, images, links, strong, em, strike. The text
  // between matches is escaped as it is emitted — the same discipline as highlight.js.
  // ONE SOURCE, A FRESH REGEXP PER CALL. `inline` RECURSES (a link's text, a strong's content),
  // and a shared /g/ regex carries `lastIndex` as mutable state: the inner call reset it to 0 and
  // the outer loop then re-matched the same span forever, appending until node died at 2 GB.
  // A regex with /g/ cannot be shared by a reentrant function.
  var INLINE_SRC = [
    '(`+)([\\s\\S]*?)\\1',                                                    //  1, 2  code span
    '(!)?\\[([^\\]]*)\\]\\(([^()\\s]*(?:\\([^()]*\\))?[^()]*)\\)',   //  3, 4, 5  image / link
    '(\\*\\*|__)(?=\\S)([\\s\\S]*?\\S)\\6',                           //  6, 7  strong
    '(\\*|_)(?=\\S)([\\s\\S]*?\\S)\\8',                                 //  8, 9  em
    '(~~)(?=\\S)([\\s\\S]*?\\S)\\10',                                     // 10,11  strike
    // 12  a bare URL: balanced (…) stay in (Wikipedia names), trailing punctuation stays out
    '(https?:\\/\\/(?:[^\\s<>()\\[\\]`]|\\([^\\s<>()`]*\\))*(?:[^\\s<>()\\[\\]`.,;:!?\'"*_~]|\\([^\\s<>()`]*\\)))',
  ].join('|');
  // `_` and `__` mark emphasis only at a word's edge (CommonMark): snake_case, file_names and the
  // underscores inside a URL are text, not italics
  var WORDCH = /[A-Za-z0-9\u00C0-\u024F\u0370-\u03FF\u0400-\u04FF\u0900-\u0DFF]/;
  function intraword(text, at, end) {
    return WORDCH.test(text.charAt(at - 1)) || WORDCH.test(text.charAt(end));
  }

  function inline(text, opts) {
    var out = '', last = 0, m, re = new RegExp(INLINE_SRC, 'g');
    while ((m = re.exec(text)) !== null) {
      if (m[0] === '') { re.lastIndex++; continue; }                        // never spin
      var und = m[6] === '__' ? '__' : m[8] === '_' ? '_' : null;
      if (und && intraword(text, m.index, m.index + m[0].length)) {
        // not emphasis: emit the delimiter as text and look again just past it
        out += esc(text.slice(last, m.index + und.length));
        last = m.index + und.length; re.lastIndex = last;
        continue;
      }
      out += esc(text.slice(last, m.index));
      if (m[1]) {
        out += '<code>' + esc(m[2].replace(/^ | $/g, '')) + '</code>';
      } else if (m[4] !== undefined) {
        out += m[3] ? image(m[4], m[5], opts) : link(m[4], m[5], opts);
      } else if (m[6]) {
        out += '<strong>' + inline(m[7], opts) + '</strong>';
      } else if (m[8]) {
        out += '<em>' + inline(m[9], opts) + '</em>';
      } else if (m[12]) {
        // the text IS the URL: written out escaped, never re-parsed (a URL's `_`/`*` are not markup)
        out += '<a href="' + attr(m[12]) + '" target="_blank" rel="noopener noreferrer">' + esc(m[12]) + '</a>';
      } else {
        out += '<s>' + inline(m[11], opts) + '</s>';
      }
      last = m.index + m[0].length;
    }
    return out + esc(text.slice(last));
  }

  function link(text, href, opts) {
    var u = classifyUrl(href), body = inline(text, opts);
    if (!u) return body;                                    // a refused scheme renders as its text
    if (u.kind === 'ext') {
      return '<a href="' + attr(u.href) + '" target="_blank" rel="noopener noreferrer">' + body + '</a>';
    }
    var path = resolvePath(opts.dir, u.path);
    var to = opts.hrefFor && opts.hrefFor(path);
    if (!to) return body;
    return '<a href="' + attr(to) + '" data-code-path="' + attr(path) + '">' + body + '</a>';
  }

  function image(alt, src, opts) {
    var u = classifyUrl(src);
    // an external image is never fetched — see the header. It becomes its alt text, linked.
    if (!u || u.kind === 'ext') {
      var label = esc(alt || src);
      return u ? '<a href="' + attr(u.href) + '" target="_blank" rel="noopener noreferrer" ' +
                 'class="md-extimg">' + label + '</a>'
               : label;
    }
    var path = resolvePath(opts.dir, u.path);
    var url = opts.imgFor && opts.imgFor(path);
    if (!url) return '<span class="md-noimg">' + esc(alt || path) + '</span>';
    return '<img src="' + attr(url) + '" alt="' + attr(alt) + '" loading="lazy">';
  }

  // ------------------------------------------------------------------ blocks
  var RE_FENCE = /^(\s{0,3})(```+|~~~+)\s*([^`\s]*)/;
  var RE_HEAD = /^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/;
  var RE_HR = /^\s{0,3}([-*_])\s*(?:\1\s*){2,}$/;
  var RE_QUOTE = /^\s{0,3}>\s?/;
  var RE_ITEM = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/;
  var RE_DELIM = /^\s*\|?\s*:?-{1,}:?\s*(?:\|\s*:?-{1,}:?\s*)*\|?\s*$/;

  function isBlockStart(line) {
    return RE_FENCE.test(line) || RE_HEAD.test(line) || RE_HR.test(line) ||
           RE_QUOTE.test(line) || RE_ITEM.test(line);
  }

  function cells(row) {
    var s = row.trim().replace(/^\|/, '').replace(/\|$/, '');
    return s.split('|').map(function (c) { return c.trim(); });
  }

  function table(head, delim, rows, opts) {
    var align = cells(delim).map(function (c) {
      var l = c.charAt(0) === ':', r = c.charAt(c.length - 1) === ':';
      return l && r ? 'center' : r ? 'right' : l ? 'left' : '';
    });
    function row(list, tag) {
      var html = '<tr>';
      list.forEach(function (c, i) {
        var a = align[i] ? ' class="md-' + align[i] + '"' : '';
        html += '<' + tag + a + '>' + inline(c, opts) + '</' + tag + '>';
      });
      return html + '</tr>';
    }
    var body = rows.map(function (r) { return row(cells(r), 'td'); }).join('');
    return '<table class="md-table"><thead>' + row(cells(head), 'th') +
           '</thead><tbody>' + body + '</tbody></table>';
  }

  function list(items, ordered, opts) {
    // one level of nesting is enough for a README, and it is all this collector gathers
    var html = ordered ? '<ol>' : '<ul>';
    items.forEach(function (it) {
      html += '<li>' + inline(it.text, opts);
      if (it.children && it.children.length) {
        html += list(it.children, it.childrenOrdered, opts);
      }
      html += '</li>';
    });
    return html + (ordered ? '</ol>' : '</ul>');
  }

  function blocks(src, opts) {
    var lines = String(src == null ? '' : src).replace(/\r\n?/g, '\n').split('\n');
    var out = [], i = 0;

    while (i < lines.length) {
      var line = lines[i];

      if (!line.trim()) { i++; continue; }

      var f = RE_FENCE.exec(line);
      if (f) {
        var close = f[2].charAt(0), lang = f[3] || '', body = [];
        i++;
        while (i < lines.length && !new RegExp('^\\s{0,3}' + close + '{' + f[2].length + ',}\\s*$').test(lines[i])) {
          body.push(lines[i]); i++;
        }
        i++;                                            // the closing fence (or the end of file)
        var code = body.join('\n');
        var hl = opts.highlight && opts.highlight(code, lang);
        out.push('<pre class="md-code"' + (lang ? ' data-lang="' + attr(lang) + '"' : '') +
                 '><code>' + (hl == null ? esc(code) : hl) + '</code></pre>');
        continue;
      }

      var h = RE_HEAD.exec(line);
      if (h) {
        var n = h[1].length;
        out.push('<h' + n + ' class="md-h md-h' + n + '">' + inline(h[2], opts) + '</h' + n + '>');
        i++; continue;
      }

      if (RE_HR.test(line)) { out.push('<hr class="md-hr">'); i++; continue; }

      if (RE_QUOTE.test(line)) {
        var q = [];
        while (i < lines.length && (RE_QUOTE.test(lines[i]) || (q.length && lines[i].trim()))) {
          q.push(lines[i].replace(RE_QUOTE, '')); i++;
        }
        out.push('<blockquote>' + blocks(q.join('\n'), opts) + '</blockquote>');
        continue;
      }

      // a GitHub pipe table: a header row whose NEXT line is the delimiter
      if (line.indexOf('|') >= 0 && i + 1 < lines.length && RE_DELIM.test(lines[i + 1]) &&
          lines[i + 1].indexOf('-') >= 0) {
        var head = line, delim = lines[i + 1], body2 = [];
        i += 2;
        while (i < lines.length && lines[i].trim() && lines[i].indexOf('|') >= 0) { body2.push(lines[i]); i++; }
        out.push(table(head, delim, body2, opts));
        continue;
      }

      var it = RE_ITEM.exec(line);
      if (it) {
        var ordered = /\d/.test(it[2]), items = [], cur = null;
        while (i < lines.length) {
          var m2 = RE_ITEM.exec(lines[i]);
          if (m2) {
            var deep = m2[1].length >= 2;
            if (deep && cur) {
              cur.childrenOrdered = /\d/.test(m2[2]);
              cur.children.push({ text: m2[3], children: [] });
            } else {
              cur = { text: m2[3], children: [], childrenOrdered: false };
              items.push(cur);
            }
            i++; continue;
          }
          // a lazy continuation line belongs to the item above it
          if (lines[i].trim() && !isBlockStart(lines[i]) && cur) {
            var target = cur.children.length ? cur.children[cur.children.length - 1] : cur;
            target.text += ' ' + lines[i].trim(); i++; continue;
          }
          break;
        }
        out.push(list(items, ordered, opts));
        continue;
      }

      var para = [];
      while (i < lines.length && lines[i].trim() && !isBlockStart(lines[i]) &&
             !(lines[i].indexOf('|') >= 0 && i + 1 < lines.length && RE_DELIM.test(lines[i + 1]))) {
        para.push(lines[i]); i++;
      }
      if (!para.length) { para.push(lines[i]); i++; }      // never loop without consuming
      out.push('<p>' + inline(para.join('\n'), opts) + '</p>');
    }
    return out.join('');
  }

  /** A README's name, or null — `README`, `README.md`, `README.markdown`, any case. */
  function isReadme(name) {
    return /^readme(\.(md|markdown|mdown|mkd|txt))?$/i.test(String(name || ''));
  }

  return {
    render: function (src, opts) { return blocks(src, opts || {}); },
    isReadme: isReadme,
    classifyUrl: classifyUrl,
    resolvePath: resolvePath,
    escape: esc,
  };
})();
