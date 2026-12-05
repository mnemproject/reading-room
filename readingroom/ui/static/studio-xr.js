// Studio in WebGL / WebXR: the open chain as a walkable place, on a desktop or in a Meta Quest.
// Loaded by studio_spaces.html once a chain is open; it reads window.STUDIO (read only) and the room's
// GET routes. Nothing here stages, signs or writes. Text from data is only ever drawn into canvases.
import * as THREE from '/static/vendor/three/three.module.js';

const ST = window.STUDIO;

// ---------------------------------------------------------------- palette + constants
const C = {
  night: 0x0f1a22, night2: 0x16252f, line: 0x2a3d49, parch: 0xece3d0, dim: 0x9fb0b7,
  brass: 0xd1a648, laterite: 0xc0603f, roof: 0xd06a46, teak: 0x7a4a2a, cream: 0xe6dcc6,
  plate: 0x18303c, sealed: 0x3d2f25, fog: 0x9fb0b7,
};
const CSS = { night: '#0f1a22', night2: '#16252f', line: '#2a3d49', parch: '#ece3d0', dim: '#9fb0b7',
  brass: '#d1a648', laterite: '#c0603f', teak: '#7a4a2a' };
const MONO = 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace';
const CELL = 3, PAD = 0.6, PLATE_H = 0.12, EYE = 1.6;
const MAX_FILES = 24, NEAR_BOOK = 2.5, DOOR_R = 1.0;
const KRE = /\/blake3\/[0-9a-f]{2}\/[0-9a-f]{2}\/([0-9a-f]{64})\.[a-z0-9]+$/i;
const reduceMotion = () => { try { return matchMedia('(prefers-reduced-motion: reduce)').matches; } catch (e) { return false; } };
const str = v => (v == null ? '' : String(v));
const h8 = k => (ST && ST.h8 ? ST.h8(k) : str(k).slice(0, 8));
const enc = s => encodeURIComponent(str(s));
const baseName = p => { const s = str(p).split('/').filter(Boolean); return s.length ? s[s.length - 1] : '/'; };
const shortDate = iso => { const t = iso ? Date.parse(iso) : NaN; return Number.isFinite(t) ? new Date(t).toISOString().slice(0, 10) : ''; };
const fsize = n => (n == null || n === '' ? '' : (ST && ST.fsize ? ST.fsize(Number(n)) : String(n)));
const kuriOfYpath = p => { const m = str(p).match(KRE); return m ? 'blake3://' + m[1].toLowerCase() : ''; };
const okKuri = k => /^blake3:\/\/[0-9a-f]{64}$/i.test(str(k));

if (ST && !ST.exportMode) addButtons();

// ---------------------------------------------------------------- state
let layer = null, renderer = null, scene = null, camera = null, rig = null, clock = null;
let world = null;            // the per-chain group, rebuilt on travel
let builtFor = null, dirty = true, layerOpen = false, travelling = false, builtAt = 0;
const pickSet = new Set();   // meshes the pointer can hit (each has userData.act or userData.ui)
let pickList = [], pickDirty = true;
const bookItems = [];        // {book, project, group, pos:Vector3}
const doorItems = [];        // {sp, pos:Vector3}
let selected = null;         // the act last selected
let hovered = null;          // the act currently pointed at
let marker = null, tablet = null, feedPanel = null, recordPanel = null;
let tabletScroll = 0, tabletNote = '';
const trees = new Map();     // book uuid -> tree
const feedCache = new Map(); // chain name -> {state:'pending'|'ok'|'error', rows, error}
const keys = new Set();
let yaw = 0, pitch = 0;
const mouse = { x: 0, y: 0, inside: false, down: false, sx: 0, sy: 0, moved: 0 };
const controllers = [], grips = [];
let rayLine = null, snapLatch = false, lastThrottle = 0;
const raycaster = new THREE.Raycaster();
const groundPlane = new THREE.Plane(new THREE.Vector3(0, 1, 0), 0);
const V = () => new THREE.Vector3();

// shared geometries + materials (never disposed)
const SH = {};
function shared() {
  if (SH.box) return SH;
  const mark = o => { o.userData.shared = true; return o; };
  SH.box = mark(new THREE.BoxGeometry(1, 1, 1));
  SH.sphere = mark(new THREE.SphereGeometry(1, 24, 16));
  SH.cone = mark(new THREE.ConeGeometry(0.05, 0.12, 12));
  const std = (color, extra) => mark(new THREE.MeshStandardMaterial(Object.assign({ color, roughness: 0.85, metalness: 0.05 }, extra || {})));
  SH.wall = std(C.cream); SH.roof = std(C.roof); SH.roof2 = std(C.laterite); SH.cap = std(C.brass, { metalness: 0.4, roughness: 0.5 });
  SH.teak = std(C.teak); SH.band = std(C.brass, { metalness: 0.4, roughness: 0.5 }); SH.ledger = std(C.parch);
  SH.deed = std(C.brass, { metalness: 0.35, roughness: 0.45 }); SH.reqbk = std(C.laterite); SH.sealed = std(C.sealed);
  SH.plate = std(C.plate); SH.edge = std(C.brass, { metalness: 0.3 }); SH.yard = std(C.night2);
  SH.lot = std(0x1d3946);
  SH.folder = std(C.brass, { emissive: 0x3a2a08 }); SH.file = std(C.parch, { emissive: 0x222018 }); SH.more = std(C.dim, { transparent: true, opacity: 0.6 });
  SH.doorFog = mark(new THREE.MeshBasicMaterial({ color: C.fog, transparent: true, opacity: 0.22, depthWrite: false }));
  SH.doorCore = mark(new THREE.MeshBasicMaterial({ color: C.brass, transparent: true, opacity: 0.55, depthWrite: false, blending: THREE.AdditiveBlending }));
  SH.doorCoreShut = mark(new THREE.MeshBasicMaterial({ color: C.dim, transparent: true, opacity: 0.35, depthWrite: false, blending: THREE.AdditiveBlending }));
  SH.marker = mark(new THREE.MeshBasicMaterial({ color: C.brass }));
  SH.treeLine = mark(new THREE.LineBasicMaterial({ color: C.brass, transparent: true, opacity: 0.5 }));
  return SH;
}

// ---------------------------------------------------------------- toolbar buttons
async function addButtons() {
  const bar = document.querySelector('.controls');
  if (!bar) return;
  const walk = document.createElement('button');
  walk.type = 'button'; walk.textContent = 'walk in 3D'; walk.title = 'Walk through the open chain in 3D';
  walk.addEventListener('click', () => openLayer());
  bar.appendChild(walk);
  let vr = false;
  try { vr = !!(navigator.xr && await navigator.xr.isSessionSupported('immersive-vr')); } catch (e) { vr = false; }
  if (!vr) return;
  const b = document.createElement('button');
  b.type = 'button'; b.textContent = 'enter VR'; b.title = 'Walk through the open chain in a headset';
  b.addEventListener('click', () => enterVR());
  bar.appendChild(b);
}

// ---------------------------------------------------------------- layer + renderer
function ensureLayer() {
  if (layer) return;
  layer = document.createElement('div');
  layer.setAttribute('role', 'dialog'); layer.setAttribute('aria-label', 'Studio in 3D');
  layer.style.cssText = 'position:fixed;inset:0;z-index:1000;background:#0f1a22;display:none;overflow:hidden';
  renderer = new THREE.WebGLRenderer({ antialias: true });
  renderer.setPixelRatio(Math.min(2, window.devicePixelRatio || 1));
  renderer.setSize(window.innerWidth, window.innerHeight);
  renderer.xr.enabled = true;
  renderer.domElement.style.cssText = 'display:block;width:100%;height:100%;touch-action:none;cursor:grab';
  layer.appendChild(renderer.domElement);
  const back = document.createElement('button');
  back.type = 'button'; back.textContent = '← back to Studio';
  back.style.cssText = 'position:absolute;left:18px;top:16px;background:rgba(22,37,47,.88);color:#ece3d0;border:1px solid #2a3d49;border-radius:999px;padding:7px 13px;font:500 12px/1 ' + MONO + ';cursor:pointer';
  back.addEventListener('click', () => closeLayer());
  layer.appendChild(back);
  const help = document.createElement('div');
  help.textContent = 'drag to look · WASD / arrows to walk (Q/E turn, shift runs) · click to select · tablet lower left · Esc back';
  help.style.cssText = 'position:absolute;left:50%;bottom:14px;transform:translateX(-50%);color:#9fb0b7;font:500 12px/1.3 ' + MONO + ';pointer-events:none;white-space:nowrap;max-width:calc(100% - 32px);overflow:hidden;text-overflow:ellipsis';
  layer.appendChild(help);
  document.body.appendChild(layer);

  scene = new THREE.Scene();
  scene.background = new THREE.Color(C.night);
  scene.fog = new THREE.Fog(C.night, 10, 45);
  camera = new THREE.PerspectiveCamera(70, window.innerWidth / window.innerHeight, 0.05, 200);
  rig = new THREE.Group();
  rig.add(camera);
  scene.add(rig);
  camera.position.set(0, EYE, 0);
  clock = new THREE.Clock();

  scene.add(new THREE.HemisphereLight(0xdfe6e8, 0x0f1a22, 0.85));
  const sun = new THREE.DirectionalLight(0xfff0d0, 0.85);
  sun.position.set(6, 12, 5);
  scene.add(sun);
  const grid = new THREE.GridHelper(120, 120, C.line, C.line);
  grid.material.transparent = true; grid.material.opacity = 0.55;
  scene.add(grid);

  shared();
  marker = new THREE.Mesh(SH.cone, SH.marker);
  marker.rotation.x = Math.PI; marker.visible = false;
  scene.add(marker);

  tablet = makeUI(0.30, 0.22, 1024, 768);
  tablet.mesh.renderOrder = 10;
  tablet.onAct = tabletAct;
  addPick(tablet.mesh);

  setupControllers();
  setupDesktopInput();
  renderer.xr.addEventListener('sessionend', onSessionEnd);
  window.addEventListener('resize', onResize);
  window.addEventListener('studio:open', () => { dirty = true; if (layerOpen) rebuild(true); });
  window.addEventListener('studio:dated', () => { if (layerOpen) { refreshBookLabels(); drawTablet(); } });
}

function openLayer() {
  if (!ST || ST.exportMode || !ST.open) return;
  ensureLayer();
  layer.style.display = 'block';
  layerOpen = true;
  onResize();
  if (dirty || !builtFor || builtFor !== ST.open.name) rebuild(true);
  placeTablet();
  drawTablet();
  clock.getDelta();
  renderer.setAnimationLoop(tick);
}

function closeLayer() {
  if (!layer) return;
  const s = renderer.xr.getSession && renderer.xr.getSession();
  if (s) { s.end().catch(() => {}); }
  closeRecord();
  layer.style.display = 'none';
  layerOpen = false;
  keys.clear();
  renderer.setAnimationLoop(null);
}

function onResize() {
  if (!renderer || renderer.xr.isPresenting) return;
  renderer.setSize(window.innerWidth, window.innerHeight);
  camera.aspect = window.innerWidth / Math.max(1, window.innerHeight);
  camera.updateProjectionMatrix();
  placeTablet();
}

// ---------------------------------------------------------------- disposal helpers
function addPick(m) { pickSet.add(m); pickDirty = true; }
function dropPicks(obj) { obj.traverse(o => { if (pickSet.delete(o)) pickDirty = true; }); }
function picks() { if (pickDirty) { pickList = Array.from(pickSet); pickDirty = false; } return pickList; }
function disposeObject(obj) {
  if (!obj) return;
  dropPicks(obj);
  if (obj.parent) obj.parent.remove(obj);
  obj.traverse(o => {
    if (o.geometry && !o.isSprite && !o.geometry.userData.shared) o.geometry.dispose();
    const mats = Array.isArray(o.material) ? o.material : (o.material ? [o.material] : []);
    mats.forEach(m => {
      if (m.userData && m.userData.shared) return;
      if (m.map && !(m.map.userData && m.map.userData.shared)) m.map.dispose();
      m.dispose();
    });
  });
}

// ---------------------------------------------------------------- canvas text + labels
function roundRect(c, x, y, w, h, r) {
  c.beginPath(); c.moveTo(x + r, y); c.lineTo(x + w - r, y); c.quadraticCurveTo(x + w, y, x + w, y + r);
  c.lineTo(x + w, y + h - r); c.quadraticCurveTo(x + w, y + h, x + w - r, y + h); c.lineTo(x + r, y + h);
  c.quadraticCurveTo(x, y + h, x, y + h - r); c.lineTo(x, y + r); c.quadraticCurveTo(x, y, x + r, y); c.closePath();
}
function fitText(c, text, maxW) {
  text = str(text).replace(/\s+/g, ' ');
  if (maxW <= 0) return '';
  if (c.measureText(text).width <= maxW) return text;
  let lo = 0, hi = text.length;
  while (lo < hi) { const mid = (lo + hi + 1) >> 1; if (c.measureText(text.slice(0, mid) + '…').width <= maxW) lo = mid; else hi = mid - 1; }
  return text.slice(0, lo) + '…';
}
function wrapText(c, text, maxW, maxLines) {
  const words = str(text).replace(/\s+/g, ' ').trim().split(' '); const lines = []; let cur = '';
  for (const w of words) {
    const t = cur ? cur + ' ' + w : w;
    if (c.measureText(t).width <= maxW) { cur = t; continue; }
    if (cur) lines.push(cur); cur = w;
    if (lines.length >= maxLines) break;
  }
  if (cur && lines.length < maxLines) lines.push(cur);
  if (lines.length === maxLines) lines[maxLines - 1] = fitText(c, lines[maxLines - 1] + (words.join(' ').length > lines.join(' ').length ? ' …' : ''), maxW);
  return lines.map(l => fitText(c, l, maxW));
}
// a sprite label: lines[0] in parch, the rest in brass; heightM is the sprite's height in metres
function makeLabel(lines, heightM, opts) {
  opts = opts || {};
  const px = opts.px || 30, pad = 12, lh = px * 1.25;
  const cv = document.createElement('canvas'); const c = cv.getContext('2d');
  c.font = `500 ${px}px ${MONO}`;
  const texts = lines.map(l => fitText(c, l, 900));
  const w = Math.ceil(Math.max(...texts.map(t => c.measureText(t).width), 10) + pad * 2);
  const h = Math.ceil(lh * texts.length + pad * 2 - (lh - px));
  cv.width = w; cv.height = h;
  c.font = `500 ${px}px ${MONO}`; c.textBaseline = 'top';
  roundRect(c, 1, 1, w - 2, h - 2, 8); c.fillStyle = opts.bg || 'rgba(15,26,34,0.82)'; c.fill();
  c.lineWidth = 2; c.strokeStyle = opts.border || 'rgba(209,166,72,0.45)'; c.stroke();
  texts.forEach((t, i) => { c.fillStyle = i === 0 ? (opts.color || CSS.parch) : CSS.brass; c.fillText(t, pad, pad + i * lh); });
  const tex = new THREE.CanvasTexture(cv); tex.minFilter = THREE.LinearFilter; tex.generateMipmaps = false;
  const mat = new THREE.SpriteMaterial({ map: tex, transparent: true, depthWrite: false, fog: true });
  const sp = new THREE.Sprite(mat);
  sp.scale.set(heightM * w / h, heightM, 1);
  sp.renderOrder = 2;
  return sp;
}
// a clickable canvas plane: buttons are rectangles in canvas pixels kept while drawing
function makeUI(wM, hM, wPx, hPx) {
  const canvas = document.createElement('canvas'); canvas.width = wPx; canvas.height = hPx;
  const ctx = canvas.getContext('2d');
  const tex = new THREE.CanvasTexture(canvas); tex.minFilter = THREE.LinearFilter; tex.generateMipmaps = false;
  const mat = new THREE.MeshBasicMaterial({ map: tex, transparent: true, fog: false, side: THREE.DoubleSide, depthTest: true });
  const mesh = new THREE.Mesh(new THREE.PlaneGeometry(wM, hM), mat);
  const ui = { mesh, canvas, ctx, tex, w: wPx, h: hPx, buttons: [], onAct: null, onBody: null };
  mesh.userData.ui = ui;
  return ui;
}
function uiButton(ui, x, y, w, h, act) { ui.buttons.push({ x, y, w, h, act }); }
function uiHit(ui, uv) {
  if (!uv) return;
  const px = uv.x * ui.w, py = (1 - uv.y) * ui.h;
  for (let i = ui.buttons.length - 1; i >= 0; i--) {
    const b = ui.buttons[i];
    if (px >= b.x && px <= b.x + b.w && py >= b.y && py <= b.y + b.h) { if (ui.onAct) ui.onAct(b.act); return; }
  }
  if (ui.onBody) ui.onBody();
}
function pill(c, ui, x, y, text, act, opts) {
  opts = opts || {};
  c.font = `500 ${opts.px || 22}px ${MONO}`;
  const w = Math.ceil(c.measureText(text).width) + 28, h = opts.h || 38;
  roundRect(c, x, y, w, h, h / 2);
  c.fillStyle = opts.on ? CSS.brass : 'rgba(22,37,47,0.95)'; c.fill();
  c.lineWidth = 2; c.strokeStyle = opts.on ? CSS.brass : CSS.line; c.stroke();
  c.fillStyle = opts.on ? CSS.night : (opts.dim ? CSS.dim : CSS.parch);
  c.textBaseline = 'middle'; c.fillText(text, x + 14, y + h / 2 + 1); c.textBaseline = 'top';
  if (act) uiButton(ui, x, y, w, h, act);
  return w;
}

// ---------------------------------------------------------------- scene build (the open chain)
function rebuild(resetPlayer) {
  const sp = ST.open;
  if (!sp || !scene) return;
  closeRecord();
  trees.forEach(t => disposeObject(t.group)); trees.clear();
  if (feedPanel) { disposeObject(feedPanel.mesh); feedPanel = null; }
  if (world) disposeObject(world);
  bookItems.length = 0; doorItems.length = 0; selected = null; hovered = null; marker.visible = false;
  world = new THREE.Group();
  scene.add(world);

  const projects = Array.isArray(sp.projects) ? sp.projects : [];
  const yard = Array.isArray(sp.yard) ? sp.yard : [];
  const lots = projects.length + (yard.length ? 1 : 0);
  const cols = Math.max(2, Math.ceil(Math.sqrt(Math.max(lots, 1))));
  const rows = Math.max(1, Math.ceil(Math.max(lots, 1) / cols));
  const w = cols * CELL + PAD * 2, d = rows * CELL + PAD * 2;

  // the plate: dark teal on a brass rim
  const edge = new THREE.Mesh(SH.box, SH.edge);
  edge.scale.set(w + 0.1, PLATE_H - 0.02, d + 0.1); edge.position.y = (PLATE_H - 0.02) / 2;
  const plate = new THREE.Mesh(SH.box, sp.seated === false ? SH.yard : SH.plate);
  plate.scale.set(w, PLATE_H, d); plate.position.y = PLATE_H / 2 + 0.005;
  world.add(edge, plate);

  const lotList = projects.map(p => ({ p })).concat(yard.length ? [{ yard }] : []);
  lotList.forEach((L, i) => {
    const c = i % cols, r = Math.floor(i / cols);
    const cx = -w / 2 + PAD + c * CELL + CELL / 2, cz = -d / 2 + PAD + r * CELL + CELL / 2;
    const lot = new THREE.Mesh(SH.box, L.yard ? SH.yard : SH.lot);
    lot.scale.set(CELL - 0.3, 0.01, CELL - 0.3); lot.position.set(cx, PLATE_H + 0.01, cz);
    world.add(lot);
    if (L.p) {
      const p = L.p, roles = Array.isArray(p.roles) ? p.roles : [];
      const top = addHouse(cx, cz - 0.45, roles.includes('owner'), p);
      const lab = makeLabel([str(p.id) + (roles.length ? ' · ' + roles[0] : '') + (p.parann ? ' · parann' : ''), str(p.uuid).slice(0, 8)], 0.2);
      lab.position.set(cx, top + 0.3, cz - 0.45); world.add(lab);
      addBooks(Array.isArray(p.books) ? p.books : [], cx, cz + 0.75, p);
    } else {
      const lab = makeLabel(['the yard · unhoused'], 0.16);
      lab.position.set(cx, 0.75, cz - 0.9); world.add(lab);
      addBooks(L.yard, cx, cz - 0.3, null);
    }
  });

  const host = makeLabel([str(sp.host || sp.name), sp.seated === false ? 'in fog · ' + str(sp.why) : str(sp.name) + ' · ' + projects.length + ' projects'], 0.4, { px: 40 });
  host.position.set(0, 0.6, d / 2 + 0.6); world.add(host);

  // doors: every other chain, a glowing fog sphere in a ring beyond the plate edge
  const others = (Array.isArray(ST.spaces) ? ST.spaces : []).filter(o => o && o.name !== sp.name);
  const R = Math.max(w, d) / 2 + 6;
  others.forEach((o, i) => {
    const ang = -Math.PI / 2 + (i + 0.5) * 2 * Math.PI / Math.max(others.length, 1);
    const pos = new THREE.Vector3(Math.cos(ang) * R, 1.4, Math.sin(ang) * R);
    const fog = new THREE.Mesh(SH.sphere, SH.doorFog); fog.scale.setScalar(DOOR_R); fog.position.copy(pos);
    const core = new THREE.Mesh(SH.sphere, o.seated ? SH.doorCore : SH.doorCoreShut); core.scale.setScalar(0.35); core.position.copy(pos);
    const act = { type: 'door', sp: o, name: str(o.name), pos };
    fog.userData.act = act; core.userData.act = act;
    world.add(fog, core); addPick(fog);
    const lab = makeLabel([str(o.host || o.name), o.seated ? 'door · go there' : 'in fog · ' + str(o.why || 'not seated')], 0.3, { px: 34 });
    lab.position.set(pos.x, 2.75, pos.z); world.add(lab);
    doorItems.push({ sp: o, pos });
  });

  builtFor = sp.name; dirty = false; builtAt = performance.now();
  if (resetPlayer) placePlayer(0, d / 2 + 3, 0);
  drawTablet();
}

function addHouse(x, z, big, p) {
  const W = big ? 1.2 : 1.0, H = big ? 0.8 : 0.7, y0 = PLATE_H;
  const act = { type: 'project', project: p, pos: new THREE.Vector3(x, y0 + H, z) };
  const parts = [
    [SH.wall, W, H, W, y0 + H / 2],
    [SH.roof, W + 0.3, 0.16, W + 0.3, y0 + H + 0.08],
    [SH.roof2, W - 0.1, 0.18, W - 0.1, y0 + H + 0.25],
    [SH.roof, W * 0.55, 0.16, W * 0.55, y0 + H + 0.42],
    [SH.cap, 0.16, 0.14, 0.16, y0 + H + 0.57],
  ];
  parts.forEach(([m, sx, sy, sz, y]) => {
    const mesh = new THREE.Mesh(SH.box, m); mesh.scale.set(sx, sy, sz); mesh.position.set(x, y, z);
    mesh.userData.act = act; world.add(mesh); addPick(mesh);
  });
  return y0 + H + 0.64;
}

function bookLabelText(b) {
  const lines = ['ch' + str(b.ch) + ' · ' + str(b.uuid).slice(0, 8)];
  if (b.state === 'none' || b.state === 'error') lines.push('not anchored');
  return lines;
}
function addBooks(books, cx, cz, project) {
  const per = 6, gap = 0.42;
  books.forEach((b, i) => {
    if (!b) return;
    const row = Math.floor(i / per), inRow = Math.min(per, books.length - row * per), k = i % per;
    const x = cx + (k - (inRow - 1) / 2) * gap, z = cz + row * 0.45;
    const g = new THREE.Group(); g.position.set(x, PLATE_H, z);
    const act = { type: 'book', book: b, project, pos: new THREE.Vector3(x, PLATE_H + 0.25, z) };
    const add = (mat, sx, sy, sz, y, px) => {
      const m = new THREE.Mesh(SH.box, mat); m.scale.set(sx, sy, sz); m.position.set(px || 0, y, 0);
      m.userData.act = act; g.add(m); addPick(m); return m;
    };
    let top = 0.22;
    if (b.k === 'code') { add(SH.ledger, 0.32, 0.07, 0.24, 0.035); add(SH.ledger, 0.29, 0.06, 0.21, 0.1); top = 0.13; }
    else if (b.k === 'principal') { add(SH.deed, 0.32, 0.08, 0.24, 0.04); top = 0.08; }
    else if (b.k === 'request') { add(SH.reqbk, 0.28, 0.16, 0.2, 0.08); top = 0.16; }
    else if (b.k === 'data') { add(SH.teak, 0.3, 0.22, 0.22, 0.11); add(SH.band, 0.03, 0.225, 0.225, 0.11, -0.09); add(SH.band, 0.03, 0.225, 0.225, 0.11, 0.09); }
    else { add(SH.sealed, 0.3, 0.22, 0.22, 0.11); add(SH.band, 0.31, 0.03, 0.225, 0.2); }
    const lab = makeLabel(bookLabelText(b), 0.09);
    lab.position.set(0, top + 0.12, 0); g.add(lab);
    act.pos.y = PLATE_H + top;
    world.add(g);
    bookItems.push({ book: b, project, group: g, label: lab, top, pos: new THREE.Vector3(x, PLATE_H + top, z), act });
  });
}
function refreshBookLabels() {
  bookItems.forEach(it => {
    const lab = makeLabel(bookLabelText(it.book), 0.09);
    lab.position.copy(it.label.position);
    disposeObject(it.label); it.group.add(lab); it.label = lab;
  });
}

// ---------------------------------------------------------------- locomotion
function placePlayer(x, z, yawRad) {
  yaw = yawRad || 0; pitch = 0;
  rig.position.set(x, 0, z);
  rig.rotation.set(0, renderer && renderer.xr.isPresenting ? rig.rotation.y : yaw, 0);
  if (!(renderer && renderer.xr.isPresenting)) { camera.position.set(0, EYE, 0); camera.rotation.set(0, 0, 0); }
  rig.updateMatrixWorld(true);
}
function headWorld(out) { rig.updateMatrixWorld(true); return rig.localToWorld((out || V()).copy(camera.position)); }
function headForward(out) {   // yaw-only forward in world space
  const f = (out || V()).set(0, 0, -1).applyQuaternion(camera.quaternion).applyAxisAngle(new THREE.Vector3(0, 1, 0), rig.rotation.y);
  f.y = 0; if (f.lengthSq() < 1e-6) f.set(0, 0, -1); return f.normalize();
}
function walk(dx, dz) {   // dx = strafe right, dz = forward, both in metres, relative to head yaw
  const f = headForward(), r = V().set(-f.z, 0, f.x);
  rig.position.addScaledVector(f, dz).addScaledVector(r, dx);
}
function turnAboutHead(a) {
  const h1 = headWorld();
  rig.rotation.y += a; rig.updateMatrixWorld(true);
  const h2 = headWorld();
  rig.position.add(h1.sub(h2));
}
function teleportTo(p) {
  const h = headWorld();
  rig.position.x += p.x - h.x; rig.position.z += p.z - h.z;
}
function desktopMove(dt) {
  const run = keys.has('shift') ? 4.5 : 2.2;
  let fw = 0, st = 0, tn = 0;
  if (keys.has('w') || keys.has('arrowup')) fw += 1;
  if (keys.has('s') || keys.has('arrowdown')) fw -= 1;
  if (keys.has('d') || keys.has('arrowright')) st += 1;
  if (keys.has('a') || keys.has('arrowleft')) st -= 1;
  if (keys.has('q')) tn += 1;
  if (keys.has('e')) tn -= 1;
  if (tn) { yaw += tn * 1.6 * dt; rig.rotation.y = yaw; }
  if (fw || st) { const n = Math.hypot(fw, st); walk(st / n * run * dt, fw / n * run * dt); }
}
function xrMove(dt) {
  const s = renderer.xr.getSession(); if (!s) return;
  for (const src of s.inputSources) {
    const gp = src.gamepad; if (!gp || !gp.axes) continue;
    const ax = gp.axes.length >= 4 ? gp.axes[2] : (gp.axes[0] || 0);
    const ay = gp.axes.length >= 4 ? gp.axes[3] : (gp.axes[1] || 0);
    if (src.handedness === 'left') {
      const dz = Math.abs(ay) > 0.15 ? -ay : 0, dx = Math.abs(ax) > 0.15 ? ax : 0;
      if (dx || dz) walk(dx * 1.8 * dt, dz * 1.8 * dt);
    } else if (src.handedness === 'right') {
      if (!snapLatch && Math.abs(ax) > 0.6) { turnAboutHead(ax > 0 ? -Math.PI / 6 : Math.PI / 6); snapLatch = true; }
      else if (snapLatch && Math.abs(ax) < 0.3) snapLatch = false;
    }
  }
}
function checkDoors() {
  if (travelling || performance.now() - builtAt < 2500) return;
  const h = headWorld();
  for (const d of doorItems) {
    if (Math.hypot(h.x - d.pos.x, h.z - d.pos.z) < DOOR_R) { travelTo(d.sp.name); return; }
  }
}
async function travelTo(name) {
  if (travelling || !name || !ST.travel) return;
  travelling = true; tabletNote = 'travelling to ' + name + '…'; drawTablet();
  try { await ST.travel(name); tabletNote = ''; }
  catch (e) { tabletNote = 'travel failed: ' + str(e && e.message); }
  finally { travelling = false; builtAt = performance.now(); if (dirty && layerOpen) rebuild(true); drawTablet(); }
}

// ---------------------------------------------------------------- pointing
function actOf(obj) { while (obj) { if (obj.userData.act) return obj.userData.act; if (obj.userData.ui) return { type: 'ui', ui: obj.userData.ui }; obj = obj.parent; } return null; }
function castFrom(origin, dir) {
  raycaster.set(origin, dir); raycaster.far = 60;
  const hits = raycaster.intersectObjects(picks(), false).filter(h => h.object.visible !== false && visibleChain(h.object));
  const hit = hits[0] || null;
  const g = V(); const onGround = raycaster.ray.intersectPlane(groundPlane, g);
  if (hit && (!onGround || hit.distance <= raycaster.ray.origin.distanceTo(g) + 0.01)) return { hit, act: actOf(hit.object), point: hit.point, distance: hit.distance };
  if (onGround && raycaster.ray.origin.distanceTo(g) < 30) return { ground: g, point: g, distance: raycaster.ray.origin.distanceTo(g) };
  return null;
}
function visibleChain(o) { while (o) { if (!o.visible) return false; o = o.parent; } return true; }
function castMouse() {
  if (!camera) return null;
  raycaster.setFromCamera(new THREE.Vector2(mouse.x, mouse.y), camera);
  return castFrom(raycaster.ray.origin.clone(), raycaster.ray.direction.clone());
}
function castController(c) {
  c.updateMatrixWorld(true);
  const o = V().setFromMatrixPosition(c.matrixWorld);
  const dir = V().set(0, 0, -1).applyQuaternion(new THREE.Quaternion().setFromRotationMatrix(c.matrixWorld)).normalize();
  return castFrom(o, dir);
}
function activate(res, allowTeleport) {
  if (!res) return;
  if (res.act) {
    if (res.act.type === 'ui') { uiHit(res.act.ui, res.hit && res.hit.uv); return; }
    select(res.act); return;
  }
  if (res.ground && allowTeleport) teleportTo(res.ground);
}

// ---------------------------------------------------------------- selection
function select(act) {
  if (!act) return;
  if (act.type === 'door') { travelTo(act.name); return; }
  if (act.type === 'media') { if (recordPanel) recordPanel.toggleMedia(); return; }
  selected = act;
  if (act.type === 'book') toggleTree(act.book);
  else if (act.type === 'node') onNode(act.node);
  showMarker();
  drawTablet();
}
function showMarker() {
  const p = selected && (selected.node ? selected.node.pos : selected.pos);
  if (!p) { marker.visible = false; return; }
  marker.visible = true; marker.position.set(p.x, p.y + (selected.node ? 0.14 : 0.32), p.z);
}

// ---------------------------------------------------------------- tablet (the sidebar, on the left hand)
function placeTablet() {
  if (!tablet || !camera) return;
  const presenting = renderer.xr.isPresenting;
  const left = grips.find(g => g.userData.hand === 'left');
  const m = tablet.mesh;
  if (presenting && left) {
    left.add(m);
    m.position.set(0.02, 0.07, -0.1); m.rotation.set(-0.95, 0, 0); m.scale.setScalar(1);
    m.material.depthTest = true; m.visible = true;
  } else if (presenting) {
    m.visible = false;   // no left grip yet; it appears when the left controller connects
  } else {
    camera.add(m);
    const dist = 0.5, halfH = Math.tan(THREE.MathUtils.degToRad(camera.fov / 2)) * dist, halfW = halfH * camera.aspect;
    const s = Math.min(1, (halfW * 2 * 0.42) / 0.30, (halfH * 2 * 0.5) / 0.22);
    m.scale.setScalar(s);
    m.position.set(-halfW + 0.15 * s + 0.02, -halfH + 0.11 * s + 0.04, -dist);
    m.rotation.set(0, 0, 0);
    m.material.depthTest = false; m.visible = true;
  }
  m.material.needsUpdate = true;
}
function tabletAct(a) {
  if (!a) return;
  if (a.type === 'travel') travelTo(a.name);
  else if (a.type === 'scroll') { tabletScroll = Math.max(0, tabletScroll + a.d); drawTablet(); }
  else if (a.type === 'book') { const it = bookItems.find(x => x.book === a.book); select(it ? it.act : { type: 'book', book: a.book, project: a.project }); }
  else if (a.type === 'exit') { if (renderer.xr.isPresenting) renderer.xr.getSession().end().catch(() => {}); else closeLayer(); }
  else if (a.type === 'deselect') { selected = null; marker.visible = false; drawTablet(); }
}
function drawTablet() {
  if (!tablet || !ST) return;
  const ui = tablet, c = ui.ctx, W = ui.w, H = ui.h, sp = ST.open;
  ui.buttons = [];
  c.clearRect(0, 0, W, H);
  roundRect(c, 4, 4, W - 8, H - 8, 24); c.fillStyle = 'rgba(15,26,34,0.95)'; c.fill();
  c.lineWidth = 4; c.strokeStyle = CSS.brass; c.stroke();
  c.textBaseline = 'top';
  if (!sp) { c.font = `500 26px ${MONO}`; c.fillStyle = CSS.dim; c.fillText('no chain open', 30, 30); ui.tex.needsUpdate = true; return; }
  // header
  const exitLabel = renderer && renderer.xr.isPresenting ? 'exit VR' : 'back';
  c.font = `500 22px ${MONO}`;
  const ew = c.measureText(exitLabel).width + 28;
  pill(c, ui, W - 24 - ew, 20, exitLabel, { type: 'exit' });
  c.font = `700 32px ${MONO}`; c.fillStyle = CSS.parch;
  c.fillText(fitText(c, str(sp.host || sp.name), W - 80 - ew - 200), 28, 22);
  c.font = `500 18px ${MONO}`; c.fillStyle = CSS.brass; c.fillText('STUDIO · READ ONLY', 28, 60);
  // tabs: every chain
  let x = 28, y = 90, rowsUsed = 1;
  const spaces = Array.isArray(ST.spaces) ? ST.spaces : [];
  for (let i = 0; i < spaces.length; i++) {
    const o = spaces[i]; const label = str(o.name);
    c.font = `500 20px ${MONO}`;
    const w = c.measureText(label).width + 28;
    if (x + w > W - 28) { if (rowsUsed >= 2) { c.fillStyle = CSS.dim; c.fillText('+' + (spaces.length - i), x, y + 8); break; } x = 28; y += 44; rowsUsed++; }
    x += pill(c, ui, x, y, label, o.name === sp.name ? null : { type: 'travel', name: o.name }, { px: 20, h: 36, on: o.name === sp.name, dim: !o.seated }) + 8;
  }
  const top = y + 52;
  const detailH = selected ? 228 : 0;
  const bottom = H - 24 - detailH - (tabletNote ? 30 : 0);
  // list: projects and their books
  const rowsArr = [];
  (sp.projects || []).forEach(p => {
    const roles = Array.isArray(p.roles) ? p.roles : [];
    rowsArr.push({ head: true, text: str(p.id) + (roles.length ? ' · ' + roles.join(', ') : '') + (p.shared ? ' · shared' : '') });
    (p.books || []).forEach(b => rowsArr.push({ book: b, project: p }));
    if (!(p.books || []).length) rowsArr.push({ note: 'no books' });
  });
  if ((sp.yard || []).length) { rowsArr.push({ head: true, text: 'the yard · unhoused' }); sp.yard.forEach(b => rowsArr.push({ book: b, project: null })); }
  if (!rowsArr.length) rowsArr.push({ note: sp.seated === false ? 'in fog · ' + str(sp.why) : 'no projects or books here' });
  const RH = 32, visible = Math.max(1, Math.floor((bottom - top) / RH));
  const maxScroll = Math.max(0, rowsArr.length - visible);
  tabletScroll = Math.min(tabletScroll, maxScroll);
  const listW = maxScroll ? W - 100 : W - 40;
  rowsArr.slice(tabletScroll, tabletScroll + visible).forEach((r, i) => {
    const ry = top + i * RH;
    if (r.head) { c.font = `600 22px ${MONO}`; c.fillStyle = CSS.laterite; c.fillText(fitText(c, '▸ ' + r.text, listW - 28), 28, ry + 4); return; }
    if (r.note) { c.font = `500 20px ${MONO}`; c.fillStyle = CSS.dim; c.fillText(fitText(c, r.note, listW - 60), 56, ry + 5); return; }
    const b = r.book;
    const isSel = selected && selected.book === b && selected.type === 'book';
    if (isSel) { roundRect(c, 40, ry, listW - 40, RH - 2, 6); c.fillStyle = 'rgba(209,166,72,0.22)'; c.fill(); }
    c.font = `500 20px ${MONO}`;
    c.fillStyle = CSS.brass; c.fillText('ch' + str(b.ch), 52, ry + 5);
    c.fillStyle = CSS.dim; c.fillText(str(b.k || '?'), 140, ry + 5);
    const date = b.t ? shortDate(b.t) : (b.state === 'pending' || !b.state ? 'dating…' : 'not anchored');
    c.fillStyle = b.t ? CSS.parch : CSS.dim; c.fillText(date, 270, ry + 5);
    c.fillStyle = CSS.parch; c.fillText(fitText(c, str(b.l || str(b.uuid).slice(0, 8)), listW - 450), 440, ry + 5);
    uiButton(ui, 40, ry, listW - 40, RH - 2, { type: 'book', book: b, project: r.project });
  });
  if (maxScroll) {
    pill(c, ui, W - 80, top, '▲', { type: 'scroll', d: -(visible - 1) }, { px: 22, h: 44, dim: tabletScroll === 0 });
    pill(c, ui, W - 80, bottom - 48, '▼', { type: 'scroll', d: visible - 1 }, { px: 22, h: 44, dim: tabletScroll >= maxScroll });
    c.font = `500 16px ${MONO}`; c.fillStyle = CSS.dim; c.fillText(`${tabletScroll + 1}–${Math.min(rowsArr.length, tabletScroll + visible)}/${rowsArr.length}`, W - 96, (top + bottom) / 2 - 8);
  }
  if (tabletNote) { c.font = `500 20px ${MONO}`; c.fillStyle = CSS.laterite; c.fillText(fitText(c, tabletNote, W - 60), 28, bottom + 4); }
  if (selected) drawDetails(c, ui, H - 24 - detailH, W);
  ui.tex.needsUpdate = true;
}
function detailsOf(a) {
  const sp = ST.open || {};
  if (a.type === 'book') {
    const b = a.book, head = b.head || {};
    return { title: 'ch' + str(b.ch) + ' · ' + str(b.k) + ' book', rows: [
      ['kind', str(b.k) + ' book' + (a.project ? ' in ' + str(a.project.id) : ' (yard)')], ['path', '/'], ['label', str(b.l)],
      ['uuid', str(b.uuid)], ['first', b.t ? shortDate(b.t) + (b.exact ? '' : ' (about)') : (b.state === 'pending' ? 'dating…' : 'not anchored')],
      ['head', head.seq != null ? '#' + head.seq + ' ' + shortDate(head.at) + ' ' + h8(head.kuri) : ''], ['hash', str(head.kuri)]] };
  }
  if (a.type === 'node') {
    const n = a.node;
    return { title: (n.isFolder ? 'folder' : 'file') + ' · ' + n.name, rows: [
      ['kind', n.more ? 'more entries' : n.isFolder ? 'folder' : 'file'], ['path', n.path], ['book', 'ch' + str(n.tree.book.ch) + ' · ' + str(n.tree.book.uuid).slice(0, 8)],
      ['short', h8(n.kuri)], ['hash', str(n.kuri)], ['size', fsize(n.size)], ['ytype', str(n.ytype)]] };
  }
  if (a.type === 'project') {
    const p = a.project;
    return { title: 'project · ' + str(p.id), rows: [['kind', 'project'], ['uuid', str(p.uuid)], ['roles', (p.roles || []).join(', ')],
      ['books', String((p.books || []).length)], ['chain', str(sp.name)]] };
  }
  return { title: a.type, rows: [] };
}
function drawDetails(c, ui, y0, W) {
  const d = detailsOf(selected);
  c.strokeStyle = CSS.line; c.lineWidth = 2; c.beginPath(); c.moveTo(24, y0 - 6); c.lineTo(W - 24, y0 - 6); c.stroke();
  c.font = `600 24px ${MONO}`; c.fillStyle = CSS.brass; c.fillText(fitText(c, d.title, W - 180), 28, y0 + 4);
  pill(c, ui, W - 130, y0, 'clear', { type: 'deselect' }, { px: 18, h: 32 });
  let y = y0 + 40;
  d.rows.filter(r => r[1]).slice(0, 7).forEach(([k, v]) => {
    c.font = `500 17px ${MONO}`; c.fillStyle = CSS.dim; c.fillText(k, 28, y);
    c.fillStyle = CSS.parch; c.fillText(fitText(c, v, W - 150), 120, y);
    y += 26;
  });
}

// ---------------------------------------------------------------- feed panel ("what is happening" near a channel)
function feedFor(name) {
  let f = feedCache.get(name);
  if (f) return f;
  f = { state: 'pending', rows: [], error: '' };
  feedCache.set(name, f);
  ST.getJSON(`/api/archives/${enc(name)}/feed?limit=200`)
    .then(j => { f.rows = Array.isArray(j && j.rows) ? j.rows : []; f.state = 'ok'; })
    .catch(e => { f.state = 'error'; f.error = str(e && e.message) || 'unreadable'; })
    .then(() => { if (feedPanel && feedPanel.chain === name) drawFeed(); });
  return f;
}
function nearestBook() {
  if (hovered) {
    if (hovered.type === 'book') return bookItems.find(it => it.act === hovered) || null;
    if (hovered.type === 'node') return bookItems.find(it => it.book === hovered.node.tree.book) || null;
  }
  const h = headWorld(); let best = null, bd = NEAR_BOOK;
  for (const it of bookItems) { const dd = Math.hypot(h.x - it.pos.x, h.z - it.pos.z); if (dd < bd) { bd = dd; best = it; } }
  return best;
}
function updateFeedPanel() {
  const it = nearestBook();
  if (!it) { if (feedPanel) feedPanel.mesh.visible = false; return; }
  if (!feedPanel) {
    const ui = makeUI(0.9, 0.49, 1024, 560);
    ui.mesh.renderOrder = 3;
    feedPanel = ui; scene.add(ui.mesh);
  }
  feedPanel.mesh.visible = true;
  if (feedPanel.item !== it || feedPanel.chain !== builtFor) {
    feedPanel.item = it; feedPanel.chain = builtFor;
    feedPanel.mesh.position.set(it.pos.x, it.pos.y + 0.62, it.pos.z + 0.05);
    drawFeed();
  }
}
function drawFeed() {
  const ui = feedPanel; if (!ui || !ui.item) return;
  const c = ui.ctx, W = ui.w, H = ui.h, b = ui.item.book, f = feedFor(ui.chain);
  c.clearRect(0, 0, W, H);
  roundRect(c, 3, 3, W - 6, H - 6, 18); c.fillStyle = 'rgba(15,26,34,0.9)'; c.fill(); c.lineWidth = 3; c.strokeStyle = 'rgba(209,166,72,0.6)'; c.stroke();
  c.textBaseline = 'top';
  c.font = `700 30px ${MONO}`; c.fillStyle = CSS.brass; c.fillText(fitText(c, 'ch' + str(b.ch) + ' · ' + str(b.uuid).slice(0, 8) + '  ' + str(b.l), W - 60), 28, 22);
  c.font = `500 20px ${MONO}`; c.fillStyle = CSS.dim; c.fillText('WHAT IS HAPPENING', 28, 66);
  let y = 104;
  if (f.state === 'pending') { c.fillStyle = CSS.parch; c.font = `500 24px ${MONO}`; c.fillText('reading the feed…', 28, y); }
  else if (f.state === 'error') { c.fillStyle = CSS.laterite; c.font = `500 24px ${MONO}`; wrapText(c, 'the feed could not be read: ' + f.error, W - 56, 3).forEach((l, i) => c.fillText(l, 28, y + i * 32)); }
  else {
    const rows = f.rows.filter(r => r && (r.book === b.uuid || (!r.book && Number(r.channel) === Number(b.ch))))
      .sort((p, q) => (Number(q.seq) || 0) - (Number(p.seq) || 0)).slice(0, 5);
    if (!rows.length) {
      c.fillStyle = CSS.dim; c.font = `500 24px ${MONO}`;
      c.fillText('nothing in the latest 200 commits of this chain', 28, y);
      const hd = b.head || {};
      if (hd.seq != null) c.fillText('head #' + hd.seq + ' · ' + shortDate(hd.at) + ' · ' + h8(hd.kuri), 28, y + 36);
    }
    rows.forEach(r => {
      const ch = r.changes || {};
      c.font = `500 22px ${MONO}`;
      c.fillStyle = CSS.brass; c.fillText('#' + str(r.seq), 28, y);
      c.fillStyle = CSS.dim; c.fillText(shortDate(r.committed_at), 130, y);
      const counts = '+' + (Number(ch.added) || 0) + ' ~' + (Number(ch.modified) || 0) + ' −' + (Number(ch.removed) || 0);
      const cw = c.measureText(counts).width;
      c.fillStyle = CSS.parch; c.fillText(fitText(c, str(r.title) || h8(r.kuri), W - 310 - cw - 40), 290, y);
      c.fillStyle = CSS.brass; c.fillText(counts, W - 28 - cw, y);
      y += 40;
      c.font = `500 17px ${MONO}`; c.fillStyle = CSS.dim;
      c.fillText(fitText(c, (Array.isArray(r.paths) ? r.paths.slice(0, 4).join('  ') : ''), W - 160), 130, y - 10);
      y += 28;
    });
  }
  ui.tex.needsUpdate = true;
}

// ---------------------------------------------------------------- folder tree (a book grows its tree in place)
async function listFolder(book, folder) {
  const sp = ST.open;
  const j = await ST.getJSON(`/api/archives/${enc(sp.name)}/books/${enc(book.uuid)}/list?folder=${enc(folder)}`);
  return Array.isArray(j && j.entries) ? j.entries : [];
}
function makeNodeObj(n, pos) {
  const g = new THREE.Group(); g.position.copy(pos);
  const mat = n.more ? SH.more : n.isFolder ? SH.folder : SH.file;
  const s = n.depth === 0 ? 0.14 : n.isFolder ? 0.09 : 0.07;
  const m = new THREE.Mesh(SH.box, mat); m.scale.setScalar(s);
  m.userData.act = n.act; g.add(m); addPick(m);
  const lab = makeLabel(n.more ? [n.name] : [n.name, h8(n.kuri)], n.depth === 0 ? 0.08 : 0.055, { px: 26 });
  lab.position.set(0, s / 2 + 0.06, 0); g.add(lab);
  return g;
}
function newNode(tree, parent, e, pos, depth) {
  const n = { tree, parent, depth, path: str(e.path), kuri: str(e.kuri), name: e.more ? e.name : (depth === 0 ? '/' : baseName(e.path)),
    isFolder: !!e.is_folder, ytype: str(e.ytype), size: e.size, more: !!e.more, open: false, loading: false, children: [], pos: pos.clone(), obj: null, lines: null };
  n.act = { type: 'node', node: n, book: tree.book, pos: n.pos };
  n.obj = makeNodeObj(n, pos);
  tree.group.add(n.obj);
  return n;
}
async function toggleTree(book) {
  const it = bookItems.find(x => x.book === book);
  const t0 = trees.get(book.uuid);
  if (t0) { disposeObject(t0.group); trees.delete(book.uuid); if (selected && selected.type === 'node' && selected.node.tree === t0) selected = null; return; }
  if (!it || !book.uuid) return;
  const tree = { book, group: new THREE.Group(), root: null };
  trees.set(book.uuid, tree); world.add(tree.group);
  const rootPos = new THREE.Vector3(it.pos.x, 1.4, it.pos.z);
  tree.root = newNode(tree, null, { path: '/', kuri: '', is_folder: true }, rootPos, 0);
  await expand(tree.root);
}
async function expand(n) {
  if (n.loading || n.open || !n.isFolder) return;
  if (n.path !== '/' && !(ST.safePath && ST.safePath(n.path))) return;
  n.loading = true;
  let entries;
  try { entries = await listFolder(n.tree.book, n.path); }
  catch (e) { n.loading = false; tabletNote = 'listing ' + n.path + ' failed: ' + str(e && e.message); drawTablet(); return; }
  n.loading = false;
  if (!trees.has(n.tree.book.uuid) || trees.get(n.tree.book.uuid) !== n.tree) return;   // folded or rebuilt meanwhile
  if (n.depth === 0) {
    const self = entries.find(e => e && e.path === '/');
    if (self && self.kuri && !n.kuri) { n.kuri = str(self.kuri); const p = n.obj.position.clone(); disposeObject(n.obj); n.obj = makeNodeObj(n, p); n.tree.group.add(n.obj); }
  }
  const kids = entries.filter(e => e && e.path && e.path !== n.path && e.path !== '/');
  const shown = kids.slice(0, MAX_FILES);
  const list = shown.slice();
  if (kids.length > MAX_FILES) list.push({ more: true, name: '+' + (kids.length - MAX_FILES), path: n.path, kuri: '' });
  if (!list.length) list.push({ more: true, name: 'empty', path: n.path, kuri: '' });
  const r = Math.max(0.32, list.length * 0.14 / (2 * Math.PI)) + n.depth * 0.08;
  const y = n.pos.y + 0.3;
  const verts = [];
  list.forEach((e, i) => {
    const a = (i / list.length) * Math.PI * 2 + n.depth * 0.4;
    const p = new THREE.Vector3(n.pos.x + Math.cos(a) * r, y + (i % 2) * 0.06, n.pos.z + Math.sin(a) * r);
    n.children.push(newNode(n.tree, n, e, p, n.depth + 1));
    verts.push(n.pos.x, n.pos.y, n.pos.z, p.x, p.y, p.z);
  });
  const geo = new THREE.BufferGeometry(); geo.setAttribute('position', new THREE.Float32BufferAttribute(verts, 3));
  n.lines = new THREE.LineSegments(geo, SH.treeLine); n.tree.group.add(n.lines);
  n.open = true;
  drawTablet();
}
function fold(n) {
  n.children.forEach(ch => { fold(ch); disposeObject(ch.obj); });
  n.children = [];
  if (n.lines) { disposeObject(n.lines); n.lines = null; }
  n.open = false;
}
function onNode(n) {
  if (n.more) return;
  if (n.isFolder) { if (n.open) fold(n); else expand(n); return; }
  openRecord(n);
}

// ---------------------------------------------------------------- record panel (a yObj, in the world)
function closeRecord() {
  if (!recordPanel) return;
  const r = recordPanel; recordPanel = null; r.dead = true;
  if (r.video) { try { r.video.pause(); r.video.removeAttribute('src'); r.video.load(); } catch (e) {} }
  if (r.audio) { try { r.audio.pause(); r.audio.removeAttribute('src'); r.audio.load(); } catch (e) {} }
  disposeObject(r.group);
}
function mediaUrl(r, kuri, name, mime) {
  return `/media/${enc(r.chain)}/${enc(r.book.uuid)}?kuri=${enc(kuri)}&path=${enc(name)}&type_hint=${enc(mime)}`;
}
function openRecord(n) {
  closeRecord();
  const group = new THREE.Group();
  const h = headWorld(), f = headForward();
  group.position.set(h.x + f.x * 1.0, Math.max(1.0, h.y - 0.05), h.z + f.z * 1.0);
  group.lookAt(h.x, group.position.y, h.z);
  scene.add(group);
  const text = makeUI(1.0, 0.75, 1024, 768);
  text.mesh.renderOrder = 4;
  group.add(text.mesh); addPick(text.mesh);
  const r = { group, text, node: n, book: n.tree.book, rec: null, error: '', state: 'loading', media: null, mediaMesh: null,
    video: null, audio: null, unmuted: false, mime: '', dead: false, chain: str(ST.open && ST.open.name) };
  r.toggleMedia = () => toggleMedia(r);
  text.onAct = a => { if (a.type === 'close') closeRecord(); else if (a.type === 'play') toggleMedia(r); };
  text.onBody = () => { if (r.audio || r.video) toggleMedia(r); };
  recordPanel = r;
  drawRecord(r);
  const sp = ST.open;
  ST.getJSON(`/api/archives/${enc(sp.name)}/books/${enc(r.book.uuid)}/record?path=${enc(n.path)}&kuri=${enc(n.kuri)}`)
    .then(rec => { if (r.dead) return; r.rec = rec && typeof rec === 'object' ? rec : {}; r.state = 'ok'; drawRecord(r); loadMedia(r); })
    .catch(e => { if (r.dead) return; r.state = 'error'; r.error = str(e && e.message) || 'unreadable'; drawRecord(r); });
}
function mediaPlane(r, wM, hM, map) {
  if (r.mediaMesh) disposeObject(r.mediaMesh);
  const m = new THREE.Mesh(new THREE.PlaneGeometry(wM, hM), new THREE.MeshBasicMaterial({ map, fog: false, side: THREE.DoubleSide }));
  m.position.set(0.5 + 0.04 + wM / 2, 0.375 - hM / 2, 0);
  m.userData.act = { type: 'media' };
  m.renderOrder = 4;
  r.group.add(m); addPick(m); r.mediaMesh = m;
  return m;
}
function fitBox(w, h, maxW, maxH) { const a = (w > 0 && h > 0) ? w / h : 16 / 9; let W = maxW, H = W / a; if (H > maxH) { H = maxH; W = H * a; } return [W, H]; }
function loadMedia(r) {
  const rec = r.rec || {}, src = rec.source && typeof rec.source === 'object' ? rec.source : null;
  if (!src) return;
  const mime = str(src.mime_type).toLowerCase(); r.mime = mime;
  const kuri = okKuri(src.kuri) ? str(src.kuri) : kuriOfYpath(src.ypath);
  if (!kuri) return;
  const name = src.ypath ? baseName(src.ypath) : (baseName(r.node.path).replace(/\.yobj$/i, '') || 'media');
  const url = mediaUrl(r, kuri, name, mime || 'application/octet-stream');
  const loader = new THREE.TextureLoader();
  if (mime.startsWith('image/')) {
    const thumbK = rec.thumbnail && kuriOfYpath(rec.thumbnail.ypath);
    let fullIn = false;
    const show = (tex, isFull) => {
      if (r.dead) { tex.dispose(); return; }
      if (!isFull && fullIn) { tex.dispose(); return; }
      if (isFull) fullIn = true;
      const img = tex.image || {}; const [w, h] = fitBox(img.width, img.height, 0.9, 0.75);
      mediaPlane(r, w, h, tex);
    };
    if (thumbK) loader.load(mediaUrl(r, thumbK, 'thumbnail.jpg', 'image/jpeg'), t => show(t, false), undefined, () => {});
    loader.load(url, t => show(t, true), undefined, () => { if (!r.dead) { r.error = 'the image could not be loaded'; drawRecord(r); } });
  } else if (mime.startsWith('video/')) {
    const v = document.createElement('video');
    v.playsInline = true; v.setAttribute('playsinline', ''); v.muted = true; v.loop = true; v.preload = 'auto'; v.src = url;
    r.video = v;
    const tex = new THREE.VideoTexture(v); tex.minFilter = THREE.LinearFilter; tex.generateMipmaps = false;
    mediaPlane(r, 0.96, 0.54, tex);
    v.addEventListener('loadedmetadata', () => {
      if (r.dead || !r.mediaMesh) return;
      const [w, h] = fitBox(v.videoWidth, v.videoHeight, 0.96, 0.75);
      r.mediaMesh.geometry.dispose(); r.mediaMesh.geometry = new THREE.PlaneGeometry(w, h);
      r.mediaMesh.position.set(0.54 + w / 2, 0.375 - h / 2, 0);
    });
    v.addEventListener('play', () => drawRecord(r)); v.addEventListener('pause', () => drawRecord(r));
    v.addEventListener('error', () => { if (!r.dead) { r.error = 'the video could not be loaded'; drawRecord(r); } });
    v.play().catch(() => {});
  } else if (mime.startsWith('audio/')) {
    const a = document.createElement('audio'); a.preload = 'auto'; a.src = url; r.audio = a;
    a.addEventListener('play', () => drawRecord(r)); a.addEventListener('pause', () => drawRecord(r));
    a.addEventListener('error', () => { if (!r.dead) { r.error = 'the audio could not be loaded'; drawRecord(r); } });
  }
  drawRecord(r);
}
function toggleMedia(r) {
  if (!r || r.dead) return;
  const v = r.video, a = r.audio;
  if (v) {
    if (!r.unmuted) { r.unmuted = true; v.muted = false; if (v.paused) v.play().catch(() => {}); }
    else if (v.paused) v.play().catch(() => {}); else v.pause();
  } else if (a) { if (a.paused) a.play().catch(e => { r.error = 'audio: ' + str(e && e.message); drawRecord(r); }); else a.pause(); }
  drawRecord(r);
}
function valueText(v) {
  if (v == null) return '';
  if (typeof v === 'string') return v;
  if (typeof v === 'number' || typeof v === 'boolean') return String(v);
  if (Array.isArray(v)) return v.length + ' item' + (v.length === 1 ? '' : 's') + (v.length ? ' · ' + safeJSON(v[0]) : '');
  return safeJSON(v);
}
function safeJSON(v) { try { return JSON.stringify(v); } catch (e) { return String(v); } }
function drawRecord(r) {
  if (!r || r.dead) return;
  const ui = r.text, c = ui.ctx, W = ui.w, H = ui.h, n = r.node, rec = r.rec || {};
  ui.buttons = [];
  c.clearRect(0, 0, W, H);
  roundRect(c, 3, 3, W - 6, H - 6, 20); c.fillStyle = 'rgba(15,26,34,0.95)'; c.fill(); c.lineWidth = 4; c.strokeStyle = CSS.brass; c.stroke();
  c.textBaseline = 'top';
  pill(c, ui, W - 74, 18, '×', { type: 'close' }, { px: 28, h: 48 });
  c.font = `500 18px ${MONO}`; c.fillStyle = CSS.brass;
  c.fillText(fitText(c, 'ch' + str(r.book.ch) + ' · ' + n.path, W - 130), 28, 24);
  c.font = `700 32px ${MONO}`; c.fillStyle = CSS.parch;
  c.fillText(fitText(c, str(rec.label) || n.name, W - 130), 28, 52);
  let y = 98;
  if (r.state === 'loading') { c.font = `500 24px ${MONO}`; c.fillStyle = CSS.dim; c.fillText('reading the record…', 28, y); ui.tex.needsUpdate = true; return; }
  if (r.state === 'error') {
    c.font = `500 24px ${MONO}`; c.fillStyle = CSS.laterite;
    wrapText(c, 'the record could not be read: ' + r.error, W - 56, 4).forEach((l, i) => c.fillText(l, 28, y + i * 32));
    c.font = `500 18px ${MONO}`; c.fillStyle = CSS.dim; c.fillText(h8(n.kuri), 28, H - 44);
    ui.tex.needsUpdate = true; return;
  }
  c.font = `500 20px ${MONO}`; c.fillStyle = CSS.brass;
  c.fillText(fitText(c, str(rec.ytype_label || rec.ytype || n.ytype || 'record'), W - 56), 28, y); y += 32;
  if (rec.description) {
    c.font = `500 20px ${MONO}`; c.fillStyle = CSS.parch;
    wrapText(c, valueText(rec.description), W - 56, 3).forEach(l => { c.fillText(l, 28, y); y += 26; });
  }
  y += 8;
  const skip = new Set(['label', 'description', 'ytype', 'ytype_label']);
  const keysList = Object.keys(rec).filter(k => !skip.has(k));
  const lim = Math.min(14, keysList.length);
  c.font = `500 17px ${MONO}`;
  for (let i = 0; i < lim && y < H - 120; i++) {
    const k = keysList[i];
    let v = valueText(rec[k]);
    if (k === 'source' && rec.source && typeof rec.source === 'object') v = [rec.source.mime_type, rec.source.kuri ? h8(rec.source.kuri) : '', rec.source.ypath ? baseName(rec.source.ypath) : ''].filter(Boolean).join(' · ');
    if (k === 'thumbnail' && rec.thumbnail && typeof rec.thumbnail === 'object') v = baseName(rec.thumbnail.ypath);
    c.fillStyle = CSS.dim; c.fillText(fitText(c, k, 200), 28, y);
    c.fillStyle = CSS.parch; c.fillText(fitText(c, v.length > 140 ? v.slice(0, 140) + '…' : v, W - 260), 236, y);
    y += 24;
  }
  if (keysList.length > lim) { c.fillStyle = CSS.dim; c.fillText('+' + (keysList.length - lim) + ' more fields', 28, y); }
  // media status + kuri at the foot
  const fy = H - 64;
  if (r.video || r.audio) {
    const el = r.video || r.audio;
    const label = el.paused ? '▶ play' : '❚❚ pause';
    const state = el.paused ? '❚❚ paused' : (r.video && !r.unmuted ? '▶ playing (muted · select to unmute)' : '▶ playing');
    pill(c, ui, 28, fy - 4, label, { type: 'play' }, { px: 20, h: 40 });
    c.font = `500 18px ${MONO}`; c.fillStyle = CSS.brass; c.fillText(state, 190, fy + 6);
  } else if (r.mime) { c.font = `500 18px ${MONO}`; c.fillStyle = CSS.dim; c.fillText(r.mime, 28, fy + 6); }
  if (r.error) { c.font = `500 18px ${MONO}`; c.fillStyle = CSS.laterite; c.fillText(fitText(c, r.error, W - 56), 28, fy - 30); }
  c.font = `500 18px ${MONO}`; c.fillStyle = CSS.dim;
  const kt = 'kuri ' + h8(n.kuri); c.fillText(kt, W - 28 - c.measureText(kt).width, fy + 6);
  ui.tex.needsUpdate = true;
}

// ---------------------------------------------------------------- XR session + controllers
async function enterVR() {
  if (!navigator.xr || !ST || !ST.open) return;
  let req;
  try { req = navigator.xr.requestSession('immersive-vr', { optionalFeatures: ['local-floor', 'bounded-floor', 'hand-tracking'] }); }
  catch (e) { console.warn('enter VR:', e); return; }
  openLayer();
  let session;
  try { session = await req; } catch (e) { tabletNote = 'VR refused: ' + str(e && e.message); drawTablet(); return; }
  renderer.xr.setReferenceSpaceType('local-floor');
  try { await renderer.xr.setSession(session); }
  catch (e) { tabletNote = 'VR failed: ' + str(e && e.message); drawTablet(); session.end().catch(() => {}); return; }
  // the headset gives the eye height; the rig stands on the floor where the desktop eye was
  camera.position.set(0, 0, 0); camera.rotation.set(0, 0, 0);
  placeTablet(); drawTablet();
}
function onSessionEnd() {
  camera.position.set(0, EYE, 0);
  camera.rotation.set(pitch, 0, 0);
  rig.rotation.set(0, rig.rotation.y, 0); yaw = rig.rotation.y;
  if (rayLine) rayLine.visible = false;
  onResize(); placeTablet(); drawTablet();
}
function setupControllers() {
  const geo = new THREE.BufferGeometry().setFromPoints([new THREE.Vector3(0, 0, 0), new THREE.Vector3(0, 0, -1)]);
  rayLine = new THREE.Line(geo, new THREE.LineBasicMaterial({ color: C.brass, transparent: true, opacity: 0.8 }));
  rayLine.visible = false;
  for (let i = 0; i < 2; i++) {
    const c = renderer.xr.getController(i);
    c.addEventListener('connected', e => { c.userData.hand = e.data && e.data.handedness; if (c.userData.hand === 'right') c.add(rayLine); });
    c.addEventListener('disconnected', () => { if (rayLine.parent === c) c.remove(rayLine); c.userData.hand = null; });
    c.addEventListener('select', () => { if (c.userData.hand === 'right' || !controllers.some(x => x.userData.hand === 'right')) activate(castController(c), true); });
    rig.add(c); controllers.push(c);
    const g = renderer.xr.getControllerGrip(i);
    g.addEventListener('connected', e => { g.userData.hand = e.data && e.data.handedness; placeTablet(); });
    g.addEventListener('disconnected', () => { g.userData.hand = null; placeTablet(); });
    // a small brass grip so you can see your hands
    const knob = new THREE.Mesh(SH.box || new THREE.BoxGeometry(1, 1, 1), SH.cap || new THREE.MeshBasicMaterial({ color: C.brass }));
    knob.scale.set(0.03, 0.03, 0.1);
    g.add(knob);
    rig.add(g); grips.push(g);
  }
}

// ---------------------------------------------------------------- desktop input (the fallback)
function setupDesktopInput() {
  const el = renderer.domElement;
  // the pointer's own position on press and release: a tap (or a click with no move before it) aims where it lands
  const aim = e => { const r = el.getBoundingClientRect();
    mouse.x = ((e.clientX - r.left) / r.width) * 2 - 1; mouse.y = -((e.clientY - r.top) / r.height) * 2 + 1; };
  el.addEventListener('pointerdown', e => {
    if (renderer.xr.isPresenting) return;
    aim(e);
    mouse.down = true; mouse.sx = e.clientX; mouse.sy = e.clientY; mouse.moved = 0;
    try { el.setPointerCapture(e.pointerId); } catch (err) {}
  });
  el.addEventListener('pointermove', e => {
    const r = el.getBoundingClientRect();
    mouse.x = ((e.clientX - r.left) / r.width) * 2 - 1; mouse.y = -((e.clientY - r.top) / r.height) * 2 + 1; mouse.inside = true;
    if (!mouse.down || renderer.xr.isPresenting) return;
    const dx = e.movementX || 0, dy = e.movementY || 0;
    mouse.moved += Math.abs(dx) + Math.abs(dy);
    if (mouse.moved > 4) {
      el.style.cursor = 'grabbing';
      yaw -= dx * 0.004; pitch = Math.max(-1.4, Math.min(1.4, pitch - dy * 0.004));
      rig.rotation.y = yaw; camera.rotation.set(pitch, 0, 0);
    }
  });
  const up = e => {
    if (!mouse.down) return;
    mouse.down = false; el.style.cursor = 'grab';
    try { el.releasePointerCapture(e.pointerId); } catch (err) {}
    if (mouse.moved <= 4 && e.type === 'pointerup') { aim(e); activate(castMouse(), false); }
  };
  el.addEventListener('pointerup', up); el.addEventListener('pointercancel', up);
  el.addEventListener('pointerleave', () => { mouse.inside = false; });
  el.addEventListener('wheel', e => { if (!renderer.xr.isPresenting) { e.preventDefault(); walk(0, -Math.sign(e.deltaY) * 0.5); } }, { passive: false });
  // capture phase on window so the Studio page underneath does not also react
  window.addEventListener('keydown', e => {
    if (!layerOpen) return;
    const k = e.key.toLowerCase();
    if (k === 'escape') { e.preventDefault(); e.stopImmediatePropagation(); if (recordPanel) closeRecord(); else closeLayer(); return; }
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    e.stopImmediatePropagation();
    if (['w', 'a', 's', 'd', 'q', 'e', 'shift', 'arrowup', 'arrowdown', 'arrowleft', 'arrowright'].includes(k)) {
      keys.add(k); e.preventDefault();
    }
  }, true);
  window.addEventListener('keyup', e => { keys.delete(e.key.toLowerCase()); if (e.key === 'Shift') keys.delete('shift'); }, true);
  window.addEventListener('blur', () => keys.clear());
}

// ---------------------------------------------------------------- the frame loop
function tick() {
  const dt = Math.min(0.1, clock.getDelta());
  const xr = renderer.xr.isPresenting;
  if (xr) xrMove(dt); else desktopMove(dt);
  rig.updateMatrixWorld(true);

  // pointing: the right controller's ray (every frame, for the line); the mouse on desktop (throttled)
  const now = performance.now();
  if (xr) {
    const right = controllers.find(c => c.userData.hand === 'right');
    if (right && rayLine) {
      const res = castController(right);
      rayLine.visible = true;
      rayLine.scale.z = res ? Math.max(0.05, res.distance) : 5;
      hovered = res && res.act && res.act.type !== 'ui' ? res.act : null;
    }
  }
  if (now - lastThrottle > 250) {
    lastThrottle = now;
    if (!xr) {
      const res = mouse.inside && !mouse.down ? castMouse() : null;
      hovered = res && res.act && res.act.type !== 'ui' ? res.act : null;
      renderer.domElement.style.cursor = mouse.down ? 'grabbing' : (res && res.act ? 'pointer' : 'grab');
    }
    if (world) updateFeedPanel();
  }
  if (feedPanel && feedPanel.mesh.visible) { const h = headWorld(); feedPanel.mesh.lookAt(h.x, feedPanel.mesh.position.y, h.z); }
  if (marker.visible && !reduceMotion()) marker.rotation.y += dt * 1.5;
  checkDoors();
  renderer.render(scene, camera);
}
