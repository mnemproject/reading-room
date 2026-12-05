// The reading view of a record that has no content of its own — nothing to play, show or download, only what the
// record says. A `conversation` (yettagam YIP-0033, /ytypes/conversation/) reads as the conversation: who took part,
// each exchange's words, the decisions, plans, artifacts, open questions and follow-ups, and its graph[] edges as
// links. Any other such record reads as its fields, in order, with its graph[] edges as links.
//
// The record is UNTRUSTED: everything from it goes into the page as text (createElement + textContent), never as
// markup, and no attribute is set from it except an href this file built itself:
//   - a metarium:// edge  → this room's resolver, /metarium/<genesis>/<channel>/<path>[?l=…] (the path, so the
//                           latest version; a #kuri pin shows in the title); clicking lands on it in its book
//   - a path in this book → the caller's bookHref(path) (a ?folder=&select= deep link); clicking opens it in place
//   - an https:// URL     → itself, in a new tab, with no opener and no referrer
//   - anything else       → plain text, no link
// Driven by browse.js; node-tested with a stand-in document (tests/test_reading_view.py).
(function (root) {
  'use strict';

  var METARIUM = /^metarium:\/\/(0x[0-9a-fA-F]{1,128})\/(\d{1,10})(\/[^\s?#]*)?(\?[^\s#]*)?(#\S*)?$/;
  var CONVERSATION = '/ytypes/conversation/';

  function str(v) { return typeof v === 'string' ? v : (typeof v === 'number' ? String(v) : ''); }
  function arr(v) { return Array.isArray(v) ? v : []; }
  function obj(v) { return v && typeof v === 'object' && !Array.isArray(v) ? v : {}; }
  function decode(p) { try { return decodeURIComponent(p); } catch (x) { return null; } }

  function isConversation(rec) {
    var r = obj(rec);
    return r.ytype === CONVERSATION || r.ytype === 'conversation';
  }

  // the segments of a path, each decoded once; null when one climbs (`.`, `..`) or carries a control character
  function cleanSegments(path) {
    var out = [];
    var parts = String(path || '').split('/');
    for (var i = 0; i < parts.length; i++) {
      if (parts[i] === '') continue;
      var d = decode(parts[i]);
      if (d == null || d === '.' || d === '..' || /[\u0000-\u001f\u007f]/.test(d)) return null;
      out.push(d);
    }
    return out;
  }

  // Where a target opens: {href, kind: 'metarium'|'book'|'external', path?} or null for a reference with no link.
  function targetLink(t, opts) {
    if (typeof t !== 'string' || !t || t.length > 4096) return null;
    var m = METARIUM.exec(t);
    if (m) {
      var segs = cleanSegments(m[3] || '/');
      if (!segs) return null;
      // the link follows the PATH (what is there now). A pinned version (#kuri) rides along as `pin`, for the title:
      // a folder's pin goes stale with every push into it, and the resolver refuses a pin that is not current.
      var frag = m[5] ? decode(m[5].slice(1)) : null;
      var pin = frag && /^[A-Za-z0-9]+:\/\/[A-Za-z0-9._~-]+$/.test(frag) ? frag : null;
      var l = /[?&]l=([^&#]*)/.exec(m[4] || '');
      var label = l ? decode(l[1].replace(/\+/g, ' ')) : null;
      return { kind: 'metarium', pin: pin,
               href: '/metarium/' + m[1].toLowerCase() + '/' + Number(m[2]) + '/' + segs.map(encodeURIComponent).join('/') +
                     (label ? '?l=' + encodeURIComponent(label) : '') };
    }
    if (/^https:\/\/[^\s]+$/.test(t) && !/[\u0000-\u001f\u007f]/.test(t)) return { kind: 'external', href: t };
    if (t.charAt(0) === '/' && t.charAt(1) !== '/' && opts && typeof opts.bookHref === 'function') {
      var s = cleanSegments(t);
      if (!s || !s.length) return null;
      var p = '/' + s.join('/');
      return { kind: 'book', path: p, href: opts.bookHref(p) };
    }
    return null;
  }

  function Reader(doc, opts) {
    this.doc = doc; this.opts = opts || {};
  }
  Reader.prototype.el = function (tag, cls, text) {
    var e = this.doc.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = String(text);
    return e;
  };
  // a target as a link when it has somewhere to go, else as text
  Reader.prototype.link = function (target, label) {
    var shown = str(label) || str(target);
    var t = targetLink(target, this.opts);
    if (!t) return this.el('span', 'rd-ref mono', shown);
    var a = this.el('a', 'rd-link rd-' + t.kind, shown);
    a.setAttribute('href', t.href);
    a.setAttribute('title', str(target) + (t.pin ? '\npinned version ' + t.pin + ' — the link opens what is at the path now' : ''));
    if (t.kind === 'external') { a.setAttribute('target', '_blank'); a.setAttribute('rel', 'noopener noreferrer'); }
    else if (t.kind === 'metarium' && typeof this.opts.openMetarium === 'function') {
      // in the room, a chain link lands on the thing itself in its book (the resolver says where); the href is
      // the resolver page, for a new tab
      var follow = this.opts.openMetarium, href = t.href;
      a.addEventListener('click', function (ev) {
        if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.button === 1) return;
        ev.preventDefault(); follow(href);
      });
    }
    else if (t.kind === 'book' && typeof this.opts.openBookPath === 'function') {
      var open = this.opts.openBookPath, path = t.path;
      a.addEventListener('click', function (ev) {
        if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.button === 1) return;   // a new tab follows the href
        ev.preventDefault(); open(path);
      });
    }
    return a;
  };
  Reader.prototype.section = function (title, nodes) {
    nodes = nodes.filter(Boolean);
    if (!nodes.length) return null;
    var s = this.el('section', 'rd-section');
    s.appendChild(this.el('h3', 'rd-h', title));
    nodes.forEach(function (n) { s.appendChild(n); });
    return s;
  };
  Reader.prototype.chips = function (items) {
    var self = this, box = this.el('div', 'rd-chips');
    items.filter(Boolean).forEach(function (t) { box.appendChild(self.el('span', 'chip', t)); });
    return box;
  };
  Reader.prototype.text = function (cls, t) { return str(t) ? this.el('div', 'rd-text ' + (cls || ''), t) : null; };

  Reader.prototype.head = function (rec, kindLabel) {
    var h = this.el('header', 'rd-head');
    h.appendChild(this.el('div', 'eyebrow', kindLabel));
    h.appendChild(this.el('h2', 'rd-title', str(rec.label) || str(rec.title) || str(rec.display_name) || str(rec.name) || '(untitled)'));
    var d = str(rec.description) || str(rec.summary);
    if (d) h.appendChild(this.el('p', 'rd-desc', d));
    return h;
  };

  Reader.prototype.edges = function (rec) {
    var self = this, g = arr(rec.graph).filter(function (e) { return e && typeof e === 'object'; });
    if (!g.length) return null;
    var ul = this.el('ul', 'rd-edges');
    g.slice(0, 200).forEach(function (e) {
      var li = self.el('li', 'rd-edge');
      if (str(e.predicate)) li.appendChild(self.el('span', 'chip rd-pred', e.predicate));
      li.appendChild(self.link(e.yobj, str(e.yobj_label) || str(e.label)));
      var kind = str(e.ytype_label) || str(e.ytype).replace(/^\/ytypes\/|\/$/g, '');
      if (kind) li.appendChild(self.el('span', 'mono faint', kind));
      if (str(e.note)) li.appendChild(self.el('span', 'faint', e.note));
      ul.appendChild(li);
    });
    if (g.length > 200) ul.appendChild(this.el('li', 'faint', '… ' + (g.length - 200) + ' more'));
    return this.section('graph · ' + g.length, [ul]);
  };

  // decisions / plans / artifacts / open questions / follow-ups: one list each
  Reader.prototype.items = function (title, list) {
    var self = this;
    list = arr(list).filter(function (x) { return x && typeof x === 'object'; });
    if (!list.length) return null;
    var ul = this.el('ul', 'rd-items');
    list.forEach(function (it) {
      var li = self.el('li', 'rd-item');
      var meta = self.el('div', 'rd-item-meta'), any = false;
      if (str(it.id)) { meta.appendChild(self.el('span', 'mono faint', it.id)); any = true; }
      if (str(it.status)) { meta.appendChild(self.el('span', 'chip', it.status)); any = true; }
      if (str(it.exchange)) { meta.appendChild(self.el('span', 'mono faint', '#' + str(it.exchange))); any = true; }
      if (any) li.appendChild(meta);
      li.appendChild(self.el('div', 'rd-text', str(it.text) || str(it.label) || '—'));
      if (str(it.target)) li.appendChild(self.link(it.target));
      ul.appendChild(li);
    });
    return this.section(title + ' · ' + list.length, [ul]);
  };

  Reader.prototype.actions = function (acts) {
    var self = this;
    acts = arr(acts).filter(function (a) { return a && typeof a === 'object'; });
    if (!acts.length) return null;
    var ul = this.el('ul', 'rd-actions');
    acts.forEach(function (a) {
      var li = self.el('li', 'rd-action');
      if (str(a.kind)) li.appendChild(self.el('span', 'chip', a.kind));
      if (str(a.target)) li.appendChild(self.link(a.target));
      if (str(a.outcome)) li.appendChild(self.el('div', 'rd-text faint', a.outcome));
      ul.appendChild(li);
    });
    return ul;
  };

  Reader.prototype.conversation = function (rec) {
    var self = this, page = this.el('article', 'rd-page rd-conversation');
    page.appendChild(this.head(rec, 'conversation'));
    var win = obj(rec.window), env = obj(rec.environment);
    page.appendChild(this.chips([str(rec.status), str(win.opened_at) && 'opened ' + win.opened_at,
                                 str(win.closed_at) && 'closed ' + win.closed_at, str(env.app), str(env.deployment)]));
    var people = arr(rec.participants).filter(function (p) { return p && typeof p === 'object'; }).map(function (p) {
      var row = self.el('li', 'rd-participant');
      row.appendChild(self.el('span', 'rd-who', str(p.name) || '(unnamed)'));
      if (str(p.role)) row.appendChild(self.el('span', 'chip', p.role));
      var extra = [str(p.product), str(p.model), str(p.address)].filter(Boolean).join(' · ');
      if (extra) row.appendChild(self.el('span', 'mono faint', extra));
      return row;
    });
    if (people.length) { var pl = this.el('ul', 'rd-participants'); people.forEach(function (r) { pl.appendChild(r); }); page.appendChild(this.section('participants', [pl])); }
    var ex = arr(rec.exchanges).filter(function (x) { return x && typeof x === 'object'; });
    if (ex.length) {
      var ol = this.el('ol', 'rd-exchanges');
      ex.forEach(function (x, i) {
        var li = self.el('li', 'rd-exchange');
        var meta = self.el('div', 'rd-item-meta');
        meta.appendChild(self.el('span', 'mono faint', '#' + (str(x.n) || String(i + 1))));
        if (str(x.at)) meta.appendChild(self.el('span', 'mono faint', x.at));
        li.appendChild(meta);
        var person = obj(x.person), agent = obj(x.agent);
        if (str(person.text)) {
          var pb = self.el('div', 'rd-turn rd-person');
          pb.appendChild(self.el('div', 'rd-turn-who', str(person.by) || 'person'));
          pb.appendChild(self.el('div', 'rd-verbatim', person.text));
          li.appendChild(pb);
        }
        if (str(agent.text) || arr(agent.actions).length) {
          var ab = self.el('div', 'rd-turn rd-agent');
          ab.appendChild(self.el('div', 'rd-turn-who', str(agent.by) || 'agent'));
          if (str(agent.text)) ab.appendChild(self.el('div', 'rd-verbatim', agent.text));
          var acts = self.actions(agent.actions); if (acts) ab.appendChild(acts);
          li.appendChild(ab);
        }
        ol.appendChild(li);
      });
      page.appendChild(this.section('exchanges · ' + ex.length, [ol]));
    }
    [['decisions', rec.decisions], ['plans', rec.plans], ['artifacts', rec.artifacts],
     ['open questions', rec.questions_open], ['follow-ups', rec.follow_ups]].forEach(function (s) {
      var n = self.items(s[0], s[1]); if (n) page.appendChild(n);
    });
    var files = arr(rec.files_touched).filter(function (f) { return f && typeof f === 'object'; });
    if (files.length) {
      var fl = this.el('ul', 'rd-items');
      files.forEach(function (f) { fl.appendChild(self.el('li', 'mono', [str(f.change), str(f.repo), str(f.path)].filter(Boolean).join('  '))); });
      page.appendChild(this.section('files touched · ' + files.length, [fl]));
    }
    var g = this.edges(rec); if (g) page.appendChild(g);
    return page;
  };

  var HEAD_KEYS = ['name', 'label', 'title', 'display_name', 'description', 'summary', 'graph',
                   'ytype', 'ytype_label', 'ytype_uri', 'ytype_version', 'uuid', '$schema'];
  // a value as text: a short scalar on a line, a short flat object as sub-rows, anything else as indented JSON text
  Reader.prototype.value = function (v) {
    var self = this;
    if (v == null) return this.el('span', 'faint', '—');
    if (typeof v === 'string') return (v.indexOf('metarium://') === 0 || v.indexOf('https://') === 0) ? this.link(v) : this.el('span', 'rd-verbatim', v);
    if (typeof v !== 'object') return this.el('span', 'mono', typeof v === 'boolean' ? (v ? 'yes' : 'no') : String(v));
    if (Array.isArray(v) && v.every(function (x) { return typeof x === 'string' || typeof x === 'number'; }) && v.length <= 40) {
      var ul = this.el('ul', 'rd-list'); v.forEach(function (x) { var li = self.el('li'); li.appendChild(self.value(x)); ul.appendChild(li); }); return ul;
    }
    var keys = Array.isArray(v) ? [] : Object.keys(v);
    if (keys.length && keys.length <= 16 && keys.every(function (k) { var x = v[k]; return x == null || typeof x !== 'object'; })) {
      var dl = this.el('dl', 'rd-kv');
      keys.forEach(function (k) { dl.appendChild(self.el('dt', 'mono faint', k.replace(/_/g, ' '))); var dd = self.el('dd'); dd.appendChild(self.value(v[k])); dl.appendChild(dd); });
      return dl;
    }
    return this.el('pre', 'mono rd-json', JSON.stringify(v, null, 2));
  };
  Reader.prototype.record = function (rec) {
    var self = this, page = this.el('article', 'rd-page rd-record');
    page.appendChild(this.head(rec, str(rec.ytype_label) || str(rec.ytype).replace(/^\/ytypes\/|\/$/g, '') || 'record'));
    var dl = this.el('dl', 'rd-kv rd-fields');
    Object.keys(rec).filter(function (k) { return HEAD_KEYS.indexOf(k) < 0; }).forEach(function (k) {
      dl.appendChild(self.el('dt', 'mono faint', k.replace(/_/g, ' ')));
      var dd = self.el('dd'); dd.appendChild(self.value(rec[k])); dl.appendChild(dd);
    });
    var fs = this.section('fields', [dl]); if (fs) page.appendChild(fs);
    var g = this.edges(rec); if (g) page.appendChild(g);
    return page;
  };

  // the reading page for `rec`: a conversation as a conversation, any other record as its fields
  function render(doc, rec, opts) {
    var r = new Reader(doc, opts);
    rec = obj(rec);
    return isConversation(rec) ? r.conversation(rec) : r.record(rec);
  }

  root.rrReading = { render: render, isConversation: isConversation, targetLink: targetLink };
})(typeof window !== 'undefined' ? window : globalThis);
