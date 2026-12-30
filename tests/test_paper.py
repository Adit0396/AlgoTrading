"""Tests for paper.py on hand-made 1-minute bars (no network)."""

import datetime
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import paper  # noqa: E402

T930 = 9 * 60 + 30


def b(o, h, l, c):
    return {"o": o, "h": h, "l": l, "c": c}


def quiet(price, start=T930, end=15 * 60 + 30):
    return {m: b(price, price, price, price) for m in range(start, end)}


class Prices(unittest.TestCase):
    def test_ticks_round_to_valid_prices(self):
        self.assertEqual(paper.round_up(412.31), 412.35)
        self.assertEqual(paper.round_down(412.34), 412.30)
        self.assertEqual(paper.round_up(1234.51), 1234.6)
        self.assertEqual(paper.round_up(7000.2), 7000.5)
        self.assertEqual(paper.round_up(400.0), 400.0)

    def test_order_sizes_to_rs_100_risk(self):
        trigger, limit, stop, qty = paper.order_for({"o": 400, "h": 410.02, "l": 399, "c": 409}, atr=12.0)
        self.assertEqual((trigger, limit, stop), (410.05, 411.3, 407.05))
        self.assertEqual(qty, 33)                   # Rs 100 / Rs 3 a share
        self.assertLessEqual(qty * trigger, 10000 * 5 / 3)


class Simulate(unittest.TestCase):
    def test_not_triggered(self):
        self.assertEqual(paper.simulate(quiet(100), T930, 101, 101.3, 99)["outcome"], "not triggered")

    def test_breakout_held_to_close(self):
        bars = quiet(100)
        bars[600] = b(100.9, 101.5, 100.9, 101.4)
        for m in range(601, 15 * 60 + 30):
            bars[m] = b(102, 102, 102, 102)
        r = paper.simulate(bars, T930, 101, 101.3, 99)
        self.assertEqual(r["outcome"], "closed 15:15")
        self.assertAlmostEqual(r["entry"], 101 * 1.0005)
        self.assertEqual(r["entry_min"], 600)
        self.assertAlmostEqual(r["exit"], 102 * 0.9995)
        self.assertEqual(r["exit_min"], 15 * 60 + 15)

    def test_stop(self):
        bars = quiet(100)
        bars[600] = b(101, 101.2, 101, 101.1)
        bars[610] = b(100, 100, 98.5, 98.8)
        r = paper.simulate(bars, T930, 101, 101.3, 99)
        self.assertEqual(r["outcome"], "stop")
        self.assertAlmostEqual(r["exit"], 99 * 0.9995)  # stop at 99, filled 0.05% worse

    def test_gap_over_limit_waits_as_limit(self):
        bars = quiet(100)
        bars[600] = b(102, 102.5, 101.8, 102)       # opens above the limit: no fill
        bars[601] = b(101.6, 101.6, 101.2, 101.4)   # trades back to the limit
        for m in range(602, 15 * 60 + 30):
            bars[m] = b(101.5, 101.5, 101.5, 101.5)
        r = paper.simulate(bars, T930, 101, 101.3, 99)
        self.assertEqual(r["entry_min"], 601)
        self.assertAlmostEqual(r["entry"], 101.3)   # never above the limit

    def test_breakout_before_the_alert_is_not_counted(self):
        bars = quiet(100)
        bars[T930 + 2] = b(100.9, 101.2, 100.9, 101.1)   # 9:32, before a 9:40 alert
        bars.update({m: b(100.5, 100.5, 100.5, 100.5) for m in range(T930 + 3, 15 * 60 + 30)})
        self.assertEqual(paper.simulate(bars, T930 + 10, 101, 101.3, 99)["outcome"], "not triggered")
        self.assertEqual(paper.simulate(bars, T930, 101, 101.3, 99)["outcome"], "closed 15:15")  # the no-delay order filled


class Settle(unittest.TestCase):
    def chart(self, iso, bars):
        day = datetime.datetime.strptime(iso, "%Y-%m-%d")
        ts, q = [], {k: [] for k in ("open", "high", "low", "close")}
        for m in sorted(bars):
            t = day + datetime.timedelta(minutes=m) - paper.IST
            ts.append(int((t - datetime.datetime(1970, 1, 1)).total_seconds()))
            for k, s in (("open", "o"), ("high", "h"), ("low", "l"), ("close", "c")):
                q[k].append(bars[m][s])
        return json.dumps({"chart": {"result": [{"timestamp": ts, "indicators": {"quote": [q]}}]}})

    def test_day_rows_and_summary(self):
        bars = quiet(100)
        bars[600] = b(101, 101.2, 101, 101.1)
        bars.update({m: b(103, 103, 103, 103) for m in range(601, 15 * 60 + 30)})
        picks = {"date": "2026-12-07", "published_min": 573, "picks": [
            {"symbol": "AAA", "name": "Aaa Ltd", "rel_vol": 2.5, "status": "order", "trigger": 101, "limit": 101.3,
             "stop": 98, "qty": 33},
            {"symbol": "BBB", "status": "skip: range fell (would be a short)"}]}
        rows = paper.settle_day(picks, fetch=lambda s: self.chart("2026-12-07", bars))
        self.assertEqual([r["status"] for r in rows], ["order", "skip: range fell (would be a short)"])
        a = rows[0]
        self.assertEqual((a["outcome"], a["published"], a["entry_time"]), ("closed 15:15", "09:33", "10:00"))
        self.assertGreater(a["net"], 0)
        self.assertLess(a["net"], a["gross"])       # charges taken off
        s = paper.summarise([{k: str(v) for k, v in r.items()} for r in rows])
        self.assertEqual((s["sessions"], s["orders"], s["filled"], s["wins"]), (1, 1, 1, 1))
        self.assertAlmostEqual(s["account"], 10000 + a["net"], places=1)
        sheet = paper.sheet_rows([{k: str(v) for k, v in r.items()} for r in rows], s)
        self.assertEqual(sheet[7][2], "AAA")
        self.assertTrue(sheet[7][0].startswith("'"))

    def test_alert_text(self):
        picks = {"date": "2026-12-07", "published_min": 572, "picks": [
            {"symbol": "AAA", "status": "order", "trigger": 101, "limit": 101.3, "stop": 98, "qty": 33},
            {"symbol": "BBB", "status": "skip: already broke out before the alert"}]}
        text = paper.alert_text(picks)
        self.assertIn("PAPER", text)
        self.assertIn("BUY AAA 33 sh", text)
        self.assertIn("SELL SL-M trigger 98.00", text)
        self.assertIn("BBB: already broke out", text)
        picks["date"] = paper.LIVE_FROM
        live = paper.alert_text(picks)
        self.assertTrue(live.startswith("LIVE (Rs 1,000 account)"))
        self.assertIn("BUY AAA 6 sh", live)            # Rs 20 / Rs 3 a share
        self.assertNotIn("BBB", live)

    def test_live_order_fits_the_small_account(self):
        picks = {"date": paper.LIVE_FROM, "picks": [
            {"symbol": "BIG", "status": "order", "trigger": 6000, "limit": 6018, "stop": 5970},   # Rs 30 a share: too far
            {"symbol": "OK", "status": "order", "trigger": 500, "limit": 501.5, "stop": 496}]}
        lo = paper.live_order(picks)
        self.assertEqual((lo["symbol"], lo["qty"], lo["risk"]), ("OK", 5, 20))
        self.assertLessEqual(lo["value"], 5000)
        picks["date"] = "2026-12-22"
        self.assertIsNone(paper.live_order(picks))


def chart(iso, bars):
    return Settle().chart(iso, bars)


class EarlyBreakout(unittest.TestCase):
    DAY = "2026-12-23"

    def describe(self, fetch, now_min=573):
        # CGCL on 23 Dec 2026: range high 222.76, trigger 222.80, picks at 9:33
        five = {i: {"o": 211.31, "h": 222.76, "l": 211.31, "c": 220.87} for i in range(3)}
        sp = {"range_bars": 3}
        return paper.describe([(19.48, "CGCL", five, {"atr": 12.7})], {}, now_min, sp, self.DAY, fetch=fetch)[0]

    def live(self, p):
        from unittest import mock
        with mock.patch.object(paper, "LIVE_FROM", self.DAY):   # real orders are off; test the sizing anyway
            return paper.live_order({"date": self.DAY, "picks": [p]})

    def test_breakout_in_the_unfinished_bar_is_skipped(self):
        bars = {570: b(220.86, 223.34, 220.65, 222.56), 571: b(222.15, 222.29, 220.75, 221), 572: b(220.91, 221.34, 220.06, 220.58)}
        p = self.describe(lambda s: chart(self.DAY, bars))
        self.assertEqual(p["status"], "skip: already broke out before the alert")
        self.assertIsNone(self.live(p))

    def test_no_breakout_is_an_order(self):
        bars = quiet(221, 555, 573)
        bars[560] = b(222, 223, 222, 222)           # inside the opening range: not a breakout
        p = self.describe(lambda s: chart(self.DAY, bars))
        self.assertEqual(p["status"], "order")
        self.assertNotIn("unchecked", p)
        self.assertEqual(self.live(p)["symbol"], "CGCL")

    def test_later_bars_are_ignored(self):
        bars = quiet(221, 570, 580)
        bars[575] = b(222, 224, 222, 223)
        self.assertEqual(self.describe(lambda s: chart(self.DAY, bars))["status"], "order")

    def test_no_real_order_without_current_prices(self):
        def down(s):
            raise RuntimeError("no chart")
        for fetch, now in ((down, 573), (lambda s: chart(self.DAY, quiet(221, 555, 570)), 573),
                           (lambda s: chart(self.DAY, quiet(221, 570, 572)), 580)):
            p = self.describe(fetch, now)
            self.assertEqual(p["status"], "order")   # still a paper order
            self.assertIsNone(self.live(p))


class Pending(unittest.TestCase):
    def test_unsettled_orders_show_without_counting(self):
        import tempfile
        d = tempfile.mkdtemp()
        old = paper.OUT
        paper.OUT = d
        try:
            os.makedirs(os.path.join(d, "picks"))
            with open(os.path.join(d, "picks", "2026-12-07.json"), "w") as fh:
                json.dump({"date": "2026-12-07", "published_min": 572, "picks": [
                    {"symbol": "AAA", "name": "Aaa", "status": "order", "trigger": 101, "limit": 101.3, "stop": 98,
                     "qty": 33}]}, fh)
            paper.write_outputs([])
            sheet = json.load(open(os.path.join(d, "sheet_paper.json")))
            self.assertEqual(sheet[7][2], "AAA")
            self.assertEqual(sheet[7][5], "order: results after the close")
            self.assertEqual(sheet[7][6], 101)
            self.assertEqual(sheet[4][1], 0)            # not counted as an order yet
        finally:
            paper.OUT = old


if __name__ == "__main__":
    unittest.main()
