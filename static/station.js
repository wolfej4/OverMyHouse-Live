'use strict';
// Multi-location gateway helper. When this page is served by gateway.py under /at/<lat>,<lon>[,HUB]/,
// show which place is being viewed and a link back to the location picker. Does nothing when the app
// runs standalone (served at /), so the upstream single-home setup is unchanged.
(function () {
  const m = location.pathname.match(/\/at\/([^/]+)\/$/);
  const chip = document.getElementById('hud-place');
  if (!m || !chip) return;
  const id = decodeURIComponent(m[1]);
  // Drive-time sources hold personal API keys, so the shared gateway disables them: hide their controls.
  for (const el of [document.getElementById('drive-open'), (document.getElementById('t-tolls') || {}).closest?.('.row')]) {
    if (el) el.style.display = 'none';
  }
  chip.href = '../../?from=' + encodeURIComponent(id);
  const render = (label) => {
    chip.textContent = '';
    const pin = document.createElement('span');
    pin.textContent = '◉ ' + label;
    const ch = document.createElement('span');
    ch.className = 'hp-change';
    ch.textContent = 'Change';
    chip.append(pin, ch);
    chip.title = 'Viewing ' + label + '. Pick a different location';
    chip.hidden = false;
    document.title = label + ' · OverMyHouse';
  };
  render(id.split(',').slice(0, 2).join(', '));
  fetch('../../_gw/station/' + encodeURIComponent(id), { cache: 'no-store' })
    .then((r) => (r.ok ? r.json() : null))
    .then((d) => {
      if (!d || !d.label) return;
      render(d.label);
      try {   // remember for the picker's "recent places" list (per-browser only)
        const key = 'omh-recent';
        const list = JSON.parse(localStorage.getItem(key) || '[]').filter((x) => x && x.id !== d.id);
        list.unshift({ id: d.id, label: d.label, t: Date.now() });
        localStorage.setItem(key, JSON.stringify(list.slice(0, 8)));
      } catch (_) { /* storage blocked: fine */ }
    })
    .catch(() => {});
})();
