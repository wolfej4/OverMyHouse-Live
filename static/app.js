'use strict';
const qs = new URLSearchParams(location.search);
const kiosk = qs.get('kiosk') === '1';
const flip = (qs.get('flip') || '').toLowerCase();
document.body.classList.toggle('kiosk', kiosk);

if (flip.includes('x')) document.body.classList.add('flip-x');
if (flip.includes('y')) document.body.classList.add('flip-y');
if (kiosk || flip) document.body.classList.add('big');
const flipped = flip.includes('x') || flip.includes('y');
const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
const POLL_MS = 2000;
const FRAME_MS = 33;
let view = ['map', 'sky', 'fpv'].includes(qs.get('view')) ? qs.get('view') : (kiosk ? 'sky' : 'map');
let rotOverride = qs.has('rot') ? Number(qs.get('rot')) || 0 : null;
let rotServer = 0, lastState = null, recvAt = performance.now();
let detailHex = null, detailAirport = null, selectedHex = null, selectedTrack = null, selectedTrackAt = 0, routeFitted = false;
let activeFilter = 'all';
let radarLayer = null, radarOn = localStorage.getItem('radarOn') === '1', radarRefreshTimer = 0, radarReqId = 0;
let radarProvider = localStorage.getItem('radarProvider') === 'rainviewer' ? 'rainviewer'
  : localStorage.getItem('radarProvider') === 'nexrad' ? 'nexrad' : 'nexrad';
let radarProviderFromUser = Boolean(localStorage.getItem('radarProvider'));

const $ = (id) => document.getElementById(id);
const MI_M = 1609.344;
let units = SkyMath.normUnits(qs.get('units') || localStorage.getItem('units') || 'imperial');
let unitsFromUser = Boolean(qs.get('units') || localStorage.getItem('units'));
let radiusMi = Number(qs.get('r')) || Number(localStorage.getItem('radius')) || 25;
$('radius').value = String(radiusMi);

// collapsible controls & recent-overhead drawers (mutually exclusive)
function setControlsCollapsed(collapsed, save) {
  document.body.classList.toggle('controls-collapsed', collapsed);
  $('toggle-controls').setAttribute('aria-expanded', String(!collapsed));
  if (!collapsed) setRecentOpen(false);
  if (save) localStorage.setItem('controlsCollapsed', collapsed ? '1' : '0');
}
function setRecentOpen(open) {
  $('recent').hidden = !open;
  $('toggle-recent').setAttribute('aria-expanded', String(open));
  if (open) {
    document.body.classList.add('controls-collapsed');
    $('toggle-controls').setAttribute('aria-expanded', 'false');
    if (lastState) renderRecent(lastState.overhead || [], lastState.overhead_radius_mi);
  }
}
{
  const saved = localStorage.getItem('controlsCollapsed');
  const startCollapsed = saved != null ? saved === '1' : innerWidth <= 960;
  setControlsCollapsed(startCollapsed, false);
}

const map = L.map('map', {
  zoomControl: false, attributionControl: true, zoomSnap: 0.25,
  dragging: !kiosk && !flipped, scrollWheelZoom: !kiosk && !flipped, touchZoom: !kiosk && !flipped,
  doubleClickZoom: false, boxZoom: false, keyboard: false,
});
L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
  maxZoom: 14, referrerPolicy: 'origin', className: 'dark-tiles',
  attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OSM</a> · <a href="https://www.adsb.lol" target="_blank" rel="noopener">adsb.lol</a> (<a href="https://opendatacommons.org/licenses/odbl/" target="_blank" rel="noopener">ODbL</a>) · adsbdb · aviationweather.gov',
}).addTo(map);

let home = null, ringLayer = null, fullPathLayer = null, dfwFlowLayer = null, dfwFlowSig = '', satLayer = null, satCatalog = [], metaCache = null, built = false;
const markers = new Map(), trails = new Map(), vectors = new Map();
const hubInfo = () => (lastState && lastState.hub) || (metaCache && metaCache.hub) || null;
const hubCode = () => (hubInfo() && hubInfo().code) || '';

function drawRangeRings() {
  if (!home) return;
  if (ringLayer) { map.removeLayer(ringLayer); ringLayer = null; }
  ringLayer = L.layerGroup().addTo(map);
  const rings = SkyMath.rangeRingSteps(radiusMi, units);
  for (const r of rings.inner) {
    L.circle([home.lat, home.lon], {
      radius: r.meters, color: '#7fb2ff', weight: 1, opacity: 0.2,
      fill: false, dashArray: '3 7', interactive: false,
    }).addTo(ringLayer);
    const north = SkyMath.advance(home.lat, home.lon, 0, r.meters);
    L.marker([north.lat, north.lon], {
      icon: L.divIcon({ className: '', html: `<div class="ring-lbl">${r.label}</div>`, iconAnchor: [16, 14] }),
      interactive: false, keyboard: false,
    }).addTo(ringLayer);
  }
  L.circle([home.lat, home.lon], {
    radius: rings.outer.meters, color: '#4dffb0', weight: 1.2, opacity: 0.52,
    fill: false, dashArray: '6 8', interactive: false,
  }).addTo(ringLayer);
  const outer = SkyMath.advance(home.lat, home.lon, 0, rings.outer.meters);
  L.marker([outer.lat, outer.lon], {
    icon: L.divIcon({ className: '', html: `<div class="ring-lbl" style="color:rgba(77,255,176,.7)">${rings.outer.label}</div>`, iconAnchor: [18, 14] }),
    interactive: false, keyboard: false,
  }).addTo(ringLayer);
}

function fitRadius() {
  if (!home) return;
  map.fitBounds(L.latLng(home.lat, home.lon).toBounds(radiusMi * MI_M * 2 * 1.08), { animate: false });
  drawRangeRings();
}

function buildStatic(d) {
  home = d.home;
  const hc = d.hub && d.hub.code ? d.hub.code : '';
  L.marker([home.lat, home.lon], { icon: L.divIcon({ className: '', html: '<div class="home-pin"></div>', iconSize: [18, 18] }), interactive: false, keyboard: false }).addTo(map);
  L.marker([home.lat, home.lon], { icon: L.divIcon({ className: '', html: '<div class="home-lbl">HOME</div>', iconAnchor: [-16, 8] }), interactive: false, keyboard: false }).addTo(map);
  for (const [code, a] of Object.entries(d.airports || {})) {
    L.marker([a.lat, a.lon], { icon: L.divIcon({ className: '', html: '<div class="apt-pin"></div>', iconSize: [12, 12] }), interactive: false, keyboard: false }).addTo(map);
    if (code !== hc) {
      L.marker([a.lat, a.lon], { icon: L.divIcon({ className: '', html: `<div class="apt-lbl">${esc(code)}</div>`, iconAnchor: [-12, 10] }), interactive: false, keyboard: false }).addTo(map);
    }
  }
  const legApp = $('leg-approach');
  if (legApp) legApp.textContent = hc ? `${hc} approach` : 'Approach';
  fitRadius();
  built = true;
  syncSkyGuide();
}

function drawDfwFlow(flow, airports, hub) {
  if (!hub || hub.lat == null || hub.lon == null) return;
  const f = flow || {};
  const sig = `${hub.code}|${f.flow || ''}|${f.label || ''}|${f.source || ''}`;
  if (sig === dfwFlowSig) return;
  dfwFlowSig = sig;
  if (dfwFlowLayer) { map.removeLayer(dfwFlowLayer); dfwFlowLayer = null; }
  dfwFlowLayer = L.layerGroup().addTo(map);
  for (const rw of (f.runway_geom || [])) {
    L.polyline([rw.n, rw.s], { color: '#d8e3f2', weight: 3, opacity: 0.72, interactive: false }).addTo(dfwFlowLayer);
  }
  for (const c of (f.corridors || [])) {
    L.polyline([c.from, c.to], { color: '#ffb347', weight: 1.3, opacity: 0.3, dashArray: '5 8', interactive: false }).addTo(dfwFlowLayer);
  }
  const flowSub = f.label ? `<span class="dfw-flow-tag">${esc(f.label)}</span>` : '';
  L.marker([hub.lat, hub.lon], {
    icon: L.divIcon({ className: '', html: `<div class="apt-lbl">${esc(hub.code || 'HUB')}${flowSub}</div>`, iconAnchor: [-14, 12] }),
    interactive: false, keyboard: false, zIndexOffset: 20,
  }).addTo(dfwFlowLayer);
}

// Greedy screen-space Map label collision avoidance (4 anchor slots + compact fallback)
function declutterMapLabels() {
  if (view !== 'map') return;
  const items = [];
  for (const [, mk] of markers) {
    const el = mk.getElement && mk.getElement();
    const ac = el && el.querySelector('.ac');
    const a = mk._a;
    if (!ac || !a) continue;
    const pt = map.latLngToContainerPoint(mk.getLatLng());
    items.push({ ac, a, pt });
  }
  items.sort((A, B) => (B.a.emergency ? 1 : 0) - (A.a.emergency ? 1 : 0)
    || (B.a.watched ? 1 : 0) - (A.a.watched ? 1 : 0)
    || (selectedHex && B.a.hex === selectedHex ? 1 : 0) - (selectedHex && A.a.hex === selectedHex ? 1 : 0)
    || (B.a.landing_dfw ? 1 : 0) - (A.a.landing_dfw ? 1 : 0)
    || (A.a.d_home || 99) - (B.a.d_home || 99));

  const placed = [];
  const hits = (r) => placed.some((p) => !(r.x2 < p.x1 || r.x1 > p.x2 || r.y2 < p.y1 || r.y1 > p.y2));
  for (const { ac, a, pt } of items) {
    ac.classList.remove('lbl-l', 'lbl-t', 'lbl-b', 'compact');
    const hiPri = Boolean(a.watched || a.emergency || (selectedHex && a.hex === selectedHex));
    const w = hiPri ? 185 : 148;
    const h = hiPri ? 46 : 36;
    const slots = [
      { cls: '', x1: pt.x + 18, y1: pt.y - 14, x2: pt.x + 18 + w, y2: pt.y - 14 + h },
      { cls: 'lbl-l', x1: pt.x - 18 - w, y1: pt.y - 14, x2: pt.x - 18, y2: pt.y - 14 + h },
      { cls: 'lbl-t', x1: pt.x - w / 2, y1: pt.y - 20 - h, x2: pt.x + w / 2, y2: pt.y - 20 },
      { cls: 'lbl-b', x1: pt.x - w / 2, y1: pt.y + 20, x2: pt.x + w / 2, y2: pt.y + 20 + h },
    ];
    let chosen = null;
    for (const s of slots) {
      if (!hits(s)) { chosen = s; break; }
    }
    if (chosen) {
      if (chosen.cls) ac.classList.add(chosen.cls);
      placed.push(chosen);
    } else if (!hiPri) {
      ac.classList.add('compact');
      placed.push({ x1: pt.x + 16, y1: pt.y - 10, x2: pt.x + 92, y2: pt.y + 10 });
    } else {
      placed.push(slots[0]);
    }
  }
}
map.on('zoomend moveend', declutterMapLabels);

const fmt = (n) => (n == null ? '—' : n.toLocaleString('en-US'));
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const routeShort = (r) => (r && r.short ? (r.uncertain ? `${r.short}?` : r.short) : '');
const routeLong = (r) => (r && r.long ? (r.uncertain ? `${r.long} (uncertain)` : r.long) : '');
const hintText = (h) => (h && h.hint ? `${h.hint} (guess)` : '');
const ownerShort = (a) => (a && a.owner && (a.owner.short || a.owner.name) ? (a.owner.short || a.owner.name) : '');
const vArrow = (a) => (a.vrate != null && a.vrate >= 250 ? '▲ ' : a.vrate != null && a.vrate <= -250 ? '▼ ' : '');

function iconFor(a, label) {
  const kind = AircraftIcons.kindOf(a);
  const cls = ['ac', kind, a.watched ? 'watched' : '', a.landing_dfw ? 'landing' : '', a.emergency ? 'emergency' : ''].filter(Boolean).join(' ');
  const name = a.watched && label ? `${esc(label)} · ${esc(a.callsign || a.reg || a.hex)}` : esc(a.callsign || a.reg || a.hex);
  const sqBadge = a.emergency ? `<span class="sq-badge">${esc(a.squawk || 'EMERG')}</span>` : '';
  const milBadge = a.mil ? '<span class="mil-badge">MIL</span>' : '';
  const bizBadge = a.biz ? '<span class="biz-badge">PVT</span>' : '';
  const rteStr = routeShort(a.route);
  const ownStr = (a.biz || a.mil || a.ga || kind === 'ga' || kind === 'heli' || !rteStr) ? ownerShort(a) : '';
  const bits = [rteStr, !ownStr && a.ga ? [a.reg, a.type].filter(Boolean).join(' · ') : '', hintText(a.hint)].filter(Boolean);
  const hc = hubCode();
  const sub = a.ground ? 'ground' : `${vArrow(a)}${SkyMath.fmtAlt(a.alt, units)} · ${SkyMath.fmtSpeed(a.gs, units)}${a.watched && a.eta_min != null ? ` · ~${a.eta_min} min${hc ? ` to ${hc}` : ''}` : ''}`;
  const ownLine = ownStr ? `<small class="own-lbl">${esc(ownStr)}</small>` : '';
  const mid = bits.length ? `<small class="rte">${esc(bits.join(' · '))}</small>` : '';
  const ring = (a.watched || a.emergency) ? '<div class="ring"></div>' : '';
  const html = `<div class="${cls}">${ring}<div style="transform:rotate(${a.track || 0}deg)">${AircraftIcons.svg(a)}</div><div class="lbl">${name}${milBadge}${bizBadge}${sqBadge}${ownLine}${mid}<small>${sub}</small></div></div>`;
  return L.divIcon({ className: '', html, iconSize: [30, 30], iconAnchor: [15, 15] });
}

function trailColor(a, altFt) {
  if (a.emergency) return '#ff5c5c';
  if (a.watched) return '#ff4fd8';
  return SkyMath.altColor(altFt != null ? Math.round(altFt / 2500) * 2500 : null);
}

function buildAltTrailGroup(pts, a, weight, opacity) {
  const grp = L.layerGroup();
  if (!pts || pts.length < 2) return grp;
  let seg = [[pts[0][0], pts[0][1]]];
  let curCol = trailColor(a, pts[0][2] ?? a.alt);
  for (let i = 1; i < pts.length; i++) {
    const col = trailColor(a, pts[i][2] ?? a.alt);
    seg.push([pts[i][0], pts[i][1]]);
    if (col !== curCol && seg.length >= 2) {
      L.polyline(seg, { color: curCol, weight, opacity, interactive: false }).addTo(grp);
      seg = [[pts[i][0], pts[i][1]]];
      curCol = col;
    }
  }
  if (seg.length >= 2) L.polyline(seg, { color: curCol, weight, opacity, interactive: false }).addTo(grp);
  return grp;
}

function vectorPts(a, now, sec) {
  if (a.ground || !a.gs || a.gs < 40 || a.track == null) return null;
  const p0 = glide(a, now);
  const elapsed = Math.min(25, (a.seen_pos || 0) + ((lastState && lastState.age_s) || 0) + (now - recvAt) / 1000);
  const e = SkyMath.extrapolate(a, elapsed + sec);
  return [p0, [e.lat, e.lon]];
}

function matchesFilter(a) {
  if (activeFilter === 'all') return true;
  if (activeFilter === 'dfw') return Boolean(a.landing_dfw || a.toward_dfw);
  if (activeFilter === 'heavy') return a.kind === 'heavy';
  if (activeFilter === 'private') return Boolean(a.biz);
  if (activeFilter === 'ga') return a.kind === 'ga' || a.kind === 'heli' || Boolean(a.ga);
  if (activeFilter === 'mil') return Boolean(a.mil);
  return true;
}

function renderFilterBar(aircraft) {
  const bar = $('filter-bar');
  if (!bar || kiosk) return;
  const inRange = (aircraft || []).filter((a) => !a.ground && a.d_home <= radiusMi);
  const counts = {
    all: inRange.length,
    dfw: inRange.filter((a) => a.landing_dfw || a.toward_dfw).length,
    heavy: inRange.filter((a) => a.kind === 'heavy').length,
    private: inRange.filter((a) => a.biz).length,
    ga: inRange.filter((a) => a.kind === 'ga' || a.kind === 'heli' || a.ga).length,
    mil: inRange.filter((a) => a.mil).length,
  };
  const hc = hubCode();
  const defs = [
    ['all', 'All', ''],
    ...(hc ? [['dfw', hc, 'dfw']] : []),
    ['heavy', 'Heavy', ''],
    ['private', 'Private', ''],
    ['ga', 'GA & Heli', ''],
    ['mil', 'Military', 'mil'],
  ];
  const html = defs
    .filter(([id]) => id === 'all' || id === 'dfw' || counts[id] > 0 || activeFilter === id)
    .map(([id, lbl, cls]) => `<button type="button" class="flt-chip${cls ? ' ' + cls : ''}" data-flt="${id}" aria-pressed="${activeFilter === id}">${esc(lbl)} <b>${counts[id]}</b></button>`)
    .join('');
  if (bar._html !== html) { bar.innerHTML = html; bar._html = html; }
}

$('filter-bar').addEventListener('click', (e) => {
  const b = e.target.closest('button[data-flt]');
  if (!b) return;
  activeFilter = b.dataset.flt;
  const fn = activeFilter === 'all' ? null : matchesFilter;
  Sky.setFilter(fn);
  Fpv.setFilter(fn);
  if (lastState) render(lastState);
});

function nexradUrl() {
  const bucket = Math.floor(Date.now() / 300000);
  return `https://mesonet.agron.iastate.edu/cache/tile.py/1.0.0/nexrad-n0q-900913/{z}/{x}/{y}.png?t=${bucket}`;
}

function updateRadarLegend(activeProvider, frameTime) {
  const bar = $('wx-bar');
  const src = $('wx-src');
  const key = $('wx-key');
  const isRv = activeProvider === 'rainviewer';
  if (bar) bar.classList.toggle('rv', isRv);
  if (src) src.textContent = isRv ? 'Global' : 'Rain';
  if (key) {
    const ago = frameTime ? ` · ${relAgo(frameTime)}` : '';
    key.title = isRv
      ? `Global precipitation radar (RainViewer${ago})`
      : 'Live NWS NEXRAD precipitation intensity (US)';
  }
}

function mountRadarLayer(url, opts) {
  if (radarLayer) { map.removeLayer(radarLayer); radarLayer = null; }
  if (!radarOn) return;
  radarLayer = L.tileLayer(url, opts).addTo(map);
}

async function refreshRadarLayer() {
  if (!radarOn) return;
  const reqId = ++radarReqId;
  if (radarProvider === 'rainviewer') {
    try {
      const r = await fetch('api/radar', { cache: 'no-store' });
      const d = r.ok ? await r.json() : null;
      if (reqId !== radarReqId || !radarOn) return;
      if (d && d.ok && d.tile_url) {
        const opts = {
          tileSize: 256, maxNativeZoom: d.max_native_zoom || 7, maxZoom: 14,
          opacity: 0.56, zIndex: 250, className: 'wx-tiles wx-rv',
          attribution: 'Radar: <a href="https://www.rainviewer.com" target="_blank" rel="noopener">RainViewer</a>',
        };
        if (radarLayer && radarLayer._provider === 'rainviewer') {
          radarLayer.setUrl(d.tile_url);
        } else {
          mountRadarLayer(d.tile_url, opts);
          if (radarLayer) radarLayer._provider = 'rainviewer';
        }
        updateRadarLegend('rainviewer', d.time);
        return;
      }
    } catch (_) {}
    if (reqId !== radarReqId || !radarOn) return;
  }
  // Default / US NEXRAD (also used as fallback if RainViewer index is temporarily unreachable)
  const url = nexradUrl();
  if (radarLayer && radarLayer._provider === 'nexrad') {
    radarLayer.setUrl(url);
  } else {
    mountRadarLayer(url, {
      maxZoom: 14, opacity: 0.54, zIndex: 250, className: 'wx-tiles',
      attribution: 'NEXRAD: NWS / IEM',
    });
    if (radarLayer) radarLayer._provider = 'nexrad';
  }
  updateRadarLegend('nexrad', null);
}

function setRadarProvider(p, save) {
  radarProvider = p === 'rainviewer' ? 'rainviewer' : 'nexrad';
  if (save) {
    radarProviderFromUser = true;
    localStorage.setItem('radarProvider', radarProvider);
  }
  $('rx-rv').setAttribute('aria-pressed', String(radarProvider === 'rainviewer'));
  $('rx-nx').setAttribute('aria-pressed', String(radarProvider === 'nexrad'));
  updateRadarLegend(radarProvider, null);
  if (radarOn) refreshRadarLayer();
}

function setRadar(on, save) {
  radarOn = Boolean(on);
  radarReqId++;
  clearInterval(radarRefreshTimer);
  radarRefreshTimer = 0;
  if (radarLayer) { map.removeLayer(radarLayer); radarLayer = null; }
  if (radarOn) {
    refreshRadarLayer();
    radarRefreshTimer = setInterval(refreshRadarLayer, 300000);
  }
  $('toggle-radar').setAttribute('aria-pressed', String(radarOn));
  $('wx-key').hidden = !radarOn || view !== 'map';
  if (save) localStorage.setItem('radarOn', radarOn ? '1' : '0');
}
$('toggle-radar').addEventListener('click', () => setRadar(!radarOn, true));

function render(d) {
  const labelByHex = new Map(d.watched.filter((w) => w.hex).map((w) => [w.hex, w.label || w.query]));
  const seen = new Set();
  const now = performance.now();
  let shown = 0, landing = 0;
  for (const a of d.aircraft) {
    const inRadius = a.d_home <= radiusMi;
    const isSel = Boolean(selectedHex && a.hex === selectedHex);
    const keepAlways = Boolean(a.watched || a.emergency || isSel);
    if (!inRadius && !keepAlways) continue;
    if (a.ground && !a.watched && !isSel) continue;
    if (inRadius) { shown++; if (a.landing_dfw) landing++; }
    if (!keepAlways && !matchesFilter(a)) continue;
    seen.add(a.hex);
    const ll = glide(a, now);
    let m = markers.get(a.hex);
    const key = `${a.track}|${a.alt}|${a.gs}|${a.vrate != null ? Math.sign(Math.abs(a.vrate) >= 250 ? a.vrate : 0) : 0}|${a.landing_dfw}|${a.watched}|${a.emergency}|${a.squawk}|${a.kind}|${a.mil}|${a.biz}|${a.eta_min}|${labelByHex.get(a.hex)}|${routeShort(a.route)}|${ownerShort(a)}|${hintText(a.hint)}|${a.reg}|${a.type}|${units}`;
    const z = a.emergency ? 1500 : isSel ? 1200 : a.watched ? 1000 : a.landing_dfw ? 500 : 0;
    if (!m) {
      m = L.marker(ll, { icon: iconFor(a, labelByHex.get(a.hex)), interactive: true, keyboard: false, zIndexOffset: z }).addTo(map);
      m.on('click', (ev) => { L.DomEvent.stopPropagation(ev); openDetail(m._a || a); });
      m._key = key;
      markers.set(a.hex, m);
    } else {
      m.setLatLng(ll);
      if (m._key !== key) { m.setIcon(iconFor(a, labelByHex.get(a.hex))); m._key = key; }
      m.setZIndexOffset(z);
    }
    // altitude-colored trail (memoized by length + last point + style flags)
    const lastPt = a.trail && a.trail.length ? a.trail[a.trail.length - 1] : null;
    const tSig = `${a.trail ? a.trail.length : 0}|${lastPt ? lastPt.join(',') : ''}|${a.watched}|${a.emergency}|${isSel}`;
    let t = trails.get(a.hex);
    if (!t || t._sig !== tSig) {
      if (t) map.removeLayer(t);
      t = buildAltTrailGroup(a.trail, a, a.watched || a.emergency ? 3 : 2.1, a.watched || a.emergency ? .72 : .64);
      t._sig = tSig;
      if (!isSel) t.addTo(map);
      trails.set(a.hex, t);
    }
    // 60-second predicted forward vector (default view; hidden for selected plane since fullPathLayer draws full path)
    const vPts = isSel ? null : vectorPts(a, now, 60);
    let v = vectors.get(a.hex);
    if (vPts) {
      const vCol = trailColor(a, a.alt);
      const vStyle = { color: vCol, weight: a.watched || a.emergency ? 2 : 1.4, opacity: a.watched || a.emergency ? .75 : a.landing_dfw ? .58 : .38, dashArray: '4 6', interactive: false };
      if (!v) { v = L.polyline(vPts, vStyle).addTo(map); vectors.set(a.hex, v); }
      else { v.setLatLngs(vPts); v.setStyle(vStyle); }
    } else if (v) {
      map.removeLayer(v); vectors.delete(a.hex);
    }
  }
  for (const [hx, m] of markers) {
    if (!seen.has(hx)) {
      map.removeLayer(m); markers.delete(hx);
      if (trails.has(hx)) { map.removeLayer(trails.get(hx)); trails.delete(hx); }
      if (vectors.has(hx)) { map.removeLayer(vectors.get(hx)); vectors.delete(hx); }
    }
  }
  const acByHex = new Map(d.aircraft.map((x) => [x.hex, x]));
  for (const [hx, mk] of markers) mk._a = acByHex.get(hx);
  followWatched(d);
  const hc = hubCode();
  const sumHtml = `<span class="hud-pill"><b>${shown}</b> airborne</span>${landing && hc ? `<span class="hud-pill amber"><b>${landing}</b> ${esc(hc)} approach</span>` : ''}<span class="hud-pill">${SkyMath.fmtDist(radiusMi, units, { round: true })}</span>`;
  const sumEl = $('summary');
  if (sumEl._html !== sumHtml) { sumEl.innerHTML = sumHtml; sumEl._html = sumHtml; }
  const f = $('feed');
  const srcLbl = d.source === 'adsb.lol' ? 'adsb.lol (ODbL)' : (d.source === 'local-adsb' ? 'Local ADS-B' : d.source);
  f.textContent = d.feed_ok ? `Live · ${srcLbl}` : `Feed problem, showing last data (${d.feed_error || 'unknown'})`;
  f.classList.toggle('bad', !d.feed_ok);
  renderCards(d.watched, d.drive, acByHex);
  renderFilterBar(d.aircraft);
  renderFpvBar(d.watched);
  renderRecent(d.overhead || [], d.overhead_radius_mi);
  renderDrive(d.drive);
  drawNearby(d);
  drawDfwFlow(d.dfw_flow, d.airports, d.hub);
  renderSatellitesOnMap();
  declutterMapLabels();
  Sky.setRadius(radiusMi);
  Fpv.setRadius(radiusMi);
  if (selectedHex) {
    if (now - selectedTrackAt > 6000) fetchSelectedTrack(selectedHex);
    else drawFullPath();
    renderTrackPill();
  }
  if (detailHex && $('detail').open) {
    const live = acByHex.get(detailHex);
    if (live) renderFlightDetail(live);
  }
}

let zoomedOut = false;
function followWatched(d) {
  if (qs.get('follow') === '0' || !home || routeFitted) return;
  const far = d.aircraft.filter((a) => a.watched && a.d_home > radiusMi && a.d_home <= 160 && !a.ground);
  if (far.length) {
    const pts = [[home.lat, home.lon], ...far.map((a) => [a.lat, a.lon])];
    if (d.hub && d.hub.lat != null && d.hub.lon != null) pts.push([d.hub.lat, d.hub.lon]);
    map.fitBounds(L.latLngBounds(pts).pad(0.25), { animate: false, maxZoom: 11 });
    zoomedOut = true;
  } else if (zoomedOut) { zoomedOut = false; fitRadius(); }
}

let aptLayer = null, nearbySig = '';
function drawNearby(d) {
  const sig = JSON.stringify(d.nearby || []);
  if (sig === nearbySig) return;
  nearbySig = sig;
  if (aptLayer) { map.removeLayer(aptLayer); aptLayer = null; }
  aptLayer = L.layerGroup().addTo(map);
  for (const a of (d.nearby || [])) {
    for (const rw of (a.runways || [])) {
      if (rw.le && rw.he) L.polyline([rw.le, rw.he], { color: '#d5deea', weight: 4, opacity: .8, interactive: false }).addTo(aptLayer);
    }
    const wx = a.weather && a.weather.brief ? `<span class="wx">${esc(a.weather.brief)}</span>` : '';
    const html = `<div class="apt-mark"><div class="apt-pin"></div><div class="apt-lbl">${esc(a.code)}<small>${esc(a.city || a.name)}</small>${wx}</div></div>`;
    const m = L.marker([a.lat, a.lon], { icon: L.divIcon({ className: '', html, iconSize: [12, 12], iconAnchor: [6, 6] }), interactive: true, keyboard: false, zIndexOffset: -50 });
    m.on('click', () => openAirport(a));
    m.addTo(aptLayer);
  }
}

function row(dt, dd, cls) {
  if (!dd) return '';
  return `<dt>${esc(dt)}</dt><dd${cls ? ` class="${cls}"` : ''}>${dd}</dd>`;
}

function findWatchedEntry(a) {
  if (!lastState || !a) return null;
  return (lastState.watched || []).find((w) => w.hex && w.hex === a.hex) || null;
}

function relAgo(epoch) {
  if (!epoch) return '';
  const s = Math.max(0, Math.round(Date.now() / 1000 - epoch));
  if (s < 45) return 'just now';
  if (s < 3600) return `${Math.round(s / 60)}m ago`;
  return `${Math.round(s / 3600)}h ago`;
}

function renderRecent(list, radMi) {
  const badge = $('recent-count');
  badge.textContent = String(list.length);
  badge.hidden = list.length === 0;
  if (radMi) $('recent-sub').textContent = `Within ${SkyMath.fmtDist(radMi, units)} · last 30 min`;
  if ($('recent').hidden) return;
  const root = $('recent-list');
  if (!list.length) {
    const empty = `<p class="rec-empty">No aircraft within ${SkyMath.fmtDist(radMi || 3.5, units)} in the last 30 min.</p>`;
    if (root._html !== empty) { root.innerHTML = empty; root._html = empty; }
    return;
  }
  const html = list.map((p, idx) => {
    const cls = ['rec-item', p.emergency ? 'emergency' : '', p.watched ? 'watched' : '', p.landing_dfw ? 'landing' : ''].filter(Boolean).join(' ');
    const call = esc(p.callsign || p.reg || p.hex);
    const desc = AircraftNames.describe(p);
    const meta = [desc.airline || ownerShort(p), routeShort(p.route), desc.model || p.type || (p.ga ? p.reg : '')].filter(Boolean).join(' · ');
    const pill = p.active ? '<span class="rec-pill">Now</span>' : (p.live ? '<span class="rec-pill live">In area</span>' : '');
    const sub = `${SkyMath.fmtDist(p.min_d_mi, units)} · ${p.max_el_deg}° up · ${vArrow(p)}${SkyMath.fmtAlt(p.alt, units)}${p.gs != null ? ` · ${SkyMath.fmtSpeed(p.gs, units)}` : ''}`;
    const age = p.active ? 'now' : relAgo(p.closest_at);
    return `<button type="button" class="${cls}" role="listitem" data-rec-idx="${idx}"><span class="rec-ic" style="transform:rotate(${p.track || 0}deg)">${AircraftIcons.svg(p)}</span><span class="rec-main"><span class="rec-top"><span class="rec-call">${call}</span>${pill}${meta ? `<span class="rec-meta">${esc(meta)}</span>` : ''}</span><span class="rec-sub">${sub}</span></span><span class="rec-age">${age}</span></button>`;
  }).join('');
  if (root._html !== html) { root.innerHTML = html; root._html = html; }
}

$('recent-list').addEventListener('click', (e) => {
  const btn = e.target.closest('button[data-rec-idx]');
  if (!btn || !lastState) return;
  const p = (lastState.overhead || [])[Number(btn.dataset.recIdx)];
  if (!p) return;
  const live = (lastState.aircraft || []).find((a) => a.hex === p.hex);
  if (live) { openDetail(live); return; }
  // passed out of range: show captured closest-approach snapshot in detail modal
  openDetail({ ...p, _historical: true });
});

function renderFlightDetail(a) {
  if (!a) return;
  const w = findWatchedEntry(a);
  const title = [w && w.label, a.callsign || a.reg || a.hex].filter(Boolean).join(' · ') || 'Flight';
  $('detail-title').textContent = title;
  const desc = AircraftNames.describe(a);
  const own = a.owner || (selectedTrack && selectedTrack.hex === a.hex ? selectedTrack.owner : null);
  let regModel = '';
  if (!desc.model && own && (own.manufacturer || own.model)) {
    const mfr = own.manufacturer || '', mdl = own.model || '';
    regModel = (mfr && mdl && !mdl.toLowerCase().startsWith(mfr.toLowerCase())) ? `${mfr} ${mdl}` : (mdl || mfr);
  }
  const modelDisplay = desc.model || regModel;
  const ownSub = own ? ((own.name && own.name.length <= 38) ? own.name : (own.short || own.name)) : '';
  const subParts = [desc.airline || ownSub, modelDisplay || AircraftIcons.label(a), a.reg].filter(Boolean);
  if (a._historical && a.closest_at) subParts.push(`Passed ${relAgo(a.closest_at)} · ${a.max_el_deg}° up`);
  const subEl = $('detail-sub');
  subEl.textContent = subParts.join(' · ');
  subEl.hidden = subParts.length === 0;

  const rte = a.route;
  const vr = a.vrate;
  let vrSub = '', vrCls = '';
  if (a.ground) {
    vrSub = 'on ground';
  } else if (vr != null && Math.abs(vr) >= 150) {
    vrSub = SkyMath.fmtVRate(vr, units);
    vrCls = vr > 0 ? 'climb' : 'descend';
  } else if (vr != null) {
    vrSub = 'level';
  }
  const compassOct = (deg) => ['N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW'][Math.round((((deg % 360) + 360) % 360) / 45) % 8];

  const routeBanner = (rte && rte.from && rte.to)
    ? `<div class="dlg-route${rte.uncertain ? ' uncertain' : ''}"><div class="dlg-ep"><b>${esc(rte.from)}</b><span>${esc(rte.from_city || rte.from_name || 'Origin')}</span></div><div class="dlg-mid" aria-hidden="true">✈</div><div class="dlg-ep right"><b>${esc(rte.to)}${rte.uncertain ? '?' : ''}</b><span>${esc(rte.to_city || rte.to_name || 'Destination')}</span></div></div>`
    : '';

  const tiles = `<div class="dlg-tiles">
    <div class="dlg-tile"><span>Altitude</span><b>${a.ground ? 'GND' : SkyMath.fmtAlt(a.alt, units)}</b><small class="${vrCls}">${vrSub || '&nbsp;'}</small></div>
    <div class="dlg-tile"><span>Speed</span><b>${SkyMath.fmtSpeed(a.gs, units)}</b><small>${a.gs != null ? SkyMath.fmtSpeedSecondary(a.gs, units) : '&nbsp;'}</small></div>
    <div class="dlg-tile"><span>Heading</span><b>${a.track != null ? `${a.track}°<span class="hdg-arrow" style="transform:rotate(${a.track}deg)">▲</span>` : '—'}</b><small>${a.track != null ? compassOct(a.track) : '&nbsp;'}</small></div>
    <div class="dlg-tile"><span>Home</span><b>${SkyMath.fmtDist(a.d_home, units)}</b><small>${a.max_el_deg != null ? `${a.max_el_deg}° peak` : 'distance'}</small></div>
  </div>`;

  const hc = hubCode();
  const phaseLbl = a.dfw_phase && a.dfw_phase !== 'inbound' ? ` · ${a.dfw_phase}` : '';
  const dfwVal = hc && a.d_dfw != null
    ? `${SkyMath.fmtDist(a.d_dfw, units)}${a.eta_min != null ? ` · ~${a.eta_min} min ETA` : (a.toward_dfw ? ' · inbound' : '')}${phaseLbl}`
    : '';
  const sqVal = a.squawk
    ? `${esc(a.squawk)}${a.emergency ? ` (${esc(a.emergency.toUpperCase())})` : ''}`
    : '';

  const typeCode = a.type || a.ac_type || '';
  const typeBits = [typeCode, a.category ? `cat ${a.category}` : ''].filter(Boolean).join(' · ');
  const aircraftVal = modelDisplay
    ? `${esc(modelDisplay)}${typeBits ? ` <span style="color:var(--dim)">(${esc(typeBits)})</span>` : ''}`
    : esc(typeBits);

  const tags = [a.mil ? 'Military / Govt' : '', a.biz ? 'Private / Business jet' : ''].filter(Boolean).join(' · ');
  let ownerVal = '';
  if (own && own.name) {
    const trust = own.trustee ? ' <span class="trust-badge" title="Registered through an aircraft ownership trust or holding company">Trust</span>' : '';
    const ctry = own.country ? ` <span style="color:var(--dim)">· ${esc(own.country)}</span>` : '';
    ownerVal = `<span class="own-name">${esc(own.name)}</span>${trust}${ctry}`;
  }

  $('detail-body').innerHTML = `${routeBanner}${tiles}<dl>
    ${desc.airline ? row('Airline', esc(desc.airline)) : ''}
    ${ownerVal ? row('Owner', ownerVal) : ''}
    ${tags ? row('Category', esc(tags)) : ''}
    ${rte && rte.uncertain ? row('Route note', `${esc(routeLong(rte))}`, 'uncertain') : ''}
    ${hc ? row(`To ${hc}`, dfwVal) : ''}
    ${aircraftVal ? row('Aircraft', aircraftVal) : ''}
    ${row('Tail / Hex', [a.reg, a.hex].filter(Boolean).join(' · '))}
    ${a.rssi != null ? row('Signal', `${a.rssi} dBFS (local SDR)`) : ''}
    ${sqVal ? row('Squawk', sqVal, a.emergency ? 'alert' : '') : ''}
    ${a.hint && a.hint.hint ? row('Near a field', `${esc(hintText(a.hint))}. ${esc(a.hint.note || '')}`, 'guess') : ''}
  </dl>`;

  const actions = $('detail-actions');
  if (!kiosk) {
    const watchQuery = a.callsign || a.reg || a.hex;
    const watchBtn = w
      ? `<button type="button" class="dlg-btn danger" data-act="unwatch" data-id="${esc(w.id)}">Stop watching</button>`
      : `<button type="button" class="dlg-btn primary" data-act="watch" data-q="${esc(watchQuery)}">Watch flight</button>`;
    const focusBtns = [];
    if (a.hex) focusBtns.push(`<button type="button" class="dlg-btn" data-act="fullpath" data-hex="${esc(a.hex)}">Full path</button>`);
    if (!a._historical && !a.ground && a.lat != null) {
      if (view !== 'map') focusBtns.push(`<button type="button" class="dlg-btn" data-act="map" data-hex="${esc(a.hex)}">Show on map</button>`);
      else focusBtns.push(`<button type="button" class="dlg-btn" data-act="map" data-hex="${esc(a.hex)}">Center on map</button>`);
      focusBtns.push(`<button type="button" class="dlg-btn" data-act="fpv" data-hex="${esc(a.hex)}">Aim 3D view</button>`);
    }
    actions.innerHTML = watchBtn + focusBtns.join('');
    actions.hidden = false;
  } else {
    actions.hidden = true;
  }
}

function getSelectedAircraft() {
  if (!lastState || !selectedHex) return null;
  return (lastState.aircraft || []).find((x) => x.hex === selectedHex)
    || (lastState.overhead || []).find((x) => x.hex === selectedHex)
    || null;
}

function renderTrackPill() {
  const pill = $('track-pill');
  if (!selectedHex || kiosk) { pill.hidden = true; return; }
  const a = getSelectedAircraft();
  const tr = selectedTrack && selectedTrack.hex === selectedHex ? selectedTrack : null;
  const call = (a && (a.callsign || a.reg || a.hex)) || selectedHex;
  const rte = (tr && tr.route) || (a && a.route);
  const sub = rte && rte.short
    ? routeShort(rte)
    : (tr && tr.trail && tr.trail.length > 1 ? `${tr.trail.length} track pts` : 'Full path');
  $('track-pill-lbl').innerHTML = `${esc(call)}<small>${esc(sub)}</small>`;
  $('track-fit').hidden = view !== 'map';
  pill.hidden = false;
}

function drawFullPath() {
  if (fullPathLayer) { map.removeLayer(fullPathLayer); fullPathLayer = null; }
  if (!selectedHex) return;
  const tr = selectedTrack && selectedTrack.hex === selectedHex ? selectedTrack : null;
  const a = getSelectedAircraft();
  if (!tr && !a) return;
  fullPathLayer = L.layerGroup().addTo(map);

  const isWatched = Boolean(a && a.watched);
  const curPos = a && a.lat != null ? (a._historical ? [a.lat, a.lon] : glide(a, performance.now())) : null;
  const rpts = (tr && tr.route_pts && tr.route_pts.length >= 2) ? tr.route_pts : [];

  // 1. Full Origin -> Aircraft -> Destination great-circle path
  if (rpts.length >= 2) {
    const orig = rpts[0], dest = rpts[rpts.length - 1];
    const flownCol = isWatched ? '#ff4fd8' : '#5ec8ff';
    const remCol = isWatched ? '#ff4fd8' : '#ffb347';
    if (curPos) {
      const toPlane = SkyMath.greatCircle(orig.lat, orig.lon, curPos[0], curPos[1], 44);
      L.polyline(toPlane, { color: flownCol, weight: 2.5, opacity: 0.62, interactive: false }).addTo(fullPathLayer);
      const fromPlane = SkyMath.greatCircle(curPos[0], curPos[1], dest.lat, dest.lon, 44);
      L.polyline(fromPlane, { color: remCol, weight: 2.4, opacity: 0.82, dashArray: '8 8', interactive: false }).addTo(fullPathLayer);
    } else {
      for (let i = 0; i < rpts.length - 1; i++) {
        const arc = SkyMath.greatCircle(rpts[i].lat, rpts[i].lon, rpts[i + 1].lat, rpts[i + 1].lon, 44);
        L.polyline(arc, { color: flownCol, weight: 2.4, opacity: 0.72, dashArray: '8 6', interactive: false }).addTo(fullPathLayer);
      }
    }
    for (let i = 0; i < rpts.length; i++) {
      const ep = rpts[i];
      const isDest = i === rpts.length - 1;
      L.circleMarker([ep.lat, ep.lon], {
        radius: 5, color: isWatched ? '#ff4fd8' : (isDest ? '#ffb347' : '#5ec8ff'),
        fillColor: '#04060a', fillOpacity: 1, weight: 2, interactive: false,
      }).addTo(fullPathLayer);
      const cls = ['route-ep', isDest ? 'dest' : '', isWatched ? 'watched' : ''].filter(Boolean).join(' ');
      L.marker([ep.lat, ep.lon], {
        icon: L.divIcon({ className: '', html: `<div class="${cls}">${esc(ep.code)}</div>`, iconAnchor: [-10, 10] }),
        interactive: false, keyboard: false, zIndexOffset: 900,
      }).addTo(fullPathLayer);
    }
  }

  // 2. Full recorded local ADS-B track (up to 360 points, altitude-colored)
  const pts = (tr && tr.trail && tr.trail.length >= 2) ? tr.trail : (a && a.trail ? a.trail : []);
  if (pts.length >= 2) {
    buildAltTrailGroup(pts, a || {}, 3.6, 0.94).addTo(fullPathLayer);
    L.circleMarker([pts[0][0], pts[0][1]], {
      radius: 3.5, color: trailColor(a || {}, pts[0][2]), fillColor: '#04060a', fillOpacity: 1, weight: 2, interactive: false,
    }).addTo(fullPathLayer);
  }

  // 3. Extended 5-min forward vector when selected & no known origin/destination route (e.g. local GA/heli)
  if (rpts.length < 2 && a && !a._historical && !a.ground && a.gs >= 40 && a.track != null) {
    const ext = vectorPts(a, performance.now(), 300);
    if (ext) {
      const col = trailColor(a, a.alt);
      L.polyline(ext, { color: col, weight: 2.2, opacity: 0.82, dashArray: '7 7', interactive: false }).addTo(fullPathLayer);
      L.circleMarker(ext[1], { radius: 3.5, color: col, fillColor: col, fillOpacity: 0.9, weight: 1, interactive: false }).addTo(fullPathLayer);
    }
  }
}

async function fetchSelectedTrack(hex) {
  if (!hex) return;
  selectedTrackAt = performance.now();
  try {
    const r = await fetch(`api/track/${encodeURIComponent(hex)}`, { cache: 'no-store' });
    if (!r.ok) return;
    const tr = await r.json();
    if (selectedHex !== hex) return;
    selectedTrack = tr;
    Sky.setFullTrack(tr);
    Fpv.setFullTrack(tr);
    drawFullPath();
    renderTrackPill();
    if (detailHex === hex && $('detail').open) {
      const a = getSelectedAircraft();
      if (a) renderFlightDetail(a);
    }
  } catch (_) {}
}

function selectFlight(hex) {
  if (!hex) return;
  const changed = selectedHex !== hex;
  selectedHex = hex;
  if (changed) { selectedTrack = null; selectedTrackAt = 0; routeFitted = false; }
  Sky.setSelected(selectedHex);
  Fpv.setSelected(selectedHex);
  renderTrackPill();
  drawFullPath();
  fetchSelectedTrack(selectedHex);
  if (lastState) render(lastState);
}

function clearSelection() {
  const wasFitted = routeFitted;
  selectedHex = null;
  selectedTrack = null;
  selectedTrackAt = 0;
  routeFitted = false;
  Sky.setSelected(null);
  Fpv.setSelected(null);
  if (fullPathLayer) { map.removeLayer(fullPathLayer); fullPathLayer = null; }
  $('track-pill').hidden = true;
  if (wasFitted && view === 'map') fitRadius();
  if (lastState) render(lastState);
}

function fitFullPath() {
  if (!selectedHex) return;
  if (view !== 'map') setView('map', true);
  const pts = [];
  const tr = selectedTrack && selectedTrack.hex === selectedHex ? selectedTrack : null;
  if (tr && tr.route_pts) for (const ep of tr.route_pts) pts.push([ep.lat, ep.lon]);
  if (tr && tr.trail) for (const p of tr.trail) pts.push([p[0], p[1]]);
  const a = getSelectedAircraft();
  if (a && a.lat != null) pts.push([a.lat, a.lon]);
  if (pts.length >= 2) {
    routeFitted = true;
    const cardsEl = $('cards');
    const stackEl = $('console-stack');
    const hasCards = cardsEl && cardsEl.children.length > 0 && innerWidth > 900;
    const padR = hasCards ? Math.min(Math.round(cardsEl.getBoundingClientRect().width) + 40, Math.round(innerWidth * 0.4)) : 60;
    const padL = stackEl && innerWidth > 900 && !document.body.classList.contains('controls-collapsed')
      ? Math.min(Math.round(stackEl.getBoundingClientRect().width * 0.55) + 30, Math.round(innerWidth * 0.3))
      : 60;
    const padB = stackEl ? Math.min(Math.round(stackEl.getBoundingClientRect().height) + 48, Math.round(innerHeight * 0.38)) : 80;
    map.fitBounds(L.latLngBounds(pts), {
      animate: !reduced, maxZoom: 12,
      paddingTopLeft: [padL, 90],
      paddingBottomRight: [padR, padB],
    });
  } else if (pts.length === 1) {
    map.setView(pts[0], Math.max(map.getZoom(), 10.5), { animate: !reduced });
  }
}

$('track-fit').addEventListener('click', fitFullPath);
$('track-details').addEventListener('click', () => {
  const a = getSelectedAircraft();
  if (a) openDetail(a);
});
$('track-clear').addEventListener('click', clearSelection);
map.on('click', () => { if (selectedHex && !$('detail').open) clearSelection(); });

function openDetail(a) {
  if (!a) return;
  detailHex = a._historical ? null : (a.hex || null);
  detailAirport = null;
  if (a.hex) selectFlight(a.hex);
  renderFlightDetail(a);
  if (!$('detail').open) $('detail').showModal();
}

function openAirport(a) {
  detailHex = null;
  detailAirport = a;
  $('detail-title').textContent = `${a.code} · ${a.name}`;
  const subEl = $('detail-sub');
  subEl.textContent = a.city || '';
  subEl.hidden = !a.city;
  const w = a.weather || {};
  $('detail-body').innerHTML = `<dl>
    ${row('Location', [a.city, a.d_home != null ? `${SkyMath.fmtDist(a.d_home, units)} from home` : ''].filter(Boolean).join(' · '))}
    ${row('Elevation', a.elev_ft != null ? SkyMath.fmtAlt(a.elev_ft, units) : '')}
    ${row('Weather', w.brief || w.note || 'No live report')}
    ${row('Wind', w.wind)}
    ${row('Visibility', w.vis)}
    ${row('Temperature', w.temp_f != null ? SkyMath.fmtTemp(w.temp_f, units) : '')}
    ${w.raw ? row('METAR', esc(w.raw)) : ''}
    ${w.note ? row('Note', esc(w.note)) : ''}
  </dl>`;
  $('detail-actions').hidden = true;
  if (!$('detail').open) $('detail').showModal();
}

function closeDetail() {
  detailHex = null;
  detailAirport = null;
  if ($('detail').open) $('detail').close();
}
$('detail-close').addEventListener('click', closeDetail);
$('detail').addEventListener('click', (e) => { if (e.target === $('detail')) closeDetail(); });
$('detail').addEventListener('close', () => { detailHex = null; });
window.openFlightDetail = openDetail;

function focusAircraftByHex(hex, targetView) {
  if (!lastState || !hex) return;
  const a = lastState.aircraft.find((x) => x.hex === hex);
  if (!a) return;
  selectFlight(hex);
  const v = targetView || view;
  if (v !== view) setView(v, true);
  if (v === 'fpv') {
    Fpv.aimAtAircraft(a);
  } else if (v === 'map' && a.lat != null && a.lon != null) {
    map.setView([a.lat, a.lon], Math.max(map.getZoom(), 10.5), { animate: !reduced });
  } else if (v === 'sky') {
    openDetail(a);
  }
}

$('detail-actions').addEventListener('click', async (e) => {
  const btn = e.target.closest('button[data-act]');
  if (!btn) return;
  const act = btn.dataset.act;
  if (act === 'watch' && btn.dataset.q) {
    btn.disabled = true;
    try {
      await api('POST', 'api/watch', { query: btn.dataset.q, label: '' });
      const d = await (await fetch('api/state', { cache: 'no-store' })).json();
      recvAt = performance.now(); lastState = d;
      render(d); Sky.update(d, recvAt); Fpv.update(d, recvAt);
    } catch (_) { btn.disabled = false; }
  } else if (act === 'unwatch' && btn.dataset.id) {
    btn.disabled = true;
    try {
      await api('DELETE', `api/watch/${btn.dataset.id}`);
      const d = await (await fetch('api/state', { cache: 'no-store' })).json();
      recvAt = performance.now(); lastState = d;
      render(d); Sky.update(d, recvAt); Fpv.update(d, recvAt);
    } catch (_) { btn.disabled = false; }
  } else if (act === 'fullpath') {
    closeDetail();
    if (btn.dataset.hex) selectFlight(btn.dataset.hex);
    if (view === 'map') fitFullPath();
  } else if (act === 'map') {
    closeDetail();
    focusAircraftByHex(btn.dataset.hex, 'map');
  } else if (act === 'fpv') {
    closeDetail();
    focusAircraftByHex(btn.dataset.hex, 'fpv');
  }
});

function renderDrive(dr) {
  const el = $('drive');
  if (!dr || dr.use_min == null) { el.textContent = ''; return; }
  const hc = hubCode();
  const prefix = hc ? `${esc(hc)} drive` : 'Airport drive';
  const b = (n) => `<b>${n} min</b>`;
  if (dr.traffic) {
    const parts = [];
    if (dr.tolls_min != null) parts.push(`${b(dr.tolls_min)} tolls`);
    if (dr.no_tolls_min != null) parts.push(`${b(dr.no_tolls_min)} free`);
    el.innerHTML = `${prefix}: ${parts.join(' · ')}<span class="drv-tag">Live</span>`;
  } else {
    el.innerHTML = `${prefix}: ~${b(dr.plain_min ?? dr.use_min)} (no traffic data)`;
  }
  $('t-tolls').setAttribute('aria-pressed', String(dr.pref === 'tolls'));
  $('t-no').setAttribute('aria-pressed', String(dr.pref === 'no_tolls'));
}

const clock = (epoch) => new Date(epoch * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
function leaveLine(w, dr) {
  if (w.leave_by == null) return '';
  const who = esc(w.label || w.query);
  const where = w.terminal ? `Terminal ${w.terminal} arrivals` : 'arrivals';
  const urgent = w.leave_in_min <= 0;
  const head = urgent ? `Leave now for ${who} · ${where}` : `Leave by ${clock(w.leave_by)} · ${where}`;
  const route = dr && dr.traffic ? (dr.pref === 'tolls' ? 'tolls' : 'no tolls') : 'no traffic';
  return `<p class="leave${urgent ? ' urgent' : ''}">${head}<small>~${w.drive_min}m drive (${route}) + ${w.buffer_min}m ${w.intl ? 'customs & bags' : 'deplane & bags'}</small></p>`;
}

function renderCards(list, dr, acByHex) {
  const root = $('cards');
  const mapByHex = acByHex || (lastState ? new Map((lastState.aircraft || []).map((x) => [x.hex, x])) : new Map());
  const html = list.map((w) => {
    const trackable = Boolean(w.hex && w.status !== 'not_found');
    const live = w.hex ? mapByHex.get(w.hex) : null;
    const airborne = trackable && w.status !== 'ground';
    const desc = AircraftNames.describe(w);
    const ownFallback = !desc.airline && w.owner && (w.owner.short || w.owner.name) ? (w.owner.short || w.owner.name) : '';
    const metaText = desc.line
      ? `${desc.line}${w.ga && w.reg ? ` · ${w.reg}` : ''}`
      : [ownFallback, w.ga ? w.reg : '', w.ac_type].filter(Boolean).join(' · ');
    const metaLine = metaText ? `<p class="card-meta">${esc(metaText)}</p>` : '';
    const hc = hubCode();
    const etaBox = (w.status === 'landing' || w.status === 'inbound') && w.eta_min != null
      ? `<div class="eta-box"><div class="eta">~${w.eta_min}m</div><span class="eta-unit">${hc ? `to ${esc(hc)}` : 'ETA'}</span></div>`
      : '';
    const rteStrip = (w.route && w.route.from && w.route.to)
      ? `<div class="card-rte-strip${w.route.uncertain ? ' uncertain' : ''}"><span class="rte-code">${esc(w.route.from)}</span><span class="rte-arrow" aria-hidden="true">✈</span><span class="rte-code">${esc(w.route.to)}${w.route.uncertain ? '?' : ''}</span></div>`
      : '';
    const hero = (etaBox || rteStrip) ? `<div class="card-hero">${etaBox}${rteStrip}</div>` : '';
    const cities = (w.route && (w.route.from_city || w.route.to_city))
      ? `<p class="rte-cities">${esc([w.route.from_city || w.route.from_name, w.route.to_city || w.route.to_name].filter(Boolean).join(' → '))}${w.route.uncertain ? ' (uncertain)' : ''}</p>`
      : '';
    let telemetry = '';
    let prog = '';
    if (airborne) {
      const vr = w.vrate;
      const altCls = vr != null && vr >= 200 ? 'climb' : vr != null && vr <= -200 ? 'descend' : '';
      const altTxt = w.alt != null ? `${vArrow(w)}${SkyMath.fmtAlt(w.alt, units)}` : '—';
      const spdTxt = SkyMath.fmtSpeed(w.gs, units);
      const distTxt = SkyMath.fmtDist(w.d_home, units);
      const fourthK = hc && (w.status === 'landing' || w.status === 'inbound') && live && live.d_dfw != null ? hc : 'HDG';
      const fourthV = fourthK === hc && hc ? SkyMath.fmtDist(live.d_dfw, units) : (live && live.track != null ? `${live.track}°` : '—');
      telemetry = `<div class="card-grid"><div class="cg-cell"><span class="cg-k">Alt</span><span class="cg-v ${altCls}">${altTxt}</span></div><div class="cg-cell"><span class="cg-k">Speed</span><span class="cg-v">${spdTxt}</span></div><div class="cg-cell"><span class="cg-k">Home</span><span class="cg-v">${distTxt}</span></div><div class="cg-cell"><span class="cg-k">${fourthK}</span><span class="cg-v">${fourthV}</span></div></div>`;
      if ((w.status === 'landing' || w.status === 'inbound') && live && live.d_dfw != null) {
        const pct = Math.max(8, Math.min(98, Math.round((1 - Math.min(live.d_dfw, 60) / 60) * 100)));
        prog = `<div class="card-prog" aria-hidden="true"><span style="width:${pct}%"></span></div>`;
      }
    }
    const hint = w.hint && w.hint.hint ? `<p class="ga-hint">${esc(hintText(w.hint))}</p>` : '';
    const msgLine = airborne ? '' : `<p class="card-msg">${esc(w.message)}</p>`;
    const phaseBadge = airborne && w.dfw_phase && w.dfw_phase !== 'inbound' ? `<span class="card-badge phase">${esc(w.dfw_phase)}</span>` : '';
    const landedBadge = w.landed_min != null ? `<span class="card-badge landed">Landed${w.landed_min > 0 ? ` ${w.landed_min}m ago` : ''}</span>` : '';
    const locateBtn = trackable ? `<button type="button" class="btn-locate" data-locate="${esc(w.hex)}" aria-label="Locate ${esc(w.label || w.query)}">${view === 'fpv' ? 'Aim' : 'Locate'}</button>` : '';
    const rmCls = (w.landed_min != null || w.stale) ? ' class="btn-dismiss"' : '';
    const rmTxt = (w.landed_min != null || w.stale) ? 'Dismiss' : 'Remove';
    const titleTag = w.label ? `<span class="card-tag">${esc(w.query)}</span>` : '';
    return `<article class="card ${w.status}${trackable ? ' trackable' : ''}"${trackable ? ` data-hex="${esc(w.hex)}"` : ''}><h2><span class="card-title-wrap"><span>${esc(w.label || w.query)}</span>${titleTag}${phaseBadge}${landedBadge}</span><span class="card-btns">${locateBtn}<button type="button"${rmCls} data-id="${w.id}" aria-label="Stop watching ${esc(w.label || w.query)}">${rmTxt}</button></span></h2>${metaLine}${hero}${cities}${telemetry}${prog}${hint}${msgLine}${leaveLine(w, dr)}</article>`;
  }).join('');
  if (root._html !== html) { root.innerHTML = html; root._html = html; }
}

let compassNote = '', compassNoteTimer = 0;
function renderFpvBar(watched) {
  const bar = $('fpv-bar');
  const hc = hubCode();
  const chips = [
    ...(hc ? [`<button type="button" class="aim-chip dfw" data-aim="dfw">${esc(hc)}</button>`] : []),
    '<button type="button" class="aim-chip" data-aim="zenith">Zenith</button>',
  ];
  if (Fpv.canCompass()) {
    const on = Fpv.isCompassOn();
    const lbl = compassNote || (on ? 'Compass ON' : 'Compass');
    chips.push(`<button type="button" class="aim-chip compass${on ? ' on' : ''}${compassNote ? ' warn' : ''}" data-aim="compass" aria-pressed="${on}">${esc(lbl)}</button>`);
  }
  for (const w of watched) {
    if (w.hex && w.status !== 'not_found' && w.status !== 'ground') {
      chips.push(`<button type="button" class="aim-chip watched" data-aim-hex="${esc(w.hex)}">${esc(w.label || w.query)}</button>`);
    }
  }
  const html = chips.join('');
  if (bar._html !== html) { bar.innerHTML = html; bar._html = html; }
  bar.hidden = view !== 'fpv' || kiosk;
}

Fpv.setOnCompassChange((on, note) => {
  clearTimeout(compassNoteTimer);
  compassNote = note || '';
  if (compassNote) {
    compassNoteTimer = setTimeout(() => { compassNote = ''; if (lastState) renderFpvBar(lastState.watched); }, 3200);
  }
  if (lastState) renderFpvBar(lastState.watched);
});

$('fpv-bar').addEventListener('click', (e) => {
  const b = e.target.closest('button');
  if (!b) return;
  if (b.dataset.aim === 'dfw') Fpv.aimAtDFW();
  else if (b.dataset.aim === 'zenith') Fpv.aimAtZenith();
  else if (b.dataset.aim === 'compass') Fpv.toggleCompass();
  else if (b.dataset.aimHex) focusAircraftByHex(b.dataset.aimHex, 'fpv');
});

function glide(a, now) {
  const sec = Math.min(25, (a.seen_pos || 0) + ((lastState && lastState.age_s) || 0) + (now - recvAt) / 1000);
  const e = SkyMath.extrapolate(a, sec);
  return [e.lat, e.lon];
}

function applyRot() {
  const r = rotOverride != null ? rotOverride : rotServer;
  Sky.setRot(r);
  $('rot').value = String(Math.round(r / 5) * 5 % 360);
  $('rot-out').textContent = `${Math.round(r)}°`;
}

function setView(v, push) {
  view = v;
  document.body.classList.toggle('view-sky', v === 'sky');
  document.body.classList.toggle('view-fpv', v === 'fpv');
  $('v-sky').setAttribute('aria-pressed', String(v === 'sky'));
  $('v-map').setAttribute('aria-pressed', String(v === 'map'));
  $('v-fpv').setAttribute('aria-pressed', String(v === 'fpv'));
  $('compass').toggleAttribute('hidden', v !== 'map');
  $('fpv-bar').hidden = v !== 'fpv' || kiosk;
  $('wx-key').hidden = !radarOn || v !== 'map';
  syncSkyGuide();
  Sky.setActive(v === 'sky');
  Fpv.setActive(v === 'fpv');
  if (v === 'map') { map.invalidateSize(); if (!zoomedOut && !routeFitted) fitRadius(); }
  if (lastState) renderCards(lastState.watched, lastState.drive);
  if (selectedHex) renderTrackPill();
  if (push) {
    const u = new URL(location.href);
    u.searchParams.set('view', v);
    history.replaceState(null, '', u);
    updateKioskLink();
  }
}

function updateKioskLink() {
  const p = new URLSearchParams({ kiosk: '1', view });
  if (flip) p.set('flip', flip);
  if (rotOverride != null) p.set('rot', rotOverride);
  if (units === 'metric') p.set('units', 'metric');
  p.set('r', radiusMi);
  $('kiosk-link').href = '?' + p;
}

function setUnits(u, save) {
  units = SkyMath.normUnits(u);
  if (save) {
    unitsFromUser = true;
    localStorage.setItem('units', units);
  }
  const metric = units === 'metric';
  $('u-imp').setAttribute('aria-pressed', String(!metric));
  $('u-met').setAttribute('aria-pressed', String(metric));
  $('radius-unit').textContent = metric ? 'km' : 'mi';
  for (const opt of $('radius').options) {
    const mi = Number(opt.value);
    opt.textContent = metric ? String(Math.round(mi * SkyMath.MI_TO_KM)) : String(mi);
  }
  $('alt-key-max').textContent = metric ? '12 km' : '40k ft';
  $('alt-key').title = metric ? 'Trail altitude scale: surface to 12,000 m' : 'Trail altitude scale: surface to 40,000 ft';
  Sky.setUnits(units);
  Fpv.setUnits(units);
  drawRangeRings();
  updateKioskLink();
  if (lastState) {
    render(lastState);
    if (skyGuideOpen && !kiosk && (view === 'sky' || view === 'fpv')) renderSkyGuide(true);
    if (detailAirport && $('detail').open) openAirport(detailAirport);
  }
}

// glide planes between server updates (dead-reckoning), ~30 fps
let lastFrame = 0;
function frame(ts) {
  requestAnimationFrame(frame);
  if (reduced || ts - lastFrame < FRAME_MS || !lastState) return;
  lastFrame = ts;
  if (view === 'sky') { Sky.draw(ts); return; }
  if (view === 'fpv') { Fpv.draw(ts); return; }
  for (const [hx, mk] of markers) {
    if (!mk._a) continue;
    mk.setLatLng(glide(mk._a, ts));
    const v = vectors.get(hx);
    if (v) {
      const pts = vectorPts(mk._a, ts, 60);
      if (pts) v.setLatLngs(pts);
    }
  }
}

function applyState(raw) {
  const d = metaCache ? { ...metaCache, ...raw, airports: raw.airports || metaCache.airports, nearby: raw.nearby || metaCache.nearby, dfw_flow: raw.dfw_flow !== undefined ? raw.dfw_flow : metaCache.dfw_flow } : raw;
  document.body.classList.toggle('read-only', Boolean(d.read_only));
  if (!built && d.home && d.airports) {
    buildStatic(d);
    if (!unitsFromUser && d.units) setUnits(d.units, false);
    if (!radarProviderFromUser && d.radar_default) setRadarProvider(d.radar_default, false);
    if (!qs.get('r') && !localStorage.getItem('radius')) {
      radiusMi = d.default_radius_mi;
      $('radius').value = String(radiusMi);
      fitRadius();
    }
  }
  recvAt = performance.now(); lastState = d;
  rotServer = (d.settings && d.settings.rot) || 0;
  applyRot();
  render(d);
  Sky.update(d, recvAt);
  Fpv.update(d, recvAt);
}

async function fetchMeta() {
  try {
    const r = await fetch('api/meta', { cache: 'no-store' });
    if (!r.ok) return;
    metaCache = await r.json();
    if (lastState) applyState(lastState);
  } catch (_) {}
}

let pollTimer = 0, sse = null, sseFailures = 0;
async function poll() {
  clearTimeout(pollTimer);
  try {
    const url = metaCache ? 'api/state?compact=1' : 'api/state';
    const r = await fetch(url, { cache: 'no-store' });
    if (!r.ok) throw new Error(r.status);
    applyState(await r.json());
  } catch (e) {
    const f = $('feed'); f.textContent = 'Can’t reach the server, retrying…'; f.classList.add('bad');
  } finally {
    if (!sse) pollTimer = setTimeout(poll, POLL_MS);
  }
}

function startStream() {
  if (typeof EventSource === 'undefined') { poll(); return; }
  if (sse) { try { sse.close(); } catch (_) {} sse = null; }
  const es = new EventSource('api/events');
  sse = es;
  es.addEventListener('state', (ev) => {
    sseFailures = 0;
    clearTimeout(pollTimer);
    try { applyState(JSON.parse(ev.data)); } catch (_) {}
  });
  es.onerror = () => {
    sseFailures++;
    if (sseFailures >= 2) {
      try { es.close(); } catch (_) {}
      sse = null;
      poll();
      setTimeout(startStream, 30000);
    }
  };
}

// Screen Wake Lock (keeps kiosk / fullscreen tablets & projectors awake)
let wakeLock = null;
async function syncWakeLock() {
  if (!('wakeLock' in navigator)) return;
  const want = kiosk || Boolean(document.fullscreenElement);
  if (want && !wakeLock && document.visibilityState === 'visible') {
    try {
      wakeLock = await navigator.wakeLock.request('screen');
      wakeLock.addEventListener('release', () => { wakeLock = null; });
    } catch (_) {}
  } else if (!want && wakeLock) {
    try { await wakeLock.release(); } catch (_) {}
    wakeLock = null;
  }
}
document.addEventListener('visibilitychange', syncWakeLock);

// Gentle ±3px anti-burn-in shift every 3 minutes in kiosk mode
if (kiosk && !reduced) {
  let step = 0;
  const offsets = [[0, 0], [3, 1], [2, 3], [-2, 2], [-3, -1], [-1, -3], [2, -2]];
  setInterval(() => {
    step = (step + 1) % offsets.length;
    document.documentElement.style.setProperty('--shift-x', `${offsets[step][0]}px`);
    document.documentElement.style.setProperty('--shift-y', `${offsets[step][1]}px`);
  }, 180000);
}

$('radius').addEventListener('change', (e) => {
  radiusMi = Number(e.target.value);
  localStorage.setItem('radius', radiusMi);
  fitRadius();
  updateKioskLink();
});

function toggleFullscreen() {
  if (document.fullscreenElement) document.exitFullscreen?.();
  else document.documentElement.requestFullscreen?.();
}
function syncFsLabel() {
  const lbl = $('fs-lbl');
  if (lbl) lbl.textContent = document.fullscreenElement ? 'Exit' : 'Full';
  syncWakeLock();
}
$('fs').addEventListener('click', toggleFullscreen);
document.addEventListener('fullscreenchange', syncFsLabel);

$('toggle-controls').addEventListener('click', () => {
  setControlsCollapsed(!document.body.classList.contains('controls-collapsed'), true);
});
$('toggle-recent').addEventListener('click', () => {
  setRecentOpen($('recent').hidden);
});

updateKioskLink();
$('v-sky').addEventListener('click', () => setView('sky', true));
$('v-fpv').addEventListener('click', () => setView('fpv', true));
$('v-map').addEventListener('click', () => setView('map', true));

for (const [id, v] of [['u-imp', 'imperial'], ['u-met', 'metric']]) {
  $(id).addEventListener('click', () => setUnits(v, true));
}
setUnits(units, false);

for (const [id, v] of [['rx-rv', 'rainviewer'], ['rx-nx', 'nexrad']]) {
  $(id).addEventListener('click', () => setRadarProvider(v, true));
}
setRadarProvider(radarProvider, false);

for (const [id, v] of [['t-tolls', 'tolls'], ['t-no', 'no_tolls']]) {
  $(id).addEventListener('click', () => api('POST', 'api/settings', { toll_pref: v }).then(() => {
    $('t-tolls').setAttribute('aria-pressed', String(v === 'tolls'));
    $('t-no').setAttribute('aria-pressed', String(v === 'no_tolls'));
  }).catch(() => {}));
}

let rotTimer = 0;
$('rot').addEventListener('input', (e) => {
  rotOverride = Number(e.target.value); rotServer = rotOverride; applyRot(); updateKioskLink(); clearTimeout(rotTimer);
  rotTimer = setTimeout(() => { api('POST', 'api/settings', { rot: rotOverride }).then(() => { rotOverride = null; updateKioskLink(); }).catch(() => {}); }, 400);
});

// keyboard shortcuts (ignored while typing or in kiosk mode)
document.addEventListener('keydown', (e) => {
  if (kiosk || e.metaKey || e.ctrlKey || e.altKey) return;
  const tag = (document.activeElement && document.activeElement.tagName) || '';
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
  if ($('detail').open) return;
  const k = e.key.toLowerCase();
  if (k === '1') setView('sky', true);
  else if (k === '2') setView('fpv', true);
  else if (k === '3') setView('map', true);
  else if (k === 'w' && view === 'map') setRadar(!radarOn, true);
  else if (k === 's' && (view === 'sky' || view === 'fpv')) setSkyGuideOpen(!skyGuideOpen, true);
  else if (k === 'h') setControlsCollapsed(!document.body.classList.contains('controls-collapsed'), true);
  else if (k === 'o') setRecentOpen($('recent').hidden);
  else if (k === 'f') toggleFullscreen();
  else if (k === 'escape' && selectedHex) clearSelection();
  else if (k === 'r') {
    if (view === 'fpv') Fpv.resetView();
    else if (view === 'map') { zoomedOut = false; routeFitted = false; fitRadius(); }
  }
});

// live HUD clock + "updated Ns ago"
function tickClock() {
  const clk = $('hud-clock');
  if (clk) clk.textContent = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  if (!lastState) return;
  const s = Math.max(0, Math.round((lastState.age_s || 0) + (performance.now() - recvAt) / 1000));
  $('ago').textContent = `updated ${s}s ago`;
}
tickClock();
setInterval(tickClock, 1000);

async function api(method, url, body) {
  const r = await fetch(url, { method, headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'overhead' }, body: body ? JSON.stringify(body) : undefined });
  const j = await r.json();
  if (!r.ok) throw new Error(j.error || 'Something went wrong');
  return j;
}
$('watch-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const err = $('form-error'); err.hidden = true;
  try {
    await api('POST', 'api/watch', { query: $('q').value, label: $('label').value });
    $('q').value = ''; $('label').value = '';
    const d = await (await fetch('api/state', { cache: 'no-store' })).json();
    recvAt = performance.now(); lastState = d;
    render(d); Sky.update(d, recvAt); Fpv.update(d, recvAt);
  } catch (ex) { err.textContent = ex.message; err.hidden = false; }
});
$('cards').addEventListener('click', async (e) => {
  const del = e.target.closest('button[data-id]');
  if (del) {
    await api('DELETE', `api/watch/${del.dataset.id}`);
    const d = await (await fetch('api/state', { cache: 'no-store' })).json();
    recvAt = performance.now(); lastState = d;
    render(d); Sky.update(d, recvAt); Fpv.update(d, recvAt);
    return;
  }
  const loc = e.target.closest('button[data-locate]');
  if (loc) { focusAircraftByHex(loc.dataset.locate); return; }
  const card = e.target.closest('article.card[data-hex]');
  if (card) focusAircraftByHex(card.dataset.hex);
});

// ---- drive time source (saved once on the server; secrets are write-only) ----
const driveDlg = $('drive-dlg');
const driveSrcName = { tomtom: 'TomTom', home_assistant: 'Home Assistant', osrm: 'OSRM', file: 'legacy drive.json' };
function driveGroups() {
  const p = $('dp').value;
  for (const g of driveDlg.querySelectorAll('.dgroup')) g.hidden = !g.dataset.for.split(' ').includes(p);
  $('dint-wrap').hidden = p === 'none';
}
function driveStatusText(c) {
  const s = c.status || {};
  if (c.provider === 'none') return s.source === 'file' ? 'Off. Still showing times from legacy drive.json until it stops.' : 'Off. The drive time is hidden.';
  const bits = [];
  if (s.last_success) bits.push(`Last update ${clock(s.last_success)} from ${driveSrcName[s.source] || s.source}.`);
  else bits.push('No update yet.');
  if (s.last_error) bits.push(`Last error: ${s.last_error}`);
  return bits.join(' ');
}
function fillDrive(c) {
  $('dp').value = c.provider;
  $('ha-url').value = c.ha.url || '';
  $('ha-tolls').value = c.ha.tolls_entity || '';
  $('ha-no').value = c.ha.no_tolls_entity || '';
  $('ha-token').value = ''; $('tt-key').value = '';
  $('ha-token').placeholder = c.ha.token_set ? `Saved${c.ha.token_last4 ? ' (…' + c.ha.token_last4 + ')' : ''}; blank keeps it` : 'Not set';
  $('tt-key').placeholder = c.tomtom.key_set ? `Saved${c.tomtom.key_last4 ? ' (…' + c.tomtom.key_last4 + ')' : ''}; blank keeps it` : 'Not set';
  $('o-lat').value = c.origin.lat; $('o-lon').value = c.origin.lon;
  $('d-lat').value = c.dest.lat; $('d-lon').value = c.dest.lon;
  $('d-int').value = c.interval_min;
  $('drive-status').textContent = driveStatusText(c);
  driveGroups();
}
async function loadDrive() {
  const r = await fetch('api/drive-config', { cache: 'no-store' });
  if (!r.ok) throw new Error('Could not load the drive settings');
  return r.json();
}
$('drive-open').addEventListener('click', async () => {
  try { fillDrive(await loadDrive()); } catch (ex) { $('drive-status').textContent = ex.message; }
  driveDlg.showModal();
});
$('drive-close').addEventListener('click', () => driveDlg.close());
driveDlg.addEventListener('click', (e) => { if (e.target === driveDlg) driveDlg.close(); });
$('dp').addEventListener('change', driveGroups);
$('drive-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const st = $('drive-status');
  const visible = [...driveDlg.querySelectorAll('input')].filter((i) => !i.closest('[hidden]'));
  const bad = visible.find((i) => !i.checkValidity());
  if (bad) { bad.reportValidity(); return; }
  const body = {
    provider: $('dp').value, interval_min: Number($('d-int').value) || 3,
    origin: { lat: Number($('o-lat').value), lon: Number($('o-lon').value) },
    dest: { lat: Number($('d-lat').value), lon: Number($('d-lon').value) },
    ha: { url: $('ha-url').value.trim(), tolls_entity: $('ha-tolls').value.trim(), no_tolls_entity: $('ha-no').value.trim() },
    tomtom: {},
  };
  if ($('ha-token').value.trim()) body.ha.token = $('ha-token').value.trim();
  if ($('tt-key').value.trim()) body.tomtom.key = $('tt-key').value.trim();
  st.textContent = 'Saving…';
  try {
    let c = await api('POST', 'api/drive-config', body);
    fillDrive(c);
    if (c.provider !== 'none') {
      st.textContent = 'Saved. Checking the source…';
      for (let i = 0; i < 6; i++) {
        await new Promise((r) => setTimeout(r, 1500));
        c = await loadDrive();
        if (c.status.provider === c.provider && c.status.last_attempt) break;
      }
      fillDrive(c);
    }
  } catch (ex) { st.textContent = ex.message; }
});

// ---- Sky Tonight news-style observatory briefing ----
const skyTimeParam = qs.get('skytime');
const skyNowDate = () => (skyTimeParam && !Number.isNaN(Date.parse(skyTimeParam)) ? new Date(skyTimeParam) : new Date());
const savedSkyGuide = localStorage.getItem('skyGuideOpen');
let skyGuideOpen = savedSkyGuide != null ? savedSkyGuide === '1' : innerWidth > 900;
let lastSkyGuideRender = 0;

const satGlyphSvg = (col) => `<svg viewBox="0 0 24 24" aria-hidden="true"><g transform="rotate(-24 12 12)" stroke="${col}" fill="${col}"><line x1="2" y1="12" x2="22" y2="12" stroke-width="1.8"/><rect x="2.5" y="7.5" width="4" height="9" rx="1"/><rect x="17.5" y="7.5" width="4" height="9" rx="1"/><circle cx="12" cy="12" r="2.7"/></g></svg>`;

function renderSatellitesOnMap() {
  if (!home || typeof SkySats === 'undefined' || qs.get('stars') === '0') return;
  if (satLayer) { map.removeLayer(satLayer); satLayer = null; }
  if (!satCatalog.length) return;
  const nowMs = skyNowDate().getTime();
  const obsE = SkySats.observerECEF(home.lat, home.lon, home.elev_m || 200);
  const metric = units === 'metric';
  let group = null;
  for (const sat of satCatalog) {
    const p = SkySats.propagateAt(sat, nowMs, obsE);
    if (!p || !p.aboveHorizon) continue;
    if (!group) group = L.layerGroup().addTo(map);
    const track = SkySats.groundTrack(sat, nowMs, home.lat, home.lon, home.elev_m || 200);
    if (track.length >= 2) {
      L.polyline(track, {
        color: p.color, weight: 2, opacity: p.sunlit ? 0.65 : 0.35,
        dashArray: '6 7', interactive: false,
      }).addTo(group);
    }
    const altTxt = metric ? `${Math.round(p.altKm)} km` : `${Math.round(p.altKm / 1.609344)} mi`;
    const spdTxt = metric ? `${Math.round(p.speedKms * 3600).toLocaleString('en-US')} km/h` : `${Math.round(p.speedKms * 2236.936).toLocaleString('en-US')} mph`;
    const html = `<div class="sat-mk">${satGlyphSvg(p.color)}<div class="sat-lbl">${esc(p.name)} · ${Math.round(p.el)}° up<small>${altTxt} · ${spdTxt}</small></div></div>`;
    L.marker([p.lat, p.lon], {
      icon: L.divIcon({ className: '', html, iconSize: [22, 22], iconAnchor: [11, 11] }),
      interactive: false, keyboard: false, zIndexOffset: 900,
    }).addTo(group);
  }
  satLayer = group;
}

async function fetchSatellites() {
  if (qs.get('stars') === '0' || typeof SkySats === 'undefined') return;
  try {
    const r = await fetch('api/satellites', { cache: 'no-store' });
    if (!r.ok) return;
    const d = await r.json();
    if (d && Array.isArray(d.satellites)) {
      satCatalog = d.satellites;
      Sky.setSatellites(satCatalog);
      Fpv.setSatellites(satCatalog);
      renderSatellitesOnMap();
      if (skyGuideOpen && !kiosk && (view === 'sky' || view === 'fpv')) renderSkyGuide(true);
    }
  } catch (_) {}
}

function renderSkyGuide(force) {
  if (typeof SkyAstro === 'undefined' || !home) return;
  const now = performance.now();
  if (!force && now - lastSkyGuideRender < 30000) return;
  lastSkyGuideRender = now;
  const dNow = skyNowDate();
  const snap = SkyAstro.skySnapshot(home.lat, home.lon, dNow);
  const bull = SkyAstro.buildBulletin(snap);
  const satItems = (typeof SkySats !== 'undefined' && satCatalog.length && qs.get('stars') !== '0')
    ? SkySats.buildPassItems(satCatalog, home.lat, home.lon, home.elev_m || 200, dNow, units)
    : [];
  const allItems = [...satItems, ...bull.items];
  $('sky-guide-sub').textContent = bull.headline;
  const root = $('sky-guide-list');
  const html = allItems.map((it) => {
    const aimTag = it.aimable ? `<span class="sg-aim">${view === 'fpv' ? 'Aim ↗' : 'Spot ↗'}</span>` : '';
    const attrs = it.aimable ? ` data-az="${it.az.toFixed(2)}" data-el="${it.el.toFixed(2)}" data-title="${esc(it.title)}"` : '';
    const tag = it.aimable ? 'button' : 'div';
    const typeAttr = it.aimable ? ' type="button"' : '';
    return `<${tag}${typeAttr} class="sg-item tone-${esc(it.tone)}${it.aimable ? ' aimable' : ''}" role="listitem"${attrs}><span class="sg-top"><span class="sg-badge">${esc(it.badge)}</span>${aimTag}</span><span class="sg-title">${esc(it.title)}</span><span class="sg-body">${esc(it.body)}</span></${tag}>`;
  }).join('');
  if (root._html !== html) { root.innerHTML = html; root._html = html; }
}

function syncSkyGuide() {
  const show = skyGuideOpen && !kiosk && (view === 'sky' || view === 'fpv');
  $('sky-guide').hidden = !show;
  $('toggle-sky-guide').setAttribute('aria-expanded', String(show));
  if (show) renderSkyGuide(true);
}

function setSkyGuideOpen(open, save) {
  skyGuideOpen = Boolean(open);
  if (save) localStorage.setItem('skyGuideOpen', skyGuideOpen ? '1' : '0');
  syncSkyGuide();
}

$('toggle-sky-guide').addEventListener('click', () => setSkyGuideOpen(!skyGuideOpen, true));
$('sky-guide-close').addEventListener('click', () => setSkyGuideOpen(false, true));
$('sky-guide-list').addEventListener('click', (e) => {
  const btn = e.target.closest('button.sg-item[data-az]');
  if (!btn) return;
  const az = Number(btn.dataset.az), el = Number(btn.dataset.el), title = btn.dataset.title || '';
  if (view === 'fpv') {
    Fpv.aimAt(az, Math.max(8, el), 72);
    Fpv.setHighlight(az, el, title);
  } else if (view === 'sky') {
    Sky.setHighlight(az, el, title);
  }
});
setInterval(() => {
  if (skyGuideOpen && !kiosk && (view === 'sky' || view === 'fpv')) renderSkyGuide(false);
}, 30000);

setView(view, false);
setRadar(radarOn, false);
Sky.setOnPick(openDetail);
Fpv.setOnPick(openDetail);
Sky.setRadius(radiusMi);
Fpv.setRadius(radiusMi);
requestAnimationFrame(frame);
syncWakeLock();
fetchMeta().then(() => { poll(); startStream(); fetchSatellites(); });
setInterval(fetchMeta, 180000);
setInterval(fetchSatellites, 21600000);
