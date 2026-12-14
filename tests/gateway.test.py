"""Unit tests for the multi-location gateway (no network, no child processes)."""
import os, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
os.environ["GEOCODER"] = "off"
os.environ["ELEVATION"] = "off"
import gateway  # noqa: E402


class ParseId(unittest.TestCase):
    def test_rounds_and_canonicalizes(self):
        sid, lat, lon, hub = gateway.parse_id("30.7632,-86.5703")
        self.assertEqual((sid, lat, lon, hub), ("30.76,-86.57", 30.76, -86.57, "auto"))

    def test_airport_codes(self):
        self.assertEqual(gateway.parse_id("30.76,-86.57,kpns")[0], "30.76,-86.57,PNS")
        self.assertEqual(gateway.parse_id("30.76,-86.57,PNS")[3], "PNS")
        self.assertEqual(gateway.parse_id("30.76,-86.57,none")[0], "30.76,-86.57,none")
        self.assertEqual(gateway.parse_id("30.76,-86.57,auto")[0], "30.76,-86.57")

    def test_url_encoded_and_spaces(self):
        self.assertEqual(gateway.parse_id("30.76%2C%20-86.57")[0], "30.76,-86.57")

    def test_rejects_bad_input(self):
        for bad in ("", "abc", "91,0", "0,181", "30.76", "30.76,-86.57,ZZZZ", "30.76,-86.57,../x", "1e3,2"):
            with self.assertRaises(gateway.BadId, msg=bad):
                gateway.parse_id(bad)

    def test_dateline(self):
        self.assertEqual(gateway.parse_id("10,-180")[0], "10.00,180.00")


class Airports(unittest.TestCase):
    def test_auto_hub_picks_nearest_major(self):
        self.assertEqual(gateway.auto_hub(30.76, -86.57), "PNS")
        self.assertEqual(gateway.auto_hub(40.71, -74.01) in ("EWR", "LGA", "JFK"), True)

    def test_auto_hub_none_in_open_ocean(self):
        self.assertEqual(gateway.auto_hub(-40.0, -130.0), "none")


class StationEnv(unittest.TestCase):
    def meta(self, **kw):
        m = {"id": "30.76,-86.57", "lat": 30.76, "lon": -86.57, "hub": "PNS", "elev_m": 72.0}
        m.update(kw)
        return m

    def test_core_env(self):
        env = gateway.station_env(self.meta(), 12345)
        self.assertEqual(env["HOME_LAT"], "30.76")
        self.assertEqual(env["HOME_AIRPORT_CODE"], "PNS")
        self.assertEqual(env["BIND_HOST"], "127.0.0.1")
        self.assertEqual(env["PORT"], "12345")
        self.assertEqual(env["HOME_ELEV_M"], "72.0")
        self.assertEqual(env["READ_ONLY"], "1")
        self.assertEqual(env["DRIVE_PROVIDER"], "none")
        self.assertTrue(env["CACHE_DIR"].endswith("cache"))

    def test_no_hub(self):
        self.assertEqual(gateway.station_env(self.meta(hub="none"), 1)["HOME_AIRPORT_CODE"], "none")

    def test_does_not_leak_unrelated_env(self):
        os.environ["SOME_SECRET_TOKEN"] = "x"
        try:
            self.assertNotIn("SOME_SECRET_TOKEN", gateway.station_env(self.meta(), 1))
        finally:
            del os.environ["SOME_SECRET_TOKEN"]

    def test_station_dir_is_inside_stations(self):
        d = gateway.station_dir("-30.76,-86.57,PNS")
        self.assertEqual(d.parent, gateway.STATIONS_DIR)
        self.assertNotIn("/", d.name)


class PlaceLabel(unittest.TestCase):
    def test_us_and_abroad(self):
        self.assertEqual(gateway.place_label({"city": "Crestview", "state": "Florida", "country_code": "us"}, "x"),
                         "Crestview, Florida")
        self.assertEqual(gateway.place_label({"town": "Hythe", "state": "England", "country": "United Kingdom",
                                              "country_code": "gb"}, "x"), "Hythe, England, United Kingdom")
        self.assertEqual(gateway.place_label(None, "fallback"), "fallback")


if __name__ == "__main__":
    unittest.main()
