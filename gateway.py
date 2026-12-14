"""OverMyHouse multi-location gateway.

Turns the single-home OverMyHouse server into a web service anyone can use: visitors pick a spot on
Earth on a landing page and get a live view at /at/<lat>,<lon>[,<AIRPORT>]/.

How it works: every location ("station") runs its own unmodified `server.py` child process on a
loopback port with HOME_LAT/HOME_LON set, and this gateway reverse-proxies to it (including the
Server-Sent Events stream). Stations start on first visit and stop after STATION_IDLE_SEC with no
viewers, so an idle gateway costs almost nothing and never polls the public ADS-B feeds.
Route, owner and satellite lookups are shared by every station through one CACHE_DIR.

Stdlib only, like the rest of the project.
"""
import hashlib, html, json, math, os, re, shutil, signal, socket, subprocess, sys, threading, time
import http.client, urllib.error, urllib.parse, urllib.request
from collections import OrderedDict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_DIR = Path(__file__).parent
APP_STATIC = APP_DIR / "static"
GW_STATIC = APP_DIR / "gateway_static"


def _env(name, default=""):
    return os.environ.get(name, default).strip()


def _env_bool(name, default="0"):
    return _env(name, default).lower() in ("1", "true", "yes", "on")


def _env_secret(name):
    """Read NAME, or NAME_FILE (Docker secret at /run/secrets/...), whichever is set."""
    path = _env(name + "_FILE")
    if path:
        try:
            return Path(path).read_text("utf-8").strip()
        except OSError as e:
            print(f"gateway: cannot read {name}_FILE ({type(e).__name__}); ignoring", flush=True)
    return _env(name)


PORT = int(_env("PORT", "8080"))
DATA_DIR = Path(_env("DATA_DIR", "/data"))
STATIONS_DIR = DATA_DIR / "stations"
CACHE_DIR = DATA_DIR / "cache"
SITE_TITLE = _env("SITE_TITLE", "OverMyHouse")[:60]
MAX_STATIONS = max(1, int(_env("MAX_STATIONS", "8")))
STATION_IDLE_SEC = max(60.0, float(_env("STATION_IDLE_SEC", "600")))
STATION_START_TIMEOUT = float(_env("STATION_START_TIMEOUT", "15"))
STATION_DATA_TTL_DAYS = float(_env("STATION_DATA_TTL_DAYS", "30"))
COORD_DECIMALS = min(4, max(1, int(_env("COORD_DECIMALS", "2"))))   # 2 ≈ 1 km: nearby visitors share a station
STATION_EDITS = _env_bool("STATION_EDITS")       # 0 = read-only stations (no watch list / settings writes)
HUB_AUTO_MI = float(_env("HUB_AUTO_MI", "60"))
TRUST_PROXY = _env_bool("TRUST_PROXY")           # trust X-Forwarded-For (set when behind Pangolin/Traefik)
SPAWN_LIMIT = int(_env("SPAWN_LIMIT_PER_IP", "6"))   # new stations one visitor may start per 10 minutes
GEOCODER = _env("GEOCODER", "nominatim").lower()     # nominatim | off
NOMINATIM_URL = _env("NOMINATIM_URL", "https://nominatim.openstreetmap.org").rstrip("/")
GEOCODER_EMAIL = _env("GEOCODER_EMAIL")
ELEVATION = _env("ELEVATION", "open-meteo").lower()  # open-meteo | off
LOCAL_ADSB_URL = _env("LOCAL_ADSB_URL")
LOCAL_ADSB_LAT = float(_env("LOCAL_ADSB_LAT", "nan") or "nan")
LOCAL_ADSB_LON = float(_env("LOCAL_ADSB_LON", "nan") or "nan")
LOCAL_ADSB_RANGE_MI = float(_env("LOCAL_ADSB_RANGE_MI", "40"))
UA = _env("APP_USER_AGENT", "overmyhouse-web/1.0 (self-hosted multi-location sky observatory)")
if GEOCODER_EMAIL and GEOCODER_EMAIL not in UA:
    UA = f"{UA} contact:{GEOCODER_EMAIL}"

# Settings handed straight through to every station's server.py.
PASSTHROUGH = ("POLL_SEC", "POLL_MAX_SEC", "FETCH_RADIUS_MI", "DEFAULT_RADIUS_MI", "OVERHEAD_RADIUS_MI",
               "OVERHEAD_TTL_SEC", "UNITS", "RADAR_PROVIDER", "SSE_MAX_CLIENTS", "TZ", "APP_USER_AGENT",
               "ROUTE_MEM_MAX", "OWNER_MEM_MAX", "LOCAL_ADSB_ONLY")
ADSB_LOL_API_KEY = _env_secret("ADSB_LOL_API_KEY")

ID_RE = re.compile(r"(-?\d{1,2}(?:\.\d+)?),(-?\d{1,3}(?:\.\d+)?)(?:,([A-Za-z0-9]{3,4}|none|auto))?")
START = time.time()


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), "gateway:", msg, flush=True)


def haversine_mi(la1, lo1, la2, lo2):
    p1, p2 = math.radians(la1), math.radians(la2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lo2 - lo1) / 2) ** 2
    return 3958.8 * 2 * math.asin(math.sqrt(min(1.0, a)))


def short(sid):
    """Log tag for a station that doesn't print anyone's coordinates."""
    return hashlib.sha1(sid.encode()).hexdigest()[:6]


# ---- airports (bundled world_airports.json) ---------------------------------------------------
def _load_airports():
    try:
        raw = json.loads((APP_DIR / "world_airports.json").read_text("utf-8")).get("airports") or {}
    except Exception:
        return {}, {}
    by_iata, icao = {}, {}
    for code, rec in raw.items():
        if isinstance(rec, list) and len(rec) >= 3:
            by_iata[code.upper()] = {"code": code.upper(), "lat": float(rec[0]), "lon": float(rec[1]),
                                     "name": str(rec[2])[:60], "icao": (rec[4] if len(rec) > 4 else "") or ""}
            if len(rec) > 4 and rec[4]:
                icao[str(rec[4]).upper()] = code.upper()
    return by_iata, icao


AIRPORTS, ICAO_TO_IATA = _load_airports()


def find_airport(code):
    c = (code or "").upper()
    if c in AIRPORTS:
        return AIRPORTS[c]
    return AIRPORTS.get(ICAO_TO_IATA.get(c, ""))


def airports_near(lat, lon, max_mi=150.0, limit=8):
    out = []
    for a in AIRPORTS.values():
        d = haversine_mi(lat, lon, a["lat"], a["lon"])
        if d <= max_mi:
            out.append({**a, "d_mi": round(d, 1)})
    out.sort(key=lambda a: a["d_mi"])
    return out[:limit]


def auto_hub(lat, lon):
    near = airports_near(lat, lon, HUB_AUTO_MI, 1)
    return near[0]["code"] if near else "none"


# ---- station ids ------------------------------------------------------------------------------
class BadId(ValueError):
    pass


def parse_id(raw):
    """'30.7632,-86.5703' / '30.76,-86.57,PNS' / '...,none' -> canonical (id, lat, lon, hub_or_auto)."""
    raw = urllib.parse.unquote(raw or "").strip().replace(" ", "")
    m = ID_RE.fullmatch(raw)
    if not m:
        raise BadId("Locations look like 30.76,-86.57 (latitude,longitude)")
    lat, lon = float(m.group(1)), float(m.group(2))
    if not (math.isfinite(lat) and math.isfinite(lon) and -89.9 <= lat <= 89.9 and -180 <= lon <= 180):
        raise BadId("Latitude must be -90..90 and longitude -180..180")
    lat, lon = round(lat, COORD_DECIMALS), round(lon, COORD_DECIMALS)
    if lon == -180.0:
        lon = 180.0
    hub = (m.group(3) or "auto")
    if hub.lower() in ("none", "auto"):
        hub = hub.lower()
    else:
        ap = find_airport(hub)
        if not ap:
            raise BadId(f"Unknown airport code {hub.upper()[:4]}")
        hub = ap["code"]
    fmt = f"{{:.{COORD_DECIMALS}f}}"
    sid = f"{fmt.format(lat)},{fmt.format(lon)}" + ("" if hub == "auto" else f",{hub}")
    return sid, lat, lon, hub


# ---- small JSON-over-HTTP helpers with caching (Nominatim policy: <=1 req/s, cache, real UA) ----
_geo_lock = threading.Lock()
_geo_last = [0.0]
_geo_cache = OrderedDict()


def _http_json(url, timeout=6.0):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json",
                                               "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(1_000_000).decode("utf-8", "replace"))


def nominatim(path, params):
    if GEOCODER != "nominatim":
        return None
    if GEOCODER_EMAIL:
        params = {**params, "email": GEOCODER_EMAIL}
    url = f"{NOMINATIM_URL}/{path}?{urllib.parse.urlencode(params)}"
    with _geo_lock:
        hit = _geo_cache.get(url)
        if hit and time.time() - hit[0] < 86400:
            _geo_cache.move_to_end(url)
            return hit[1]
        wait = 1.05 - (time.time() - _geo_last[0])
        if wait > 0:
            time.sleep(wait)
        _geo_last[0] = time.time()
        try:
            data = _http_json(url)
        except Exception as e:
            log(f"geocoder {path} failed ({type(e).__name__})")
            return None
        _geo_cache[url] = (time.time(), data)
        while len(_geo_cache) > 500:
            _geo_cache.popitem(last=False)
        return data


def place_label(addr, fallback):
    if not isinstance(addr, dict):
        return fallback
    town = next((addr[k] for k in ("city", "town", "village", "hamlet", "suburb", "municipality", "county")
                 if addr.get(k)), "")
    region = addr.get("state") or addr.get("region") or addr.get("province") or ""
    cc = (addr.get("country_code") or "").upper()
    parts = [p for p in (town, region) if p]
    if cc and cc != "US":
        parts.append(addr.get("country") or cc)
    return ", ".join(parts)[:80] or fallback


def geocode_search(q):
    data = nominatim("search", {"q": q[:120], "format": "jsonv2", "addressdetails": 1, "limit": 6})
    out = []
    for it in data or []:
        try:
            lat, lon = float(it["lat"]), float(it["lon"])
        except Exception:
            continue
        label = place_label(it.get("address"), it.get("display_name", "")[:80])
        out.append({"label": label, "detail": (it.get("display_name") or "")[:160],
                    "lat": round(lat, 5), "lon": round(lon, 5)})
    return out


def reverse_label(lat, lon):
    d = nominatim("reverse", {"lat": f"{lat:.4f}", "lon": f"{lon:.4f}", "format": "jsonv2",
                              "zoom": 10, "addressdetails": 1})
    return place_label((d or {}).get("address"), None)


def lookup_elevation(lat, lon):
    if ELEVATION != "open-meteo":
        return None
    try:
        d = _http_json(f"https://api.open-meteo.com/v1/elevation?latitude={lat:.4f}&longitude={lon:.4f}", 5)
        v = float((d.get("elevation") or [None])[0])
        return round(v, 1) if math.isfinite(v) and -500 < v < 9000 else None
    except Exception:
        return None


# ---- station metadata on disk ---------------------------------------------------------------
def station_dir(sid):
    return STATIONS_DIR / sid.replace(",", "_").replace("-", "m")


_meta_lock = threading.Lock()


def station_meta(sid, lat, lon, hub):
    """Load or create /data/stations/<id>/station.json (label, elevation, resolved airport)."""
    d = station_dir(sid)
    f = d / "station.json"
    with _meta_lock:
        try:
            meta = json.loads(f.read_text("utf-8"))
            if meta.get("id") == sid:
                return meta
        except Exception:
            pass
    fallback = f"{lat:.{COORD_DECIMALS}f}, {lon:.{COORD_DECIMALS}f}"
    res = {}
    t1 = threading.Thread(target=lambda: res.__setitem__("label", reverse_label(lat, lon)), daemon=True)
    t2 = threading.Thread(target=lambda: res.__setitem__("elev", lookup_elevation(lat, lon)), daemon=True)
    t1.start(); t2.start(); t1.join(8); t2.join(8)
    resolved = auto_hub(lat, lon) if hub == "auto" else hub
    ap = find_airport(resolved) if resolved != "none" else None
    meta = {"id": sid, "lat": lat, "lon": lon, "hub": resolved, "hub_auto": hub == "auto",
            "hub_name": ap["name"] if ap else None, "label": res.get("label") or fallback,
            "elev_m": res.get("elev"), "created": time.time()}
    with _meta_lock:
        d.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(meta), "utf-8")
        os.replace(tmp, f)
    return meta


def touch_used(sid):
    try:
        (station_dir(sid) / ".last_used").write_text(str(int(time.time())), "utf-8")
    except OSError:
        pass


def cleanup_old_station_data():
    """Remove saved data for locations nobody has opened in STATION_DATA_TTL_DAYS (0 = keep forever)."""
    if STATION_DATA_TTL_DAYS <= 0 or not STATIONS_DIR.is_dir():
        return
    cutoff = time.time() - STATION_DATA_TTL_DAYS * 86400
    running = {station_dir(s) for s in manager.running_ids()}
    for d in STATIONS_DIR.iterdir():
        if not d.is_dir() or d in running:
            continue
        marker = d / ".last_used"
        try:
            last = marker.stat().st_mtime if marker.exists() else d.stat().st_mtime
        except OSError:
            continue
        if last < cutoff:
            shutil.rmtree(d, ignore_errors=True)
            log(f"removed data for a location unused for {STATION_DATA_TTL_DAYS:g} days")


# ---- child process management -----------------------------------------------------------------
class Busy(Exception):
    pass


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Station:
    def __init__(self, sid):
        self.sid = sid
        self.proc = None
        self.port = None
        self.last_seen = time.time()
        self.streams = 0
        self.ready = threading.Event()
        self.error = None

    def alive(self):
        return self.proc is not None and self.proc.poll() is None


class Manager:
    def __init__(self):
        self.lock = threading.Lock()
        self.stations = {}

    def running_ids(self):
        with self.lock:
            return [s for s, st in self.stations.items() if st.alive()]

    def count(self):
        with self.lock:
            return sum(1 for st in self.stations.values() if st.alive() or not st.ready.is_set())

    def get(self, sid, lat, lon, hub, ip):
        """Return a ready Station, starting it if needed. Raises Busy when every slot has viewers."""
        with self.lock:
            st = self.stations.get(sid)
            if st and (st.alive() or not st.ready.is_set()):
                st.last_seen = time.time()
                starter = False
            else:
                active = [s for s in self.stations.values() if s.alive() or not s.ready.is_set()]
                victim = None
                if len(active) >= MAX_STATIONS:
                    idle = [s for s in active if s.streams == 0 and s.ready.is_set()
                            and time.time() - s.last_seen > 30]
                    if not idle:
                        raise Busy("Every live view slot is in use right now. Try again in a few minutes.")
                    victim = min(idle, key=lambda s: s.last_seen)
                if not spawn_allowed(ip):
                    raise Busy("You've opened a lot of new locations quickly. Try again in a few minutes.")
                if victim is not None:
                    self.stations.pop(victim.sid, None)
                    threading.Thread(target=stop_station, args=(victim, "making room"), daemon=True).start()
                st = Station(sid)
                self.stations[sid] = st
                starter = True
        if starter:
            try:
                start_station(st, lat, lon, hub)
            except Exception as e:
                st.error = str(e)[:200]
                log(f"station {short(sid)} failed to start ({type(e).__name__}: {st.error})")
                with self.lock:
                    if self.stations.get(sid) is st:
                        del self.stations[sid]
            finally:
                st.ready.set()
        else:
            st.ready.wait(STATION_START_TIMEOUT + 10)
        if not st.alive():
            raise RuntimeError(st.error or "the live view stopped unexpectedly")
        return st

    def reap(self):
        now = time.time()
        stop = []
        with self.lock:
            for sid, st in list(self.stations.items()):
                if not st.ready.is_set():
                    continue
                if not st.alive():
                    del self.stations[sid]
                    log(f"station {short(sid)} exited (code {st.proc.returncode if st.proc else '?'})")
                elif st.streams == 0 and now - st.last_seen > STATION_IDLE_SEC:
                    del self.stations[sid]
                    stop.append(st)
        for st in stop:
            stop_station(st, f"idle {STATION_IDLE_SEC:.0f}s")

    def stop_all(self):
        with self.lock:
            sts = list(self.stations.values())
            self.stations.clear()
        for st in sts:
            stop_station(st, "gateway shutdown")


manager = Manager()
_spawns = {}
_spawn_lock = threading.Lock()


def spawn_allowed(ip):
    if SPAWN_LIMIT <= 0:
        return True
    now = time.time()
    with _spawn_lock:
        q = _spawns.setdefault(ip, deque())
        while q and now - q[0] > 600:
            q.popleft()
        if len(q) >= SPAWN_LIMIT:
            return False
        q.append(now)
        if len(_spawns) > 5000:
            for k in [k for k, v in _spawns.items() if not v]:
                del _spawns[k]
        return True


_rates = {}
_rate_lock = threading.Lock()


def rate_ok(bucket, ip, limit, window):
    """Simple sliding-window limiter (e.g. place searches per visitor)."""
    now = time.time()
    with _rate_lock:
        q = _rates.setdefault((bucket, ip), deque())
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        if len(_rates) > 10000:
            for k in [k for k, v in _rates.items() if not v or now - v[-1] > window]:
                del _rates[k]
        return True


def station_env(meta, port):
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "PYTHONUNBUFFERED") if k in os.environ}
    for k in PASSTHROUGH:
        if _env(k):
            env[k] = _env(k)
    env.update({
        "HOME_LAT": f"{meta['lat']}", "HOME_LON": f"{meta['lon']}",
        "HOME_AIRPORT_CODE": meta["hub"] if meta["hub"] else "none",
        "DATA_DIR": str(station_dir(meta["id"])), "CACHE_DIR": str(CACHE_DIR),
        "PORT": str(port), "BIND_HOST": "127.0.0.1", "PYTHONUNBUFFERED": "1",
        "READ_ONLY": "0" if STATION_EDITS else "1",
        "DRIVE_PROVIDER": "none",
    })
    if meta.get("elev_m") is not None:
        env["HOME_ELEV_M"] = str(max(0.0, meta["elev_m"]))
    if ADSB_LOL_API_KEY:
        env["ADSB_LOL_API_KEY"] = ADSB_LOL_API_KEY
    if (LOCAL_ADSB_URL and math.isfinite(LOCAL_ADSB_LAT) and math.isfinite(LOCAL_ADSB_LON)
            and haversine_mi(meta["lat"], meta["lon"], LOCAL_ADSB_LAT, LOCAL_ADSB_LON) <= LOCAL_ADSB_RANGE_MI):
        env["LOCAL_ADSB_URL"] = LOCAL_ADSB_URL
    return env


def _pipe_logs(proc, tag):
    for line in iter(proc.stdout.readline, b""):
        sys.stdout.write(f"[{tag}] {line.decode('utf-8', 'replace')}")
        sys.stdout.flush()


def start_station(st, lat, lon, hub):
    meta = station_meta(st.sid, lat, lon, hub)
    port = _free_port()
    st.port = port
    st.proc = subprocess.Popen([sys.executable, "-u", str(APP_DIR / "server.py")], cwd=str(APP_DIR),
                               env=station_env(meta, port), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               start_new_session=True)
    threading.Thread(target=_pipe_logs, args=(st.proc, short(st.sid)), daemon=True).start()
    deadline = time.time() + STATION_START_TIMEOUT
    while time.time() < deadline:
        if st.proc.poll() is not None:
            raise RuntimeError(f"server exited with code {st.proc.returncode}")
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
            c.request("GET", "/healthz")
            ok = c.getresponse().status == 200
            c.close()
            if ok:
                touch_used(st.sid)
                log(f"station {short(st.sid)} started on :{port} ({manager.count()}/{MAX_STATIONS} running)")
                return
        except OSError:
            pass
        time.sleep(0.15)
    stop_station(st, "start timeout")
    raise RuntimeError("timed out starting the live view")


def stop_station(st, why):
    p = st.proc
    if p is None or p.poll() is not None:
        return
    try:
        p.send_signal(signal.SIGTERM)
        p.wait(timeout=6)
    except subprocess.TimeoutExpired:
        p.kill()
    except Exception:
        pass
    log(f"station {short(st.sid)} stopped ({why})")


def reaper_loop():
    last_cleanup = 0.0
    while True:
        time.sleep(20)
        try:
            manager.reap()
            if time.time() - last_cleanup > 6 * 3600:
                cleanup_old_station_data()
                last_cleanup = time.time()
        except Exception as e:
            log(f"reaper error ({type(e).__name__})")


# ---- HTTP -------------------------------------------------------------------------------------
GW_CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self'; "
          "img-src 'self' data: https://tile.openstreetmap.org; connect-src 'self'; manifest-src 'self'; "
          "base-uri 'none'; form-action 'self'; frame-ancestors 'self'")
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".json": "application/json",
         ".woff2": "font/woff2", ".png": "image/png", ".txt": "text/plain; charset=utf-8"}
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "content-length"}
MAX_BODY = 64 * 1024


def msg_page(title, text, code=503):
    t, x = html.escape(title), html.escape(text)
    return code, f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="color-scheme" content="dark">
<title>{t} · {html.escape(SITE_TITLE)}</title><link rel="stylesheet" href="/_gw/picker.css"></head>
<body class="msg"><main class="msg-card"><h1>{t}</h1><p>{x}</p>
<p><a class="btn" href="/">Pick a location</a> <a class="btn ghost" href="">Try again</a></p></main></body></html>"""


class H(BaseHTTPRequestHandler):
    server_version = "overmyhouse-gateway"
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def client_ip(self):
        if TRUST_PROXY:
            xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if xff:
                return xff
        return self.client_address[0]

    def same_origin(self):
        """Writes must come from a page on this site (Origin, or Referer, host == our host)."""
        host = self.headers.get("Host") or ""
        if TRUST_PROXY and self.headers.get("X-Forwarded-Host"):
            host = self.headers["X-Forwarded-Host"].split(",", 1)[0]
        src = self.headers.get("Origin") or self.headers.get("Referer") or ""
        try:
            return bool(host) and urllib.parse.urlsplit(src).netloc.lower() == host.strip().lower()
        except ValueError:
            return False

    def send(self, code, body, ctype, extra=None, csp=True):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if csp:
            self.send_header("Content-Security-Policy", GW_CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store" if ctype.startswith("application/json") else "no-cache")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def js(self, code, obj):
        self.send(code, json.dumps(obj), "application/json")

    def redirect(self, loc, code=302):
        self.send(code, b"", "text/plain", {"Location": loc})

    def file(self, root, rel):
        f = (root / rel).resolve()
        if root.resolve() not in f.parents or not f.is_file():
            return self.js(404, {"error": "not found"})
        self.send(200, f.read_bytes(), TYPES.get(f.suffix, "application/octet-stream"))

    # -- routing --
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path.startswith("/at/"):
            return self.proxy(path, query)
        qs = urllib.parse.parse_qs(query)
        if path == "/healthz":
            with manager.lock:
                viewers = sum(s.streams for s in manager.stations.values())
            return self.js(200, {"ok": True, "stations": manager.count(), "max_stations": MAX_STATIONS, "viewers": viewers,
                                 "uptime_s": round(time.time() - START)})
        if path in ("/", "/index.html"):
            return self.file(GW_STATIC, "index.html")
        if path == "/_gw/config":
            return self.js(200, {"title": SITE_TITLE, "geocoder": GEOCODER == "nominatim",
                                 "decimals": COORD_DECIMALS, "stations": manager.count(),
                                 "max_stations": MAX_STATIONS, "edits": STATION_EDITS})
        if path == "/_gw/geocode":
            q = (qs.get("q") or [""])[0].strip()
            if not 2 <= len(q) <= 120:
                return self.js(400, {"error": "Type a place name"})
            if not rate_ok("geo", self.client_ip(), 20, 60):
                return self.js(429, {"error": "Too many searches; wait a minute"})
            return self.js(200, {"results": geocode_search(q)})
        if path == "/_gw/airports":
            try:
                lat, lon = float(qs["lat"][0]), float(qs["lon"][0])
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    raise ValueError
            except Exception:
                return self.js(400, {"error": "bad coordinates"})
            near = airports_near(lat, lon, 150.0, 8)
            return self.js(200, {"airports": near, "auto": auto_hub(lat, lon), "auto_mi": HUB_AUTO_MI})
        m = re.fullmatch(r"/_gw/station/([^/]+)", path)
        if m:
            try:
                sid, lat, lon, hub = parse_id(m.group(1))
            except BadId as e:
                return self.js(400, {"error": str(e)})
            try:
                meta = json.loads((station_dir(sid) / "station.json").read_text("utf-8"))
            except Exception:
                return self.js(404, {"error": "unknown"})
            return self.js(200, {k: meta.get(k) for k in ("id", "label", "lat", "lon", "hub", "hub_name", "hub_auto")})
        if path.startswith("/_gw/vendor/"):
            return self.file(APP_STATIC / "vendor", path[len("/_gw/vendor/"):])
        if path.startswith("/_gw/"):
            return self.file(GW_STATIC, path[len("/_gw/"):])
        if path in ("/icon.svg", "/favicon.ico"):
            return self.file(APP_STATIC, "icon.svg")
        return self.js(404, {"error": "not found"})

    def do_POST(self):
        path, _, query = self.path.partition("?")
        if path.startswith("/at/"):
            return self.proxy(path, query)
        self.send(405, json.dumps({"error": "method not allowed"}), "application/json", {"Connection": "close"})

    do_DELETE = do_POST

    # -- reverse proxy to a station --
    def proxy(self, path, query):
        m = re.fullmatch(r"/at/([^/]+)(/.*)?", path)
        if not m:
            return self.js(404, {"error": "not found"})
        try:
            sid, lat, lon, hub = parse_id(m.group(1))
        except BadId as e:
            code, page = msg_page("That location doesn't look right", str(e), 400)
            return self.send(code, page, "text/html; charset=utf-8")
        rest = m.group(2)
        if rest is None or urllib.parse.unquote(m.group(1)) != sid:
            q = f"?{query}" if query else ""
            return self.redirect(f"/at/{sid}{rest or '/'}{q}", 301 if rest is None else 302)
        if self.command in ("POST", "DELETE"):
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                return self.send(413, json.dumps({"error": "too large"}), "application/json", {"Connection": "close"})
            body = self.rfile.read(n) if n > 0 else b""
            if not self.same_origin():
                return self.send(403, json.dumps({"error": "forbidden"}), "application/json", {"Connection": "close"})
            if rest.startswith("/api/drive-config"):
                # A shared, public station must never hold someone's TomTom / Home Assistant credentials.
                return self.send(403, json.dumps({"error": "Drive time sources are disabled on this shared server"}),
                                 "application/json", {"Connection": "close"})
        else:
            body = None
        is_page = self.command == "GET" and rest == "/"
        try:
            st = manager.get(sid, lat, lon, hub, self.client_ip())
        except Busy as e:
            if is_page:
                code, page = msg_page("Busy right now", str(e), 503)
                return self.send(code, page, "text/html; charset=utf-8", {"Retry-After": "120"})
            return self.send(503, json.dumps({"error": str(e)}), "application/json", {"Retry-After": "120"})
        except Exception as e:
            if is_page:
                code, page = msg_page("Couldn't start this view", f"Something went wrong ({e}).", 502)
                return self.send(code, page, "text/html; charset=utf-8")
            return self.js(502, {"error": "station unavailable"})
        st.last_seen = time.time()
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        host = self.headers.get("Host", "")
        if not (TRUST_PROXY and self.headers.get("X-Forwarded-Host")):
            headers["X-Forwarded-Host"] = host
        upstream_path = rest + (f"?{query}" if query else "")
        conn = http.client.HTTPConnection("127.0.0.1", st.port, timeout=30)
        try:
            if body is not None:
                headers["Content-Length"] = str(len(body))
            conn.request(self.command, upstream_path, body=body, headers=headers)
            resp = conn.getresponse()
        except Exception as e:
            conn.close()
            return self.js(502, {"error": f"station unavailable ({type(e).__name__})"})
        ctype = resp.getheader("Content-Type", "")
        if ctype.startswith("text/event-stream"):
            return self.stream(st, conn, resp)
        try:
            data = resp.read()
        finally:
            conn.close()
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() not in HOP:
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        if resp.status >= 400 and resp.getheader("Connection", "").lower() == "close":
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def stream(self, st, conn, resp):
        """Pipe a station's SSE stream to the browser; counts as a viewer so the station stays up."""
        # The station sends a keepalive every 15 s, so the 30 s socket timeout set on `conn` is enough to
        # notice a dead station, and the next write notices a browser that has gone away.
        with manager.lock:
            st.streams += 1
        try:
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() not in HOP:
                    self.send_header(k, v)
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            while True:
                chunk = resp.read1(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
                st.last_seen = time.time()
        except (OSError, http.client.HTTPException):
            pass
        finally:
            with manager.lock:
                st.streams = max(0, st.streams - 1)
            st.last_seen = time.time()
            conn.close()


def main():
    STATIONS_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if not (GW_STATIC / "index.html").is_file():
        raise SystemExit("gateway_static/index.html is missing")
    threading.Thread(target=reaper_loop, daemon=True).start()
    ThreadingHTTPServer.daemon_threads = True
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    log(f"listening on :{PORT} · up to {MAX_STATIONS} live locations · idle stop {STATION_IDLE_SEC:.0f}s · "
        f"edits {'on' if STATION_EDITS else 'off'} · geocoder {GEOCODER} · "
        f"adsb.lol key {'set' if ADSB_LOL_API_KEY else 'not set'} · local ADS-B {'on' if LOCAL_ADSB_URL else 'off'}")

    def _shutdown(signum, _f):
        log(f"signal {signum}: stopping stations")
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _shutdown)
    try:
        httpd.serve_forever()
    finally:
        manager.stop_all()
        httpd.server_close()


if __name__ == "__main__":
    main()
