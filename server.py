"""Overhead flights: tiny stdlib server. Caches free ADS-B feeds, serves the page, keeps the watch list."""
import json, math, os, re, signal, threading, time, uuid, urllib.parse, urllib.request, urllib.error
import dfw_flow, http_pool, owners as owners_lib, routes as routes_lib, satellites as satellites_lib
from collections import deque
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

def _require_coord(name):
    raw = os.environ.get(name, "").strip()
    if not raw:
        raise SystemExit(
            f"Missing required environment variable {name}. "
            f"Set HOME_LAT and HOME_LON (e.g. HOME_LAT=40.7128 HOME_LON=-74.0060). See .env.example."
        )
    return float(raw)


HOME_LAT = _require_coord("HOME_LAT")
HOME_LON = _require_coord("HOME_LON")
HOME_ELEV_M = float(os.environ.get("HOME_ELEV_M", "200"))
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
# Location-independent caches (routes, owners, satellites). Defaults to DATA_DIR; the multi-location
# gateway points every station at one shared folder so lookups are fetched once, not once per location.
CACHE_DIR = Path(os.environ.get("CACHE_DIR", "").strip() or DATA_DIR)
STATIC = Path(__file__).parent / "static"
LOCAL_ADSB_URL = os.environ.get("LOCAL_ADSB_URL", "").strip()
LOCAL_ADSB_ONLY = os.environ.get("LOCAL_ADSB_ONLY", "0").strip().lower() in ("1", "true", "yes")
ADSB_LOL_API_KEY = os.environ.get("ADSB_LOL_API_KEY", "").strip()


def default_poll_sec(env, local_adsb_url=""):
    """Pick a gentle 10s default for shared public feeds, or fast 2s for a local receiver."""
    raw = (env.get("POLL_SEC") or "").strip()
    if raw:
        return max(1.0, float(raw))
    return 2.0 if (local_adsb_url or "").strip() else 10.0


POLL_BASE_SEC = default_poll_sec(os.environ, LOCAL_ADSB_URL)
POLL_MAX_SEC = max(POLL_BASE_SEC, float(os.environ.get("POLL_MAX_SEC", "30")))
FETCH_RADIUS_MI = float(os.environ.get("FETCH_RADIUS_MI", "70"))
DEFAULT_RADIUS_MI = float(os.environ.get("DEFAULT_RADIUS_MI", "25"))
OVERHEAD_RADIUS_MI = float(os.environ.get("OVERHEAD_RADIUS_MI", "3.5"))
OVERHEAD_TTL_SEC = float(os.environ.get("OVERHEAD_TTL_SEC", "1800"))
OVERHEAD_MAX = 40
ROUTE_MEM_MAX = int(os.environ.get("ROUTE_MEM_MAX", "2000"))
OWNER_MEM_MAX = int(os.environ.get("OWNER_MEM_MAX", str(owners_lib.MEM_MAX)))
START_TIME = time.time()
PORT = int(os.environ.get("PORT", "8080"))
BIND_HOST = os.environ.get("BIND_HOST", "0.0.0.0").strip() or "0.0.0.0"
READ_ONLY = os.environ.get("READ_ONLY", "0").strip().lower() in ("1", "true", "yes")


def parse_units(raw):
    return "metric" if (raw or "").strip().lower() in ("metric", "si", "km") else "imperial"


def is_us_nexrad_coverage(lat, lon):
    return 18.0 <= lat <= 72.0 and -170.0 <= lon <= -64.0


def parse_radar_provider(raw, lat, lon):
    val = (raw or "auto").strip().lower()
    if val in ("rainviewer", "global", "rv"):
        return "rainviewer"
    if val in ("nexrad", "us", "iem"):
        return "nexrad"
    return "nexrad" if is_us_nexrad_coverage(lat, lon) else "rainviewer"


UNITS = parse_units(os.environ.get("UNITS", "imperial"))
RADAR_DEFAULT = parse_radar_provider(os.environ.get("RADAR_PROVIDER", "auto"), HOME_LAT, HOME_LON)
RAINVIEWER_URL = "https://api.rainviewer.com/public/weather-maps.json"
RAINVIEWER_HOST = "https://tilecache.rainviewer.com"
RAINVIEWER_TTL_SEC = 300
RAINVIEWER_MAX_STALE_SEC = 1800
radar_lock = threading.Lock()
radar_cache = {"t": 0.0, "data": None, "error": None}
HA_PUSH = os.environ.get("HA_PUSH", "0") == "1"
HA_URL = os.environ.get("HA_URL", "")
HA_TOKEN = os.environ.get("HA_TOKEN", "")
METAR_STATIONS = [s.strip().upper() for s in os.environ.get("METAR_STATIONS", "").split(",") if re.fullmatch(r"[A-Za-z0-9]{3,5}", s.strip())]
SSE_MAX_CLIENTS = int(os.environ.get("SSE_MAX_CLIENTS", "16"))
UA = os.environ.get("APP_USER_AGENT", "overmyhouse-live/1.2.0 (self-hosted home sky observatory)").strip()
DFW_LAT, DFW_LON = dfw_flow.DFW_LAT, dfw_flow.DFW_LON
NM_PER_MI = 0.868976


_world_airports_cache = None


def load_world_airports():
    """Load bundled public-domain world_airports.json (IATA & ICAO lookup)."""
    global _world_airports_cache
    if _world_airports_cache is not None:
        return _world_airports_cache
    by_iata, icao_to_iata = {}, {}
    p = Path(__file__).parent / "world_airports.json"
    if p.is_file():
        try:
            raw = json.loads(p.read_text("utf-8")).get("airports") or {}
            for iata, rec in raw.items():
                if not isinstance(rec, list) or len(rec) < 4:
                    continue
                code = str(iata).strip().upper()
                icao = str(rec[4]).strip().upper() if len(rec) >= 5 and rec[4] else ""
                by_iata[code] = {
                    "code": code,
                    "lat": float(rec[0]),
                    "lon": float(rec[1]),
                    "name": str(rec[2])[:60],
                    "runway_hdg": float(rec[3]) % 360.0 if rec[3] is not None else None,
                    "icao": icao,
                }
                if icao:
                    icao_to_iata[icao] = code
        except Exception:
            pass
    _world_airports_cache = (by_iata, icao_to_iata)
    return _world_airports_cache


def lookup_world_airport(code):
    """Find a bundled major airport by 3-letter IATA (e.g. LHR) or 4-letter ICAO (e.g. EGLL)."""
    key = (code or "").strip().upper()
    if not key:
        return None
    by_iata, icao_to_iata = load_world_airports()
    if key in by_iata:
        return dict(by_iata[key])
    iata = icao_to_iata.get(key)
    return dict(by_iata[iata]) if iata and iata in by_iata else None


def build_hub_config(env, home_lat, home_lon):
    """Build primary home-airport config from env vars (with 1-var lookup across 1,150+ world airports)."""
    raw_code = (env.get("HOME_AIRPORT_CODE") or "").strip().upper()
    if raw_code in ("NONE", "OFF", "0", "FALSE"):
        return None, {}
    if raw_code:
        if raw_code in ("DFW", "KDFW") and not env.get("HOME_AIRPORT_LAT") and not env.get("HOME_AIRPORT_LON"):
            return dict(dfw_flow.DFW_HUB), {
                "DFW": (DFW_LAT, DFW_LON, "Dallas/Fort Worth"),
                "DAL": (32.8471, -96.8518, "Dallas Love"),
            }
        preset = lookup_world_airport(raw_code)
        lat_s = (env.get("HOME_AIRPORT_LAT") or "").strip()
        lon_s = (env.get("HOME_AIRPORT_LON") or "").strip()
        if lat_s and lon_s:
            lat, lon = float(lat_s), float(lon_s)
        elif preset is not None:
            lat, lon = preset["lat"], preset["lon"]
        else:
            return None, {}
        code = (preset["code"] if preset else raw_code)[:5]
        name = (env.get("HOME_AIRPORT_NAME") or (preset["name"] if preset else code)).strip()[:60]
        hdg_s = (env.get("HOME_AIRPORT_RUNWAY_HDG") or "").strip()
        rwy_hdg = float(hdg_s) % 360.0 if hdg_s else (preset["runway_hdg"] if preset else None)
        hub = {"code": code, "lat": lat, "lon": lon, "name": name, "runway_hdg": rwy_hdg}
        return hub, {hub["code"]: (lat, lon, name)}
    # No HOME_AIRPORT_CODE set: auto-enable DFW preset only when HOME_LAT/LON is in the DFW Metroplex
    if dfw_flow._haversine_mi(home_lat, home_lon, DFW_LAT, DFW_LON) <= 60.0:
        return dict(dfw_flow.DFW_HUB), {
            "DFW": (DFW_LAT, DFW_LON, "Dallas/Fort Worth"),
            "DAL": (32.8471, -96.8518, "Dallas Love"),
        }
    return None, {}


HUB, AIRPORTS = build_hub_config(os.environ, HOME_LAT, HOME_LON)
HELI_TYPES = {"R22", "R44", "R66", "B06", "B407", "B412", "B429", "B505", "B206", "B212", "B222", "EC30", "EC35", "EC45",
              "EC55", "AS50", "AS55", "AS65", "S76", "S92", "UH60", "H60", "AW09", "A109", "A119", "A139", "A169", "A189",
              "MD52", "MD60", "MD90", "H125", "H130", "H135", "H145", "H160", "H175", "H225", "BK17", "EXPL", "B47G", "CH47", "V22"}
HEAVY_TYPES = {"B744", "B748", "B762", "B763", "B764", "B772", "B773", "B77L", "B77W", "B788", "B789", "B78X",
               "A332", "A333", "A338", "A339", "A342", "A343", "A345", "A346", "A359", "A35K", "A388", "MD11", "DC10", "C5M", "C17"}
MIL_TYPES = {"C130", "C30J", "C17", "C5M", "K35R", "KC46", "T38", "T6", "T45", "F16", "F18", "F18H", "F18S", "F35",
             "P8", "V22", "UH60", "H60", "CH47", "B52", "B1", "E3CF", "E6", "C40", "C32", "C37", "C21", "U2", "A10"}
MIL_PREFIXES = ("RCH", "SAM", "CNV", "PAT", "REACH", "SPAR", "EXEC", "AF1", "NAVY", "ARMY", "USAF", "COAST", "TEXAN", "VIPER", "HAWK")
BIZ_TYPES = {"C25A", "C25B", "C25C", "C25M", "C500", "C501", "C510", "C525", "C550", "C560", "C56X", "C650", "C680",
             "C68A", "C700", "C750", "CL30", "CL35", "CL60", "GLEX", "GL5T", "GL7T", "GLF2", "GLF3", "GLF4", "GLF5",
             "GLF6", "G150", "G280", "GA5C", "GA6C", "E50P", "E55P", "E545", "E550", "LJ31", "LJ35", "LJ40", "LJ45",
             "LJ60", "LJ75", "H25B", "H25C", "HA4T", "BE40", "PRM1", "FA10", "FA20", "FA50", "FA7X", "FA8X", "F900",
             "F2TH", "HDJT", "SF50", "PC24", "EA50"}
BIZ_OPERATORS = {"EJA", "EJM", "LXJ", "XOJ", "VJA", "TWY", "JTL", "WUP", "DPJ", "FLX", "NJE", "PJI", "KOW", "JSX"}
EMERGENCY_SQUAWKS = {"7700", "7600", "7500"}
IATA_TO_ICAO = {
    "AA": "AAL", "UA": "UAL", "DL": "DAL", "WN": "SWA", "NK": "NKS", "F9": "FFT", "B6": "JBU", "AS": "ASA",
    "HA": "HAL", "G4": "AAY", "SY": "SCX", "AC": "ACA", "WS": "WJA", "BA": "BAW", "VS": "VIR", "LH": "DLH",
    "AF": "AFR", "KL": "KLM", "EK": "UAE", "QR": "QTR", "EY": "ETD", "TK": "THY", "AM": "AMX", "AV": "AVA",
    "CM": "CMP", "LA": "LAN", "JL": "JAL", "NH": "ANA", "KE": "KAL", "OZ": "AAR", "CX": "CPA", "SQ": "SIA",
    "QF": "QFA", "AI": "AIC", "EI": "EIN", "IB": "IBE", "LX": "SWR", "OS": "AUA", "SK": "SAS", "AY": "FIN",
    "TP": "TAP", "VY": "VLG", "FR": "RYR", "U2": "EZY", "MX": "MXY", "Y4": "VOI", "VB": "VIV", "AR": "ARG",
    "CA": "CCA", "MU": "CES", "CZ": "CSN", "BR": "EVA", "CI": "CAL", "ET": "ETH", "SV": "SVA", "MS": "MSR",
    "9K": "KAP", "OO": "SKW", "YX": "RPA", "MQ": "ENY", "9E": "EDV", "QX": "QXE", "YV": "ASH", "ZW": "AWI",
    "G7": "GJS", "C5": "UCA", "EV": "ASQ", "PT": "PDT", "AX": "LOF", "5X": "UPS", "FX": "FDX", "3S": "GEC",
}

SOURCES = [
    ("adsb.lol", "https://api.adsb.lol/v2", "ac",
     lambda b, la, lo, nm: f"{b}/point/{la}/{lo}/{nm}",
     {"callsign": "{b}/callsign/{v}", "hex": "{b}/hex/{v}", "reg": "{b}/reg/{v}"}),
    ("adsb.fi", "https://opendata.adsb.fi/api/v2", "aircraft",
     lambda b, la, lo, nm: f"{b}/lat/{la}/lon/{lo}/dist/{nm}",
     {"callsign": "{b}/callsign/{v}", "hex": "{b}/hex/{v}", "reg": "{b}/registration/{v}"}),
    ("airplanes.live", "https://api.airplanes.live/v2", "ac",
     lambda b, la, lo, nm: f"{b}/point/{la}/{lo}/{nm}",
     {"callsign": "{b}/callsign/{v}", "hex": "{b}/hex/{v}", "reg": "{b}/reg/{v}"}),
]

lock = threading.RLock()
fetch_lock = threading.Lock()
poll_event = threading.Event()
poll_done = threading.Event()
force_refresh = False
state_cond = threading.Condition()
state_ver = 0
sse_clients = 0
watch_life = {}      # watch_id -> {"saw_airborne": bool, "landed_at": float | None}
dfw_flow_state = dfw_flow.infer_hub_flow(HUB)
cache = {"t": 0.0, "source": None, "ok": False, "aircraft": {}, "error": None}
trails = {}          # hex -> deque[(lat, lon, t)]
overhead_log = []    # recent overhead passes within OVERHEAD_RADIUS_MI (newest/updated tracked in place)
lookups = {}         # watch id -> {"t": float, "ac": raw or None}
sticky = 0
poll_now = POLL_BASE_SEC   # current shared poll interval; backs off to 5-10 s on 429 or errors
ok_streak = 0
limited_flag = False


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)
last_activity = time.time()


def haversine_mi(la1, lo1, la2, lo2):
    p1, p2 = math.radians(la1), math.radians(la2)
    dphi, dl = p2 - p1, math.radians(lo2 - lo1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 3958.8 * 2 * math.asin(math.sqrt(a))


def bearing(la1, lo1, la2, lo2):
    p1, p2, dl = math.radians(la1), math.radians(la2), math.radians(lo2 - lo1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def angdiff(a, b):
    return abs((a - b + 180) % 360 - 180)


def notify_state():
    global state_ver
    with state_cond:
        state_ver += 1
        state_cond.notify_all()


def adsb_headers(url, extra=None):
    """Build outbound HTTP headers, attaching x-api-key ONLY for api.adsb.lol."""
    hdrs = {"User-Agent": UA, "Accept": "application/json"}
    if extra:
        hdrs.update(extra)
    if ADSB_LOL_API_KEY and urllib.parse.urlsplit(url).hostname == "api.adsb.lol":
        hdrs["x-api-key"] = ADSB_LOL_API_KEY
    return hdrs


def http_json(url, timeout=8):
    _, data = http_pool.POOL.request_json(
        url, headers=adsb_headers(url), timeout=timeout
    )
    return data if data is not None else {}


def classify_kind(cat, ac_type, callsign, reg):
    c = (cat or "").upper()
    t = (ac_type or "").upper()
    if c == "A7" or t in HELI_TYPES:
        return "heli"
    if c in ("A4", "A5") or t in HEAVY_TYPES:
        return "heavy"
    if c == "A1" or routes_lib.is_ga(callsign, reg):
        return "ga"
    return "jet"


def is_military(raw, ac_type, callsign):
    db_flags = raw.get("dbFlags")
    if isinstance(db_flags, int) and (db_flags & 1):
        return True
    t = (ac_type or "").upper()
    if t in MIL_TYPES:
        return True
    cs = (callsign or "").upper()
    return any(cs.startswith(p) for p in MIL_PREFIXES)


def is_private_jet(ac_type, callsign):
    t = (ac_type or "").upper()
    if t in BIZ_TYPES:
        return True
    cs = (callsign or "").upper()
    return len(cs) >= 4 and cs[:3] in BIZ_OPERATORS and cs[3].isdigit()


def norm_ac(raw, flow=None, route_to=None):
    lat, lon = raw.get("lat"), raw.get("lon")
    if lat is None or lon is None:
        return None
    alt = raw.get("alt_baro")
    ground = alt == "ground"
    alt = None if ground or not isinstance(alt, (int, float)) else int(alt)
    gs = raw.get("gs")
    track = raw.get("track", raw.get("true_heading"))
    vr = raw.get("baro_rate", raw.get("geom_rate"))
    d_home = haversine_mi(HOME_LAT, HOME_LON, lat, lon)
    active_flow = flow if flow is not None else dfw_flow_state
    app = dfw_flow.classify_hub_approach(lat, lon, alt, gs, track, vr, hub=HUB, flow=active_flow, route_to=route_to, ground=ground)
    callsign = (raw.get("flight") or "").strip()
    reg = raw.get("r") or ""
    ac_type = raw.get("t") or ""
    category = (raw.get("category") or "").strip().upper()
    squawk = str(raw.get("squawk") or "").strip()
    em = str(raw.get("emergency") or "").strip().lower()
    if em in ("none", ""):
        em = "emergency" if squawk == "7700" else "radio" if squawk == "7600" else "hijack" if squawk == "7500" else ""
    rssi = raw.get("rssi")
    mil = is_military(raw, ac_type, callsign)
    biz = (not mil) and is_private_jet(ac_type, callsign)
    return {
        "hex": (raw.get("hex") or "").upper().lstrip("~"),
        "callsign": callsign,
        "reg": reg, "type": ac_type, "category": category,
        "kind": classify_kind(category, ac_type, callsign, reg),
        "mil": mil, "biz": biz,
        "squawk": squawk, "emergency": em,
        "rssi": round(float(rssi), 1) if isinstance(rssi, (int, float)) else None,
        "lat": lat, "lon": lon, "alt": alt, "ground": ground,
        "gs": round(gs) if isinstance(gs, (int, float)) else None,
        "track": round(track) if isinstance(track, (int, float)) else None,
        "vrate": int(vr) if isinstance(vr, (int, float)) else None,
        "d_home": round(d_home, 1), "d_dfw": round(app["d_dfw"], 1) if app["d_dfw"] is not None else None,
        "toward_dfw": app["toward_dfw"], "landing_dfw": app["landing_dfw"],
        "dfw_phase": app["phase"], "eta_min": app["eta_min"],
        "seen_pos": raw.get("seen_pos", 0) or 0,
    }


def fetch_area():
    global sticky
    global limited_flag
    err = None
    if LOCAL_ADSB_URL:
        try:
            data = http_json(LOCAL_ADSB_URL, timeout=4)
            lst = data.get("aircraft") if isinstance(data, dict) else None
            if not isinstance(lst, list) and isinstance(data, dict):
                lst = data.get("ac")
            if isinstance(lst, list):
                return "local-adsb", lst
        except Exception as e:
            err = f"local-adsb: {type(e).__name__}"
            if LOCAL_ADSB_ONLY:
                log(f"feed {err} (LOCAL_ADSB_ONLY=1; not falling back to public feeds)")
                raise RuntimeError(err)
            log(f"feed {err}; falling back to public feeds")
    nm = round(FETCH_RADIUS_MI * NM_PER_MI)
    for i in range(len(SOURCES)):
        idx = (sticky + i) % len(SOURCES)
        name, base, key, point, _ = SOURCES[idx]
        try:
            data = http_json(point(base, f"{HOME_LAT:.4f}", f"{HOME_LON:.4f}", nm))
            lst = data.get(key)
            if not isinstance(lst, list):
                raise ValueError("unexpected reply")
            sticky = idx
            return name, lst
        except Exception as e:  # try next feed
            if isinstance(e, urllib.error.HTTPError) and e.code == 429:
                limited_flag = True
            err = f"{name}: {type(e).__name__}" + (f" {e.code}" if isinstance(e, urllib.error.HTTPError) else "")
            log(f"feed {err}")
    raise RuntimeError(err or "no sources")


def lookup_remote(kind, value):
    for i in range(len(SOURCES)):
        idx = (sticky + i) % len(SOURCES)
        name, base, key, _, paths = SOURCES[idx]
        try:
            data = http_json(paths[kind].format(b=base, v=value), timeout=6)
            lst = data.get(key) or []
            return lst[0] if lst else None
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
        except Exception:
            pass
    return None


# ---- settings (room rotation, shared by every device and the projector) -------
SETTINGS_FILE = DATA_DIR / "settings.json"
settings_lock = threading.Lock()
_settings_cache = {"sig": None, "data": {"rot": 0.0, "toll_pref": "tolls"}}


def _file_sig(path):
    try:
        st = path.stat()
        return (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def load_settings():
    with settings_lock:
        sig = _file_sig(SETTINGS_FILE)
        if sig is None:
            _settings_cache.update(sig=None, data={"rot": 0.0, "toll_pref": "tolls"})
            return dict(_settings_cache["data"])
        if sig == _settings_cache["sig"]:
            return dict(_settings_cache["data"])
        try:
            d = json.loads(SETTINGS_FILE.read_text("utf-8"))
            parsed = {"rot": float(d.get("rot", 0)) % 360,
                      "toll_pref": "no_tolls" if d.get("toll_pref") == "no_tolls" else "tolls"}
        except Exception:
            parsed = {"rot": 0.0, "toll_pref": "tolls"}
        _settings_cache.update(sig=sig, data=parsed)
        return dict(parsed)


def save_settings(d):
    with settings_lock:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(d), "utf-8")
        os.replace(tmp, SETTINGS_FILE)
        parsed = {"rot": float(d.get("rot", 0)) % 360,
                  "toll_pref": "no_tolls" if d.get("toll_pref") == "no_tolls" else "tolls"}
        _settings_cache.update(sig=_file_sig(SETTINGS_FILE), data=parsed)
    notify_state()


# ---- drive time to DFW: fetched in-app from a source the user picks once in the UI -------------------
# Providers: "none" (default, panel hidden), "home_assistant" (two sensors, e.g. Waze), "tomtom" (live traffic,
# no Home Assistant needed) and "osrm" (free, no key, no traffic). Config lives in DATA_DIR/drive_config.json
# (mode 0600, never in git or the image). Secrets are write-only: the API reports only whether one is set.
DRIVE_PROVIDERS = ("none", "home_assistant", "tomtom", "osrm")
DRIVE_CONFIG_FILE = DATA_DIR / "drive_config.json"
DRIVE_FILE = DATA_DIR / "drive.json"   # DEPRECATED: legacy file pushed by host/drive_sync.py; read only when provider is "none"
DRIVE_HTTP_TIMEOUT = float(os.environ.get("DRIVE_HTTP_TIMEOUT", "8"))
DRIVE_IDLE_SEC = float(os.environ.get("DRIVE_IDLE_SEC", "1800"))   # metered APIs pause when nobody has viewed the app
DRIVE_STALE_SEC = 900
TOMTOM_URL = "https://api.tomtom.com/routing/1/calculateRoute/{o_lat:.5f},{o_lon:.5f}:{d_lat:.5f},{d_lon:.5f}/json"
ENTITY_RE = re.compile(r"[a-z_][a-z0-9_]{0,63}\.[a-z0-9_]{1,127}")
TOKEN_RE = re.compile(r"[A-Za-z0-9._\-]{8,1024}")
TOMTOM_KEY_RE = re.compile(r"[A-Za-z0-9]{16,64}")
drive_config_lock = threading.Lock()
_drive_config_cache = {"sig": None, "data": None}
drive_wake = threading.Event()
drive = {"t": 0.0, "fetching": False, "source": None, "traffic": False, "tolls": None, "no_tolls": None,
         "plain": None, "updated": None, "provider": "none", "last_attempt": None, "last_error": None}


def drive_config_defaults():
    dest_lat = HUB["lat"] if HUB else HOME_LAT
    dest_lon = HUB["lon"] if HUB else HOME_LON
    return {"provider": "none", "interval_min": 3,
            "origin": {"lat": HOME_LAT, "lon": HOME_LON}, "dest": {"lat": dest_lat, "lon": dest_lon},
            "ha": {"url": "", "token": "", "tolls_entity": "sensor.waze_drive_to_dfw_tolls",
                   "no_tolls_entity": "sensor.waze_drive_to_dfw_no_tolls"},
            "tomtom": {"key": ""}}


def _env_drive_config():
    """Optional env overrides (DRIVE_PROVIDER, DRIVE_HA_URL, DRIVE_HA_TOKEN, DRIVE_TOMTOM_KEY); the UI is the main path."""
    cfg = drive_config_defaults()
    p = os.environ.get("DRIVE_PROVIDER", "").strip()
    if p in DRIVE_PROVIDERS:
        cfg["provider"] = p
    cfg["ha"]["url"] = os.environ.get("DRIVE_HA_URL", "").strip().rstrip("/")
    cfg["ha"]["token"] = os.environ.get("DRIVE_HA_TOKEN", "").strip()
    cfg["tomtom"]["key"] = os.environ.get("DRIVE_TOMTOM_KEY", "").strip()
    return cfg


def _valid_url(u):
    from urllib.parse import urlsplit
    if not isinstance(u, str) or len(u) > 200:
        raise ValueError("URL is too long")
    s = urlsplit(u.strip())
    if s.scheme not in ("http", "https") or not s.hostname or s.username or s.password or s.query or s.fragment:
        raise ValueError("URL must look like http://host:8123 or https://host (no login, query or #)")
    return u.strip().rstrip("/")


def _valid_point(p, name):
    lat, lon = float(p["lat"]), float(p["lon"])
    if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError(f"{name} latitude/longitude is out of range")
    return {"lat": round(lat, 5), "lon": round(lon, 5)}


def normalize_drive_config(d, base=None):
    """Validate user input on top of the current config. Blank secrets keep the stored value. Raises ValueError."""
    cfg = json.loads(json.dumps(base or drive_config_defaults()))
    if not isinstance(d, dict):
        raise ValueError("bad request")
    if "provider" in d:
        if d["provider"] not in DRIVE_PROVIDERS:
            raise ValueError("Unknown drive time source")
        cfg["provider"] = d["provider"]
    if "interval_min" in d:
        iv = int(d["interval_min"])
        if not 1 <= iv <= 60:
            raise ValueError("Refresh interval must be 1 to 60 minutes")
        cfg["interval_min"] = iv
    for k in ("origin", "dest"):
        if isinstance(d.get(k), dict):
            cfg[k] = _valid_point(d[k], "Home" if k == "origin" else "Destination")
    ha = d.get("ha") if isinstance(d.get("ha"), dict) else {}
    if "url" in ha:
        cfg["ha"]["url"] = _valid_url(ha["url"]) if str(ha["url"]).strip() else ""
    for k in ("tolls_entity", "no_tolls_entity"):
        if k in ha:
            v = str(ha[k]).strip()
            if v and not ENTITY_RE.fullmatch(v):
                raise ValueError("Entity ids look like sensor.waze_drive_to_dfw_tolls")
            cfg["ha"][k] = v
    if ha.get("clear_token"):
        cfg["ha"]["token"] = ""
    elif str(ha.get("token") or "").strip():
        tok = str(ha["token"]).strip()
        if not TOKEN_RE.fullmatch(tok):
            raise ValueError("That does not look like a Home Assistant long-lived token")
        cfg["ha"]["token"] = tok
    tt = d.get("tomtom") if isinstance(d.get("tomtom"), dict) else {}
    if tt.get("clear_key"):
        cfg["tomtom"]["key"] = ""
    elif str(tt.get("key") or "").strip():
        key = str(tt["key"]).strip()
        if not TOMTOM_KEY_RE.fullmatch(key):
            raise ValueError("That does not look like a TomTom API key")
        cfg["tomtom"]["key"] = key
    if cfg["provider"] == "home_assistant":
        if not cfg["ha"]["url"] or not cfg["ha"]["token"]:
            raise ValueError("Home Assistant needs a URL and a long-lived token")
        if not (cfg["ha"]["tolls_entity"] or cfg["ha"]["no_tolls_entity"]):
            raise ValueError("Home Assistant needs at least one sensor entity id")
    if cfg["provider"] == "tomtom" and not cfg["tomtom"]["key"]:
        raise ValueError("TomTom needs an API key")
    return cfg


def load_drive_config():
    with drive_config_lock:
        sig = _file_sig(DRIVE_CONFIG_FILE)
        if sig is None:
            return _env_drive_config()
        if sig == _drive_config_cache["sig"] and _drive_config_cache["data"] is not None:
            return json.loads(json.dumps(_drive_config_cache["data"]))
        try:
            raw = json.loads(DRIVE_CONFIG_FILE.read_text("utf-8"))
            cfg = normalize_drive_config(raw, drive_config_defaults())
        except Exception as e:
            log(f"drive: config file unreadable ({type(e).__name__}); drive times off")
            cfg = drive_config_defaults()
        _drive_config_cache.update(sig=sig, data=cfg)
        return json.loads(json.dumps(cfg))


def save_drive_config(cfg):
    with drive_config_lock:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = DRIVE_CONFIG_FILE.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, DRIVE_CONFIG_FILE)
        _drive_config_cache.update(sig=_file_sig(DRIVE_CONFIG_FILE), data=json.loads(json.dumps(cfg)))
    drive_wake.set()


def _last4(s):
    return s[-4:] if s and len(s) >= 16 else ""


def drive_config_public(cfg):
    """What GET /api/drive-config returns: never the token or key, only whether one is set."""
    return {"provider": cfg["provider"], "providers": list(DRIVE_PROVIDERS), "interval_min": cfg["interval_min"],
            "origin": cfg["origin"], "dest": cfg["dest"],
            "ha": {"url": cfg["ha"]["url"], "tolls_entity": cfg["ha"]["tolls_entity"],
                   "no_tolls_entity": cfg["ha"]["no_tolls_entity"],
                   "token_set": bool(cfg["ha"]["token"]), "token_last4": _last4(cfg["ha"]["token"])},
            "tomtom": {"key_set": bool(cfg["tomtom"]["key"]), "key_last4": _last4(cfg["tomtom"]["key"])},
            "status": drive_status()}


class DriveError(Exception):
    pass


def _safe_err(e, secrets=()):
    """Short error text with any secret scrubbed (TomTom puts the key in the URL)."""
    if isinstance(e, urllib.error.HTTPError):
        msg = f"HTTP {e.code}"
    elif isinstance(e, urllib.error.URLError):
        msg = f"cannot connect ({type(e.reason).__name__})"
    elif isinstance(e, DriveError):
        msg = str(e)
    else:
        msg = type(e).__name__
    for s in secrets:
        if s:
            msg = msg.replace(s, "***")
    return msg[:160]


def _get_json(url, headers=None, timeout=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout or DRIVE_HTTP_TIMEOUT) as r:
        return json.loads(r.read(1_000_000).decode("utf-8", "replace"))


def parse_ha_state(st):
    """Minutes from a Home Assistant sensor state (Waze reports minutes). None when unknown/unavailable."""
    v = (st or {}).get("state")
    if v in (None, "", "unknown", "unavailable"):
        return None
    m = float(v)
    unit = ((st.get("attributes") or {}).get("unit_of_measurement") or "min").lower()
    if unit in ("s", "sec", "seconds"):
        m /= 60.0
    elif unit in ("h", "hr", "hours"):
        m *= 60.0
    if not math.isfinite(m) or not 0 < m < 24 * 60:
        raise DriveError("sensor value out of range")
    return m


def parse_tomtom(d):
    secs = float(d["routes"][0]["summary"]["travelTimeInSeconds"])
    if not math.isfinite(secs) or not 0 < secs < 86400:
        raise DriveError("route time out of range")
    return secs / 60.0


def fetch_drive_ha(cfg, get=None):
    get = get or _get_json
    ha = cfg["ha"]
    out, errs = {}, []
    for key, ent in (("tolls", ha["tolls_entity"]), ("no_tolls", ha["no_tolls_entity"])):
        out[key] = None
        if not ent:
            continue
        try:
            out[key] = parse_ha_state(get(f"{ha['url']}/api/states/{ent}", {"Authorization": "Bearer " + ha["token"]}))
        except Exception as e:
            errs.append(f"{ent}: {_safe_err(e, (ha['token'],))}")
    if out["tolls"] is None and out["no_tolls"] is None:
        raise DriveError("; ".join(errs) or "sensors unavailable")
    return {"source": "home_assistant", "traffic": True, "plain": None, **out}, ("; ".join(errs) or None)


def fetch_drive_tomtom(cfg, get=None):
    get = get or _get_json
    key, o, d = cfg["tomtom"]["key"], cfg["origin"], cfg["dest"]
    base = TOMTOM_URL.format(o_lat=o["lat"], o_lon=o["lon"], d_lat=d["lat"], d_lon=d["lon"])
    from urllib.parse import urlencode
    out, errs = {}, []
    for k, extra in (("tolls", {}), ("no_tolls", {"avoid": "tollRoads"})):
        q = urlencode({"key": key, "traffic": "true", "travelMode": "car", "routeType": "fastest", **extra})
        try:
            out[k] = parse_tomtom(get(f"{base}?{q}"))
        except Exception as e:
            out[k] = None
            errs.append(f"{k}: {_safe_err(e, (key,))}")
    if out["tolls"] is None and out["no_tolls"] is None:
        raise DriveError("; ".join(errs))
    return {"source": "tomtom", "traffic": True, "plain": None, **out}, ("; ".join(errs) or None)


def fetch_drive_osrm(cfg, get=None):
    get = get or _get_json
    o, d = cfg["origin"], cfg["dest"]
    r = get(f"https://router.project-osrm.org/route/v1/driving/{o['lon']},{o['lat']};{d['lon']},{d['lat']}?overview=false")
    return {"source": "osrm", "traffic": False, "tolls": None, "no_tolls": None,
            "plain": float(r["routes"][0]["duration"]) / 60.0}, None


def read_legacy_drive_file():
    """DEPRECATED path for legacy drive.json sync: honored only while provider is "none" and the file is fresh."""
    try:
        d = json.loads(DRIVE_FILE.read_text("utf-8"))
        up = float(d["updated"])
        if time.time() - up < DRIVE_STALE_SEC and (d.get("tolls") is not None or d.get("no_tolls") is not None):
            return {"source": "file", "traffic": True, "tolls": d.get("tolls"), "no_tolls": d.get("no_tolls"),
                    "plain": None, "updated": up}
    except Exception:
        pass
    return None


DRIVE_FETCHERS = {"home_assistant": fetch_drive_ha, "tomtom": fetch_drive_tomtom, "osrm": fetch_drive_osrm}


def drive_tick(cfg, now=None, get=None, active_since=None):
    """One poll step. Keeps the last good values on failure and records the error (never a secret)."""
    now = now or time.time()
    prov = cfg["provider"]
    if prov != drive["provider"]:
        drive.update(provider=prov, source=None, traffic=False, tolls=None, no_tolls=None, plain=None,
                     updated=None, last_attempt=None, last_error=None)
        log(f"drive: provider {prov}")
    if prov == "none":
        new = read_legacy_drive_file()
        if new:
            drive.update(new, last_error=None)
        drive["last_attempt"] = now
        return False
    if drive["last_attempt"] and now - drive["last_attempt"] < cfg["interval_min"] * 60:
        return False
    if (prov == "tomtom" and drive["updated"] and active_since is not None
            and now - active_since > DRIVE_IDLE_SEC):
        return False   # nobody is looking; save the metered free tier
    drive["last_attempt"] = now
    try:
        new, warn = DRIVE_FETCHERS[prov](cfg, get)
        drive.update(new, updated=now, last_error=warn)
        return True
    except Exception as e:
        secrets = (cfg["ha"]["token"], cfg["tomtom"]["key"])
        drive["last_error"] = _safe_err(e, secrets)
        log(f"drive: {prov} refresh failed ({drive['last_error']}); keeping last good values")
        return False


def drive_loop():
    while True:
        forced = drive_wake.is_set()   # config was just saved: fetch now instead of waiting for the interval
        drive_wake.clear()
        try:
            cfg = load_drive_config()
            if forced:
                drive["last_attempt"] = None
            drive_tick(cfg, active_since=last_activity)
        except Exception as e:
            log(f"drive: loop error ({type(e).__name__})")
        drive_wake.wait(timeout=15)


def drive_status():
    return {"provider": drive["provider"], "source": drive["source"], "last_success": drive["updated"],
            "last_attempt": drive["last_attempt"], "last_error": drive["last_error"]}


def drive_public(pref, now=None):
    now = now or time.time()
    fresh = bool(drive["updated"]) and now - drive["updated"] < max(DRIVE_STALE_SEC, 4 * 60 * load_drive_config()["interval_min"])
    t, n, p = (drive["tolls"], drive["no_tolls"], drive["plain"]) if fresh else (None, None, None)
    use = (t if pref == "tolls" else n)
    if use is None:
        use = n if t is None else t
    if use is None:
        use = p
    return {"source": drive["source"] if fresh else None, "traffic": bool(drive["traffic"]) and fresh,
            "tolls_min": None if t is None else round(t), "no_tolls_min": None if n is None else round(n),
            "plain_min": None if p is None else round(p), "use_min": None if use is None else round(use),
            "pref": pref, "age_s": None if not drive["updated"] else round(now - drive["updated"])}


US_CARRIERS = {"AA", "UA", "DL", "WN", "NK", "F9", "B6", "AS", "HA", "G4", "SY", "OO", "YX", "MQ", "9E", "QX", "YV",
               "ZW", "G7", "C5", "EV", "PT", "AX", "5X", "FX", "3S"}
TERMINAL_D = {"EK", "QR", "BA", "LH", "AF", "KL", "TK", "JL", "KE", "QF", "IB", "EI", "EY", "AM", "AV"}
TERMINAL_E = {"WN", "DL", "UA", "NK"}
ICAO_TO_IATA = {v: k for k, v in IATA_TO_ICAO.items()}


def carrier_of(query):
    m = re.fullmatch(r"([A-Z0-9]{2})(\d{1,4}[A-Z]?)", query)
    if m and m.group(1) in IATA_TO_ICAO:
        return m.group(1)
    m = re.fullmatch(r"([A-Z]{3})\d{1,4}[A-Z]{0,2}", query)
    if m and m.group(1) in ICAO_TO_IATA:
        return ICAO_TO_IATA[m.group(1)]
    return None


def leave_hint(item, hit, pref):
    """Leave-by = landing ETA + time to deplane/bags - drive time. International: 60 min, otherwise 35."""
    car = carrier_of(item["query"]) or (carrier_of(hit["callsign"]) if hit and hit.get("callsign") else None)
    intl = bool(car) and car not in US_CARRIERS
    is_dfw = bool(HUB and HUB.get("code") == "DFW")
    terminal = ("D" if car in TERMINAL_D else "E" if car in TERMINAL_E else None) if is_dfw else None
    out = {"intl": intl, "terminal": terminal, "buffer_min": 60 if intl else 35,
           "leave_by": None, "leave_in_min": None, "drive_min": None}
    dm = drive_public(pref)["use_min"]
    if hit is None or hit["ground"] or hit["eta_min"] is None or dm is None:
        return out
    leave_in = hit["eta_min"] + out["buffer_min"] - dm
    out.update(drive_min=dm, leave_in_min=leave_in, leave_by=int(time.time() + leave_in * 60))
    return out


# ---- watch list -------------------------------------------------------------
WATCH_FILE = DATA_DIR / "watched.json"
watch_lock = threading.RLock()
_watch_cache = {"sig": None, "data": []}


def load_watch():
    with watch_lock:
        sig = _file_sig(WATCH_FILE)
        if sig is None:
            _watch_cache.update(sig=None, data=[])
            return []
        if sig == _watch_cache["sig"]:
            return [dict(i) for i in _watch_cache["data"]]
        try:
            items = json.loads(WATCH_FILE.read_text("utf-8"))
            if not isinstance(items, list):
                items = []
        except Exception:
            items = []
        _watch_cache.update(sig=sig, data=items)
        return [dict(i) for i in items]


def save_watch(items):
    with watch_lock:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = WATCH_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(items, indent=1), "utf-8")
        os.replace(tmp, WATCH_FILE)
        _watch_cache.update(sig=_file_sig(WATCH_FILE), data=[dict(i) for i in items])
    notify_state()


def norm_query(q):
    return re.sub(r"[\s_-]+", "", q or "").upper()[:12]


def candidates(q):
    """Return list of (kind, value) lookups for what the user typed."""
    out = []
    m = re.fullmatch(r"([A-Z0-9]{2})(\d{1,4}[A-Z]?)", q)
    if m and m.group(1) in IATA_TO_ICAO:
        out.append(("callsign", IATA_TO_ICAO[m.group(1)] + m.group(2)))
    if re.fullmatch(r"[A-Z]{3}\d{1,4}[A-Z]{0,2}", q):
        out.append(("callsign", q))
    if re.fullmatch(r"[0-9A-F]{6}", q):
        out.append(("hex", q))
    if re.fullmatch(r"[A-Z0-9]{3,8}", q) and not out or re.fullmatch(r"N\d[A-Z0-9]{0,4}", q):
        out.append(("reg", q))
    if not out:
        out.append(("callsign", q))
    return out


def match_local(cands, aircraft):
    for kind, v in cands:
        for ac in aircraft.values():
            if kind == "callsign" and ac["callsign"].upper() == v:
                return ac
            if kind == "hex" and ac["hex"] == v:
                return ac
            if kind == "reg" and ac["reg"].replace("-", "").upper() == v:
                return ac
    return None


def fmt_ft(n):
    return f"{n:,} ft"


def watch_status(item, ac):
    who = item.get("label") or item["query"]
    fl = item["query"]
    if ac is None:
        return "not_found", f"{who}'s flight {fl} isn't airborne or in range of the feeds yet. Still watching."
    if ac["ground"]:
        return "ground", f"{who} is on {fl}, which shows on the ground right now (not airborne yet, or already landed). Still watching."
    bits = [f"now {ac['d_home']:.0f} mi from home"]
    if ac["alt"] is not None:
        bits.append(fmt_ft(ac["alt"]))
    if ac["gs"] is not None:
        bits.append(f"{ac['gs']} kt")
    hub_code = HUB["code"] if HUB else ""
    if hub_code and (ac["landing_dfw"] or ac["toward_dfw"]):
        bits.append(f"heading to {hub_code}")
        if ac["eta_min"] is not None:
            bits.append("landing in ~1 min" if ac["eta_min"] <= 1 else f"landing in ~{ac['eta_min']} min")
        status = "landing" if ac["landing_dfw"] else "inbound"
    else:
        if hub_code and ac.get("d_dfw") is not None:
            bits.append(f"{ac['d_dfw']:.0f} mi from {hub_code}, not heading to it")
        status = "airborne"
    return status, f"{who} is on {fl}, " + ", ".join(bits) + " (ETA is approximate)."


def record_overhead(ac, now):
    """Track aircraft passing within OVERHEAD_RADIUS_MI of home (rolling 30-min log, deduplicated per pass)."""
    for hx, a in ac.items():
        if a.get("ground") or a.get("alt") is None or a.get("d_home") is None:
            continue
        if a["d_home"] > OVERHEAD_RADIUS_MI:
            continue
        dz_m = max(0.0, a["alt"] * 0.3048 - HOME_ELEV_M)
        horiz_m = max(1.0, a["d_home"] * 1609.344)
        el_deg = round(math.degrees(math.atan2(dz_m, horiz_m)))
        existing = None
        for p in reversed(overhead_log):
            if p["hex"] == hx and now - p["last_at"] <= 300:
                existing = p
                break
        if existing is not None:
            existing["last_at"] = now
            for k in ("callsign", "reg", "type", "category", "kind", "squawk", "emergency"):
                if a.get(k):
                    existing[k] = a[k]
            if a.get("mil"):
                existing["mil"] = True
            if a.get("biz"):
                existing["biz"] = True
            if a.get("landing_dfw"):
                existing["landing_dfw"] = True
            if a["d_home"] < existing["min_d_mi"]:
                existing.update(
                    min_d_mi=a["d_home"], max_el_deg=max(existing["max_el_deg"], el_deg),
                    alt=a["alt"], gs=a["gs"], vrate=a["vrate"], track=a["track"],
                    lat=a["lat"], lon=a["lon"], d_dfw=a["d_dfw"], closest_at=now,
                )
            elif el_deg > existing["max_el_deg"]:
                existing["max_el_deg"] = el_deg
        else:
            overhead_log.append({
                "hex": hx, "callsign": a.get("callsign") or "", "reg": a.get("reg") or "",
                "type": a.get("type") or "", "category": a.get("category") or "",
                "kind": a.get("kind") or "jet", "mil": bool(a.get("mil")), "biz": bool(a.get("biz")),
                "squawk": a.get("squawk") or "",
                "emergency": a.get("emergency") or "",
                "min_d_mi": a["d_home"], "max_el_deg": el_deg,
                "alt": a["alt"], "gs": a["gs"], "vrate": a["vrate"], "track": a["track"],
                "lat": a["lat"], "lon": a["lon"], "d_dfw": a["d_dfw"],
                "landing_dfw": bool(a.get("landing_dfw")),
                "first_at": now, "closest_at": now, "last_at": now,
            })
    overhead_log[:] = [p for p in overhead_log if now - p["last_at"] <= OVERHEAD_TTL_SEC][-OVERHEAD_MAX:]


def recent_overhead_public(ac, watched_hexes, now):
    """Return recent overhead passes sorted most-recent first, enriched with live route/GA hints."""
    items = [p for p in overhead_log if now - p["last_at"] <= OVERHEAD_TTL_SEC]
    items.sort(key=lambda p: p["closest_at"], reverse=True)
    out = []
    for p in items[:20]:
        ga, hint = attach_ga(p)
        rt = resolve_route(p.get("callsign") or "", p.get("reg") or "", p["lat"], p["lon"])
        live_ac = ac.get(p["hex"])
        out.append({
            **p,
            "d_home": p["min_d_mi"],
            "ga": ga, "hint": hint, "route": rt,
            "owner": resolve_owner(p["hex"], auto=True),
            "watched": p["hex"] in watched_hexes,
            "active": bool(live_ac and not live_ac.get("ground") and live_ac.get("d_home", 99) <= OVERHEAD_RADIUS_MI),
            "live": bool(live_ac),
        })
    return out


def refresh(force=False):
    """Poll the feeds if the cache is older than the current poll interval. Network I/O runs outside lock."""
    global poll_now, ok_streak, limited_flag, force_refresh
    with fetch_lock:
        now = time.time()
        with lock:
            if not force and not force_refresh and now - cache["t"] < poll_now:
                return
            force_refresh = False
        limited_flag = False
        fetched_ok = False
        src, err_str, ac = None, None, None
        try:
            src, lst = fetch_area()
            ac = {}
            for raw in lst:
                n = norm_ac(raw)
                if n and n["hex"]:
                    ac[n["hex"]] = n
            fetched_ok = True
        except Exception as e:
            err_str = str(e)
            with lock:
                ac = dict(cache["aircraft"])
        # watched planes that are outside the area feed (also outside lock)
        for item in load_watch():
            cands = candidates(item["query"])
            if match_local(cands, ac):
                continue
            hit = lookups.get(item["id"])
            if hit and now - hit["t"] < 5:
                found = hit["ac"]
            else:
                found = None
                for kind, v in cands:
                    raw = lookup_remote(kind, v)
                    if raw:
                        found = norm_ac(raw)
                        break
                lookups[item["id"]] = {"t": now, "ac": found}
            if found and found["seen_pos"] < 120:
                ac[found["hex"]] = dict(found, outside=True)
        done_t = time.time()
        with lock:
            cache["t"] = done_t
            if fetched_ok:
                cache.update(source=src, ok=True, aircraft=ac, error=None)
                if limited_flag:
                    ok_streak = 0
                    new = min(POLL_MAX_SEC, max(5.0, poll_now * 1.5))
                    if new != poll_now:
                        log(f"rate limited by a feed (429): slowing shared poll {poll_now:.1f}s -> {new:.1f}s")
                        poll_now = new
                else:
                    ok_streak += 1
                    if poll_now > POLL_BASE_SEC and ok_streak >= 5:
                        new = max(POLL_BASE_SEC, poll_now - 1.0)
                        log(f"feeds healthy: speeding shared poll {poll_now:.1f}s -> {new:.1f}s")
                        poll_now, ok_streak = new, 0
            else:
                cache.update(ok=False, error=err_str, aircraft=ac)
                ok_streak = 0
                new = min(POLL_MAX_SEC, max(5.0, poll_now * 1.5))
                if new != poll_now:
                    log(f"feeds failing ({err_str}): slowing shared poll {poll_now:.1f}s -> {new:.1f}s")
                    poll_now = new
            for hx, a in ac.items():
                dq = trails.setdefault(hx, deque(maxlen=360))
                if not dq or (dq[-1][0], dq[-1][1]) != (a["lat"], a["lon"]):
                    dq.append((a["lat"], a["lon"], done_t, a["alt"]))
            for hx in [h for h, d in trails.items() if done_t - d[-1][2] > 900]:
                del trails[hx]
            record_overhead(ac, done_t)
            global dfw_flow_state
            dfw_flow_state = dfw_flow.infer_hub_flow(HUB, wx["stations"], ac.values())
        poll_done.set()
        notify_state()


def poll_loop():
    """Background poller: keeps /api/state instant and pauses automatically when nobody has the page open."""
    while True:
        poll_event.wait(timeout=1.0)
        poll_event.clear()
        if time.time() - last_activity > 45 and sse_clients <= 0 and not force_refresh:
            continue
        if force_refresh or time.time() - cache["t"] >= poll_now:
            refresh()



# ---- routes (adsb.lol routeset, then adsbdb / VRS standing data), local fields, METAR ----
def load_nearby_airports(home_lat, home_lon):
    """Load optional user-mounted DATA_DIR/nearby_airports.json, else bundled file filtered within 80 mi."""
    custom = DATA_DIR / "nearby_airports.json"
    src = custom if custom.is_file() else (Path(__file__).parent / "nearby_airports.json")
    try:
        items = json.loads(src.read_text("utf-8")).get("airports") or []
        return [a for a in items if a.get("lat") is not None and a.get("lon") is not None
                and haversine_mi(home_lat, home_lon, float(a["lat"]), float(a["lon"])) <= 80.0]
    except Exception:
        return []


NEARBY = load_nearby_airports(HOME_LAT, HOME_LON)
ROUTE_FILE = CACHE_DIR / "routes.json"
route_mem = {}
route_q, route_qset = [], set()
route_lock = threading.Lock()
route_dirty = False
routeset_until = 0.0
wx = {"t": 0.0, "fetching": False, "stations": {}}
WX_TTL = 600


def _prune_route_cache_locked(now=None):
    """Drop expired entries and cap route_mem to ROUTE_MEM_MAX (evicting oldest first). Caller holds route_lock."""
    now = time.time() if now is None else now
    expired = [k for k, v in route_mem.items()
               if now - float(v.get("t", 0)) > (routes_lib.TTL_HIT if v.get("data") else routes_lib.TTL_MISS)]
    for k in expired:
        del route_mem[k]
    if len(route_mem) > ROUTE_MEM_MAX:
        drop = sorted(route_mem.items(), key=lambda kv: float(kv[1].get("t", 0)))[:len(route_mem) - ROUTE_MEM_MAX]
        for k, _ in drop:
            del route_mem[k]


def prune_route_cache(now=None):
    with route_lock:
        _prune_route_cache_locked(now)


def load_route_cache():
    try:
        raw = json.loads(ROUTE_FILE.read_text("utf-8"))
        now = time.time()
        with route_lock:
            for k, v in raw.items():
                if now - float(v.get("t", 0)) < routes_lib.TTL_HIT:
                    route_mem[k] = v
            _prune_route_cache_locked(now)
    except Exception:
        pass



def _merge_disk_cache(path, snap, ttl_of):
    """Fold in fresh entries another process (another gateway station) wrote to a shared cache file."""
    try:
        disk = json.loads(path.read_text("utf-8"))
    except Exception:
        return snap
    if not isinstance(disk, dict):
        return snap
    now = time.time()
    out = dict(snap)
    for k, v in disk.items():
        if not isinstance(v, dict):
            continue
        t = float(v.get("t", 0) or 0)
        if now - t >= ttl_of(v):
            continue
        cur = out.get(k)
        if cur is None or t > float(cur.get("t", 0) or 0):
            out[k] = v
    return out


def save_route_cache():
    global route_dirty
    try:
        with route_lock:
            _prune_route_cache_locked()
            snap = dict(route_mem)
            route_dirty = False
        snap = _merge_disk_cache(ROUTE_FILE, snap, lambda v: routes_lib.TTL_HIT if v.get("data") else routes_lib.TTL_MISS)
        ROUTE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = ROUTE_FILE.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(snap), "utf-8")
        os.replace(tmp, ROUTE_FILE)
    except Exception as e:
        log(f"route cache save failed ({type(e).__name__})")


def cached_route(cs):
    e = route_mem.get(cs)
    if not e:
        return "miss"
    ttl = routes_lib.TTL_HIT if e.get("data") else routes_lib.TTL_MISS
    if time.time() - e["t"] > ttl:
        return "miss"
    return e.get("data")


def enqueue_routes(keys):
    with route_lock:
        for cs in keys:
            if not cs or cs in route_qset:
                continue
            if cached_route(cs) != "miss":
                continue
            route_qset.add(cs)
            route_q.append(cs)


def remember_route(cs, data):
    global route_dirty
    with route_lock:
        now = time.time()
        route_mem[cs] = {"t": now, "data": data}
        route_dirty = True
        route_qset.discard(cs)
        if cs in route_q:
            route_q.remove(cs)
        if len(route_mem) > ROUTE_MEM_MAX:
            _prune_route_cache_locked(now)


def _strip_route(rt):
    if not rt:
        return None
    return {k: rt[k] for k in ("short", "long", "from", "to", "from_city", "to_city",
                               "from_name", "to_name", "via", "uncertain", "source") if k in rt}


def resolve_route_full(callsign, reg, lat, lon):
    keys = routes_lib.lookup_keys(callsign, reg)
    enqueue_routes(keys)
    for k in keys:
        hit = cached_route(k)
        if hit != "miss":
            return hit
    return None


def resolve_route(callsign, reg, lat, lon):
    return _strip_route(resolve_route_full(callsign, reg, lat, lon))


def build_track(hx):
    """Full recorded local ADS-B track + origin/destination airport coordinates for a selected aircraft."""
    hx = (hx or "").upper().lstrip("~")
    with lock:
        a = cache["aircraft"].get(hx)
        if a is None:
            for p in reversed(overhead_log):
                if p["hex"] == hx:
                    a = p
                    break
        dq = list(trails.get(hx, []))
    default_alt = (a.get("alt") or 0) if a else 0
    trail = [[round(p[0], 4), round(p[1], 4), p[3] if p[3] is not None else default_alt, round(p[2], 1)] for p in dq]
    rt_full = resolve_route_full(a.get("callsign") or "", a.get("reg") or "", a["lat"], a["lon"]) if a else None
    route_pts = []
    if rt_full and rt_full.get("airports"):
        for apt in rt_full["airports"]:
            if apt.get("lat") is not None and apt.get("lon") is not None:
                route_pts.append({
                    "code": apt.get("code") or "",
                    "name": apt.get("name") or "",
                    "city": apt.get("city") or "",
                    "lat": round(float(apt["lat"]), 4),
                    "lon": round(float(apt["lon"]), 4),
                })
    owner = resolve_owner(hx, auto=True, priority=True)
    return {
        "hex": hx,
        "trail": trail,
        "route": _strip_route(rt_full),
        "route_pts": route_pts if len(route_pts) >= 2 else [],
        "owner": owner,
    }


def fetch_routeset(planes):
    global routeset_until
    if time.time() < routeset_until or not planes:
        return False
    try:
        body = {"planes": [{"callsign": cs, "lat": float(lat or 0), "lng": float(lon or 0)} for cs, lat, lon in planes[:100]]}
        code, items = http_pool.POOL.request_json(
            "https://api.adsb.lol/api/0/routeset", method="POST",
            body=json.dumps(body).encode(),
            headers=adsb_headers("https://api.adsb.lol/api/0/routeset", {"Content-Type": "application/json"}),
            timeout=12, max_bytes=2_000_000,
        )
        if not items:
            routeset_until = time.time() + 900
            log(f"routeset returned empty (HTTP {code}); backing off 15 min and using fallbacks")
            return False
        if not isinstance(items, list):
            return False
        by = {}
        for it in items:
            if isinstance(it, dict) and it.get("callsign"):
                by[it["callsign"].strip().upper()] = it
        n_hit = 0
        for cs, lat, lon in planes:
            it = by.get(cs)
            parsed = routes_lib.parse_routeset_item(it, lat, lon) if it else None
            if parsed:
                n_hit += 1
            remember_route(cs, parsed)
        log(f"routeset: {len(planes)} requested, {n_hit} with a route")
        return True
    except urllib.error.HTTPError as e:
        if e.code == 429:
            routeset_until = time.time() + 900
            log("routeset 429: backing off 15 min")
        else:
            log(f"routeset HTTP {e.code}")
        return False
    except Exception as e:
        log(f"routeset failed ({type(e).__name__})")
        return False


def fetch_vrs(cs, lat, lon):
    try:
        d = http_json(f"https://vrs-standing-data.adsb.lol/routes/{cs[:2]}/{cs}.json", timeout=6)
        if isinstance(d, dict):
            d["_source"] = "vrs"
            return routes_lib.parse_routeset_item(d, lat, lon)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            log(f"vrs {cs}: HTTP {e.code}")
    except Exception as e:
        log(f"vrs {cs}: {type(e).__name__}")
    return None


def fetch_adsbdb(cs, lat, lon):
    try:
        return routes_lib.parse_adsbdb(http_json(f"https://api.adsbdb.com/v0/callsign/{urllib.request.quote(cs)}", timeout=8), lat, lon)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            log(f"adsbdb {cs}: HTTP {e.code}")
    except Exception as e:
        log(f"adsbdb {cs}: {type(e).__name__}")
    return None


def route_worker():
    last_save = 0.0
    while True:
        time.sleep(1.0)
        with route_lock:
            batch = route_q[:40]; del route_q[:40]
        if not batch:
            continue
        with lock:
            pos = { (a.get("callsign") or "").upper(): (a["lat"], a["lon"]) for a in cache["aircraft"].values() if a.get("callsign") }
        planes = [(cs, *(pos.get(cs) or (HOME_LAT, HOME_LON))) for cs in batch]
        if not fetch_routeset(planes):
            for cs, lat, lon in planes:
                if cached_route(cs) != "miss":
                    continue
                data = None
                if routes_lib.lookup_keys(cs):
                    data = fetch_vrs(cs, lat, lon)
                    time.sleep(0.15)
                    if data is None:
                        data = fetch_adsbdb(cs, lat, lon)
                        time.sleep(0.25)
                remember_route(cs, data)
        now = time.time()
        if now - last_save > 30:
            save_route_cache()
            last_save = now


# ---- aircraft registered owner lookup (adsbdb.com primary, hexdb.io fallback) ----
OWNER_FILE = CACHE_DIR / "aircraft_owners.json"
owner_mem = {}
owner_q, owner_qset = [], set()
owner_lock = threading.Lock()
owner_wake = threading.Event()
owner_dirty = False
owner_backoff = {"adsbdb": 0.0, "hexdb": 0.0}


def _prune_owner_cache_locked(now=None):
    """Drop expired entries and cap owner_mem to OWNER_MEM_MAX. Caller holds owner_lock."""
    now = time.time() if now is None else now
    expired = [k for k, v in owner_mem.items()
               if now - float(v.get("t", 0)) > (owners_lib.TTL_HIT if v.get("data") else owners_lib.TTL_MISS)]
    for k in expired:
        del owner_mem[k]
    if len(owner_mem) > OWNER_MEM_MAX:
        drop = sorted(owner_mem.items(), key=lambda kv: float(kv[1].get("t", 0)))[:len(owner_mem) - OWNER_MEM_MAX]
        for k, _ in drop:
            del owner_mem[k]


def prune_owner_cache(now=None):
    with owner_lock:
        _prune_owner_cache_locked(now)


def load_owner_cache():
    try:
        raw = json.loads(OWNER_FILE.read_text("utf-8"))
        now = time.time()
        with owner_lock:
            for k, v in raw.items():
                hx = owners_lib.valid_hex(k)
                if hx and isinstance(v, dict) and now - float(v.get("t", 0)) < owners_lib.TTL_HIT:
                    owner_mem[hx] = v
            _prune_owner_cache_locked(now)
    except Exception:
        pass


def save_owner_cache():
    global owner_dirty
    try:
        with owner_lock:
            _prune_owner_cache_locked()
            snap = dict(owner_mem)
            owner_dirty = False
        snap = _merge_disk_cache(OWNER_FILE, snap, lambda v: owners_lib.TTL_HIT if v.get("data") else owners_lib.TTL_MISS)
        OWNER_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = OWNER_FILE.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(snap), "utf-8")
        os.replace(tmp, OWNER_FILE)
    except Exception as e:
        log(f"owner cache save failed ({type(e).__name__})")


def cached_owner(hx):
    hx = owners_lib.valid_hex(hx)
    if not hx:
        return None
    e = owner_mem.get(hx)
    if not e:
        return "miss"
    ttl = owners_lib.TTL_HIT if e.get("data") else owners_lib.TTL_MISS
    if time.time() - float(e.get("t", 0)) > ttl:
        return "miss"
    return e.get("data")


def enqueue_owner(hx, priority=False):
    hx = owners_lib.valid_hex(hx)
    if not hx:
        return
    with owner_lock:
        if cached_owner(hx) != "miss":
            return
        if hx in owner_qset:
            if priority and hx in owner_q:
                owner_q.remove(hx)
                owner_q.insert(0, hx)
                owner_wake.set()
            return
        owner_qset.add(hx)
        if priority:
            owner_q.insert(0, hx)
        else:
            owner_q.append(hx)
        owner_wake.set()


def remember_owner(hx, data):
    global owner_dirty
    hx = owners_lib.valid_hex(hx)
    if not hx:
        return
    with owner_lock:
        now = time.time()
        owner_mem[hx] = {"t": now, "data": data}
        owner_dirty = True
        owner_qset.discard(hx)
        if hx in owner_q:
            owner_q.remove(hx)
        if len(owner_mem) > OWNER_MEM_MAX:
            _prune_owner_cache_locked(now)


def resolve_owner(hx, auto=False, priority=False):
    hx = owners_lib.valid_hex(hx)
    if not hx:
        return None
    hit = cached_owner(hx)
    if hit != "miss":
        return hit
    if auto:
        enqueue_owner(hx, priority=priority)
    return None


def fetch_owner_adsbdb(hx):
    if time.time() < owner_backoff["adsbdb"]:
        return "skip"
    try:
        data = http_json(f"https://api.adsbdb.com/v0/aircraft/{hx}", timeout=7)
        return owners_lib.parse_adsbdb_aircraft(data)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        if e.code == 429:
            owner_backoff["adsbdb"] = time.time() + 600
            log("owner adsbdb 429: backing off 10 min")
            return "skip"
        log(f"owner adsbdb {hx}: HTTP {e.code}")
        return "err"
    except Exception as e:
        log(f"owner adsbdb {hx}: {type(e).__name__}")
        return "err"


def fetch_owner_hexdb(hx):
    if time.time() < owner_backoff["hexdb"]:
        return "skip"
    try:
        data = http_json(f"https://hexdb.io/api/v1/aircraft/{hx}", timeout=7)
        return owners_lib.parse_hexdb_aircraft(data)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        if e.code == 429:
            owner_backoff["hexdb"] = time.time() + 600
            log("owner hexdb 429: backing off 10 min")
            return "skip"
        log(f"owner hexdb {hx}: HTTP {e.code}")
        return "err"
    except Exception as e:
        log(f"owner hexdb {hx}: {type(e).__name__}")
        return "err"


def fetch_owner(hx):
    """Look up aircraft registered owner via adsbdb.com with hexdb.io fallback.

    Returns (record_or_None, should_cache). Only caches misses when at least one
    upstream source answered definitively (200/404) so transient outages retry later.
    """
    res1 = fetch_owner_adsbdb(hx)
    if isinstance(res1, dict):
        return res1, True
    res2 = fetch_owner_hexdb(hx)
    if isinstance(res2, dict):
        return res2, True
    answered = (res1 is None) or (res2 is None)
    return None, answered


def owner_worker():
    last_save = 0.0
    while True:
        owner_wake.wait(timeout=1.5)
        owner_wake.clear()
        resolved_any = False
        while True:
            with owner_lock:
                hx = owner_q.pop(0) if owner_q else None
                if hx:
                    owner_qset.discard(hx)
            if not hx:
                break
            if cached_owner(hx) != "miss":
                continue
            rec, cacheable = fetch_owner(hx)
            if cacheable:
                remember_owner(hx, rec)
                if rec:
                    resolved_any = True
            time.sleep(0.35)
        if resolved_any:
            notify_state()
        now = time.time()
        if owner_dirty and now - last_save > 60:
            save_owner_cache()
            last_save = now


def wx_brief(raw):
    if not raw:
        return None
    clouds = raw.get("clouds") or []
    if clouds:
        c = ", ".join(f"{x.get('cover')} {int(x['base']):,} ft" if x.get("base") else str(x.get("cover") or "") for x in clouds)
    else:
        c = raw.get("cover") or ""
    gust = f"G{raw['wgst']}" if raw.get("wgst") else ""
    wind = f"{raw['wdir']}° {raw.get('wspd')}{gust} kt" if raw.get("wdir") is not None else None
    temp_c = raw.get("temp")
    return {
        "station": raw.get("icaoId"), "raw": raw.get("rawOb") or "",
        "wind": wind, "wdir": raw.get("wdir"), "wspd": raw.get("wspd"),
        "vis": (str(raw.get("visib")) + " SM") if raw.get("visib") is not None else None,
        "clouds": c, "temp_f": None if temp_c is None else round(temp_c * 9 / 5 + 32),
        "flt": raw.get("fltCat"), "when": raw.get("obsTime"),
        "brief": " · ".join(x for x in [raw.get("fltCat"), wind, c] if x),
    }


def metar_url():
    if METAR_STATIONS:
        return "https://aviationweather.gov/api/data/metar?ids=" + ",".join(METAR_STATIONS) + "&format=json"
    ids = []
    for a in NEARBY:
        m = a.get("metar")
        if m and m not in ids:
            ids.append(m)
    if ids:
        return "https://aviationweather.gov/api/data/metar?ids=" + ",".join(ids) + "&format=json"
    # Auto-discover METAR stations within ~30 mi of HOME_LAT/HOME_LON anywhere on Earth
    la0, la1 = max(-89.0, HOME_LAT - 0.45), min(89.0, HOME_LAT + 0.45)
    lo0, lo1 = max(-179.9, HOME_LON - 0.55), min(179.9, HOME_LON + 0.55)
    return f"https://aviationweather.gov/api/data/metar?bbox={la0:.3f},{lo0:.3f},{la1:.3f},{lo1:.3f}&format=json"


def refresh_wx():
    global dfw_flow_state
    try:
        _, data = http_pool.POOL.request_json(
            metar_url(),
            headers={"User-Agent": UA, "Accept": "application/json"}, timeout=8, max_bytes=200_000
        )
        st = {}
        for item in (data or [])[:12]:
            p = wx_brief(item)
            if p and p["station"]:
                st[p["station"]] = p
        wx["stations"] = st
        with lock:
            dfw_flow_state = dfw_flow.infer_hub_flow(HUB, wx["stations"], cache["aircraft"].values())
    except Exception as e:
        log(f"metar failed ({type(e).__name__})")
    finally:
        wx["t"] = time.time()
        wx["fetching"] = False


def maybe_refresh_wx():
    if not wx["fetching"] and time.time() - wx["t"] > WX_TTL:
        wx["fetching"] = True
        threading.Thread(target=refresh_wx, daemon=True).start()


def nearby_public():
    out = []
    for a in NEARBY:
        sta = a.get("metar")
        w = wx["stations"].get(sta) if sta else None
        item = {k: a[k] for k in ("code", "ident", "name", "city", "lat", "lon", "elev_ft", "metar", "runways") if k in a}
        item["d_home"] = round(haversine_mi(HOME_LAT, HOME_LON, a["lat"], a["lon"]), 1)
        if w:
            item["weather"] = dict(w)
            if a.get("metar_note"):
                item["weather"]["note"] = a["metar_note"]
        elif a.get("metar_note"):
            item["weather"] = {"note": a["metar_note"]}
        out.append(item)
    return out


def callsign_of_query(q):
    for kind, v in candidates(norm_query(q)):
        if kind == "callsign":
            return v
    return norm_query(q)


def attach_ga(ac):
    ga = routes_lib.is_ga(ac.get("callsign") or "", ac.get("reg") or "")
    if not ga:
        return False, None
    alt = ac.get("alt")
    if ac.get("ground"):
        best = None
        for a in NEARBY:
            nm = haversine_mi(ac["lat"], ac["lon"], a["lat"], a["lon"]) * 0.868976
            if best is None or nm < best[0]:
                best = (nm, a)
        if best and best[0] <= 3:
            alt = best[1]["elev_ft"]
    return True, routes_lib.nearby_hint(ac.get("lat"), ac.get("lon"), alt, ac.get("vrate") or 0, NEARBY)


def parse_rainviewer_payload(raw):
    """Validate RainViewer weather-maps.json and return normalized tile metadata."""
    if not isinstance(raw, dict):
        return None
    host = str(raw.get("host") or "").strip().rstrip("/")
    if host != RAINVIEWER_HOST:
        return None
    past = (raw.get("radar") or {}).get("past") or []
    frames = []
    for item in past:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").strip()
        ts = item.get("time")
        if not isinstance(ts, (int, float)) or not re.fullmatch(r"/v2/radar/[A-Za-z0-9_-]{1,64}", path):
            continue
        frames.append({
            "time": int(ts),
            "tile_url": f"{host}{path}/256/{{z}}/{{x}}/{{y}}/2/1_1.png",
        })
    if not frames:
        return None
    latest = frames[-1]
    return {
        "ok": True,
        "provider": "rainviewer",
        "default_provider": RADAR_DEFAULT,
        "tile_url": latest["tile_url"],
        "time": latest["time"],
        "max_native_zoom": 7,
        "frames": frames[-6:],
    }


def get_rainviewer_radar(now=None, get=None):
    """Fetch and cache the latest RainViewer global radar index (5-min TTL)."""
    now = time.time() if now is None else now
    get = get or _get_json
    with radar_lock:
        if radar_cache["data"] and now - radar_cache["t"] < RAINVIEWER_TTL_SEC:
            return dict(radar_cache["data"])
    err = None
    parsed = None
    try:
        raw = get(RAINVIEWER_URL, timeout=6.0)
        parsed = parse_rainviewer_payload(raw)
        if not parsed:
            err = "invalid RainViewer payload"
    except Exception as e:
        err = f"{type(e).__name__}"
    with radar_lock:
        if parsed:
            radar_cache["t"] = now
            radar_cache["data"] = parsed
            radar_cache["error"] = None
            return dict(parsed)
        radar_cache["error"] = err
        if radar_cache["data"] and now - radar_cache["t"] < RAINVIEWER_MAX_STALE_SEC:
            stale = dict(radar_cache["data"])
            stale["stale"] = True
            return stale
    return {"ok": False, "provider": "rainviewer", "default_provider": RADAR_DEFAULT, "error": err or "unavailable"}


def build_meta():
    maybe_refresh_wx()
    return {
        "home": {"lat": HOME_LAT, "lon": HOME_LON, "elev_m": HOME_ELEV_M},
        "hub": HUB,
        "read_only": READ_ONLY,
        "units": UNITS,
        "radar_default": RADAR_DEFAULT,
        "airports": {k: {"lat": v[0], "lon": v[1], "name": v[2]} for k, v in AIRPORTS.items()},
        "nearby": nearby_public(),
        "dfw_flow": dfw_flow_state,
        "default_radius_mi": DEFAULT_RADIUS_MI, "max_radius_mi": FETCH_RADIUS_MI,
        "overhead_radius_mi": OVERHEAD_RADIUS_MI,
    }


def _update_watch_life(item, hit, now):
    wid = item["id"]
    life = watch_life.setdefault(wid, {"saw_airborne": False, "landed_at": None})
    if hit is not None:
        if not hit["ground"]:
            life["saw_airborne"] = True
            life["landed_at"] = None
        elif life["saw_airborne"] and life["landed_at"] is None:
            life["landed_at"] = now
    landed_min = None if life["landed_at"] is None else max(0, round((now - life["landed_at"]) / 60))
    stale = bool(
        (landed_min is not None and landed_min >= 20)
        or (hit is None and item.get("added") and now - float(item["added"]) >= 86400)
    )
    return landed_min, stale


def build_state(compact=False):
    maybe_refresh_wx()
    settings = load_settings()
    pref = settings["toll_pref"]
    if cache["t"] == 0.0 or time.time() - cache["t"] >= poll_now:
        poll_event.set()
    if cache["t"] == 0.0:
        poll_done.wait(timeout=2.5)
    now = time.time()
    with lock:
        ac = cache["aircraft"]
        flow = dfw_flow_state
        hub_code = HUB["code"] if HUB else ""
        watched = []
        hexes = set()
        watch_items = load_watch()
        valid_ids = {i["id"] for i in watch_items}
        for wid in [k for k in watch_life if k not in valid_ids]:
            del watch_life[wid]
        for item in watch_items:
            cands = candidates(item["query"])
            hit = match_local(cands, ac)
            cs = (hit or {}).get("callsign") or callsign_of_query(item["query"])
            rg = (hit or {}).get("reg") or ""
            lat, lon = (hit["lat"], hit["lon"]) if hit else (HOME_LAT, HOME_LON)
            rt = resolve_route(cs, rg, lat, lon)
            if hit is not None and hub_code and rt and rt.get("to") == hub_code and not hit.get("landing_dfw"):
                app = dfw_flow.classify_hub_approach(
                    hit["lat"], hit["lon"], hit["alt"], hit["gs"], hit["track"], hit["vrate"],
                    hub=HUB, flow=flow, route_to=hub_code, ground=hit["ground"]
                )
                hit = {**hit, "toward_dfw": app["toward_dfw"], "landing_dfw": app["landing_dfw"],
                       "dfw_phase": app["phase"], "eta_min": app["eta_min"]}
            status, msg = watch_status(item, hit)
            landed_min, stale = _update_watch_life(item, hit, now)
            if hit:
                hexes.add(hit["hex"])
            ga, hint = attach_ga(hit) if hit else (routes_lib.is_ga(cs, rg), None)
            watched.append({**item, "status": status, "message": msg, "hex": hit["hex"] if hit else None,
                            "eta_min": hit["eta_min"] if hit else None, **leave_hint(item, hit, pref),
                            "route": rt, "ga": ga, "hint": hint,
                            "owner": resolve_owner(hit["hex"], auto=True) if hit else None,
                            "dfw_phase": (hit or {}).get("dfw_phase") or "",
                            "landed_min": landed_min, "stale": stale,
                            "reg": (hit or {}).get("reg") or "", "ac_type": (hit or {}).get("type") or "",
                            "callsign": cs,
                            "alt": hit["alt"] if hit else None, "gs": hit["gs"] if hit else None,
                            "vrate": hit["vrate"] if hit else None, "d_home": hit["d_home"] if hit else None,
                            "lat": hit["lat"] if hit else None, "lon": hit["lon"] if hit else None})
        out = []
        for a in ac.values():
            dq = trails.get(a["hex"], ())
            recent = list(dq)[-30:] if len(dq) > 30 else dq
            t = [[round(p[0], 4), round(p[1], 4), p[3] if p[3] is not None else (a["alt"] or 0)] for p in recent]
            ga, hint = attach_ga(a)
            rt = resolve_route(a.get("callsign") or "", a.get("reg") or "", a["lat"], a["lon"])
            is_w = a["hex"] in hexes
            auto_own = owners_lib.should_auto_lookup({**a, "ga": ga, "watched": is_w}, OVERHEAD_RADIUS_MI)
            owner = resolve_owner(a["hex"], auto=auto_own)
            item_out = {**a, "trail": t, "watched": is_w, "route": rt, "ga": ga, "hint": hint, "owner": owner}
            if hub_code and rt and rt.get("to") == hub_code and not a.get("landing_dfw"):
                app = dfw_flow.classify_hub_approach(
                    a["lat"], a["lon"], a["alt"], a["gs"], a["track"], a["vrate"],
                    hub=HUB, flow=flow, route_to=hub_code, ground=a["ground"]
                )
                item_out.update(toward_dfw=app["toward_dfw"], landing_dfw=app["landing_dfw"],
                                dfw_phase=app["phase"], eta_min=app["eta_min"])
            out.append(item_out)
        state = {
            "home": {"lat": HOME_LAT, "lon": HOME_LON, "elev_m": HOME_ELEV_M},
            "hub": HUB, "read_only": READ_ONLY, "units": UNITS,
            "settings": settings, "drive": drive_public(pref),
            "dfw_flow": dfw_flow_state,
            "default_radius_mi": DEFAULT_RADIUS_MI, "max_radius_mi": FETCH_RADIUS_MI,
            "overhead_radius_mi": OVERHEAD_RADIUS_MI,
            "source": cache["source"], "feed_ok": cache["ok"], "feed_error": cache["error"],
            "age_s": round(now - cache["t"], 1) if cache["t"] > 0 else 0.0, "poll_s": poll_now, "now": now,
            "aircraft": out, "watched": watched,
            "overhead": recent_overhead_public(ac, hexes, now),
        }
        if not compact:
            state["airports"] = {k: {"lat": v[0], "lon": v[1], "name": v[2]} for k, v in AIRPORTS.items()}
            state["nearby"] = nearby_public()
        return state


# ---- optional Home Assistant sensor (off unless HA_PUSH=1 plus URL and a token) ---------
def ha_push_loop():
    global last_activity
    last = None
    while True:
        time.sleep(15)
        try:
            last_activity = time.time()
            st = build_state()
            w = st["watched"]
            order = ["landing", "inbound", "airborne", "ground", "not_found"]
            state = min((x["status"] for x in w), key=order.index) if w else "none"
            attrs = {"flights": [{"label": x.get("label"), "flight": x["query"], "status": x["status"],
                                  "eta_min": x["eta_min"]} for x in w], "friendly_name": "Watched flight status"}
            sig = json.dumps([state, attrs["flights"]], sort_keys=True)
            if sig != last:
                req = urllib.request.Request(
                    HA_URL.rstrip("/") + "/api/states/sensor.watched_flight_status",
                    data=json.dumps({"state": state, "attributes": attrs}).encode(), method="POST",
                    headers={"Authorization": "Bearer " + HA_TOKEN, "Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=8).read()
                last = sig
        except Exception:
            pass


# ---- HTTP -------------------------------------------------------------------
CSP = ("default-src 'none'; script-src 'self'; "
       "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
       "font-src 'self' https://fonts.gstatic.com; "
       "img-src 'self' data: https://tile.openstreetmap.org https://mesonet.agron.iastate.edu https://tilecache.rainviewer.com; connect-src 'self'; "
       "manifest-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'")
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".json": "application/json",
         ".webmanifest": "application/manifest+json", ".woff2": "font/woff2",
         ".txt": "text/plain; charset=utf-8", ".png": "image/png"}


class H(BaseHTTPRequestHandler):
    server_version = "overmyhouse"
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "origin")
        self.send_header("Cache-Control", "no-store" if ctype == "application/json" else "no-cache")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def js(self, code, obj):
        self.send(code, json.dumps(obj).encode(), "application/json")

    def stream_events(self):
        global sse_clients, last_activity
        with state_cond:
            if sse_clients >= SSE_MAX_CLIENTS:
                return self.js(503, {"error": "too many streams"})
            sse_clients += 1
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Content-Security-Policy", CSP)
            self.end_headers()
            self.close_connection = True
            seen_ver = -1
            while True:
                last_activity = time.time()
                with state_cond:
                    if seen_ver == state_ver:
                        state_cond.wait(timeout=15.0)
                    cur_ver = state_ver
                if cur_ver != seen_ver:
                    seen_ver = cur_ver
                    payload = json.dumps(build_state(compact=True)).encode("utf-8")
                    self.wfile.write(b"event: state\ndata: " + payload + b"\n\n")
                else:
                    self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with state_cond:
                sse_clients = max(0, sse_clients - 1)

    def do_GET(self):
        global last_activity
        path, _, query = self.path.partition("?")
        if path == "/healthz":
            with lock:
                ac_n = len(cache["aircraft"])
                ovr_n = len(overhead_log)
            with route_lock:
                rt_n, rq_n = len(route_mem), len(route_q)
            with owner_lock:
                ow_n, oq_n = len(owner_mem), len(owner_q)
            return self.js(200, {
                "ok": True, "feed_ok": cache["ok"], "source": cache["source"],
                "aircraft_count": ac_n, "watched_count": len(load_watch()),
                "overhead_count": ovr_n, "route_cache_size": rt_n, "route_queue_size": rq_n,
                "owner_cache_size": ow_n, "owner_queue_size": oq_n,
                "sse_clients": sse_clients, "dfw_flow": dfw_flow_state["flow"] if dfw_flow_state else None,
                "hub": HUB["code"] if HUB else None, "read_only": READ_ONLY, "units": UNITS,
                "radar_default": RADAR_DEFAULT,
                "local_adsb": bool(LOCAL_ADSB_URL), "local_adsb_only": LOCAL_ADSB_ONLY,
                "adsb_lol_key_set": bool(ADSB_LOL_API_KEY),
                "poll_s": poll_now, "drive_source": drive["source"], "drive": drive_status(),
                "uptime_s": round(time.time() - START_TIME),
            })
        if path == "/api/meta":
            last_activity = time.time()
            return self.js(200, build_meta())
        if path == "/api/satellites":
            last_activity = time.time()
            return self.js(200, satellites_lib.get_satellites(CACHE_DIR, ua=UA))
        if path == "/api/radar":
            last_activity = time.time()
            return self.js(200, get_rainviewer_radar())
        if path == "/api/events":
            last_activity = time.time()
            return self.stream_events()
        if path == "/api/state":
            last_activity = time.time()
            compact = "compact=1" in query
            return self.js(200, build_state(compact=compact))
        if path == "/api/watch":
            return self.js(200, load_watch())
        if path == "/api/drive-config":
            return self.js(200, drive_config_public(load_drive_config()))
        m = re.fullmatch(r"/api/track/([0-9A-Fa-f]{4,8})", path)
        if m:
            return self.js(200, build_track(m.group(1)))
        rel = "index.html" if path == "/" else path.lstrip("/")
        f = (STATIC / rel).resolve()
        if STATIC.resolve() not in f.parents or not f.is_file():
            return self.js(404, {"error": "not found"})
        self.send(200, f.read_bytes(), TYPES.get(f.suffix, "application/octet-stream"))

    def deny(self, msg="forbidden"):
        """403 that also closes the connection, so an unread request body can't be parsed as the next request
        (tailscale serve / Traefik reuse upstream connections)."""
        self.send(403, json.dumps({"error": msg}).encode(), "application/json", {"Connection": "close"})

    def body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(min(n, 4096)) if n > 0 else b""
        if n > 4096:
            self.close_connection = True   # rest of an oversized body is never read
        if self.headers.get("X-Requested-With") != "overhead":
            raise PermissionError
        return json.loads(raw or b"{}")

    def same_origin(self):
        """Block cross-site writes: Origin (or Referer) must name this host. Browsers always send one on fetch POSTs."""
        from urllib.parse import urlsplit
        host = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "").split(",", 1)[0].strip().lower()
        src = self.headers.get("Origin") or self.headers.get("Referer") or ""
        try:
            return bool(host) and urlsplit(src).netloc.lower() == host
        except Exception:
            return False

    def do_POST(self):
        if READ_ONLY:
            return self.deny("read-only mode")
        if self.path.split("?", 1)[0] == "/api/drive-config":
            if not self.same_origin():
                return self.deny()
            try:
                d = self.body_json()
                cfg = normalize_drive_config(d, load_drive_config())
            except PermissionError:
                return self.deny()
            except ValueError as e:
                msg = str(e) if str(e) and not str(e).startswith(("could not", "invalid literal")) else "bad request"
                return self.js(400, {"error": msg})
            except Exception:
                return self.js(400, {"error": "bad request"})
            save_drive_config(cfg)
            return self.js(200, drive_config_public(cfg))
        if self.path.split("?", 1)[0] == "/api/settings":
            try:
                d = self.body_json()
                cur = load_settings()
                if "rot" in d:
                    rot = float(d["rot"])
                    if not math.isfinite(rot):
                        raise ValueError
                    cur["rot"] = round(rot % 360, 1)
                if "toll_pref" in d:
                    if d["toll_pref"] not in ("tolls", "no_tolls"):
                        raise ValueError
                    cur["toll_pref"] = d["toll_pref"]
            except PermissionError:
                return self.js(403, {"error": "forbidden"})
            except Exception:
                return self.js(400, {"error": "bad request"})
            save_settings(cur)
            return self.js(200, load_settings())
        if self.path.split("?", 1)[0] != "/api/watch":
            return self.js(404, {"error": "not found"})
        try:
            d = self.body_json()
        except PermissionError:
            return self.js(403, {"error": "forbidden"})
        except Exception:
            return self.js(400, {"error": "bad request"})
        q = norm_query(str(d.get("query", "")))
        label = re.sub(r"[<>]", "", str(d.get("label", "")).strip())[:40]
        if not re.fullmatch(r"[A-Z0-9]{2,12}", q):
            return self.js(400, {"error": "Enter a flight number like AA1234 or AAL1234, a tail number, or a 6-character ICAO hex."})
        with watch_lock:
            items = load_watch()
            if len(items) >= 20:
                return self.js(400, {"error": "Watch list is full (20)."})
            items = [i for i in items if i["query"] != q]
            items.append({"id": uuid.uuid4().hex[:8], "query": q, "label": label, "added": int(time.time())})
            save_watch(items)
        global force_refresh, last_activity
        last_activity = time.time()
        with lock:
            force_refresh = True
        poll_done.clear()
        poll_event.set()
        poll_done.wait(timeout=1.5)
        self.js(200, items)

    def do_DELETE(self):
        if READ_ONLY:
            return self.deny("read-only mode")
        m = re.fullmatch(r"/api/watch/([0-9a-f]{8})", self.path.split("?", 1)[0])
        if not m:
            return self.js(404, {"error": "not found"})
        try:
            self.body_json()
        except PermissionError:
            return self.js(403, {"error": "forbidden"})
        except Exception:
            pass
        with watch_lock:
            items = [i for i in load_watch() if i["id"] != m.group(1)]
            save_watch(items)
        notify_state()
        self.js(200, items)


if __name__ == "__main__":
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    load_route_cache()
    load_owner_cache()
    threading.Thread(target=poll_loop, daemon=True).start()
    threading.Thread(target=route_worker, daemon=True).start()
    threading.Thread(target=owner_worker, daemon=True).start()
    threading.Thread(target=drive_loop, daemon=True).start()
    if HA_PUSH and HA_URL and HA_TOKEN:
        threading.Thread(target=ha_push_loop, daemon=True).start()
    ThreadingHTTPServer.daemon_threads = True
    httpd = ThreadingHTTPServer((BIND_HOST, PORT), H)

    def _graceful_shutdown(signum, _frame):
        log(f"received signal {signum}; flushing caches and shutting down")
        if route_dirty:
            save_route_cache()
        if owner_dirty:
            save_owner_cache()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _graceful_shutdown)
    try:
        httpd.serve_forever()
    finally:
        if route_dirty:
            save_route_cache()
        if owner_dirty:
            save_owner_cache()
        http_pool.POOL.close_all()
        httpd.server_close()
