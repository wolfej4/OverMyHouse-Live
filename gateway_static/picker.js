'use strict';
/* Location picker for the OverMyHouse multi-location gateway. */
(function () {
  const $ = (id) => document.getElementById(id);
  let cfg = { title: 'OverMyHouse', geocoder: true, decimals: 2 };
  let chosen = null;   // { lat, lon, label }
  let pin = null, ring = null;

  const map = L.map('pick-map', { worldCopyJump: true, zoomControl: true, attributionControl: true })
    .setView([25, -40], 3);
  map.zoomControl.setPosition('bottomright');
  L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 16, referrerPolicy: 'origin', className: 'dark-tiles',
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a>',
  }).addTo(map);

  const round = (v) => Number(v.toFixed(cfg.decimals));
  const fmt = (v) => v.toFixed(cfg.decimals);
  const coordRe = /^\s*(-?\d{1,2}(?:\.\d+)?)\s*[,\s]\s*(-?\d{1,3}(?:\.\d+)?)\s*$/;

  function say(text, err) {
    const m = $('msg');
    m.textContent = text || '';
    m.className = err ? 'err' : '';
    m.hidden = !text;
  }

  function stationId(lat, lon, hub) {
    return `${fmt(lat)},${fmt(lon)}` + (hub && hub !== 'auto' ? `,${hub}` : '');
  }

  async function loadAirports(lat, lon) {
    const sel = $('hub');
    sel.innerHTML = '';
    const add = (value, text) => { const o = document.createElement('option'); o.value = value; o.textContent = text; sel.append(o); };
    try {
      const d = await (await fetch(`/_gw/airports?lat=${lat}&lon=${lon}`)).json();
      const near = d.airports || [];
      const auto = near.find((a) => a.code === d.auto);
      add('auto', auto ? `Auto: nearest major airport (${auto.code}, ${Math.round(auto.d_mi)} mi)` : 'Auto: none within range (sky only)');
      for (const a of near) add(a.code, `${a.code} · ${a.name} · ${Math.round(a.d_mi)} mi`);
      add('none', 'None (just the sky over me)');
    } catch (_) {
      add('auto', 'Auto: nearest major airport');
      add('none', 'None (just the sky over me)');
    }
  }

  function choose(lat, lon, label, zoom) {
    lat = Math.max(-89.9, Math.min(89.9, lat));
    lon = ((lon + 540) % 360) - 180;
    chosen = { lat: round(lat), lon: round(lon), label: label || null };
    const ll = [chosen.lat, chosen.lon];
    if (!pin) {
      ring = L.circle(ll, { radius: 5633, color: '#4dffb0', weight: 1, fillOpacity: .05, interactive: false }).addTo(map);
      pin = L.circleMarker(ll, { radius: 7, color: '#4dffb0', weight: 3, fillColor: '#03050a', fillOpacity: 1, className: 'pin-pulse' }).addTo(map);
    } else {
      pin.setLatLng(ll);
      ring.setLatLng(ll);
    }
    if (zoom) map.flyTo(ll, Math.max(map.getZoom(), zoom), { duration: .8 });
    $('chosen-label').textContent = label || 'Dropped pin';
    $('chosen-coords').textContent = `${fmt(chosen.lat)}°, ${fmt(chosen.lon)}°`;
    $('chosen').hidden = false;
    $('results').hidden = true;
    say('');
    loadAirports(chosen.lat, chosen.lon);
  }

  map.on('click', (e) => choose(e.latlng.lat, e.latlng.lng, null, 0));

  $('search-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const q = $('q').value.trim();
    if (!q) return;
    const m = q.match(coordRe);
    if (m) {
      const lat = Number(m[1]), lon = Number(m[2]);
      if (Math.abs(lat) > 90 || Math.abs(lon) > 180) return say('Latitude must be -90 to 90 and longitude -180 to 180.', true);
      return choose(lat, lon, null, 10);
    }
    if (!cfg.geocoder) return say('Place search is turned off here. Enter coordinates like 30.76, -86.57.', true);
    $('search-btn').disabled = true;
    say('Searching…');
    try {
      const r = await fetch(`/_gw/geocode?q=${encodeURIComponent(q)}`);
      const d = await r.json();
      const list = $('results');
      list.innerHTML = '';
      const res = d.results || [];
      if (!res.length) { say('No matches. Try a city name, or paste coordinates.', true); return; }
      say('');
      if (res.length === 1) return choose(res[0].lat, res[0].lon, res[0].label, 10);
      for (const it of res) {
        const li = document.createElement('li');
        const b = document.createElement('button');
        b.type = 'button';
        b.textContent = it.label;
        const s = document.createElement('small');
        s.textContent = it.detail;
        b.append(s);
        b.addEventListener('click', () => choose(it.lat, it.lon, it.label, 10));
        li.append(b);
        list.append(li);
      }
      list.hidden = false;
    } catch (_) {
      say('Search is unavailable right now. Coordinates still work.', true);
    } finally {
      $('search-btn').disabled = false;
    }
  });

  $('locate-btn').addEventListener('click', () => {
    if (!('geolocation' in navigator)) return say('This browser cannot share its location.', true);
    if (!window.isSecureContext) return say('Your browser only shares location over HTTPS. Search or click the map instead.', true);
    $('locate-btn').disabled = true;
    say('Asking your browser for your location…');
    navigator.geolocation.getCurrentPosition((p) => {
      $('locate-btn').disabled = false;
      choose(p.coords.latitude, p.coords.longitude, 'My location', 10);
    }, (err) => {
      $('locate-btn').disabled = false;
      say(err.code === 1 ? 'Location permission was denied. Search or click the map instead.' : 'Could not get your location.', true);
    }, { enableHighAccuracy: false, timeout: 12000, maximumAge: 600000 });
  });

  $('go-btn').addEventListener('click', () => {
    if (!chosen) return;
    $('go-btn').disabled = true;
    $('go-btn').textContent = 'Spinning up your sky…';
    location.href = `/at/${stationId(chosen.lat, chosen.lon, $('hub').value)}/`;
  });
  window.addEventListener('pageshow', () => { $('go-btn').disabled = false; $('go-btn').textContent = 'Show me the sky ›'; });

  function showRecent() {
    let list = [];
    try { list = JSON.parse(localStorage.getItem('omh-recent') || '[]'); } catch (_) { /* blocked */ }
    list = list.filter((x) => x && typeof x.id === 'string' && /^[-\d.,A-Za-z]+$/.test(x.id));
    if (!list.length) return;
    const ul = $('recent');
    ul.innerHTML = '';
    for (const it of list) {
      const li = document.createElement('li');
      const a = document.createElement('a');
      a.href = `/at/${it.id}/`;
      a.textContent = it.label || it.id;
      const s = document.createElement('small');
      s.textContent = it.id.split(',').slice(0, 2).join(', ') + (it.id.split(',')[2] ? ` · ${it.id.split(',')[2]}` : '');
      a.append(s);
      li.append(a);
      ul.append(li);
    }
    $('recent-wrap').hidden = false;
  }

  async function init() {
    try { cfg = { ...cfg, ...(await (await fetch('/_gw/config')).json()) }; } catch (_) { /* defaults */ }
    if (cfg.title) { $('site-title').textContent = cfg.title; document.title = `${cfg.title} · What's over you right now?`; }
    if (!cfg.geocoder) { $('q').placeholder = 'Latitude, longitude (e.g. 30.76, -86.57)'; $('search-btn').textContent = 'Go'; }
    if (cfg.decimals !== 2) $('privacy-hint').textContent = `Coordinates are rounded to ${cfg.decimals} decimal places. Anyone who picks a spot that close shares the same live view.`;
    if (cfg.max_stations) $('capacity').textContent = `${cfg.stations || 0} of ${cfg.max_stations} live views running`;
    showRecent();
    const from = new URLSearchParams(location.search).get('from');
    const m = from && from.match(/^(-?\d{1,2}(?:\.\d+)?),(-?\d{1,3}(?:\.\d+)?)/);
    if (m) {
      choose(Number(m[1]), Number(m[2]), null, 9);
      fetch(`/_gw/station/${encodeURIComponent(from)}`).then((r) => r.ok ? r.json() : null).then((d) => {
        if (d && d.label) { chosen.label = d.label; $('chosen-label').textContent = d.label; }
      }).catch(() => {});
    }
  }
  init();
})();
