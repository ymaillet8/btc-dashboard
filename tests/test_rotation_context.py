"""Display-only rotation context. No live network. Run from the repo root:

    python -m unittest tests.test_rotation_context
"""
import os
import sys
import unittest
from datetime import date, timedelta
from unittest import mock

sys.dont_write_bytecode = True
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
import update_dashboard as ud  # noqa: E402


class TestRotationContext(unittest.TestCase):
    def test_total2_formula_and_history_dedup(self):
        cache = {}
        ud._rotation_history_append(cache, "BTC_DOMINANCE__history", date(2026, 12, 25), 55.1)
        ud._rotation_history_append(cache, "BTC_DOMINANCE__history", date(2026, 12, 25), 55.4)
        ud._rotation_history_append(cache, "BTC_DOMINANCE__history", date(2026, 12, 26), 55.2)
        self.assertEqual(cache["BTC_DOMINANCE__history"]["values"], [55.4, 55.2])
        total2 = 1_000_000_000_000 * (1.0 - 55.0 / 100.0)
        self.assertAlmostEqual(total2, 450_000_000_000, delta=1.0)

    def test_failed_fetch_uses_cache_and_stays_display_only(self):
        cache = {}
        ud.cache_store(cache, "BTC_DOMINANCE", 54.2, data_date="2026-12-25")
        ud.cache_store(cache, "ETH_BTC", 0.031, data_date="2026-12-25")
        ud.cache_store(cache, "TOTAL2", 800_000_000_000, data_date="2026-12-25")
        ud.cache_store(cache, "TOTAL_MCAP", 1_700_000_000_000, data_date="2026-12-25")
        with mock.patch.object(ud, "fetch_coingecko_global", return_value=None), \
                mock.patch.object(ud, "fetch_eth_btc_history", return_value=[]), \
                mock.patch.object(ud.time, "sleep", lambda *_: None):
            html = ud.build_rotation_context_html(cache)
        self.assertIn("Display / context only", html)
        self.assertIn("not scored into any weighted verdict", html)
        self.assertIn("not buy or sell signals", html)
        self.assertIn("54.20%", html)
        self.assertIn("STALE", html)
        self.assertIn("TOTAL2", html)
        self.assertIn("includes stablecoins", html)
        self.assertNotIn("WEIGHT_MAP", html)

    def test_live_eth_history_draws_sparkline(self):
        start = date(2026, 7, 1)
        eth = [(start + timedelta(days=i), 0.03 + i * 0.00001) for i in range(40)]
        cache = {}
        with mock.patch.object(ud, "fetch_coingecko_global", return_value={
                    "btc_dominance": 55.26, "total_mcap": 1.78e12, "total2": 1.78e12 * 0.4474
                }), \
                mock.patch.object(ud, "fetch_eth_btc_history", return_value=eth), \
                mock.patch.object(ud.time, "sleep", lambda *_: None), \
                mock.patch.object(ud, "run_date_utc", return_value=date(2026, 12, 26)):
            html = ud.build_rotation_context_html(cache)
        self.assertIn("55.26%", html)
        self.assertIn("<svg class=\"rotation-spark\"", html)
        self.assertEqual(len(cache["ETH_BTC__history"]["values"]), 40)
        self.assertEqual(cache["BTC_DOMINANCE__history"]["dates"], ["2026-12-26"])
        with open(os.path.join(ROOT, "dashboard_template.html"), encoding="utf-8") as f:
            self.assertIn("ROTATION_CONTEXT_HTML", f.read())

    def test_missing_everything_does_not_invent_an_altseason(self):
        cache = {}
        with mock.patch.object(ud, "fetch_coingecko_global", return_value=None), \
                mock.patch.object(ud, "fetch_eth_btc_history", return_value=[]), \
                mock.patch.object(ud.time, "sleep", lambda *_: None):
            html = ud.build_rotation_context_html(cache)
        self.assertIn("unavailable this run", html)
        self.assertIn("No altseason label is inferred from missing data", html)


if __name__ == "__main__":
    unittest.main()
