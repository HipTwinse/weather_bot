import unittest
from unittest.mock import patch

import auto_scanner
import noaa_service


class TestMetarSniper(unittest.TestCase):
    def test_parse_tgftp_standard(self):
        txt = "2026/12/13 02:20\nEGLC 130220Z AUTO 25010KT 9999 SCT011 11/10 Q1013\n"
        parsed = noaa_service._parse_tgftp_metar(txt, "EGLC")
        self.assertIsNotNone(parsed)
        self.assertTrue(parsed["available"])
        self.assertEqual(parsed["observation_time_utc"], "2026-12-13T02:20:00Z")
        self.assertEqual(parsed["temp_c"], 11.0)
        self.assertEqual(parsed["dewpoint_c"], 10.0)
        self.assertEqual(parsed["wind_dir_degrees"], 250)
        self.assertEqual(parsed["wind_speed_kts"], 10)
        self.assertEqual(parsed["source"], "tgftp")

    def test_parse_tgftp_rmk_precision_and_negative(self):
        txt = "2026/12/13 01:53\nKMIA 130153Z 08012KT 10SM FEW045 23/14 A3019 RMK AO2 T02330144\n"
        parsed = noaa_service._parse_tgftp_metar(txt, "KMIA")
        self.assertEqual(parsed["temp_c"], 23.3)
        self.assertEqual(parsed["dewpoint_c"], 14.4)

        txt_neg = "2026/12/13 01:00\nUHHH 130100Z VRB03KT 9999 M04/M10 Q1020\n"
        parsed_neg = noaa_service._parse_tgftp_metar(txt_neg, "UHHH")
        self.assertEqual(parsed_neg["temp_c"], -4.0)
        self.assertEqual(parsed_neg["dewpoint_c"], -10.0)
        self.assertEqual(parsed_neg["wind_dir_degrees"], "VRB")

    def test_get_metar_fastest_prefers_newer_tgftp(self):
        old_awc = {
            "available": True,
            "observation_time_utc": "2026-12-13T02:00:00Z",
            "temp_c": 10.0,
            "source": "awc",
        }
        new_tg = {
            "available": True,
            "observation_time_utc": "2026-12-13T02:20:00Z",
            "temp_c": 11.0,
            "source": "tgftp",
        }
        with (
            patch("noaa_service.get_metar", return_value=old_awc),
            patch("noaa_service.get_metar_tgftp", return_value=new_tg),
        ):
            res = noaa_service.get_metar_fastest("EGLC")
        self.assertEqual(res["source"], "tgftp")
        self.assertEqual(res["temp_c"], 11.0)

    def test_get_metar_fastest_keeps_awc_on_tie(self):
        awc = {
            "available": True,
            "observation_time_utc": "2026-12-13T02:20:00Z",
            "temp_c": 11.0,
            "source": "awc",
        }
        tg = {
            "available": True,
            "observation_time_utc": "2026-12-13T02:20:00Z",
            "temp_c": 11.0,
            "source": "tgftp",
        }
        with (
            patch("noaa_service.get_metar", return_value=awc),
            patch("noaa_service.get_metar_tgftp", return_value=tg),
        ):
            res = noaa_service.get_metar_fastest("EGLC")
        self.assertEqual(res["source"], "awc")

    def test_sniper_hot_minutes(self):
        for m in (0, 5, 8, 19, 20, 26, 29, 30, 37, 50, 53, 59):
            self.assertTrue(auto_scanner.is_sniper_hot_minute(m), f"minute {m} should be hot")
        for m in (12, 15, 42, 48):
            self.assertFalse(auto_scanner.is_sniper_hot_minute(m), f"minute {m} should be cool")


if __name__ == "__main__":
    unittest.main()
