// highlight.js — syntax colouring for the code view's file viewer. NO DEPENDENCY, BY DESIGN: the
// Reading Room is local-first and loads nothing from a CDN, so this is a small hand-written
// tokenizer rather than a vendored library.
//
// SHAPE: one pass per line, sticky regexes advancing an index, plus a tiny carried state for the
// two constructs that span lines (a triple-quoted / block string, a `/* */` comment, a markdown
// fence). That keeps a 1 MB file to one linear walk with no backtracking across lines.
//
// SAFETY: the input is a file out of somebody's archive and the output is innerHTML, so EVERY raw
// chunk goes through `esc` before it is wrapped. A file containing `<script>` must render as the
// six characters `<script>`, and tests pin that. Nothing here ever interpolates source text into
// an attribute — the only attribute written is a fixed `class="tok-…"` from this file's own table.
//
// Language by extension (Dockerfile by name). An unknown extension highlights nothing and returns
// escaped text, which is the right answer: a wrong guess colours a file into nonsense.
window.rrHighlight = (function () {
  'use strict';

  var MAX_BYTES = 2 * 1024 * 1024;   // past this, plain escaped text — the viewer stays responsive

  function esc(s) {
    return s.replace(/[&<>]/g, function (c) {
      return c === '&' ? '&amp;' : c === '<' ? '&lt;' : '&gt;';
    });
  }
  function tok(cls, text) { return '<span class="tok-' + cls + '">' + esc(text) + '</span>'; }
  function set(words) { var o = {}; for (var i = 0; i < words.length; i++) o[words[i]] = true; return o; }

  // ------------------------------------------------------------------ language table
  var JS_KW = ('await break case catch class const continue debugger default delete do else enum export ' +
    'extends false finally for from function if implements import in instanceof interface let new null ' +
    'of package private protected public return static super switch this throw true try typeof var void ' +
    'while with yield as satisfies keyof readonly declare namespace abstract').split(' ');
  var JS_TY = ('string number boolean object symbol bigint any unknown never void undefined Array Object ' +
    'Promise Map Set WeakMap WeakSet Date RegExp Error JSON Math').split(' ');
  var JS_BI = ('console window document require module exports globalThis fetch localStorage ' +
    'sessionStorage setTimeout setInterval parseInt parseFloat isNaN Number String Boolean').split(' ');

  var PY_KW = ('and as assert async await break class continue def del elif else except finally for from ' +
    'global if import in is lambda nonlocal not or pass raise return try while with yield match case').split(' ');
  var PY_BI = ('print len range open isinstance issubclass getattr setattr hasattr super property ' +
    'staticmethod classmethod enumerate zip map filter sorted sum min max abs all any repr type id ' +
    'self cls __init__ __name__ __main__').split(' ');
  var PY_TY = ('int float str bytes bool list dict set tuple frozenset complex object None True False ' +
    'Optional Any Iterator Iterable Mapping Sequence Callable Union Tuple List Dict Set').split(' ');

  var SH_KW = ('if then elif else fi for while until do done case esac function in select time coproc ' +
    'return break continue local export readonly declare unset shift source exit trap set').split(' ');
  var SH_BI = ('echo printf cd ls cp mv rm mkdir rmdir cat grep sed awk find xargs curl wget git python ' +
    'pip node npm sudo chmod chown tar ssh scp env test true false').split(' ');

  var DOCKER_KW = ('FROM RUN CMD LABEL MAINTAINER EXPOSE ENV ADD COPY ENTRYPOINT VOLUME USER WORKDIR ARG ' +
    'ONBUILD STOPSIGNAL HEALTHCHECK SHELL AS').split(' ');

  var CSS_KW = ('important media supports keyframes import charset font-face namespace page ' +
    'and not only from to').split(' ');

  var DQ = { o: '"', c: '"', esc: true };
  var SQ = { o: "'", c: "'", esc: true };
  var NUM = /(?:0[xX][0-9a-fA-F_]+|0[bB][01_]+|0[oO][0-7_]+|\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d+)?)/y;

  var SPECIAL_NAMES = { html: true, markdown: true };

  var LANGS = {
    python: {
      line: ['#'],
      strings: [{ o: '"""', c: '"""', ml: true, esc: true }, { o: "'''", c: "'''", ml: true, esc: true }, DQ, SQ],
      prefix: /^[rbfuRBFU]{1,2}$/,
      kw: set(PY_KW), bi: set(PY_BI), ty: set(PY_TY), def: set(['def', 'class']), deco: true,
    },
    javascript: {
      line: ['//'], block: { o: '/*', c: '*/' },
      strings: [{ o: '`', c: '`', ml: true, esc: true }, DQ, SQ],
      kw: set(JS_KW), bi: set(JS_BI), ty: set(JS_TY),
      def: set(['function', 'class']), deco: true,
    },
    json: { strings: [DQ], kw: set(['true', 'false', 'null']), keyBeforeColon: true },
    yaml: {
      line: ['#'], strings: [DQ, SQ],
      kw: set(['true', 'false', 'null', 'yes', 'no', 'on', 'off', '~']),
      key: /^(\s*(?:-\s+)?)([A-Za-z_][\w.\-/ ]*?)(\s*:(?:\s|$))/,
    },
    toml: {
      line: ['#'], strings: [{ o: '"""', c: '"""', ml: true, esc: true }, DQ, SQ],
      kw: set(['true', 'false']),
      section: /^(\s*)(\[\[?[^\]]*\]\]?)(\s*)$/,
      key: /^(\s*)([A-Za-z_][\w.\-"']*?)(\s*=)/,
    },
    ini: {
      line: ['#', ';'], strings: [DQ, SQ], kw: set(['true', 'false', 'yes', 'no']),
      section: /^(\s*)(\[[^\]]*\])(\s*)$/,
      key: /^(\s*)([^=:\s][^=:]*?)(\s*[=:])/,
    },
    shell: { line: ['#'], strings: [DQ, SQ], kw: set(SH_KW), bi: set(SH_BI), variable: true },
    dockerfile: { line: ['#'], strings: [DQ, SQ], kw: set(DOCKER_KW), variable: true, upperKw: true },
    css: {
      block: { o: '/*', c: '*/' }, strings: [DQ, SQ], kw: set(CSS_KW), deco: true,
      hexColour: true, key: /^(\s*)([-a-zA-Z][-\w]*)(\s*:)/,
    },
    sql: {
      line: ['--'], block: { o: '/*', c: '*/' }, strings: [SQ, DQ],
      kw: set(('select from where insert update delete create table drop alter join left right inner ' +
        'outer on group by order having limit offset union all as and or not null primary key foreign ' +
        'references index values into set distinct case when then else end').split(' ')),
      caseless: true,
    },
  };
  LANGS.typescript = LANGS.javascript;

  var BY_EXT = {
    py: 'python', pyi: 'python',
    js: 'javascript', mjs: 'javascript', cjs: 'javascript', jsx: 'javascript',
    ts: 'typescript', tsx: 'typescript',
    json: 'json', jsonl: 'json', yobj: 'json', ytype: 'json', lock: 'json',
    yaml: 'yaml', yml: 'yaml',
    toml: 'toml', ini: 'ini', cfg: 'ini', conf: 'ini', properties: 'ini',
    sh: 'shell', bash: 'shell', zsh: 'shell', fish: 'shell', env: 'shell',
    css: 'css', scss: 'css', less: 'css',
    html: 'html', htm: 'html', xml: 'html', svg: 'html', vue: 'html',
    md: 'markdown', markdown: 'markdown', mdx: 'markdown',
    sql: 'sql',
  };
  var BY_NAME = {
    dockerfile: 'dockerfile', containerfile: 'dockerfile', makefile: 'shell',
    '.gitignore': 'shell', '.dockerignore': 'shell', '.env': 'shell',
    'requirements.txt': 'shell', procfile: 'shell',
  };

  function languageOf(path) {
    var name = String(path || '').replace(/\\/g, '/').split('/').pop();
    var lower = name.toLowerCase();
    if (BY_NAME[lower]) return BY_NAME[lower];
    if (lower.indexOf('dockerfile') === 0) return 'dockerfile';
    var dot = lower.lastIndexOf('.');
    if (dot <= 0) return null;                       // no extension, or a dotfile we do not know
    return BY_EXT[lower.slice(dot + 1)] || null;
  }

  // A fence's info string (```bash) is a language NAME, not a file extension, and the two spellings
  // do not overlap: no file is called `x.bash-session`. Resolved here, beside the table it resolves
  // against, so markdown.js never has to know what this module calls things.
  var ALIASES = {
    py: 'python', python3: 'python', js: 'javascript', node: 'javascript', jsx: 'javascript',
    ts: 'typescript', tsx: 'typescript', sh: 'shell', bash: 'shell', zsh: 'shell', console: 'shell',
    'shell-session': 'shell', shellsession: 'shell', yml: 'yaml', jsonc: 'json', json5: 'json',
    md: 'markdown', xml: 'html', svg: 'html', scss: 'css', less: 'css', docker: 'dockerfile',
    cfg: 'ini', conf: 'ini', postgresql: 'sql', mysql: 'sql',
  };

  /** A fenced block's language word → a key this module highlights, or null. */
  function languageNamed(word) {
    var w = String(word || '').trim().toLowerCase();
    if (!w) return null;
    if (LANGS[w] || SPECIAL_NAMES[w]) return w;
    return ALIASES[w] || null;
  }

  // ------------------------------------------------------------------ the generic scanner
  var RE_WS = /\s+/y;
  var RE_WORD = /[A-Za-z_$][\w$]*/y;
  var RE_DECO = /@[A-Za-z_][\w.$-]*/y;
  var RE_VAR = /\$(?:\{[^}]*\}|[A-Za-z_][\w]*|[0-9@*#?$!-])/y;
  var RE_HEX = /#[0-9a-fA-F]{3,8}\b/y;

  // A RUN of punctuation, MINUS every character that could open something else. Without the
  // exclusion the greedy run ate the opener: `print("<script>")` lexed as one operator token
  // `("<` and the string never started — so the quoted text was coloured as code and, worse,
  // `<script>` came out of the string branch by accident. Built once per language spec.
  function punctRe(spec) {
    if (spec._punct) return spec._punct;
    var stop = {};
    (spec.strings || []).forEach(function (s) { stop[s.o.charAt(0)] = true; });
    (spec.line || []).forEach(function (c) { stop[c.charAt(0)] = true; });
    if (spec.block) stop[spec.block.o.charAt(0)] = true;
    if (spec.deco) stop['@'] = true;
    if (spec.variable) stop['$'] = true;
    if (spec.hexColour) stop['#'] = true;
    var cls = Object.keys(stop).map(function (c) { return '\\' + c; }).join('');
    spec._punct = new RegExp('[^\\w\\s' + cls + ']+', 'y');
    return spec._punct;
  }

  /** Where `close` ends inside `line` starting at `from`, honouring backslash escapes; -1 if absent. */
  function findClose(line, from, close, escapes) {
    var i = from;
    while (i < line.length) {
      if (escapes && line.charCodeAt(i) === 92) { i += 2; continue; }   // backslash
      if (line.startsWith(close, i)) return i;
      i++;
    }
    return -1;
  }

  /** One line of a generic (curly/hash-comment) language. Mutates `st` for multi-line constructs. */
  function scanGeneric(line, spec, st) {
    var out = [], i = 0, n = line.length, prevWord = null;

    if (st.kind === 'string') {
      var e = findClose(line, 0, st.close, st.esc);
      if (e < 0) { return tok('st', line); }
      out.push(tok('st', line.slice(0, e + st.close.length)));
      i = e + st.close.length; st.kind = null;
    } else if (st.kind === 'block') {
      var c = line.indexOf(st.close);
      if (c < 0) { return tok('cm', line); }
      out.push(tok('cm', line.slice(0, c + st.close.length)));
      i = c + st.close.length; st.kind = null;
    }

    // a leading KEY (yaml/toml/ini/css property) is a line-shaped fact, so it is matched once here
    if (i === 0) {
      var sec = spec.section && spec.section.exec(line);
      if (sec) return esc(sec[1]) + tok('de', sec[2]) + esc(sec[3]);
      var k = spec.key && spec.key.exec(line);
      if (k) { out.push(esc(k[1]), tok('key', k[2]), tok('op', k[3])); i = k[0].length; }
    }

    while (i < n) {
      var m, ch = line[i];

      RE_WS.lastIndex = i;
      if ((m = RE_WS.exec(line))) { out.push(esc(m[0])); i = RE_WS.lastIndex; continue; }

      var isComment = false;
      if (spec.line) {
        for (var li = 0; li < spec.line.length; li++) {
          if (line.startsWith(spec.line[li], i)) { out.push(tok('cm', line.slice(i))); i = n; isComment = true; break; }
        }
      }
      if (isComment) break;

      if (spec.block && line.startsWith(spec.block.o, i)) {
        var bc = line.indexOf(spec.block.c, i + spec.block.o.length);
        if (bc < 0) { out.push(tok('cm', line.slice(i))); st.kind = 'block'; st.close = spec.block.c; i = n; break; }
        out.push(tok('cm', line.slice(i, bc + spec.block.c.length)));
        i = bc + spec.block.c.length; continue;
      }

      var opened = false;
      if (spec.strings) {
        for (var si = 0; si < spec.strings.length; si++) {
          var s = spec.strings[si];
          if (!line.startsWith(s.o, i)) continue;
          var end = findClose(line, i + s.o.length, s.c, s.esc);
          if (end < 0) {
            out.push(tok('st', line.slice(i)));
            if (s.ml) { st.kind = 'string'; st.close = s.c; st.esc = s.esc; }
            i = n;
          } else {
            // a JSON key is a string followed by a colon. Colouring it as a string would make an
            // object read as one wall of colour — the very thing highlighting exists to prevent.
            var lit = line.slice(i, end + s.c.length);
            i = end + s.c.length;
            out.push(tok(spec.keyBeforeColon && /^\s*:/.test(line.slice(i)) ? 'key' : 'st', lit));
          }
          opened = true; break;
        }
      }
      if (opened) continue;

      if (spec.hexColour) {
        RE_HEX.lastIndex = i;
        if ((m = RE_HEX.exec(line))) { out.push(tok('nu', m[0])); i = RE_HEX.lastIndex; continue; }
      }
      if (spec.deco && ch === '@') {
        RE_DECO.lastIndex = i;
        if ((m = RE_DECO.exec(line))) { out.push(tok('de', m[0])); i = RE_DECO.lastIndex; continue; }
      }
      if (spec.variable && ch === '$') {
        RE_VAR.lastIndex = i;
        if ((m = RE_VAR.exec(line))) { out.push(tok('bi', m[0])); i = RE_VAR.lastIndex; continue; }
      }

      NUM.lastIndex = i;
      if (ch >= '0' && ch <= '9' && (m = NUM.exec(line))) {
        out.push(tok('nu', m[0])); i = NUM.lastIndex; continue;
      }

      RE_WORD.lastIndex = i;
      if ((m = RE_WORD.exec(line))) {
        var w = m[0], next = line[RE_WORD.lastIndex];
        // a python string prefix (`f"…"`, `rb'…'`) belongs to the string, not to the code
        if (spec.prefix && spec.prefix.test(w) && (next === '"' || next === "'")) { i = RE_WORD.lastIndex; continue; }
        var look = spec.caseless ? w.toLowerCase() : w;
        var cls = null;
        if (spec.def && prevWord && spec.def[prevWord]) cls = 'fn';
        else if (spec.kw && spec.kw[look]) cls = 'kw';
        else if (spec.upperKw && spec.kw && spec.kw[w.toUpperCase()] && i === 0) cls = 'kw';
        else if (spec.ty && spec.ty[w]) cls = 'ty';
        else if (spec.bi && spec.bi[w]) cls = 'bi';
        out.push(cls ? tok(cls, w) : esc(w));
        prevWord = look;
        i = RE_WORD.lastIndex; continue;
      }

      var rp = punctRe(spec);
      rp.lastIndex = i;
      if ((m = rp.exec(line))) { out.push(tok('op', m[0])); i = rp.lastIndex; continue; }

      out.push(tok('op', line[i])); i++;   // a stop char that opened nothing is just punctuation
    }
    return out.join('');
  }

  // ------------------------------------------------------------------ html / xml
  function scanHtml(line, spec, st) {
    var out = [], i = 0, n = line.length;
    if (st.kind === 'htmlcomment') {
      var c = line.indexOf('-->');
      if (c < 0) return tok('cm', line);
      out.push(tok('cm', line.slice(0, c + 3))); i = c + 3; st.kind = null;
    }
    while (i < n) {
      if (line.startsWith('<!--', i)) {
        var e = line.indexOf('-->', i + 4);
        if (e < 0) { out.push(tok('cm', line.slice(i))); st.kind = 'htmlcomment'; break; }
        out.push(tok('cm', line.slice(i, e + 3))); i = e + 3; continue;
      }
      if (line[i] === '<') {
        var m = /^<\/?([A-Za-z][\w:-]*)/.exec(line.slice(i));
        if (m) {
          out.push(tok('op', m[0].slice(0, m[0].length - m[1].length)), tok('tag', m[1]));
          i += m[0].length;
          // inside the tag: attribute names, `=`, quoted values, until `>`
          while (i < n && line[i] !== '>') {
            var rest = line.slice(i), am;
            if ((am = /^\s+/.exec(rest))) { out.push(esc(am[0])); i += am[0].length; continue; }
            if ((am = /^[A-Za-z_:@#][\w:.@#-]*/.exec(rest))) { out.push(tok('attr', am[0])); i += am[0].length; continue; }
            if ((am = /^=\s*("[^"]*"|'[^']*'|[^\s>]+)/.exec(rest))) {
              out.push(tok('op', '='), tok('st', am[0].slice(1))); i += am[0].length; continue;
            }
            out.push(tok('op', line[i])); i++;
          }
          if (i < n) { out.push(tok('op', '>')); i++; }
          continue;
        }
      }
      var lt = line.indexOf('<', i + 1);
      var chunk = line.slice(i, lt < 0 ? n : lt);
      out.push(esc(chunk)); i += chunk.length || 1;
    }
    return out.join('');
  }

  // ------------------------------------------------------------------ markdown
  function scanMarkdown(line, spec, st) {
    if (st.kind === 'fence') {
      if (/^\s*(```|~~~)/.test(line)) { st.kind = null; return tok('de', line); }
      return tok('st', line);
    }
    if (/^\s*(```|~~~)/.test(line)) { st.kind = 'fence'; return tok('de', line); }
    if (/^\s{0,3}#{1,6}\s/.test(line)) return tok('h', line);
    if (/^\s{0,3}(={3,}|-{3,}|\*{3,}|_{3,})\s*$/.test(line)) return tok('de', line);

    var out = '', i = 0;
    var quoted = /^\s{0,3}>/.exec(line);
    if (quoted) { out += tok('cm', quoted[0]); i = quoted[0].length; }
    var bullet = /^\s*(?:[-*+]\s|\d+\.\s)/.exec(line.slice(i));
    if (bullet) { out += tok('op', bullet[0]); i += bullet[0].length; }

    var rest = line.slice(i);
    // inline: code spans, links, emphasis — one alternation, one pass
    var RE = /(`+)([^`]*?)\1|(!?\[[^\]\n]*\])(\([^)\s]*(?:\s+"[^"]*")?\))|(\*\*[^*\n]+\*\*|__[^_\n]+__)|(\*[^*\n]+\*|_[^_\n]+_)/g;
    var last = 0, m;
    while ((m = RE.exec(rest)) !== null) {
      out += esc(rest.slice(last, m.index));
      if (m[1]) out += tok('mdcode', m[0]);
      else if (m[3]) out += tok('mdlinktext', m[3]) + tok('mdlink', m[4]);
      else if (m[5]) out += tok('strong', m[5]);
      else out += tok('em', m[6]);
      last = m.index + m[0].length;
    }
    return out + esc(rest.slice(last));
  }

  var SPECIAL = { html: scanHtml, markdown: scanMarkdown };

  /**
   * `text` → an array of HTML strings, ONE PER LINE, so the viewer's line-number gutter stays in
   * step with the code. Every chunk is escaped; a language we do not know returns escaped text.
   */
  function lines(text, path, langOverride) {
    var src = String(text == null ? '' : text);
    var raw = src.split('\n');
    if (raw.length && raw[raw.length - 1] === '') raw.pop();
    var lang = langOverride || languageOf(path);
    var spec = lang && LANGS[lang];
    var scan = lang && SPECIAL[lang];
    if ((!spec && !scan) || src.length > MAX_BYTES) return raw.map(esc);
    var st = { kind: null, close: null, esc: false }, out = new Array(raw.length);
    for (var i = 0; i < raw.length; i++) {
      out[i] = (scan || scanGeneric)(raw[i], spec || {}, st);
    }
    return out;
  }

  return {
    languageOf: languageOf,
    languageNamed: languageNamed,
    escape: esc,
    lines: lines,
    /** The whole file as one HTML string (newline-joined) — what the viewer sets as innerHTML. */
    html: function (text, path, lang) { return lines(text, path, lang).join('\n'); },
  };
})();
