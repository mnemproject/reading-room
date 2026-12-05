// Graph studio, S2: the layout (docs/graph-studio-plan.md §2).
//
// layout(scene, previous?) → {id: {x, y, z, r, layer, shape}}: where every node of a `studio-scene/1` sits, in
// 3-D units, with no DOM and no randomness. The SVG board (S3), the depth view (S5) and a native studio (S6) all
// draw from this one answer, so a board opens the same way in every one of them.
//
// - Deterministic: start positions and shapes are seeded from a hash of each node's id, and nodes are visited in
//   id order, so the same scene lays out the same way whatever order its nodes arrive in.
// - Constraints first: a deck's slides are pinned in order along a gentle river; each slide's sources sit in a
//   ring around it, clear of the river; everything else settles next to a node already placed, with cards for
//   other chains and the web set further out.
// - Then a short collision pass removes overlaps, and a last sweep walks any shape that is still wedged
//   outward until it is clear. Shapes never overlap unless two of them were both pinned on top of each other.
// - `previous` (the board already drawn, or positions the person dragged) pins those nodes where they were, so an
//   expansion merges into the board without moving what is already on it.
//
// Every value read from the scene is treated as data: ids are only hashed and used as map keys; nothing here
// builds markup. The result is a null-prototype map (an id like `__proto__` is just a key): read it with
// Object.keys / `id in positions`, never positions.hasOwnProperty. Shared by the page (window.mnemStudioLayout) and by the tests (node: module.exports).
(function (root) {
  'use strict';

  var GAP = 18;                 // the clear space kept between two shapes
  var Z_STEP = 120;             // depth between layers (the desktop board ignores z)
  var RIVER_SWAY = 70;          // how far the river bends above and below its line
  var RIVER_CLEAR = Math.PI / 7; // the arc either side of the river a slide's ring leaves empty
  var RELAX_ROUNDS = 160;
  var CLEAR_ROUNDS = 240;
  var SLACK = 0.5;
  var FAR_OUT = 1e7;            // a remembered position further out than this is junk, not a place
  var FAN = 6;                  // a node with more new neighbours than this lays them out as a ring, not one by one

  // Base radius by kind; a long label grows a shape a little, up to a cap.
  var RADIUS = {
    deck: 92, conversation: 70, collection: 64, slide: 66, video: 56, picture: 54, audio: 50, document: 48,
    bookmark: 46, record: 46, chain: 36, web: 36, unreadable: 32, reference: 28
  };
  // Layers, back to front: the deck, then slides, then what they stand on, then cards from elsewhere.
  var LAYER = { deck: 0, conversation: 0, slide: 1, chain: 3, web: 3, reference: 3, unreadable: 3 };
  var FAR = { chain: true, web: true, reference: true, unreadable: true };

  // ---------------------------------------------------------------------------------------------- seeds

  function hash(str) {          // FNV-1a, 32-bit
    var h = 0x811c9dc5;
    str = String(str);
    for (var i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 0x01000193) >>> 0;
    }
    return h >>> 0;
  }

  function rng(seed) {          // mulberry32: a small, fast, seeded stream in [0, 1)
    var a = seed >>> 0;
    return function () {
      a = (a + 0x6D2B79F5) >>> 0;
      var t = a;
      t = Math.imul(t ^ (t >>> 15), t | 1);
      t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  function round(v) { return Math.round(v * 100) / 100; }

  function own(map, key) { return Object.prototype.hasOwnProperty.call(map, key); }
  function dict() { return Object.create(null); }   // a map keyed by scene ids: no prototype for an id to hit

  function kindOf(node) { return typeof node.kind === 'string' ? node.kind : 'record'; }

  function radiusOf(node) {
    var base = own(RADIUS, kindOf(node)) ? RADIUS[kindOf(node)] : RADIUS.record;
    var label = typeof node.label === 'string' ? node.label.length : 0;
    return base + Math.min(label, 60) * 0.25;
  }

  // An organic outline: 7–9 radial nudges around an ellipse, inside the radius the layout keeps clear, and a turn — all from the id. The renderer runs a
  // closed Catmull-Rom curve through outline(); a 3-D renderer extrudes the same points.
  function shapeOf(id) {
    var r = rng(hash('shape:' + id));
    var n = 7 + Math.floor(r() * 3);
    var k = [];
    // 0.80–0.94 of r: a closed Catmull-Rom curve through these bulges a little past them, and must stay inside r
    for (var i = 0; i < n; i++) k.push(round(0.8 + r() * 0.14));
    return { rot: round(r() * Math.PI * 2), squash: round(0.86 + r() * 0.14), k: k };
  }

  function outline(entry) {     // [[x, y], …] relative to the centre, never past entry.r
    var s = entry.shape, out = [];
    var n = s.k.length;
    for (var i = 0; i < n; i++) {
      var a = s.rot + (i / n) * Math.PI * 2;
      var rr = entry.r * s.k[i];
      var x = Math.cos(a) * rr, y = Math.sin(a) * rr * s.squash;
      out.push([round(x), round(y)]);
    }
    return out;
  }

  // ---------------------------------------------------------------------------------------------- reading the scene

  function isFiniteNumber(v) { return typeof v === 'number' && isFinite(v); }

  function readScene(scene) {
    var nodes = dict(), ids = [];
    function weight(n) { try { return JSON.stringify(n); } catch (e) { return ''; } }
    (Array.isArray(scene && scene.nodes) ? scene.nodes : []).forEach(function (n) {
      if (!n || typeof n.id !== 'string') return;
      if (n.id in nodes) {       // a duplicate id: keep the one that sorts first, whatever order they came in
        if (weight(n) < weight(nodes[n.id])) nodes[n.id] = n;
        return;
      }
      nodes[n.id] = n;
      ids.push(n.id);
    });
    ids.sort();
    var adj = dict();
    ids.forEach(function (id) { adj[id] = []; });
    (Array.isArray(scene && scene.edges) ? scene.edges : []).forEach(function (e) {
      if (!e || !adj[e.from] || !adj[e.to] || e.from === e.to) return;
      adj[e.from].push(e.to);
      adj[e.to].push(e.from);
    });
    ids.forEach(function (id) { adj[id].sort(); });
    var groups = (Array.isArray(scene && scene.groups) ? scene.groups : []).filter(function (g) {
      return g && nodes[g.anchor] && Array.isArray(g.members);
    }).sort(function (a, b) {   // several groups on one anchor merge in id order; members keep their given order
      var x = String(a.id), y = String(b.id);
      return x < y ? -1 : x > y ? 1 : 0;
    });
    var focus = typeof (scene && scene.focus) === 'string' && nodes[scene.focus] ? scene.focus : ids[0];
    return { nodes: nodes, ids: ids, adj: adj, groups: groups, focus: focus };
  }

  function slidesOf(s, deckId) {
    return s.ids.filter(function (id) {
      var n = s.nodes[id];
      return kindOf(n) === 'slide' && n.parent === deckId;
    }).sort(function (a, b) {
      var oa = s.nodes[a].order, ob = s.nodes[b].order;
      oa = isFiniteNumber(oa) ? oa : Infinity;
      ob = isFiniteNumber(ob) ? ob : Infinity;
      return oa - ob || (a < b ? -1 : a > b ? 1 : 0);
    });
  }

  // ---------------------------------------------------------------------------------------------- placing

  function ringFit(anchorR, memberRs, arcs) {
    // Rings outward from the anchor: each holds as many members as fit along its usable arc.
    var rings = [], i = 0, radius = anchorR, total = arcs.reduce(function (t, a) { return t + (a[1] - a[0]); }, 0);
    while (i < memberRs.length) {
      var widest = 0, j = i;
      for (var q = i; q < memberRs.length; q++) widest = Math.max(widest, memberRs[q]);
      radius += GAP + widest;
      var capacity = Math.max(1, Math.floor((total * radius) / (2 * widest + GAP)));
      j = Math.min(memberRs.length, i + capacity);
      rings.push({ radius: radius, from: i, to: j });
      radius += widest;
      i = j;
    }
    return rings;
  }

  function arcAngle(arcs, t) {  // t in [0, 1) along the usable arcs, laid end to end
    var total = arcs.reduce(function (s, a) { return s + (a[1] - a[0]); }, 0), at = t * total;
    for (var i = 0; i < arcs.length; i++) {
      var len = arcs[i][1] - arcs[i][0];
      if (at <= len) return arcs[i][0] + at;
      at -= len;
    }
    return arcs[arcs.length - 1][1];
  }

  // The outer radius a ring of these members would need around an anchor (for river spacing).
  function ringExtent(anchorR, memberRs, arcs) {
    if (!memberRs.length) return anchorR;
    var rings = ringFit(anchorR, memberRs, arcs), last = rings[rings.length - 1];
    var widest = 0;
    for (var i = last.from; i < last.to; i++) widest = Math.max(widest, memberRs[i]);
    return last.radius + widest;
  }

  function layout(scene, previous) {
    var s = readScene(scene);
    var out = dict(), pinned = dict(), target = dict();
    if (!s.ids.length) return out;

    function entry(id) {
      var n = s.nodes[id];
      var layer = own(LAYER, kindOf(n)) ? LAYER[kindOf(n)] : 2;
      return { x: 0, y: 0, z: layer * Z_STEP, r: round(radiusOf(n)), layer: layer, shape: shapeOf(id) };
    }
    function put(id, x, y, pin) {
      if (out[id]) return false;
      var e = entry(id);
      e.x = x; e.y = y;
      out[id] = e;
      target[id] = [x, y];
      if (pin) pinned[id] = true;
      return true;
    }

    // 1. What was already on the board stays exactly where it was.
    if (previous && typeof previous === 'object') {
      s.ids.forEach(function (id) {
        var p = own(previous, id) ? previous[id] : null;
        if (p && isFiniteNumber(p.x) && isFiniteNumber(p.y) && Math.abs(p.x) <= FAR_OUT && Math.abs(p.y) <= FAR_OUT) {
          put(id, p.x, p.y, true);
        }
      });
    }

    // Which slide owns each source: its first group by slide order (a source two slides share sits by the first).
    var membersOf = dict();
    s.groups.forEach(function (g) {
      (membersOf[g.anchor] = membersOf[g.anchor] || []);
      g.members.forEach(function (m) {
        if (typeof m === 'string' && s.nodes[m] && m !== g.anchor && membersOf[g.anchor].indexOf(m) < 0) {
          membersOf[g.anchor].push(m);
        }
      });
    });
    var owned = dict();
    var cameFrom = dict();   // who placed each node: the direction its own neighbours grow in is away from it

    // 2. The river: the focus deck upstream at the origin, then its slides in order.
    var focusNode = s.nodes[s.focus];
    var river = kindOf(focusNode) === 'deck' ? slidesOf(s, s.focus) : [];
    var aroundRiver = [[RIVER_CLEAR, Math.PI - RIVER_CLEAR], [Math.PI + RIVER_CLEAR, 2 * Math.PI - RIVER_CLEAR]];
    if (river.length) {
      put(s.focus, 0, 0, true);  // a no-op if the deck was dragged: the river starts wherever the deck is
      var deck = out[s.focus];
      var phase = (hash('river:' + s.focus) % 628) / 100;
      var runX = deck.x, prevExtent = deck.r;
      river.forEach(function (sid, i) {
        var mine = (membersOf[sid] || []).filter(function (m) { return !owned[m]; });
        mine.forEach(function (m) { owned[m] = sid; });
        var ext = ringExtent(entry(sid).r, mine.map(function (m) { return entry(m).r; }), aroundRiver);
        if (out[sid]) {         // a slide already on the board keeps its place; the river carries on past it
          runX = Math.max(runX, out[sid].x);
          prevExtent = ext;
          return;
        }
        // Two slides at least twice the larger ring apart: a source is then nearer its own slide than the next
        // (it is within its ring of its own, and at least a ring away from the other).
        var x = runX + 2 * Math.max(prevExtent, ext) + GAP * 2;
        var y = deck.y + Math.sin(i * 0.9 + phase) * RIVER_SWAY;
        // … and clear of anything already pinned there (a shape the person dragged into the river's path).
        for (var tries = 0; tries < 10000 && !riverClear(x, y, ext); tries++) x += GAP + 4;
        put(sid, x, y, true);
        runX = x;
        prevExtent = ext;
      });
    }

    function riverClear(x, y, ext) {
      for (var id in out) {
        if (Math.hypot(out[id].x - x, out[id].y - y) < ext + out[id].r + GAP) return false;
      }
      return true;
    }

    // 3. Rings: each anchor's members around it, the river's two crossings left open.
    function ring(anchor, members, arcs) {
      var free = members.filter(function (m) { return !out[m]; });
      if (!free.length) return;
      var a = out[anchor];
      var rings = ringFit(a.r, free.map(function (m) { return entry(m).r; }), arcs);
      var start = (hash('ring:' + anchor) % 1000) / 1000;
      rings.forEach(function (rg, ri) {
        var count = rg.to - rg.from;
        for (var i = rg.from; i < rg.to; i++) {
          var t = (((i - rg.from) + 0.5) / count + start + ri * 0.37) % 1;
          var ang = arcAngle(arcs, t);
          if (put(free[i], a.x + Math.cos(ang) * rg.radius, a.y + Math.sin(ang) * rg.radius, false)) cameFrom[free[i]] = anchor;
        }
      });
    }
    river.forEach(function (sid) {
      ring(sid, (membersOf[sid] || []).filter(function (m) { return owned[m] === sid; }), aroundRiver);
    });
    var whole = [[0, 2 * Math.PI]];

    // 4. The focus, if the river did not place it, at the origin; then a breadth-first walk outward: each node
    //    sits beside its first placed neighbour, at an angle from its id, further out if it is a card.
    if (!out[s.focus]) put(s.focus, 0, 0, true);
    var queue = s.ids.filter(function (id) { return out[id]; });
    queue.sort(function (a, b) { return a === s.focus ? -1 : b === s.focus ? 1 : (a < b ? -1 : a > b ? 1 : 0); });
    function besides(id, nb) {
      var n = s.nodes[id], a = out[nb], r = radiusOf(n);
      // grow away from whatever placed the neighbour (a slide, for a slide's source), else away from the focus:
      // along the river, "away from the focus" would point straight into the next slide's ring
      var from = cameFrom[nb] && out[cameFrom[nb]] ? out[cameFrom[nb]] : out[s.focus];
      var awayX = a.x - from.x, awayY = a.y - from.y;
      var base = (awayX || awayY) ? Math.atan2(awayY, awayX) : 0;
      var spread = (hash('at:' + id) % 1000) / 1000;
      var ang = (awayX || awayY) ? base + (spread - 0.5) * Math.PI : spread * Math.PI * 2;
      var dist = a.r + r + GAP * (own(FAR, kindOf(n)) ? 4 : 1.5);
      if (put(id, a.x + Math.cos(ang) * dist, a.y + Math.sin(ang) * dist, false)) cameFrom[id] = nb;
    }
    for (var qi = 0; qi < queue.length; qi++) {
      var at = queue[qi];
      if (membersOf[at]) {      // an anchor the walk reached (a slide of a deck that is not the focus, say)
        var before = membersOf[at].filter(function (m) { return !out[m]; });
        ring(at, membersOf[at], whole);
        before.forEach(function (m) { if (out[m]) queue.push(m); });
      }
      var fresh = s.adj[at].filter(function (nb) { return !out[nb]; });
      if (fresh.length > FAN) {  // a hub: its new neighbours in rings, facing away from whatever placed it
        var from = cameFrom[at] && out[cameFrom[at]] ? out[cameFrom[at]] : null;
        var arcs = whole;
        if (from && (out[at].x !== from.x || out[at].y !== from.y)) {
          var away = Math.atan2(out[at].y - from.y, out[at].x - from.x);
          arcs = [[away - Math.PI * 0.6, away + Math.PI * 0.6]];
        }
        ring(at, fresh, arcs);
      } else {
        fresh.forEach(function (nb) { besides(nb, at); });
      }
      fresh.forEach(function (nb) { if (out[nb]) queue.push(nb); });
    }
    // Nodes joined to nothing placed: a spiral beyond everything else.
    var loose = s.ids.filter(function (id) { return !out[id]; });
    if (loose.length) {
      var reach = 0;
      s.ids.forEach(function (id) {
        if (out[id]) reach = Math.max(reach, Math.hypot(out[id].x, out[id].y) + out[id].r);
      });
      loose.forEach(function (id, i) {
        var ang = i * 2.39996 + (hash('loose:' + id) % 100) / 100;  // golden angle, nudged by id
        var dist = reach + GAP * 3 + radiusOf(s.nodes[id]) + Math.sqrt(i) * (2 * RADIUS.record + GAP);  // by area
        put(id, Math.cos(ang) * dist, Math.sin(ang) * dist, false);
        // a loose node may have loose neighbours: walk them out from here too
        var q = [id];
        for (var k = 0; k < q.length; k++) {
          s.adj[q[k]].forEach(function (nb) {
            if (!out[nb]) { besides(nb, q[k]); q.push(nb); }
          });
        }
      });
    }

    relax(s.ids, out, pinned, target, [out[s.focus].x, out[s.focus].y]);
    s.ids.forEach(function (id) {  // a pinned place is given back exactly as it came (a drag is fractional)
      if (!pinned[id]) { out[id].x = round(out[id].x); out[id].y = round(out[id].y); }
    });
    return out;
  }

  // ---------------------------------------------------------------------------------------------- relaxing

  function overlap(a, b) {
    var dx = b.x - a.x, dy = b.y - a.y, need = a.r + b.r + GAP;
    var d = Math.hypot(dx, dy);
    return d < need ? { dx: dx, dy: dy, d: d, push: need - d } : null;
  }

  function relax(ids, out, pinned, target, centre) {
    var free = ids.filter(function (id) { return !pinned[id]; });
    if (!free.length) return;
    var maxR = 0;
    ids.forEach(function (id) { maxR = Math.max(maxR, out[id].r); });
    var cell = 2 * maxR + GAP;

    function keyOf(e, dx, dy) { return (Math.floor(e.x / cell) + dx) + ',' + (Math.floor(e.y / cell) + dy); }
    function grid() {
      var g = dict();
      ids.forEach(function (id) {
        var key = keyOf(out[id], 0, 0);
        (g[key] = g[key] || []).push(id);
      });
      return g;
    }
    function near(g, e) {       // the 3×3 cells around e: an overlap needs centres under a cell apart
      var list = [];
      for (var dx = -1; dx <= 1; dx++) {
        for (var dy = -1; dy <= 1; dy++) {
          var b = g[keyOf(e, dx, dy)];
          if (b) list.push.apply(list, b);
        }
      }
      return list;
    }
    function separate(id, other) {  // move the free one(s) apart; the direction from the ids when they coincide
      var a = out[id], b = out[other], o = overlap(a, b);
      if (!o) return false;
      var ux, uy;
      if (o.d > 1e-6) { ux = o.dx / o.d; uy = o.dy / o.d; }
      else {
        var ang = (hash('apart:' + (id < other ? id + '|' + other : other + '|' + id)) % 6283) / 1000;
        ux = Math.cos(ang); uy = Math.sin(ang);
      }
      var aFree = !pinned[id], bFree = !pinned[other];
      if (!aFree && !bFree) return false;
      // push half a unit past touching: separating exactly to the edge leaves pairs a hair inside each other
      // after the next push, and the sweep below would then move a shape far for a sliver of overlap
      var push = (o.push + SLACK) * (aFree && bFree ? 0.5 : 1);
      if (aFree) { a.x -= ux * push; a.y -= uy * push; }
      if (bFree) { b.x += ux * push; b.y += uy * push; }
      return true;
    }

    // Collision with a light pull back toward each node's seeded place, so the arrangement keeps its shape …
    for (var round_ = 0; round_ < RELAX_ROUNDS + CLEAR_ROUNDS; round_++) {
      var pull = round_ < RELAX_ROUNDS ? 0.04 * (1 - round_ / RELAX_ROUNDS) : 0;
      if (pull) {
        free.forEach(function (id) {
          var e = out[id], t = target[id];
          e.x += (t[0] - e.x) * pull; e.y += (t[1] - e.y) * pull;
        });
      }
      var g = grid(), moved = false;
      for (var i = 0; i < ids.length; i++) {
        var id = ids[i], cand = near(g, out[id]);
        for (var j = 0; j < cand.length; j++) {
          if (cand[j] > id && separate(id, cand[j])) moved = true;
        }
      }
      if (!moved && !pull) break;
    }

    // … and the last word: a free shape still touching another takes the nearest clear spot to where it was meant
    // to be, searched on a golden-angle spiral out from its seeded place, so it stays by what it belongs to. Each
    // one checks against every shape where it is now, so a later one never lands on an earlier one. If the
    // spiral finds nothing, it walks straight out from the centre, which always gets clear.
    var sweep = grid();
    function clearAt(e, id) {
      var cand = near(sweep, e);
      for (var k = 0; k < cand.length; k++) {
        if (cand[k] !== id && overlap(e, out[cand[k]])) return false;
      }
      return true;
    }
    function move(id, fn) {     // keep the sweep's grid true while a shape moves
      var e = out[id], key = keyOf(e, 0, 0), b = sweep[key];
      b.splice(b.indexOf(id), 1);
      fn(e, id);
      key = keyOf(e, 0, 0);
      (sweep[key] = sweep[key] || []).push(id);
    }
    free.forEach(function (id) {
      if (clearAt(out[id], id)) return;
      move(id, findSpot);
    });
    function findSpot(e, id) {
      var t = target[id], spin = (hash('spot:' + id) % 6283) / 1000, step = (e.r + GAP) / 2;
      for (var i = 1; i <= 3000; i++) {
        var rr = step * Math.sqrt(i), ang = spin + i * 2.39996;
        e.x = t[0] + Math.cos(ang) * rr; e.y = t[1] + Math.sin(ang) * rr;
        if (clearAt(e, id)) return;
      }
      var dx = e.x - centre[0], dy = e.y - centre[1], d = Math.hypot(dx, dy);
      if (d < 1e-6) { dx = Math.cos(spin); dy = Math.sin(spin); d = 1; }
      dx /= d; dy /= d;
      do { e.x += dx * (GAP + 4); e.y += dy * (GAP + 4); } while (!clearAt(e, id));
    }
  }

  // ---------------------------------------------------------------------------------------------- helpers for renderers

  function bounds(positions) {
    var b = null;
    Object.keys(positions).forEach(function (id) {
      var e = positions[id];
      if (!b) b = { minX: e.x - e.r, minY: e.y - e.r, maxX: e.x + e.r, maxY: e.y + e.r };
      else {
        b.minX = Math.min(b.minX, e.x - e.r); b.minY = Math.min(b.minY, e.y - e.r);
        b.maxX = Math.max(b.maxX, e.x + e.r); b.maxY = Math.max(b.maxY, e.y + e.r);
      }
    });
    return b || { minX: 0, minY: 0, maxX: 0, maxY: 0 };
  }

  var api = { layout: layout, outline: outline, bounds: bounds, hash: hash, shapeOf: shapeOf, radiusOf: radiusOf,
              GAP: GAP, Z_STEP: Z_STEP };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.mnemStudioLayout = api;
})(typeof window !== 'undefined' ? window : this);
