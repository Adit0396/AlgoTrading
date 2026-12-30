"""Tests for global_race.py on hand-made bars (no network)."""

import datetime
import json
import os
import sys
import unittest
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import global_race as g  # noqa: E402


def chart(tz, days, minutes, price=lambda d, m: 100.0):
    zone = ZoneInfo(tz)
    ts, q = [], {k: [] for k in ("open", "high", "low", "close", "volume")}
    for d in days:
        for m in minutes:
            t = datetime.datetime.combine(d, datetime.time(m // 60, m % 60), zone)
            ts.append(int(t.timestamp()))
            p = price(d, m)
            for k, v in (("open", p), ("high", p * 1.001), ("low", p * 0.999), ("close", p), ("volume", 1000)):
                q[k].append(v)
    return json.dumps({"chart": {"result": [{"timestamp": ts, "indicators": {"quote": [q]}}]}})


def b(o, h, l, c):
    return {"o": o, "h": h, "l": l, "c": c, "v": 1}


class Sessions(unittest.TestCase):
    def test_lunch_break_has_no_gap_and_bars_are_numbered_from_the_open(self):
        mins = list(range(9 * 60, 11 * 60 + 30, 5)) + list(range(12 * 60 + 30, 15 * 60 + 30, 5))
        days = [datetime.date(2026, 12, d) for d in (1, 2, 3)]
        out = g.sessions(chart("Asia/Tokyo", days, mins), "Asia/Tokyo", (9, 0), (15, 30))
        self.assertEqual(sorted(out), ["2026-12-01", "2026-12-02", "2026-12-03"])
        self.assertEqual(sorted(out["2026-12-01"]), list(range(len(mins))))

    def test_short_days_are_dropped_and_small_gaps_filled(self):
        mins = list(range(9 * 60 + 30, 16 * 60, 5))
        days = [datetime.date(2026, 12, d) for d in (1, 2, 3, 4)]
        text = json.loads(chart("America/New_York", days, mins))
        res = text["chart"]["result"][0]
        n = len(mins)
        for i in range(2 * n + 10, 2 * n + 12):          # day 3: two bars missing -> filled
            res["indicators"]["quote"][0]["close"][i] = None
        for i in range(3 * n + 20, 4 * n):              # day 4: most bars missing -> dropped
            res["indicators"]["quote"][0]["close"][i] = None
        out = g.sessions(json.dumps(text), "America/New_York", (9, 30), (16, 0))
        self.assertIn("2026-12-03", out)
        self.assertNotIn("2026-12-04", out)
        self.assertEqual(out["2026-12-03"][10]["c"], out["2026-12-03"][9]["c"])


class Orb(unittest.TestCase):
    def test_long_breakout_held_to_close(self):
        D = {0: b(100, 101, 99, 100), 1: b(100, 101, 99, 100), 2: b(100, 101, 99, 100),
             3: b(100, 102, 100, 101.5), 4: b(101.5, 103, 101.5, 102.5), 5: b(102.5, 103, 102, 103)}
        t = g.orb(D, 5)
        self.assertEqual((t[0]["side"], t[0]["entry"], t[0]["exit"], t[0]["why"]), (1, 101.5, 103, "close"))
        self.assertAlmostEqual(g.pct(t), (103 / 101.5 - 1) * 100)

    def test_short_stopped_at_range_high(self):
        D = {0: b(100, 101, 99, 100), 1: b(100, 101, 99, 100), 2: b(100, 101, 99, 100),
             3: b(99.5, 99.5, 98, 98.5), 4: b(98.5, 101.5, 98.5, 101.2), 5: b(101, 101, 100, 100)}
        t = g.orb(D, 5)
        self.assertEqual((t[0]["side"], t[0]["exit"], t[0]["why"]), (-1, 101, "stop"))
        self.assertLess(g.pct(t), 0)

    def test_no_breakout(self):
        D = {i: b(100, 100.5, 99.5, 100) for i in range(8)}
        self.assertEqual(g.orb(D, 7), [])


class Ledger(unittest.TestCase):
    def test_costs_come_off_and_the_board_ranks(self):
        mins = list(range(9 * 60 + 30, 16 * 60, 5))
        days = [datetime.date(2026, 11, 2) + datetime.timedelta(days=i) for i in range(30)]
        days = [d for d in days if d.weekday() < 5]
        trend = lambda d, m: 100 + (m - 570) * 0.01 + d.day * 0.1      # rises all day, every day
        text = chart("America/New_York", days, mins, trend)
        markets = g.MARKETS
        try:
            g.MARKETS = [m for m in markets if m[0] == "us"]
            rows, status = g.update([], fetch_fn=lambda s: text)
        finally:
            g.MARKETS = markets
        self.assertIn("sessions loaded", status["us"])
        orb = [r for r in rows if r["strategy"] == "orb"]
        self.assertTrue(orb)
        for r in orb:
            self.assertAlmostEqual(r["net_pct"], r["gross_pct"] - r["cost_pct"], places=3)
            self.assertAlmostEqual(r["cost_pct"], r["trades"] * 0.05, places=4)
        hold = [r for r in rows if r["strategy"] == "hold"]
        self.assertTrue(all(r["cost_pct"] == 0 for r in hold))
        bd = g.board([{k: str(v) for k, v in r.items()} for r in rows])
        sheet = g.sheet_rows(bd, status, "test")
        self.assertEqual(sheet[4][0], "Rank")
        self.assertEqual(sheet[5][0], 1)

    def test_india_costs_use_zerodha_charges(self):
        self.assertGreater(g.india_bps(), 5)
        self.assertLess(g.india_bps(), 15)


if __name__ == "__main__":
    unittest.main()
