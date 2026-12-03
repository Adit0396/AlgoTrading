"""Would the India strategies survive real money? A cost-and-slippage check at a small account.

Simulation only. This script never places, stages or drafts an order.

Replays the last ~45 NSE sessions (Yahoo's 60 days of 5-minute bars, less 15 for the averages)
for two strategies, at the size of a real small account and with Zerodha's intraday (MIS) charges:

  sip  Stocks in Play ORB as raced in research.py (15-minute range, relative volume from 9:20,
       stop 10% of ATR, held to 15:15), plus wider stops (25% and 50% of ATR) and long-only.
  v2   the forward test's own rule (15-minute ORB at 10:00, top 3 by money traded, long only,
       stop at the range middle, target 1R, flat at 15:15), from the stored candidates.

Account: Rs 10,000 cash, 5x intraday leverage (Rs 50,000 to trade), at most 3 trades a day, so
at most Rs 16,666 a trade; each trade sized to lose 1% of the account (Rs 100) at its stop, capped
by that. Charges per order: brokerage min(Rs 20, 0.03%), STT 0.025% on the sell, NSE 0.00307%,
SEBI Rs 10 a crore, stamp 0.003% on the buy, 18% GST on brokerage and exchange charges.
Slippage: 0, 0.05% and 0.10% of price on every fill, against you (stop orders on a breakout and
stop-loss exits fill worse than their trigger).
"""

import argparse
import csv
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import research as rs  # noqa: E402
import strategies as st  # noqa: E402

CAPITAL = 10000.0
LEVERAGE = 5.0
MAX_TRADES = 3
RISK_PCT = 0.01
SLIPS = (0.0, 0.0005, 0.0010)


def charges(buy_value, sell_value):
    """Zerodha intraday equity charges for one round trip (rupees)."""
    brokerage = min(20.0, 0.0003 * buy_value) + min(20.0, 0.0003 * sell_value)
    exchange = 0.0000307 * (buy_value + sell_value)
    sebi = 10 / 1e7 * (buy_value + sell_value)
    return brokerage + 0.00025 * sell_value + exchange + sebi + 0.00003 * buy_value + 0.18 * (brokerage + exchange + sebi)


def size(price, dist):
    per_trade = CAPITAL * LEVERAGE / MAX_TRADES
    if dist <= 0 or price > per_trade:
        return 0
    return int(min(math.floor(CAPITAL * RISK_PCT / dist + 1e-9), math.floor(per_trade / price)))


def settle(side, qty, entry, exit_px, slip):
    """Net rupees for a round trip with slippage on both fills."""
    e = entry * (1 + side * slip)          # pay up on the way in
    x = exit_px * (1 - side * slip)        # give up on the way out
    gross = qty * side * (x - e)
    buy_v, sell_v = (qty * e, qty * x) if side > 0 else (qty * x, qty * e)
    return gross - charges(buy_v, sell_v), gross


def sip_trade(D, stats, last, stop_mult, range_bars=3):
    """(side, entry, exit, dist, outcome) for one Stocks in Play pick, or None (not triggered / data)."""
    b0 = st.opening_bar(D, range_bars)
    side = 1 if b0["c"] > b0["o"] else -1
    trigger = b0["h"] if side > 0 else b0["l"]
    dist = stop_mult * stats["atr"]
    for i in range(range_bars, last + 1):
        b = D.get(i)
        if b is None:
            return None
        if not (b["h"] >= trigger if side > 0 else b["l"] <= trigger):
            continue
        fill = max(trigger, b["o"]) if side > 0 else min(trigger, b["o"])
        stop = fill - side * dist
        if (b["c"] <= stop) if side > 0 else (b["c"] >= stop):
            return side, fill, stop, dist, "stop"
        for j in range(i + 1, last + 1):
            bj = D.get(j)
            if bj is None:
                return None
            if (bj["l"] <= stop) if side > 0 else (bj["h"] >= stop):
                return side, fill, stop, dist, "stop"
        return side, fill, D[last]["c"], dist, "closed"
    return None


def summarise(name, trades, days):
    out = {"name": name, "days": len(days), "trades": len(trades)}
    for slip in SLIPS:
        nets = [t["net"][slip] for t in trades]
        daily = {}
        for t in trades:
            daily[t["date"]] = daily.get(t["date"], 0) + t["net"][slip]
        run = peak = dd = 0.0
        for d in days:
            run += daily.get(d, 0.0)
            peak = max(peak, run)
            dd = min(dd, run - peak)
        top5 = sorted(nets, reverse=True)[:5]
        out["slip_%g" % (slip * 100)] = {
            "net": round(sum(nets), 2), "wins": sum(1 for x in nets if x > 0),
            "win_rate": round(sum(1 for x in nets if x > 0) / len(nets), 3) if nets else None,
            "max_drawdown": round(dd, 2), "net_without_top5": round(sum(nets) - sum(top5), 2),
            "per_month": round(sum(nets) / max(1, len(days)) * 21, 2)}
    out["gross"] = round(sum(t["gross"] for t in trades), 2)
    out["charges"] = round(sum(t["gross"] - t["net"][0.0] for t in trades), 2)
    out["avg_position"] = round(sum(t["value"] for t in trades) / len(trades), 2) if trades else 0
    out["avg_risk"] = round(sum(t["risk"] for t in trades) / len(trades), 2) if trades else 0
    out["avg_charges"] = round(out["charges"] / len(trades), 2) if trades else 0
    return out


def run(repo, out_dir):
    m = rs.MARKETS["in"]
    tm = rs.fi.nse_timemachine(repo)
    universe = rs.fi.load_universe(os.path.join(HERE, m["state"]))
    names = dict(universe)
    syms = [s for s, _ in universe]
    charts, failed = rs.load_charts(m, tm, syms + ["NIFTYBEES"], lambda s: rs.fi.fetch_chart(tm, s), 3, 0.3, 40)
    ref = charts.pop("NIFTYBEES", {})
    last = rs.bar_closing(m, m["flat"])
    days_all = sorted(d for d, D in ref.items() if all(i in D for i in range(last + 1)))
    days = [d for i, d in enumerate(days_all) if i >= 15]
    print("India: %d charts, %d sessions with enough history (%s to %s)" % (len(charts), len(days), days[0], days[-1]))
    sp = m["sip"]
    results, trade_rows = [], []
    for stop_mult in (0.10, 0.25, 0.50):
        for long_only in (False, True):
            trades = []
            for d in days:
                chosen = st.stocks_in_play_picks(charts, d, sp["min_price"], sp["min_avg_vol"], sp["min_atr"], names,
                                                 rs.ft.one_per_company, top=MAX_TRADES, range_bars=sp["range_bars"],
                                                 vol_bars=sp["vol_bars"])
                for _, sym, D, stats in chosen:
                    t = sip_trade(D, stats, last, stop_mult)
                    if not t:
                        continue
                    side, entry, exit_px, dist, outcome = t
                    if long_only and side < 0:
                        continue
                    qty = size(entry, dist)
                    if not qty:
                        continue
                    net = {s: settle(side, qty, entry, exit_px, s)[0] for s in SLIPS}
                    gross = settle(side, qty, entry, exit_px, 0.0)[1]
                    trades.append({"date": d, "symbol": sym, "side": side, "qty": qty, "value": qty * entry,
                                   "risk": qty * dist, "gross": gross, "net": net, "outcome": outcome})
            name = "Stocks in Play, stop %d%% of ATR%s" % (stop_mult * 100, ", long only" if long_only else "")
            results.append(summarise(name, trades, days))
            if stop_mult == 0.10 and not long_only:
                trade_rows = trades
    # The forward test's own rule, from the stored candidates.
    by_day = rs.load_history(os.path.join(HERE, m["state"], "review", "candidates.csv"))
    trades = []
    for d in days:
        for c in rs.picks(by_day.get(d, [])):
            v = c["var"].get("base")
            if not v:
                continue
            qty = size(c["entry"], c["risk"])
            if not qty:
                continue
            exit_px = c["entry"] + v["r"] * c["risk"]
            net = {s: settle(1, qty, c["entry"], exit_px, s)[0] for s in SLIPS}
            trades.append({"date": d, "symbol": c["symbol"], "side": 1, "qty": qty, "value": qty * c["entry"],
                           "risk": qty * c["risk"], "gross": settle(1, qty, c["entry"], exit_px, 0)[1], "net": net,
                           "outcome": v["outcome"]})
    results.append(summarise("Current rule (15-min ORB, long only)", trades, days))
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "live_check.json"), "w") as fh:
        json.dump({"days": [days[0], days[-1], len(days)], "capital": CAPITAL, "leverage": LEVERAGE,
                   "results": results}, fh, indent=1)
    with open(os.path.join(out_dir, "live_check_sip_trades.csv"), "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["date", "symbol", "side", "qty", "value", "risk", "gross", "net_0", "net_0.05", "net_0.10", "outcome"])
        for t in trade_rows:
            w.writerow([t["date"], t["symbol"], "long" if t["side"] > 0 else "short", t["qty"], round(t["value"], 2),
                        round(t["risk"], 2), round(t["gross"], 2)] + [round(t["net"][s], 2) for s in SLIPS] + [t["outcome"]])
    for r in results:
        print(json.dumps(r))
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--out", default=os.path.join(HERE, "forward-test-data-india", "live-check"))
    a = ap.parse_args()
    sys.exit(run(a.repo, a.out))
