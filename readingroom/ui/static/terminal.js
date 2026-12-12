// terminal.js — a terminal output (an asciicast v2 `.cast` file) shown as a terminal, in any book. NO DEPENDENCY,
// like markdown.js beside it: xterm.js is far too heavy for a read-only view, and the room loads nothing from a CDN.
//
// THE RECORDING IS UNTRUSTED. A `.cast` is a file out of somebody's archive, and its output is whatever a program
// printed. So this module builds every node itself and sets recording text through `textContent` ONLY — never as
// HTML. `<script>` in an output renders as the eight characters `<script>`. A colour from the file reaches the page
// only as NUMBERS this file range-checks and formats itself (256-colour and truecolour), or as one of our own class
// names (the 16 base colours, from tokens.css `--term-*`).
//
// Three layers, kept apart so the player draws from the same event list:
//   parse(text)          → {header, events: [{t, data}], error}  — no DOM; a bad header is an `error`, never a throw
//   ansiToSegments(text) → [[{text, style}, …], …]               — the final SCREEN, one array per line; no DOM
//   render(text|parsed)  → a DOM node: `$ command`, the output in a <pre>, the exit/duration footer, and — only
//                          for `mnem.timing: "recorded"` — a replay bar (play/pause, 1×/2×/4×, scrubber). The
//                          default view is the final screen; play is opt-in.
//
// The screen model is small on purpose: `\r` returns to the line start and later text overwrites (a progress bar
// collapses to its last state), `\b` and CSI D move left, CSI C/G move right/to a column, CSI K erases. Every other
// escape sequence (cursor addressing, the alternate screen, OSC titles and links, DCS…) is removed, never shown.
window.terminal = (function () {
  var MAX_CHARS = 2 * 1024 * 1024;     // above this the output is cut to its first and last KEEP lines
  var KEEP = 5000;
  var TAB = 8;
  var MAX_WIDTH = 1000;                // the widest screen drawn: cursor moves clamp to it, longer lines wrap
  // the most the screen model STORES: every cell (padding included) and every row counts one. Plain text costs
  // at most one cell per input character, so only padding (cursor moves, tabs) can reach this — a hostile file
  // of `\x1b[999Cx\n` would otherwise draw ~125 cells per input character
  var MAX_CELLS = 2.5 * 1024 * 1024;
  var FULL_NOTE = '… the rest is not drawn here; download has the rest …';

  // ------------------------------------------------------------------ parse
  function parse(text) {
    var out = { header: null, events: [], error: null, skipped: 0 };
    text = String(text == null ? '' : text);
    if (text.charCodeAt(0) === 0xfeff) text = text.slice(1);
    var lines = text.split('\n');
    var head;
    try { head = JSON.parse(lines[0]); }
    catch (e) { out.error = 'the first line is not an asciicast header (it is not JSON)'; return out; }
    if (!head || typeof head !== 'object' || Array.isArray(head)) {
      out.error = 'the first line is not an asciicast header (it is not a JSON object)'; return out;
    }
    if (head.version !== 2) {
      out.error = 'this is not an asciicast v2 recording (version ' + JSON.stringify(head.version === undefined ? null : head.version) + ')';
      return out;
    }
    out.header = head;
    for (var i = 1; i < lines.length; i++) {
      var l = lines[i];
      if (!l || !l.replace(/\s+/g, '')) continue;
      var ev;
      try { ev = JSON.parse(l); } catch (e) { out.skipped++; continue; }
      if (!Array.isArray(ev) || ev.length < 3 || typeof ev[0] !== 'number' || typeof ev[2] !== 'string') { out.skipped++; continue; }
      if (ev[1] !== 'o') continue;      // "i" (what was typed), "m" (markers), "r" (resizes): not output
      out.events.push({ t: ev[0], data: ev[2] });
    }
    return out;
  }
  function outputOf(parsed) {
    var parts = [];
    for (var i = 0; i < parsed.events.length; i++) parts.push(parsed.events[i].data);
    return parts.join('');
  }

  // ------------------------------------------------------------------ SGR
  // a style is a frozen-by-convention object; a new one is made on every change, so cells share references and a
  // run of cells with the same reference is one segment. fg/bg: null (the default), 0..255, or [r, g, b].
  var PLAIN = { bold: false, dim: false, italic: false, underline: false, inverse: false, fg: null, bg: null };
  function copy(s) {
    return { bold: s.bold, dim: s.dim, italic: s.italic, underline: s.underline, inverse: s.inverse, fg: s.fg, bg: s.bg };
  }
  function byte(n) { n = Math.floor(Number(n)); return isFinite(n) ? Math.max(0, Math.min(255, n)) : 0; }
  // a parameter as a plain non-negative integer, or null when it is empty or anything else
  function int(x) { return typeof x === 'string' && /^\d{1,9}$/.test(x) ? parseInt(x, 10) : null; }
  // an extended colour from its numbers after 38/48: [5, n] or [2, r, g, b]. Every value must be present; each
  // is clamped to 0..255. Returns undefined when malformed — the colour is then left as it was.
  function extColour(v) {
    if (v[0] === 5) return v[1] == null ? undefined : byte(v[1]);
    if (v[0] === 2) return v[1] == null || v[2] == null || v[3] == null ? undefined : [byte(v[1]), byte(v[2]), byte(v[3])];
    return undefined;
  }
  // SGR parameters are applied IN THE ORDER GIVEN: `0;38:5:1` resets, then colours. A colon group (ITU form:
  // 38:5:n, 38:2::r:g:b, 38:2:r:g:b, 4:3) carries its whole sub-parameter list in place; the semicolon form of an
  // extended colour (38;5;n, 38;2;r;g;b) takes the groups that follow it.
  function sgr(style, raw) {
    var s = copy(style), groups = raw === '' ? ['0'] : raw.split(';');
    function setColour(code, c) { if (c !== undefined) { if (code === 38) s.fg = c; else s.bg = c; } }
    for (var g = 0; g < groups.length; g++) {
      var grp = groups[g];
      if (grp.indexOf(':') >= 0) {
        var sub = grp.split(':'), code = int(sub[0]);
        if (code === 38 || code === 48) {
          var mode = int(sub[1]), rest = sub.slice(2);
          // 38:2::r:g:b has an empty colour-space id before the channels; 38:2:r:g:b does not
          if (mode === 2 && rest.length === 4) rest = rest.slice(1);
          setColour(code, extColour([mode].concat(rest.map(int))));
        } else if (code === 4) { s.underline = sub[1] !== '0'; }
        continue;
      }
      var p = grp === '' ? 0 : int(grp);
      if (p === null) continue;
      if (p === 0) s = copy(PLAIN);
      else if (p === 1) s.bold = true;
      else if (p === 2) s.dim = true;
      else if (p === 3) s.italic = true;
      else if (p === 4) s.underline = true;
      else if (p === 7) s.inverse = true;
      else if (p === 22) { s.bold = false; s.dim = false; }
      else if (p === 23) s.italic = false;
      else if (p === 24) s.underline = false;
      else if (p === 27) s.inverse = false;
      else if (p >= 30 && p <= 37) s.fg = p - 30;
      else if (p === 39) s.fg = null;
      else if (p >= 40 && p <= 47) s.bg = p - 40;
      else if (p === 49) s.bg = null;
      else if (p >= 90 && p <= 97) s.fg = p - 90 + 8;
      else if (p >= 100 && p <= 107) s.bg = p - 100 + 8;
      else if (p === 38 || p === 48) {
        var m = int(groups[g + 1]), take = m === 5 ? 2 : m === 2 ? 4 : groups.length - g - 1;
        var vals = groups.slice(g + 1, g + 1 + take).map(int);
        if (vals.length === take) setColour(p, extColour(vals));
        g += take;
      }
      // anything else (blink, strike, fonts…) is ignored
    }
    return s;
  }

  // ------------------------------------------------------------------ the screen
  // the screen width: header.width when it is a sane integer (1..MAX_WIDTH), else MAX_WIDTH. Every column the
  // file can name — a cursor move, a repeat count, a tab stop — is clamped below it, so no input makes a line
  // longer than this; text past the last column wraps onto a new line, as a terminal wraps it.
  function widthOf(w) { return typeof w === 'number' && Math.floor(w) === w && w >= 1 && w <= MAX_WIDTH ? w : MAX_WIDTH; }
  // the screen: {lines, cells, full}. `full` is true when the cell budget (opts.budget, default MAX_CELLS) ran out
  // and drawing stopped there; `cells` is what was stored (cells of every row, plus one per row).
  function screen(text, opts) {
    text = String(text == null ? '' : text);
    var width = widthOf(opts && opts.width), last = width - 1;
    var budget = opts && typeof opts.budget === 'number' && opts.budget >= 0 ? opts.budget : MAX_CELLS;
    // and at most this many rows (2 × KEEP, as the cut path draws), so a file of short lines is held too
    var maxRows = opts && typeof opts.maxRows === 'number' && opts.maxRows >= 1 ? opts.maxRows : 2 * KEEP;
    var rows = [], chars = [], styles = [], col = 0, style = PLAIN, done = 0, full = false;
    function newline() {
      if (done + rows.length + 1 + chars.length > budget || rows.length + 1 >= maxRows) { full = true; return false; }
      done += chars.length; rows.push({ c: chars, s: styles }); chars = []; styles = []; col = 0; return true;
    }
    function put(ch) {
      if (col > last && !newline()) return false;
      // a write past the row's end grows it (padding included): refused once the budget is spent
      if (col >= chars.length && done + rows.length + col + 1 > budget) { full = true; return false; }
      while (chars.length < col) { chars.push(' '); styles.push(PLAIN); }
      chars[col] = ch; styles[col] = style; col++;
      return true;
    }
    var n = text.length, i = 0;
    while (i < n && !full) {
      var ch = text.charAt(i), code = text.charCodeAt(i);
      if (code === 0x1b || code === 0x9b) {
        var j = code === 0x9b ? i + 1 : i + 2, kind = code === 0x9b ? '[' : text.charAt(i + 1);
        if (code === 0x1b && i + 1 >= n) { i = n; break; }
        if (kind === '[') {
          // CSI: parameter bytes 0x30–0x3F, intermediate bytes 0x20–0x2F, one final byte 0x40–0x7E
          var k = j;
          while (k < n && text.charCodeAt(k) >= 0x30 && text.charCodeAt(k) <= 0x3f) k++;
          var params = text.slice(j, k);
          while (k < n && text.charCodeAt(k) >= 0x20 && text.charCodeAt(k) <= 0x2f) k++;
          if (k >= n) { i = n; break; }                       // cut off mid-sequence: dropped
          var fc = text.charCodeAt(k);
          // a final byte is 0x40–0x7E only. Anything else (a newline, a \r, a letter outside ASCII) aborts the
          // sequence and is processed as itself — `\x1b[31\nD` keeps its newline, as a terminal does
          if (fc < 0x40 || fc > 0x7e) { i = k; continue; }
          var fin = text.charAt(k), priv = /^[<=>?]/.test(params);
          var num = int(params.split(';')[0]); num = num === null || num < 1 ? 1 : Math.min(num, width);
          if (!priv) {
            if (fin === 'm') style = sgr(style, params);
            else if (fin === 'K') {
              var mode = params === '' ? 0 : parseInt(params, 10);
              if (mode === 0) { chars.length = Math.min(chars.length, col); styles.length = chars.length; }
              else if (mode === 1) { for (var e = 0; e < Math.min(col + 1, chars.length); e++) { chars[e] = ' '; styles[e] = PLAIN; } }
              else if (mode === 2) { chars = []; styles = []; }
            }
            else if (fin === 'D') col = Math.max(0, col - num);
            else if (fin === 'C') col = Math.min(last, col + num);
            else if (fin === 'G') col = Math.min(last, num - 1);
          }
          i = k + 1;
        } else if (kind === ']' || kind === 'P' || kind === 'X' || kind === '^' || kind === '_') {
          // OSC / DCS / SOS / PM / APC: a string up to BEL or ST (ESC \) — removed whole
          var m = j;
          while (m < n && text.charCodeAt(m) !== 0x07 && !(text.charCodeAt(m) === 0x1b && text.charAt(m + 1) === '\\')) m++;
          i = m >= n ? n : (text.charCodeAt(m) === 0x07 ? m + 1 : m + 2);
        } else if ('()*+-./'.indexOf(kind) >= 0) {
          i = i + 3;                                           // charset designation: ESC ( B
        } else if (kind === '#' || kind === '%' || kind === ' ') {
          i = i + 3;
        } else {
          i = i + 2;                                           // a two-byte escape (ESC 7, ESC =, ESC M…)
        }
        continue;
      }
      // a refused newline at the very end of the text loses nothing: the row it would close lands below anyway
      if (ch === '\n') { if (!newline()) { if (i + 1 >= n) full = false; break; } i++; continue; }
      if (ch === '\r') { col = 0; i++; continue; }
      if (ch === '\b') { col = Math.max(0, col - 1); i++; continue; }
      if (ch === '\t') { var to = Math.min(last, (Math.floor(col / TAB) + 1) * TAB); while (col < to && put(' ')) { /* pad */ } i++; continue; }
      if (code < 0x20 || code === 0x7f || (code >= 0x80 && code < 0xa0)) { i++; continue; }   // other controls
      if (code >= 0xd800 && code <= 0xdbff && i + 1 < n) { put(text.slice(i, i + 2)); i += 2; continue; }
      put(ch); i++;
    }
    if (chars.length || col) {
      // the last row always lands: it is within the budget already, and it holds what drawing stopped on
      done += chars.length; rows.push({ c: chars, s: styles });
    }
    var out = [];
    for (var r = 0; r < rows.length; r++) {
      var segs = [], c = rows[r].c, st = rows[r].s, run = '', cur = null;
      for (var x = 0; x < c.length; x++) {
        if (st[x] !== cur && run) { segs.push({ text: run, style: cur }); run = ''; }
        cur = st[x]; run += c[x];
      }
      if (run) segs.push({ text: run, style: cur });
      out.push(segs);
    }
    return { lines: out, cells: done + rows.length, full: full };
  }
  function ansiToSegments(text, opts) { return screen(text, opts).lines; }

  // where the `… N lines cut …` rule goes, from header.mnem.truncated {lines, kept_head, kept_tail}: after the
  // first kept_head lines of output. `lines` is the output's whole length before the cut.
  function cutOf(header) {
    var t = header && header.mnem && header.mnem.truncated;
    if (!t || typeof t !== 'object') return null;
    var head = Math.max(0, Math.floor(Number(t.kept_head) || 0)), tail = Math.max(0, Math.floor(Number(t.kept_tail) || 0));
    var total = Math.floor(Number(t.lines) || 0);
    return { after: head, cut: Math.max(0, total - head - tail), kept_head: head, kept_tail: tail, lines: total };
  }
  // the size guard: above MAX_CHARS, the first and last KEEP lines; when those two together are still over
  // MAX_CHARS (a few very long lines), each end is cut by characters too — never overlapping, so no row is drawn
  // twice. A marker between them says what was left out. `marks` lists every rule to draw: {at: row, note}, where
  // a screen that ran out of its cell budget adds one at the place drawing stopped.
  var HALF = MAX_CHARS / 2;
  function fromLine(t) { var nl = t.indexOf('\n'); return nl >= 0 && nl < 65536 ? t.slice(nl + 1) : t; }
  function guarded(output, opts) {
    var width = opts && opts.width;
    if (output.length <= MAX_CHARS) {
      var whole = screen(output, { width: width });
      return { lines: whole.lines, dropped: 0, at: -1, note: '', unit: null, cells: whole.cells,
               marks: whole.full ? [{ at: whole.lines.length, note: FULL_NOTE }] : [] };
    }
    var all = output.split('\n'), head, tail, dropped = 0, byChars = false;
    if (all.length > 2 * KEEP) {
      head = all.slice(0, KEEP).join('\n'); tail = all.slice(all.length - KEEP).join('\n'); dropped = all.length - 2 * KEEP;
      if (head.length + 1 + tail.length > MAX_CHARS) {
        byChars = true;
        if (head.length > HALF && tail.length > HALF) { head = head.slice(0, HALF); tail = fromLine(tail.slice(tail.length - HALF)); }
        else if (head.length > HALF) head = head.slice(0, MAX_CHARS - tail.length - 1);
        else tail = fromLine(tail.slice(tail.length - (MAX_CHARS - head.length - 1)));
      }
    } else {
      // over MAX_CHARS in few lines: the first and last HALF characters (output > 2 × HALF, so they cannot meet)
      byChars = true; head = output.slice(0, HALF); tail = fromLine(output.slice(output.length - HALF));
    }
    // the cell budget is shared in proportion to each end's length: head + tail ≤ MAX_CHARS < MAX_CELLS, so each
    // end's share covers its plain text whole, and only padding can run it out
    var hb = Math.floor(MAX_CELLS * head.length / Math.max(1, head.length + tail.length));
    var h = screen(head, { width: width, budget: hb, maxRows: KEEP });
    var t = screen(tail, { width: width, budget: MAX_CELLS - hb, maxRows: Math.max(1, 2 * KEEP - h.lines.length) });
    var hidden = output.length - head.length - tail.length;
    var note = byChars ? '… ' + Math.round(hidden / 1024) + ' KB not shown here; download has the rest …'
                       : '… ' + dropped + ' lines not shown here; download has the rest …';
    var marks = [];
    if (h.full) marks.push({ at: h.lines.length, note: FULL_NOTE });
    else marks.push({ at: h.lines.length, note: note });
    if (t.full) marks.push({ at: h.lines.length + t.lines.length, note: FULL_NOTE });
    return { lines: h.lines.concat(t.lines), dropped: byChars ? hidden : dropped, at: h.lines.length, note: note,
             unit: byChars ? 'chars' : 'lines', cells: h.cells + t.cells, marks: marks };
  }
  function fmtDuration(d) {
    d = Number(d); if (!isFinite(d) || d < 0) return null;
    if (d < 60) return (Math.round(d * 10) / 10) + ' s';
    var m = Math.floor(d / 60), s = Math.round(d - m * 60);
    return m + ' min ' + s + ' s';
  }
  function footerText(header) {
    var mn = (header && header.mnem) || {}, parts = [];
    var ex = typeof mn.exit === 'number' && isFinite(mn.exit) ? Math.floor(mn.exit) : null;
    if (ex !== null) parts.push((ex === 0 ? '✓' : '✗') + ' exit ' + ex);
    var d = mn.duration_s != null ? fmtDuration(mn.duration_s) : null;
    if (d) parts.push(d);
    return parts.length ? { text: parts.join(' · '), ok: ex === null ? null : ex === 0 } : null;
  }

  // ------------------------------------------------------------------ DOM
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  var CUBE = [0, 95, 135, 175, 215, 255];
  function rgbOf(c) {
    // only numbers reach the page: an index 16–255 or a [r, g, b] the parser has already range-checked
    if (Array.isArray(c)) return 'rgb(' + byte(c[0]) + ', ' + byte(c[1]) + ', ' + byte(c[2]) + ')';
    if (c >= 232) { var g = 8 + 10 * (c - 232); return 'rgb(' + g + ', ' + g + ', ' + g + ')'; }
    c -= 16;
    return 'rgb(' + CUBE[Math.floor(c / 36) % 6] + ', ' + CUBE[Math.floor(c / 6) % 6] + ', ' + CUBE[c % 6] + ')';
  }
  function paint(span, style) {
    var cls = [], fg = style.fg, bg = style.bg;
    if (style.inverse) { var t = fg; fg = bg; bg = t; if (fg === null) cls.push('term-fg-inv'); if (bg === null) cls.push('term-bg-inv'); }
    if (style.bold) cls.push('term-b');
    if (style.dim) cls.push('term-d');
    if (style.italic) cls.push('term-i');
    if (style.underline) cls.push('term-u');
    if (typeof fg === 'number' && fg < 16) cls.push('term-fg-' + fg); else if (fg !== null) span.style.color = rgbOf(fg);
    if (typeof bg === 'number' && bg < 16) cls.push('term-bg-' + bg); else if (bg !== null) span.style.backgroundColor = rgbOf(bg);
    if (cls.length) span.className = cls.join(' ');
  }
  function rule(text) { return el('span', 'term-cut', text); }
  // draw a guarded screen into the output <pre> (emptied first): the rows, the cut rules, every marker
  function draw(pre, g, cut) {
    pre.textContent = '';
    function marksAt(row) { g.marks.forEach(function (m) { if (m.at === row) pre.appendChild(rule(m.note)); }); }
    for (var i = 0; i < g.lines.length; i++) {
      marksAt(i);
      if (cut && cut.cut > 0 && i === cut.after && g.at < 0) pre.appendChild(rule('… ' + cut.cut + ' lines cut …'));
      var segs = g.lines[i];
      for (var s = 0; s < segs.length; s++) {
        var st = segs[s].style;
        if (st === PLAIN) { pre.appendChild(document.createTextNode(segs[s].text)); continue; }
        var span = el('span', null, segs[s].text);
        paint(span, st);
        pre.appendChild(span);
      }
      if (i < g.lines.length - 1) pre.appendChild(document.createTextNode('\n'));
    }
    if (cut && cut.cut > 0 && g.at < 0 && cut.after >= g.lines.length) pre.appendChild(rule('… ' + cut.cut + ' lines cut …'));
    marksAt(g.lines.length);
  }

  // ------------------------------------------------------------------ replay (timing "recorded" only)
  // The player's clock runs on IDLE-CAPPED time: a gap between two events longer than IDLE_CAP seconds counts as
  // IDLE_CAP, so a recording that sat waiting for a minute replays in two seconds. The frame at time t is the
  // screen of the events at or before t, drawn by the same screen() and guarded() as the final view, so the player
  // is held to the same cell budget, row cap and size guard.
  var IDLE_CAP = 2;
  var SPEEDS = [1, 2, 4];
  var TICK_MS = 50;
  function recorded(parsed) {
    var m = parsed && parsed.header && parsed.header.mnem;
    return !!(m && m.timing === 'recorded' && parsed.events.length);
  }
  // the idle-capped time of every event, in seconds; times that go backwards count as no gap
  function timeline(events, cap) {
    cap = cap == null ? IDLE_CAP : cap;
    var out = [], prev = 0, at = 0;
    for (var i = 0; i < events.length; i++) {
      var t = Number(events[i].t); if (!isFinite(t)) t = prev;
      var gap = Math.max(0, t - prev);
      at += Math.min(gap, cap); out.push(at); prev = Math.max(prev, t);
    }
    return out;
  }
  // how many events are at or before capped time t (binary search over the timeline)
  function countAt(times, t) {
    var lo = 0, hi = times.length;
    while (lo < hi) { var mid = (lo + hi) >> 1; if (times[mid] <= t + 1e-9) lo = mid + 1; else hi = mid; }
    return lo;
  }
  // the recording as it stood at capped time t: the same header, the events at or before t
  function frameAt(parsed, t, times) {
    times = times || timeline(parsed.events);
    return { header: parsed.header, events: parsed.events.slice(0, countAt(times, t)), error: null };
  }
  function fmtClock(s) { return (Math.round(s * 10) / 10).toFixed(1) + ' s'; }
  // the controls under the output: play/pause, 1×/2×/4×, a scrubber, the clock. `opts.clock` (ms), `opts.setTimer`
  // and `opts.clearTimer` stand in for Date.now / setTimeout / clearTimeout (tests drive them).
  function player(box, pre, parsed, cut, opts) {
    var clock = opts.clock || function () { return Date.now(); };
    var setTimer = opts.setTimer || function (f, ms) { return setTimeout(f, ms); };
    var clearTimer = opts.clearTimer || function (h) { clearTimeout(h); };
    var times = timeline(parsed.events), total = times[times.length - 1];
    var width = parsed.header.width;
    var pos = total, speed = 1, playing = false, timer = null, startedAt = 0, startPos = 0;
    var shown = parsed.events.length;                         // the final screen is already drawn
    var bar = el('div', 'term-player');
    var play = el('button', 'term-play', '▶ Play'); play.type = 'button';
    var speeds = el('span', 'term-speeds');
    var speedBtns = SPEEDS.map(function (x) {
      var b = el('button', 'term-speed' + (x === 1 ? ' on' : ''), x + '×'); b.type = 'button';
      b.setAttribute('aria-pressed', x === 1 ? 'true' : 'false');
      b.addEventListener('click', function () { setSpeed(x); });
      speeds.appendChild(b); return b;
    });
    var scrub = el('input', 'term-scrub'); scrub.type = 'range'; scrub.min = '0';
    // max is a multiple of the step at or past the last event: a browser snaps a range's value DOWN to a step
    // multiple, so a max of round(total ms) would leave the rightmost position short of the final screen.
    // show() clamps to total, so the few extra milliseconds draw the final screen.
    scrub.max = String(Math.ceil(total * 100) * 10); scrub.step = '10'; scrub.value = scrub.max;
    scrub.setAttribute('aria-label', 'Position in the recording');
    var time = el('span', 'term-time mono');
    bar.appendChild(play); bar.appendChild(speeds); bar.appendChild(scrub); bar.appendChild(time);

    function show(t) {
      pos = Math.max(0, Math.min(total, t));
      var k = countAt(times, pos);
      if (k !== shown) {
        shown = k;
        var part = { header: parsed.header, events: parsed.events.slice(0, k) };
        var g = guarded(outputOf(part), { width: width });
        // the `… N lines cut …` rule goes where the kept head meets the kept tail: on the final frame, and on any
        // frame that has reached past the head (more rows than cut.after)
        draw(pre, g, cut && (k === parsed.events.length || g.lines.length > cut.after) ? cut : null);
      }
      scrub.value = pos >= total ? scrub.max : String(Math.round(pos * 1000));
      time.textContent = fmtClock(pos) + ' / ' + fmtClock(total);
    }
    function tick() {
      timer = null;
      if (!playing) return;
      if (box.isConnected === false) { stop(); return; }      // taken out of the page without a stop: end here
      var t = startPos + (clock() - startedAt) / 1000 * speed;
      if (t >= total) { show(total); stop(); return; }
      show(t);
      timer = setTimer(tick, TICK_MS);
    }
    function start() {
      if (pos >= total) show(0);                               // play from the end replays from the start
      playing = true; startedAt = clock(); startPos = pos;
      play.textContent = '❚❚ Pause'; play.setAttribute('aria-pressed', 'true');
      if (timer === null) timer = setTimer(tick, TICK_MS);
    }
    function stop() {
      playing = false;
      if (timer !== null) { clearTimer(timer); timer = null; }
      play.textContent = '▶ Play'; play.setAttribute('aria-pressed', 'false');
    }
    function setSpeed(x) {
      if (playing) { startPos = pos; startedAt = clock(); }
      speed = x;
      speedBtns.forEach(function (b, i) { var on = SPEEDS[i] === x; b.className = 'term-speed' + (on ? ' on' : ''); b.setAttribute('aria-pressed', on ? 'true' : 'false'); });
    }
    play.addEventListener('click', function () { if (playing) stop(); else start(); });
    scrub.addEventListener('input', function () {
      var t = Number(scrub.value) / 1000; if (!isFinite(t)) return;
      show(t);
      if (playing) { startPos = pos; startedAt = clock(); }
    });
    show(total);
    return { node: bar, stop: stop, start: start, seek: show, setSpeed: setSpeed,
             state: function () { return { pos: pos, total: total, playing: playing, speed: speed, shown: shown }; } };
  }

  function render(input, opts) {
    opts = opts || {};
    var parsed = typeof input === 'string' ? parse(input) : input;
    if (!parsed || parsed.error || !parsed.header) return null;   // the caller shows plain text and says why
    var header = parsed.header, box = el('div', 'term');
    var cmd = typeof header.command === 'string' ? header.command : '';
    if (cmd) {
      var p = el('div', 'term-cmd');
      p.appendChild(el('span', 'term-prompt', '$ '));
      p.appendChild(document.createTextNode(cmd));
      box.appendChild(p);
    }
    var cut = cutOf(header), pre = el('pre', 'term-out');
    // the default view is the final screen, drawn at once; a player (opt-in play) only for recorded timing
    draw(pre, guarded(outputOf(parsed), { width: header.width }), cut);
    box.appendChild(pre);
    var f = footerText(header);
    if (f) box.appendChild(el('div', 'term-foot' + (f.ok === true ? ' ok' : f.ok === false ? ' fail' : ''), f.text));
    if (recorded(parsed)) {
      var pl = player(box, pre, parsed, cut, opts);
      box.appendChild(pl.node);
      box._termPlayer = pl;
    }
    // what the viewer calls when it closes or opens something else: stops a playing replay and its timer
    box._termStop = function () { if (box._termPlayer) box._termPlayer.stop(); };
    return box;
  }
  // stop every replay under a root (the viewer body, the panel): browse.js's stopMedia calls this
  function stopAll(root) {
    if (!root || !root.querySelectorAll) return;
    root.querySelectorAll('.term').forEach(function (b) { if (b._termStop) b._termStop(); });
  }
  // the header of a cast, from its first line only — the record panel's command / exit / duration
  function headerFields(text) {
    var p = parse(String(text == null ? '' : text).split('\n', 1)[0]);
    if (p.error) return null;
    var h = p.header, mn = h.mnem && typeof h.mnem === 'object' ? h.mnem : {}, out = {};
    if (typeof h.command === 'string' && h.command) out.command = h.command;
    if (typeof mn.exit === 'number' && isFinite(mn.exit)) out.exit = Math.floor(mn.exit);
    var d = mn.duration_s != null ? fmtDuration(mn.duration_s) : null;
    if (d) out.duration = d;
    return out;
  }

  var api = { MAX_CHARS: MAX_CHARS, KEEP: KEEP, MAX_WIDTH: MAX_WIDTH, MAX_CELLS: MAX_CELLS, IDLE_CAP: IDLE_CAP,
              screen: screen, parse: parse, outputOf: outputOf, ansiToSegments: ansiToSegments, cutOf: cutOf,
              footerText: footerText, guarded: guarded, render: render, PLAIN: PLAIN, recorded: recorded,
              timeline: timeline, countAt: countAt, frameAt: frameAt, stopAll: stopAll, headerFields: headerFields };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  return api;
})();
