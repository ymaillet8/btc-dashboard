"""Tests for the weighted-verdict trend charts. No network, no writes to the
repo cache. Run from the repo root:

    python -m unittest tests.test_verdict_trend
"""
import json
import os
import sys
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
import update_dashboard as ud  # noqa: E402


class TestVerdictTrend(unittest.TestCase):
    def test_empty_history_stays_empty(self):
        html = ud.build_verdict_trend_html({})
        self.assertIn("No verdict history accumulated yet", html)
        self.assertNotIn("verdict-full-scroll", html)

    def test_full_history_chart_and_monthly_jump(self):
        cache = {
            "VERDICT_HISTORY": [
                {"date": "2026-06-01", "cycle_bottom_pct": 40.0, "momentum_shift_pct": 0.0, "cycle_top_pct": 0.0},
                {"date": "2026-06-02", "cycle_bottom_pct": 42.0, "momentum_shift_pct": None, "cycle_top_pct": 5.0},
                {"date": "2026-07-01", "cycle_bottom_pct": 55.0, "momentum_shift_pct": 10.0, "cycle_top_pct": 0.0},
                {"date": "2026-07-15", "cycle_bottom_pct": 58.0, "momentum_shift_pct": 12.0, "cycle_top_pct": 1.0,
                 "data_source": "cm-2026-11"},
            ]
        }
        html = ud.build_verdict_trend_html(cache)
        self.assertIn('id="verdict-full-scroll"', html)
        self.assertIn('class="verdict-full-yaxis"', html)
        self.assertIn(">100%</text>", html)
        self.assertIn(">0%</text>", html)
        with open(os.path.join(ROOT, "dashboard_template.html"), encoding="utf-8") as f:
            template = f.read()
        self.assertIn("overflow-x:auto", template)
        self.assertIn("-webkit-overflow-scrolling:touch", template)
        self.assertIn("1 Jun 2026", html)
        self.assertIn("15 Jul 2026", html)
        self.assertIn("Start · 1 Jun 2026", html)
        self.assertIn("Latest · 15 Jul 2026", html)
        self.assertIn("Jump by month", html)
        self.assertIn("◀ Prev", html)
        self.assertIn("Next ▶", html)
        self.assertIn('id="verdict-panel-0"', html)
        self.assertIn('id="verdict-panel-1"', html)
        self.assertIn("verdictTrendNav", html)
        self.assertIn("scrollLeft = scroller.scrollWidth", html)
        # unknown optional fields must not break rendering
        self.assertIn("<svg", html)

    def test_live_cache_spans_inception_to_latest(self):
        with open(os.path.join(ROOT, "last_known_good.json"), encoding="utf-8") as f:
            cache = json.load(f)
        history = cache["VERDICT_HISTORY"]
        html = ud.build_verdict_trend_html(cache)
        start = ud._format_chart_date(ud._verdict_history_rows(history)[0][0])
        end = ud._format_chart_date(ud._verdict_history_rows(history)[-1][0])
        self.assertIn(f"Start · {start}", html)
        self.assertIn(f"Latest · {end}", html)
        self.assertIn("verdict-full-scroll", html)
        self.assertGreaterEqual(html.count("<svg"), 3)
        self.assertIn('class="verdict-full-yaxis"', html)


if __name__ == "__main__":
    unittest.main()
