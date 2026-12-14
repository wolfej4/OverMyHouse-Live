<div align="center">

# 🌌 OverMyHouse

**Live Flight Radar, Weather & Sky Observatory — right over your house, with zero hardware required.**

[![License: MIT](https://img.shields.io/badge/License-MIT-5ec8ff.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Backend-Python%20Stdlib%20Only-4dffb0.svg)](server.py)
[![Frontend](https://img.shields.io/badge/Frontend-Zero--Build%20HTML%2FCSS%2FJS-ffb347.svg)](static/)
[![Docker](https://img.shields.io/badge/Docker-amd64%20%7C%20arm64%20%C2%B7%20%3C100MB%20RAM-c4a3ff.svg)](Dockerfile)

*A dark-console flight radar map, ceiling projector view, 3D backyard AR viewer, global live storm radar, ISS/Tiangong/Hubble satellite pass tracker, private-jet owner lookup, airport pickup countdown, and real-time sky observatory — all inside one hardened read-only container.*

</div>

---

## 🌍 Multi-Location Web Service (this fork)

This fork adds an optional **gateway** that turns OverMyHouse into a public web service: visitors search for a place, tap **Use my location**, or click a map, then get their own live view at a shareable URL such as `/at/30.76,-86.57/`.

**How it works.** `gateway.py` (stdlib-only, like the rest of the app) serves the location picker and runs a separate copy of the unmodified `server.py` for each location people ask for, proxying to it (Server-Sent Events included). A location starts on first visit and stops `STATION_IDLE_SEC` after its last viewer leaves, so an idle server makes no feed requests. Route, owner and satellite lookups go in one shared cache. Coordinates are rounded to `COORD_DECIMALS` (about 1 km by default), so nearby visitors share one location and one set of feed polls. The nearest major airport within `HUB_AUTO_MI` becomes the home airport automatically, and visitors can pick another one or none. Ground elevation comes from Open-Meteo and place names from OpenStreetMap Nominatim.

### Deploy with Dockhand
1. **Stacks → Create → Git stack**, repository `https://github.com/wolfej4/OverMyHouse-Live`, branch `main`, compose path **`compose.web.yaml`**.
2. Add stack variables as needed (all optional): `HOST_PORT` (default `8795`), `GEOCODER_EMAIL`, `ADSB_LOL_API_KEY`, `MAX_STATIONS`, `SITE_TITLE`.
3. Deploy. Dockhand builds the image from this repo, and data lives in the `overmyhouse-web-data` volume.
4. Put it behind your reverse proxy (Pangolin/Traefik works; the event stream needs no special settings). **Use my location** only works over HTTPS.

Plain Docker: `docker compose -f compose.web.yaml up -d --build`. Local Python: `DATA_DIR=./data python3 gateway.py`.

### Gateway settings
| Variable | Default | What it does |
| :--- | :--- | :--- |
| `MAX_STATIONS` | `8` | Live locations at once (about 35 MB RAM each). When all are busy, the least recently used idle location makes room; otherwise visitors see a friendly "busy" page. |
| `STATION_IDLE_SEC` | `600` | Stop a location this long after its last viewer leaves. |
| `STATION_EDITS` | `0` | `0` = read-only locations (recommended for public use). `1` = visitors can edit the watch list and room rotation of a location they share. Drive-time sources (TomTom / Home Assistant keys) are **always** blocked on the gateway. |
| `COORD_DECIMALS` | `2` | Coordinate rounding (2 ≈ 1.1 km). |
| `HUB_AUTO_MI` | `60` | Radius for the automatic home airport. |
| `SPAWN_LIMIT_PER_IP` | `6` | New locations one visitor can start per 10 minutes. |
| `TRUST_PROXY` | `1` in compose | Use `X-Forwarded-For` / `X-Forwarded-Host` from your reverse proxy. Set `0` if the port is exposed directly. |
| `STATION_DATA_TTL_DAYS` | `30` | Delete saved data for locations nobody has opened in this many days (`0` = never). |
| `GEOCODER` / `GEOCODER_EMAIL` | `nominatim` / — | Place search via OpenStreetMap Nominatim (≤1 request/s, cached for 24 h). `off` = coordinates only. |
| `ELEVATION` | `open-meteo` | Look up ground elevation for each new location (`off` to skip). |
| `ADSB_LOL_API_KEY` / `ADSB_LOL_API_KEY_FILE` | — | Optional adsb.lol key, as a variable or a Docker secret file. Strongly recommended for a public site. |
| `LOCAL_ADSB_URL`, `LOCAL_ADSB_LAT`, `LOCAL_ADSB_LON`, `LOCAL_ADSB_RANGE_MI` | —, —, —, `40` | Use your own receiver's `aircraft.json` for locations within range of it. |
| `UNITS`, `RADAR_PROVIDER`, `POLL_SEC`, `FETCH_RADIUS_MI`, `DEFAULT_RADIUS_MI`, `OVERHEAD_RADIUS_MI`, `TZ` | as upstream | Passed through to every location. |

Gateway endpoints: `/` (picker), `/at/<lat>,<lon>[,<AIRPORT>|,none]/` (live view; all the usual URL parameters such as `?view=sky&kiosk=1` work), `/healthz` (counts only, never anyone's coordinates).

**Be a good citizen.** Every active location polls the free community ADS-B feeds about every 10 s while someone is watching. Keep `MAX_STATIONS` modest, set an adsb.lol key, and see the etiquette section below.

**Keeping up with upstream.** The single-home app is unchanged apart from small hooks: relative asset URLs, `CACHE_DIR`, `BIND_HOST`, a merge-on-save shared cache, and a `station.js` place chip that does nothing when the app runs standalone. So `git fetch upstream && git merge upstream/main` should apply cleanly. `docker-compose.yml` still runs the original single-home mode.

---

## 📸 Views at a Glance

### 1. Ceiling View & Live Sky Observatory (`1`)
*True WGS84 zenith projection (house = center, horizon = rim) combining live aircraft trails with real-time constellations, bright planets, Moon phase, active meteor shower radiants, **live ISS / Tiangong / Hubble orbital arcs**, and a clickable **Sky Tonight** briefing.*

![OverMyHouse Sky Observatory View](docs/screenshots/sky-observatory.png)

### 2. Radar Map, Global Weather & Airport Pickup Cards (`3`)
*Dark-tuned OpenStreetMap radar with live **Global RainViewer** & **US NWS NEXRAD** storm cells (`W`), altitude-colored trails, traffic filter pills (`All`, `<HUB>`, `Heavy`, `Private`, `GA & Heli`, `Military`), Metric/Imperial unit toggle, private jet & military badges (`PVT` / `MIL`) with registered owners, and live "Leave by" pickup countdowns.*

![OverMyHouse Map and Weather Radar View](docs/screenshots/map.png)

### 3. 3D Backyard View & Phone Compass / AR (`2`)
*Stand in the yard and look around in true perspective — aviation HUD heading tape, elevation arcs, click-to-aim at any watched flight, planet, meteor shower radiant, or **ISS / Tiangong / Hubble** pass, plus mobile Compass / AR mode (`DeviceOrientationEvent`).*

![OverMyHouse 3D Backyard View](docs/screenshots/3d-yard.png)

---

## 💡 Why OverMyHouse?

Most self-hosted flight trackers require an RTL-SDR USB dongle and antenna just to start, and focus strictly on 2D ATC tables. **OverMyHouse (`OverMyHouse-Live`)** is built for your living room, wall/ceiling projector, or backyard phone:

- **Zero hardware needed** — drop in your `HOME_LAT` & `HOME_LON` (plus any 3-letter airport code like `JFK`, `LHR`, `HND`, `BOM`, or `SYD` from 1,150+ built-in world airports) and go. Uses free public ADS-B feeds, or points directly at your own home RTL-SDR receiver (`LOCAL_ADSB_URL`).
- **Planes + Storms + Satellites + Cosmos in one place** — track what just flew over your roof, see incoming global rain cells, look up who owns that private jet, catch tonight's visible **ISS / Tiangong / Hubble** passes, and spot bright planets, constellations, and meteor showers.
- **Airport pickup co-pilot** — watch a friend's flight (`EK201`, `AA1234`, tail number, or ICAO hex) and get a live **"Leave by HH:MM"** countdown combining flight ETA, real-time traffic drive time, and domestic/international baggage buffer.
- **Global & metric-friendly** — works anywhere on Earth with one-setting airport lookup, auto-switching Global RainViewer / US NEXRAD weather radar, live **Imperial / Metric** unit switching, and automatic local timezone formatting.
- **Tiny & hardened** — zero third-party Python dependencies, zero JS build step, self-hosted fonts, ~30 MB RAM, non-root `uid 1000`, `read_only: true`, `cap_drop: [ALL]`, strict CSP, Sigstore build provenance & SBOM attestations, and automatic idle pausing when no browser is open.

---

## 🚀 30-Second Quick Start

### Option A: Docker Compose (Recommended)
```sh
git clone https://github.com/jashsanghvi9/OverMyHouse-Live.git
cd OverMyHouse-Live
cp .env.example .env
# Edit .env and set HOME_LAT, HOME_LON (and optional HOME_AIRPORT_*)
docker compose up -d
```
Open **`http://localhost:8795`**.

### Option B: Docker One-Liner (Pre-built GHCR Image)
```sh
docker run -d --name overmyhouse --restart unless-stopped \
  -p 8795:8080 \
  -e HOME_LAT=40.7128 -e HOME_LON=-74.0060 \
  -e HOME_AIRPORT_CODE=JFK \
  -v ./data:/data \
  --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges:true --memory 100m \
  ghcr.io/jashsanghvi9/overmyhouse-live:1.2.0
```

### Option C: Unraid (Community Applications)
Install **OverMyHouse** directly from **Unraid Community Applications** (template at [`templates/overmyhouse-live.xml`](templates/overmyhouse-live.xml) and [`ca_profile.xml`](ca_profile.xml)). Set `HOME_LAT`, `HOME_LON`, and optional `HOME_AIRPORT_CODE` (e.g. `JFK`, `LHR`, `SYD`), map `/mnt/user/appdata/overmyhouse-live` → `/data` (owned by `1000:1000`), and start the container.

### Option D: Local Python (No Docker Needed)
Requires Python 3.10+ (stdlib only — zero `pip install`):
```sh
HOME_LAT=40.7128 HOME_LON=-74.0060 HOME_AIRPORT_CODE=JFK \
  DATA_DIR=./data PORT=8080 python3 server.py
```

---

## ✨ Full Feature Breakdown

| Category | What's Built In |
| :--- | :--- |
| **3 Live Views** | **Map** (dark OSM + range rings + full selected flight path + runway flow), **Ceiling View** (projector-ready zenith view with room rotation), **3D Yard** (true perspective HUD + phone Compass/AR) |
| **Live Weather** | Toggleable **Global RainViewer** & **US NWS NEXRAD** storm/rain radar overlay (`W`, 5-min auto-refresh, live provider switch) + automatic nearby **METAR** weather badges & wind-based runway flow |
| **Sky Observatory** | Pure-JS real-time **Sun**, **Moon** (+ phase illumination), **5 bright planets** (Mercury–Saturn), **10 constellations** & spectral stars, **10 annual meteor showers**, **live ISS / Tiangong / Hubble passes** with orbital sky arcs & Earth-shadow visibility, dynamic twilight tinting, and clickable **Sky Tonight** briefing (`S`) |
| **Global Setup & Units** | Built-in **1,150+ world airport catalog** (just set `HOME_AIRPORT_CODE=LHR` or leave blank for pure overhead sky mode) + live **Imperial / Metric** toggle (`ft/mi/kt/°F` ↔ `m/km/km/h/°C`) |
| **Traffic Filters** | Live filter chips (`All`, `<HUB>`, `Heavy`, `Private`, `GA & Heli`, `Military`) synced across all 3 views; watched, selected, and emergency (`7700`/`7600`/`7500`) aircraft always stay visible |
| **Owner & Route Intel** | Automatic background registered-owner lookup for private jets (`PVT`), helicopters, GA, military (`MIL`), and overhead passes (30-day cache + trustee detection), plus origin→destination routes & plain-English airline/aircraft names |
| **Pickup & History** | Server-synced **Watched Flights** with live **"Leave by"** countdowns (TomTom, Home Assistant, or free OSRM drive times) + rolling 30-min **Recently Overhead (`O`)** pass log |
| **Kiosk & PWA** | Installable PWA, Screen Wake Lock, ±3 px OLED anti-burn-in shift, `?flip=x/y/xy` projector mirroring, and `READ_ONLY=1` lock mode |

---

## ⚙️ Configuration & Reference

<details>
<summary><strong>Environment Variables (<code>.env</code>)</strong></summary>

See [`.env.example`](.env.example) for a copy-paste template.

| Variable | Default | Description |
| :--- | :--- | :--- |
| `HOME_LAT`, `HOME_LON` | *(required)* | Your home latitude and longitude (decimal degrees). |
| `HOME_ELEV_M` | `200` | Home ground elevation in meters (improves Ceiling View & 3D Yard horizon angles). |
| `HOME_AIRPORT_CODE` | *(optional)* | IATA or ICAO code of your city's main airport (e.g. `JFK`, `LHR`, `ORD`, `HND`, `BOM`, `SYD`). Auto-fills coordinates, name, and runway heading for **1,150+ global airports**, or set `none` / leave blank for pure home mode. |
| `HOME_AIRPORT_LAT`, `HOME_AIRPORT_LON` | *(auto)* | Optional coordinate overrides (only needed for small unlisted regional fields). |
| `HOME_AIRPORT_NAME` | *(auto)* | Optional display name override for your home airport. |
| `HOME_AIRPORT_RUNWAY_HDG` | *(auto)* | Optional primary runway heading override (`0`–`359`) for wind-based flow & extended approach corridors. |
| `METAR_STATIONS` | *(auto)* | Comma-separated ICAO weather station IDs (e.g. `KJFK,KLGA`). Auto-discovers nearby stations around `HOME_LAT`/`HOME_LON` when unset. |
| `DEFAULT_RADIUS_MI` / `FETCH_RADIUS_MI` | `25` / `70` | Default display radius and upstream ADS-B fetch radius (miles). |
| `OVERHEAD_RADIUS_MI` / `OVERHEAD_TTL_SEC` | `3.5` / `1800` | Radius (miles) and retention window (seconds) for the Recently Overhead log. |
| `POLL_SEC` / `POLL_MAX_SEC` | `10` (`2` local) / `30` | Shared ADS-B poll interval (gentle 10s default on public feeds, 2s with `LOCAL_ADSB_URL`; backs off on HTTP 429 and pauses automatically when idle). |
| `ADSB_LOL_API_KEY` | — | Optional `adsb.lol` feeder or ad-hoc API key (sent as `x-api-key` only to `api.adsb.lol` for higher daily quotas). |
| `LOCAL_ADSB_URL` | — | Optional home RTL-SDR receiver URL (`readsb` / `tar1090` / `ultrafeeder` / `piaware` `aircraft.json`). Automatically enables fast 2s local polling. |
| `LOCAL_ADSB_ONLY` | `0` | Set to `1` with `LOCAL_ADSB_URL` to disable fallback to public feeds (100% local ADS-B reception). |
| `UNITS` | `imperial` | Default display units: `imperial` (`ft`, `mi`, `kt`, `°F`) or `metric` (`m`, `km`, `km/h`, `°C`). Also toggleable live in **Controls**. |
| `RADAR_PROVIDER` | `auto` | Weather radar tiles: `auto` (US NWS NEXRAD inside US coverage, Global **RainViewer** worldwide), `rainviewer`, or `nexrad`. Also switchable live in **Controls**. |
| `READ_ONLY` | `0` | Set to `1` to block all `POST`/`DELETE` mutations and hide edit controls (ideal for shared/public kiosks). |
| `HA_PUSH`, `HA_URL`, `HA_TOKEN` | off (`0`) | Optional: push watched flight state to Home Assistant `sensor.watched_flight_status`. |

</details>

<details>
<summary><strong>Keyboard Shortcuts</strong></summary>

| Key | Action |
| :--- | :--- |
| `1` / `2` / `3` | Switch view: **Ceiling View** / **3D Yard** / **Map** |
| `W` | Toggle live **weather radar** (RainViewer / NWS NEXRAD, Map view) |
| `S` | Toggle **Sky Tonight** observatory briefing (Ceiling View / 3D Yard) |
| `H` | Collapse or expand **Controls** |
| `O` | Toggle **Recently Overhead** pass log |
| `F` | Toggle **Full screen** (with Wake Lock) |
| `R` | Reset **3D Yard** camera / re-fit **Map** radius |
| `Esc` | Clear selected flight path or close modal |

</details>

<details>
<summary><strong>Kiosk, Projector & Preview URL Parameters</strong></summary>

| Parameter | Example | Purpose |
| :--- | :--- | :--- |
| `view` | `?view=sky` | Start in `map`, `sky`, or `fpv` (3D Yard). Defaults to `sky` in kiosk mode. |
| `kiosk` | `?kiosk=1` | Hides controls & cursor, enlarges labels, enables Wake Lock & ±3 px anti-burn-in shift. |
| `flip` | `?flip=x` / `y` / `xy` | Mirrors display for ceiling or rear projection. |
| `r` | `?r=25` | Initial map radius in miles (`10`–`70`). |
| `units` | `?units=metric` | Overrides display units (`imperial` or `metric`) for kiosk/bookmarks. |
| `rot` | `?rot=90` | Overrides room rotation (degrees clockwise) for Ceiling View. |
| `stars` | `?stars=0` | Disables celestial overlay (stars, planets, constellations, meteor radiants). |
| `skytime` | `?skytime=2026-12-14T03:00:00Z` | Preview the Sky Observatory at any UTC timestamp. |
| `follow` | `?follow=0` | Disables automatic map zoom-out for distant watched flights. |
| `compass` | `?compass=1` | Forces the 3D Yard Compass chip to show on desktop browsers for testing. |

</details>

<details>
<summary><strong>Using Your Own Home RTL-SDR Receiver (Offline Local ADS-B)</strong></summary>

Already running `ultrafeeder`, `readsb`, `tar1090`, or `piaware` / `dump1090-fa` on a Raspberry Pi or Unraid? Point OverMyHouse straight at your receiver's `aircraft.json` endpoint:

- **ultrafeeder / readsb (Docker):** `LOCAL_ADSB_URL=http://ultrafeeder:80/data/aircraft.json`
- **tar1090:** `LOCAL_ADSB_URL=http://<receiver-ip>/tar1090/data/aircraft.json`
- **PiAware / dump1090-fa:** `LOCAL_ADSB_URL=http://<receiver-ip>:8080/data/aircraft.json`

When `LOCAL_ADSB_URL` is set, OverMyHouse automatically switches to a snappy **2 s** local poll interval and displays live RSSI signal strength. Add `LOCAL_ADSB_ONLY=1` if you never want it to fall back to public feeds.

</details>

<details>
<summary><strong>Drive Time Source (Airport Pickup "Leave By" Countdown)</strong></summary>

Open **Controls → Drive time source** in the UI to pick a source once (saved in `data/drive_config.json` with mode `0600`; tokens/keys are write-only and never returned by any endpoint):
- **TomTom** *(recommended)* — live traffic with & without tolls (free tier: 20,000 req/month; refreshes pause after 30 min idle).
- **Home Assistant** — reads two existing sensor entity IDs (e.g. Waze Travel Time).
- **OSRM** — free keyless public routing estimate (no live traffic).

</details>

---

## 🔒 Security & Good-Citizen Etiquette

- **Designed for private self-hosting** (LAN, Tailscale/VPN, or behind an authenticated reverse proxy such as Authelia, Authentik, or Cloudflare Access). Enable `READ_ONLY=1` for shared or unauthenticated wall displays.
- **Verified supply chain & disclosure:** Published GHCR images include Sigstore build provenance and SPDX SBOM attestations — see [`SECURITY.md`](SECURITY.md) for `gh attestation verify` commands and vulnerability reporting, and [`ROADMAP.md`](ROADMAP.md) for upcoming features.
- **Respect community aviation feeds & ODbL attribution:** OverMyHouse queries free community-run services (`adsb.lol` under [ODbL 1.0](https://opendatacommons.org/licenses/odbl/), `adsb.fi`, `airplanes.live`, `adsbdb.com`, `hexdb.io`, `aviationweather.gov`, `celestrak.org`, OpenStreetMap, RainViewer, Iowa Environmental Mesonet). It uses a gentle 10 s shared poll across all open tabs (with 30 fps client dead-reckoning), backs off on HTTP 429, pauses automatically when idle, and caches routes (6 h), satellite orbital elements (12 h), and aircraft owners (30 d). If you run 24/7, set `ADSB_LOL_API_KEY` (free feeder/ad-hoc key) or point `LOCAL_ADSB_URL` at your own RTL-SDR receiver.

---

## 🧪 Running Tests Locally

```sh
for f in static/*.js; do node --check "$f"; done
for t in tests/*.test.js; do node "$t"; done
python3 tests/routes.test.py
python3 tests/server.test.py
```

---

## 📜 License & Credits

Released under the **MIT License** — see [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE) for bundled library licenses (Leaflet, IBM Plex Mono, Big Shoulders Display) and live data attributions.
